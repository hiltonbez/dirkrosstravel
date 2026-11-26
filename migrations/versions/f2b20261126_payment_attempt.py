"""Persist public Beachcomber payment attempts."""
from alembic import op
import sqlalchemy as sa

revision = 'f2b20261126'
down_revision = 'c5a20261003'
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table('payment_attempt'):
        return  # The application also creates missing tables at startup.
    op.create_table(
        'payment_attempt',
        sa.Column('return_key_hash', sa.String(64), primary_key=True),
        sa.Column('booking_number', sa.String(64), nullable=False, unique=True),
        sa.Column('amount', sa.String(10), nullable=False),
        sa.Column('option', sa.String(7), nullable=False),
        sa.Column('checkout_id', sa.Text(), nullable=True),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('next_check_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created', sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table('payment_attempt')
