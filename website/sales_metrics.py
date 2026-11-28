"""Aggregate sales activity for the private dashboard."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from .models import BookingJourney, DailyQuoteSearch, Enquiry, db, now

SAST = ZoneInfo('Africa/Johannesburg')


def count_quote_search():
    table = DailyQuoteSearch.__table__
    insert = postgres_insert if db.engine.dialect.name == 'postgresql' else sqlite_insert
    day = now().astimezone(SAST).date()
    statement = insert(table).values(day=day, searches=1).on_conflict_do_update(
        index_elements=[table.c.day], set_={'searches': table.c.searches + 1})
    try:
        db.session.execute(statement)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.warning('Unable to record aggregate quote search count.')


def sales_metrics():
    first_day = now().astimezone(SAST).date() - timedelta(days=29)
    start = datetime.combine(first_day, time.min, tzinfo=SAST).astimezone(timezone.utc)
    enquiries = db.session.scalar(db.select(db.func.count()).select_from(Enquiry).where(Enquiry.created >= start))
    bookings = db.session.scalar(db.select(db.func.count()).select_from(BookingJourney).where(
        BookingJourney.phase == 'booked',
        BookingJourney.details['booking']['confirmedStatus'].as_boolean().is_(True),
        BookingJourney.details['booking_requested_at'].as_string() >= start.isoformat(),
    ))
    try:
        searches, recorded_since = db.session.execute(db.select(
            db.func.sum(DailyQuoteSearch.searches), db.func.min(DailyQuoteSearch.day)
        ).where(DailyQuoteSearch.day >= first_day)).one()
    except SQLAlchemyError:
        db.session.rollback()
        searches, recorded_since = None, None
        current_app.logger.warning('Unable to read aggregate quote search counts.')
    return dict(searches=searches, recorded_since=recorded_since, enquiries=enquiries, bookings=bookings)
