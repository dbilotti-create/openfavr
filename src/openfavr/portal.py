"""Role-gated portal service orchestrating driver onboarding, mileage, claims, and monthly closes."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .auth import AuthStore, AuthError
from .calendar_harvester import harvest_ics_trips
from .calculator import calculate_driver_rate, resolve_standard_auto
from .clocks import dispatch_alerts, evaluate_compliance_clocks
from .crypto import PiiVault
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .db import is_postgres_dsn
from .dec_page_parser import parse_insurance_dec_page_pdf, validate_vin_check_digit
from .driver_inbox import parse_inbound_driver_email
from .exporters import (
    export_adp_csv,
    export_gl_journal_csv,
    export_gusto_csv,
    export_rippling_csv,
)
from .ledger import FavrLedger, PeriodAlreadyClosedError, canonical_period_ym
from .io_helpers import load_roster_csv, load_roster_csv_text
from .mileage_validator import audit_mileage_logs, parse_mileage_csv
from .models import Employee, FavrProgramConfig, MileageTrip, VehicleDeclaration, q_cent
from .paths import resolve_demo_dir, resolve_snapshot_dir
from .pdf_renderer import render_plan_document_pdf
from .storage import DownloadSigner
from .vin_decoder import NhtsaVpicClient, cross_check_declaration_against_vpic
from .vision_ocr import VisionOcrExtractor


class FavrPortalService:
    """Unified RBAC-enforced service backing the web portal and automated workflows."""

    def __init__(
        self,
        db_path: Path | str,
        ratebook_db: Path | str | None = None,
        snapshot_dir: Path | str | None = None,
        pii_vault: PiiVault | None = None,
    ) -> None:
        self.db_path: Path | str = str(db_path) if is_postgres_dsn(db_path) else Path(db_path)
        self.pii_vault = pii_vault
        self.ledger = FavrLedger(self.db_path, pii_vault=pii_vault)
        self.auth = AuthStore(self.db_path)
        self.ratebook_db = ratebook_db
        self.snapshot_dir = resolve_snapshot_dir(snapshot_dir)

    def _store(self, apply_bls_cpi: bool | None = None, program_id: str | None = None) -> SnapshotStore:
        use_cpi = apply_bls_cpi
        if use_cpi is None and program_id is not None:
            try:
                use_cpi = self.ledger.get_program(program_id).apply_bls_insurance_cpi
            except KeyError:
                use_cpi = True
        if use_cpi is None:
            use_cpi = True
        return SnapshotStore(
            self.snapshot_dir,
            ratebook_db=self.ratebook_db,
            apply_bls_insurance_cpi=use_cpi,
        )

    def setup_program_and_roster(
        self,
        token: str | None,
        program_id: str,
        program: FavrProgramConfig,
        employees: list[Employee],
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"admin"})
        self.ledger.upsert_program(program_id, program)
        for emp in employees:
            self.ledger.upsert_employee(emp)
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "program_roster_configured",
            program_id,
            {"program_name": program.program_name, "employee_count": len(employees)},
        )
        return {"program_id": program_id, "employee_count": len(employees)}

    def _canonical_attestation_text(self, ownership_type: str, no_prohibited_attested: bool) -> str:
        if ownership_type == "leased":
            base = (
                "Rev. Proc. 2019-46 §6.06(1)(e) Lessee Attestation: I have not claimed, and will not claim, "
                "lease-payment or actual-expense deductions prohibited under Rev. Proc. 2019-46 §6.05-§6.06 "
                "on the leased vehicle covered by this FAVR allowance."
            )
        else:
            base = (
                "Rev. Proc. 2019-46 §6.06(1)(e) Owner Attestation: I have not claimed, and will not claim, "
                "MACRS accelerated depreciation, Section 179 expensing, or actual-expense deductions "
                "prohibited under Rev. Proc. 2019-46 §6.05-§6.06 on the covered automobile."
            )
        return base if no_prohibited_attested else f"DECLINED: {base}"

    def _execute_section_606_onboarding(
        self,
        actor_user_id: str,
        actor_role: str,
        program_id: str,
        employee_id: str,
        vin: str,
        make: str,
        model: str,
        model_year: int,
        purchase_or_cap_cost: Decimal,
        odometer_reading: int,
        dec_page_pdf_bytes: bytes,
        signer_name: str,
        signer_ip: str = "127.0.0.1",
        submitted_date: date | None = None,
        coverage_start_date: date | None = None,
        declaration_type: str = "auto",
        ownership_type: str = "owned",
        no_prohibited_depreciation_attested: bool = True,
        cost_as_new: Decimal | None = None,
        first_allowance_year: int | None = None,
        first_year_standard_auto_cost: Decimal | None = None,
        verify_vin_vpic: bool = False,
        vpic_client: NhtsaVpicClient | None = None,
    ) -> dict[str, Any]:
        make_clean = make.strip()
        model_clean = model.strip()
        signer_clean = signer_name.strip()
        if not make_clean or not model_clean or not signer_clean:
            raise ValueError("Vehicle make, model, and legal signer_name are required for §6.06 onboarding")
        own_clean = ownership_type.strip().lower()
        if own_clean not in {"owned", "leased"}:
            raise ValueError(f"Unsupported ownership_type {ownership_type!r}; expected 'owned' or 'leased'")

        program = self.ledger.get_program(program_id)
        store = self._store()
        std_auto = resolve_standard_auto(program, store)
        sub_date = submitted_date or date.today()
        cov_start = coverage_start_date or sub_date

        vin_clean = vin.strip().upper()
        vin_ok = validate_vin_check_digit(vin_clean)
        vision_ocr = VisionOcrExtractor.from_env()
        dec_ext = parse_insurance_dec_page_pdf(
            dec_page_pdf_bytes,
            required_limits=program.required_insurance_limits,
            as_of_date=sub_date,
            ocr_callback=vision_ocr.extract_dec_page_text if vision_ocr is not None else None,
            expected_vin=vin_clean,
        )

        std_cost = q_cent(std_auto.invoice_price if std_auto.invoice_price is not None else std_auto.msrp)
        prior_vin_decls = sorted(
            [
                d
                for d in self.ledger.list_declarations(employee_id=employee_id)
                if vin_clean and (d.vin or "").strip().upper() == vin_clean
            ],
            key=lambda d: (d.coverage_start_date, d.submitted_date),
        )
        earliest_vin_decl = prior_vin_decls[0] if prior_vin_decls else None
        resolved_first_year = (
            first_allowance_year
            if first_allowance_year is not None
            else (
                (earliest_vin_decl.first_allowance_year or earliest_vin_decl.coverage_start_date.year)
                if earliest_vin_decl is not None
                else program.tax_year
            )
        )
        first_yr_std = (
            q_cent(first_year_standard_auto_cost)
            if first_year_standard_auto_cost is not None
            else (
                q_cent(earliest_vin_decl.first_year_standard_auto_cost)
                if (earliest_vin_decl is not None and earliest_vin_decl.first_year_standard_auto_cost is not None)
                else std_cost
            )
        )
        min_cost = q_cent(first_yr_std * Decimal("0.90"))
        cost_q = q_cent(purchase_or_cap_cost)
        cost_new_q = (
            q_cent(cost_as_new)
            if cost_as_new is not None
            else (
                q_cent(earliest_vin_decl.cost_as_new)
                if (earliest_vin_decl is not None and earliest_vin_decl.cost_as_new is not None)
                else None
            )
        )
        effective_emp_cost = cost_new_q if cost_new_q is not None else cost_q
        cost_ok = effective_emp_cost >= min_cost
        age_ok = (program.tax_year - model_year) <= program.retention_years
        vpic_verification: dict[str, Any] | None = None
        if verify_vin_vpic:
            client = vpic_client or NhtsaVpicClient(self.db_path)
            decoded = client.decode_vin(vin_clean, store=store)
            vpic_verification = cross_check_declaration_against_vpic(
                decoded,
                declared_make=make_clean,
                declared_model=model_clean,
                declared_year=model_year,
                standard_auto_cost=first_yr_std,
                declared_cost_as_new=effective_emp_cost,
            )
        vpic_ok = bool(vpic_verification["verified"]) if vpic_verification is not None else True
        att_flag = bool(no_prohibited_depreciation_attested)
        att_text = self._canonical_attestation_text(own_clean, att_flag)
        limits_verified = bool(dec_ext.meets_program_limits and not dec_ext.needs_human_review)

        esign_payload = {
            "program_id": program_id,
            "employee_id": employee_id,
            "vin": vin_clean,
            "make": make_clean,
            "model": model_clean,
            "model_year": model_year,
            "ownership_type": own_clean,
            "purchase_or_cap_cost": str(cost_q),
            "cost_as_new": str(cost_new_q) if cost_new_q is not None else None,
            "odometer_reading": odometer_reading,
            "dec_page_sha256": dec_ext.document_sha256,
            "no_prohibited_depreciation_attested": att_flag,
            "attestation_text": att_text,
            "signer_name": signer_clean,
            "signer_ip": signer_ip,
            "submitted_date": sub_date.isoformat(),
        }
        esign_sha256 = hashlib.sha256(json.dumps(esign_payload, sort_keys=True).encode("utf-8")).hexdigest()

        decl_req = declaration_type.strip().lower()
        is_prior_renewal = earliest_vin_decl is not None and (
            program.tax_year > resolved_first_year
            or cov_start > earliest_vin_decl.coverage_start_date
            or sub_date > earliest_vin_decl.submitted_date
            or decl_req == "auto"
        )
        if decl_req == "annual" or is_prior_renewal:
            resolved_decl_type: str = "annual"
        else:
            resolved_decl_type = "initial"

        decl = VehicleDeclaration(
            employee_id=employee_id,
            declaration_type="annual" if resolved_decl_type == "annual" else "initial",
            submitted_date=sub_date,
            coverage_start_date=cov_start,
            make=make_clean,
            model=model_clean,
            model_year=model_year,
            vin=vin_clean,
            purchase_or_cap_cost=cost_q,
            ownership_type=own_clean,  # type: ignore[arg-type]
            cost_as_new=cost_new_q,
            first_allowance_year=resolved_first_year,
            first_year_standard_auto_cost=first_yr_std,
            insurance_limits_verified=limits_verified,
            insurance_limits_str=dec_ext.limits_str or program.required_insurance_limits,
            policy_expiration_date=dec_ext.policy_expiration_date,
            odometer_reading=odometer_reading,
            no_prohibited_depreciation_attested=att_flag,
            attestation_text=att_text,
            signer_name=signer_clean,
            annualized_insurance_premium=dec_ext.annualized_premium,
        )
        decl_id = f"DECL-{employee_id}-{sub_date.isoformat()}-{esign_sha256[:8]}"
        self.ledger.record_declaration(decl_id, decl)
        if dec_ext.needs_human_review or not limits_verified:
            self.ledger.record_declaration_review(
                decl_id=decl_id,
                employee_id=employee_id,
                status="pending",
                confidence=dec_ext.confidence,
                issues=dec_ext.issues,
            )
        doc_id = f"DOC-{decl_id}"
        self.ledger.store_document(
            doc_id=doc_id,
            employee_id=employee_id,
            doc_type="insurance_dec_page",
            raw_bytes=dec_page_pdf_bytes,
            created_at=sub_date.isoformat(),
        )

        dec_audit_payload = dec_ext.model_dump(mode="json")
        if self.pii_vault is not None:
            for pii_field in ("vin", "policy_number", "named_insured"):
                if dec_audit_payload.get(pii_field):
                    dec_audit_payload[pii_field] = "[REDACTED_PII]"

        self.auth.append_audit_event(
            actor_user_id,
            actor_role,
            "dec_page_parsed",
            decl_id,
            dec_audit_payload,
        )
        self.auth.append_audit_event(
            actor_user_id,
            actor_role,
            "section_606_esigned",
            decl_id,
            {
                "esign_sha256": esign_sha256,
                "declaration_type": resolved_decl_type,
                "first_allowance_year": resolved_first_year,
                "first_year_standard_auto_cost": str(first_yr_std),
                "cost_as_new": str(cost_new_q) if cost_new_q is not None else None,
                "vin_valid": vin_ok,
                "vin_matches": dec_ext.vin_matches,
                "cost_ok": cost_ok,
                "age_ok": age_ok,
                "ownership_type": own_clean,
                "no_prohibited_depreciation_attested": att_flag,
                "limits_verified": limits_verified,
                "vpic_verified": vpic_ok,
            },
        )

        return {
            "decl_id": decl_id,
            "document_id": doc_id,
            "pii_encrypted": self.pii_vault is not None,
            "employee_id": employee_id,
            "declaration_type": resolved_decl_type,
            "first_allowance_year": resolved_first_year,
            "first_year_standard_auto_cost": str(first_yr_std),
            "cost_as_new": str(cost_new_q) if cost_new_q is not None else None,
            "vin": vin_clean,
            "vin_valid": vin_ok,
            "vin_matches_dec_page": dec_ext.vin_matches,
            "make": make_clean,
            "model": model_clean,
            "model_year": model_year,
            "ownership_type": own_clean,
            "no_prohibited_depreciation_attested": att_flag,
            "attestation_text": att_text,
            "signer_name": signer_clean,
            "cost_meets_90pct": cost_ok,
            "vehicle_age_compliant": age_ok,
            "limits_verified": limits_verified,
            "vpic_verification": vpic_verification,
            "dec_page": dec_ext.model_dump(mode="json"),
            "esign_sha256": esign_sha256,
            "compliant_on_submission": (
                vin_ok and cost_ok and age_ok and limits_verified and att_flag and vpic_ok
            ),
        }

    def driver_onboard_section_606(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        vin: str,
        make: str,
        model: str,
        model_year: int,
        purchase_or_cap_cost: Decimal,
        odometer_reading: int,
        dec_page_pdf_bytes: bytes,
        signer_name: str,
        signer_ip: str = "127.0.0.1",
        submitted_date: date | None = None,
        coverage_start_date: date | None = None,
        declaration_type: str = "auto",
        ownership_type: str = "owned",
        no_prohibited_depreciation_attested: bool = True,
        cost_as_new: Decimal | None = None,
        first_allowance_year: int | None = None,
        first_year_standard_auto_cost: Decimal | None = None,
        verify_vin_vpic: bool = False,
        vpic_client: NhtsaVpicClient | None = None,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        return self._execute_section_606_onboarding(
            actor_user_id=principal.user_id,
            actor_role=principal.role,
            program_id=program_id,
            employee_id=employee_id,
            vin=vin,
            make=make,
            model=model,
            model_year=model_year,
            purchase_or_cap_cost=purchase_or_cap_cost,
            odometer_reading=odometer_reading,
            dec_page_pdf_bytes=dec_page_pdf_bytes,
            signer_name=signer_name,
            signer_ip=signer_ip,
            submitted_date=submitted_date,
            coverage_start_date=coverage_start_date,
            declaration_type=declaration_type,
            ownership_type=ownership_type,
            no_prohibited_depreciation_attested=no_prohibited_depreciation_attested,
            cost_as_new=cost_as_new,
            first_allowance_year=first_allowance_year,
            first_year_standard_auto_cost=first_year_standard_auto_cost,
            verify_vin_vpic=verify_vin_vpic,
            vpic_client=vpic_client,
        )

    def _execute_mileage_upload(
        self,
        actor_user_id: str,
        actor_role: str,
        program_id: str,
        employee_id: str,
        csv_text: str,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        program = self.ledger.get_program(program_id)
        trips = parse_mileage_csv(
            csv_text,
            default_employee_id=employee_id,
            allow_file_path=False,
            received_date=as_of_date or date.today(),
        )
        for t in trips:
            if t.employee_id != employee_id:
                raise AuthError(
                    f"CSV contains trip {t.trip_id} for '{t.employee_id}' while uploading for '{employee_id}'",
                    status_code=403,
                )

        employees = [e for e in self.ledger.list_employees() if e.employee_id == employee_id]
        decls = self.ledger.list_declarations(employee_id=employee_id)
        audit = audit_mileage_logs(trips, employees, decls, program, as_of_date=as_of_date)
        if audit.valid_trips:
            self.ledger.record_trips(audit.valid_trips)

        self.auth.append_audit_event(
            actor_user_id,
            actor_role,
            "mileage_uploaded",
            employee_id,
            {
                "submitted": len(trips),
                "accepted": len(audit.valid_trips),
                "rejected": len(audit.rejected_trips),
            },
        )
        return {
            "employee_id": employee_id,
            "total_submitted": len(trips),
            "valid_trip_count": len(audit.valid_trips),
            "rejected_trip_count": len(audit.rejected_trips),
            "issues": [i.model_dump(mode="json") for i in audit.issues],
        }

    def driver_upload_mileage_csv(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        csv_text: str,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        return self._execute_mileage_upload(
            actor_user_id=principal.user_id,
            actor_role=principal.role,
            program_id=program_id,
            employee_id=employee_id,
            csv_text=csv_text,
            as_of_date=as_of_date,
        )

    def driver_submit_shortfall_claim(
        self,
        token: str | None,
        employee_id: str,
        period_ym: str,
        state: str,
        documented_actual_cost: Decimal,
        claimed_true_up: Decimal,
        receipt_ref: str,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        claim_id = f"CLM-{employee_id}-{period_ym}-{hashlib.sha256(receipt_ref.encode('utf-8')).hexdigest()[:6]}"
        self.ledger.record_shortfall_claim(
            claim_id=claim_id,
            employee_id=employee_id,
            period_ym=period_ym,
            state=state,
            documented_actual_cost=documented_actual_cost,
            approved_true_up=claimed_true_up,
            receipt_ref=receipt_ref,
            status="pending",
        )
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "shortfall_claim_submitted",
            claim_id,
            {
                "employee_id": employee_id,
                "period_ym": period_ym,
                "state": state,
                "claimed_true_up": str(q_cent(claimed_true_up)),
            },
        )
        return self.ledger.get_shortfall_claim(claim_id) or {}

    def admin_review_shortfall_claim(
        self,
        token: str | None,
        claim_id: str,
        approve: bool,
        approved_amount: Decimal | None = None,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"admin"})
        status = "approved" if approve else "rejected"
        amt = approved_amount if approve else Decimal("0.00")
        updated = self.ledger.update_shortfall_claim_status(claim_id, status, amt)
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "shortfall_claim_reviewed",
            claim_id,
            {"status": status, "approved_true_up": updated["approved_true_up"]},
        )
        return updated

    def _resolve_export_dir(self, export_dir: Path | str | None) -> Path:
        if export_dir is not None and str(export_dir).strip():
            return Path(export_dir)
        env_dir = os.environ.get("OPENFAVR_EXPORT_DIR", "").strip()
        if env_dir:
            return Path(env_dir)
        if is_postgres_dsn(self.db_path):
            return Path("build/exports")
        return Path(self.db_path).parent / "exports"

    def _resolve_close_programs_and_policy(
        self,
        program_id: str,
        program_ids: list[str] | None,
        auto_heal_override: bool | None,
        hold_override: bool | None = None,
    ) -> tuple[list[str], str, bool, bool]:
        all_pids = self.ledger.list_program_ids()
        all_pid_set = set(all_pids)
        active_emp_pids = sorted({e.program_id for e in self.ledger.list_employees() if e.program_id in all_pid_set})
        if program_ids is not None:
            pids = [p.strip() for p in program_ids if p.strip()]
            if not pids:
                raise ValueError("program_ids must contain at least one program_id")
            if len(set(pids)) != len(pids):
                raise ValueError(f"Duplicate program_id supplied in program_ids={pids}")
            for pid in pids:
                if pid not in all_pid_set:
                    raise KeyError(f"Unknown program_id: {pid}")
            if active_emp_pids and set(pids) != set(active_emp_pids):
                raise ValueError(
                    f"Partial close rejected: employer has active profiles {active_emp_pids}; "
                    f"received {pids}. Close all active profiles together so no drivers are omitted."
                )
        elif program_id.strip().upper() == "ALL":
            if not all_pids:
                raise KeyError("No programs configured in ledger")
            pids = all_pids
        else:
            if len(active_emp_pids) > 1 and set(active_emp_pids) != {program_id}:
                raise ValueError(
                    f"Employer has multiple active profiles ({active_emp_pids}); close all profiles together "
                    f"using program_id='ALL' or program_ids={active_emp_pids} so no drivers are omitted."
                )
            pids = [program_id]

        policy_key = "ALL" if len(pids) > 1 else pids[0]
        if auto_heal_override is not None or hold_override is not None:
            auto_heal = (
                bool(auto_heal_override)
                if auto_heal_override is not None
                else self.ledger.get_close_policy(policy_key, default=True)
            )
            hold_pending = (
                bool(hold_override)
                if hold_override is not None
                else self.ledger.get_close_hold_policy(policy_key, default=False)
            )
            self.ledger.set_close_policy(
                policy_key,
                auto_heal,
                hold_payment_on_pending_review=hold_pending,
            )
        else:
            auto_heal = self.ledger.get_close_policy(policy_key, default=True)
            hold_pending = self.ledger.get_close_hold_policy(policy_key, default=False)
        return pids, policy_key, auto_heal, hold_pending

    def _generate_and_register_period_exports(
        self,
        program_id_for_doc: str,
        period_ym: str,
        out: Path,
    ) -> tuple[list[str], dict[str, Any]]:
        out.mkdir(parents=True, exist_ok=True)
        items = self.ledger.get_period_line_items(period_ym)
        prog = self.ledger.get_closed_period_program(period_ym, program_id_for_doc)

        def _atomic_write(target: Path, builder: Any) -> Path:
            tmp_p = target.parent / f".tmp.{os.getpid()}.{target.name}"
            try:
                builder(tmp_p)
                os.replace(tmp_p, target)
                return target
            finally:
                if tmp_p.exists():
                    tmp_p.unlink(missing_ok=True)

        gusto_target = out / f"gusto_{period_ym}.csv"
        adp_target = out / f"adp_{period_ym}.csv"
        rip_target = out / f"rippling_{period_ym}.csv"
        gl_target = out / f"gl_{period_ym}.csv"
        plan_target = out / f"plan_document_{period_ym}.pdf"

        gusto_p = _atomic_write(gusto_target, lambda p: export_gusto_csv(items, p))
        adp_p = _atomic_write(adp_target, lambda p: export_adp_csv(items, p))
        rip_p = _atomic_write(rip_target, lambda p: export_rippling_csv(items, p))

        tmp_gl = gl_target.parent / f".tmp.{os.getpid()}.{gl_target.name}"
        try:
            gl_res = export_gl_journal_csv(items, period_ym, tmp_gl)
            os.replace(tmp_gl, gl_target)
            gl_res["path"] = str(gl_target)
        finally:
            if tmp_gl.exists():
                tmp_gl.unlink(missing_ok=True)

        plan_md = "\n".join(
            [
                f"# {prog.program_name}",
                f"Accountable Plan Period: {period_ym} (Tax Year {prog.tax_year})",
                f"IRS Authority: Rev. Proc. 2019-46 Section 6 Accountable FAVR Plan",
                f"Standard Automobile ID: {prog.standard_vehicle_id}",
                f"Retention Period: {prog.retention_years} years",
                f"Projected Annual Business Miles: {prog.projected_annual_business_miles:,}",
                f"Projected Total Annual Miles: {prog.projected_total_annual_miles:,}",
                f"Payment Cadence: {prog.payment_cadence}",
                f"Required Insurance Limits: {prog.required_insurance_limits}",
                f"High-Mileage Threshold / Rate: {prog.high_mileage_threshold or 'N/A'} mi @ ${prog.optional_high_mileage_rate}/mi",
                "Rev. Proc. 2019-46 §6 Accountable Plan Covenant: Drivers must substantiate business miles within 60 days under IRC §274(d), maintain qualifying 90% cost-as-new vehicles within retention limits, carry required liability limits, and report any excess above IRS substantiation caps as taxable W-2 wages.",
                "",
            ]
        )
        plan_pdf = _atomic_write(
            plan_target,
            lambda p: render_plan_document_pdf(
                prog,
                plan_md,
                p,
            ),
        )

        artifact_ids: list[str] = []
        for aid, atype, apath, mtype in (
            (f"ART-{period_ym}-gusto", "gusto_csv", gusto_p, "text/csv"),
            (f"ART-{period_ym}-adp", "adp_csv", adp_p, "text/csv"),
            (f"ART-{period_ym}-rippling", "rippling_csv", rip_p, "text/csv"),
            (f"ART-{period_ym}-gl", "gl_csv", gl_target, "text/csv"),
            (f"ART-{period_ym}-plan", "plan_pdf", plan_pdf, "application/pdf"),
        ):
            self.ledger.register_export_artifact(
                artifact_id=aid,
                period_ym=period_ym,
                artifact_type=atype,
                filename=Path(apath).name,
                file_path=apath,
                media_type=mtype,
                employee_id=None,
            )
            artifact_ids.append(aid)

        return artifact_ids, {
            "gusto_csv": str(gusto_p),
            "adp_csv": str(adp_p),
            "rippling_csv": str(rip_p),
            "gl_journal": gl_res,
            "plan_pdf": str(plan_pdf),
        }

    def regenerate_period_exports(
        self,
        token: str | None,
        program_id: str,
        period_ym: str,
        export_dir: Path | str | None = None,
        program_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Restartably rebuild payroll CSV and per-period Plan PDF exports from sealed ledger rows."""
        principal = self.auth.require_role(token, {"admin", "payroll"})
        period_ym = canonical_period_ym(period_ym)
        closes = {c["period_ym"]: c for c in self.ledger.list_period_closes()}
        if period_ym not in closes:
            raise KeyError(f"Period {period_ym} is not closed yet")
        pids, _, _, _ = self._resolve_close_programs_and_policy(program_id, program_ids, None)
        out = self._resolve_export_dir(export_dir)
        artifact_ids, exports = self._generate_and_register_period_exports(pids[0], period_ym, out)
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "period_exports_regenerated",
            period_ym,
            {"artifact_ids": artifact_ids},
        )
        return {"close": closes[period_ym], "artifact_ids": artifact_ids, "exports": exports, "resumed_exports": True}

    def admin_close_month_and_export(
        self,
        token: str | None,
        program_id: str,
        period_ym: str,
        export_dir: Path | str | None = None,
        store_override: SnapshotStore | None = None,
        auto_heal_strict_state_floor: bool | None = None,
        program_ids: list[str] | None = None,
        expected_seal_sha256: str | None = None,
        hold_payment_on_pending_review: bool | None = None,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"admin", "payroll"})
        period_ym = canonical_period_ym(period_ym)
        pids, _, auto_heal, hold_pending = self._resolve_close_programs_and_policy(
            program_id,
            program_ids,
            auto_heal_strict_state_floor,
            hold_override=hold_payment_on_pending_review,
        )
        store = store_override or self._store(program_id=pids[0])
        out = self._resolve_export_dir(export_dir)
        out.mkdir(parents=True, exist_ok=True)
        probe = out / f".openfavr_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)

        existing_closes = {c["period_ym"]: c for c in self.ledger.list_period_closes()}
        if period_ym in existing_closes:
            expected_aids = [
                f"ART-{period_ym}-gusto",
                f"ART-{period_ym}-adp",
                f"ART-{period_ym}-rippling",
                f"ART-{period_ym}-gl",
                f"ART-{period_ym}-plan",
            ]
            arts_by_id = {a["artifact_id"]: a for a in self.ledger.list_export_artifacts()}
            all_present_on_disk = all(
                aid in arts_by_id
                and Path(arts_by_id[aid]["file_path"]).exists()
                and hashlib.sha256(Path(arts_by_id[aid]["file_path"]).read_bytes()).hexdigest()
                == arts_by_id[aid]["sha256"]
                for aid in expected_aids
            )
            if all_present_on_disk:
                raise PeriodAlreadyClosedError(f"Period {period_ym} is already closed and exported.")
            artifact_ids, exports = self._generate_and_register_period_exports(pids[0], period_ym, out)
            return {
                "close": existing_closes[period_ym],
                "artifact_ids": artifact_ids,
                "exports": exports,
                "resumed_exports": True,
            }

        if expected_seal_sha256:
            preview = self.ledger.close_month_multi_profile(
                pids,
                period_ym=period_ym,
                store=store,
                auto_heal_strict_state_floor=auto_heal,
                dry_run=True,
                hold_payment_on_pending_review=hold_pending,
            )
            if preview["seal_sha256"] != expected_seal_sha256:
                raise ValueError(
                    f"Close seal mismatch: preview seal {expected_seal_sha256} != current seal {preview['seal_sha256']}. "
                    "Re-run preview before sealing."
                )

        close_res = self.ledger.close_month_multi_profile(
            pids,
            period_ym=period_ym,
            store=store,
            auto_heal_strict_state_floor=auto_heal,
            hold_payment_on_pending_review=hold_pending,
        )
        artifact_ids, exports = self._generate_and_register_period_exports(pids[0], period_ym, out)

        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "month_closed_and_exported",
            period_ym,
            {
                "program_ids": pids,
                "auto_heal_strict_state_floor": auto_heal,
                "hold_payment_on_pending_review": hold_pending,
                "seal_sha256": close_res["seal_sha256"],
                "gl_balanced": exports["gl_journal"]["balanced"],
            },
        )
        return {
            "close": close_res,
            "artifact_ids": artifact_ids,
            "exports": exports,
        }

    def run_clock_sweep(
        self,
        token: str | None,
        program_id: str,
        as_of_date: date,
        sink_path: Path | str | None = None,
    ) -> dict[str, Any]:
        principal = self.auth.require_role(token, {"admin", "payroll", "auditor"})
        store = self._store()
        report = evaluate_compliance_clocks(self.ledger, program_id, as_of_date, store)
        dispatched = dispatch_alerts(
            report,
            auth_store=self.auth if principal.role in {"admin", "payroll"} else None,
            actor_user_id=principal.user_id,
            sink_path=sink_path,
        )
        return {"report": report.model_dump(mode="json"), "dispatch": dispatched}

    def auditor_get_bundle(
        self,
        token: str | None,
        program_id: str,
        tax_year: int,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        self.auth.require_role(token, {"auditor", "admin", "payroll"})
        chain_ok, event_count = self.auth.verify_audit_chain()
        closes = self.ledger.list_period_closes()
        q941s = [self.ledger.quarterly_941_summary(tax_year, q) for q in range(1, 5)]
        w2_rows = self.ledger.annual_w2_summary(tax_year)
        clocks = evaluate_compliance_clocks(
            self.ledger, program_id, as_of_date or date(tax_year, 12, 31), self._store()
        )
        return {
            "audit_chain_intact": chain_ok,
            "audit_event_count": event_count,
            "period_closes": closes,
            "quarterly_941": q941s,
            "w2_summary": w2_rows,
            "claims": self.ledger.list_shortfall_claims(),
            "clocks": clocks.model_dump(mode="json"),
        }

    def get_driver_document(self, token: str | None, doc_id: str) -> dict[str, Any]:
        """Authorize access and return decrypted supporting document metadata + bytes."""
        doc = self.ledger.get_document(doc_id)
        self.auth.require_role(
            token,
            {"driver", "admin", "auditor"},
            target_employee_id=doc["employee_id"],
        )
        return doc

    def _issue_action_link_for_actor(
        self,
        *,
        actor_user_id: str,
        actor_role: str,
        employee_id: str,
        action_type: str,
        program_id: str = "MAIN",
        base_url: str = "http://localhost:8000",
        driver_email: str | None = None,
        email_sender: Any | None = None,
        ttl_hours: int = 168,
    ) -> dict[str, Any]:
        single_use = action_type != "email_in_mileage"
        raw_tok = self.auth.issue_action_token(
            employee_id=employee_id,
            action_type=action_type,
            program_id=program_id,
            ttl_hours=ttl_hours,
            single_use=single_use,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
        )
        action_url = f"{base_url.rstrip('/')}/action/{raw_tok}"
        email_in_addr = f"miles+{raw_tok}@openfavr.local"
        receipt = None
        if email_sender is not None and driver_email:
            subj = f"Action Required: OpenFAVR {action_type.replace('_', ' ').title()}"
            body = (
                f"Complete your vehicle submission with one click (no login required):\n"
                f"{action_url}\n\n"
                f"Or forward your MileIQ/Stride CSV attachment directly to:\n{email_in_addr}\n"
            )
            receipt = email_sender.send_email(driver_email, subj, body)
        return {
            "employee_id": employee_id,
            "program_id": program_id,
            "action_type": action_type,
            "single_use": single_use,
            "action_token": raw_tok,
            "action_url": action_url,
            "email_in_address": email_in_addr,
            "email_receipt": receipt,
        }

    def issue_driver_action_link(
        self,
        token: str | None,
        employee_id: str,
        action_type: str,
        program_id: str = "MAIN",
        base_url: str = "http://localhost:8000",
        driver_email: str | None = None,
        email_sender: Any | None = None,
        ttl_hours: int = 168,
    ) -> dict[str, Any]:
        """Issue a zero-login scoped driver upload link or recurring email-in address."""
        principal = self.auth.require_role(token, {"admin", "payroll"})
        return self._issue_action_link_for_actor(
            actor_user_id=principal.user_id,
            actor_role=principal.role,
            employee_id=employee_id,
            action_type=action_type,
            program_id=program_id,
            base_url=base_url,
            driver_email=driver_email,
            email_sender=email_sender,
            ttl_hours=ttl_hours,
        )

    def submit_section_606_via_action_token(
        self,
        action_token: str,
        vin: str,
        make: str,
        model: str,
        model_year: int,
        purchase_or_cap_cost: Decimal,
        odometer_reading: int,
        dec_page_pdf_bytes: bytes,
        signer_name: str,
        signer_ip: str = "127.0.0.1",
        submitted_date: date | None = None,
        coverage_start_date: date | None = None,
        declaration_type: str = "auto",
        ownership_type: str = "owned",
        no_prohibited_depreciation_attested: bool = True,
        cost_as_new: Decimal | None = None,
        first_allowance_year: int | None = None,
        first_year_standard_auto_cost: Decimal | None = None,
        verify_vin_vpic: bool = False,
        vpic_client: NhtsaVpicClient | None = None,
    ) -> dict[str, Any]:
        """Accept a driver §6.06 onboarding submission via a single-use action link."""
        ctx = self.auth.validate_action_token(
            action_token,
            expected_action="section_606_upload",
            consume=False,
        )
        res = self._execute_section_606_onboarding(
            actor_user_id=f"action:{ctx['employee_id']}",
            actor_role="driver",
            program_id=ctx["program_id"],
            employee_id=ctx["employee_id"],
            vin=vin,
            make=make,
            model=model,
            model_year=model_year,
            purchase_or_cap_cost=purchase_or_cap_cost,
            odometer_reading=odometer_reading,
            dec_page_pdf_bytes=dec_page_pdf_bytes,
            signer_name=signer_name,
            signer_ip=signer_ip,
            submitted_date=submitted_date,
            coverage_start_date=coverage_start_date,
            declaration_type=declaration_type,
            ownership_type=ownership_type,
            no_prohibited_depreciation_attested=no_prohibited_depreciation_attested,
            cost_as_new=cost_as_new,
            first_allowance_year=first_allowance_year,
            first_year_standard_auto_cost=first_year_standard_auto_cost,
            verify_vin_vpic=verify_vin_vpic,
            vpic_client=vpic_client,
        )
        self.auth.consume_action_token(action_token)
        return res

    def submit_mileage_via_action_token(
        self,
        action_token: str,
        csv_text: str,
        expected_action: str = "mileage_upload",
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Accept a driver mileage CSV submission via a zero-login capability token."""
        ctx = self.auth.validate_action_token(
            action_token,
            expected_action=expected_action,
            consume=False,
        )
        res = self._execute_mileage_upload(
            actor_user_id=f"action:{ctx['employee_id']}",
            actor_role="driver",
            program_id=ctx["program_id"],
            employee_id=ctx["employee_id"],
            csv_text=csv_text,
            as_of_date=as_of_date,
        )
        if res["total_submitted"] == 0:
            raise ValueError("Mileage CSV contained zero trip rows")
        token_consumed = False
        valid_cnt = int(res.get("valid_trip_count", res.get("valid_count", 0)))
        if expected_action == "mileage_upload" and valid_cnt > 0:
            self.auth.consume_action_token(action_token)
            token_consumed = True
        return {**res, "valid_count": valid_cnt, "token_consumed": token_consumed}

    def decode_vin_via_action_token(
        self,
        action_token: str,
        vin: str,
        vpic_client: NhtsaVpicClient | None = None,
    ) -> dict[str, Any]:
        """Decode a 17-char VIN via NHTSA vPIC for a driver holding an active action token."""
        ctx = self.auth.validate_action_token(action_token, consume=False)
        vin_clean = vin.strip().upper()
        if not validate_vin_check_digit(vin_clean):
            raise ValueError(f"Invalid 17-character ISO-3779 VIN: {vin_clean}")
        store = self._store()
        client = vpic_client or NhtsaVpicClient(self.db_path)
        decoded = client.decode_vin(vin_clean, store=store)
        return {
            "employee_id": ctx["employee_id"],
            "vin": decoded.vin,
            "vin_valid_check_digit": decoded.vin_valid_check_digit,
            "model_year": decoded.model_year,
            "make": decoded.make,
            "model": decoded.model,
            "trim": decoded.trim,
            "fuel_type": decoded.fuel_type,
            "matched_epa_vehicle_id": decoded.matched_epa_vehicle_id,
            "estimated_cost_as_new": str(decoded.estimated_cost_as_new) if decoded.estimated_cost_as_new is not None else None,
            "source": decoded.source,
            "cached": decoded.cached,
        }

    def submit_quick_trip_via_action_token(
        self,
        action_token: str,
        *,
        trip_date: date,
        origin: str,
        destination: str,
        business_purpose: str,
        miles: Decimal,
        classification: str = "business",
        submitted_date: date | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Accept a 1-tap PWA business trip submission using a mileage capability token."""
        ctx = self.auth.validate_action_token(action_token, consume=False)
        if ctx["action_type"] not in {"mileage_upload", "email_in_mileage"}:
            raise AuthError(
                f"Token scoped to '{ctx['action_type']}' cannot log mileage trips",
                status_code=403,
            )
        sub_dt = submitted_date or as_of_date or date.today()
        res = self._execute_single_trip(
            actor_user_id=f"action:{ctx['employee_id']}",
            actor_role="driver",
            program_id=ctx["program_id"],
            employee_id=ctx["employee_id"],
            trip_date=trip_date,
            origin=origin,
            destination=destination,
            business_purpose=business_purpose,
            miles=miles,
            classification=classification,
            submitted_date=sub_dt,
            as_of_date=as_of_date or sub_dt,
        )
        token_consumed = False
        if ctx.get("single_use") and res["accepted"]:
            self.auth.consume_action_token(action_token)
            token_consumed = True
        return {**res, "token_consumed": token_consumed}

    def _preview_ics_for_employee(
        self,
        program_id: str,
        employee_id: str,
        ics_text: str,
        *,
        regular_office_zip: str | None = None,
        chain_daily_stops: bool = True,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        self.ledger.get_program(program_id)
        emps = [e for e in self.ledger.list_employees() if e.employee_id == employee_id]
        if not emps:
            raise ValueError(f"Unknown employee_id: {employee_id}")
        emp = emps[0]
        store = self._store(program_id=program_id)
        return harvest_ics_trips(
            ics_text,
            employee_id=employee_id,
            home_zip=emp.residence.zip_code,
            home_label=f"Home ({emp.residence.city}, {emp.residence.state} {emp.residence.zip_code})",
            regular_office_zip=regular_office_zip,
            zip_geo=store.zip_geo,
            chain_daily_stops=chain_daily_stops,
            received_date=as_of_date,
        )

    def _confirm_ics_trips_for_employee(
        self,
        *,
        actor_user_id: str,
        actor_role: str,
        program_id: str,
        employee_id: str,
        trips_payload: list[dict[str, Any]],
        ics_sha256: str = "",
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        program = self.ledger.get_program(program_id)
        emps = [e for e in self.ledger.list_employees() if e.employee_id == employee_id]
        if not emps:
            raise ValueError(f"Unknown employee_id: {employee_id}")
        sub_dt = as_of_date or date.today()
        candidate_trips: list[MileageTrip] = []
        for idx, row in enumerate(trips_payload, start=1):
            raw_emp = str(row.get("employee_id") or employee_id).strip()
            if raw_emp != employee_id:
                raise AuthError(
                    f"Trip row targets '{raw_emp}' while confirming for '{employee_id}'",
                    status_code=403,
                )
            tid = str(row.get("trip_id") or "").strip()
            if not tid:
                raw_sig = f"{employee_id}|{row.get('trip_date','')}|{row.get('origin','')}|{row.get('destination','')}|{idx}"
                tid = f"{employee_id}-ICS-{hashlib.sha256(raw_sig.encode('utf-8')).hexdigest()[:12]}"
            cls_raw = str(row.get("classification", "business")).strip().lower() or "business"
            candidate_trips.append(
                MileageTrip(
                    trip_id=tid,
                    employee_id=employee_id,
                    trip_date=date.fromisoformat(str(row["trip_date"])[:10]),
                    submitted_date=sub_dt,
                    origin=str(row.get("origin", "")).strip(),
                    destination=str(row.get("destination", "")).strip(),
                    business_purpose=str(row.get("business_purpose", "")).strip(),
                    miles=Decimal(str(row.get("miles", row.get("estimated_miles", "0")))),
                    classification=cls_raw,  # type: ignore[arg-type]
                )
            )
        decls = self.ledger.list_declarations(employee_id=employee_id)
        audit = audit_mileage_logs(candidate_trips, emps, decls, program, as_of_date=sub_dt)
        if audit.valid_trips:
            self.ledger.record_trips(audit.valid_trips)
        total_valid_miles = q_cent(sum((t.miles for t in audit.valid_trips), Decimal("0.00")))
        self.auth.append_audit_event(
            actor_user_id,
            actor_role,
            "calendar_ics_trips_confirmed",
            employee_id,
            {
                "ics_sha256": ics_sha256,
                "submitted": len(candidate_trips),
                "accepted": len(audit.valid_trips),
                "rejected": len(audit.rejected_trips),
                "total_miles": str(total_valid_miles),
            },
        )
        return {
            "employee_id": employee_id,
            "ics_sha256": ics_sha256,
            "total_submitted": len(candidate_trips),
            "valid_trip_count": len(audit.valid_trips),
            "rejected_trip_count": len(audit.rejected_trips),
            "total_valid_miles": str(total_valid_miles),
            "issues": [i.model_dump(mode="json") for i in audit.issues],
        }

    def driver_preview_ics_calendar(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        ics_text: str,
        *,
        regular_office_zip: str | None = None,
        chain_daily_stops: bool = True,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Parse an .ics feed and return Rev. Rul. 99-7 business trip candidates without saving."""
        self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        return self._preview_ics_for_employee(
            program_id,
            employee_id,
            ics_text,
            regular_office_zip=regular_office_zip,
            chain_daily_stops=chain_daily_stops,
            as_of_date=as_of_date,
        )

    def driver_confirm_ics_trips(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        trips_payload: list[dict[str, Any]],
        *,
        ics_sha256: str = "",
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Confirm user-reviewed .ics business trip legs and persist valid §274(d) logs."""
        principal = self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        return self._confirm_ics_trips_for_employee(
            actor_user_id=principal.user_id,
            actor_role=principal.role,
            program_id=program_id,
            employee_id=employee_id,
            trips_payload=trips_payload,
            ics_sha256=ics_sha256,
            as_of_date=as_of_date,
        )

    def preview_ics_via_action_token(
        self,
        action_token: str,
        ics_text: str,
        *,
        regular_office_zip: str | None = None,
        chain_daily_stops: bool = True,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Preview .ics calendar trip candidates using a zero-login driver capability token (non-consuming)."""
        ctx = self.auth.validate_action_token(action_token, consume=False)
        if ctx["action_type"] not in {"mileage_upload", "email_in_mileage"}:
            raise AuthError(
                f"Token scoped to '{ctx['action_type']}' cannot harvest calendar mileage trips",
                status_code=403,
            )
        return self._preview_ics_for_employee(
            ctx["program_id"],
            ctx["employee_id"],
            ics_text,
            regular_office_zip=regular_office_zip,
            chain_daily_stops=chain_daily_stops,
            as_of_date=as_of_date,
        )

    def confirm_ics_via_action_token(
        self,
        action_token: str,
        trips_payload: list[dict[str, Any]],
        *,
        ics_sha256: str = "",
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Confirm & persist .ics calendar trips via capability token; consumes single-use token only on acceptance."""
        ctx = self.auth.validate_action_token(action_token, consume=False)
        if ctx["action_type"] not in {"mileage_upload", "email_in_mileage"}:
            raise AuthError(
                f"Token scoped to '{ctx['action_type']}' cannot log calendar mileage trips",
                status_code=403,
            )
        res = self._confirm_ics_trips_for_employee(
            actor_user_id=f"action:{ctx['employee_id']}",
            actor_role="driver",
            program_id=ctx["program_id"],
            employee_id=ctx["employee_id"],
            trips_payload=trips_payload,
            ics_sha256=ics_sha256,
            as_of_date=as_of_date,
        )
        token_consumed = False
        if ctx.get("single_use") and int(res["valid_trip_count"]) > 0:
            self.auth.consume_action_token(action_token)
            token_consumed = True
        return {**res, "token_consumed": token_consumed}

    def ingest_inbound_email(
        self,
        raw_eml_bytes: bytes,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Ingest a driver email containing MileIQ/Stride CSV or dec-page PDF attachments."""
        parsed = parse_inbound_driver_email(raw_eml_bytes)
        if not parsed.action_token:
            raise AuthError("Inbound email missing routing capability token in To header", status_code=401)
        ctx = self.auth.validate_action_token(parsed.action_token, consume=False)
        eid = ctx["employee_id"]
        program = self.ledger.get_program(ctx["program_id"])

        # Pre-check attachment scopes before persisting any artifact
        for att in parsed.attachments:
            low_name = att.filename.lower()
            if low_name.endswith(".csv") or "csv" in att.content_type:
                if ctx["action_type"] not in {"email_in_mileage", "mileage_upload"}:
                    raise AuthError(
                        f"Token scoped to '{ctx['action_type']}' cannot ingest mileage CSV",
                        status_code=403,
                    )
            elif low_name.endswith(".pdf") or "pdf" in att.content_type:
                if ctx["action_type"] not in {"section_606_upload", "email_in_dec_page"}:
                    raise AuthError(
                        f"Token scoped to '{ctx['action_type']}' cannot ingest insurance Dec Page PDF",
                        status_code=403,
                    )

        csv_results: list[dict[str, Any]] = []
        pdf_results: list[dict[str, Any]] = []
        for att in parsed.attachments:
            low_name = att.filename.lower()
            if low_name.endswith(".csv") or "csv" in att.content_type:
                res = self._execute_mileage_upload(
                    actor_user_id=f"email:{eid}",
                    actor_role="driver",
                    program_id=ctx["program_id"],
                    employee_id=eid,
                    csv_text=att.payload_bytes.decode("utf-8-sig"),
                    as_of_date=as_of_date,
                )
                csv_results.append({"filename": att.filename, **res})
            elif low_name.endswith(".pdf") or "pdf" in att.content_type:
                ext = parse_insurance_dec_page_pdf(
                    att.payload_bytes,
                    required_limits=program.required_insurance_limits,
                    as_of_date=as_of_date,
                )
                doc_id = f"DOC-EMAIL-{eid}-{ext.document_sha256[:10]}"
                self.ledger.store_document(
                    doc_id=doc_id,
                    employee_id=eid,
                    doc_type="inbound_email_dec_page",
                    raw_bytes=att.payload_bytes,
                )
                audit_payload = ext.model_dump(mode="json")
                if self.pii_vault is not None:
                    for field_name in ("vin", "policy_number", "named_insured"):
                        if audit_payload.get(field_name):
                            audit_payload[field_name] = "[REDACTED_PII]"
                self.auth.append_audit_event(
                    f"email:{eid}",
                    "driver",
                    "inbound_email_dec_page_stored",
                    doc_id,
                    audit_payload,
                )
                pdf_results.append({"filename": att.filename, "document_id": doc_id, "meets_limits": ext.meets_program_limits})

        if ctx.get("single_use") and (csv_results or pdf_results):
            self.auth.consume_action_token(parsed.action_token)

        return {
            "employee_id": eid,
            "program_id": ctx["program_id"],
            "action_type": ctx["action_type"],
            "csv_results": csv_results,
            "pdf_results": pdf_results,
        }

    def admin_import_roster_csv(
        self,
        token: str | None,
        program_id: str,
        program: FavrProgramConfig,
        csv_text: str,
    ) -> dict[str, Any]:
        """Parse a CSV fleet roster and configure/update program + employees in one call."""
        employees = load_roster_csv_text(csv_text)
        return self.setup_program_and_roster(token, program_id, program, employees)

    def admin_record_lifecycle_event(
        self,
        token: str | None,
        employee_id: str,
        effective_date: date,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Record an effective-dated HR lifecycle event (locality_move, termination, vehicle_swap)."""
        principal = self.auth.require_role(token, {"admin", "payroll"})
        ev_id = f"EV-{employee_id}-{effective_date.isoformat()}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode('utf-8')).hexdigest()[:8]}"
        self.ledger.record_event(ev_id, employee_id, effective_date, event_type, payload)
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "lifecycle_event_recorded",
            employee_id,
            {"event_id": ev_id, "event_type": event_type, "effective_date": effective_date.isoformat()},
        )
        return {
            "event_id": ev_id,
            "employee_id": employee_id,
            "event_type": event_type,
            "effective_date": effective_date.isoformat(),
        }

    def _execute_single_trip(
        self,
        *,
        actor_user_id: str,
        actor_role: str,
        program_id: str,
        employee_id: str,
        trip_date: date,
        origin: str,
        destination: str,
        business_purpose: str,
        miles: Decimal,
        classification: str = "business",
        submitted_date: date | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        sub_dt = submitted_date or date.today()
        tid = f"{employee_id}-WEB-{trip_date.isoformat()}-{hashlib.sha256(f'{origin}|{destination}|{miles}|{business_purpose}'.encode('utf-8')).hexdigest()[:6]}"
        cls_norm = classification.strip().lower()
        if cls_norm not in ("business", "personal", "commute"):
            cls_norm = "business"
        trip = MileageTrip(
            trip_id=tid,
            employee_id=employee_id,
            trip_date=trip_date,
            submitted_date=sub_dt,
            origin=origin.strip(),
            destination=destination.strip(),
            business_purpose=business_purpose.strip(),
            miles=q_cent(miles),
            classification=cls_norm,  # type: ignore[arg-type]
        )
        program = self.ledger.get_program(program_id)
        employees = [e for e in self.ledger.list_employees() if e.employee_id == employee_id]
        decls = self.ledger.list_declarations(employee_id=employee_id)
        audit = audit_mileage_logs([trip], employees, decls, program, as_of_date=as_of_date or sub_dt)
        if audit.valid_trips:
            self.ledger.record_trips(audit.valid_trips)
        self.auth.append_audit_event(
            actor_user_id,
            actor_role,
            "single_trip_logged",
            tid,
            {"employee_id": employee_id, "miles": str(trip.miles), "accepted": len(audit.valid_trips) == 1},
        )
        return {
            "trip_id": tid,
            "accepted": len(audit.valid_trips) == 1,
            "issues": [i.model_dump(mode="json") for i in audit.issues],
        }

    def driver_log_single_trip(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        trip_date: date,
        origin: str,
        destination: str,
        business_purpose: str,
        miles: Decimal,
        classification: str = "business",
        submitted_date: date | None = None,
    ) -> dict[str, Any]:
        """Record and IRC §274(d) audit a single web-submitted business mileage trip."""
        principal = self.auth.require_role(token, {"driver", "admin"}, target_employee_id=employee_id)
        return self._execute_single_trip(
            actor_user_id=principal.user_id,
            actor_role=principal.role,
            program_id=program_id,
            employee_id=employee_id,
            trip_date=trip_date,
            origin=origin,
            destination=destination,
            business_purpose=business_purpose,
            miles=miles,
            classification=classification,
            submitted_date=submitted_date,
        )

    def admin_list_review_queue(self, token: str | None) -> dict[str, Any]:
        """Return pending human-review insurance declarations and §2802 shortfall claims."""
        self.auth.require_role(token, {"admin", "payroll"})
        pending_claims = [c for c in self.ledger.list_shortfall_claims() if c["status"] == "pending"]
        pending_decls = self.ledger.list_declaration_reviews(status="pending")
        return {
            "pending_claims": pending_claims,
            "pending_declarations": pending_decls,
        }

    def admin_review_declaration(
        self,
        token: str | None,
        decl_id: str,
        approve: bool,
        reviewer_note: str = "",
    ) -> dict[str, Any]:
        """Approve or reject a flagged §6.06 declaration in the human-review queue."""
        principal = self.auth.require_role(token, {"admin"})
        updated = self.ledger.update_declaration_review(decl_id, approved=approve, reviewer_note=reviewer_note)
        self.auth.append_audit_event(
            principal.user_id,
            principal.role,
            "declaration_reviewed",
            decl_id,
            {"status": updated["status"], "employee_id": updated["employee_id"]},
        )
        return updated

    def list_downloadable_artifacts(self, token: str | None) -> list[dict[str, Any]]:
        """List registered export artifacts authorized for the authenticated principal."""
        principal = self.auth.require_role(token, {"admin", "payroll", "auditor", "driver"})
        if principal.role == "driver":
            return self.ledger.list_export_artifacts(employee_id=principal.employee_id)
        return self.ledger.list_export_artifacts()

    def download_artifact(self, token: str | None, artifact_id: str) -> dict[str, Any]:
        """Authorize, SHA-256 verify, and return bytes for an export artifact download."""
        art = self.ledger.get_export_artifact(artifact_id)
        if art["employee_id"]:
            self.auth.require_role(
                token,
                {"admin", "payroll", "auditor", "driver"},
                target_employee_id=art["employee_id"],
            )
        else:
            self.auth.require_role(token, {"admin", "payroll", "auditor"})
        p = Path(art["file_path"])
        if not p.exists():
            raise FileNotFoundError(f"Artifact file missing on disk: {p}")
        raw = p.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != art["sha256"]:
            raise RuntimeError(f"SHA-256 integrity mismatch for export artifact {artifact_id}")
        return {
            "artifact_id": artifact_id,
            "filename": art["filename"],
            "media_type": art["media_type"],
            "sha256": actual_sha,
            "content_bytes": raw,
        }

    def bootstrap_initial_admin_and_program(
        self,
        admin_email: str,
        admin_password: str,
        program_name: str | None = None,
        standard_vehicle_id: str | None = None,
        retention_years: int | None = None,
        load_demo_fleet: bool = True,
        roster_csv_text: str | None = None,
        playbook_id: str | None = None,
    ) -> dict[str, Any]:
        """One-time atomic first-run setup creating CFO admin, session token, and initial fleet."""
        if not self.auth.needs_setup():
            raise AuthError("OpenFAVR instance is already initialized", status_code=409)
        norm_email = admin_email.strip().lower()
        if "@" not in norm_email or "." not in norm_email.split("@")[-1]:
            raise ValueError("Valid administrator email is required")
        if len(admin_password.strip()) < 8:
            raise ValueError("Admin password must be at least 8 characters")

        selected_pb = playbook_id.strip() if playbook_id and playbook_id.strip() else None
        if selected_pb:
            from .playbooks import load_playbook

            pb_data = load_playbook(selected_pb)
            prog = FavrProgramConfig.model_validate(pb_data["program_config"])
            updates: dict[str, Any] = {}
            if program_name is not None and program_name.strip():
                updates["program_name"] = program_name.strip()
            if standard_vehicle_id is not None and standard_vehicle_id.strip():
                updates["standard_vehicle_id"] = standard_vehicle_id.strip()
            if retention_years is not None:
                updates["retention_years"] = retention_years
            if updates:
                prog = prog.model_copy(update=updates)
        else:
            prog = FavrProgramConfig(
                program_name=(program_name.strip() if program_name and program_name.strip() else "OpenFAVR Fleet 2026"),
                tax_year=2026,
                standard_vehicle_id=(
                    standard_vehicle_id.strip()
                    if standard_vehicle_id and standard_vehicle_id.strip()
                    else "toyota_rav4_le_2026"
                ),
                retention_years=retention_years if retention_years is not None else 4,
            )

        # Validate vehicle and roster inputs completely before opening SQLite write transaction.
        resolve_standard_auto(prog, self._store())

        employees: list[Employee] = []
        if roster_csv_text is not None and roster_csv_text.strip():
            employees = load_roster_csv_text(roster_csv_text)
        elif load_demo_fleet:
            demo_roster = resolve_demo_dir() / "roster.csv"
            if demo_roster.exists():
                employees = load_roster_csv(demo_roster)

        with self.auth._connect(immediate=True) as conn:
            session_token, principal = self.auth._bootstrap_admin_and_session(
                conn,
                user_id="U-ADMIN",
                email=norm_email,
                password=admin_password,
            )
            self.ledger._upsert_program_and_employees_in_conn(conn, "MAIN", prog, employees)
            self.auth._append_audit_with_conn(
                conn,
                principal.user_id,
                principal.role,
                "program_roster_configured",
                "MAIN",
                {
                    "program_name": prog.program_name,
                    "employee_count": len(employees),
                    "playbook_id": selected_pb,
                },
            )

        return {
            "session_token": session_token,
            "principal": principal.model_dump(mode="json"),
            "program_id": "MAIN",
            "playbook_id": selected_pb,
            "program_config": prog.model_dump(mode="json"),
            "employee_count": len(employees),
        }

    def admin_list_users(self, token: str | None) -> list[dict[str, Any]]:
        """List portal users for Team Management (admin-only)."""
        self.auth.require_role(token, {"admin"})
        return self.auth.list_users()

    def admin_invite_user(
        self,
        token: str | None,
        email: str,
        role: str,
        employee_id: str | None = None,
        password: str | None = None,
        email_sender: Any | None = None,
        base_url: str = "http://localhost:8000",
    ) -> dict[str, Any]:
        """Create/invite an admin, payroll, auditor, or driver portal user."""
        principal = self.auth.require_role(token, {"admin"})
        uid = f"U-{hashlib.sha256(email.strip().lower().encode('utf-8')).hexdigest()[:8].upper()}"
        created = self.auth.create_user(
            user_id=uid,
            email=email,
            role=role,  # type: ignore[arg-type]
            employee_id=employee_id,
            password=password,
            actor_user_id=principal.user_id,
            actor_role=principal.role,
        )
        email_receipt = None
        if email_sender is not None:
            ml_tok = self.auth.issue_magic_link(created.email)
            link = f"{base_url.rstrip('/')}/login?magic_token={ml_tok}"
            email_receipt = email_sender.send_email(
                created.email,
                f"You have been invited to OpenFAVR ({created.role})",
                f"Sign in to OpenFAVR using your single-use invite link:\n{link}\n",
            )
        return {
            "user": created.model_dump(mode="json"),
            "email_receipt": email_receipt,
        }

    def admin_deactivate_user(self, token: str | None, user_id: str) -> dict[str, Any]:
        """Deactivate a user account and revoke all of its active sessions."""
        principal = self.auth.require_role(token, {"admin"})
        if user_id == principal.user_id:
            raise AuthError("Admin cannot deactivate their own active account", status_code=400)
        ok = self.auth.deactivate_user(user_id, actor_user_id=principal.user_id)
        if not ok:
            raise KeyError(f"Unknown or already inactive user_id: {user_id}")
        return {"user_id": user_id, "deactivated": True}

    def list_driver_summaries(self, token: str | None, program_id: str = "MAIN") -> list[dict[str, Any]]:
        """List employees with localized FAVR rates, declaration counts, and YTD miles."""
        principal = self.auth.require_role(token, {"admin", "payroll", "auditor", "driver"})
        store = self._store()
        try:
            prog = self.ledger.get_program(program_id)
        except KeyError:
            return []

        emps = self.ledger.list_employees()
        if principal.role == "driver":
            emps = [e for e in emps if e.employee_id == principal.employee_id]
        decls = self.ledger.list_declarations()
        trips = self.ledger.list_trips(tax_year=prog.tax_year)

        decl_counts: dict[str, int] = {}
        for d in decls:
            decl_counts[d.employee_id] = decl_counts.get(d.employee_id, 0) + 1
        miles_by_emp: dict[str, Decimal] = {}
        for t in trips:
            if t.classification == "business":
                miles_by_emp[t.employee_id] = q_cent(miles_by_emp.get(t.employee_id, Decimal("0.00")) + t.miles)

        out: list[dict[str, Any]] = []
        for emp in emps:
            rate = calculate_driver_rate(prog, emp, store)
            br = rate.breakdown
            out.append(
                {
                    "employee_id": emp.employee_id,
                    "name": emp.name,
                    "department": emp.department,
                    "cost_center": emp.cost_center,
                    "program_id": emp.program_id,
                    "residence": emp.residence.model_dump(mode="json"),
                    "monthly_fixed_payment": str(br.monthly_fixed_payment),
                    "variable_rate_per_mile": str(br.variable_rate_per_mile),
                    "insurance_granularity": br.insurance_granularity,
                    "serff_citations": br.insurance_serff_citations,
                    "declaration_count": decl_counts.get(emp.employee_id, 0),
                    "ytd_miles": str(miles_by_emp.get(emp.employee_id, Decimal("0.00"))),
                }
            )
        return out

    def get_employee_dossier(
        self,
        token: str | None,
        program_id: str,
        employee_id: str,
        signer: DownloadSigner | None = None,
    ) -> dict[str, Any]:
        """Build a consolidated compliance dossier with signed preview/download URLs."""
        self.auth.require_role(
            token,
            {"admin", "payroll", "auditor", "driver"},
            target_employee_id=employee_id,
        )
        emps = [e for e in self.ledger.list_employees() if e.employee_id == employee_id]
        if not emps:
            raise KeyError(f"Unknown employee_id: {employee_id}")
        emp = emps[0]
        prog = self.ledger.get_program(program_id)
        store = self._store()
        rate = calculate_driver_rate(prog, emp, store)

        decls = self.ledger.list_declarations(employee_id=employee_id)
        reviews = {r["employee_id"]: r for r in self.ledger.list_declaration_reviews()}
        docs = self.ledger.list_document_metadata(employee_id=employee_id)
        if signer is not None:
            for d in docs:
                sig = signer.sign("document", d["doc_id"], ttl_seconds=600)
                d["preview_url"] = f"/api/downloads/signed?sig={sig}&inline=1"
                d["download_url"] = f"/api/downloads/signed?sig={sig}"

        trips = self.ledger.list_trips(tax_year=prog.tax_year, employee_id=employee_id)
        claims = self.ledger.list_shortfall_claims(employee_id=employee_id)
        period_items = self.ledger.list_employee_period_items(employee_id)
        artifacts = self.ledger.list_export_artifacts(employee_id=employee_id)
        if signer is not None:
            for a in artifacts:
                sig = signer.sign("artifact", a["artifact_id"], ttl_seconds=600)
                a["download_url"] = f"/api/downloads/signed?sig={sig}"

        events = [ev for ev in self.ledger.list_events(employee_id=employee_id)]
        return {
            "employee": emp.model_dump(mode="json"),
            "program_id": program_id,
            "rate_card": rate.model_dump(mode="json"),
            "declarations": [d.model_dump(mode="json") for d in decls],
            "review_status": reviews.get(employee_id),
            "documents": docs,
            "trips_count": len(trips),
            "ytd_business_miles": str(
                q_cent(sum((t.miles for t in trips if t.classification == "business"), Decimal("0.00")))
            ),
            "shortfall_claims": claims,
            "closed_periods": period_items,
            "artifacts": artifacts,
            "lifecycle_events": events,
        }

    def _preview_month_close_internal(
        self,
        *,
        program_id: str,
        period_ym: str,
        auto_heal_strict_state_floor: bool | None = None,
        program_ids: list[str] | None = None,
        hold_payment_on_pending_review: bool | None = None,
    ) -> dict[str, Any]:
        period_ym = canonical_period_ym(period_ym)
        store = self._store()
        pids, _, auto_heal, hold_pending = self._resolve_close_programs_and_policy(
            program_id,
            program_ids,
            auto_heal_strict_state_floor,
            hold_override=hold_payment_on_pending_review,
        )
        yr_s, mo_s = period_ym.split("-")
        import calendar

        yr, mo = int(yr_s), int(mo_s)
        as_of = date(yr, mo, calendar.monthrange(yr, mo)[1])
        clocks = evaluate_compliance_clocks(self.ledger, pids[0], as_of, store)
        pending_claims = [c for c in self.ledger.list_shortfall_claims() if c["status"] == "pending"]
        pending_decls = self.ledger.list_declaration_reviews(status="pending")
        dry = self.ledger.close_month_multi_profile(
            pids,
            period_ym=period_ym,
            store=store,
            auto_heal_strict_state_floor=auto_heal,
            dry_run=True,
            hold_payment_on_pending_review=hold_pending,
        )
        return {
            "period_ym": period_ym,
            "program_id": program_id,
            "program_ids": pids,
            "auto_heal_strict_state_floor": auto_heal,
            "hold_payment_on_pending_review": hold_pending,
            "step1_clocks": {
                "critical_count": clocks.critical_count,
                "warning_count": clocks.warning_count,
                "alerts": [a.model_dump(mode="json") for a in clocks.alerts[:20]],
            },
            "step2_pending_queue": {
                "pending_claims_count": len(pending_claims),
                "pending_declarations_count": len(pending_decls),
            },
            "step3_projected_close": dry,
        }

    def preview_month_close(
        self,
        token: str | None,
        program_id: str,
        period_ym: str,
        auto_heal_strict_state_floor: bool | None = None,
        program_ids: list[str] | None = None,
        hold_payment_on_pending_review: bool | None = None,
    ) -> dict[str, Any]:
        """Dry-run Steps 1-3 of the Guided Monthly Close Wizard without sealing the month."""
        self.auth.require_role(token, {"admin", "payroll"})
        return self._preview_month_close_internal(
            program_id=program_id,
            period_ym=period_ym,
            auto_heal_strict_state_floor=auto_heal_strict_state_floor,
            program_ids=program_ids,
            hold_payment_on_pending_review=hold_payment_on_pending_review,
        )
