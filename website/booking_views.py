"""Customer booking review for the tokenless Beachcomber journey."""

from collections import Counter
from datetime import date

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError

from . import limiter
from .beachcomber import SupplierError
from .models import BookingJourney, db
from .views import owned_quote


booking = Blueprint('booking', __name__, url_prefix='/quotes/<quote_id>/booking')


def booking_quote(quote_id):
    if not current_app.config['SELF_SERVICE_BOOKING']:
        abort(404)
    quote = owned_quote(quote_id)
    if quote.result.get('public_booking') is not True:
        abort(404)
    return quote


def booking_page(quote, step, **values):
    return render_template('booking_review.html', quote=quote, step=step, **values)


def return_to_booking(quote_id):
    return redirect(url_for('booking.review', quote_id=quote_id), code=303)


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
    if db.session.get(BookingJourney, quote_id):
        return return_to_booking(quote_id)
    room = selected(quote.result.get('roomOptions', []), request.form.get('room'))
    reference = room.get('roomObjRef')
    if not reference or room.get('roomStatus') != 'Currently Available':
        abort(400, description='Choose an available room.')
    refs = {'quoteRequestObjRef': quote.result['quoteRef'], 'accomObjRef': reference}
    try:
        passengers = supplier('/getPassengers', refs).get('passengers')
        if (not isinstance(passengers, list) or len(passengers) != sum(party(quote).values())
                or any(not isinstance(p, dict) or not p.get('psObjRefName') or not p.get('psReqPaxRef') for p in passengers)):
            raise SupplierError('Beachcomber returned incomplete traveller details.')
    except SupplierError:
        flash('We could not load the traveller details. Try again or ask Dirk about the quote.', 'error')
        return redirect(url_for('public.quote_result', quote_id=quote_id), code=303)
    # Keep supplier references and any offer flags server-side. The user supplies the personal details.
    fields = ('psObjRefName', 'psReqPaxRef', 'psIsBride', 'psIsGroom', 'psWeddingDate')
    details = {'refs': refs, 'room_name': room.get('accomProductName', 'Room option'), 'prices': room.get('packages', []),
               'passengers': [{field: passenger[field] for field in fields if field in passenger} for passenger in passengers]}
    db.session.add(BookingJourney(quote_id=quote_id, phase='passengers', details=details))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if not db.session.get(BookingJourney, quote_id):
            raise
    return return_to_booking(quote_id)


def load_journey(quote_id):
    quote = booking_quote(quote_id)
    return quote, db.get_or_404(BookingJourney, quote_id)


def transition(journey, expected, next_phase, details):
    claim = db.session.execute(BookingJourney.__table__.update().where(
        BookingJourney.quote_id == journey.quote_id, BookingJourney.phase == expected,
    ).values(phase=next_phase, details=details))
    changed = claim.rowcount == 1
    db.session.commit()
    return changed


@booking.get('')
def review(quote_id):
    quote, journey = load_journey(quote_id)
    return booking_page(quote, journey.phase, details=journey.details)


@booking.post('/passengers')
@limiter.limit('8 per minute')
def passengers(quote_id):
    quote, journey = load_journey(quote_id)
    if journey.phase != 'passengers':
        return return_to_booking(quote_id)
    details = journey.details
    try:
        people = passenger_details(quote, details['passengers'], request.form)
    except ValueError as exc:
        flash(str(exc), 'error')
        return booking_page(quote, 'passengers', details=details, values=request.form), 400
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
    transition(journey, 'saving', 'meals', {**details, 'plans': meal_plans})
    return return_to_booking(quote_id)


@booking.post('/meal-plan')
@limiter.limit('8 per minute')
def meal_plan(quote_id):
    quote, journey = load_journey(quote_id)
    if journey.phase != 'meals':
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
    transition(journey, 'summarising', 'review', {**details, 'summary': view, 'refs': refs, 'plan_name': plan['mealPlanDesc']})
    return return_to_booking(quote_id)
