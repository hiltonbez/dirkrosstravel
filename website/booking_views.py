"""Customer booking review for the tokenless Beachcomber journey."""

from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from uuid import uuid4

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError

from . import limiter
from .beachcomber import SupplierError
from .beachcomber_payment import payable_amount
from .models import BookingJourney, PaymentAttempt, db, now
from .payment_views import refresh_status, start_public_checkout, status_check_window_open
from .views import owned_quote, quote_expired


booking = Blueprint('booking', __name__, url_prefix='/quotes/<quote_id>/booking')
EDITABLE_STEPS = ('passengers', 'meals', 'review')


def booking_quote(quote_id, *, allow_expired=False):
    if not current_app.config['SELF_SERVICE_BOOKING']:
        abort(404)
    quote = owned_quote(quote_id, allow_expired=allow_expired)
    if quote.result.get('public_booking') is not True:
        abort(404)
    return quote


def booking_page(quote, step, **values):
    return render_template('booking_review.html', quote=quote, step=step, **values)


def return_to_booking(quote_id):
    return redirect(url_for('booking.review', quote_id=quote_id), code=303)


def room_options(quote_id):
    return redirect(url_for('public.quote_result', quote_id=quote_id, _anchor='room-options'), code=303)


def same_room_draft(journey):
    return (request.form.get('room_revision') or None) == journey.details.get('room_revision')


def traveller_values(form, count):
    lengths = {'psName': 80, 'psSurname': 80, 'psDOB': 10, 'psTitle': 6, 'psGender': 1}
    return {f'{field}-{index}': form.get(f'{field}-{index}', '').strip()[:limit]
            for index in range(count) for field, limit in lengths.items()}


def supplier(path, payload):
    result = current_app.extensions['beachcomber'].post(path, payload)
    if not isinstance(result, dict):
        raise SupplierError('Beachcomber returned an incomplete booking response.')
    return result


def selected(items, index):
    if index is None or not index.isascii() or not index.isdecimal() or len(index) > 4 or int(index) >= len(items):
        abort(400, description='Choose an available option.')
    return items[int(index)]


def party(quote):
    return Counter({kind: int(quote.request.get(field, 0)) for kind, field in
                    [('adult', 'nbrAdults'), ('child', 'nbrChildren'), ('infant', 'nbrInfants')]})


def passenger_details(quote, passengers, form):
    departure = date.fromisoformat(quote.request['dateDeparture'])
    people, ages = [], Counter()
    for index, passenger in enumerate(passengers):
        names = {field: form.get(f'{field}-{index}', '').strip() for field in ('psName', 'psSurname')}
        if any(not name or len(name) > 80 or any(char.isnumeric() for char in name) for name in names.values()):
            raise ValueError('Enter each traveller’s first name and surname as shown on their passport.')
        try:
            birthday = date.fromisoformat(form.get(f'psDOB-{index}', ''))
        except ValueError:
            raise ValueError('Enter a valid birth date for each traveller.') from None
        age = departure.year - birthday.year - ((departure.month, departure.day) < (birthday.month, birthday.day))
        if birthday > date.today() or not 0 <= age <= 120:
            raise ValueError('Enter a valid birth date for each traveller.')
        ages['adult' if age >= 18 else 'child' if age >= 2 else 'infant'] += 1
        title, gender = [form.get(f'{field}-{index}', '') for field in ('psTitle', 'psGender')]
        if title not in ('Mr', 'Mrs', 'Ms', 'Miss', 'Master', 'Dr') or gender not in ('M', 'F'):
            raise ValueError('Choose a title and gender for each traveller.')
        defaults = {field: passenger.get(field, 'N') for field in ('psIsBride', 'psIsGroom')}
        defaults['psWeddingDate'] = passenger.get('psWeddingDate', '')
        defaults.update(psContactNumber='', psFrequentFlyerAirline='', psFrequentFlyerNumber='')
        people.append({**defaults, **names, 'psObjRefName': passenger['psObjRefName'], 'psReqPaxRef': passenger['psReqPaxRef'],
                       'psTitle': title, 'psGender': gender, 'psDOB': birthday.isoformat(), 'psAge': str(age)})
    child_ages = sorted(int(person['psAge']) for person in people if 2 <= int(person['psAge']) < 18)
    quoted_ages = sorted(int(quote.request[f'childAge{index}']) for index in range(1, party(quote)['child'] + 1))
    infant_dates = sorted(person['psDOB'] for person in people if int(person['psAge']) < 2)
    quoted_infants = sorted(quote.request[f'infantDOB{index}'] for index in range(1, party(quote)['infant'] + 1))
    if ages != party(quote) or child_ages != quoted_ages or infant_dates != quoted_infants:
        raise ValueError('The dates of birth must match the traveller ages entered for this quote.')
    return people


@booking.post('/start')
@limiter.limit('8 per minute')
def start(quote_id):
    quote = booking_quote(quote_id)
    journey = db.session.get(BookingJourney, quote_id)
    if journey and journey.phase not in EDITABLE_STEPS:
        return return_to_booking(quote_id)
    room = selected(quote.result.get('roomOptions', []), request.form.get('room'))
    reference = room.get('roomObjRef')
    if not reference or room.get('roomStatus') != 'Currently Available':
        abort(400, description='Choose an available room.')
    refs = {'quoteRequestObjRef': quote.result['quoteRef'], 'accomObjRef': reference}
    previous_step, previous_details = (journey.phase, journey.details) if journey else (None, {})
    if journey:
        if previous_details['refs']['accomObjRef'] == reference:
            return return_to_booking(quote_id)
        if not transition(journey, previous_step, 'selecting_room', previous_details):
            return return_to_booking(quote_id)
    try:
        passengers = supplier('/getPassengers', refs).get('passengers')
        if (not isinstance(passengers, list) or len(passengers) != sum(party(quote).values())
                or any(not isinstance(p, dict) or not p.get('psObjRefName') or not p.get('psReqPaxRef') for p in passengers)):
            raise SupplierError('Beachcomber returned incomplete traveller details.')
    except SupplierError:
        if journey:
            transition(journey, 'selecting_room', previous_step, previous_details)
        flash('We could not load the traveller details. Try again or ask Dirk about the quote.', 'error')
        return room_options(quote_id)
    # Keep supplier references and any offer flags server-side. The user supplies the personal details.
    fields = ('psObjRefName', 'psReqPaxRef', 'psIsBride', 'psIsGroom', 'psWeddingDate')
    details = {'refs': refs, 'room_name': room.get('accomProductName', 'Room option'),
               'room_revision': uuid4().hex,
               'traveller_values': previous_details.get('traveller_values', {}),
               'contact_values': previous_details.get('contact_values', {}),
               'passengers': [{field: passenger[field] for field in fields if field in passenger} for passenger in passengers]}
    if journey:
        transition(journey, 'selecting_room', 'passengers', details)
        return return_to_booking(quote_id)
    db.session.add(BookingJourney(quote_id=quote_id, phase='passengers', details=details))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if not db.session.get(BookingJourney, quote_id):
            raise
    return return_to_booking(quote_id)


def load_journey(quote_id, *, allow_after_booking=False):
    quote = booking_quote(quote_id, allow_expired=allow_after_booking)
    journey = db.get_or_404(BookingJourney, quote_id)
    if quote_expired(quote) and journey.phase not in ('booked', 'booking_unknown', 'creating'):
        abort(400, description='This quote has expired. Please search again for current prices.')
    return quote, journey


def transition(journey, expected, next_phase, details):
    update = BookingJourney.__table__.update().where(
        BookingJourney.quote_id == journey.quote_id, BookingJourney.phase == expected)
    update = update.where(BookingJourney.details['room_revision'].as_string() == journey.details.get('room_revision'))
    claim = db.session.execute(update.values(phase=next_phase, details=details))
    changed = claim.rowcount == 1
    db.session.commit()
    return changed


@booking.get('')
def review(quote_id):
    quote, journey = load_journey(quote_id, allow_after_booking=True)
    details = journey.details
    attempt = payment_attempt(details) if journey.phase == 'booked' else None
    options = payment_choices(details['booking']) if journey.phase == 'booked' and not quote_expired(quote) else {}
    return booking_page(quote, journey.phase, details=details, attempt=attempt, payment_options=options,
                        expired=quote_expired(quote), can_check=attempt is not None and status_check_window_open(attempt))


@booking.post('/room-options')
@limiter.limit('8 per minute')
def back_to_rooms(quote_id):
    _, journey = load_journey(quote_id)
    step = journey.phase
    if step not in EDITABLE_STEPS or not same_room_draft(journey) or request.form.get('back_from') != step:
        return return_to_booking(quote_id)
    details = journey.details
    if step == 'passengers':
        details = {**details, 'traveller_values': traveller_values(request.form, len(details['passengers']))}
    elif step == 'review':
        lengths = {'firstname': 80, 'surname': 80, 'emailAddress': 254, 'mobilePhone': 25}
        details = {**details, 'contact_values': {key: value[:lengths[key]]
                                                  for key, value in contact_fields(request.form).items()}}
    details = {**details, 'room_revision': uuid4().hex}
    return room_options(quote_id) if transition(journey, step, step, details) else return_to_booking(quote_id)


@booking.post('/passengers')
@limiter.limit('8 per minute')
def passengers(quote_id):
    quote, journey = load_journey(quote_id)
    if journey.phase != 'passengers' or not same_room_draft(journey):
        return return_to_booking(quote_id)
    details = journey.details
    try:
        people = passenger_details(quote, details['passengers'], request.form)
    except ValueError as exc:
        flash(str(exc), 'error')
        return booking_page(quote, 'passengers', details=details, values=request.form), 400
    details = {**details, 'traveller_values': traveller_values(request.form, len(people))}
    if not transition(journey, 'passengers', 'saving', details):
        return return_to_booking(quote_id)
    try:
        plans = supplier('/setPassengers', {'quoteRequestObjRef': details['refs']['quoteRequestObjRef'], 'passengers': people}).get('mealPlans')
        if not isinstance(plans, list) or not plans or any(not isinstance(plan, dict) or not plan.get('mealPlanObjRef') for plan in plans):
            raise SupplierError('Beachcomber returned no meal plans.')
    except SupplierError:
        transition(journey, 'saving', 'passengers', details)
        flash('We could not save the traveller details. Try again or ask Dirk about the quote.', 'error')
        return booking_page(quote, 'passengers', details=details, values=request.form), 503
    meal_plans = [{key: plan.get(key) for key in ('mealPlanObjRef', 'mealPlanDesc', 'mealPlanPriceZAR')} for plan in plans]
    transition(journey, 'saving', 'meals', {**details, 'plans': meal_plans, 'lead_surname': people[0]['psSurname']})
    return return_to_booking(quote_id)


@booking.post('/meal-plan')
@limiter.limit('8 per minute')
def meal_plan(quote_id):
    quote, journey = load_journey(quote_id)
    if journey.phase != 'meals' or not same_room_draft(journey):
        return return_to_booking(quote_id)
    details = journey.details
    plan = selected(details['plans'], request.form.get('plan'))
    refs = {**details['refs'], 'mealPlanObjRef': plan['mealPlanObjRef'], 'transferProductRef': quote.result.get('transferProductRef', '')}
    if not transition(journey, 'meals', 'summarising', details):
        return return_to_booking(quote_id)
    try:
        summary = supplier('/getSummary', refs)
        if summary.get('quoteRequestObjRef') != refs['quoteRequestObjRef']:
            raise SupplierError('Beachcomber returned a summary for a different quote.')
        for field in ('roomArrangement', 'passengers', 'flights'):
            entries = summary.get(field, [])
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise SupplierError('Beachcomber returned incomplete trip details.')
        fields = ('hotelName', 'departDate', 'returnDate', 'roomArrangement', 'flights', 'trfProductDesc', 'mealPlan')
        view = {field: summary.get(field) for field in fields}
        view['travellers'] = [' '.join(str(person.get(key, '')) for key in ('psName', 'psSurname')).strip()
                              for person in (summary.get('passengers') or []) if isinstance(person, dict)]
    except SupplierError:
        transition(journey, 'summarising', 'meals', details)
        flash('We could not load the booking summary. Try again or ask Dirk about the quote.', 'error')
        return return_to_booking(quote_id)
    plan_name = plan['mealPlanDesc'] or ''
    transition(journey, 'summarising', 'review', {**details, 'summary': view, 'refs': refs, 'plan_name': plan_name,
                                                 'package_total': summary_total(summary)})
    return return_to_booking(quote_id)


def summary_total(summary):
    if summary.get('onRequest') not in (False, 0, '0', None):
        return None
    try:
        amount = Decimal(str(summary.get('packagePrice')))
        if amount.is_finite() and 0 < amount < 10000000 and amount == amount.quantize(Decimal('0.01')):
            return f'{amount:.2f}'
    except InvalidOperation:
        pass
    return None


def contact_fields(form):
    return {field: form.get(field, '').strip() for field in ('firstname', 'surname', 'emailAddress', 'mobilePhone')}


def booking_contact(form):
    contact = contact_fields(form)
    if any(not contact[field] or len(contact[field]) > 80 or any(char.isnumeric() for char in contact[field])
           for field in ('firstname', 'surname')):
        raise ValueError('Enter your first name and surname.')
    if len(contact['emailAddress']) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', contact['emailAddress']):
        raise ValueError('Enter a valid email address for your booking confirmation.')
    if not re.fullmatch(r'\+?[0-9 ()-]{8,25}', contact['mobilePhone']) or sum(c.isdigit() for c in contact['mobilePhone']) < 8:
        raise ValueError('Enter a valid mobile phone number.')
    return contact


@booking.post('/confirm')
@limiter.limit('5 per minute')
def confirm(quote_id):
    quote, journey = load_journey(quote_id)
    if journey.phase != 'review' or not same_room_draft(journey):
        return return_to_booking(quote_id)
    details = journey.details
    if not details.get('package_total'):
        abort(400, description='A price for this meal plan is unavailable. Ask Dirk to confirm it.')
    try:
        if request.form.get('accept_terms') != 'yes':
            raise ValueError('Accept the booking terms and confirm that you want Beachcomber to create the booking.')
        if request.form.get('accepted_amount') != details['package_total']:
            raise ValueError('Review the current package total before confirming.')
        contact = booking_contact(request.form)
    except ValueError as exc:
        flash(str(exc), 'error')
        return booking_page(quote, 'review', details=details, values=request.form), 400
    details = {**details, 'contact_values': contact}
    if not transition(journey, 'review', 'rechecking', details):
        return return_to_booking(quote_id)
    try:
        summary = supplier('/getSummary', details['refs'])
        if summary.get('quoteRequestObjRef') != details['refs']['quoteRequestObjRef']:
            raise SupplierError('Beachcomber returned a summary for a different quote.')
    except SupplierError:
        transition(journey, 'rechecking', 'review', details)
        flash('Beachcomber could not recheck the price. Please try again shortly.', 'error')
        return booking_page(quote, 'review', details=details, values=request.form), 503
    total = summary_total(summary)
    if total != details['package_total']:
        details = {**details, 'package_total': total}
        transition(journey, 'rechecking', 'review', details)
        flash('The package price or availability changed. Review the updated details before continuing.', 'error')
        return booking_page(quote, 'review', details=details, values=request.form), 409
    if quote_expired(quote):
        transition(journey, 'rechecking', 'review', details)
        abort(400, description='This quote expired during the price check. Please search again.')
    payer = {field: contact[field] for field in ('firstname', 'surname', 'emailAddress')}
    payer['contactNumber'] = contact['mobilePhone']
    details = {**details, 'payer': payer, 'booking_requested_at': now().isoformat()}
    if not transition(journey, 'rechecking', 'creating', details):
        return return_to_booking(quote_id)
    refs = {key: details['refs'][key] for key in ('quoteRequestObjRef', 'accomObjRef', 'mealPlanObjRef')}
    try:
        result = supplier('/createBooking', {**contact, **refs})
        reference = result.get('bookingNumber')
        if not isinstance(reference, str) or not reference.strip() or len(reference) > 64:
            raise SupplierError('Beachcomber did not return a booking reference.')
    except SupplierError:
        transition(journey, 'creating', 'booking_unknown', details)
        return return_to_booking(quote_id)
    fields = ('bookingNumber', 'confirmedStatus', 'accConfirmedStatus', 'airConfirmedStatus', 'transferConfirmedStatus',
              'paymentEligible', 'depositAmount', 'totalAmount', 'depositDueDate', 'totalDueDate')
    booking_result = {field: result.get(field) for field in fields}
    booking_result['priceChanged'] = (payable_amount(booking_result['totalAmount'])
                                      and booking_result['totalAmount'] != details['package_total'])
    booking_result['paymentEligible'] = (booking_result['confirmedStatus'] is True and booking_result['paymentEligible'] is True
                                         and not booking_result['priceChanged'])
    transition(journey, 'creating', 'booked', {'room_name': details['room_name'], 'booking': booking_result,
                                               'payer': payer, 'lead_surname': details['lead_surname'],
                                               'booking_requested_at': details['booking_requested_at']})
    return return_to_booking(quote_id)


def payment_attempt(details):
    return db.session.scalar(db.select(PaymentAttempt).where(PaymentAttempt.booking_number == details['booking']['bookingNumber']))


def payment_choices(result):
    total, deposit = result.get('totalAmount'), result.get('depositAmount')
    if result['paymentEligible'] is not True or not payable_amount(total):
        return {}
    options = {}
    if payable_amount(deposit) and Decimal(deposit) < Decimal(total):
        options['deposit'] = deposit
    options['full'] = total
    return options


@booking.post('/pay')
@limiter.limit('5 per minute')
def pay(quote_id):
    _, journey = load_journey(quote_id)
    if journey.phase != 'booked':
        abort(400, description='Complete your booking before paying.')
    details = journey.details
    option = request.form.get('option')
    result = details['booking']
    if option not in payment_choices(result):
        abort(400, description='Choose an available payment option.')
    try:
        checkout = start_public_checkout(result, option, details['payer'], details['lead_surname'],
                                         retry=request.form.get('retry') == 'yes')
    except (ValueError, SupplierError):
        flash('We could not open online payment. Check the payment status or contact Dirk with your booking reference.', 'error')
        return return_to_booking(quote_id)
    return redirect(checkout, code=303)


@booking.post('/payment-status')
@limiter.limit('8 per minute')
def payment_status(quote_id):
    _, journey = load_journey(quote_id, allow_after_booking=True)
    if journey.phase != 'booked':
        abort(404)
    attempt = payment_attempt(journey.details)
    if attempt is not None and attempt.status == 'Pending':
        refresh_status(attempt)
    return return_to_booking(quote_id)
