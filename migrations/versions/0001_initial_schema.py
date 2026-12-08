"""Initial OpenFAVR schema (AuthStore + FavrLedger core tables).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()

    if "users" not in existing:
        op.create_table(
            "users",
            sa.Column("user_id", sa.Text(), primary_key=True),
            sa.Column("email", sa.Text(), nullable=False, unique=True),
            sa.Column("role", sa.Text(), nullable=False),
            sa.Column("employee_id", sa.Text(), nullable=True),
            sa.Column("password_hash", sa.Text(), nullable=True),
            sa.Column("active", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_at_utc", sa.Text(), nullable=False),
        )
    if "magic_links" not in existing:
        op.create_table(
            "magic_links",
            sa.Column("token_hash", sa.Text(), primary_key=True),
            sa.Column("user_id", sa.Text(), nullable=False),
            sa.Column("expires_at_utc", sa.Text(), nullable=False),
            sa.Column("used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
    if "sessions" not in existing:
        op.create_table(
            "sessions",
            sa.Column("session_hash", sa.Text(), primary_key=True),
            sa.Column("user_id", sa.Text(), nullable=False),
            sa.Column("expires_at_utc", sa.Text(), nullable=False),
            sa.Column("revoked", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
    if "driver_action_tokens" not in existing:
        op.create_table(
            "driver_action_tokens",
            sa.Column("token_hash", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("program_id", sa.Text(), nullable=False),
            sa.Column("action_type", sa.Text(), nullable=False),
            sa.Column("expires_at_utc", sa.Text(), nullable=False),
            sa.Column("single_use", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
    if "audit_events" not in existing:
        op.create_table(
            "audit_events",
            sa.Column("seq_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("timestamp_utc", sa.Text(), nullable=False),
            sa.Column("actor_user_id", sa.Text(), nullable=False),
            sa.Column("actor_role", sa.Text(), nullable=False),
            sa.Column("action", sa.Text(), nullable=False),
            sa.Column("target_id", sa.Text(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("payload_sha256", sa.Text(), nullable=False),
            sa.Column("prev_hash", sa.Text(), nullable=False),
            sa.Column("entry_hash", sa.Text(), nullable=False),
        )
    if "processed_imap_uids" not in existing:
        op.create_table(
            "processed_imap_uids",
            sa.Column("mailbox_key", sa.Text(), nullable=False),
            sa.Column("uid", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("detail", sa.Text(), nullable=False),
            sa.Column("processed_at_utc", sa.Text(), nullable=False),
            sa.PrimaryKeyConstraint("mailbox_key", "uid"),
        )
    if "programs" not in existing:
        op.create_table(
            "programs",
            sa.Column("program_id", sa.Text(), primary_key=True),
            sa.Column("config_json", sa.Text(), nullable=False),
        )
    if "employees" not in existing:
        op.create_table(
            "employees",
            sa.Column("employee_id", sa.Text(), primary_key=True),
            sa.Column("employee_json", sa.Text(), nullable=False),
        )
    if "employee_events" not in existing:
        op.create_table(
            "employee_events",
            sa.Column("event_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("effective_date", sa.Text(), nullable=False),
            sa.Column("event_type", sa.Text(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
        )
    if "declarations" not in existing:
        op.create_table(
            "declarations",
            sa.Column("decl_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("declaration_type", sa.Text(), nullable=False),
            sa.Column("submitted_date", sa.Text(), nullable=False),
            sa.Column("coverage_start_date", sa.Text(), nullable=False),
            sa.Column("policy_expiration_date", sa.Text(), nullable=True),
            sa.Column("declaration_json", sa.Text(), nullable=False),
        )
    if "mileage_trips" not in existing:
        op.create_table(
            "mileage_trips",
            sa.Column("trip_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("trip_date", sa.Text(), nullable=False),
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("trip_json", sa.Text(), nullable=False),
        )
    if "shortfall_claims" not in existing:
        op.create_table(
            "shortfall_claims",
            sa.Column("claim_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("state", sa.Text(), nullable=False),
            sa.Column("documented_actual_cost", sa.Text(), nullable=False),
            sa.Column("approved_true_up", sa.Text(), nullable=False),
            sa.Column("receipt_ref", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
        )
    if "period_closes" not in existing:
        op.create_table(
            "period_closes",
            sa.Column("period_ym", sa.Text(), primary_key=True),
            sa.Column("tax_year", sa.Integer(), nullable=False),
            sa.Column("quarter", sa.Integer(), nullable=False),
            sa.Column("snapshot_id", sa.Text(), nullable=False),
            sa.Column("snapshot_sha256", sa.Text(), nullable=False),
            sa.Column("plan_compliant", sa.Integer(), nullable=False),
            sa.Column("qualifying_count", sa.Integer(), nullable=False),
            sa.Column("total_tax_free", sa.Text(), nullable=False),
            sa.Column("total_taxable_wages", sa.Text(), nullable=False),
            sa.Column("total_true_up", sa.Text(), nullable=False),
            sa.Column("total_employer_fica", sa.Text(), nullable=False),
            sa.Column("seal_sha256", sa.Text(), nullable=False),
        )
    existing_indexes = {
        idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes("period_closes")
    }
    if "idx_period_closes_canon_ym" not in existing_indexes:
        op.create_index(
            "idx_period_closes_canon_ym",
            "period_closes",
            ["tax_year", "period_ym"],
            unique=True,
        )
    if "encrypted_documents" not in existing:
        op.create_table(
            "encrypted_documents",
            sa.Column("doc_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("doc_type", sa.Text(), nullable=False),
            sa.Column("sha256", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Text(), nullable=False),
            sa.Column("content_blob", sa.LargeBinary(), nullable=False),
            sa.Column("encrypted", sa.Integer(), nullable=False),
        )
    if "declaration_reviews" not in existing:
        op.create_table(
            "declaration_reviews",
            sa.Column("decl_id", sa.Text(), primary_key=True),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("confidence", sa.Float(), nullable=False),
            sa.Column("issues_json", sa.Text(), nullable=False),
            sa.Column("reviewer_note", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("updated_at", sa.Text(), nullable=False),
        )
    if "export_artifacts" not in existing:
        op.create_table(
            "export_artifacts",
            sa.Column("artifact_id", sa.Text(), primary_key=True),
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("artifact_type", sa.Text(), nullable=False),
            sa.Column("employee_id", sa.Text(), nullable=True),
            sa.Column("filename", sa.Text(), nullable=False),
            sa.Column("file_path", sa.Text(), nullable=False),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("sha256", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Text(), nullable=False),
        )
    if "period_adjustments" not in existing:
        op.create_table(
            "period_adjustments",
            sa.Column("adj_id", sa.Text(), primary_key=True),
            sa.Column("target_open_period_ym", sa.Text(), nullable=False),
            sa.Column("original_closed_period_ym", sa.Text(), nullable=False),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("adjustment_type", sa.Text(), nullable=False),
            sa.Column("tax_free_delta", sa.Text(), nullable=False),
            sa.Column("taxable_delta", sa.Text(), nullable=False),
            sa.Column("true_up_delta", sa.Text(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Text(), nullable=False),
        )
    if "period_line_items" not in existing:
        op.create_table(
            "period_line_items",
            sa.Column("period_ym", sa.Text(), nullable=False),
            sa.Column("employee_id", sa.Text(), nullable=False),
            sa.Column("employee_name", sa.Text(), nullable=False),
            sa.Column("state", sa.Text(), nullable=False),
            sa.Column("active_days", sa.Integer(), nullable=False),
            sa.Column("days_in_month", sa.Integer(), nullable=False),
            sa.Column("substantiated_miles", sa.Text(), nullable=False),
            sa.Column("fixed_paid", sa.Text(), nullable=False),
            sa.Column("variable_paid", sa.Text(), nullable=False),
            sa.Column("high_mileage_paid", sa.Text(), nullable=False),
            sa.Column("ca_2802_true_up", sa.Text(), nullable=False),
            sa.Column("irs_standard_cap", sa.Text(), nullable=False),
            sa.Column("tax_free_reimbursement", sa.Text(), nullable=False),
            sa.Column("taxable_high_mileage_wages", sa.Text(), nullable=False),
            sa.Column("taxable_noncompliant_excess", sa.Text(), nullable=False),
            sa.Column("employer_fica_tax", sa.Text(), nullable=False),
            sa.Column("depreciation_in_fixed", sa.Text(), nullable=False),
            sa.Column("compliant", sa.Integer(), nullable=False),
            sa.Column("reasons_json", sa.Text(), nullable=False),
            sa.PrimaryKeyConstraint("period_ym", "employee_id"),
        )
    if "close_policies" not in existing:
        op.create_table(
            "close_policies",
            sa.Column("program_id", sa.Text(), primary_key=True),
            sa.Column("auto_heal_strict_state_floor", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    existing = _existing_tables()
    if "period_closes" in existing:
        existing_indexes = {
            idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes("period_closes")
        }
        if "idx_period_closes_canon_ym" in existing_indexes:
            op.drop_index("idx_period_closes_canon_ym", table_name="period_closes")
    for table_name in (
        "close_policies",
        "period_line_items",
        "period_adjustments",
        "export_artifacts",
        "declaration_reviews",
        "encrypted_documents",
        "period_closes",
        "shortfall_claims",
        "mileage_trips",
        "declarations",
        "employee_events",
        "employees",
        "programs",
        "processed_imap_uids",
        "audit_events",
        "driver_action_tokens",
        "sessions",
        "magic_links",
        "users",
    ):
        if table_name in existing:
            op.drop_table(table_name)
