import json
import sys
from unittest.mock import Mock

import pytest

from website.beachcomber import BeachcomberClient, SupplierError
from website.beachcomber_payment import HostedPayment
from website import sandbox_booking


BOOKING = {'bookingNumber': 'F123', 'paymentEligible': True, 'depositAmount': '1234.50', 'totalAmount': '4321.09'}
PAYER = {'firstname': 'Alex', 'surname': 'Payer', 'emailAddress': 'alex@example.test', 'contactNumber': '+27000000000'}
RETURN_URL = 'https://mauritiusholidaypackages.co.za/payment-result'
CHECKOUT_URL = 'https://secure.peachpayments.com/checkout/single-use-token'
FLOW_TOKEN = 'original-agent-token'


def response(body, status=200):
    return Mock(status_code=status, ok=status < 400, **{'json.return_value': body})


@pytest.mark.parametrize('option,amount,response_amount', [
    ('deposit', '1234.50', '1234.50'), ('deposit', '1234.50', '1234,5'), ('full', '4321.09', '4321.09'),
])
def test_payment_preserves_supplier_amount_and_waits_for_verified_status(option, amount, response_amount):
    transport = Mock()
    identity = {'bookingNumber': 'F123', 'amount': response_amount, 'currency': 'ZAR'}
    transport.post.side_effect = [
        response({**identity, 'redirectUrl': CHECKOUT_URL, 'checkoutId': 'attempt-one'}),
        response({**identity, 'status': 'Pending'}),
        response({**identity, 'status': 'Successful'}),
    ]
    payment = HostedPayment(BeachcomberClient('private-key', transport=transport), BOOKING, FLOW_TOKEN, option)
    assert payment.start(PAYER, 'Passenger', RETURN_URL) == CHECKOUT_URL
    assert payment.checkout_id == 'attempt-one'
    with pytest.raises(ValueError, match='already attempted'):
        payment.start(PAYER, 'Passenger', RETURN_URL)
    assert payment.status() == 'Pending'
    assert payment.status() == 'Successful'
    start, pending, paid = transport.post.call_args_list
    assert start.kwargs['json'] == {**PAYER, 'bookingNumber': 'F123', 'bookingSurname': 'Passenger',
                                   'amount': amount, 'returnUrl': RETURN_URL}
    assert pending.kwargs['json'] == paid.kwargs['json'] == {'bookingNumber': 'F123'}
    for call in (start, pending, paid):
        assert call.kwargs['headers']['Beachcombertoken'] == FLOW_TOKEN
        assert call.kwargs['allow_redirects'] is False


@pytest.mark.parametrize('change', [
    {'redirectUrl': 'https://secure.peachpayments.com.attacker.test/checkout/token'},
    {'redirectUrl': 'https://secure.peachpayments.com@attacker.test/checkout/token'},
    {'redirectUrl': 'https://secure.peachpayments.com:444/checkout/token'},
    {'bookingNumber': 'other'}, {'amount': '1234.51'}, {'amount': '1234,51'}, {'amount': '1,234.50'},
    {'currency': 'USD'}, {'checkoutId': ''},
])
def test_bad_checkout_response_never_returns_a_redirect(change):
    client = Mock()
    client.post.return_value = {'bookingNumber': 'F123', 'amount': '1234.50', 'currency': 'ZAR',
                                'redirectUrl': CHECKOUT_URL, 'checkoutId': 'attempt-one', **change}
    payment = HostedPayment(client, BOOKING, FLOW_TOKEN, 'deposit')
    with pytest.raises(SupplierError, match='checkout response'):
        payment.start(PAYER, 'Passenger', RETURN_URL)
    assert payment.checkout_id is None


def test_payment_rejects_success_for_a_different_amount():
    client = Mock()
    identity = {'bookingNumber': 'F123', 'amount': '1234.50', 'currency': 'ZAR'}
    client.post.side_effect = [{**identity, 'redirectUrl': CHECKOUT_URL, 'checkoutId': 'attempt-one'},
                               {**identity, 'amount': '4321.09', 'status': 'Successful'}]
    payment = HostedPayment(client, BOOKING, FLOW_TOKEN, 'deposit')
    payment.start(PAYER, 'Passenger', RETURN_URL)
    with pytest.raises(SupplierError, match='unexpected payment status'):
        payment.status()


def test_payment_status_accepts_supplier_omitting_trailing_zeros():
    from website.beachcomber_payment import verified_status

    client = Mock()
    client.post.return_value = {'bookingNumber': 'F123', 'amount': '9230',
                                'currency': 'ZAR', 'status': 'Successful'}
    assert verified_status(client, 'F123', '9230.00') == 'Successful'


def test_timed_out_checkout_checks_supplier_before_any_retry():
    client = Mock()
    client.post.side_effect = [SupplierError('Timeout.', 'read_timeout'),
                               {'bookingNumber': 'F123', 'amount': '1234.50', 'currency': 'ZAR', 'status': 'Failed'}]
    payment = HostedPayment(client, BOOKING, FLOW_TOKEN, 'deposit')
    with pytest.raises(SupplierError, match='Timeout'):
        payment.start(PAYER, 'Passenger', RETURN_URL)
    with pytest.raises(ValueError, match='already attempted'):
        payment.start(PAYER, 'Passenger', RETURN_URL)
    assert payment.status() == 'Failed'
    assert client.post.call_count == 2


def test_api_redirect_is_rejected_before_parsing_body():
    transport = Mock()
    redirect = response({}, status=307)
    transport.post.return_value = redirect
    with pytest.raises(SupplierError) as caught:
        BeachcomberClient('private-key', transport=transport).post('/getPaymentStatus', flow_token=FLOW_TOKEN)
    assert caught.value.code == 'unexpected_redirect'
    redirect.json.assert_not_called()


@pytest.mark.parametrize('message,code', [
    ('No return URL host is registered for this API key', 'payment_return_host_unregistered'),
    ('returnUrl must be an https URL on private.example.test', 'payment_return_host_mismatch'),
    ('Invalid API Key', 'authentication_rejected'),
    (None, 'payment_http_forbidden_non_json'),
])
def test_payment_403_diagnostics_have_no_sensitive_values(message, code, caplog):
    transport = Mock()
    transport.post.return_value = response({'errorMsg': message}, status=403)
    private_html = '<html>Forbidden: private-server-id</html>'
    if message is None:
        transport.post.return_value.json.side_effect = ValueError(private_html)
    client = BeachcomberClient('private-key', transport=transport)
    with pytest.raises(SupplierError) as caught:
        client.post('/initiatePayment', {}, flow_token=FLOW_TOKEN)
    assert caught.value.code == code
    assert '/initiatePayment' in caplog.text and code in caplog.text
    assert FLOW_TOKEN not in caplog.text and private_html not in caplog.text
    if message is not None:
        assert message not in caplog.text


@pytest.mark.parametrize('option', ['book-only', 'deposit', 'full'])
def test_sandbox_book_and_pay_sequence(option, tmp_path, monkeypatch, capsys):
    fixture = tmp_path / 'synthetic-trip.json'
    contact = {**PAYER, 'mobilePhone': PAYER['contactNumber']}
    fixture.write_text(json.dumps({'quote': {}, 'passengers': [{'psSurname': 'Passenger'}], 'contact': contact}), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['sandbox_booking', str(fixture), '--option', option])
    monkeypatch.setattr(sandbox_booking, 'build_quote_payload', lambda _: {})
    monkeypatch.setattr(sandbox_booking, 'load_dotenv', lambda: None)
    monkeypatch.setattr(sandbox_booking, 'return_url', lambda _: RETURN_URL)
    monkeypatch.setattr(sandbox_booking.SandboxBooking, 'token', lambda _: FLOW_TOKEN)
    amount = BOOKING['depositAmount' if option == 'deposit' else 'totalAmount']
    identity = {'bookingNumber': 'F123', 'amount': amount, 'currency': 'ZAR'}
    responses = {
        '/getQuote': {'quoteRef': 'quote', 'roomOptions': [{'roomObjRef': 'room'}]},
        '/getPassengers': {'passengers': [{'psObjRefName': 'pax', 'psReqPaxRef': 'pax-ref', 'psAge': 30}]},
        '/setPassengers': {'mealPlans': [{'mealPlanDesc': 'Half board', 'mealPlanObjRef': 'meal'}]},
        '/getSummary': {}, '/createBooking': BOOKING,
        '/initiatePayment': {**identity, 'redirectUrl':
                             'https://testsecure.peachpayments.com/checkout?checkoutId=attempt-one&plugin=hosted',
                             'checkoutId': 'attempt-one'},
        '/getPaymentStatus': {**identity, 'status': 'Successful'},
    }
    post = Mock(side_effect=lambda path, *_, **__: responses[path])
    monkeypatch.setattr(sandbox_booking.SandboxBooking, 'post', post)
    answers = iter(('0', '0', 'BOOK SANDBOX', 'PAY SANDBOX', ''))
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    assert sandbox_booking.main() == 0
    paths = [call.args[0] for call in post.call_args_list]
    assert paths[:5] == ['/getQuote', '/getPassengers', '/setPassengers', '/getSummary', '/createBooking']
    if option == 'book-only':
        assert len(paths) == 5
    else:
        assert paths[5:] == ['/initiatePayment', '/getPaymentStatus']
        assert 'Beachcomber payment status: Successful' in capsys.readouterr().out
