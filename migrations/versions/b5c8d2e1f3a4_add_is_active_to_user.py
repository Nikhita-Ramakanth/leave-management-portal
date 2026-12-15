"""add is_active to user

Revision ID: b5c8d2e1f3a4
Revises: a7d3e9b2c4f1
Create Date: 2026-12-15 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b5c8d2e1f3a4'
down_revision = 'a7d3e9b2c4f1'
branch_labels = None
depends_on = None


def upgrade():
    # Every existing user starts as active (server_default fills in the existing rows)
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('is_active')
