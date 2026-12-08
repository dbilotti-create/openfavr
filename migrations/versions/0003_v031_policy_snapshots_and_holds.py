"""Add period_closes.policy_snapshot_json and close_policies.hold_payment_on_pending_review.

Revision ID: 0003_v031_policy_holds
Revises: 0002_v030_vin_cache_hris
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_v031_policy_holds"
down_revision = "0002_v030_vin_cache_hris"
branch_labels = None
depends_on = None


def _cols(table_name: str) -> set[str]:
    insp = sa.inspect(op.get_bind())
    if table_name not in set(insp.get_table_names()):
        return set()
    return {c["name"] for c in insp.get_columns(table_name)}


def upgrade() -> None:
    if "policy_snapshot_json" not in _cols("period_closes"):
        op.add_column(
            "period_closes",
            sa.Column("policy_snapshot_json", sa.Text(), nullable=False, server_default=sa.text("'{}'")),
        )
    if "hold_payment_on_pending_review" not in _cols("close_policies"):
        op.add_column(
            "close_policies",
            sa.Column("hold_payment_on_pending_review", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )


def downgrade() -> None:
    if "hold_payment_on_pending_review" in _cols("close_policies"):
        op.drop_column("close_policies", "hold_payment_on_pending_review")
    if "policy_snapshot_json" in _cols("period_closes"):
        op.drop_column("period_closes", "policy_snapshot_json")
