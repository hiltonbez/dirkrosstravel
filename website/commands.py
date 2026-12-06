import re
from datetime import timedelta

import click
from flask_migrate import upgrade

from . import ROOT
from .models import BookingJourney, Enquiry, PaymentAttempt, Quote, User, db, now
from .seed import seed
from .sync import sync_catalogue


def register_commands(app):
    @app.cli.command('init-db')
    def init_db():
        """Apply migrations and add starter resort content (no invented prices)."""
        upgrade(directory=str(ROOT / 'migrations'))
        seed()
        from .hybrid_content import setup_hybrid
        setup_hybrid()
        click.echo('Database ready. Starter resorts added without placeholder prices.')

    @app.cli.command('setup-hybrid')
    def setup_hybrid_content():
        """Add Concept 5 content once without replacing editorial changes."""
        from .hybrid_content import setup_hybrid
        setup_hybrid()
        click.echo('Hybrid guides and sourced planning facts ready.')

    @app.cli.command('create-admin')
    @click.option('--email', prompt=True)
    @click.password_option()
    def create_admin(email, password):
        email = email.strip().lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email) or len(email) > 254:
            raise click.ClickException('Please use a valid email address.')
        if len(password) < 12:
            raise click.ClickException('Use an admin password of at least 12 characters.')
        if db.session.execute(db.select(User).where(User.email == email)).scalar_one_or_none():
            raise click.ClickException('An administrator with this email already exists.')
        user = User(email=email)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        click.echo('Administrator created. Sign in at /admin/login.')

    @app.cli.command('reset-admin')
    @click.option('--email', prompt=True)
    @click.password_option(prompt='New admin password', confirmation_prompt=True)
    def reset_admin(email, password):
        """Create or reset an administrator without exposing the password."""
        email = email.strip().lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email) or len(email) > 254:
            raise click.ClickException('Please use a valid email address.')
        if len(password) < 12:
            raise click.ClickException('Use an admin password of at least 12 characters.')
        user = db.session.execute(db.select(User).where(User.email == email)).scalar_one_or_none()
        created = user is None
        if created:
            user = User(email=email)
            db.session.add(user)
        user.set_password(password)
        db.session.commit()
        click.echo('Administrator created.' if created else 'Administrator password updated.')

    @app.cli.command('send-tribe-leads')
    @click.option('--limit', type=click.IntRange(1, 500), default=50, show_default=True)
    def send_tribe_leads(limit):
        """Send enquiries that are not in TribeTravel yet (each one only once)."""
        from .tribe_leads import secret, send_pending
        if not secret(app):
            raise click.ClickException('No TribeTravel lead secret is set (TRIBE_LEAD_SECRET or instance/tribe-lead-secret).')
        sent, tried = send_pending(app, limit=limit)
        click.echo(f'Sent {sent} of {tried} enquiries to TribeTravel.')

    @app.cli.command('sync-supplier')
    def sync_supplier():
        """Refresh supplier content and daily specials; new specials are published."""
        from flask import current_app
        click.echo(sync_catalogue(current_app.extensions['beachcomber']))

    @app.cli.command('purge-quotes')
    def purge_quotes():
        """Remove expired quote drafts and retain submitted booking records."""
        expired = Quote.expires < now()
        db.session.execute(db.delete(BookingJourney).where(
            BookingJourney.quote_id.in_(db.select(Quote.id).where(expired)),
            BookingJourney.phase.not_in(('creating', 'booking_unknown', 'booked')),
        ))
        db.session.execute(db.delete(Quote).where(expired, ~db.exists().where(BookingJourney.quote_id == Quote.id),
                                                  ~db.exists().where(Enquiry.quote_id == Quote.id)))
        db.session.commit()
        click.echo('Expired quote drafts removed.')

    @app.cli.command('refresh-featured-offers')
    def refresh_featured_offers():
        """Publish fresh supplier-verified examples without delaying page requests."""
        from .featured_offers import refresh_offers
        supplier = app.extensions['beachcomber']
        if not supplier.configured:
            raise click.ClickException('Beachcomber pricing is not configured.')
        click.echo(f'Published {refresh_offers(supplier)} verified offer prices.')

    @app.cli.command('reconcile-payments')
    @click.option('--limit', type=click.IntRange(1, 20), default=5, show_default=True)
    def reconcile_payments(limit):
        """Check due hosted payments without creating or retrying a payment."""
        from .payment_views import RECONCILIATION_WINDOW, refresh_status
        if not app.config['SELF_SERVICE_BOOKING']:
            click.echo('Self-service payments are disabled.')
            return
        timestamp = now()
        attempts = db.session.scalars(db.select(PaymentAttempt).where(
            PaymentAttempt.status == 'Pending', PaymentAttempt.next_check_at <= timestamp,
            PaymentAttempt.created >= timestamp - RECONCILIATION_WINDOW,
        ).order_by(PaymentAttempt.next_check_at).limit(limit)).all()
        states = [refresh_status(attempt) for attempt in attempts]
        click.echo(f'Checked {sum(state is not None for state in states)} payments. '
                   f'{states.count("Successful")} confirmed, {states.count("Failed")} failed, {states.count("Pending")} pending.')
