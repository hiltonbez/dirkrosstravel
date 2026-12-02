"""Persist and verify hosted payment attempts for the public Beachcomber flow."""

import re
import secrets
from datetime import timedelta, timezone
from hashlib import sha256
from hmac import compare_digest

from flask import Blueprint, abort, current_app, render_template, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from . import csrf, limiter
from .beachcomber import SupplierError
from .beachcomber_payment import HostedPayment, verified_status
from .models import BookingJourney, PaymentAttempt, db, now


payment = Blueprint('payment', __name__, url_prefix='/payment-result')
PAYMENT_ORIGIN = 'https://mauritiusholidaypackages.co.za'
RECONCILIATION_WINDOW = timedelta(minutes=32)
STATUS_CHECK_MINUTES = (1, 2, 5, 15, 30)
SANDBOX_RETURN_MAX_AGE = 30 * 60


def sandbox_return_signer(secret):
    return URLSafeTimedSerializer(secret, salt='beachcomber-sandbox-return')


def sandbox_return_url(secret, booking_number):
    reference = sha256(booking_number.encode()).hexdigest()
    token = sandbox_return_signer(secret).dumps(reference)
    return f'{PAYMENT_ORIGIN}/payment-result/sandbox/{token}'


@payment.post('/sandbox/<token>')
@csrf.exempt
@limiter.limit('15 per minute')
def sandbox_result(token):
    try:
        expected = sandbox_return_signer(current_app.secret_key).loads(token, max_age=SANDBOX_RETURN_MAX_AGE)
    except BadSignature:
        abort(404)
    reference = sha256(request.form.get('bookingNumber', '').encode()).hexdigest()
    if not isinstance(expected, str) or not compare_digest(expected, reference):
        abort(404)
    return current_app.response_class(
        'Sandbox checkout returned. Verify payment status with Beachcomber.', mimetype='text/plain'
    )


def status_check_window_open(attempt, timestamp=None):
    created = attempt.created if attempt.created.tzinfo else attempt.created.replace(tzinfo=timezone.utc)
    return (timestamp or now()) <= created + RECONCILIATION_WINDOW


def start_public_checkout(booking, option, payer, booking_surname, *, retry=False):
    """Start a public checkout, replacing a verified failure only on request."""
    client = current_app.extensions['beachcomber']
    hosted = HostedPayment(client, booking, None, option)
    if len(hosted.reference) > 64:
        raise ValueError('Invalid Beachcomber booking reference.')
    key = secrets.token_urlsafe(32)
    key_hash = sha256(key.encode('ascii')).hexdigest()
    timestamp = now()
    check_after = timestamp + timedelta(minutes=2)
    if retry:
        claim = db.session.execute(PaymentAttempt.__table__.update().where(
            PaymentAttempt.booking_number == hosted.reference, PaymentAttempt.status == 'Failed',
            PaymentAttempt.checkout_id.is_not(None), PaymentAttempt.option == option, PaymentAttempt.amount == hosted.amount,
        ).values(return_key_hash=key_hash, status='Pending', checkout_id=None, created=timestamp, next_check_at=check_after))
        changed = claim.rowcount == 1
        db.session.commit()
        if not changed:
            raise ValueError('Only a verified failed payment can be retried.')
    else:
        db.session.add(PaymentAttempt(return_key_hash=key_hash, booking_number=hosted.reference, amount=hosted.amount,
                                      option=option, next_check_at=check_after))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if db.session.scalar(db.select(PaymentAttempt.return_key_hash).where(PaymentAttempt.booking_number == hosted.reference)):
                raise ValueError('A payment attempt already exists for this booking.') from None
            raise
    return_url = PAYMENT_ORIGIN + url_for('payment.result', key=key)
    checkout = hosted.start(payer, booking_surname, return_url)
    db.session.execute(PaymentAttempt.__table__.update().where(PaymentAttempt.return_key_hash == key_hash).values(
        checkout_id=hosted.checkout_id, next_check_at=now()))
    db.session.commit()
    return checkout


def refresh_status(attempt):
    key, reference, amount = attempt.return_key_hash, attempt.booking_number, attempt.amount
    checkout_id = attempt.checkout_id
    timestamp = now()
    if not status_check_window_open(attempt, timestamp):
        return None
    created = attempt.created if attempt.created.tzinfo else attempt.created.replace(tzinfo=timezone.utc)
    lease_until = timestamp + timedelta(minutes=2)
    claim = db.session.execute(PaymentAttempt.__table__.update().where(
        PaymentAttempt.return_key_hash == key, PaymentAttempt.status == 'Pending', PaymentAttempt.next_check_at <= timestamp,
    ).values(next_check_at=lease_until))
    db.session.commit()
    if claim.rowcount != 1:
        return None
    client = current_app.extensions['beachcomber']
    try:
        status = verified_status(client, reference, amount)
    except SupplierError:
        status = 'Pending'
    if status == 'Failed' and not checkout_id:
        # An initiation timeout may leave the supplier reporting an earlier attempt.
        status = 'Pending'
    next_check = next((created + timedelta(minutes=minute) for minute in STATUS_CHECK_MINUTES
                       if created + timedelta(minutes=minute) >= timestamp + timedelta(seconds=45)),
                      created + RECONCILIATION_WINDOW + timedelta(minutes=1))
    saved = db.session.execute(PaymentAttempt.__table__.update().where(
        PaymentAttempt.return_key_hash == key, PaymentAttempt.status == 'Pending', PaymentAttempt.next_check_at == lease_until,
    ).values(status=status, next_check_at=next_check))
    updated = saved.rowcount == 1
    db.session.commit()
    return status if updated else None


@payment.post('/<key>')
@csrf.exempt
@limiter.limit('15 per minute')
def result(key):
    # The gateway posts across sites. The private return URL identifies the attempt without a session cookie.
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
        abort(404)
    key_hash = sha256(key.encode('ascii')).hexdigest()
    attempt = db.session.get(PaymentAttempt, key_hash)
    if attempt is None or request.form.get('bookingNumber') != attempt.booking_number:
        abort(404)
    if attempt.status == 'Pending':
        refresh_status(attempt)
        attempt = db.session.get(PaymentAttempt, key_hash)
        if attempt is None:
            abort(404)
    quote_id = None
    if attempt.status == 'Failed' and current_app.config['SELF_SERVICE_BOOKING']:
        matches = db.session.scalars(db.select(BookingJourney.quote_id).where(
            BookingJourney.phase == 'booked',
            BookingJourney.details['booking']['bookingNumber'].as_string() == attempt.booking_number,
        ).limit(2)).all()
        if len(matches) == 1:
            quote_id = matches[0]
    return render_template('payment_result.html', attempt=attempt, quote_id=quote_id,
                           can_check=status_check_window_open(attempt))


@payment.after_request
def private_payment_response(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
