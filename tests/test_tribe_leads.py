"""Website enquiries (with the client's live quote) are copied to Dirk's TribeTravel account."""
import re
from datetime import datetime, timedelta, timezone

import pytest
import requests

import website.tribe_leads as tribe
from website import create_app
from website.models import Enquiry, Quote, db
from website.seed import seed

TOKEN = 'ttl_5_' + 'a' * 32


class FakeHttp:
    def __init__(self, status=201, error=None):
        self.calls, self.status, self.error = [], status, error

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append({'url': url, 'json': json, 'headers': headers, 'timeout': timeout})
        if self.error:
            raise self.error
        return type('Resp', (), {'status_code': self.status})()


@pytest.fixture
def app(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'SECRET_KEY': 'test-secret', 'SQLALCHEMY_DATABASE_URI': 'sqlite://',
                      'RATELIMIT_ENABLED': False, 'UPLOAD_FOLDER': str(tmp_path / 'uploads')})
    with app.app_context():
        db.create_all()
        seed()
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(tribe, 'secret', lambda app: TOKEN)
    monkeypatch.setattr(tribe, 'requests', type('R', (), {'post': fake.post, 'RequestException': requests.RequestException}))
    return fake


def csrf(client):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get('/contact').text).group(1)


def live_quote(owner):
    now = datetime.now(timezone.utc)
    return Quote(id='q-1', owner=owner, created=now, expires=now + timedelta(hours=1),
                 request={'hotelCode': 'MAU', 'dateDeparture': '2027-03-01', 'dateReturn': '2027-03-08',
                          'departureCity': 'JOHANNESBURG', 'nbrAdults': '2', 'nbrChildren': '1', 'nbrInfants': '0'},
                 result={'hotelName': 'Mauricia Beachcomber', 'quoteRef': 'BC-123',
                         'roomOptions': [{'accomProductName': 'Standard Room', 'roomStatus': 'Currently Available',
                                          'numberOfNights': 7,
                                          'packages': [{'packageDesc': 'Half Board', 'packagePriceZARFrom': '61000',
                                                        'pricePerPersonZARFrom': '30500'},
                                                       {'packageDesc': 'All Inclusive', 'packagePriceZARFrom': '74000'}]}]})


def test_enquiry_goes_to_tribe_with_its_live_quote(app, http):
    client = app.test_client()
    token = csrf(client)
    with client.session_transaction() as s:
        s['quote_owner'] = 'visitor-1'
    with app.app_context():
        db.session.add(live_quote('visitor-1'))
        db.session.commit()
    r = client.post('/contact', data={'csrf_token': token, 'name': 'Test Traveller', 'email': 'traveller@example.test',
                                      'phone': '082 000 0000', 'message': 'TEST please call me', 'consent': 'on',
                                      'quote_id': 'q-1', 'resort': 'Mauricia Beachcomber'})
    assert r.status_code == 302
    assert len(http.calls) == 1
    call = http.calls[0]
    assert call['url'] == 'https://tribetravel.io/leads/in'
    assert call['headers']['Authorization'] == 'Bearer ' + TOKEN
    body = call['json']
    assert body['source'] == 'web' and body['email'] == 'traveller@example.test' and body['phone'] == '082 000 0000'
    assert body['external_id'].startswith('mhp-enquiry-')
    a = body['answers']
    assert a['Live quote'] == 'Mauricia Beachcomber'
    assert a['Travel dates'] == '2027-03-01 to 2027-03-08'
    assert a['Travellers'] == '2 adults, 1 children'
    assert a['Beachcomber quote ref'] == 'BC-123'
    assert 'Half Board R 61 000.00 total (R 30 500.00 pp)' in a['Standard Room']   # the lowest price of the room
    with app.app_context():
        e = db.session.execute(db.select(Enquiry)).scalar_one()
        assert e.tribe_sent_at is not None and e.tribe_result == '201'


def test_failed_send_keeps_the_enquiry_and_retries_once_only(app, http):
    http.status = 503
    client = app.test_client()
    data = {'csrf_token': csrf(client), 'name': 'Test One', 'email': 'one@example.test', 'message': 'TEST', 'consent': 'on'}
    assert client.post('/contact', data=data).status_code == 302          # the visitor never sees Tribe's problem
    with app.app_context():
        e = db.session.execute(db.select(Enquiry)).scalar_one()
        assert e.tribe_sent_at is None and e.tribe_result == '503'
    http.status = 201
    data = {'csrf_token': csrf(client), 'name': 'Test Two', 'email': 'two@example.test', 'message': 'TEST', 'consent': 'on'}
    assert client.post('/contact', data=data).status_code == 302
    sent_ids = [c['json']['external_id'] for c in http.calls]
    assert sent_ids == ['mhp-enquiry-1', 'mhp-enquiry-1', 'mhp-enquiry-2']    # the failed one went with the next
    with app.app_context():
        assert all(e.tribe_sent_at for e in db.session.execute(db.select(Enquiry)).scalars())
        assert tribe.send_pending(app) == (0, 0)                             # nothing is sent twice


def test_network_error_never_breaks_the_enquiry(app, http):
    http.error = requests.ConnectionError('down')
    client = app.test_client()
    data = {'csrf_token': csrf(client), 'name': 'Test', 'email': 't@example.test', 'message': 'TEST', 'consent': 'on'}
    assert client.post('/contact', data=data).status_code == 302
    with app.app_context():
        e = db.session.execute(db.select(Enquiry)).scalar_one()
        assert e.tribe_sent_at is None and e.tribe_result == 'ConnectionError'


def test_no_secret_sends_nothing(app, monkeypatch):
    called = []
    monkeypatch.setattr(tribe, 'secret', lambda app: '')
    monkeypatch.setattr(tribe.requests, 'post', lambda *a, **k: called.append(1))
    client = app.test_client()
    data = {'csrf_token': csrf(client), 'name': 'Test', 'email': 't@example.test', 'message': 'TEST', 'consent': 'on'}
    assert client.post('/contact', data=data).status_code == 302
    assert called == []


def test_secret_file_in_instance(tmp_path, monkeypatch):
    monkeypatch.delenv('TRIBE_LEAD_SECRET', raising=False)
    import importlib
    real = importlib.reload(tribe)
    (tmp_path / 'tribe-lead-secret').write_text(TOKEN + '\n', encoding='ascii')
    assert real.secret(type('A', (), {'instance_path': str(tmp_path)})()) == TOKEN
    assert real.secret(type('A', (), {'instance_path': str(tmp_path / 'none')})()) == ''
