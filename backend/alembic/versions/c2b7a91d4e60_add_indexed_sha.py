"""add indexed_sha to repos

Revision ID: c2b7a91d4e60
Revises: 4e549058656c
"""

from alembic import op
import sqlalchemy as sa


revision = "c2b7a91d4e60"
down_revision = "4e549058656c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "repos",
        sa.Column("indexed_sha", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("repos", "indexed_sha")