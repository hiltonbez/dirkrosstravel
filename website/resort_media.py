import json
import re
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

MEDIA_FIELDS = [('name', 'Caption'), ('src', 'Local image path'), ('category', 'Type'),
                ('room', 'Room category (optional)'), ('source', 'Supplier source URL'), ('note', 'Edition or caution')]
CATEGORIES = ('resort', 'room', 'plan', 'map')
FEATURED_CAPTIONS = {'VIC': 'Aerial view', 'MAU': 'Beach', 'CAN': 'Aerial view',
                     'TAB': 'Aerial pool and beach', 'SHA': 'Resort & Blue Bay',
                     'DIN': 'Aerial view', 'PAR': 'Classic view of Le Morne', 'RP': 'Resort & beach views'}
ADMIN_GALLERIES = {
    'RP': ('royal-palm-beachcomber', ['royal_palm_aerial1.jpg', 'royal_palm_reception6.jpg', 'royal_palm_pool_gardens.jpg', 'royal_palm_beach5.jpg']),
    'DIN': ('dinarobin-beachcomber', ['dinarobin_aerial8.jpg', 'dinarobin_aerial_crescent_pool-25.jpg', 'dinarobin_pool_le_morne6.jpg', 'dinarobin_beach_bean_bags1.jpg']),
    'PAR': ('paradis-beachcomber', ['paradis_aerial_7.jpg', 'paradis_entrance.jpg', 'paradis_pool1.jpg', 'paradis_aerial_1_pristine_peninsula.jpg']),
    'TAB': ('trou-aux-biches-beachcomber', ['tab_pool12-aerial.jpg', 'tab_reception6.jpg', 'tab_caravelle.jpg', 'tab_beach11.jpg']),
    'SHA': ('shandrani-beachcomber', ['shandrani_aerial4.jpg', 'shandrani_reception-25.jpg', 'shandrani_aerial3.jpg', 'shandrani_aerial_water_sports-25.jpg']),
    'VIC': ('victoria-beachcomber', ['victoria_aerial1.jpg', 'victoria_reception1.jpg', 'victoria_pool2.jpg', 'victoria_beach4.jpg']),
    'CAN': ('canonnier-beachcomber', ['Canonnier_aerial_4.jpg', 'canonnier_25_reception.jpg', 'canonnier_pool7.jpg', 'canonnier_beach4.jpg']),
    'MAU': ('mauricia-beachcomber', ['mauricia_beach5.jpg', 'mauricia_reception_arrival1-25.jpg', 'mauricia_pool14.jpg', 'mauricia_aerial2-25.jpg']),
}

# Legacy photo categories that identify exactly one current supplier room.
ROOM_PLAN_ALIASES = {
    'DIN': {'beachfront senior suite': 'senior-suite-beachfront', 'zen junior suite': 'zen-suite-adult-only'},
    'PAR': {'beachfront junior suite': 'junior-suite-beachfront', 'paradis room (bay facing)': 'paradis-bay-view',
            'paradis suite (beachfront)': 'paradis-suite-beachfront'},
    'TAB': {'senior beachfront suite with pool': 'beachfront-senior-suite-pool'},
    'SHA': {'shandrani for 2 - bay-facing room': 'bay-view-room-0', 'shandrani for 2 - beach-facing room': 'beach-room-0',
            'deluxe room (ground floor)': 'deluxe-ground-floor', 'tropical room (ground floor)': 'tropical-ground-floor-room'},
    'VIC': {'deluxe room (second floor)': 'deluxe-room', 'deluxe room (ground floor)': 'deluxe-ground-floor',
            'superior room (first floor)': 'superior-room-first-floor'},
    'CAN': {'garden-facing standard room': 'standard-garden', 'sea-facing superior room': 'superior-sea-facing',
            'sea-facing deluxe room': 'deluxe-sea-facing-room', 'standard room (sea facing)': 'standard-sea-facing'},
}


def official_room_plans(code, upload_root):
    gallery = ADMIN_GALLERIES.get(code)
    if not gallery:
        return []
    resort_slug = gallery[0]
    supplier_slug = resort_slug + '-luxury' if code == 'RP' else resort_slug
    folder_name = 'beachcomber-' + resort_slug.removesuffix('-beachcomber') + '-floor-plans'
    folder = Path(upload_root) / folder_name
    if folder.is_symlink():
        return []
    try:
        items = json.loads((folder / 'source-manifest.json').read_text(encoding='utf-8'))['items']
    except (OSError, ValueError, TypeError, KeyError):
        return []

    plans = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        filename = item.get('filename', '')
        caption = item.get('caption', '')
        room_url = item.get('room_url', '')
        asset_url = item.get('url', '')
        if not all(isinstance(value, str) for value in (filename, caption, room_url, asset_url)):
            continue
        prefix = f'https://www.beachcomber-hotels.com/en/hotel/{supplier_slug}/room/'
        slug = room_url.removeprefix(prefix)
        image = folder / filename
        if (not room_url.startswith(prefix) or not re.fullmatch(r'[a-z0-9-]+', slug)
                or not asset_url.startswith('https://cdn.beachcomber-hotels.com/')
                or not caption.endswith(' floor plan') or not re.fullmatch(r'[a-z0-9-]+\.(?:jpg|png|webp)', filename)
                or image.is_symlink() or not image.is_file()):
            continue
        plans[slug] = dict(slug=slug, room=caption.removesuffix(' floor plan'), name=caption,
                           src=f'/static/uploads/{folder_name}/{filename}', source=asset_url, room_url=room_url,
                           note='Room layout illustration from Beachcomber Resorts & Hotels.')
    return list(plans.values())


def admin_gallery(resort):
    selection = ADMIN_GALLERIES.get(resort.code)
    if not selection:
        return {}, []
    slug, filenames = selection
    root = Path(__file__).resolve().parent.parent
    folder = root / 'static/uploads' / slug
    try:
        manifest = json.loads((folder / 'source-manifest.json').read_text(encoding='utf-8'))
        items = [item for item in manifest['items'] if not item.get('error')
                 and Path(item['filename']).name == item['filename'] and (folder / item['filename']).is_file()]
        library = {unquote(item['url']): '/static/uploads/' + slug + '/' + item['filename'] for item in items}
        by_filename = {item['filename']: item for item in items}
        photos = []
        for index, filename in enumerate(filenames):
            item = by_filename.get(filename)
            if not item:
                continue
            caption = FEATURED_CAPTIONS[resort.code] if index == 0 else item['caption']
            if caption == 'Royal Palm Beachcomber Luxury' and 'beach' in filename:
                caption = 'Beach'
            elif caption == 'Trou aux Biches Beachcomber Golf Resort & Spa' and 'beach' in filename:
                caption = 'Beach'
            elif caption == 'Mauricia Beachcomber Resort & Spa' and 'aerial' in filename:
                caption = 'Aerial View'
            elif resort.code == 'CAN' and 'beach' in filename:
                caption = 'Beach'
            photos.append(dict(name=caption, src=library[unquote(item['url'])], category='resort', room='',
                               source=item['url'], note='Official supplier photograph from the admin photo library.'))
        return library, photos
    except (OSError, ValueError, TypeError, KeyError):
        return {}, []


def admin_photo(row, library):
    # Match the exact supplier asset rather than guessing its room category from its filename.
    replacement = library.get(unquote(row.get('source', '')))
    return dict(row, src=replacement) if replacement and not row['src'].startswith('/static/uploads/') else row


def seasonal_photos(resort, media, count):
    from PIL import Image

    selection = ADMIN_GALLERIES.get(resort.code)
    if not selection or count <= 0:
        return []
    slug, _ = selection
    root = Path(__file__).resolve().parent.parent
    folder = root / 'static/uploads' / slug
    try:
        items = json.loads((folder / 'source-manifest.json').read_text(encoding='utf-8'))['items']
    except (OSError, ValueError, KeyError):
        return []
    used = {row['src'] for row in media}
    fingerprints = set()
    for src in used:
        path = root / src.lstrip('/')
        if path.is_file():
            fingerprints.add(sha256(path.read_bytes()).digest())
    photos = []
    for item in items:
        filename = item.get('filename', '')
        if item.get('error') or Path(filename).name != filename:
            continue
        if not any(word in filename.lower() for word in ('aerial', 'beach', 'pool', 'garden', 'reception')):
            continue
        src = '/static/uploads/' + slug + '/' + filename
        if src in used:
            continue
        path = folder / filename
        try:
            with Image.open(path) as image:
                if image.width <= image.height:
                    continue
            fingerprint = sha256(path.read_bytes()).digest()
        except (OSError, ValueError):
            continue
        if fingerprint in fingerprints:
            continue
        fingerprints.add(fingerprint)
        photos.append(dict(src=src, name=item.get('caption') or resort.name))
        if len(photos) >= count:
            break
    return photos


def mauricia_rooms():
    path = Path(__file__).resolve().parent.parent / 'static/resorts/mau/rooms/catalogue.json'
    return json.loads(path.read_text(encoding='utf-8'))


def validate_media(rows):
    if not isinstance(rows, list) or len(rows) > 60:
        raise ValueError('Use at most 60 media entries.')
    for row in rows:
        if not isinstance(row, dict) or any(not isinstance(row.get(key), str) or len(row[key]) > 1000 for key, _ in MEDIA_FIELDS):
            raise ValueError('Media entries must contain valid caption, path, type and source text.')
        path = row['src']
        if not row['name'] or row['category'] not in CATEGORIES:
            raise ValueError('Each image needs a caption and valid type.')
        if not path.startswith(('/static/resorts/', '/static/uploads/')) or any(value in path for value in ('..', '\\', '?', '#', '%', '\n', '\r')):
            raise ValueError('Use an approved local image under /static/resorts/ or /static/uploads/.')
        if not path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
            raise ValueError('Use a JPEG, PNG or WebP image.')
        if row.get('rotation', 0) not in (0, 180):
            raise ValueError('Invalid plan orientation.')
        if row['source']:
            source = urlsplit(row['source'])
            if source.scheme != 'https' or not source.netloc or source.username or source.password:
                raise ValueError('Use a public HTTPS supplier source URL.')
    return rows


def media_for(resort, research):
    root = Path(__file__).resolve().parent.parent
    try:
        if research and 'media' in research:
            # An editor's selection, including an empty list, is authoritative.
            return [row for row in validate_media(research['media'])
                    if (root / row['src'].lstrip('/')).is_file()]
        else:
            catalogue = json.loads((root / 'static/resorts/catalogue.json').read_text(encoding='utf-8'))
            rows = catalogue.get(resort.code, [])
        if resort.code == 'MAU':
            # Replace the legacy combined supplier categories, retaining uploaded media.
            rows = [dict(row, category='resort', room='', name='The Village accommodation area')
                    if row['name'] == 'The Village' else row
                    for row in rows]
            rows = [row for row in rows if row['category'] not in ('room', 'plan')
                    or row['src'].startswith('/static/uploads/')]
            official = mauricia_rooms()
            rows = [room['photos'][0] for room in official] + rows
            rows += [plan for room in official for plan in room['plans']]
        library, gallery = admin_gallery(resort)
        rows = [admin_photo(row, library) for row in rows]
        if gallery:
            rows = [row for row in rows if row['category'] != 'resort' or row['name'] == 'The Village accommodation area' or
                    (row['src'].startswith('/static/uploads/') and row['src'] not in library.values())]
            rows += gallery
        return [row for row in validate_media(rows) if (root / row['src'].lstrip('/')).is_file()]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def card_image_variants(source):
    """Find the packaged card copies of this exact photo, if available."""
    if not isinstance(source, str) or not source.startswith('/static/'):
        return {}
    key = sha256(source.encode('utf-8')).hexdigest()[:20]
    folder = Path(__file__).resolve().parent.parent / 'static/images/resort-cards'
    variants = {}
    for width in (400, 800):
        filename = f'{key}-{width}.webp'
        if (folder / filename).is_file():
            variants[width] = f'/static/images/resort-cards/{filename}'
    return variants


def featured_photo(resort, research):
    photos = [row for row in media_for(resort, research) if row['category'] == 'resort']
    preferred = FEATURED_CAPTIONS.get(resort.code)
    return next((row for row in photos if row['name'] == preferred), photos[0] if photos else None)


@lru_cache(maxsize=1)
def _supplier_room_catalogue():
    # Beachcomber catalogue sizes and amenities, with occupancy checked against
    # the October 2026 room capacities factsheet, pages 4–5.
    path = Path(__file__).resolve().parents[1] / 'static/resorts/supplier-room-facts.json'
    return json.loads(path.read_text(encoding='utf-8'))


def supplier_rooms_for(code):
    return _supplier_room_catalogue().get(code, ())


# Quote names which differ from the verified room category in the resort catalogue.
QUOTE_ROOM_ALIASES = {
    'SHA': {'rooftop deluxe room': 'rooftop-room', 'rooftop deluxe': 'rooftop-room',
            'tropical room (upper floor)': 'tropical-room', 'deluxe room (upper floor)': 'deluxe-room'},
    'CAN': {'family duplex (garden facing)': 'family-duplex-garden'},
    'MAU': {'beachfront superior room': 'superior-beachfront'},
}


@lru_cache(maxsize=1)
def _quote_photo_catalogue():
    path = Path(__file__).resolve().parents[1] / 'static/resorts/quote-room-photos/catalogue.json'
    return json.loads(path.read_text(encoding='utf-8'))


def quote_room_galleries(code, rooms, upload_root):
    """Index verified photos and plans by the position of the exact quoted category."""
    if not rooms or not isinstance(code, str):
        return {}
    galleries = _quote_photo_catalogue().get(code, {})
    plans = {plan['slug']: plan for plan in official_room_plans(code, upload_root)}

    def room_key(name):
        name = re.sub(r'^two[ -]+bedroom\b', '2-bedroom', name.strip(), flags=re.IGNORECASE)
        return re.sub(r'[^a-z0-9]', '', name.casefold())

    aliases = {**ROOM_PLAN_ALIASES.get(code, {}), **QUOTE_ROOM_ALIASES.get(code, {})}
    slugs = {room_key(name): slug for name, slug in aliases.items()}
    slugs.update({room_key(room['name']): room['room_url'].rsplit('/', 1)[-1]
                  for room in supplier_rooms_for(code)})
    result = {}
    for index, room in enumerate(rooms):
        name = room.get('accomProductName')
        if not isinstance(name, str):
            continue
        slug = slugs.get(room_key(name))
        photos = galleries.get(slug, ())
        plan = plans.get(slug)
        if photos or plan:
            result[index] = {'photos': [photo['src'] for photo in photos], 'plan': plan}
    return result


def room_details(resort, research, media, floor_plans=(), supplier_rooms=()):
    rooms = mauricia_rooms() if resort.code == 'MAU' else research.get('rooms', []) if research else []
    library, _ = admin_gallery(resort)
    def label(photo):
        return (photo.get('room') or photo['name']).casefold()
    def match(photo):
        name = label(photo)
        return next((room for room in rooms if room['name'].casefold() == name), None)
    photos = [photo for photo in media if photo['category'] == 'room']
    official_by_name = {plan['room'].casefold(): plan for plan in floor_plans}
    official_by_slug = {plan['slug']: plan for plan in floor_plans}
    aliases = ROOM_PLAN_ALIASES.get(resort.code, {})
    supplier_by_name = {room['name'].casefold(): room for room in supplier_rooms}
    supplier_by_slug = {room['room_url'].rsplit('/', 1)[-1]: room for room in supplier_rooms}
    details = []
    for index, photo in enumerate(photos):
        facts = match(photo)
        matching = [item for item in photos if label(item) == label(photo)]
        if facts and facts.get('photos'):
            root = Path(__file__).resolve().parent.parent
            extras = [admin_photo(item, library) for item in facts['photos']]
            matching += [item for item in extras if item['src'] not in {row['src'] for row in matching}
                         and (root / item['src'].lstrip('/')).is_file()]
        plan = official_by_name.get(label(photo)) or official_by_slug.get(aliases.get(label(photo)))
        plans = [plan] if plan else [item for item in media if item['category'] == 'plan' and label(item) == label(photo)]
        if supplier_rooms:
            facts = supplier_by_name.get(label(photo)) or supplier_by_slug.get(aliases.get(label(photo)))
        details.append(dict(id=index, name=photo.get('room') or photo['name'], facts=facts,
                            photos=matching, plans=plans))
    return details
