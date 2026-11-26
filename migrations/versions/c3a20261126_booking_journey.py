"""Persist the private booking review for an existing quote."""
from alembic import op
import sqlalchemy as sa

revision = 'c3a20261126'
down_revision = 'f2b20261126'
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table('booking_journey'):
        return
    op.create_table(
        'booking_journey',
        sa.Column('quote_id', sa.String(36), primary_key=True),
        sa.Column('phase', sa.String(20), nullable=False),
        sa.Column('details', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('booking_journey')
