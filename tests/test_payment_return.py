from datetime import timedelta
from urllib.parse import urlsplit
from unittest.mock import Mock

import pytest

from website import create_app
from website.beachcomber import SupplierError
from website.models import BookingJourney, Enquiry, PaymentAttempt, Quote, db, now
from website.payment_views import sandbox_return_url, start_public_checkout


BOOKING = {'bookingNumber': 'F123', 'paymentEligible': True, 'depositAmount': '1234.50', 'totalAmount': '4321.09'}
PAYER = {'firstname': 'Alex', 'surname': 'Payer', 'emailAddress': 'alex@example.test', 'contactNumber': '+27000000000'}
CHECKOUT_URL = 'https://secure.peachpayments.com/checkout/single-use-token'


@pytest.fixture
def checkout_app():
    return create_app({'TESTING': True, 'SECRET_KEY': 'test', 'SQLALCHEMY_DATABASE_URI': 'sqlite://',
                       'RATELIMIT_ENABLED': False})


def begin_checkout(app, option='deposit'):
    amount = BOOKING['depositAmount' if option == 'deposit' else 'totalAmount']
    payment = {'bookingNumber': 'F123', 'amount': amount, 'currency': 'ZAR'}
    api = Mock()
    api.post.return_value = {**payment, 'redirectUrl': CHECKOUT_URL, 'checkoutId': 'attempt-one'}
    app.extensions['beachcomber'] = api
    with app.test_request_context('/'):
        assert start_public_checkout(BOOKING, option, PAYER, 'Passenger') == CHECKOUT_URL
    target = urlsplit(api.post.call_args.args[1]['returnUrl'])
    assert (target.scheme, target.hostname) == ('https', 'mauritiusholidaypackages.co.za')
    assert api.post.call_args.kwargs['flow_token'] is None
    api.post.reset_mock()
    return target.path, payment, api.post


def test_sandbox_return_accepts_only_signed_booking_and_ignores_reported_status(checkout_app):
    client = checkout_app.test_client(use_cookies=False)
    secret = checkout_app.secret_key
    path = urlsplit(sandbox_return_url(secret, 'SANDBOX123')).path
    assert client.post(path, data={'bookingNumber': 'OTHER'}).status_code == 404
    assert client.post(path + 'x', data={'bookingNumber': 'SANDBOX123'}).status_code == 404
    response = client.post(path, data={'bookingNumber': 'SANDBOX123', 'status': 'Successful'},
                           base_url='https://mauritiusholidaypackages.co.za')
    assert response.status_code == 200 and 'Verify payment status with Beachcomber' in response.text
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['Strict-Transport-Security'] == 'max-age=31536000'
    with checkout_app.app_context():
        assert db.session.scalar(db.select(PaymentAttempt)) is None


def test_cross_site_return_checks_beachcomber_and_never_reverses_confirmed_payment(checkout_app):
    path, payment, post = begin_checkout(checkout_app)
    post.return_value = {**payment, 'status': 'Successful'}
    client = checkout_app.test_client(use_cookies=False)
    response = client.post(path, data={'bookingNumber': 'F123', 'status': 'Failed', 'amount': '9999.99'})
    assert response.status_code == 200 and 'Deposit received' in response.text and '1234.50' in response.text
    assert '9999.99' not in response.text and path not in response.text
    assert response.headers['X-Robots-Tag'] == 'noindex, nofollow'
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    assert response.headers['Cache-Control'] == 'no-store'
    assert 'Deposit received' in client.post(path, data={'bookingNumber': 'F123'}).text
    post.assert_called_once_with('/getPaymentStatus', {'bookingNumber': 'F123'}, flow_token=None)
    with checkout_app.app_context():
        attempt = db.session.scalar(db.select(PaymentAttempt))
        assert attempt.status == 'Successful' and attempt.checkout_id == 'attempt-one'
        assert attempt.return_key_hash != path.rsplit('/', 1)[1]


def test_return_requires_private_key_and_matching_booking(checkout_app):
    path, _, post = begin_checkout(checkout_app)
    client = checkout_app.test_client()
    assert client.post('/payment-result/' + 'a' * 43, data={'bookingNumber': 'F123'}).status_code == 404
    assert client.post(path, data={'bookingNumber': 'F999'}).status_code == 404
    assert client.post('/contact', data={}).status_code == 400
    post.assert_not_called()


def test_pending_or_wrong_amount_is_not_paid_and_can_be_checked_later(checkout_app):
    path, payment, post = begin_checkout(checkout_app, option='full')
    post.side_effect = [{**payment, 'status': 'Successful', 'amount': '1234.50'},
                        {**payment, 'status': 'Successful'}]
    client = checkout_app.test_client()
    submitted = {'bookingNumber': 'F123', 'status': 'Successful'}
    assert 'Waiting for payment confirmation' in client.post(path, data=submitted).text
    assert 'Waiting for payment confirmation' in client.post(path, data=submitted).text
    assert post.call_count == 1
    with checkout_app.app_context():
        db.session.scalar(db.select(PaymentAttempt)).next_check_at = now() - timedelta(seconds=1)
        db.session.commit()
    assert 'Full payment received' in client.post(path, data=submitted).text
    assert post.call_count == 2


def test_init_attempt_is_registered_before_supplier_contact_and_cannot_be_duplicated(checkout_app):
    _, _, post = begin_checkout(checkout_app)
    with checkout_app.test_request_context('/'):
        with pytest.raises(ValueError, match='already exists'):
            start_public_checkout(BOOKING, 'full', PAYER, 'Passenger')
    post.assert_not_called()


def test_failed_status_keeps_the_booking_reference(checkout_app):
    path, payment, post = begin_checkout(checkout_app)
    post.return_value = {**payment, 'status': 'Failed'}
    response = checkout_app.test_client().post(path, data={'bookingNumber': 'F123', 'status': 'Successful'})
    assert 'Payment did not go through' in response.text
    assert 'F123' in response.text and 'Deposit received' not in response.text
    with checkout_app.app_context():
        assert db.session.scalar(db.select(PaymentAttempt.status)) == 'Failed'


def test_retry_has_new_checkout_and_rejects_old_callback_and_duplicate(checkout_app):
    old_path, payment, post = begin_checkout(checkout_app)
    client = checkout_app.test_client()
    post.return_value = {**payment, 'status': 'Failed'}
    assert 'Payment did not go through' in client.post(old_path, data={'bookingNumber': 'F123'}).text
    post.reset_mock()
    post.return_value = {**payment, 'redirectUrl': CHECKOUT_URL + '-new', 'checkoutId': 'attempt-two'}
    with checkout_app.test_request_context('/'):
        with pytest.raises(ValueError, match='verified failed payment'):
            start_public_checkout(BOOKING, 'full', PAYER, 'Passenger', retry=True)
        assert start_public_checkout(BOOKING, 'deposit', PAYER, 'Passenger', retry=True) == CHECKOUT_URL + '-new'
        with pytest.raises(ValueError, match='verified failed payment'):
            start_public_checkout(BOOKING, 'deposit', PAYER, 'Passenger', retry=True)
    post.assert_called_once()
    new_path = urlsplit(post.call_args.args[1]['returnUrl']).path
    assert new_path != old_path
    assert client.post(old_path, data={'bookingNumber': 'F123'}).status_code == 404
    post.return_value = {**payment, 'status': 'Successful'}
    assert 'Deposit received' in client.post(new_path, data={'bookingNumber': 'F123'}).text


def test_retry_timeout_cannot_turn_previous_failure_into_another_retry(checkout_app):
    old_path, payment, post = begin_checkout(checkout_app)
    post.return_value = {**payment, 'status': 'Failed'}
    checkout_app.test_client().post(old_path, data={'bookingNumber': 'F123'})
    post.side_effect = SupplierError('Timeout.', 'read_timeout')
    with checkout_app.test_request_context('/'):
        with pytest.raises(SupplierError):
            start_public_checkout(BOOKING, 'deposit', PAYER, 'Passenger', retry=True)
        retry_path = urlsplit(post.call_args.args[1]['returnUrl']).path
    post.side_effect = None
    with checkout_app.app_context():
        db.session.scalar(db.select(PaymentAttempt)).next_check_at = now() - timedelta(seconds=1)
        db.session.commit()
    response = checkout_app.test_client().post(retry_path, data={'bookingNumber': 'F123'})
    assert 'Waiting for payment confirmation' in response.text
    with checkout_app.test_request_context('/'):
        with pytest.raises(ValueError, match='verified failed payment'):
            start_public_checkout(BOOKING, 'deposit', PAYER, 'Passenger', retry=True)


def test_reconciliation_confirms_a_due_payment_without_a_browser_return(checkout_app):
    _, payment, post = begin_checkout(checkout_app)
    post.return_value = {**payment, 'status': 'Successful'}
    cli = checkout_app.test_cli_runner()
    assert 'disabled' in cli.invoke(args=['reconcile-payments']).output
    post.assert_not_called()
    checkout_app.config['SELF_SERVICE_BOOKING'] = True
    with checkout_app.app_context():
        db.session.add(PaymentAttempt(return_key_hash='old', booking_number='F456', amount='1234.50', option='deposit',
                                      created=now() - timedelta(minutes=40), next_check_at=now() - timedelta(minutes=5)))
        db.session.commit()
    response = cli.invoke(args=['reconcile-payments'])
    assert response.exit_code == 0 and 'Checked 1 payments. 1 confirmed' in response.output
    with checkout_app.app_context():
        assert db.session.scalar(db.select(PaymentAttempt.status).where(PaymentAttempt.booking_number == 'F123')) == 'Successful'
        assert db.session.get(PaymentAttempt, 'old').status == 'Pending'
    post.assert_called_once_with('/getPaymentStatus', {'bookingNumber': 'F123'}, flow_token=None)


def test_purge_quotes_keeps_booking_records_and_enquiry_history(checkout_app):
    with checkout_app.app_context():
        db.session.add_all(Quote(id=key, owner='owner', request={}, result={}, expires=now() - timedelta(minutes=1))
                           for key in ('draft', 'booked', 'unknown', 'historical', 'unused'))
        db.session.add_all([BookingJourney(quote_id='draft', phase='review', details={}),
                            BookingJourney(quote_id='booked', phase='booked', details={}),
                            BookingJourney(quote_id='unknown', phase='booking_unknown', details={}),
                            Enquiry(name='Example', email='contact@example.test', message='Quote', quote_id='historical')])
        db.session.commit()
    assert checkout_app.test_cli_runner().invoke(args=['purge-quotes']).exit_code == 0
    with checkout_app.app_context():
        assert set(db.session.scalars(db.select(Quote.id))) == {'booked', 'unknown', 'historical'}
        assert set(db.session.scalars(db.select(BookingJourney.quote_id))) == {'booked', 'unknown'}
