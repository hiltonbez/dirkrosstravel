import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from xml.etree.ElementTree import Element, SubElement, tostring

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user

from . import limiter
from .analytics import production_host
from .beachcomber import CITIES, SupplierError, build_quote_payload
from .featured_offers import featured_offers
from .holiday_collections import COLLECTIONS
from .models import Enquiry, Package, Page, Quote, Resort, db
from .planning import DEPARTURES, PRIORITIES, TRAVELLERS, brief_text, reviewed_tags, shortlist, validate_brief
from .hybrid_content import FAMILY_GUIDE_SLUG, FAMILY_RESORT_NOTES, FLIGHTS_GUIDE_SLUG, GUIDES, VICTORIA_MAURICIA_GUIDE_SLUG
from .seo import canonical_url
from .sales_metrics import count_quote_search

public = Blueprint('public', __name__)


def resorts_query():
    return db.select(Resort).where(Resort.published.is_(True)).order_by(Resort.featured.desc(), Resort.id)


def package_order():
    # Live Beachcomber specials come before generic starter packages.
    return Package.supplier_identity.is_not(None).desc(), Package.featured.desc(), Package.id


@public.get('/')
@public.get('/previews/home-grey', endpoint='home_grey_preview')
def home():
    from .reviews import public_reviews
    resorts = db.session.execute(resorts_query()).scalars().all()
    collection = request.args.get('collection', '')
    query = db.select(Package).join(Resort).where(Package.published.is_(True), Resort.published.is_(True))
    if collection in ('Family', 'Honeymoon', 'Luxury'):
        query = query.where(Package.category == collection)
    else:
        collection = ''
    packages = db.session.execute(query.order_by(*package_order()).limit(3)).scalars().all()
    preview = request.endpoint == 'public.home_grey_preview'
    deals = featured_offers() if not collection and not preview else []
    featured_codes = {deal['resort'].code for deal in deals}
    packages = [item for item in packages if item.resort.code not in featured_codes][:3 - len(deals)]
    response = current_app.make_response(render_template('home_grey_preview.html' if preview else 'home.html',
                           resorts=resorts, packages=packages, cities=CITIES, guides=guide_items()[:3], collection=collection,
                           reviews=public_reviews(), home_endpoint=request.endpoint,
                           featured_deals=deals))
    if preview:
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        response.headers['Cache-Control'] = 'no-store'
    return response


@public.get('/quote-search')
def quote_search():
    resorts = db.session.scalars(resorts_query()).all()
    resort_code = request.args.get('resort')
    values = {'includeAir': '' if request.args.get('flights') == 'no' else 'on'}
    departure = request.args.get('departure', '').strip().upper()
    for field in ('dateDeparture', 'dateReturn'):
        try:
            values[field] = date.fromisoformat(request.args.get(field, '')).isoformat()
        except ValueError:
            pass
    nights = request.args.get('nights', type=int)
    if nights in (5, 7) and values.get('dateDeparture') and not values.get('dateReturn'):
        start = date.fromisoformat(values['dateDeparture'])
        if start <= date.max - timedelta(days=nights):
            values['dateReturn'] = (start + timedelta(days=nights)).isoformat()
    for field, minimum, maximum in (('nbrAdults', 1, 6), ('nbrChildren', 0, 4), ('nbrInfants', 0, 2)):
        count = request.args.get(field, type=int)
        if count is not None and minimum <= count <= maximum:
            values[field] = count
    finder_brief = session.get('planning_brief') if request.args.get('from_finder') == '1' else None
    if finder_brief:
        values.update(nbrAdults=finder_brief['adults'], nbrChildren=finder_brief['children'],
                      nbrInfants=finder_brief['infants'])
        departure = finder_brief['departure'].upper()
        if finder_brief['travel_date']:
            start = date.fromisoformat(finder_brief['travel_date'])
            stay = timedelta(days=finder_brief['nights'])
            if start <= date.max - stay:
                values.update(dateDeparture=start.isoformat(), dateReturn=(start + stay).isoformat())
    if departure in CITIES:
        values['departureCity'] = departure
    if any(resort.code == resort_code for resort in resorts):
        values['hotelCode'] = resort_code
    return render_template('search.html', resorts=resorts, cities=CITIES, values=values,
                           from_finder=bool(finder_brief), confirm_departure=bool(finder_brief and departure not in CITIES))


@public.get('/previews/home-start-options')
def home_start_options_preview():
    response = current_app.make_response(render_template('home_start_options.html'))
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Cache-Control'] = 'no-store'
    return response


@public.get('/previews/mauricia-package')
def mauricia_package_preview():
    from .resort_research import research_for
    resort = db.session.execute(db.select(Resort).where(Resort.code == 'MAU', Resort.published.is_(True))).scalar_one_or_none()
    if not resort:
        abort(404)
    response = current_app.make_response(render_template('package_preview.html', resort=resort, research=research_for(resort)))
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Cache-Control'] = 'no-store'
    return response


@public.get('/previews/mauricia-rooms')
def mauricia_rooms_preview():
    from .resort_research import research_for
    from .resort_media import media_for, room_details
    resort = db.session.execute(db.select(Resort).where(Resort.code == 'MAU', Resort.published.is_(True))).scalar_one_or_none()
    if not resort:
        abort(404)
    research = research_for(resort)
    media = media_for(resort, research)
    response = current_app.make_response(render_template('rooms_preview.html', resort=resort,
        photos=[photo for photo in media if photo['category'] == 'room'],
        plans=[photo for photo in media if photo['category'] == 'plan'], room_details=room_details(resort, research, media)))
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Cache-Control'] = 'no-store'
    return response


def guide_items():
    pages = db.session.execute(db.select(Page).where(Page.published.is_(True), Page.slug.startswith('guide-')).order_by(Page.id)).scalars().all()
    metadata = {slug: (summary, image) for slug, _, summary, image, _ in GUIDES}
    return [dict(page=p, slug=p.slug[6:], summary=metadata.get(p.slug[6:], ('Practical Mauritius planning advice.', 'resort-1.jpg'))[0],
                 image=metadata.get(p.slug[6:], ('', 'resort-1.jpg'))[1]) for p in pages]


@public.get('/guides')
def guides():
    return render_template('guides.html', guides=guide_items())


@public.get('/guides/<slug>')
def guide_detail(slug):
    page = db.session.execute(db.select(Page).where(Page.slug == 'guide-' + slug, Page.published.is_(True))).scalar_one_or_none()
    if not page:
        abort(404)
    family_resorts = []
    if slug == FAMILY_GUIDE_SLUG:
        resorts = db.session.scalars(resorts_query().where(Resort.code.in_(FAMILY_RESORT_NOTES))).all()
        by_code = {resort.code: resort for resort in resorts}
        family_resorts = [(by_code[code], note) for code, note in FAMILY_RESORT_NOTES.items() if code in by_code]
    linked_guides = [g for g in guide_items() if g['page'].id != page.id]
    comparison_resorts = []
    if slug == VICTORIA_MAURICIA_GUIDE_SLUG:
        comparison_resorts = db.session.scalars(resorts_query().where(Resort.code.in_(('VIC', 'MAU')))).all()
    if slug == FAMILY_GUIDE_SLUG:
        linked_guides.sort(key=lambda guide: guide['slug'] != VICTORIA_MAURICIA_GUIDE_SLUG)
    return render_template('guide.html', page=page, guides=linked_guides[:3], comparison_resorts=comparison_resorts,
                           departure_options=CITIES if slug == FLIGHTS_GUIDE_SLUG else (),
                           family_guide=slug == FAMILY_GUIDE_SLUG, family_resorts=family_resorts,
                           package_collections=[(key, item) for key, item in COLLECTIONS.items() if item['guide'] == slug])


@public.route('/resort-finder', methods=['GET', 'POST'])
@limiter.limit('20 per minute')
def resort_finder():
    values = request.form.to_dict() if request.method == 'POST' else session.get('planning_brief', {})
    if request.method == 'POST':
        values['priorities'] = request.form.getlist('priorities')
        try:
            session['planning_brief'] = validate_brief(request.form)
            session.pop('comparison_codes', None)
            return redirect(url_for('public.finder_results'), code=303)
        except ValueError as exc:
            flash(str(exc), 'error')
            return render_template('finder.html', values=values, priorities=PRIORITIES, travellers=TRAVELLERS, departures=DEPARTURES), 400
    return render_template('finder.html', values=values, priorities=PRIORITIES, travellers=TRAVELLERS, departures=DEPARTURES)


@public.get('/resort-finder/results')
def finder_results():
    brief = session.get('planning_brief')
    if not brief:
        return redirect(url_for('public.resort_finder'))
    matches = shortlist(db.session.execute(resorts_query()).scalars().all(), brief)
    return render_template('finder_results.html', matches=matches, brief=brief, priorities=PRIORITIES,
                           travellers=TRAVELLERS, summary=brief_text(brief, [m['resort'] for m in matches]))


def selected_resorts(codes):
    codes = list(dict.fromkeys(codes))
    if len(codes) > 3:
        abort(400, description='Choose up to three Beachcomber resorts.')
    items = db.session.execute(resorts_query()).scalars().all()
    lookup = {r.code: r for r in items}
    if any(code not in lookup for code in codes):
        abort(404)
    return [lookup[code] for code in codes]


@public.get('/compare')
def compare():
    from .resort_research import research_for
    from .resort_research_data import DIRKS_TAKES
    selected = selected_resorts(request.args.getlist('resort'))
    return render_template('compare.html', resorts=db.session.execute(resorts_query()).scalars().all(),
                           selected=selected, priorities=PRIORITIES, tags=reviewed_tags, dirks_takes=DIRKS_TAKES,
                           research_by_code={r.code: research_for(r) for r in selected})


@public.post('/compare/enquire')
def compare_enquire():
    selected = selected_resorts(request.form.getlist('resort'))
    if not selected:
        abort(400, description='Choose at least one resort to discuss.')
    session['comparison_codes'] = [r.code for r in selected]
    return redirect(url_for('public.contact'), code=303)


@public.post('/planning/clear')
def clear_planning():
    session.pop('planning_brief', None)
    session.pop('comparison_codes', None)
    return redirect(url_for('public.resort_finder'), code=303)


@public.get('/packages')
def packages():
    category = request.args.get('category', '')
    search = request.args.get('q', '').strip()[:100]
    slug = next((key for key, item in COLLECTIONS.items() if item['category'] == category), None)
    if slug:
        return redirect(url_for('public.package_collection', slug=slug, **({'q': search} if search else {})), code=301)
    return package_listing(category, search)


@public.get('/packages/<slug>')
def package_collection(slug):
    collection = COLLECTIONS.get(slug)
    if collection is None:
        abort(404)
    return package_listing(collection['category'], request.args.get('q', '').strip()[:100], collection)


@public.get('/packages/seasonal-specials')
def seasonal_specials():
    from .seasonal_offers import CALENDAR_SOURCE, travel_dates
    return render_template('seasonal_specials.html', featured_deals=featured_offers(), stays=travel_dates(),
                           calendar_source=CALENDAR_SOURCE)


def package_listing(category, search, collection=None):
    query = db.select(Package).join(Resort).where(Package.published.is_(True), Resort.published.is_(True))
    if category:
        if category == 'All-Inclusive':
            from .hybrid_content import FACTS
            eligible = [code for code, (_, tags, _) in FACTS.items() if 'all-inclusive' in tags.split(',')]
            query = query.where(db.or_(Package.category == category, Resort.code.in_(eligible)))
        else:
            query = query.where(Package.category == category)
    if search:
        query = query.where(Package.title.ilike('%' + search.replace('%', '').replace('_', '') + '%'))
    items = db.session.execute(query.order_by(*package_order())).scalars().all()
    deals = featured_offers() if not category and not search else []
    featured_codes = {deal['resort'].code for deal in deals}
    return render_template('packages.html', packages=[item for item in items if item.resort.code not in featured_codes],
                           category=category, search=search, featured_deals=deals,
                           collection=collection, collections=COLLECTIONS)


@public.get('/resorts')
def resorts():
    return render_template('resorts.html', resorts=db.session.execute(resorts_query()).scalars().all())


@public.get('/hotels/<slug>', strict_slashes=False)
def legacy_resort(slug):
    aliases = {'mauricia': 'MAU', 'mauricia-beachcomber': 'MAU', 'victoria': 'VIC',
               'trou-aux-biches': 'TAB', 'royal-palm': 'RP', 'canonnier': 'CAN',
               'shandrani': 'SHA', 'paradis': 'PAR', 'dinarobin': 'DIN'}
    code = aliases.get(slug)
    if code:
        resort = db.session.scalar(resorts_query().where(Resort.code == code))
        if resort:
            return redirect(url_for('public.resort_detail', slug=resort.slug), code=301)
    abort(404)


@public.get('/resorts/<slug>')
def resort_detail(slug):
    resort = db.session.execute(db.select(Resort).where(Resort.slug == slug, Resort.published.is_(True))).scalar_one_or_none()
    if not resort:
        abort(404)
    from .resort_research import research_for, resort_faqs, similar_resorts, source_date
    from .resort_research_data import DIRKS_TAKES
    from .resort_media import media_for, official_room_plans, room_details, seasonal_photos, supplier_rooms_for
    from .seasonal_offers import travel_dates
    items = db.session.execute(resorts_query()).scalars().all()
    research = research_for(resort)
    packages = db.session.execute(db.select(Package).where(Package.resort_id == resort.id, Package.published.is_(True))
                                  .order_by(Package.featured.desc(), Package.id)).scalars().all()
    media = media_for(resort, research)
    floor_plans = official_room_plans(resort.code, current_app.config['UPLOAD_FOLDER'])
    supplier_rooms = supplier_rooms_for(resort.code)
    if research and resort.code == 'SHA':
        research['caution'] = research['caution'].replace(
            'Rooftop Deluxe sharing requires children aged 12+.',
            'Confirm Rooftop Room occupancy with Dirk before choosing it.',
        )
    offers = travel_dates(resort)
    price_cache = current_app.extensions['seasonal_offers']
    for offer in offers:
        offer['price'] = price_cache.snapshot(resort.code, offer)
    return render_template('resort.html', resort=resort, resorts=items, cities=CITIES, research=research,
                           dirks_take=DIRKS_TAKES.get(resort.code),
                           packages=packages, alternatives=similar_resorts(resort, items, research),
                           faqs=resort_faqs(research) if research else [], checked=source_date(research) if research else '',
                           media=media, floor_plans=floor_plans, supplier_rooms=supplier_rooms,
                           room_details=room_details(resort, research, media, floor_plans, supplier_rooms),
                           seasonal_offers=offers,
                           seasonal_photos=seasonal_photos(resort, media, len(offers)))


@public.post('/resorts/<slug>/seasonal-prices/<offer_key>')
@limiter.limit('30 per minute; 120 per hour')
def seasonal_price(slug, offer_key):
    from .seasonal_offers import travel_dates
    resort = db.session.execute(db.select(Resort).where(Resort.slug == slug, Resort.published.is_(True))).scalar_one_or_none()
    if not resort:
        abort(404)
    offer = next((row for row in travel_dates(resort) if row['key'] == offer_key), None)
    if not offer:
        abort(404)
    result = current_app.extensions['seasonal_offers'].quote(current_app.extensions['beachcomber'], resort.code, offer)
    response = jsonify(result)
    response.headers['Cache-Control'] = 'no-store'
    return response


@public.get('/packages/<int:item_id>')
def package_detail(item_id):
    package = db.get_or_404(Package, item_id)
    if not package.published or not package.resort.published:
        abort(404)
    return render_template('package.html', package=package, resort=package.resort,
                           resorts=db.session.execute(resorts_query()).scalars().all(), cities=CITIES)


@public.get('/pages/<slug>')
def page(slug):
    if slug.startswith('guide-'):
        return redirect(url_for('public.guide_detail', slug=slug[6:]), code=301)
    page = db.session.execute(db.select(Page).where(Page.slug == slug, Page.published.is_(True))).scalar_one_or_none()
    if not page:
        abort(404)
    from .about_content import ABOUT_SECTIONS
    from .reviews import public_reviews
    return render_template('about.html' if slug == 'about' else 'page.html', page=page,
                           about_defaults=ABOUT_SECTIONS, reviews=public_reviews() if slug == 'about' else None)


def quote_owner():
    if 'quote_owner' not in session:
        session['quote_owner'] = secrets.token_hex(24)
    return session['quote_owner']


@public.post('/quote')
@limiter.limit('6 per minute; 30 per hour')
def search_quote():
    return create_quote(request.form.to_dict())


def create_quote(data, previous=None, *, private_test_user=None):
    resort = db.session.execute(db.select(Resort).where(Resort.code == data.get('hotelCode'), Resort.published.is_(True))).scalar_one_or_none()
    try:
        if not resort:
            raise ValueError('Please select a published resort.')
        build_quote_payload(data)
    except ValueError as exc:
        flash(str(exc), 'error')
        if private_test_user is not None:
            return redirect(url_for('admin.book_pay_test'), code=303)
        return render_template('search.html', resorts=db.session.execute(resorts_query()).scalars().all(),
                               cities=CITIES, values=data), 400
    if previous is None and private_test_user is None:
        count_quote_search()
    try:
        client = current_app.extensions['beachcomber']
        result = (client.public_quote(data) if private_test_user is not None or current_app.config['SELF_SERVICE_BOOKING']
                  else client.quote(data, include_flight_options=True, customer=True))
    except SupplierError:
        if previous is not None:
            flash('Beachcomber could not recheck this price. You can change the search or try again shortly.', 'error')
            endpoint = 'public.quote_edit' if quote_expired(previous) else 'public.quote_result'
            return redirect(url_for(endpoint, quote_id=previous.id), code=303)
        if private_test_user is not None:
            flash('Beachcomber could not check this price. Please try again shortly.', 'error')
            return redirect(url_for('admin.book_pay_test', hotelCode=data['hotelCode'], dateDeparture=data['dateDeparture'],
                                    nbrAdults=data['nbrAdults']), code=303)
        return render_template('quote_unavailable.html', values=data, resort=resort, cities=CITIES,
                               resorts=db.session.execute(resorts_query()).scalars().all()), 503
    if previous is not None:
        result = {**result, 'recheck': comparable_quote_price(previous.result, result)}
    if private_test_user is not None:
        result = {**result, 'private_test_user': private_test_user}
    timestamp = datetime.now(timezone.utc)
    item = Quote(id=str(uuid.uuid4()), owner=quote_owner(), request={key: value for key, value in data.items() if key != 'csrf_token'},
                 result=result, expires=timestamp + timedelta(hours=1))
    db.session.add(item)
    db.session.commit()
    if private_test_user is None and production_host():
        session['analytics_quote_completed'] = item.id
    return redirect(url_for('public.quote_result', quote_id=item.id))


def quote_price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and 0 < amount < 100000000 else None


@public.app_template_filter('quoted_rand')
def quoted_rand(value):
    amount = quote_price(value)
    return f'R {amount:,.2f}' if amount is not None else ''


@public.app_template_filter('flight_local_time')
def flight_local_time(value):
    if not value:
        return ''
    try:
        return datetime.fromisoformat(str(value)).strftime('%d %b %Y, %H:%M')
    except ValueError:
        return str(value)


def available_quote_option(result):
    best = None
    for index, room in enumerate(result.get('roomOptions', [])):
        if room.get('roomStatus') != 'Currently Available' or not room.get('accomProductName'):
            continue
        for package in room.get('packages', []):
            amount = quote_price(package.get('packagePriceZARFrom'))
            if amount is not None and package.get('packageDesc') and (best is None or amount < best['total']):
                best = dict(index=index, total=amount, room=room['accomProductName'], meal=package['packageDesc'],
                            per_person=quote_price(package.get('pricePerPersonZARFrom')))
    return best


def room_price_totals(rooms):
    return [min((total for package in room.get('packages', [])
                 if (total := quote_price(package.get('packagePriceZARFrom'))) is not None),
                default=None) for room in rooms]


def comparable_quote_price(original, refreshed):
    def totals(result):
        options = {}
        for room in result.get('roomOptions', []):
            room_name = ' '.join(str(room.get('accomProductName') or '').casefold().split())
            status = str(room.get('roomStatus') or '').casefold()
            if not room_name or any(word in status for word in ('unavailable', 'sold out', 'closed', 'not available')):
                continue
            for package in room.get('packages', []):
                meal = ' '.join(str(package.get('packageDesc') or '').casefold().split())
                key = room_name, meal
                if not meal:
                    continue
                amount = quote_price(package.get('packagePriceZARFrom'))
                if amount is None:
                    continue
                options[key] = None if key in options else (amount, room['accomProductName'], package['packageDesc'])
        return options

    old, new = totals(original), totals(refreshed)
    matched = [key for key in old.keys() & new.keys() if old[key] is not None and new[key] is not None]
    if not matched:
        return {}
    key = min(matched, key=lambda item: (new[item][0], item))
    before = old[key][0]
    after, room, meal = new[key]
    change = 'unchanged' if after == before else 'increased' if after > before else 'decreased'
    return dict(before=f'{before:,.2f}', after=f'{after:,.2f}', room=room, meal=meal, change=change)


def owned_quote(quote_id, *, allow_expired=False):
    item = db.get_or_404(Quote, quote_id)
    test_user = item.result.get('private_test_user')
    if item.owner != session.get('quote_owner') or (test_user is not None and test_user != current_user.get_id()):
        abort(404)
    if not allow_expired and quote_expired(item):
        abort(400, description='This quote has expired. Please search again for current prices.')
    return item


def quote_expired(item):
    expiry = item.expires.replace(tzinfo=timezone.utc) if item.expires.tzinfo is None else item.expires
    return expiry <= datetime.now(timezone.utc)


@public.get('/quotes/<quote_id>')
def quote_result(quote_id):
    from .resort_media import quote_room_galleries

    quote = owned_quote(quote_id)
    checked = quote.created if quote.created.tzinfo else quote.created.replace(tzinfo=timezone.utc)
    checked = checked.astimezone(ZoneInfo('Africa/Johannesburg'))
    analytics_event = None
    if request.method == 'GET' and production_host() and session.get('analytics_quote_completed') == quote_id:
        session.pop('analytics_quote_completed')
        analytics_event = 'quote_checked'
    rooms = quote.result.get('roomOptions', [])
    return render_template('quote.html', quote=quote, result=quote.result, checked=checked,
                           analytics_event=analytics_event,
                           booking_enabled=booking_enabled(quote),
                           room_totals=room_price_totals(rooms),
                           room_galleries=quote_room_galleries(quote.request.get('hotelCode'), rooms,
                                                              current_app.config['UPLOAD_FOLDER']),
                           featured_option=available_quote_option(quote.result))


@public.get('/quotes/<quote_id>/edit')
def quote_edit(quote_id):
    quote = owned_quote(quote_id, allow_expired=True)
    if quote.result.get('private_test_user') is not None:
        return redirect(url_for('admin.book_pay_test', hotelCode=quote.request['hotelCode'],
                                dateDeparture=quote.request['dateDeparture'], nbrAdults=quote.request['nbrAdults']))
    return render_template('search.html', resorts=db.session.scalars(resorts_query()).all(), cities=CITIES,
                           values=quote.request, room_options_quote=None if quote_expired(quote) else quote)


@public.post('/quotes/<quote_id>/recheck')
@limiter.limit('3 per minute; 15 per hour')
def quote_recheck(quote_id):
    quote = owned_quote(quote_id, allow_expired=True)
    return create_quote(quote.request, previous=quote, private_test_user=quote.result.get('private_test_user'))


def booking_enabled(quote):
    test_user = quote.result.get('private_test_user')
    if test_user is not None:
        return test_user == current_user.get_id()
    return current_app.config['SELF_SERVICE_BOOKING']


@public.route('/contact', methods=['GET', 'POST'])
@limiter.limit('10 per minute')
def contact():
    values = request.form.to_dict() if request.method == 'POST' else request.args.to_dict()
    brief = session.get('planning_brief')
    compared = selected_resorts([code for code in session.get('comparison_codes', [])
                                if db.session.execute(db.select(Resort).where(Resort.code == code, Resort.published.is_(True))).scalar_one_or_none()])
    planning_summary = brief_text(brief, compared or [m['resort'] for m in shortlist(db.session.execute(resorts_query()).scalars().all(), brief)]) if brief else ('Resorts to discuss: ' + ', '.join(r.name for r in compared) if compared else '')
    if request.method == 'POST':
        name, email = values.get('name', '').strip(), values.get('email', '').strip()
        message = values.get('message', '').strip()
        phone = values.get('phone', '').strip()
        quote_id = values.get('quote_id') or None
        quote = owned_quote(quote_id, allow_expired=True) if quote_id else None
        errors = {}
        if not name or len(name) > 120:
            errors['name'] = 'Enter your name using up to 120 characters.'
        if len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
            errors['email'] = 'Enter a valid email address, such as name@example.com.'
        if len(phone) > 40:
            errors['phone'] = 'Enter a phone number using up to 40 characters.'
        if len(message) > 5000:
            errors['message'] = 'Shorten your message to 5,000 characters or fewer.'
        elif not message and not (quote or planning_summary):
            errors['message'] = 'Tell Dirk what you’d like help with.'
        if values.get('consent') != 'on':
            errors['consent'] = 'Tick the box to allow Dirk to contact you about this enquiry.'
        if errors:
            return render_template('contact.html', values=values, planning_summary=planning_summary, errors=errors), 400
        if not message and quote:
            message = 'Please follow up on my attached quote.'
        enquiry_message = '\n\n'.join(part for part in (message, planning_summary) if part)
        db.session.add(Enquiry(name=name, email=email, phone=phone,
                               resort=values.get('resort', '')[:180], message=enquiry_message, quote_id=quote_id))
        db.session.commit()
        from .tribe_leads import send_later
        send_later(current_app._get_current_object())
        session.pop('planning_brief', None)
        session.pop('comparison_codes', None)
        if production_host():
            session['analytics_enquiry_completed'] = True
        return redirect(url_for('public.enquiry_received'))
    return render_template('contact.html', values=values, planning_summary=planning_summary)


@public.get('/enquiry-received')
def enquiry_received():
    completed = request.method == 'GET' and production_host() and session.pop('analytics_enquiry_completed', False)
    return render_template('received.html', analytics_event='generate_lead' if completed else None)


@public.get('/sitemap.xml')
def sitemap():
    root = Element('urlset', xmlns='http://www.sitemaps.org/schemas/sitemap/0.9')
    urls = [url_for('public.' + endpoint) for endpoint in
            ('home', 'packages', 'seasonal_specials', 'resorts', 'resort_finder', 'compare', 'guides')]
    urls += [url_for('public.package_collection', slug=slug) for slug in COLLECTIONS]
    urls += [url_for('public.resort_detail', slug=r.slug) for r in db.session.execute(resorts_query()).scalars()]
    urls += [url_for('public.package_detail', item_id=p.id) for p in
             db.session.execute(db.select(Package).join(Resort).where(Package.published.is_(True), Resort.published.is_(True))).scalars()]
    for page in db.session.execute(db.select(Page).where(Page.published.is_(True))).scalars():
        urls.append(url_for('public.guide_detail', slug=page.slug[6:]) if page.slug.startswith('guide-')
                    else url_for('public.page', slug=page.slug))
    for location in dict.fromkeys(urls):
        SubElement(SubElement(root, 'url'), 'loc').text = canonical_url(location)
    return Response(tostring(root, encoding='utf-8', xml_declaration=True), mimetype='application/xml')


@public.get('/robots.txt')
def robots():
    return Response('User-agent: *\nDisallow: /admin\nDisallow: /quotes/\nDisallow: /payment-result/\nSitemap: '
                    + canonical_url(url_for('public.sitemap')) + '\n', mimetype='text/plain')


@public.get('/favicon.ico')
def favicon():
    return current_app.send_static_file('images/mauritius-favicon.ico')
