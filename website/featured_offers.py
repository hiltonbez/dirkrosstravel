"""Shared, short-lived example prices for the public deals pages."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from .beachcomber import SupplierError
from .models import Resort, Setting, db, now
from .seasonal_offers import search_values, summarise, travel_dates


SETTING_KEY = 'featured_offer_snapshots'
RESORT_CODES = ('MAU', 'VIC', 'TAB', 'CAN', 'SHA')
FEATURED_LIMIT = 3
PRICE_LIFETIME = timedelta(hours=3)


def published_resorts():
    resorts = db.session.scalars(db.select(Resort).where(
        Resort.code.in_(RESORT_CODES), Resort.published.is_(True))).all()
    return {resort.code: resort for resort in resorts}


def refresh_offers(client):
    resorts = published_resorts()
    # Leave room for travellers to plan, and avoid letting near-term holiday
    # sell-outs crowd out the following school breaks.
    earliest = (now().astimezone(ZoneInfo('Africa/Johannesburg')).date() + timedelta(days=28)).isoformat()
    offers = {}
    for code in RESORT_CODES:
        if len(offers) >= FEATURED_LIMIT:
            break
        if code not in resorts:
            continue
        candidates = [offer for offer in travel_dates(resorts[code]) if offer['departure'] >= earliest]
        for offer in candidates[:3]:
            try:
                result = client.quote(search_values(code, offer))
            except SupplierError as exc:
                if exc.code == 'supplier_rejected':
                    continue
                break
            result = {**result, 'roomOptions': [room for room in result.get('roomOptions', [])
                                                if room.get('roomStatus') == 'Currently Available']}
            price = summarise(result, offer)
            if price['status'] == 'priced':
                checked = now()
                offers[code] = {'offer': offer, 'price': price,
                                'checked': checked.astimezone(ZoneInfo('Africa/Johannesburg')).strftime('%d %b %Y, %H:%M SAST'),
                                'expires': (checked + PRICE_LIFETIME).timestamp()}
                break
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
    for code, resort in resorts.items():
        item = stored.get(code)
        if item and item['expires'] > timestamp and item['offer'] in travel_dates(resort):
            cards.append({'resort': resort, **item})
    return sorted(cards, key=lambda card: card['price']['total'])
