from datetime import date, timedelta
import json
import re
from unittest.mock import Mock, patch

import pytest
from werkzeug.datastructures import MultiDict

from website import create_app
from website.beachcomber import SupplierError
from website.featured_offers import SETTING_KEY, refresh_offers
from website.hybrid_content import setup_hybrid
from website.models import Enquiry, Page, Resort, Setting, User, db
from website.planning import reviewed_tags, shortlist, validate_brief
from website.seed import seed


@pytest.fixture
def hybrid():
    app = create_app({'TESTING': True, 'SECRET_KEY': 'hybrid-test', 'SQLALCHEMY_DATABASE_URI': 'sqlite://', 'RATELIMIT_ENABLED': False})
    with app.app_context():
        db.create_all()
        seed()
        setup_hybrid()
        admin = User(email='hybrid@example.test')
        admin.set_password('Hybrid-test-password-only')
        db.session.add(admin)
        db.session.commit()
    return app


def token(client, path):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(1)


def form():
    return MultiDict(dict(traveller='family', priorities=['family', 'beach'], adults='2', children='2', infants='0',
                          budget='80000', budget_basis='Total party', travel_date='', nights='7', departure='Johannesburg'))


@pytest.mark.parametrize('path', ['/', '/resort-finder', '/compare', '/compare?resort=VIC&resort=MAU', '/guides',
                                  '/guides/meal-plans', '/guides/family-rooms', '/quote-search', '/sitemap.xml', '/robots.txt'])
def test_hybrid_routes(hybrid, path):
    assert hybrid.test_client().get(path).status_code == 200


def test_old_hotel_links_redirect_to_current_published_resorts(hybrid):
    client = hybrid.test_client()
    for alias in ('mauricia-beachcomber', 'victoria', 'trou-aux-biches', 'royal-palm', 'canonnier', 'shandrani'):
        response = client.get(f'/hotels/{alias}', follow_redirects=True)
        assert len(response.history) == 1 and response.history[0].status_code == 301
        assert response.status_code == 200 and response.request.path.startswith('/resorts/')
    assert client.get('/hotels/unknown').status_code == 404
    with hybrid.app_context():
        resort = db.session.scalar(db.select(Resort).where(Resort.code == 'VIC'))
        resort.published = False
        db.session.commit()
    assert client.get('/hotels/victoria').status_code == 404


def test_public_seo_contract_and_redirects(hybrid):
    client = hybrid.test_client()
    origin = 'https://mauritiusholidaypackages.co.za'
    assert client.get('/packages/?q=beach', base_url=origin).location == origin + '/packages?q=beach'
    assert client.get('/packages?category=Golf', base_url='https://www.mauritiusholidaypackages.co.za').location == (
        origin + '/packages?category=Golf')
    assert client.get('/not-a-page/', base_url=origin).status_code == 404
    assert client.get('/admin/', base_url=origin).status_code == 302
    with hybrid.app_context():
        db.session.add(Setting(key='google_site_verification', value='test-verification-token'))
        db.session.commit()
    home = client.get('/', base_url=origin).text
    assert 'fetchpriority="high"' in home and 'mauritius-hero-800.webp' in home
    hero_image = client.get('/static/images/mauritius-hero-800.webp')
    assert hero_image.mimetype == 'image/webp'
    assert hero_image.cache_control.public and hero_image.cache_control.max_age == 3600
    assert 'name="google-site-verification" content="test-verification-token"' in home
    assert 'planning.js' not in home and 'planning.js' in client.get('/resort-finder').text
    assert '"@type": "TravelAgency"' in home and '"@type": "WebSite"' in home
    sitemap = client.get('/sitemap.xml', base_url=origin)
    assert sitemap.mimetype == 'application/xml'
    paths = [path.removeprefix(origin) for path in re.findall(r'<loc>([^<]+)</loc>', sitemap.text)]
    titles, descriptions = set(), set()
    assert len(paths) == len(set(paths))
    assert sum(path.startswith('/resorts/') for path in paths) == 8
    for path in paths:
        response = client.get(path, base_url=origin)
        assert response.status_code == 200 and 'noindex' not in response.headers.get('X-Robots-Tag', '')
        assert f'<link rel="canonical" href="{origin}{path}">' in response.text
        assert response.text.count('property="og:title"') == 1
        assert response.text.count('<h1') == 1
        titles.add(re.search(r'<title>([^<]+)</title>', response.text)[1])
        descriptions.add(re.search(r'<meta name="description" content="([^"]+)"', response.text)[1])
    assert len(titles) == len(descriptions) == len(paths)
    robots = client.get('/robots.txt', base_url=origin)
    assert robots.mimetype == 'text/plain' and f'Sitemap: {origin}/sitemap.xml' in robots.text
    assert 'Disallow: /payment-result/' in robots.text and '/static/' not in robots.text


def test_analytics_only_loads_on_public_production_pages(hybrid):
    client = hybrid.test_client()
    origin = 'https://mauritiusholidaypackages.co.za'
    public = client.get('/packages?example=private-value', base_url=origin)
    assert 'data-measurement-id="G-EH495WBJR3"' in public.text
    assert f'data-page-location="{origin}/packages"' in public.text
    assert 'https://www.googletagmanager.com' in public.headers['Content-Security-Policy']
    for path in ('/quote-search', '/contact', '/admin/login', '/previews/home-grey', '/missing-page'):
        response = client.get(path, base_url=origin)
        assert 'analytics.js' not in response.text
        assert 'googletagmanager.com' not in response.headers['Content-Security-Policy']
    assert 'analytics.js' not in client.get('/packages').text


def test_home_search_prefills_dates_and_party(hybrid):
    client = hybrid.test_client()
    homepage = client.get('/').text
    hero = homepage.split('specialist-hero"', 1)[1].split('</section>', 1)[0]
    trip_search = homepage.split('id="trip-search"', 1)[1].split('</section>', 1)[0]
    assert 'Mauritius, <em>made yours.</em>' in hero
    assert 'href="tel:+27824475370"' in homepage.split('aria-labelledby="meet-dirk-heading"', 1)[1].split('</section>', 1)[0]
    assert 'home-search-trust' not in trip_search
    assert 'action="/quote-search"' in trip_search
    start = date.today() + timedelta(days=30)
    end = start + timedelta(days=7)
    response = client.get('/quote-search', query_string={
        'departure': 'durban', 'dateDeparture': start.isoformat(), 'dateReturn': end.isoformat(),
        'nbrAdults': '3', 'nbrChildren': '2', 'nbrInfants': '99',
    })
    assert 'value="DURBAN" selected' in response.text
    assert f'value="{start.isoformat()}"' in response.text and f'value="{end.isoformat()}"' in response.text
    assert 'name="nbrAdults" min="1" max="6" value="3"' in response.text
    assert 'name="nbrChildren" min="0" max="4" value="2"' in response.text
    assert 'name="nbrInfants" min="0" max="2" value="0"' in response.text
    duration_quote = client.get('/quote-search', query_string={'dateDeparture': start.isoformat(), 'nights': 7})
    assert f'value="{end.isoformat()}"' in duration_quote.text
    custom_end = (start + timedelta(days=9)).isoformat()
    custom_quote = client.get('/quote-search', query_string={
        'dateDeparture': start.isoformat(), 'nights': 7, 'dateReturn': custom_end, 'flights': 'no',
    })
    assert f'value="{custom_end}"' in custom_quote.text
    assert '<option value="off" selected>' in custom_quote.text


def test_packages_handoff_keeps_resort_and_flight_choice(hybrid):
    client = hybrid.test_client()
    packages = client.get('/packages').text
    assert '<title>Mauritius Holiday Deals from South Africa | Dirk Ross</title>' in packages  # shortened for Google, 6 Dec 2026
    assert 'href="/quote-search?flights=no"' in packages
    assert 'href="/quote-search?resort=VIC"' in packages
    assert 'href="/guides/mauritius-packages-with-flights"' in packages
    assert 'href="/packages/family"' in packages
    assert 'href="/packages/all-inclusive"' in packages
    inclusive = client.get('/packages/all-inclusive').text
    assert 'href="/packages/all-inclusive" aria-current="page"' in inclusive
    for code in ('MAU', 'VIC', 'CAN', 'SHA'):
        assert f'href="/quote-search?resort={code}"' in inclusive
    assert 'href="/quote-search?resort=TAB"' not in inclusive
    assert 'Check all-inclusive meal plans for your dates' in inclusive
    assert client.get('/guides/package-prices').status_code == 200
    assert '<option value="VIC" selected>' in client.get('/quote-search?resort=VIC').text
    assert '<option value="on" selected>Flights + resort</option>' in client.get('/quote-search?resort=VIC').text
    land_only = client.get('/quote-search?flights=no&resort=VIC').text
    assert '<option value="VIC" selected>' in land_only
    assert '<option value="off" selected>Resort only</option>' in land_only
    assert '<option value="on" selected>' not in land_only
    assert 'data-flights-only>Departure city' in land_only
    assert 'value="UNKNOWN"' not in client.get('/quote-search?resort=UNKNOWN').text


def test_flights_guide_prefills_departure_and_appears_in_sitemap(hybrid):
    client = hybrid.test_client()
    path = '/guides/mauritius-packages-with-flights'
    assert 'href="/quote-search?departure=cape+town"' in client.get(path).text
    assert '/guides/mauritius-packages-with-flights' in client.get('/sitemap.xml').text
    assert 'value="CAPE TOWN" selected' in client.get('/quote-search?departure=cape+town').text
    assert 'value="UNKNOWN" selected' not in client.get('/quote-search?departure=unknown').text
    with hybrid.app_context():
        db.session.delete(db.session.scalar(db.select(Page).where(Page.slug == 'guide-mauritius-packages-with-flights')))
        db.session.delete(db.session.get(Setting, 'flights_guide_initialized'))
        db.session.commit()
        setup_hybrid()
    assert client.get(path).status_code == 200


def test_featured_offers_use_persisted_verified_prices_and_hide_expired_cards(hybrid):
    departure = (date.today() + timedelta(days=49)).isoformat()
    returning = (date.today() + timedelta(days=56)).isoformat()
    offer = dict(key='test', label='School holidays', departure=departure, returning=returning, dates='Selected dates')
    supplier = Mock()
    quote = {
        'travelFromDate': departure, 'travelToDate': returning, 'includeAir': True,
        'airGDS': [{'carrier': 'Air Mauritius'}], 'includeTransfers': True,
        'roomOptions': [{'roomStatus': 'Currently Available', 'numberOfNights': '7', 'accomProductName': 'Ocean Room',
                         'packages': [{'packageDesc': 'Half board', 'packagePriceZARFrom': 42000,
                                       'pricePerPersonZARFrom': 21000}]}],
    }
    def check_quote(values):
        if values['hotelCode'] == 'VIC':
            raise SupplierError('No offer for those dates', 'supplier_rejected')
        if values['hotelCode'] == 'SHA':
            room = quote['roomOptions'][0]
            return {**quote, 'roomOptions': [{**room, 'packages': [
                {'packageDesc': 'Half board', 'packagePriceZARFrom': 40000, 'pricePerPersonZARFrom': 20000},
                {'packageDesc': 'All-Inclusive', 'packagePriceZARFrom': 42000, 'pricePerPersonZARFrom': 21000},
            ]}]}
        return quote

    supplier.quote.side_effect = check_quote
    with patch('website.featured_offers.travel_dates', return_value=[offer]), hybrid.app_context():
        assert refresh_offers(supplier) == 3
        assert [call.args[0]['hotelCode'] for call in supplier.quote.call_args_list] == ['VIC', 'MAU', 'SHA', 'TAB']
        supplier.reset_mock()
        client = hybrid.test_client()
        for path in ('/', '/packages', '/packages/seasonal-specials'):
            page = client.get(path).text
            assert page.count('total for 2 adults') == 3
            assert page.count('>Check my dates</a>') == 3 and 'All-Inclusive</li>' in page
            assert 'R 42 000.00' in page and 'Transfers included' in page
            assert f'dateDeparture={departure}' in page
            schemas = [json.loads(block) for block in re.findall(
                r'<script type="application/ld\+json">(.*?)</script>', page, re.S
            )]
            trips = [schema for schema in schemas if schema.get('@type') == 'TouristTrip']
            assert len(trips) == 3
            for trip in trips:
                markup_offer = trip['offers']
                assert markup_offer['price'] == '42000.00'
                assert markup_offer['priceCurrency'] == 'ZAR'
                assert 'availability' not in markup_offer
        supplier.quote.assert_not_called()
        record = db.session.get(Setting, SETTING_KEY)
        offers = json.loads(record.value)
        for item in offers.values():
            item['expires'] = 0
        record.value = json.dumps(offers)
        db.session.commit()
        assert 'total for 2 adults' not in client.get('/packages').text


def test_victoria_mauricia_guide_publishes_on_existing_site(hybrid):
    client = hybrid.test_client()
    path = '/guides/victoria-vs-mauricia-beachcomber'
    with hybrid.app_context():
        guide = db.session.scalar(db.select(Page).where(Page.slug == 'guide-victoria-vs-mauricia-beachcomber'))
        db.session.delete(guide)
        db.session.delete(db.session.get(Setting, 'victoria_mauricia_guide_initialized'))
        db.session.commit()
        setup_hybrid()
        setup_hybrid()
    response = client.get(path)
    assert response.status_code == 200
    assert 'href="/compare?resort=VIC&amp;resort=MAU"' in response.text
    for code in ('VIC', 'MAU'):
        assert f'href="/quote-search?resort={code}"' in response.text
    assert path in client.get('/sitemap.xml').text
    assert f'href="{path}"' in client.get('/guides/family-rooms').text


def test_seasonal_specials_link_to_available_search_dates(hybrid):
    client = hybrid.test_client()
    path = '/packages/seasonal-specials'
    today = date.today()
    departure = (today + timedelta(days=35)).isoformat()
    returning = (today + timedelta(days=42)).isoformat()
    dates = [('past', 'Past break', (today - timedelta(days=10)).isoformat()),
             ('future', 'Next break', departure)]
    with patch('website.seasonal_offers.DEPARTURES', dates):
        page = client.get(path)
    assert page.status_code == 200
    assert 'Next break' in page.text and 'Past break' not in page.text
    assert f'href="/quote-search?dateDeparture={departure}&amp;dateReturn={returning}"' in page.text
    assert 'total for 2 adults' not in page.text
    assert path in client.get('/sitemap.xml').text and f'href="{path}"' in client.get('/packages').text


def test_family_guide_links_to_published_resorts_and_prefills_quote(hybrid):
    client = hybrid.test_client()
    path = '/guides/family-rooms'
    response = client.get(path)
    assert response.status_code == 200
    assert '<title>Mauritius Family Resort and Room Guide | Dirk Ross</title>' in response.text
    assert 'X-Robots-Tag' not in response.headers
    assert path in client.get('/sitemap.xml').text
    assert 'href="/resorts/canonnier-beachcomber#families"' in response.text
    assert 'href="/quote-search?resort=CAN"' in response.text
    assert '<option value="CAN" selected>' in client.get('/quote-search?resort=CAN').text
    assert 'href="/quote-search?flights=no"' in response.text
    assert 'href="/guides/family-rooms"' in client.get('/packages/family').text
    assert 'href="/packages/family"' in response.text
    with hybrid.app_context():
        resort = db.session.scalar(db.select(Resort).where(Resort.code == 'CAN'))
        resort.published = False
        db.session.commit()
    assert 'href="/quote-search?resort=CAN"' not in client.get(path).text


@pytest.mark.parametrize('slug, category', [('family', 'Family'), ('all-inclusive', 'All-Inclusive'),
                                            ('honeymoon', 'Honeymoon'), ('luxury', 'Luxury')])
def test_package_collections_have_dedicated_crawlable_urls(hybrid, slug, category):
    client = hybrid.test_client()
    path = '/packages/' + slug
    response = client.get(path)
    assert response.status_code == 200
    assert 'What to Check Before You Book' in response.text and 'Check Price for Your Dates' in response.text
    assert path in client.get('/sitemap.xml').text
    assert 'X-Robots-Tag' not in response.headers
    assert re.search(r'<link rel="canonical" href="https?://[^"]+' + path + r'">', response.text)
    old = client.get('/packages', query_string={'category': category, 'q': 'Beachcomber'})
    assert old.status_code == 301 and old.location == path + '?q=Beachcomber'
    assert client.get('/packages/1').status_code == 200


def test_finder_enquiry_handoff_private_and_persisted(hybrid):
    client = hybrid.test_client()
    data = form()
    data['csrf_token'] = token(client, '/resort-finder')
    response = client.post('/resort-finder', data=data)
    assert response.status_code == 303
    assert response.location.endswith('/resort-finder/results') and '?' not in response.location
    result = client.get(response.location)
    assert 'Why explore it?' in result.text
    assert result.headers['X-Robots-Tag'] == 'noindex, nofollow'
    assert result.headers['Cache-Control'] == 'no-store'
    assert '80000' not in client.get('/compare?resort=VIC').text
    contact = client.get('/contact')
    assert 'R 80,000 (Total party)' in contact.text
    assert client.post('/contact', data={'csrf_token': token(client, '/contact'), 'name': 'Test Person',
                                        'email': 'person@example.test', 'message': 'Please help with my shortlist.', 'consent': 'on'}).status_code == 302
    with hybrid.app_context():
        enquiry = db.session.execute(db.select(Enquiry)).scalar_one()
        assert 'Budget preference: R 80,000' in enquiry.message
        assert 'Party: 2 adults, 2 children' in enquiry.message
    with client.session_transaction() as session:
        assert 'planning_brief' not in session


def test_finder_quote_handoff_prefills_trip_in_the_same_session(hybrid):
    client = hybrid.test_client()
    start = date.today() + timedelta(days=25)
    data = form()
    for key, value in dict(travel_date=start.isoformat(), nights='9', departure='Cape Town', adults='3', infants='1').items():
        data[key] = value
    data['csrf_token'] = token(client, '/resort-finder')
    results = client.post('/resort-finder', data=data, follow_redirects=True)
    resort = re.search(r'href="/quote-search\?resort=([A-Z]+)&amp;from_finder=1"', results.text).group(1)
    path = f'/quote-search?resort={resort}&from_finder=1'
    quote = client.get(path)
    assert quote.headers['Cache-Control'] == 'no-store'
    assert f'<option value="{resort}" selected>' in quote.text
    assert 'value="CAPE TOWN" selected' in quote.text
    assert f'value="{start.isoformat()}"' in quote.text
    assert f'value="{(start + timedelta(days=9)).isoformat()}"' in quote.text
    assert 'name="nbrAdults" min="1" max="6" value="3"' in quote.text
    assert 'name="nbrChildren" min="0" max="4" value="2"' in quote.text
    assert 'name="nbrInfants" min="0" max="2" value="1"' in quote.text
    assert '80000' not in quote.text
    assert start.isoformat() not in hybrid.test_client().get(path).text
    assert start.isoformat() not in client.get('/quote-search').text


@pytest.mark.parametrize('key,value', [('traveller', 'invalid'), ('budget', '-1'), ('adults', '7'),
                                     ('nights', '0'), ('departure', 'Unknown'), ('travel_date', '2020-01-01'),
                                     ('budget_basis', 'random'), ('priorities', ['family', 'beach', 'spa', 'golf'])])
def test_finder_validates_inputs(key, value):
    data = form()
    if isinstance(value, list):
        data.setlist(key, value)
    else:
        data[key] = value
    with pytest.raises(ValueError):
        validate_brief(data)


def test_family_age_context_and_value_are_not_pricing(hybrid):
    data = form()
    data['traveller'] = 'couple'
    with pytest.raises(ValueError, match='Family'):
        validate_brief(data)
    data['children'], data['traveller'] = '0', 'couple'
    data.setlist('priorities', ['value'])
    with hybrid.app_context():
        resorts = db.session.execute(db.select(Resort)).scalars().all()
        assert shortlist(resorts, validate_brief(data)) == []


def test_source_freshness_drafts_and_closure(hybrid):
    with hybrid.app_context():
        resort = db.session.execute(db.select(Resort).where(Resort.code == 'DIN')).scalar_one()
        data = form()
        data['travel_date'] = '2027-05-20'
        assert shortlist([resort], validate_brief(data)) == []
        data['travel_date'] = ''
        assert shortlist([resort], validate_brief(data))
        resort.planning_tags = 'adults-only,beach'
        assert shortlist([resort], validate_brief(data)) == []
        resort.planning_tags = 'family,beach'
        resort.planning_reviewed = (date.today() - timedelta(days=181)).isoformat()
        assert reviewed_tags(resort) == set()
        assert shortlist([resort], validate_brief(data)) == []
        resort.planning_reviewed = date.today().isoformat()
        resort.published = False
        assert shortlist([resort], validate_brief(data)) == []


def test_comparison_limits_csrf_and_unpublished(hybrid):
    client = hybrid.test_client()
    assert client.get('/compare?resort=VIC&resort=MAU&resort=TAB&resort=DIN').status_code == 400
    assert client.get('/compare?resort=OTHER').status_code == 404
    assert client.post('/compare/enquire', data={'resort': 'VIC'}).status_code == 400
    assert client.post('/resort-finder', data=form()).status_code == 400
    with hybrid.app_context():
        db.session.get(Resort, 1).published = False
        db.session.commit()
    assert client.get('/compare?resort=MAU').status_code == 404
    response = client.post('/compare/enquire', data={'csrf_token': token(client, '/contact'), 'resort': ['VIC', 'TAB']})
    assert response.status_code == 303
    assert 'Victoria Beachcomber' in client.get('/contact').text


def test_guides_hide_drafts_and_setup_preserves_deletions(hybrid):
    client = hybrid.test_client()
    with hybrid.app_context():
        guide = db.session.execute(db.select(Page).where(Page.slug == 'guide-meal-plans')).scalar_one()
        guide.published = False
        resort = db.session.get(Resort, 1)
        resort.advisor_notes = 'My approved note.'
        removed = db.session.execute(db.select(Page).where(Page.slug == 'guide-family-rooms')).scalar_one()
        db.session.delete(removed)
        db.session.commit()
        setup_hybrid()
        assert resort.advisor_notes == 'My approved note.'
    assert client.get('/guides/meal-plans').status_code == 404
    assert client.get('/guides/family-rooms').status_code == 404
    sitemap = client.get('/sitemap.xml').text
    assert '/guides/meal-plans' not in sitemap
    assert '/guides/family-rooms' not in sitemap
    assert '/quotes/' not in sitemap
    assert '/admin' not in sitemap
    assert '/guides/choose-your-resort' in sitemap


def test_admin_can_edit_sourced_facts_and_advisor_notes(hybrid):
    client = hybrid.test_client()
    assert client.post('/admin/login', data={'csrf_token': token(client, '/admin/login'), 'email': 'hybrid@example.test',
                                           'password': 'Hybrid-test-password-only'}).status_code == 302
    data = dict(csrf_token=token(client, '/admin/content/resorts/1/edit'), code='MAU', name='Mauricia Beachcomber',
                slug='mauricia-beachcomber', location='Grand Baie', category='Family', description='Existing description.',
                image_url='/static/images/resort-1.jpg', published='on', planning_tags=['family', 'beach'],
                planning_source='https://www.beachcomber.co.za/', planning_reviewed=date.today().isoformat(),
                advisor_notes='An approved personal note.', consideration='Confirm your room category.')
    assert client.post('/admin/content/resorts/1/edit', data=data).status_code == 302
    assert 'An approved personal note.' in client.get('/resorts/mauricia-beachcomber').text
    data['planning_source'] = 'javascript:alert(1)'
    assert 'Use a public HTTPS source address.' in client.post('/admin/content/resorts/1/edit', data=data).text


def test_results_cannot_be_read_in_another_browser(hybrid):
    client = hybrid.test_client()
    data = form()
    data['csrf_token'] = token(client, '/resort-finder')
    client.post('/resort-finder', data=data)
    assert hybrid.test_client().get('/resort-finder/results').status_code == 302
    assert client.post('/planning/clear', data={'csrf_token': token(client, '/contact')}).status_code == 303
    assert client.get('/resort-finder/results').status_code == 302
