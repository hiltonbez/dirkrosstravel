from urllib.parse import urljoin, urlsplit

from flask import current_app, redirect, request, url_for
from werkzeug.exceptions import MethodNotAllowed, NotFound
from werkzeug.routing import RequestRedirect

PUBLIC_HOST = 'mauritiusholidaypackages.co.za'
PUBLIC_ORIGIN = 'https://' + PUBLIC_HOST
INDEXABLE_ENDPOINTS = {
    'home', 'packages', 'package_collection', 'seasonal_specials', 'resorts',
    'resort_detail', 'package_detail', 'guides', 'guide_detail', 'page',
    'resort_finder', 'compare',
}


def canonical_url(path):
    """Use the public HTTPS origin for sitemap and canonical links in production."""
    origin = request.host_url.rstrip('/')
    if urlsplit(origin).hostname in {PUBLIC_HOST, 'www.' + PUBLIC_HOST}:
        origin = PUBLIC_ORIGIN
    return origin + path


def public_metadata():
    endpoint = request.endpoint or ''
    return (endpoint.startswith('public.') and endpoint.split('.', 1)[1] in INDEXABLE_ENDPOINTS
            and not (endpoint == 'public.compare' and request.args)
            and not (endpoint == 'public.resort_detail' and request.args.get('quote_preview') == 'grey'))


def canonical_image(path):
    url = urljoin(canonical_url('/'), str(path).strip())
    return url if urlsplit(url).scheme in ('http', 'https') else ''


def canonical_redirect():
    if request.method not in ('GET', 'HEAD') or request.endpoint == 'analytics.event':
        return None
    path = request.path
    endpoint, values = request.endpoint or '', request.view_args or {}
    if request.url_rule is None and path.endswith('/') and path != '/':
        trimmed = path.rstrip('/')
        adapter = current_app.url_map.bind_to_environ(request.environ)
        try:
            endpoint, values = adapter.match(trimmed, method=request.method)
        except (MethodNotAllowed, NotFound, RequestRedirect):
            endpoint = ''
        if endpoint.startswith('public.'):
            path = trimmed
    if endpoint == 'public.package_detail':
        # The integer converter also accepts spellings such as /packages/04.
        path = url_for(endpoint, **values).removeprefix(request.script_root)
    host = urlsplit(request.host_url).hostname
    if path != request.path or host == 'www.' + PUBLIC_HOST:
        target = canonical_url(request.script_root + path)
        if request.query_string:
            target += '?' + request.query_string.decode('latin-1')
        return redirect(target, code=301)
    return None


def breadcrumb_schema(items):
    return {
        '@context': 'https://schema.org', '@type': 'BreadcrumbList',
        'itemListElement': [
            {'@type': 'ListItem', 'position': index, 'name': name, 'item': canonical_url(path)}
            for index, (name, path) in enumerate(items, 1)
        ],
    }


# ---- 6 Dec 2026: SEO fixes and the TribeTravel AI Concierge (Dirk's TribeTravel account, agency 5) ----
import os
import re as _re

ALIAS_HOST_SUFFIXES = ('.aifundi.io',)      # the hosting preview address: a full copy of the site Google must not index
META_MAX = 155
TRIBE_ORIGIN = 'https://tribetravel.io'
TRIBE_AGENCY = 'flight-centre-independent'


def alias_host_redirect():
    """Any request on the hosting preview address goes to the same page on the public domain (301)."""
    host = (urlsplit(request.host_url).hostname or '').lower()
    if host.endswith(ALIAS_HOST_SUFFIXES):
        target = PUBLIC_ORIGIN + request.script_root + request.path
        if request.query_string:
            target += '?' + request.query_string.decode('latin-1')
        return redirect(target, code=301)
    return None


def meta_clip(value, limit=META_MAX):
    """A meta description Google shows in full: at most `limit` characters, cut at a word."""
    text = ' '.join(str(value or '').split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1].rsplit(' ', 1)[0].rstrip(' ,;:-–—')
    return cut + '…'


_RESORT_SUFFIX = _re.compile(r'\s+(Golf\s+)?Resort\s*&\s*Spa$', _re.I)


def resort_seo_title(name):
    """'Mauricia Beachcomber Resort & Spa' -> 'Mauricia Beachcomber Mauritius Packages | Dirk Ross' (60 characters or less)."""
    short = _RESORT_SUFFIX.sub('', str(name or '').strip()) or 'Beachcomber'
    for title in (f'{short} Mauritius Packages | Dirk Ross', f'{short} Mauritius | Dirk Ross', f'{short} | Dirk Ross'):
        if len(title) <= 60:
            return title
    return short[:60]


def tribe_chat_slug():
    """The TribeTravel agency whose AI Concierge chats on this site: on the public domain only (or TRIBE_CHAT_AGENCY)."""
    configured = os.getenv('TRIBE_CHAT_AGENCY')
    if configured is not None:
        return configured.strip()
    host = (urlsplit(request.host_url).hostname or '').lower()
    return TRIBE_AGENCY if host in (PUBLIC_HOST, 'www.' + PUBLIC_HOST) else ''


def tribe_chat_origin():
    return os.getenv('TRIBE_CHAT_ORIGIN', TRIBE_ORIGIN).rstrip('/')
