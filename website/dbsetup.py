"""Keep the live database between deploys and bring it up to date on start-up.

The hosted site keeps its SQLite database (or the DATABASE_URL database) in a
persistent volume, so enquiries, quotes and admin edits survive every new
version of the code. On start-up:

- a brand-new database is built from the models and marked as being at the
  latest migration (so later migrations apply on top of it);
- an existing database is moved forward with the migrations in migrations/,
  which only add to it and never drop content;
- an older database built before migrations were tracked is marked at the
  latest migration once its tables already match the models.
"""
from pathlib import Path

from flask_migrate import stamp, upgrade
from sqlalchemy import inspect

from .models import db

MIGRATIONS = str(Path(__file__).resolve().parent.parent / 'migrations')


def prepare_database(app):
    with app.app_context():
        tables = set(inspect(db.engine).get_table_names())
        if 'alembic_version' in tables:
            upgrade(directory=MIGRATIONS)
            app.logger.warning('Database: migrations applied (existing data kept).')
        elif tables - {'alembic_version'}:
            # Built by create_all before migrations were tracked: add any new tables, then record the version.
            db.create_all()
            stamp(directory=MIGRATIONS)
            app.logger.warning('Database: existing tables kept and marked at the latest migration.')
        else:
            db.create_all()
            stamp(directory=MIGRATIONS)
            app.logger.warning('Database: new database created at the latest migration.')
