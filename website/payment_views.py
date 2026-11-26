"""Persist and verify hosted payment attempts for the public Beachcomber flow."""

import re
import secrets
from datetime import timedelta
from hashlib import sha256

from flask import Blueprint, abort, current_app, render_template, request, url_for
from sqlalchemy.exc import IntegrityError

from . import csrf, limiter
from .beachcomber import SupplierError
from .beachcomber_payment import HostedPayment, verified_status
from .models import PaymentAttempt, db, now


payment = Blueprint('payment', __name__, url_prefix='/payment-result')
PAYMENT_ORIGIN = 'https://mauritiusholidaypackages.co.za'


def start_public_checkout(booking, option, payer, booking_surname):
    """Start one attempt for a booking created without an agent token."""
    client = current_app.extensions['beachcomber']
    hosted = HostedPayment(client, booking, None, option)
    if len(hosted.reference) > 64:
        raise ValueError('Invalid Beachcomber booking reference.')
    key = secrets.token_urlsafe(32)
    attempt = PaymentAttempt(return_key_hash=sha256(key.encode('ascii')).hexdigest(),
                             booking_number=hosted.reference, amount=hosted.amount, option=option)
    db.session.add(attempt)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if db.session.scalar(db.select(PaymentAttempt.return_key_hash).where(PaymentAttempt.booking_number == hosted.reference)):
            raise ValueError('A payment attempt already exists for this booking.') from None
        raise
    return_url = PAYMENT_ORIGIN + url_for('payment.result', key=key)
    checkout = hosted.start(payer, booking_surname, return_url)
    attempt.checkout_id = hosted.checkout_id
    db.session.commit()
    return checkout


def refresh_status(attempt):
    key, reference, amount = attempt.return_key_hash, attempt.booking_number, attempt.amount
    timestamp = now()
    lease_until = timestamp + timedelta(minutes=2)
    claim = db.session.execute(PaymentAttempt.__table__.update().where(
        PaymentAttempt.return_key_hash == key, PaymentAttempt.status == 'Pending', PaymentAttempt.next_check_at <= timestamp,
    ).values(next_check_at=lease_until))
    db.session.commit()
    if claim.rowcount != 1:
        return
    client = current_app.extensions['beachcomber']
    try:
        status = verified_status(client, reference, amount)
    except SupplierError:
        status = 'Pending'
    db.session.execute(PaymentAttempt.__table__.update().where(
        PaymentAttempt.return_key_hash == key, PaymentAttempt.status == 'Pending', PaymentAttempt.next_check_at == lease_until,
    ).values(status=status, next_check_at=now() + timedelta(minutes=1)))
    db.session.commit()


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
    return render_template('payment_result.html', attempt=attempt)


@payment.after_request
def private_payment_response(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
