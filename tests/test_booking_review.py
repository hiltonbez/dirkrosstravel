from datetime import date, timedelta
import re
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from website import create_app
from website.beachcomber import BeachcomberClient, SupplierError, build_quote_payload
from website.models import BookingJourney, Quote, Resort, User, db, now


@pytest.fixture
def app():
    return create_app({'TESTING': True, 'SECRET_KEY': 'booking-test', 'SQLALCHEMY_DATABASE_URI': 'sqlite://',
                       'SELF_SERVICE_BOOKING': True, 'RATELIMIT_ENABLED': False})


def test_private_production_quote_requires_the_same_admin_and_leaves_public_booking_off(app, monkeypatch):
    app.config.update(SELF_SERVICE_BOOKING=False, WTF_CSRF_ENABLED=False)
    monkeypatch.setattr('website.views.build_quote_payload', lambda data: build_quote_payload(data, today=date(2026, 12, 5)))
    room = {'roomObjRef': 'room-ref', 'roomStatus': 'Currently Available', 'accomProductName': 'Standard Room',
            'packages': [{'packageDesc': 'Breakfast and Dinner', 'packagePriceZARFrom': 8852}]}
    supplier = Mock()
    supplier.public_quote.return_value = {'public_booking': True, 'roomOptions': [room], 'quoteRef': 'private-ref'}
    supplier.quote.return_value = {'roomOptions': [room], 'quoteRef': 'public-ref'}
    app.extensions['beachcomber'] = supplier
    with app.app_context():
        db.session.add(Resort(code='MAU', name='Mauricia', slug='mauricia'))
        db.session.add_all([User(id=1, email='admin@example.com', password_hash='unused'),
                            User(id=2, email='other@example.com', password_hash='unused')])
        db.session.commit()

    client = app.test_client()
    path = '/admin/book-pay-test'
    data = {'hotelCode': 'MAU', 'dateDeparture': '2027-06-08', 'nbrAdults': '1', 'includeAir': 'on'}
    assert client.get(path).status_code == 302
    assert client.post(path, data=data).status_code == 302
    supplier.public_quote.assert_not_called()
    with client.session_transaction() as session:
        session['_user_id'] = '1'
    assert client.post(path, data={**data, 'dateDeparture': '2027-06-29'}).status_code == 400
    result = client.post(path, data=data)
    supplier.public_quote.assert_called_once_with(dict(hotelCode='MAU', dateDeparture='2027-06-08', dateReturn='2027-06-10',
                                                       nbrAdults='1', nbrChildren='0', nbrInfants='0', includeAir='off'))
    private_url = result.location
    page = client.get(private_url)
    assert 'Private production test' in page.text and 'Continue to booking' in page.text
    assert page.headers['Cache-Control'] == 'no-store'
    assert urlsplit(client.get(private_url + '/edit').location).path == path
    refreshed = client.post(private_url + '/recheck')
    assert 'Continue to booking' in client.get(refreshed.location).text

    public_url = client.post('/quote', data={**supplier.public_quote.call_args.args[0], 'private_test_user': '1'}).location
    assert 'Continue to booking' not in client.get(public_url).text
    assert client.post(public_url + '/booking/start', data={'room': '0'}).status_code == 404
    supplier.quote.assert_called_once()
    with client.session_transaction() as session:
        session['_user_id'] = '2'
    assert client.get(private_url).status_code == 404
    assert client.post(private_url + '/booking/start', data={'room': '0'}).status_code == 404
    with client.session_transaction() as session:
        session.pop('_user_id')
    assert client.get(private_url).status_code == 404
    assert client.post(private_url + '/booking/confirm', data={}).status_code == 404
    assert client.post(private_url + '/booking/pay', data={}).status_code == 404
    supplier.post.assert_not_called()


@pytest.mark.parametrize('outcome', ['paid', 'retry', 'ineligible', 'unknown', 'repriced', 'changed_after_booking'])
def test_booking_review_uses_owned_quote_and_supplier_references(app, outcome):
    departure = date.today() + timedelta(days=60)
    returning = departure + timedelta(days=7)
    room = {'roomObjRef': 'internal-room', 'roomStatus': 'Currently Available', 'accomProductName': 'Ocean room',
            'packages': [{'packageDesc': 'Half board', 'packagePriceZARFrom': 32000}]}
    on_request = {'roomStatus': 'On Request', 'accomProductName': 'Garden room',
                  'packages': [{'packageDesc': 'Half board', 'packagePriceZARFrom': 15000.25},
                               {'packageDesc': 'Full board', 'packagePriceZARFrom': 0}]}
    flight = {'carrier': 'Air Mauritius', 'flightRefNr': 'MK852', 'fromArpt': 'Johannesburg', 'toArpt': 'Mauritius'}
    with app.app_context():
        db.session.add(Quote(id='private-quote', owner='owner', expires=now() + timedelta(hours=1),
                             request={'dateDeparture': departure.isoformat(), 'dateReturn': returning.isoformat(),
                                      'nbrAdults': '1', 'nbrChildren': '0', 'nbrInfants': '0'},
                             result={'public_booking': True, 'quoteRef': 'supplier-quote', 'roomOptions': [room, on_request],
                                     'inclusions': ['Return flights'], 'exclusions': ['Travel insurance'],
                                     'termsAndConditions': ['Check payment deadlines'],
                                     'airGDS': [flight], 'flight_options': {'current': [flight],
                                     'alternatives': [[{**flight, 'flightRefNr': 'SA190'}, {**flight, 'flightRefNr': 'SA191'}]]}}))
        db.session.commit()
    supplier_summary = {'quoteRequestObjRef': 'supplier-quote', 'mealPlan': 'Half board', 'flights': [flight],
                        'passengers': [{'psName': 'Alex', 'psSurname': 'Sample'}], 'packagePrice': 33000.25, 'onRequest': 0}
    post = Mock(side_effect=[{'passengers': [{'psObjRefName': 'internal-passenger', 'psReqPaxRef': '1'}]},
                            {'mealPlans': [{'mealPlanObjRef': 'internal-meal', 'mealPlanDesc': 'Half board'}]},
                            supplier_summary])
    app.extensions['beachcomber'] = Mock(post=post)
    client = app.test_client()
    path = '/quotes/private-quote'
    assert client.get(path).status_code == 404
    with client.session_transaction() as session:
        session['quote_owner'] = 'owner'

    def submit(action, page, data, follow=True):
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
        revision = re.search(r'name="room_revision" value="([^"]+)"', page.text)
        fields = {'room_revision': revision[1]} if revision else {}
        return client.post(path + '/booking/' + action, data={**fields, **data, 'csrf_token': csrf}, follow_redirects=follow)

    quote = client.get(path)
    assert 'Itinerary included in this quote' in quote.text and 'SA190 / SA191' in quote.text
    assert '<p class="quote-summary-price">R 32,000.00</p>' in quote.text
    assert 'From total for everyone travelling' in quote.text
    assert 'href="#quote-room-0"' in quote.text and 'id="quote-room-0"' in quote.text
    assert 'href="#quote-flight-heading"' in quote.text and 'Ask Dirk About This Quote' in quote.text
    assert 'aria-label="Meal plans and package prices"' in quote.text
    assert '<strong>R 15,000.25</strong>' in quote.text
    assert 'Ask Dirk for the package total' in quote.text
    preview = quote.text.split('id="package-summary-heading"', 1)[1].split('</section>', 1)[0]
    assert all(info in preview for info in ('Return flights', 'Travel insurance', 'Check payment deadlines'))
    assert 'name="room" value="0"' in preview and 'Continue to booking' in preview
    app.config['SELF_SERVICE_BOOKING'] = False
    try:
        assert 'Continue to booking' not in client.get(path).text
    finally:
        app.config['SELF_SERVICE_BOOKING'] = True
    assert 'internal-room' not in quote.text
    travellers = submit('start', quote, {'room': '0'})
    assert 'Traveller details' in travellers.text and 'internal-passenger' not in travellers.text
    fields = {'psName-0': 'Alex', 'psSurname-0': 'Sample', 'psDOB-0': '1990-01-01', 'psTitle-0': 'Mr', 'psGender-0': 'M'}
    if outcome == 'paid':
        saved = submit('room-options', travellers, {**fields, 'back_from': 'passengers'}, follow=False)
        assert saved.location == path + '#room-options'
        assert '1990-01-01' not in client.get(path).text
        travellers = submit('start', quote, {'room': '0'})
        assert 'value="Alex"' in travellers.text and 'value="1990-01-01"' in travellers.text
    assert submit('passengers', travellers, {**fields, 'psDOB-0': returning.isoformat()}).status_code == 400
    assert post.call_count == 1
    meals = submit('passengers', travellers, fields)
    assert 'Choose a meal plan' in meals.text and 'internal-meal' not in meals.text
    summary = submit('meal-plan', meals, {'plan': '0'})
    assert 'Review your trip' in summary.text and 'Alex Sample' in summary.text and 'MK852' in summary.text
    assert 'ZAR 33000.25' in summary.text and summary.headers['Cache-Control'] == 'no-store'
    assert [call.args[0] for call in post.call_args_list] == ['/getPassengers', '/setPassengers', '/getSummary']
    assert post.call_args_list[1].args[1]['passengers'][0]['psObjRefName'] == 'internal-passenger'
    assert post.call_args_list[1].args[1]['passengers'][0]['psContactNumber'] == ''
    assert post.call_args.args[1]['mealPlanObjRef'] == 'internal-meal'

    post.reset_mock(side_effect=True)
    eligible = outcome in ('paid', 'retry', 'changed_after_booking')
    actual = {'bookingNumber': 'F123', 'confirmedStatus': eligible, 'paymentEligible': eligible,
              'depositAmount': '6000.00', 'totalAmount': '33000.25'}
    if outcome == 'changed_after_booking':
        actual['totalAmount'] = '34000.25'
    booking_response = SupplierError('Supplier confirmation timed out.', 'read_timeout') if outcome == 'unknown' else actual
    recheck = {**supplier_summary, 'packagePrice': 34000.25} if outcome == 'repriced' else supplier_summary
    post.side_effect = [recheck, booking_response]
    contact = {'firstname': 'Alice', 'surname': 'Contact', 'emailAddress': 'alice@example.test', 'mobilePhone': '+27000000000'}
    assert submit('confirm', summary, contact).status_code == 400
    post.assert_not_called()
    consent = {**contact, 'accept_terms': 'yes', 'accepted_amount': '33000.25'}
    assert submit('confirm', summary, {**consent, 'accepted_amount': '1.00'}).status_code == 400
    post.assert_not_called()
    booked = submit('confirm', summary, consent)
    if outcome == 'repriced':
        assert booked.status_code == 409 and 'ZAR 34000.25' in booked.text
        assert [call.args[0] for call in post.call_args_list] == ['/getSummary']
        assert submit('confirm', summary, consent).status_code == 400
        return
    assert booked.status_code == 200
    submit('confirm', summary, consent)
    assert [call.args[0] for call in post.call_args_list] == ['/getSummary', '/createBooking']
    assert post.call_args.args[1] == {**contact, 'quoteRequestObjRef': 'supplier-quote',
                                     'accomObjRef': 'internal-room', 'mealPlanObjRef': 'internal-meal'}
    if outcome == 'unknown':
        assert 'Booking status needs checking' in booked.text and 'Pay Online' not in booked.text
        assert contact['emailAddress'] not in booked.text
        with app.app_context():
            recorded = db.session.get(BookingJourney, 'private-quote').details
            assert recorded['payer']['emailAddress'] == contact['emailAddress'] and recorded['booking_requested_at']
        return
    if outcome == 'ineligible':
        assert 'Booking received for review' in booked.text and 'Pay Online' not in booked.text
        return
    if outcome == 'changed_after_booking':
        assert 'The booking amount changed' in booked.text and 'Pay Online' not in booked.text
        return

    assert 'Booking confirmed' in booked.text and '33000.25' in booked.text and '6000.00' in booked.text
    assert 'Back to Room Options' not in booked.text
    assert 'follow the booking email for the balance and its deadline' in booked.text
    assert contact['emailAddress'] not in booked.text
    post.reset_mock(side_effect=True)
    checkout = 'https://secure.peachpayments.com/checkout/test'
    post.return_value = {'bookingNumber': 'F123', 'currency': 'ZAR', 'amount': '6000.00',
                         'redirectUrl': checkout, 'checkoutId': 'checkout-test'}
    redirect = submit('pay', booked, {'option': 'deposit', 'amount': '1.00'}, follow=False)
    assert redirect.status_code == 303 and redirect.location == checkout
    assert post.call_args.args[0] == '/initiatePayment'
    payload = post.call_args.args[1]
    assert payload['amount'] == '6000.00' and payload['bookingSurname'] == 'Sample'
    submit('pay', booked, {'option': 'full'}, follow=False)
    assert post.call_count == 1
    if outcome == 'retry':
        post.return_value = {'bookingNumber': 'F123', 'currency': 'ZAR', 'amount': '6000.00', 'status': 'Failed'}
        failed = app.test_client(use_cookies=False).post(urlsplit(payload['returnUrl']).path, data={'bookingNumber': 'F123'})
        assert 'Return to your booking' in failed.text
        retry = client.get(path + '/booking')
        assert 'Try again' in retry.text
        post.return_value = {'bookingNumber': 'F123', 'currency': 'ZAR', 'amount': '6000.00',
                             'redirectUrl': checkout + '-new', 'checkoutId': 'checkout-retry'}
        redirect = submit('pay', retry, {'option': 'deposit', 'retry': 'yes'}, follow=False)
        assert redirect.location == checkout + '-new'
        payload = post.call_args.args[1]
    post.return_value = {'bookingNumber': 'F123', 'currency': 'ZAR', 'amount': '6000.00', 'status': 'Successful'}
    returned = app.test_client(use_cookies=False).post(urlsplit(payload['returnUrl']).path, data={'bookingNumber': 'F123'})
    assert returned.status_code == 200 and 'Deposit received' in returned.text
    assert 'Deposit received' in client.get(path + '/booking').text
    with app.app_context():
        db.session.get(Quote, 'private-quote').expires = now() - timedelta(seconds=1)
        db.session.commit()
    assert client.get(path).status_code == 400
    assert 'Deposit received' in client.get(path + '/booking').text
    assert app.test_client().get(path + '/booking').status_code == 404


@pytest.mark.parametrize('include_air, fails', [(True, False), (True, True), (False, False)])
def test_quote_flight_lookup_uses_original_token_and_preserves_included_flights(include_air, fails):
    client = BeachcomberClient()
    client.token = Mock(return_value='same-agent-token')
    included = {'flightRefNr': 'MK852'}
    alternative = {'flightRefNr': 'SA190', 'requestReference': 'private-flight-reference'}
    result = {'quoteRef': 'supplier-quote', 'roomOptions': [{}], 'airGDS': [included]}
    options = {'currFlights': [included], 'altFlights': [[alternative]]}
    client.post = Mock(side_effect=[result, SupplierError('Unavailable') if fails else options])
    departure = date.today() + timedelta(days=60)
    quote = client.quote({'hotelCode': 'MAU', 'departureCity': 'JOHANNESBURG', 'dateDeparture': departure.isoformat(),
                          'dateReturn': (departure + timedelta(days=7)).isoformat(), 'nbrAdults': '1',
                          'includeAir': include_air}, include_flight_options=True)
    assert quote['airGDS'] == [included]
    if include_air:
        client.post.assert_called_with('/getFlights', {'quoteRequestObjRef': 'supplier-quote'}, flow_token='same-agent-token')
        assert quote['flight_options'] == (None if fails else {'current': [included], 'alternatives': [[{'flightRefNr': 'SA190'}]]})
    else:
        assert client.post.call_count == 1 and 'flight_options' not in quote


def test_switching_rooms_keeps_draft_and_ignores_old_forms(app):
    rooms = [{'roomObjRef': label, 'roomStatus': 'Currently Available', 'accomProductName': label}
             for label in ('Garden Room', 'Ocean Room')]
    with app.app_context():
        db.session.add(Quote(id='room-choice', owner='owner', expires=now() + timedelta(hours=1),
                             request={'nbrAdults': '1', 'dateDeparture': (date.today() + timedelta(days=30)).isoformat()},
                             result={'public_booking': True, 'quoteRef': 'supplier-quote', 'roomOptions': rooms}))
        db.session.commit()
    supplier = Mock(side_effect=[
        {'passengers': [{'psObjRefName': 'original-pax', 'psReqPaxRef': '1'}]},
        {'passengers': [{'psObjRefName': 'new-pax', 'psReqPaxRef': '2'}]},
        {'mealPlans': [{'mealPlanObjRef': 'new-plan', 'mealPlanDesc': 'Half board'}]},
    ])
    app.extensions['beachcomber'] = Mock(post=supplier)
    client = app.test_client()
    base = '/quotes/room-choice'
    with client.session_transaction() as session:
        session['quote_owner'] = 'owner'

    def submit(action, page, **data):
        return client.post(f'{base}/booking/{action}', data={
            'csrf_token': re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1],
            **data,
        }, follow_redirects=True)

    quote = client.get(base)
    first = submit('start', quote, room='0')
    old_revision = re.search(r'name="room_revision" value="([^"]+)"', first.text)[1]
    options = submit('room-options', first, room_revision=old_revision, back_from='passengers',
                     **{'psName-0': 'Alex', 'psDOB-0': '1990-01-01'})
    second = submit('start', options, room='1')
    assert 'Ocean Room' in second.text and 'value="Alex"' in second.text and 'value="1990-01-01"' in second.text
    assert supplier.call_args.args[1]['accomObjRef'] == 'Ocean Room'
    assert submit('passengers', first, room_revision=old_revision).status_code == 200
    assert supplier.call_count == 2
    current_revision = re.search(r'name="room_revision" value="([^"]+)"', second.text)[1]
    response = submit('passengers', second, room_revision=current_revision, **{
        'psName-0': 'Alex', 'psSurname-0': 'Sample', 'psDOB-0': '1990-01-01', 'psTitle-0': 'Mr', 'psGender-0': 'M',
    })
    assert 'Choose a meal plan' in response.text
    assert supplier.call_args.args[1]['passengers'][0]['psObjRefName'] == 'new-pax'
