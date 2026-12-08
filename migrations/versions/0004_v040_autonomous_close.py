"""Add autonomous_close_runs and paycheck_reconciliations tables for OpenFAVR v0.4.0 (Rung 2).

Revision ID: 0004_v040_autonomous_close
Revises: 0003_v031_policy_holds
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_v040_autonomous_close"
down_revision = "0003_v031_policy_holds"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _tables()
    if "autonomous_close_runs" not in existing:
        op.create_table(
            "autonomous_close_runs",
            sa.Column("run_id", sa.Text(), primary_key=True),
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("stage", sa.Text(), nullable=False),
            sa.Column("as_of_date", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("auto_approved", sa.Integer(), nullable=False),
            sa.Column("exceptions_json", sa.Text(), nullable=False),
            sa.Column("nudges_json", sa.Text(), nullable=False),
            sa.Column("drift_json", sa.Text(), nullable=False),
            sa.Column("true_up_total", sa.Text(), nullable=False),
            sa.Column("reserve_cap", sa.Text(), nullable=False),
            sa.Column("seal_sha256", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("created_at", sa.Text(), nullable=False),
        )
    if "paycheck_reconciliations" not in existing:
        op.create_table(
            "paycheck_reconciliations",
            sa.Column("recon_id", sa.Text(), primary_key=True),
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("provider", sa.Text(), nullable=False),
            sa.Column("batch_ref", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("expected_total", sa.Text(), nullable=False),
            sa.Column("actual_total", sa.Text(), nullable=False),
            sa.Column("net_delta", sa.Text(), nullable=False),
            sa.Column("employee_deltas_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    existing = _tables()
    if "paycheck_reconciliations" in existing:
        op.drop_table("paycheck_reconciliations")
    if "autonomous_close_runs" in existing:
        op.drop_table("autonomous_close_runs")
