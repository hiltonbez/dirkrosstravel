import io
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

from website import create_app
from website.beachcomber import BeachcomberClient, SupplierError, build_quote_payload
from website.models import BookingJourney, Enquiry, Package, Page, PaymentAttempt, Quote, Resort, Setting, User, db, now
from website.seed import seed
from website.sync import current_rate_price, sync_catalogue


@pytest.fixture
def app(tmp_path):
    app = create_app({'TESTING': True, 'SECRET_KEY': 'test-secret', 'SQLALCHEMY_DATABASE_URI': 'sqlite://',
                      'RATELIMIT_ENABLED': False, 'UPLOAD_FOLDER': str(tmp_path / 'uploads')})
    with app.app_context():
        db.create_all()
        seed()
        user = User(email='admin@example.test')
        user.set_password('A-test-password-only')
        db.session.add(user)
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def csrf(client, path='/contact'):
    response = client.get(path)
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


def signin(client):
    return client.post('/admin/login', data={'csrf_token': csrf(client, '/admin/login'), 'email': 'admin@example.test', 'password': 'A-test-password-only'})


def valid_search():
    departure = datetime.now().date() + timedelta(days=20)
    return dict(hotelCode='MAU', dateDeparture=departure.isoformat(), dateReturn=(departure + timedelta(days=7)).isoformat(),
                departureCity='JOHANNESBURG', nbrAdults='2', nbrChildren='0', nbrInfants='0', includeAir='on')


@pytest.mark.parametrize('path', ['/', '/packages', '/resorts', '/contact', '/pages/about', '/packages/1', '/resorts/mauricia-beachcomber', '/admin/login'])
def test_public_pages(client, path):
    assert client.get(path).status_code == 200


def test_admin_protected_and_csrf(client):
    assert client.get('/admin/').status_code == 302
    assert client.post('/admin/content/pages/new', data={'title': 'Unsafe'}).status_code == 400
    assert client.post('/contact', data={'name': 'Person'}).status_code == 400
    assert client.get('/admin/content/pages/1/delete').status_code == 405


def test_admin_crud_and_draft_visibility(app, client):
    assert signin(client).status_code == 302
    data = dict(csrf_token=csrf(client, '/admin/content/pages/new'), slug='travel-notes', title='Travel notes', body='Useful travel information.')
    assert client.post('/admin/content/pages/new', data=data).status_code == 302
    assert client.get('/pages/travel-notes').status_code == 404
    with app.app_context():
        item_id = db.session.execute(db.select(Page).where(Page.slug == 'travel-notes')).scalar_one().id
    data['published'] = 'on'
    assert client.post(f'/admin/content/pages/{item_id}/edit', data=data).status_code == 302
    assert client.get('/pages/travel-notes').status_code == 200
    assert client.post(f'/admin/content/pages/{item_id}/delete', data={'csrf_token': csrf(client, '/admin/content/pages')}).status_code == 302
    assert client.get('/pages/travel-notes').status_code == 404


def test_resort_delete_with_packages_is_blocked(app, client):
    signin(client)
    assert client.post('/admin/content/resorts/1/delete', data={'csrf_token': csrf(client, '/admin/content/resorts')}).status_code == 302
    with app.app_context():
        assert db.session.get(Resort, 1) is not None


def test_seed_does_not_restore_deleted_content(app):
    with app.app_context():
        package = db.session.get(Package, 1)
        db.session.delete(package)
        db.session.commit()
        seed()
        assert db.session.get(Package, 1) is None


def test_enquiry_persists_and_escapes_content(app, client):
    data = dict(csrf_token=csrf(client), name='Test Traveller', email='traveller@example.test', message='<script>alert(1)</script> A family holiday please.', consent='on')
    assert client.post('/contact', data=data).status_code == 302
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(Enquiry)) == 1
    signin(client)
    response = client.get('/admin/enquiries')
    assert '<script>alert(1)</script>' not in response.text
    assert '&lt;script&gt;' in response.text


def test_enquiry_requires_consent(client):
    response = client.post('/contact', data=dict(csrf_token=csrf(client), name='Test Person',
                                               email='person@example.test', message='Please arrange a holiday.'))
    assert response.status_code == 400
    assert 'href="#enquiry-consent"' in response.text
    assert 'href="#enquiry-email"' not in response.text


def test_enquiry_short_message_and_field_specific_correction(app, client):
    data = dict(csrf_token=csrf(client), name='Test Person', email='bad-email', message='Quote?', consent='on')
    response = client.post('/contact', data=data)
    assert response.status_code == 400
    assert 'href="#enquiry-email"' in response.text
    assert 'aria-describedby="enquiry-email-error"' in response.text
    assert 'href="#enquiry-message"' not in response.text
    assert 'name="consent" required checked' in response.text and '>Quote?</textarea>' in response.text
    response = client.post('/contact', data={**data, 'email': 'person@example.test'}, follow_redirects=True)
    assert response.status_code == 200 and 'Your enquiry has been received.' in response.text
    with app.app_context():
        assert db.session.scalar(db.select(Enquiry.message)) == 'Quote?'


def test_expired_quote_can_be_enquired_about_without_retyping_a_message(app, client):
    with app.app_context():
        db.session.add(Quote(id='historic-test', owner='owner', request={}, result={'quoteRef': 'supplier-ref'},
                             expires=datetime.now(timezone.utc) - timedelta(minutes=1)))
        db.session.commit()
    with client.session_transaction() as session:
        session['quote_owner'] = 'owner'
    data = dict(csrf_token=csrf(client), name='Test Person', email='person@example.test', quote_id='historic-test', consent='on')
    assert client.get('/quotes/historic-test').status_code == 400
    assert client.post('/contact', data=data).status_code == 302
    with app.app_context():
        saved = db.session.scalar(db.select(Enquiry))
        assert saved.quote_id == 'historic-test' and 'attached quote' in saved.message


def test_dashboard_counts_enquiries_in_all_statuses(app, client):
    data = dict(csrf_token=csrf(client), name='Test Traveller', email='traveller@example.test',
                message='Please arrange a family holiday.', consent='on')
    assert client.post('/contact', data=data).status_code == 302
    with app.app_context():
        item = db.session.execute(db.select(Enquiry)).scalar_one()
        item.status = 'In progress'
        db.session.commit()
    signin(client)
    response = client.get('/admin/')
    assert '<span>Enquiries</span><strong>1</strong>' in response.text


def test_admin_booking_overview_uses_saved_statuses(app, client):
    supplier = Mock()
    app.extensions['beachcomber'] = supplier
    assert client.get('/admin/bookings').status_code == 302
    with app.app_context():
        for key in ('paid', 'pending', 'unknown', 'draft'):
            db.session.add(Quote(id=key, owner='owner-' + key, request={'dateDeparture': '2027-03-08', 'dateReturn': '2027-03-15'},
                                 result={'quoteRef': 'quote-' + key, 'hotelName': 'Mauricia'}, expires=now() + timedelta(hours=1)))
        db.session.add_all([
            BookingJourney(quote_id='paid', phase='booked', details={'booking': {'bookingNumber': 'F123', 'confirmedStatus': True},
                                                                    'payer': {'emailAddress': 'guest@example.test'}}),
            BookingJourney(quote_id='pending', phase='booked', details={'booking': {'bookingNumber': 'F456', 'confirmedStatus': True}}),
            BookingJourney(quote_id='unknown', phase='booking_unknown', details={'room_name': 'Standard Room'}),
            BookingJourney(quote_id='draft', phase='meals', details={}),
            PaymentAttempt(return_key_hash='private-token-hash', booking_number='F123', amount='1200.00', option='deposit',
                           checkout_id='private-checkout-id', status='Successful'),
            PaymentAttempt(return_key_hash='pending-token-hash', booking_number='F456', amount='3000.00', option='full',
                           created=now() - timedelta(minutes=60)),
        ])
        db.session.commit()
    signin(client)
    response = client.get('/admin/bookings')
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Robots-Tag'] == 'noindex, nofollow'
    assert all(text in response.text for text in ('Booking F123', 'Booking F456', 'Deposit received', 'Needs payment check',
                                                  'Needs checking', 'Quote quote-unknown', 'guest@example.test'))
    assert not any(text in response.text for text in ('quote-draft', 'private-checkout-id', 'private-token-hash', 'owner-paid'))
    assert not supplier.mock_calls


def test_about_sections_can_be_saved_through_admin(app, client):
    signin(client)
    with app.app_context():
        data = {item.key: item.value for item in db.session.execute(db.select(Setting)).scalars()}
    data['csrf_token'] = csrf(client, '/admin/settings')
    data['about_benefits'] = '## Updated benefits\n\n' + 'Personal advice. ' * 40
    assert client.post('/admin/settings', data=data).status_code == 302
    assert '<h2>Updated benefits</h2>' in client.get('/pages/about').text
    assert 'maxlength="4000"' in client.get('/admin/settings').text


def test_quote_payload_types_and_minimum_dates():
    data = valid_search()
    payload = build_quote_payload(data)
    assert all(isinstance(value, str) for value in payload.values())
    assert payload['includeAir'] == 'true' and payload['dateDeparture'].endswith('T00:00:00')
    data['dateDeparture'] = datetime.now().date().isoformat()
    with pytest.raises(ValueError, match='10 days'):
        build_quote_payload(data)


def test_child_age_and_wedding_date_required():
    data = valid_search()
    data['nbrChildren'] = '1'
    with pytest.raises(ValueError):
        build_quote_payload(data)
    data['childAge1'] = '8'
    assert build_quote_payload(data)['childAge1'] == '8'
    data['honeymoonRates'] = 'on'
    with pytest.raises(ValueError, match='wedding date'):
        build_quote_payload(data)


def test_infant_validation():
    data = valid_search()
    data['nbrInfants'] = '1'
    data['infantDOB1'] = '2000-01-01'
    with pytest.raises(ValueError, match='under 2'):
        build_quote_payload(data)


def response(data, ok=True):
    result = Mock()
    result.ok = ok
    result.json.return_value = data
    return result


def test_supplier_token_cache_headers_and_quote_mapping():
    transport = Mock()
    transport.post.side_effect = [response({'userToken': 'PRIVATE-TOKEN', 'expires': (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()}),
                                  response({'quoteRef': 'QR-123', 'roomOptions': [], 'userToken': 'PRIVATE-TOKEN'})]
    client = BeachcomberClient('PRIVATE-KEY', 'agent', 'PRIVATE-PASSWORD', transport)
    result = client.quote(valid_search())
    assert 'userToken' not in result
    assert client.token() == 'PRIVATE-TOKEN'
    assert transport.post.call_count == 2
    call = transport.post.call_args_list[0]
    assert call.kwargs['headers']['BeachcomberKey'] == 'PRIVATE-KEY'
    assert call.kwargs['auth'] == ('agent', 'PRIVATE-PASSWORD')
    assert transport.post.call_args.kwargs['json']['requestToken'] == 'PRIVATE-TOKEN'
    assert 'verify' not in transport.post.call_args.kwargs


@pytest.mark.parametrize('flight_response', [None, {'currFlights': [{'flightRefNr': 'MK852'}]},
                                           {'currFlights': [{'flightRefNr': 'MK852'}],
                                            'altFlights': [[{'flightRefNr': 'SA190'}]]}])
def test_customer_quote_uses_key_only_and_displays_supplier_flights(app, client, flight_response):
    app.config['SELF_SERVICE_BOOKING'] = False
    transport = Mock()
    result = response({'quoteRef': 'QUOTE', 'roomOptions': [{'roomStatus': 'Currently Available'}]})
    retry = response({'errorMsg': 'There was an error generating your quote, please search again.'})
    transport.post.side_effect = [result, response(flight_response)] if flight_response else [retry, result]
    supplier = BeachcomberClient('TEST-KEY', transport=transport)
    app.extensions['beachcomber'] = supplier
    data = valid_search()
    if flight_response is None:
        data['includeAir'] = 'off'
        data.pop('departureCity')
    data['csrf_token'] = csrf(client, '/quote-search')
    html = client.post('/quote', data=data, follow_redirects=True)
    assert html.status_code == 200
    calls = transport.post.call_args_list
    assert [call.args[0].rsplit('/', 1)[-1] for call in calls] == [
        'getQuote', 'getFlights' if flight_response else 'getQuote',
    ]
    for call in calls:
        assert call.kwargs['headers']['BeachcomberKey'] == 'TEST-KEY'
        assert 'Beachcombertoken' not in call.kwargs['headers']
        assert 'requestToken' not in call.kwargs['json']
    if flight_response:
        assert 'Itinerary included in this quote' in html.text and 'MK852' in html.text
        if flight_response.get('altFlights'):
            assert 'Alternative itineraries' in html.text and 'SA190' in html.text
        else:
            assert 'No alternative itineraries were returned for these dates.' in html.text
    else:
        assert calls[0].kwargs['json']['includeAir'] == 'false'
        assert calls[0].kwargs['json']['departureCity'] == 'JOHANNESBURG'
        assert 'Resort only' in html.text and 'id="flight-options"' not in html.text
    assert 'Continue to booking' not in html.text


@pytest.mark.parametrize('data,ok', [({'errorMsg': 'failure'}, True), ({'message': 'failure'}, False)])
def test_supplier_http_and_application_errors(data, ok):
    transport = Mock()
    transport.post.return_value = response(data, ok)
    with pytest.raises(SupplierError):
        BeachcomberClient('KEY', transport=transport).post('/getRates')


def test_supplier_transport_error_and_bad_json():
    transport = Mock()
    transport.post.side_effect = requests.Timeout('private details')
    with pytest.raises(SupplierError, match='could not be reached'):
        BeachcomberClient('KEY', transport=transport).post('/getRates')
    transport.post.side_effect = None
    transport.post.return_value.json.side_effect = ValueError()
    with pytest.raises(SupplierError, match='unreadable'):
        BeachcomberClient('KEY', transport=transport).post('/getRates')


def test_supplier_error_preserves_search_for_retry_and_enquiry(app, client):
    supplier = app.extensions['beachcomber']
    supplier.quote = Mock(side_effect=[SupplierError('Internal supplier detail'), {'quoteRef': 'RETRY', 'roomOptions': []}])
    dob = (datetime.now().date() - timedelta(days=90)).isoformat()
    data = {**valid_search(), 'includeAir': 'off', 'departureCity': 'DURBAN',
            'nbrChildren': '1', 'childAge1': '8', 'nbrInfants': '1', 'infantDOB1': dob}
    data['csrf_token'] = csrf(client, '/quote-search')
    response = client.post('/quote', data=data)
    assert response.status_code == 503
    assert response.headers['Cache-Control'] == 'no-store'
    assert 'Internal supplier detail' not in response.text
    assert 'Retry or change your search' in response.text
    assert 'value="off" checked' in response.text
    assert 'value="DURBAN" selected' in response.text
    assert 'name="childAge1" type="number" min="2" max="17" value="8"' in response.text
    assert f'name="infantDOB1" type="date" value="{dob}"' in response.text
    assert 'Let Dirk arrange your quote' in response.text
    message = re.search(r'<textarea[^>]*name="message"[^>]*>(.*?)</textarea>', response.text, re.S).group(1)
    assert 'Resort only' in message and '1 child, 1 infant' in message
    assert dob not in message and 'Durban' not in message
    retry = client.post('/quote', data=data, follow_redirects=True)
    assert retry.status_code == 200 and retry.request.path.startswith('/quotes/')
    assert supplier.quote.call_count == 2


def test_quote_results_show_comparable_rooms_and_flight_times(app, client):
    app.config['SELF_SERVICE_BOOKING'] = False
    trip = valid_search()
    flight = {'carrier': 'Air Mauritius', 'flightRefNr': 'MK852', 'fromArptCode': 'JNB', 'toArptCode': 'MRU',
              'depDateTime': trip['dateDeparture'] + 'T10:00', 'arrDateTime': trip['dateDeparture'] + 'T16:00'}
    room = {'accomProductName': 'Ocean Room', 'roomStatus': 'Currently Available', 'roomObjRef': 'room-ref',
            'packages': [{'packageDesc': 'Half board', 'packagePriceZARFrom': 41000},
                         {'packageDesc': 'All-inclusive', 'packagePriceZARFrom': 48000}]}
    app.extensions['beachcomber'].quote = Mock(return_value={
        'quoteRef': 'COMPARISON', 'public_booking': True,
        'roomOptions': [room, {'accomProductName': 'Family Suite', 'roomStatus': 'On request'}],
        'flight_options': {'current': [flight], 'alternatives': [[{**flight, 'flightRefNr': 'MK854'}]]},
    })
    page = client.post('/quote', data={**trip, 'csrf_token': csrf(client, '/quote-search')}, follow_redirects=True).text
    assert 'href="#room-options">Compare room options' in page
    assert 'href="#quote-flight-heading">Compare flight options' in page
    room_list = re.search(r'<ul class="quote-room-list".*?</ul>', page, re.S)[0]
    assert 'href="#quote-room-0"' in room_list and 'R 41,000.00' in room_list
    assert 'href="#quote-room-1"' in room_list and 'Price on request' in room_list
    alternate = re.search(r'<summary>\s*<strong>Alternative 1.*?</summary>', page, re.S)[0]
    assert all(value in alternate for value in ('MK854', 'JNB', 'MRU', '10:00', '16:00'))
    assert 'Continue to booking' not in page


@pytest.mark.parametrize('code, resort, name, slug, has_photos', [
    ('SHA', 'shandrani', 'Deluxe Room (Ground Floor)', 'deluxe-ground-floor', True),
    ('VIC', 'victoria', '2-Bedroom Superior Family Apartment', '2-bedroom-superior-family-apartment-0', False),
])
def test_quote_gallery_matches_the_exact_resort_and_room(app, client, tmp_path, code, resort, name, slug, has_photos):
    import json

    app.config['SELF_SERVICE_BOOKING'] = False
    folder_name = f'beachcomber-{resort}-floor-plans'
    folder = tmp_path / 'uploads' / folder_name
    folder.mkdir(parents=True)
    filename = f'{slug}.jpg'
    (folder / filename).write_bytes(b'floor plan fixture')
    (folder / 'source-manifest.json').write_text(json.dumps({'items': [{
        'filename': filename, 'caption': f'{name} floor plan',
        'room_url': f'https://www.beachcomber-hotels.com/en/hotel/{resort}-beachcomber/room/{slug}',
        'url': 'https://cdn.beachcomber-hotels.com/plan.jpg',
    }]}), encoding='utf-8')
    supplier = app.extensions['beachcomber']
    supplier.quote = Mock(return_value={
        'quoteRef': 'ROOM-PHOTOS', 'hotelName': f'{resort.title()} Beachcomber',
        'roomOptions': [
            {'accomProductName': name},
            {'accomProductName': f'{name} Connecting'},
        ],
    })
    search = {**valid_search(), 'hotelCode': code, 'csrf_token': csrf(client, '/quote-search')}
    page = client.post('/quote', data=search, follow_redirects=True).text
    plan_url = f'/static/uploads/{folder_name}/{filename}'
    assert 'data-room-detail="quote-room-photos-0"' in page
    assert 'data-room-detail="quote-room-photos-1"' not in page
    assert f'data-src="{plan_url}"' in page
    assert f'href="{plan_url}" target="_blank" rel="noopener">Open full-size floor plan' in page
    if has_photos:
        assert 'View photos and floor plan' in page
        assert 'data-src="/static/resorts/quote-room-photos/sha-deluxe-ground-floor-1.webp"' in page
        assert 'data-src="/static/resorts/quote-room-photos/sha-deluxe-ground-floor-2.webp"' in page
        assert 'src="/static/resorts/quote-room-photos/vic-deluxe-ground-floor-' not in page
        assert '<img src="/static/resorts/quote-room-photos/sha-deluxe-ground-floor-' not in page
    else:
        assert 'View floor plan' in page and 'data-src="/static/resorts/quote-room-photos/' not in page
    assert 'Continue to booking' not in page


def test_quote_ownership_and_expiry(app, client):
    app.extensions['beachcomber'].quote = Mock(return_value={'quoteRef': 'QR-123', 'roomOptions': []})
    data = valid_search()
    data['csrf_token'] = csrf(client, '/quote-search')
    location = client.post('/quote', data=data).headers['Location']
    assert client.get(location).status_code == 200
    assert app.test_client().get(location).status_code == 404
    with app.app_context():
        item = db.session.execute(db.select(Quote)).scalar_one()
        item.expires = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.session.commit()
    assert client.get(location).status_code == 400


def test_private_sales_counts_track_valid_searches_and_confirmed_bookings(app, client):
    app.extensions['beachcomber'].quote = Mock(side_effect=SupplierError('Unavailable'))
    token = csrf(client, '/quote-search')
    assert client.post('/quote', data={'csrf_token': token}).status_code == 400
    for _ in range(2):
        assert client.post('/quote', data={**valid_search(), 'csrf_token': token}).status_code == 503
    with app.app_context():
        details = {'booking_requested_at': now().isoformat()}
        db.session.add_all([
            Enquiry(name='Example', email='example@example.test', message='Test enquiry'),
            Enquiry(name='Old', email='old@example.test', message='Test enquiry', created=now() - timedelta(days=40)),
            BookingJourney(quote_id='confirmed', phase='booked', details={**details, 'booking': {'confirmedStatus': True}}),
            BookingJourney(quote_id='unconfirmed', phase='booked', details={**details, 'booking': {'confirmedStatus': False}}),
        ])
        db.session.commit()
    assert client.get('/admin/').status_code == 302
    signin(client)
    dashboard = client.get('/admin/').text
    assert 'Valid quote searches</span><strong>2</strong>' in dashboard
    assert 'Enquiries submitted</span><strong>1</strong>' in dashboard
    assert 'Confirmed online bookings</span><strong>1</strong>' in dashboard


def test_change_search_and_recheck_preserve_the_original_quote(app, client):
    def room(name, total):
        return {'accomProductName': name, 'roomStatus': 'Currently Available',
                'packages': [{'packageDesc': 'Half board', 'packagePriceZARFrom': total}]}

    supplier = app.extensions['beachcomber']
    supplier.quote = Mock(side_effect=[{'quoteRef': 'ORIGINAL', 'roomOptions': [room('Superior Room', 35000)]},
                                       {'quoteRef': 'UPDATED', 'roomOptions': [room('New Room', 30000), room('Superior Room', 36250)]}])
    infant_birthday = (datetime.now().date() - timedelta(days=180)).isoformat()
    trip = {**valid_search(), 'departureCity': 'DURBAN', 'flightCabin': 'Business',
            'nbrChildren': '1', 'childAge1': '7', 'nbrInfants': '1', 'infantDOB1': infant_birthday}
    location = client.post('/quote', data={**trip, 'csrf_token': csrf(client, '/quote-search')}).location
    original = client.get(location)
    assert 'Change Search' in original.text and 'Flights requested from Durban' in original.text
    edit = client.get(location + '/edit')
    assert 'value="DURBAN" selected' in edit.text and '<option selected>Business</option>' in edit.text
    assert trip['dateDeparture'] in edit.text
    assert 'name="childAge1" type="number" min="2" max="17" value="7"' in edit.text
    assert f'name="infantDOB1" type="date" value="{infant_birthday}"' in edit.text
    assert 'href="' + location + '#room-options">Back to Room Options' in edit.text
    assert 'id="room-options"' in original.text
    assert app.test_client().get(location + '/edit').status_code == 404
    assert client.post(location + '/recheck').status_code == 400
    refreshed = client.post(location + '/recheck', data={'csrf_token': csrf(client, location), 'hotelCode': 'VIC'},
                            follow_redirects=True)
    assert refreshed.status_code == 200 and refreshed.request.path != location
    assert 'Package total increased' in refreshed.text and 'R 36,250.00' in refreshed.text and 'R 35,000.00' in refreshed.text
    assert supplier.quote.call_args.args == (trip,)
    assert 'Package total increased' not in client.get(location).text
    with app.app_context():
        assert {item.result['quoteRef'] for item in db.session.scalars(db.select(Quote))} == {'ORIGINAL', 'UPDATED'}


def test_analytics_reports_only_successful_submissions_once(app, client):
    origin = 'https://mauritiusholidaypackages.co.za'
    event_origin = 'https://www.mauritiusholidaypackages.co.za'
    app.extensions['beachcomber'].quote = Mock(return_value={'quoteRef': 'PRIVATE-QUOTE', 'roomOptions': []})

    def submit(path, form, data):
        page = client.get(form, base_url=origin)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
        return client.post(path, base_url=origin, headers={'Referer': origin + form},
                           data={**data, 'csrf_token': token})

    for event_name, response in (
        ('quote_checked', submit('/quote', '/quote-search', valid_search())),
        ('generate_lead', submit('/contact', '/contact', dict(name='Test Traveller',
          email='test@example.test', message='Test enquiry for analytics.', consent='on'))),
    ):
        assert response.status_code == 302
        landing = client.get(response.location, base_url=origin)
        frame = re.search(r'<iframe src="' + re.escape(event_origin) + r'(/analytics-event/'
                          + event_name + r'\?token=[^"]+)"', landing.text)[1]
        assert 'sandbox="allow-scripts allow-same-origin" referrerpolicy="no-referrer"' in landing.text
        assert 'data-measurement-id' not in landing.text
        assert client.get(frame, base_url=origin).status_code == 404
        event = client.get(frame, base_url=event_origin)
        assert event.status_code == 200
        assert f'frame-ancestors {origin};' in event.headers['Content-Security-Policy']
        assert event.headers['Referrer-Policy'] == 'no-referrer'
        assert event.headers['Cache-Control'] == 'no-store'
        assert f'src="{origin}/static/analytics.js?v=2"' in event.text
        assert f'data-event-name="{event_name}"' in event.text
        assert 'PRIVATE-QUOTE' not in event.text and 'test@example.test' not in event.text
        assert f'/analytics-event/{event_name}' not in client.get(response.location, base_url=origin).text
    assert client.get('/analytics-event/quote_checked', base_url=event_origin).status_code == 404
    assert client.get('/', base_url=event_origin).location == origin + '/'
    assert '/analytics-event/generate_lead' not in submit('/contact', '/contact', {}).text
    assert f'data-whatsapp-event-url="{event_origin}/analytics-event/whatsapp_click?' in client.get('/contact', base_url=origin).text


def test_failed_recheck_returns_existing_quote(app, client):
    supplier = app.extensions['beachcomber']
    supplier.quote = Mock(side_effect=[{'quoteRef': 'SAVED', 'roomOptions': []}, SupplierError('Unavailable')])
    location = client.post('/quote', data={**valid_search(), 'csrf_token': csrf(client, '/quote-search')}).location
    response = client.post(location + '/recheck', data={'csrf_token': csrf(client, location)}, follow_redirects=True)
    assert response.request.path == location and 'could not recheck this price' in response.text
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(Quote)) == 1


def test_hidden_resort_hides_its_packages(app, client):
    with app.app_context():
        db.session.get(Resort, 1).published = False
        db.session.commit()
    assert client.get('/packages/1').status_code == 404
    assert client.get('/resorts/mauricia-beachcomber').status_code == 404


def test_invalid_photo_upload_rejected(client):
    signin(client)
    response = client.post('/admin/photos', data={'csrf_token': csrf(client, '/admin/photos'), 'photo': (io.BytesIO(b'<svg onload="alert(1)"></svg>'), 'image.svg')}, content_type='multipart/form-data', follow_redirects=True)
    assert 'Please choose a valid' in response.text


def test_startup_seeds_empty_database_once(tmp_path):
    uri = 'sqlite:///' + (tmp_path / 'fresh.db').as_posix()
    for _ in range(2):
        app = create_app({'SECRET_KEY': 'test-secret', 'SQLALCHEMY_DATABASE_URI': uri, 'RATELIMIT_ENABLED': False})
        with app.app_context():
            assert db.session.query(Resort).count() == 8
            assert db.session.query(Page).filter(Page.slug.startswith('guide-')).count() > 0
            db.session.remove()
            db.engine.dispose()


def test_synced_special_shows_on_home_page(app, client):
    with app.app_context():
        today = datetime.now().date()
        rate = dict(identity='SUPPLIER-HOME', bcReference='Mauricia winter special', country='Mauritius',
                    hotelName='Mauricia Beachcomber Resort & Spa', numberOfNights='7',
                    bookingFromDate=(today-timedelta(days=1)).isoformat(), bookingToDate=(today+timedelta(days=20)).isoformat(),
                    travelToDate=(today+timedelta(days=60)).isoformat(), packages=[{'pricePerPersonZARFrom': 31500}])
        supplier = Mock()
        supplier.key = 'KEY'
        supplier.post.side_effect = [{'lastRatesUpdate': 'today'}, [], {'lastRatesUpdate': 'today', 'beachcomberRates': [rate]}]
        sync_catalogue(supplier)
    html = client.get('/').text
    assert 'R 31 500' in html


def test_rates_import_published_and_stale_prices(app):
    with app.app_context():
        today = datetime.now().date()
        rate = dict(identity='SUPPLIER-1', bcReference='Supplier special', country='Mauritius', hotelName='Mauricia Beachcomber Resort & Spa',
                    numberOfNights='7', bookingFromDate=(today-timedelta(days=1)).isoformat(), bookingToDate=(today+timedelta(days=20)).isoformat(),
                    travelToDate=(today+timedelta(days=60)).isoformat(), packages=[{'pricePerPersonZARFrom': 25000}])
        client = Mock()
        client.key = 'KEY'
        client.post.side_effect = [{'lastRatesUpdate': 'today'}, [], {'lastRatesUpdate': 'today', 'beachcomberRates': [rate]}]
        sync_catalogue(client)
        package = db.session.execute(db.select(Package).where(Package.supplier_identity == 'SUPPLIER-1')).scalar_one()
        assert package.published
        assert current_rate_price(package) == 25000
        package.supplier_updated = datetime.now(timezone.utc) - timedelta(days=3)
        assert current_rate_price(package) is None
        package.title = 'My curated title'
        db.session.commit()
        client.post.side_effect = [{'lastRatesUpdate': 'today'}, []]
        sync_catalogue(client)
        assert current_rate_price(package) == 25000
        assert package.title == 'My curated title'


def test_invalid_image_urls(client):
    from website.admin import valid_image_url
    assert not valid_image_url('javascript:alert(1)')
    assert not valid_image_url('/static/../../private')
    assert valid_image_url('/static/images/resort-1.jpg')


def test_valid_photo_upload_and_delete(app, client):
    from pathlib import Path
    from PIL import Image
    signin(client)
    content = io.BytesIO()
    Image.new('RGB', (16, 16), 'red').save(content, 'PNG')
    content.seek(0)
    response = client.post('/admin/photos', data={'csrf_token': csrf(client, '/admin/photos'),
                           'photo': (content, 'fixture.png')}, content_type='multipart/form-data')
    assert response.status_code == 302
    files = list(Path(app.config['UPLOAD_FOLDER']).glob('*.jpg'))
    assert len(files) == 1
    assert client.post('/admin/photos/' + files[0].name + '/delete', data={'csrf_token': csrf(client, '/admin/photos')}).status_code == 302
    assert not files[0].exists()


def test_photo_folders_list_upload_delete_and_block_traversal(app, client):
    from pathlib import Path
    from PIL import Image
    folder = Path(app.config['UPLOAD_FOLDER']) / 'royal-palm-beachcomber'
    folder.mkdir(parents=True)
    original = folder / 'royal_palm_aerial.jpg'
    Image.new('RGB', (16, 16), 'blue').save(original)
    assert client.get('/admin/photos?folder=royal-palm-beachcomber').status_code == 302
    signin(client)
    listing = client.get('/admin/photos?folder=royal-palm-beachcomber')
    assert listing.status_code == 200
    assert 'Royal Palm Beachcomber' in listing.text
    assert '/static/uploads/royal-palm-beachcomber/royal_palm_aerial.jpg' in listing.text
    assert '1 photographs' in listing.text
    content = io.BytesIO()
    Image.new('RGB', (16, 16), 'red').save(content, 'PNG')
    content.seek(0)
    response = client.post('/admin/photos?folder=royal-palm-beachcomber',
                           data={'csrf_token': csrf(client, '/admin/photos'), 'photo': (content, 'fixture.png')},
                           content_type='multipart/form-data')
    assert response.status_code == 302
    assert 'folder=royal-palm-beachcomber' in response.location
    assert len(list(folder.glob('*.jpg'))) == 2
    assert client.get('/admin/photos?folder=../outside').status_code == 404
    assert client.get('/admin/photos?folder=nonexistent').status_code == 404
    assert client.post('/admin/photos/royal-palm-beachcomber/../outside.jpg/delete',
                       data={'csrf_token': csrf(client, '/admin/photos')}).status_code == 404
    with app.app_context():
        resort = db.session.execute(db.select(Resort).limit(1)).scalar_one()
        resort.image_url = '/static/uploads/royal-palm-beachcomber/royal_palm_aerial.jpg'
        db.session.commit()
    endpoint = '/admin/photos/royal-palm-beachcomber/royal_palm_aerial.jpg/delete'
    client.post(endpoint, data={'csrf_token': csrf(client, '/admin/photos')})
    assert original.exists()
    with app.app_context():
        resort = db.session.execute(db.select(Resort).limit(1)).scalar_one()
        resort.image_url = '/static/images/resort-1.jpg'
        db.session.commit()
    client.post(endpoint, data={'csrf_token': csrf(client, '/admin/photos')})
    assert not original.exists()


@pytest.mark.parametrize('rooms', [[None], [{'packages': 'invalid'}]])
def test_malformed_supplier_rooms_are_rejected(rooms):
    client = BeachcomberClient('KEY', 'agent', 'password')
    client.token = Mock(return_value='TOKEN')
    client.post = Mock(return_value={'quoteRef': 'QR', 'roomOptions': rooms})
    with pytest.raises(SupplierError, match='room information'):
        client.quote(valid_search())
