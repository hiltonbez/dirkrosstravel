"""Beachcomber's hosted checkout protocol for a single payment attempt."""

import re
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from .beachcomber import SupplierError


PAYMENT_FIELDS = {'deposit': 'depositAmount', 'full': 'totalAmount'}
PAYER_FIELDS = ('firstname', 'surname', 'emailAddress', 'contactNumber')
PAYMENT_STATUSES = ('Successful', 'Pending', 'Failed')


def payable_amount(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9]{1,7}\.[0-9]{2}', value) is not None and Decimal(value) > 0


def matches_amount(received, expected):
    # Beachcomber can return a comma decimal separator in live payment responses.
    return (isinstance(received, str) and re.fullmatch(r'[0-9]{1,7}(?:[.,][0-9]{1,2})?', received) is not None
            and payable_amount(expected) and Decimal(received.replace(',', '.')) == Decimal(expected))


def valid_checkout_url(value, host='secure.peachpayments.com', checkout_id=None):
    if not isinstance(value, str) or any(character.isspace() for character in value):
        return False
    try:
        url = urlsplit(value)
        if url.scheme != 'https' or url.netloc.lower() not in (host, host + ':443') or url.fragment:
            return False
        if host == 'testsecure.peachpayments.com' and url.path in ('/checkout', '/checkout/'):
            params = parse_qs(url.query, keep_blank_values=True, max_num_fields=2)
            plugins = params.get('plugin', [])
            return (bool(checkout_id) and params.get('checkoutId') == [checkout_id]
                    and bool(re.fullmatch(r'[A-Za-z0-9_.-]+', checkout_id))
                    and params.keys() <= {'checkoutId', 'plugin'}
                    and (not plugins or len(plugins) == 1 and bool(re.fullmatch(r'[A-Za-z0-9_.-]+', plugins[0]))))
        return url.path.startswith('/checkout/') and len(url.path) > len('/checkout/')
    except ValueError:
        return False


class HostedPayment:
    def __init__(self, client, booking, flow_token, option, *, sandbox=False):
        if booking.get('paymentEligible') is not True:
            raise ValueError('This booking is ineligible for online payment.')
        if not isinstance(option, str) or option not in PAYMENT_FIELDS:
            raise ValueError('Choose a deposit or full payment.')
        amount = booking.get(PAYMENT_FIELDS[option])
        if not payable_amount(amount):
            raise ValueError('Invalid payable amount from Beachcomber.')
        reference = booking.get('bookingNumber')
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError('The booking reference is required.')
        if flow_token is not None and (not isinstance(flow_token, str) or not flow_token.strip()):
            raise ValueError('Use the original agent token, or None for a public booking.')
        self.client = client
        self.reference = reference
        self.amount = amount
        self.flow_token = flow_token
        self.checkout_host = 'testsecure.peachpayments.com' if sandbox else 'secure.peachpayments.com'
        self.checkout_id = None
        self._requested = False

    def _matches(self, result):
        return (isinstance(result, dict) and result.get('bookingNumber') == self.reference
                and result.get('currency') == 'ZAR' and matches_amount(result.get('amount'), self.amount))

    def start(self, payer, booking_surname, return_url):
        if self._requested:
            raise ValueError('Payment already attempted. Check its status first.')
        contact = {field: payer.get(field) for field in PAYER_FIELDS}
        if any(not isinstance(value, str) or not value.strip() for value in (*contact.values(), booking_surname)):
            raise ValueError('Provide the payer contact details and passenger surname.')
        self._requested = True
        result = self.client.post('/initiatePayment', {
            **contact, 'bookingNumber': self.reference, 'bookingSurname': booking_surname,
            'amount': self.amount, 'returnUrl': return_url,
        }, flow_token=self.flow_token)
        if not self._matches(result):
            raise SupplierError('Beachcomber returned an unexpected checkout response.', 'invalid_checkout')
        checkout_id = result.get('checkoutId')
        if not isinstance(checkout_id, str) or not checkout_id.strip():
            raise SupplierError('Beachcomber returned an incomplete checkout response.', 'invalid_checkout')
        if not valid_checkout_url(result.get('redirectUrl'), self.checkout_host, checkout_id):
            raise SupplierError('Beachcomber returned an unexpected checkout response.', 'invalid_checkout')
        self.checkout_id = checkout_id
        return result['redirectUrl']

    def status(self):
        if not self._requested:
            raise ValueError('No payment has been attempted yet.')
        return verified_status(self.client, self.reference, self.amount, self.flow_token)


def verified_status(client, reference, amount, flow_token=None):
    result = client.post('/getPaymentStatus', {'bookingNumber': reference}, flow_token=flow_token)
    if (not isinstance(result, dict) or result.get('bookingNumber') != reference or result.get('currency') != 'ZAR'
            or not matches_amount(result.get('amount'), amount) or result.get('status') not in PAYMENT_STATUSES):
        raise SupplierError('Beachcomber returned an unexpected payment status.', 'invalid_payment_status')
    return result['status']
