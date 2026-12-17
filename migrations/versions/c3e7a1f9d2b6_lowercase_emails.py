"""store all emails in lowercase

Revision ID: c3e7a1f9d2b6
Revises: b5c8d2e1f3a4
Create Date: 2026-12-17 18:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c3e7a1f9d2b6'
down_revision = 'b5c8d2e1f3a4'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()

    # Safety check first: if two accounts differ only by capital letters
    # (for example "Priya@acme.com" and "priya@acme.com"), lowercasing them
    # would clash. Stop and list them so they can be sorted out by hand.
    clashes = conn.execute(sa.text(
        'SELECT lower(trim(email)) AS e, count(*) FROM "user" '
        'GROUP BY lower(trim(email)) HAVING count(*) > 1'
    )).fetchall()
    if clashes:
        emails = ", ".join(row[0] for row in clashes)
        raise RuntimeError(
            "Cannot lowercase emails: these addresses belong to more than one account "
            "when capital letters are ignored: " + emails
        )

    # Lowercase and trim every stored email (users and pending invites)
    conn.execute(sa.text('UPDATE "user" SET email = lower(trim(email)) WHERE email <> lower(trim(email))'))
    conn.execute(sa.text('UPDATE invite SET email = lower(trim(email)) WHERE email <> lower(trim(email))'))


def downgrade():
    # The original capital letters are not kept, so there is nothing to undo.
    pass
