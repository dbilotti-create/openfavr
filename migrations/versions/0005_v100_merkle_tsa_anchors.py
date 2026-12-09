"""Add merkle_anchors table for OpenFAVR v1.0.0 (Rung 3 RFC 3161 TSA anchoring).

Revision ID: 0005_v100_merkle_tsa_anchors
Revises: 0004_v040_autonomous_close
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_v100_merkle_tsa_anchors"
down_revision = "0004_v040_autonomous_close"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "merkle_anchors" not in _tables():
        op.create_table(
            "merkle_anchors",
            sa.Column("anchor_id", sa.Text(), primary_key=True),
            sa.Column("tax_year", sa.Integer(), nullable=False),
            sa.Column("merkle_root_sha256", sa.Text(), nullable=False),
            sa.Column("leaf_count", sa.Integer(), nullable=False),
            sa.Column("tsa_provider", sa.Text(), nullable=False),
            sa.Column("serial_number", sa.Text(), nullable=False),
            sa.Column("gen_time_utc", sa.Text(), nullable=False),
            sa.Column("bundle_dir", sa.Text(), nullable=False),
            sa.Column("anchor_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    if "merkle_anchors" in _tables():
        op.drop_table("merkle_anchors")
