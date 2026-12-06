"""6 Dec 2026: SEO fixes (titles, descriptions, picture descriptions, business details, the preview address) and the
TribeTravel AI Concierge chat on the public pages."""
import json
import re

import pytest

from website import create_app
from website.models import Resort, Setting, User, db
from website.seed import seed
from website.seo import meta_clip, resort_seo_title

PUBLIC = 'mauritiusholidaypackages.co.za'


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv('TRIBE_CHAT_AGENCY', raising=False)
    app = create_app({'TESTING': True, 'SECRET_KEY': 'test-secret', 'SQLALCHEMY_DATABASE_URI': 'sqlite://',
                      'RATELIMIT_ENABLED': False, 'UPLOAD_FOLDER': str(tmp_path / 'uploads')})
    with app.app_context():
        db.create_all()
        seed()
        from website.hybrid_content import setup_hybrid
        setup_hybrid()
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def get(app, path, host=PUBLIC):
    return app.test_client().get(path, base_url=f'https://{host}')


def title(html):
    return re.search(r'<title>(.*?)</title>', html, re.S).group(1).strip()


def description(html):
    return re.search(r'<meta name="description" content="([^"]*)"', html).group(1)


def test_the_preview_address_sends_google_to_the_public_domain(app):
    r = get(app, '/packages?category=Family', host='dirkrosstravel.aifundi.io')
    assert r.status_code == 301
    assert r.headers['Location'] == f'https://{PUBLIC}/packages?category=Family'
    assert get(app, '/', host=PUBLIC).status_code == 200


@pytest.mark.parametrize('path', ['/', '/packages', '/packages/family', '/packages/all-inclusive', '/packages/luxury',
                                  '/packages/honeymoon', '/packages/seasonal-specials', '/resorts', '/guides', '/compare'])
def test_titles_fit_google(app, path):
    html = get(app, path).get_data(as_text=True)
    t = title(html).replace('&amp;', '&')
    assert 30 <= len(t) <= 60, (path, t, len(t))
    assert len(description(html)) <= 160


def test_every_resort_page_title_and_description_fit(app):
    with app.app_context():
        slugs = [r.slug for r in db.session.execute(db.select(Resort)).scalars()]
    assert len(slugs) == 8
    for slug in slugs:
        html = get(app, f'/resorts/{slug}').get_data(as_text=True)
        t = title(html).replace('&amp;', '&')
        assert 30 <= len(t) <= 60 and 'Mauritius' in t, (slug, t)
        assert len(description(html).replace('&amp;', '&')) <= 160, slug


def test_resort_title_helper():
    assert resort_seo_title('Mauricia Beachcomber Resort & Spa') == 'Mauricia Beachcomber Mauritius Packages | Dirk Ross'
    assert resort_seo_title('Trou aux Biches Beachcomber Golf Resort & Spa') == 'Trou aux Biches Beachcomber Mauritius Packages | Dirk Ross'
    assert len(resort_seo_title('Royal Palm Beachcomber Luxury')) <= 60


def test_meta_clip_cuts_at_a_word():
    assert meta_clip('short text') == 'short text'
    long = 'word ' * 60
    out = meta_clip(long)
    assert len(out) <= 155 and out.endswith('word…')


def test_home_tells_google_about_the_business(app):
    html = get(app, '/').get_data(as_text=True)
    blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
    agency = next(n for b in blocks for n in b.get('@graph', []) if n.get('@type') == 'TravelAgency')
    assert agency['address']['addressLocality'] == 'Johannesburg' and agency['address']['addressCountry'] == 'ZA'
    assert 'Fourways' in agency['areaServed'] and agency['logo'].startswith('https://')
    assert 'alt="Turquoise lagoon and white beach in Mauritius"' in html


def test_resort_cards_and_room_photos_are_described(app):
    html = get(app, '/compare').get_data(as_text=True)
    assert not re.search(r'<img [^>]*card[^>]*alt=""', html)
    with app.app_context():
        slug = db.session.execute(db.select(Resort.slug)).scalars().first()
    page = get(app, f'/resorts/{slug}').get_data(as_text=True)
    assert 'alt="" width="600" height="400" loading="lazy"' not in page


def test_concierge_chat_on_public_pages_with_its_security_policy(app):
    r = get(app, '/')
    html = r.get_data(as_text=True)
    assert 'src="https://tribetravel.io/static/js/quote-chat.js?v=2" data-agency="flight-centre-independent"' in html
    assert 'tribe-chat.css' in html and 'whatsapp-link with-chat' in html
    csp = r.headers['Content-Security-Policy']
    assert re.search(r"script-src [^;]*https://tribetravel\.io", csp)
    assert re.search(r"connect-src [^;]*https://tribetravel\.io", csp)


def test_no_chat_on_admin_or_other_hosts(app):
    assert 'quote-chat.js' not in get(app, '/admin/login').get_data(as_text=True)
    assert 'quote-chat.js' not in get(app, '/', host='localhost').get_data(as_text=True)


def test_chat_can_be_switched_off(app, monkeypatch):
    monkeypatch.setenv('TRIBE_CHAT_AGENCY', '')
    r = get(app, '/')
    assert 'quote-chat.js' not in r.get_data(as_text=True)
    assert 'tribetravel.io' not in r.headers['Content-Security-Policy']


def test_chat_styles_cover_the_concierge_extras():
    from pathlib import Path
    css = (Path(__file__).resolve().parent.parent / 'static' / 'tribe-chat.css').read_text(encoding='utf-8')
    for cls in ('.ttc-root', '.ttc-panel', '.ttc-msg', '.ttc-wa', '.ttc-card', '.ttc-launch'):
        assert cls in css, cls
