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
