"""add organization branding

Revision ID: d4f8b2a6e1c7
Revises: c3e7a1f9d2b6
Create Date: 2026-12-18 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd4f8b2a6e1c7'
down_revision = 'c3e7a1f9d2b6'
branch_labels = None
depends_on = None


def upgrade():
    # All new columns are optional, so existing organizations keep working unchanged.
    with op.batch_alter_table('organization', schema=None) as batch_op:
        batch_op.add_column(sa.Column('short_name', sa.String(length=30), nullable=True))
        batch_op.add_column(sa.Column('display_name', sa.String(length=150), nullable=True))
        batch_op.add_column(sa.Column('brand_colour', sa.String(length=7), nullable=True))
        batch_op.add_column(sa.Column('logo', sa.LargeBinary(), nullable=True))
        batch_op.add_column(sa.Column('logo_mimetype', sa.String(length=20), nullable=True))
        batch_op.create_unique_constraint('uq_organization_short_name', ['short_name'])


def downgrade():
    with op.batch_alter_table('organization', schema=None) as batch_op:
        batch_op.drop_constraint('uq_organization_short_name', type_='unique')
        batch_op.drop_column('logo_mimetype')
        batch_op.drop_column('logo')
        batch_op.drop_column('brand_colour')
        batch_op.drop_column('display_name')
        batch_op.drop_column('short_name')
