"""Add vin_decode_cache and hris_webhook_deliveries tables for OpenFAVR v0.3.0.

Revision ID: 0002_v030_vin_cache_hris
Revises: 0001_initial_schema
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_v030_vin_cache_hris"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    if "vin_decode_cache" not in existing:
        op.create_table(
            "vin_decode_cache",
            sa.Column("vin", sa.Text(), primary_key=True),
            sa.Column("model_year", sa.Integer(), nullable=True),
            sa.Column("make", sa.Text(), nullable=False),
            sa.Column("model", sa.Text(), nullable=False),
            sa.Column("trim", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("body_class", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("fuel_type", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("drive_type", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("error_code", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("raw_json", sa.Text(), nullable=False),
            sa.Column("fetched_at_utc", sa.Text(), nullable=False),
        )
    if "hris_webhook_deliveries" not in existing:
        op.create_table(
            "hris_webhook_deliveries",
            sa.Column("delivery_id", sa.Text(), primary_key=True),
            sa.Column("provider", sa.Text(), nullable=False),
            sa.Column("event_type", sa.Text(), nullable=False),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("effective_date", sa.Text(), nullable=False),
            sa.Column("payload_sha256", sa.Text(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("received_at_utc", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    existing = _existing_tables()
    for table_name in ("hris_webhook_deliveries", "vin_decode_cache"):
        if table_name in existing:
            op.drop_table(table_name)
