from urllib.parse import urlsplit

from flask import request


def canonical_url(path):
    """Use the public HTTPS origin for sitemap and canonical links in production."""
    origin = request.host_url.rstrip('/')
    if urlsplit(origin).hostname in {'mauritiusholidaypackages.co.za', 'www.mauritiusholidaypackages.co.za'}:
        origin = 'https://mauritiusholidaypackages.co.za'
    return origin + path
