"""Send each website enquiry, with the client's live Beachcomber quote, to Dirk's TribeTravel account.

Tribe files it as a new enquiry (Enquiries in Tribe, source "Website"), where Dirk can turn it into a quote.
It uses Tribe's lead address (POST https://tribetravel.io/leads/in) with the agency's own lead secret, read from
TRIBE_LEAD_SECRET or from instance/tribe-lead-secret (kept in the persistent volume, never in Git).

Nothing here ever blocks or breaks the visitor's enquiry: the enquiry is saved on this site first, sending happens
afterwards, and an enquiry that could not be sent is retried with the next one (or with `flask send-tribe-leads`).
Each enquiry carries a fixed external id, so a retry never makes a second enquiry in Tribe.
"""
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import requests

from .models import Enquiry, Quote, db

log = logging.getLogger(__name__)
DEFAULT_URL = 'https://tribetravel.io/leads/in'
TIMEOUT = 10
MAX_ROOMS = 6
RETRY_BATCH = 5
SITE = 'mauritiusholidaypackages.co.za'


def secret(app):
    value = os.getenv('TRIBE_LEAD_SECRET', '').strip()
    if value:
        return value
    path = Path(app.instance_path) / 'tribe-lead-secret'
    try:
        return path.read_text(encoding='ascii').strip()
    except OSError:
        return ''


def _money(value):
    try:
        return f'R {float(value):,.2f}'.replace(',', ' ')
    except (TypeError, ValueError):
        return ''


def quote_lines(quote):
    """The live quote as short labelled lines for the Tribe enquiry (dates, party, rooms with their lowest price)."""
    if quote is None:
        return []
    req, res = quote.request or {}, quote.result or {}
    out = [('Live quote', res.get('hotelName') or req.get('hotelCode') or 'Beachcomber quote')]
    dep = (res.get('travelFromDate') or req.get('dateDeparture') or '')[:10]
    ret = (res.get('travelToDate') or req.get('dateReturn') or '')[:10]
    if dep or ret:
        out.append(('Travel dates', f'{dep} to {ret}'.strip()))
    if req.get('departureCity'):
        out.append(('Flying from', str(req['departureCity'])))
    party = [f"{req.get('nbrAdults') or 0} adults"]
    if str(req.get('nbrChildren') or '0') not in ('', '0'):
        party.append(f"{req['nbrChildren']} children")
    if str(req.get('nbrInfants') or '0') not in ('', '0'):
        party.append(f"{req['nbrInfants']} infants")
    out.append(('Travellers', ', '.join(party)))
    if res.get('quoteRef'):
        out.append(('Beachcomber quote ref', str(res['quoteRef'])))
    created = quote.created.strftime('%d %b %Y %H:%M') if quote.created else ''
    if created:
        out.append(('Quoted on', created + ' UTC (prices must be reconfirmed)'))
    for room in (res.get('roomOptions') or [])[:MAX_ROOMS]:
        prices = [p for p in (room.get('packages') or []) if p.get('packagePriceZARFrom')]
        cheapest = min(prices, key=lambda p: float(p.get('packagePriceZARFrom') or 0), default=None)
        bits = [room.get('roomStatus') or '']
        if room.get('numberOfNights'):
            bits.append(f"{room['numberOfNights']} nights")
        if cheapest:
            bits.append(f"{cheapest.get('packageDesc') or 'from'} {_money(cheapest.get('packagePriceZARFrom'))} total"
                        + (f" ({_money(cheapest.get('pricePerPersonZARFrom'))} pp)" if cheapest.get('pricePerPersonZARFrom') else ''))
        out.append((room.get('accomProductName') or 'Room option', ' · '.join(b for b in bits if b)))
    return out


def payload(enquiry, quote=None):
    answers = {}
    if enquiry.resort:
        answers['Resort'] = enquiry.resort
    for key, value in quote_lines(quote):
        answers[key[:100]] = str(value)[:1000]
    return {'name': enquiry.name, 'email': enquiry.email, 'phone': enquiry.phone, 'message': enquiry.message[:2000],
            'source': 'web', 'form_name': SITE, 'external_id': f'mhp-enquiry-{enquiry.id}', 'answers': answers}


def send(app, enquiry, http=None):
    """Send one enquiry. Returns True when Tribe accepted it (or already had it). Records the outcome on the enquiry."""
    token = secret(app)
    if not token:
        return False
    quote = db.session.get(Quote, enquiry.quote_id) if enquiry.quote_id else None
    url = os.getenv('TRIBE_LEAD_URL', DEFAULT_URL)
    try:
        resp = (http or requests).post(url, json=payload(enquiry, quote), timeout=TIMEOUT,
                                       headers={'Authorization': f'Bearer {token}',
                                                'User-Agent': 'MauritiusHolidayPackages/1.0'})
        ok = resp.status_code in (200, 201)
        enquiry.tribe_result = f'{resp.status_code}'[:120]
    except requests.RequestException as exc:
        ok = False
        enquiry.tribe_result = type(exc).__name__[:120]
    if ok:
        enquiry.tribe_sent_at = datetime.now(timezone.utc)
    else:
        log.warning('TribeTravel did not take enquiry %s: %s', enquiry.id, enquiry.tribe_result)
    db.session.commit()
    return ok


def send_pending(app, limit=RETRY_BATCH, http=None):
    """Send enquiries not yet in Tribe, oldest first. Returns (sent, tried)."""
    if not secret(app):
        return 0, 0
    pending = db.session.execute(db.select(Enquiry).where(Enquiry.tribe_sent_at.is_(None))
                                 .order_by(Enquiry.id).limit(limit)).scalars().all()
    sent = sum(1 for enquiry in pending if send(app, enquiry, http=http))
    return sent, len(pending)


def send_later(app):
    """After a new enquiry is saved: send it (and any earlier ones that failed) without holding up the visitor."""
    if app.config.get('TESTING'):
        send_pending(app)
        return

    def run():
        with app.app_context():
            try:
                send_pending(app)
            except Exception:
                log.exception('Sending enquiries to TribeTravel failed.')
            finally:
                db.session.remove()
    threading.Thread(target=run, daemon=True, name='tribe-leads').start()
