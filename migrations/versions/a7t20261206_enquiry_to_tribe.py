"""Record when each enquiry was sent to TribeTravel.

Revision ID: a7t20261206
Revises: e1d20261128
Create Date: 2026-12-06
"""
from alembic import op
import sqlalchemy as sa

revision = 'a7t20261206'
down_revision = 'e1d20261128'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('enquiry') as batch:
        batch.add_column(sa.Column('tribe_sent_at', sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column('tribe_result', sa.String(length=120), nullable=False, server_default=''))


def downgrade():
    with op.batch_alter_table('enquiry') as batch:
        batch.drop_column('tribe_result')
        batch.drop_column('tribe_sent_at')
