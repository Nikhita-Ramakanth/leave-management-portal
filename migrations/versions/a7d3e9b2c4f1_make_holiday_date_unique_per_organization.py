"""make holiday date unique per organization

Revision ID: a7d3e9b2c4f1
Revises: 12f5880025e8
Create Date: 2026-12-14 08:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7d3e9b2c4f1'
down_revision = '12f5880025e8'
branch_labels = None
depends_on = None


def upgrade():
    # Old rule: a date could exist only once in the whole database.
    # New rule: a date can exist once per organization.
    with op.batch_alter_table('holiday', schema=None) as batch_op:
        batch_op.drop_constraint('holiday_date_key', type_='unique')
        batch_op.create_unique_constraint('uq_holiday_org_date', ['organization_id', 'date'])


def downgrade():
    with op.batch_alter_table('holiday', schema=None) as batch_op:
        batch_op.drop_constraint('uq_holiday_org_date', type_='unique')
        batch_op.create_unique_constraint('holiday_date_key', ['date'])
