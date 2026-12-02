"""Shared, short-lived example prices for the public deals pages."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from .beachcomber import SupplierError
from .models import Resort, Setting, db, now
from .seasonal_offers import search_values, summarise, travel_dates


SETTING_KEY = 'featured_offer_snapshots'
FEATURES = (
    ('Family-friendly escape', ('VIC', 'MAU'), False),
    ('All-inclusive escape', ('SHA', 'CAN'), True),
    ('Couples’ escape', ('TAB', 'PAR'), False),
)
RESORT_CODES = tuple(code for _, codes, _ in FEATURES for code in codes)
FEATURED_LIMIT = 3
PRICE_LIFETIME = timedelta(hours=3)


def published_resorts():
    resorts = db.session.scalars(db.select(Resort).where(
        Resort.code.in_(RESORT_CODES), Resort.published.is_(True))).all()
    return {resort.code: resort for resort in resorts}


def verify_feature(client, label, resorts, earliest, all_inclusive):
    for resort in resorts:
        candidates = [offer for offer in travel_dates(resort) if offer['departure'] >= earliest]
        for offer in candidates[:3]:
            try:
                result = client.quote(search_values(resort.code, offer))
            except SupplierError as exc:
                if exc.code == 'supplier_rejected':
                    continue
                raise
            result = {**result, 'roomOptions': [room for room in result.get('roomOptions', [])
                                                if room.get('roomStatus') == 'Currently Available']}
            price = summarise(result, offer, all_inclusive=all_inclusive)
            if price['status'] == 'priced':
                checked = now()
                return resort.code, {'offer': offer, 'price': price, 'label': label,
                                     'checked': checked.astimezone(ZoneInfo('Africa/Johannesburg')).strftime('%d %b %Y, %H:%M SAST'),
                                     'expires': (checked + PRICE_LIFETIME).timestamp()}
    return None


def refresh_offers(client):
    resorts = published_resorts()
    # Leave six weeks to plan and favour later school breaks over near-term sell-outs.
    earliest = (now().astimezone(ZoneInfo('Africa/Johannesburg')).date() + timedelta(weeks=6)).isoformat()
    previous = db.session.get(Setting, SETTING_KEY)
    previous = json.loads(previous.value) if previous else {}
    offers = {}
    for label, codes, all_inclusive in FEATURES:
        try:
            verified = verify_feature(client, label, (resorts[code] for code in codes if code in resorts),
                                      earliest, all_inclusive)
        except SupplierError:
            # Keep only a still-current price during a supplier outage, without extending its expiry.
            verified = next(((code, previous[code]) for code in codes
                             if code in previous and previous[code].get('label') == label
                             and previous[code]['expires'] > now().timestamp()), None)
        if verified:
            code, snapshot = verified
            offers[code] = snapshot
    db.session.merge(Setting(key=SETTING_KEY, value=json.dumps(offers)))
    db.session.commit()
    return len(offers)


def featured_offers():
    snapshot = db.session.get(Setting, SETTING_KEY)
    if not snapshot:
        return []
    stored = json.loads(snapshot.value)
    resorts = published_resorts()
    timestamp = now().timestamp()
    cards = []
    for code in RESORT_CODES:
        resort, item = resorts.get(code), stored.get(code)
        if resort and item and item['expires'] > timestamp and item['offer'] in travel_dates(resort):
            cards.append({'resort': resort, **item})
    return cards[:FEATURED_LIMIT]
