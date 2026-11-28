"""Store aggregate quote search counts."""
from alembic import op
import sqlalchemy as sa

revision = 'e1d20261128'
down_revision = 'c3a20261126'
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table('daily_quote_search'):
        return
    op.create_table(
        'daily_quote_search',
        sa.Column('day', sa.Date(), primary_key=True),
        sa.Column('searches', sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table('daily_quote_search')
