"""Private Beachcomber sandbox workflow. Run with python -m website.sandbox_booking."""

import argparse
import json
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

from .beachcomber import BeachcomberClient, SupplierError, build_quote_payload
from .beachcomber_payment import HostedPayment
from .payment_views import sandbox_return_url

SANDBOX = 'https://api-sandbox.beachcomberonline.co.za'


def return_url(booking_number):
    key = os.getenv('SECRET_KEY')
    if not key:
        from . import ROOT
        key = (ROOT / 'instance' / 'secret-key').read_text(encoding='ascii').strip()
    if not key:
        raise ValueError('Run the sandbox payment test on the approved server.')
    return sandbox_return_url(key, booking_number)


class SandboxTransport(requests.Session):
    def post(self, url, **kwargs):
        if not url.startswith(SANDBOX + '/'):
            raise ValueError('Only the Beachcomber sandbox is supported.')
        return super().post(url, **kwargs)


class SandboxBooking(BeachcomberClient):
    BASE_URL = SANDBOX

    def __init__(self, key, username, password):
        super().__init__(key, username, password, transport=SandboxTransport())
        self.flow_token = self.token()
        self.booking = None
        self.booking_requested = False
        self.payment = None

    def step(self, path, fields):
        return self.post(path, {**fields, 'requestToken': self.flow_token})

    def quote(self, data):
        # Keep booking references server-side. The public quote strips these.
        return self.step('/getQuote', build_quote_payload(data))

    def create_booking(self, fields):
        if self.booking_requested:
            raise ValueError('Booking already attempted. Check the supplier before retrying.')
        self.booking_requested = True
        self.booking = self.step('/createBooking', fields)
        if not self.booking.get('bookingNumber'):
            raise ValueError('No booking reference returned. Check the supplier before retrying.')
        return self.booking

    def start_payment(self, option, payer, booking_surname):
        if self.payment is not None:
            raise ValueError('Payment already attempted. Check its status first.')
        self.payment = HostedPayment(self, self.booking or {}, self.flow_token, option, sandbox=True)
        return self.payment.start(payer, booking_surname, return_url(self.payment.reference))

    def payment_status(self):
        if self.payment is None:
            raise ValueError('No payment has been attempted yet.')
        return self.payment.status()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path, nargs='?', help='JSON containing synthetic quote and passenger inputs')
    parser.add_argument('--option', choices=('book-only', 'deposit', 'full'), default='book-only')
    args = parser.parse_args()
    load_dotenv()
    try:
        client = SandboxBooking(*(os.getenv('BEACHCOMBER_' + name, '') for name in ('API_KEY', 'USERNAME', 'PASSWORD')))
        print('Beachcomber sandbox authentication succeeded.')
        if args.fixture is None:
            return 0
        fixture = json.loads(args.fixture.read_text(encoding='utf-8'))
        quote = client.quote(fixture['quote'])
        rooms = quote['roomOptions']
        for index, room in enumerate(rooms):
            print(index, room.get('accomProductName', 'Room option'))
        if not rooms:
            raise ValueError('Sandbox quote returned no room options.')
        index = int(input('Room option number: '))
        if not 0 <= index < len(rooms):
            raise ValueError('Invalid room option.')
        refs = {'quoteRequestObjRef': quote['quoteRef'], 'accomObjRef': rooms[index]['roomObjRef']}
        passengers = client.step('/getPassengers', refs)['passengers']
        people = fixture['passengers']
        if len(passengers) != len(people) or not people:
            raise ValueError('Fixture passengers must match the quote.')
        passenger_fields = (
            'psObjRefName', 'psReqPaxRef', 'psAge', 'psIsBride', 'psIsGroom', 'psWeddingDate',
            'psTitle', 'psName', 'psSurname', 'psGender', 'psDOB', 'psContactNumber',
            'psFrequentFlyerAirline', 'psFrequentFlyerNumber',
        )
        for passenger, person in zip(passengers, people):
            identity = {key: passenger[key] for key in ('psObjRefName', 'psReqPaxRef')}
            passenger.update(person)
            passenger.update(identity)
            passenger['psAge'] = str(passenger['psAge'])
        edited = [{key: passenger[key] for key in passenger_fields if key in passenger} for passenger in passengers]
        plans = client.step('/setPassengers', {'quoteRequestObjRef': refs['quoteRequestObjRef'], 'passengers': edited})['mealPlans']
        for index, plan in enumerate(plans):
            print(index, plan['mealPlanDesc'], plan.get('mealPlanPriceZAR'))
        index = int(input('Meal plan number: '))
        if not 0 <= index < len(plans):
            raise ValueError('Invalid meal plan.')
        refs['mealPlanObjRef'] = plans[index]['mealPlanObjRef']
        summary_fields = dict(refs)
        summary_fields['transferProductRef'] = quote.get('transferProductRef') or ''
        summary = client.step('/getSummary', summary_fields)
        print(json.dumps({key: val for key, val in summary.items() if 'token' not in key.lower()}, indent=2))
        if input('Type BOOK SANDBOX to confirm: ') != 'BOOK SANDBOX':
            return 0
        contact = fixture['contact']
        booking = client.create_booking({**contact, **refs})
        print('Sandbox booking:', booking['bookingNumber'], 'Payment eligible:', booking.get('paymentEligible'))
        if args.option == 'book-only' or booking.get('paymentEligible') is not True:
            return 0
        field = 'depositAmount' if args.option == 'deposit' else 'totalAmount'
        print('Sandbox amount (ZAR):', booking[field])
        if input('Type PAY SANDBOX to open test checkout: ') != 'PAY SANDBOX':
            return 0
        payer = {key: contact[key] for key in ('firstname', 'surname', 'emailAddress')}
        payer['contactNumber'] = contact['mobilePhone']
        url = client.start_payment(args.option, payer, edited[0]['psSurname'])
        print('Open this single-use sandbox checkout URL:', url)
        input('Press Enter to verify the outcome after checkout: ')
        print('Beachcomber payment status:', client.payment_status())
        return 0
    except SupplierError as exc:
        print('Sandbox request failed:', exc.code, exc.status)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print('Sandbox flow stopped:', type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
