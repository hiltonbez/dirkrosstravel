"""Google Analytics events with no access to the page that triggered them."""

from flask import Blueprint, abort, current_app, render_template, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .seo import PUBLIC_HOST, PUBLIC_ORIGIN, public_metadata


MEASUREMENT_ID = 'G-EH495WBJR3'
EVENT_HOST = 'www.' + PUBLIC_HOST
EVENT_ORIGIN = 'https://' + EVENT_HOST
EVENT_PATHS = {
    'quote_checked': '/quote-search',
    'generate_lead': '/enquiry-received',
    'whatsapp_click': '/contact',
}
ACTION_PAGES = {
    'public.quote_search', 'public.quote_edit', 'public.quote_result',
    'public.contact', 'public.enquiry_received',
}
analytics = Blueprint('analytics', __name__)


def production_host():
    return request.host.split(':', 1)[0].lower() == PUBLIC_HOST


def analytics_measurement_id():
    return MEASUREMENT_ID if production_host() and public_metadata() else ''


def analytics_actions_enabled():
    return production_host() and (public_metadata() or request.endpoint in ACTION_PAGES)


def event_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='google-analytics-event')


def analytics_event_url(event_name):
    return EVENT_ORIGIN + url_for('analytics.event', event_name=event_name, token=event_signer().dumps(event_name))


@analytics.get('/analytics-event/<event_name>')
def event(event_name):
    if request.host.split(':', 1)[0].lower() != EVENT_HOST or event_name not in EVENT_PATHS:
        abort(404)
    try:
        if event_signer().loads(request.args.get('token', ''), max_age=28800) != event_name:
            abort(404)
    except BadSignature:
        abort(404)
    script_url = PUBLIC_ORIGIN + url_for('static', filename='analytics.js', v='2')
    return render_template('analytics_event.html', measurement_id=MEASUREMENT_ID, event_name=event_name,
                           page_location=PUBLIC_ORIGIN + EVENT_PATHS[event_name], script_url=script_url)
