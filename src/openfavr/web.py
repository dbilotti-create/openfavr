"""FastAPI web server and API for OpenFAVR."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from collections import deque
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import Cookie, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .audit_pack import build_audit_pack
from .auth import AuthError
from .autonomous_close import (
    execute_exception_only_close,
    reconcile_post_paycheck_batch,
    run_preclose_t5_dry_run,
)
from .calculator import calculate_fleet_rates
from .comparator import compare_programs
from .compliance import evaluate_program_compliance, reconcile_annual_payroll
from .crypto import PiiVault
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .db import is_postgres_dsn
from .dec_page_parser import parse_insurance_dec_page_pdf
from .drift import evaluate_empirical_insurance_drift
from .excel_workbook import build_cfo_xray_workbook_bytes
from .io_helpers import load_declarations_json, load_program_config, load_roster_csv
from .mileage_validator import audit_mileage_logs, parse_mileage_csv
from .models import Employee, FavrProgramConfig, MileageTrip, VehicleDeclaration
from .notify import SmtpEmailSender
from .offline_verifier import export_self_proving_bundle
from .paths import resolve_demo_dir, resolve_snapshot_dir
from .pdf_renderer import render_board_switching_brief_pdf
from .playbooks import list_playbook_checklists, list_playbooks
from .portal import FavrPortalService
from .state_indemnification import simulate_state_indemnification
from .storage import DownloadSigner
from .vin_decoder import NhtsaVpicClient
from .hris_webhooks import HrisWebhookEvent, ingest_hris_webhook, verify_hris_webhook_signature
from .xray import run_shadow_xray


BASE_DIR = Path(__file__).resolve().parent
DEMO_DIR = resolve_demo_dir()
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="OpenFAVR", version="1.0.1")


class _AuthRateLimiter:
    """In-memory sliding-window rate limiter for auth endpoints."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str, max_requests: int = 10, window_seconds: int = 60) -> None:
        now = time.monotonic()
        bucket = self._hits.setdefault(key, deque())
        while bucket and (now - bucket[0]) > window_seconds:
            bucket.popleft()
        if len(bucket) >= max_requests:
            raise HTTPException(status_code=429, detail="Rate limit exceeded; retry shortly")
        bucket.append(now)

    def reset(self) -> None:
        self._hits.clear()


auth_rate_limiter = _AuthRateLimiter()


def is_production_mode() -> bool:
    return os.environ.get("OPENFAVR_PRODUCTION", "").strip().lower() in {"1", "true", "yes"}


def _enforce_no_path_override(path_value: str | None, default_value: str | None = None) -> None:
    if is_production_mode() and path_value is not None and path_value != default_value:
        raise HTTPException(
            status_code=403,
            detail="Custom filesystem db_path / output_dir overrides are disabled when OPENFAVR_PRODUCTION=1",
        )


@app.middleware("http")
async def add_security_headers(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-src 'self'; object-src 'self'"
    )
    return response


@app.exception_handler(ValueError)
async def value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


SESSION_COOKIE_NAME = "openfavr_session"


def _resolve_token(authorization: str | None, session_cookie: Any = None) -> str | None:
    if isinstance(authorization, str) and authorization.strip():
        return authorization
    if isinstance(session_cookie, str) and session_cookie.strip():
        return session_cookie
    return None


def _attach_session_cookie(resp: JSONResponse, session_token: str) -> JSONResponse:
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        httponly=True,
        samesite="lax",
        secure=is_production_mode() and os.environ.get("OPENFAVR_BASE_URL", "").startswith("https://"),
        path="/",
        max_age=12 * 3600,
    )
    return resp


class EvaluateRequest(BaseModel):
    program: FavrProgramConfig
    employees: list[Employee]
    declarations: list[VehicleDeclaration] = []
    trips: list[MileageTrip] = []
    fuel_shock_pct: Decimal = Decimal("0.40")
    insurance_shock_pct: Decimal = Decimal("0.25")
    saas_monthly_per_driver: Decimal = Decimal("40.00")
    flat_allowance_monthly: Decimal = Decimal("600.00")


class ValidateLogsRequest(BaseModel):
    csv_text: str
    program: FavrProgramConfig | None = None
    employees: list[Employee] = []
    declarations: list[VehicleDeclaration] = []


class ExportPackRequest(BaseModel):
    program: FavrProgramConfig
    employees: list[Employee]
    declarations: list[VehicleDeclaration] = []
    trips: list[MileageTrip] = []
    output_dir: str = "build/web_audit_pack"


class RatebookLookupRequest(BaseModel):
    state: str = "CA"
    zip_code: str = "94107"
    vehicle_class: str = "compact_suv"
    db_path: str | None = None


DEFAULT_RATEBOOK_DB = Path(__file__).resolve().parents[2] / "build" / "openratebook_ca.sqlite"
DEFAULT_PORTAL_DB = Path(__file__).resolve().parents[2] / "build" / "openfavr_portal.sqlite"


def _resolve_snapshot_dir() -> Path:
    return resolve_snapshot_dir()


def _resolve_ratebook_db(ratebook_db: str | None = None) -> str | None:
    if ratebook_db:
        return ratebook_db
    env_q = os.environ.get("OPENFAVR_RATEBOOK_DB", "").strip()
    if env_q and Path(env_q).exists():
        return env_q
    if DEFAULT_RATEBOOK_DB.exists():
        return str(DEFAULT_RATEBOOK_DB)
    return None


def _get_store(ratebook_db: str | None = None, apply_bls_insurance_cpi: bool = True) -> SnapshotStore:
    _enforce_no_path_override(ratebook_db)
    qdb = _resolve_ratebook_db(ratebook_db)
    return SnapshotStore(_resolve_snapshot_dir(), ratebook_db=qdb, apply_bls_insurance_cpi=apply_bls_insurance_cpi)


def _validate_production_security() -> None:
    if not is_production_mode():
        return
    if PiiVault.from_env() is None:
        raise RuntimeError(
            "OPENFAVR_PII_KEY must be configured with a valid 256-bit key when OPENFAVR_PRODUCTION=1"
        )
    DownloadSigner.from_env()


def _get_portal(db_path: str | None = None) -> FavrPortalService:
    _enforce_no_path_override(db_path)
    try:
        _validate_production_security()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    env_database_url = os.environ.get("DATABASE_URL", "").strip()
    env_portal = os.environ.get("OPENFAVR_PORTAL_DB", "").strip()
    if db_path:
        target: Path | str = db_path if is_postgres_dsn(db_path) else Path(db_path)
    elif is_postgres_dsn(env_database_url):
        target = env_database_url
    elif env_portal:
        target = env_portal if is_postgres_dsn(env_portal) else Path(env_portal)
    else:
        target = DEFAULT_PORTAL_DB
    qdb = _resolve_ratebook_db()
    return FavrPortalService(
        target,
        ratebook_db=qdb,
        snapshot_dir=_resolve_snapshot_dir(),
        pii_vault=PiiVault.from_env(),
    )


class PasswordLoginRequest(BaseModel):
    email: str
    password: str
    db_path: str | None = None


class ActionLinkIssueRequest(BaseModel):
    employee_id: str
    action_type: str = "section_606_upload"
    program_id: str = "MAIN"
    driver_email: str | None = None
    base_url: str = "http://localhost:8000"
    db_path: str | None = None


class InboundEmailRequest(BaseModel):
    eml_b64: str
    db_path: str | None = None


class XrayAnalyzeRequest(BaseModel):
    csv_text: str
    mode: str = "flat_allowance"
    mileage_logs_csv_text: str | None = None
    vendor_name: str | None = None
    default_flat_monthly: Decimal = Decimal("600.00")
    default_saas_monthly: Decimal = Decimal("45.00")
    standard_vehicle_id: str = "toyota_rav4_le_2026"
    retention_years: int = 4
    ratebook_db: str | None = None


class MagicLinkRequest(BaseModel):
    email: str
    db_path: str | None = None


class MagicLinkExchangeRequest(BaseModel):
    magic_token: str
    db_path: str | None = None


class PortalSection606Request(BaseModel):
    program_id: str = "MAIN"
    employee_id: str
    vin: str
    make: str
    model: str
    model_year: int
    purchase_or_cap_cost: Decimal
    odometer_reading: int
    dec_page_pdf_b64: str
    signer_name: str
    declaration_type: str = "auto"
    ownership_type: Literal["owned", "leased"] = "owned"
    no_prohibited_depreciation_attested: bool = True
    cost_as_new: Decimal | None = None
    first_allowance_year: int | None = None
    first_year_standard_auto_cost: Decimal | None = None
    submitted_date: date | None = None
    coverage_start_date: date | None = None
    db_path: str | None = None


class PortalMileageCsvRequest(BaseModel):
    program_id: str = "MAIN"
    employee_id: str
    csv_text: str
    db_path: str | None = None


class PortalShortfallClaimRequest(BaseModel):
    employee_id: str
    period_ym: str
    state: str
    documented_actual_cost: Decimal
    claimed_true_up: Decimal
    receipt_ref: str
    db_path: str | None = None


class PortalReviewClaimRequest(BaseModel):
    claim_id: str
    approve: bool
    approved_amount: Decimal | None = None
    db_path: str | None = None


class PortalCloseMonthRequest(BaseModel):
    program_id: str = "MAIN"
    program_ids: list[str] | None = None
    period_ym: str
    export_dir: str | None = None
    auto_heal_strict_state_floor: bool | None = None
    hold_payment_on_pending_review: bool | None = None
    expected_seal_sha256: str | None = None
    db_path: str | None = None


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "index.html")


@app.get("/health")
def api_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "openfavr",
        "version": app.version,
    }


@app.get("/ready")
def api_ready() -> dict[str, Any]:
    try:
        _validate_production_security()
        store = SnapshotStore(_resolve_snapshot_dir(), verify=True, ratebook_db=_resolve_ratebook_db())
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Readiness check failed: {exc}") from exc
    return {
        "ready": True,
        "snapshot_id": store.snapshot_id,
        "snapshot_manifest_sha256": store.manifest_sha256,
        "pii_encryption_configured": PiiVault.from_env() is not None,
        "ratebook_db_loaded": store.ratebook_store is not None,
    }


@app.get("/api/vehicles")
def api_vehicles() -> dict[str, Any]:
    store = _get_store()
    return {
        "snapshot_id": store.snapshot_id,
        "snapshot_manifest_sha256": store.manifest_sha256,
        "max_standard_auto_cost_2026": str(store.get_max_standard_auto_cost(2026)),
        "vehicles": [v.model_dump(mode="json") for v in store.list_vehicles()],
    }


@app.get("/api/playbooks")
def api_list_playbooks() -> dict[str, Any]:
    return {
        "playbooks": list_playbooks(),
        "checklists": list_playbook_checklists(),
    }


@app.get("/api/demo")
def api_demo() -> dict[str, Any]:
    program = load_program_config(DEMO_DIR / "program.yaml")
    employees = load_roster_csv(DEMO_DIR / "roster.csv")
    declarations = load_declarations_json(DEMO_DIR / "declarations.json")
    trips = parse_mileage_csv(DEMO_DIR / "mileage_logs.csv")
    return {
        "program": program.model_dump(mode="json"),
        "employees": [e.model_dump(mode="json") for e in employees],
        "declarations": [d.model_dump(mode="json") for d in declarations],
        "trips": [t.model_dump(mode="json") for t in trips],
    }


@app.post("/api/evaluate")
def api_evaluate(payload: EvaluateRequest) -> dict[str, Any]:
    store = _get_store()
    try:
        rates = calculate_fleet_rates(payload.program, payload.employees, store)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    mileage_audit = audit_mileage_logs(
        payload.trips, payload.employees, payload.declarations, payload.program
    )
    compliance = evaluate_program_compliance(
        payload.program, payload.employees, payload.declarations, mileage_audit.by_employee, store
    )
    reconciliations = reconcile_annual_payroll(
        payload.program, payload.employees, rates, compliance, mileage_audit.valid_trips, store
    )
    indemnification = simulate_state_indemnification(
        payload.program,
        payload.employees,
        rates,
        store,
        fuel_shock_pct=payload.fuel_shock_pct,
        insurance_shock_pct=payload.insurance_shock_pct,
    )
    comparison = compare_programs(
        payload.program,
        payload.employees,
        rates,
        reconciliations,
        indemnification,
        store,
        commercial_saas_monthly_per_driver=payload.saas_monthly_per_driver,
        flat_allowance_monthly=payload.flat_allowance_monthly,
    )

    return {
        "snapshot_id": store.snapshot_id,
        "snapshot_manifest_sha256": store.manifest_sha256,
        "rates": {k: v.model_dump(mode="json") for k, v in rates.items()},
        "compliance": compliance.model_dump(mode="json"),
        "mileage_summary": {k: v.model_dump(mode="json") for k, v in mileage_audit.by_employee.items()},
        "mileage_issues": [i.model_dump(mode="json") for i in mileage_audit.issues],
        "reconciliations": [r.model_dump(mode="json") for r in reconciliations],
        "indemnification": indemnification.model_dump(mode="json"),
        "comparison": comparison.model_dump(mode="json"),
    }


@app.post("/api/validate-logs")
def api_validate_logs(payload: ValidateLogsRequest) -> dict[str, Any]:
    try:
        trips = parse_mileage_csv(payload.csv_text, allow_file_path=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"CSV parse error: {exc}") from exc

    program = payload.program or load_program_config(DEMO_DIR / "program.yaml")
    employees = payload.employees or load_roster_csv(DEMO_DIR / "roster.csv")
    declarations = payload.declarations or load_declarations_json(DEMO_DIR / "declarations.json")

    audit = audit_mileage_logs(trips, employees, declarations, program)
    return {
        "total_trips": len(trips),
        "valid_trip_count": len(audit.valid_trips),
        "rejected_trip_count": len(audit.rejected_trips),
        "issues": [i.model_dump(mode="json") for i in audit.issues],
        "by_employee": {k: v.model_dump(mode="json") for k, v in audit.by_employee.items()},
    }


@app.post("/api/export-pack")
def api_export_pack(payload: ExportPackRequest) -> dict[str, Any]:
    _enforce_no_path_override(payload.output_dir, default_value="build/web_audit_pack")
    store = _get_store()
    res = build_audit_pack(
        payload.program,
        payload.employees,
        payload.declarations,
        payload.trips,
        store,
        payload.output_dir,
        deterministic=True,
    )
    return res.model_dump(mode="json")


@app.get("/api/ratebook/info")
def api_ratebook_info(db_path: str | None = None) -> dict[str, Any]:
    from .openratebook.store import OpenRatebookStore

    _enforce_no_path_override(db_path)
    target = Path(db_path) if db_path else DEFAULT_RATEBOOK_DB
    if not target.exists():
        return {"loaded": False, "db_path": str(target), "filings": []}
    qstore = OpenRatebookStore(target)
    return {"loaded": True, "db_path": str(target), "filings": qstore.list_filings()}


@app.get("/api/ratebook/states")
def api_ratebook_states() -> dict[str, Any]:
    from .openratebook.multistate import list_supported_state_adapters

    return {
        "explicit_adapters": list_supported_state_adapters(),
        "all_50_states_serff_supported": True,
    }


@app.get("/api/ratebook/carrier-parsers")
def api_ratebook_carrier_parsers() -> dict[str, Any]:
    from .openratebook.carrier_parsers import CARRIER_PARSERS_CATALOG, TOP_10_FLEET_STATES

    return {
        "carrier_families": CARRIER_PARSERS_CATALOG,
        "top_10_fleet_states": list(TOP_10_FLEET_STATES),
    }


@app.get("/api/zip/{zip_code}")
def api_zip_lookup(zip_code: str, neighbors: int = 5) -> dict[str, Any]:
    store = _get_store()
    info = store.get_zip_geo_info(zip_code)
    if info is None or store.zip_geo is None:
        raise HTTPException(status_code=404, detail=f"US ZIP code not found: {zip_code}")
    return {
        **info,
        "nearest_zctas": store.zip_geo.nearest_zctas(zip_code, k=max(1, min(20, neighbors))),
    }


@app.post("/api/ratebook/lookup")
def api_ratebook_lookup(payload: RatebookLookupRequest) -> dict[str, Any]:
    from .openratebook.store import OpenRatebookStore

    _enforce_no_path_override(payload.db_path)
    target = Path(payload.db_path) if payload.db_path else DEFAULT_RATEBOOK_DB
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"OpenRatebook DB not found at {target}")
    qstore = OpenRatebookStore(target)
    res = qstore.lookup_zip(payload.state, payload.zip_code, payload.vehicle_class)
    if res is None:
        raise HTTPException(
            status_code=404,
            detail=f"No OpenRatebook coverage found for {payload.zip_code}, {payload.state}",
        )
    return res.model_dump(mode="json")


@app.get("/portal", response_class=HTMLResponse)
def portal_page(request: Request) -> Any:
    try:
        svc = _get_portal()
        if svc.auth.needs_setup():
            return RedirectResponse(url="/setup", status_code=302)
    except Exception:
        pass
    return templates.TemplateResponse(request, "portal.html")


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "setup.html")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "login.html")


@app.get("/portal/drivers/{employee_id}", response_class=HTMLResponse)
def driver_dossier_page(request: Request, employee_id: str) -> HTMLResponse:
    return templates.TemplateResponse(request, "dossier.html", {"employee_id": employee_id})


@app.post("/api/portal/auth/magic-link")
def api_portal_magic_link(
    payload: MagicLinkRequest,
    email_sender: Any | None = None,
) -> dict[str, Any]:
    _enforce_no_path_override(payload.db_path)
    if is_production_mode():
        limit = int(os.environ.get("OPENFAVR_AUTH_RATE_LIMIT", "10"))
        auth_rate_limiter.check(f"ml:{payload.email.strip().lower()}", max_requests=limit)
        try:
            svc = _get_portal(payload.db_path)
            token = svc.auth.issue_magic_link(payload.email)
            sender = email_sender or SmtpEmailSender.from_env()
            if sender is not None:
                portal_base = os.environ.get("OPENFAVR_BASE_URL", "http://localhost:8000").rstrip("/")
                sender.send_email(
                    payload.email.strip(),
                    "Your OpenFAVR Sign-In Link",
                    f"Sign in using your single-use link:\n{portal_base}/login?magic_token={token}\n",
                )
        except AuthError:
            # Never disclose whether an account email exists in production mode
            pass
        return {"status": "sent"}

    try:
        svc = _get_portal(payload.db_path)
        token = svc.auth.issue_magic_link(payload.email)
        return {"magic_token": token}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/auth/login")
def api_portal_login(payload: PasswordLoginRequest) -> dict[str, Any]:
    _enforce_no_path_override(payload.db_path)
    if is_production_mode():
        limit = int(os.environ.get("OPENFAVR_AUTH_RATE_LIMIT", "10"))
        auth_rate_limiter.check(f"pw:{payload.email.strip().lower()}", max_requests=limit)
    try:
        svc = _get_portal(payload.db_path)
        session_token, principal = svc.auth.authenticate_password(payload.email, payload.password)
        return {"session_token": session_token, "principal": principal.model_dump(mode="json")}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/auth/logout")
def api_portal_logout(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    _enforce_no_path_override(db_path)
    svc = _get_portal(db_path)
    tok = _resolve_token(authorization, openfavr_session)
    revoked = svc.auth.revoke_session(tok)
    return {"revoked": revoked}


class SetupBootstrapRequest(BaseModel):
    admin_email: str
    admin_password: str
    program_name: str | None = None
    standard_vehicle_id: str | None = None
    retention_years: int | None = None
    load_demo_fleet: bool = True
    roster_csv_text: str | None = None
    playbook_id: str | None = None
    db_path: str | None = None


class InviteUserRequest(BaseModel):
    email: str
    role: str
    employee_id: str | None = None
    password: str | None = None
    base_url: str = "http://localhost:8000"
    db_path: str | None = None


class ClosePreviewRequest(BaseModel):
    program_id: str = "MAIN"
    program_ids: list[str] | None = None
    period_ym: str
    auto_heal_strict_state_floor: bool | None = None
    hold_payment_on_pending_review: bool | None = None
    db_path: str | None = None


@app.post("/api/portal/setup")
def api_portal_setup(payload: SetupBootstrapRequest) -> JSONResponse:
    _enforce_no_path_override(payload.db_path)
    try:
        svc = _get_portal(payload.db_path)
        res = svc.bootstrap_initial_admin_and_program(
            admin_email=payload.admin_email,
            admin_password=payload.admin_password,
            program_name=payload.program_name,
            standard_vehicle_id=payload.standard_vehicle_id,
            retention_years=payload.retention_years,
            load_demo_fleet=payload.load_demo_fleet,
            roster_csv_text=payload.roster_csv_text,
            playbook_id=payload.playbook_id,
        )
        body = {k: v for k, v in res.items() if k != "session_token"}
        return _attach_session_cookie(JSONResponse(body), res["session_token"])
    except (AuthError, ValueError, FileNotFoundError, KeyError) as exc:
        code = getattr(exc, "status_code", 400)
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.post("/api/portal/auth/cookie-login")
def api_portal_cookie_login(payload: PasswordLoginRequest) -> JSONResponse:
    res = api_portal_login(payload)
    return _attach_session_cookie(JSONResponse({"principal": res["principal"]}), res["session_token"])


@app.post("/api/portal/auth/cookie-exchange")
def api_portal_cookie_exchange(payload: MagicLinkExchangeRequest) -> JSONResponse:
    res = api_portal_exchange(payload)
    return _attach_session_cookie(JSONResponse({"principal": res["principal"]}), res["session_token"])


@app.post("/api/portal/auth/cookie-logout")
def api_portal_cookie_logout(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> JSONResponse:
    res = api_portal_logout(db_path=db_path, authorization=authorization, openfavr_session=openfavr_session)
    resp = JSONResponse(res)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/api/portal/auth/me")
def api_portal_me(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    _enforce_no_path_override(db_path)
    svc = _get_portal(db_path)
    tok = _resolve_token(authorization, openfavr_session)
    try:
        principal = svc.auth.resolve_session(tok)
        return {"authenticated": True, "needs_setup": svc.auth.needs_setup(), "principal": principal.model_dump(mode="json")}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/auth/exchange")
def api_portal_exchange(payload: MagicLinkExchangeRequest) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        session_token, principal = svc.auth.exchange_magic_link(payload.magic_token)
        return {"session_token": session_token, "principal": principal.model_dump(mode="json")}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/driver/section-606")
def api_portal_driver_section_606(
    payload: PortalSection606Request,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        pdf_bytes = base64.b64decode(payload.dec_page_pdf_b64)
        return svc.driver_onboard_section_606(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            employee_id=payload.employee_id,
            vin=payload.vin,
            make=payload.make,
            model=payload.model,
            model_year=payload.model_year,
            purchase_or_cap_cost=payload.purchase_or_cap_cost,
            odometer_reading=payload.odometer_reading,
            dec_page_pdf_bytes=pdf_bytes,
            signer_name=payload.signer_name,
            declaration_type=payload.declaration_type,
            ownership_type=payload.ownership_type,
            no_prohibited_depreciation_attested=payload.no_prohibited_depreciation_attested,
            cost_as_new=payload.cost_as_new,
            first_allowance_year=payload.first_allowance_year,
            first_year_standard_auto_cost=payload.first_year_standard_auto_cost,
            submitted_date=payload.submitted_date,
            coverage_start_date=payload.coverage_start_date,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/portal/driver/mileage-csv")
def api_portal_driver_mileage(
    payload: PortalMileageCsvRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.driver_upload_mileage_csv(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            employee_id=payload.employee_id,
            csv_text=payload.csv_text,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/driver/shortfall-claim")
def api_portal_driver_claim(
    payload: PortalShortfallClaimRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.driver_submit_shortfall_claim(
            token=_resolve_token(authorization, openfavr_session),
            employee_id=payload.employee_id,
            period_ym=payload.period_ym,
            state=payload.state,
            documented_actual_cost=payload.documented_actual_cost,
            claimed_true_up=payload.claimed_true_up,
            receipt_ref=payload.receipt_ref,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/review-claim")
def api_portal_admin_review_claim(
    payload: PortalReviewClaimRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_review_shortfall_claim(
            token=_resolve_token(authorization, openfavr_session),
            claim_id=payload.claim_id,
            approve=payload.approve,
            approved_amount=payload.approved_amount,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/close-month")
def api_portal_admin_close_month(
    payload: PortalCloseMonthRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    _enforce_no_path_override(payload.export_dir, "build/portal_exports")
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_close_month_and_export(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            period_ym=payload.period_ym,
            export_dir=payload.export_dir,
            auto_heal_strict_state_floor=payload.auto_heal_strict_state_floor,
            program_ids=payload.program_ids,
            expected_seal_sha256=payload.expected_seal_sha256,
            hold_payment_on_pending_review=payload.hold_payment_on_pending_review,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/portal/clocks")
def api_portal_clocks(
    program_id: str = "MAIN",
    as_of_date: str | None = None,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        ref_date = date.fromisoformat(as_of_date) if (as_of_date and as_of_date.strip()) else date.today()
        return svc.run_clock_sweep(_resolve_token(authorization, openfavr_session), program_id, ref_date)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/portal/auditor/bundle")
def api_portal_auditor_bundle(
    program_id: str = "MAIN",
    tax_year: int = 2026,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return svc.auditor_get_bundle(_resolve_token(authorization, openfavr_session), program_id, tax_year)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/action-link")
def api_portal_admin_action_link(
    payload: ActionLinkIssueRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.issue_driver_action_link(
            token=_resolve_token(authorization, openfavr_session),
            employee_id=payload.employee_id,
            action_type=payload.action_type,
            program_id=payload.program_id,
            base_url=payload.base_url,
            driver_email=payload.driver_email,
            email_sender=SmtpEmailSender.from_env(),
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/inbound-email")
def api_portal_inbound_email(payload: InboundEmailRequest) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        raw_eml = base64.b64decode(payload.eml_b64)
        return svc.ingest_inbound_email(raw_eml)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/action/{action_token}", response_class=HTMLResponse)
def action_page(request: Request, action_token: str) -> HTMLResponse:
    return templates.TemplateResponse(request, "action.html", {"action_token": action_token})


@app.post("/api/action/{action_token}/upload")
def api_action_upload(
    action_token: str,
    file: UploadFile = File(...),
    vin: str = Form(default=""),
    make: str = Form(default=""),
    model: str = Form(default=""),
    model_year: int = Form(default=2026),
    ownership_type: str = Form(default="owned"),
    purchase_or_cap_cost: Decimal = Form(default=Decimal("0.00")),
    cost_as_new: Decimal | None = Form(default=None),
    odometer_reading: int = Form(default=0),
    no_prohibited_depreciation_attested: bool = Form(default=False),
    signer_name: str = Form(default=""),
    db_path: str | None = Form(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        raw_bytes = file.file.read()
        fname = (file.filename or "").lower()
        if fname.endswith(".csv"):
            return svc.submit_mileage_via_action_token(
                action_token=action_token,
                csv_text=raw_bytes.decode("utf-8-sig"),
            )
        return svc.submit_section_606_via_action_token(
            action_token=action_token,
            vin=vin,
            make=make,
            model=model,
            model_year=model_year,
            purchase_or_cap_cost=purchase_or_cap_cost,
            odometer_reading=odometer_reading,
            dec_page_pdf_bytes=raw_bytes,
            signer_name=signer_name,
            ownership_type=ownership_type,
            no_prohibited_depreciation_attested=no_prohibited_depreciation_attested,
            cost_as_new=cost_as_new,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/xray", response_class=HTMLResponse)
def xray_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "xray.html")


def _run_xray_from_request(payload: XrayAnalyzeRequest) -> dict[str, Any]:
    prog = FavrProgramConfig(
        program_name="OpenFAVR Transition Program 2026",
        tax_year=2026,
        standard_vehicle_id=payload.standard_vehicle_id,
        retention_years=payload.retention_years,
    )
    store = _get_store(payload.ratebook_db, apply_bls_insurance_cpi=prog.apply_bls_insurance_cpi)
    mode = "commercial_vendor" if payload.mode == "commercial_vendor" else "flat_allowance"
    report = run_shadow_xray(
        fleet_csv=payload.csv_text,
        mode=mode,
        store=store,
        program=prog,
        mileage_logs_csv=payload.mileage_logs_csv_text,
        vendor_name=payload.vendor_name,
        default_flat_monthly=payload.default_flat_monthly,
        default_saas_monthly=payload.default_saas_monthly,
        allow_file_path=False,
    )
    return {k: v for k, v in report.items() if not k.startswith("_")}


@app.post("/api/xray/analyze")
def api_xray_analyze(payload: XrayAnalyzeRequest) -> dict[str, Any]:
    return _run_xray_from_request(payload)


@app.post("/api/xray/brief-pdf")
def api_xray_brief_pdf(payload: XrayAnalyzeRequest) -> Response:
    try:
        serializable = _run_xray_from_request(payload)
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with tempfile.TemporaryDirectory(prefix="openfavr_xray_pdf_") as tmp:
        pdf_path = render_board_switching_brief_pdf(serializable, Path(tmp) / "board_switching_brief.pdf")
        pdf_bytes = pdf_path.read_bytes()
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="openfavr_board_switching_brief.pdf"'},
    )


@app.post("/api/xray/workbook.xlsx")
def api_xray_workbook_xlsx(payload: XrayAnalyzeRequest) -> Response:
    try:
        serializable = _run_xray_from_request(payload)
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    xlsx_bytes = build_cfo_xray_workbook_bytes(serializable)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="openfavr_cfo_financial_model.xlsx"'},
    )


class PortalRosterImportRequest(BaseModel):
    program_id: str = "MAIN"
    program: FavrProgramConfig
    csv_text: str
    db_path: str | None = None


class PortalLifecycleEventRequest(BaseModel):
    employee_id: str
    effective_date: date
    event_type: str
    payload: dict[str, Any]
    db_path: str | None = None


class PortalSingleTripRequest(BaseModel):
    program_id: str = "MAIN"
    employee_id: str
    trip_date: date
    origin: str
    destination: str
    business_purpose: str
    miles: Decimal
    classification: str = "business"
    db_path: str | None = None


class PortalReviewDeclarationRequest(BaseModel):
    decl_id: str
    approve: bool
    reviewer_note: str = ""
    db_path: str | None = None


@app.post("/api/portal/admin/roster-import")
def api_portal_admin_roster_import(
    payload: PortalRosterImportRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_import_roster_csv(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            program=payload.program,
            csv_text=payload.csv_text,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/lifecycle-event")
def api_portal_admin_lifecycle_event(
    payload: PortalLifecycleEventRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_record_lifecycle_event(
            token=_resolve_token(authorization, openfavr_session),
            employee_id=payload.employee_id,
            effective_date=payload.effective_date,
            event_type=payload.event_type,
            payload=payload.payload,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/portal/admin/review-queue")
def api_portal_admin_review_queue(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return svc.admin_list_review_queue(_resolve_token(authorization, openfavr_session))
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/review-declaration")
def api_portal_admin_review_declaration(
    payload: PortalReviewDeclarationRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_review_declaration(
            token=_resolve_token(authorization, openfavr_session),
            decl_id=payload.decl_id,
            approve=payload.approve,
            reviewer_note=payload.reviewer_note,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/driver/trip")
def api_portal_driver_single_trip(
    payload: PortalSingleTripRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.driver_log_single_trip(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            employee_id=payload.employee_id,
            trip_date=payload.trip_date,
            origin=payload.origin,
            destination=payload.destination,
            business_purpose=payload.business_purpose,
            miles=payload.miles,
            classification=payload.classification,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/portal/exports")
def api_portal_list_exports(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return {"artifacts": svc.list_downloadable_artifacts(_resolve_token(authorization, openfavr_session))}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/portal/exports/{artifact_id}")
def api_portal_download_export(
    artifact_id: str,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> Response:
    try:
        svc = _get_portal(db_path)
        tok = _resolve_token(authorization, openfavr_session)
        art = svc.download_artifact(tok, artifact_id)
        return Response(
            content=art["content_bytes"],
            media_type=art["media_type"],
            headers={"Content-Disposition": f'attachment; filename="{art["filename"]}"'},
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/portal/admin/users")
def api_portal_admin_list_users(
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return {"users": svc.admin_list_users(_resolve_token(authorization, openfavr_session))}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/users")
def api_portal_admin_invite_user(
    payload: InviteUserRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.admin_invite_user(
            token=_resolve_token(authorization, openfavr_session),
            email=payload.email,
            role=payload.role,
            employee_id=payload.employee_id,
            password=payload.password,
            email_sender=SmtpEmailSender.from_env(),
            base_url=payload.base_url,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/users/{user_id}/deactivate")
def api_portal_admin_deactivate_user(
    user_id: str,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return svc.admin_deactivate_user(_resolve_token(authorization, openfavr_session), user_id)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/portal/drivers")
def api_portal_list_drivers(
    program_id: str = "MAIN",
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return {"drivers": svc.list_driver_summaries(_resolve_token(authorization, openfavr_session), program_id)}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/portal/drivers/{employee_id}/dossier")
def api_portal_driver_dossier(
    employee_id: str,
    program_id: str = "MAIN",
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(db_path)
        return svc.get_employee_dossier(
            _resolve_token(authorization, openfavr_session),
            program_id=program_id,
            employee_id=employee_id,
            signer=DownloadSigner.from_env(),
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/portal/admin/close-preview")
def api_portal_admin_close_preview(
    payload: ClosePreviewRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    try:
        svc = _get_portal(payload.db_path)
        return svc.preview_month_close(
            token=_resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            period_ym=payload.period_ym,
            auto_heal_strict_state_floor=payload.auto_heal_strict_state_floor,
            program_ids=payload.program_ids,
            hold_payment_on_pending_review=payload.hold_payment_on_pending_review,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/downloads/signed")
def api_signed_download(
    sig: str,
    inline: int = 0,
    db_path: str | None = None,
) -> Response:
    _enforce_no_path_override(db_path)
    signer = DownloadSigner.from_env()
    try:
        kind, rid = signer.verify(sig)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    svc = _get_portal(db_path)
    disp = "inline" if inline else "attachment"
    try:
        if kind == "document":
            doc = svc.ledger.get_document(rid)
            return Response(
                content=doc["content_bytes"],
                media_type="application/pdf",
                headers={"Content-Disposition": f'{disp}; filename="{rid}.pdf"'},
            )
        if kind == "artifact":
            art = svc.ledger.get_export_artifact(rid)
            raw = Path(art["file_path"]).read_bytes()
            return Response(
                content=raw,
                media_type=art["media_type"],
                headers={"Content-Disposition": f'{disp}; filename="{art["filename"]}"'},
            )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail=f"Unsupported signed resource kind: {kind}")


def _resolve_db_target(db_path: str | None = None) -> Path | str:
    _enforce_no_path_override(db_path)
    env_database_url = os.environ.get("DATABASE_URL", "").strip()
    env_portal = os.environ.get("OPENFAVR_PORTAL_DB", "").strip()
    if db_path:
        return db_path if is_postgres_dsn(db_path) else Path(db_path)
    if is_postgres_dsn(env_database_url):
        return env_database_url
    if env_portal:
        return env_portal if is_postgres_dsn(env_portal) else Path(env_portal)
    return DEFAULT_PORTAL_DB


@app.get("/api/vin/{vin}")
def api_vin_decode(vin: str, db_path: str | None = None) -> dict[str, Any]:
    """Decode a 17-character VIN via NHTSA vPIC cache/API and match EPA catalog MSRP."""
    target = _resolve_db_target(db_path)
    store = _get_store()
    client = NhtsaVpicClient(target)
    try:
        res = client.decode_vin(vin, store=store)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"VIN decode failed: {exc}") from exc
    if not res.vin_valid_check_digit and not res.make:
        raise HTTPException(status_code=400, detail=f"Invalid VIN check digit or unknown VIN: {vin}")
    return res.model_dump(mode="json")


@app.post("/api/webhooks/hris/{provider}")
async def api_hris_webhook(
    provider: str,
    request: Request,
    db_path: str | None = None,
    x_openfavr_signature: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Receive idempotent, HMAC-verified HRIS webhooks (hire/termination/rehire/address/swap)."""
    svc = _get_portal(db_path)
    raw_body = await request.body()
    secret = os.environ.get("OPENFAVR_HRIS_WEBHOOK_SECRET", "").strip()
    if secret:
        if not verify_hris_webhook_signature(raw_body, x_openfavr_signature, secret):
            raise HTTPException(status_code=401, detail="Invalid or missing X-OpenFAVR-Signature")
    else:
        try:
            svc.auth.require_role(_resolve_token(authorization, openfavr_session), {"admin"})
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    try:
        payload_dict = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        if not isinstance(payload_dict, dict):
            raise ValueError("Webhook payload must be a JSON object")
        payload_dict["provider"] = provider.strip().lower()
        event = HrisWebhookEvent.model_validate(payload_dict)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid HRIS webhook payload: {exc}") from exc

    try:
        return ingest_hris_webhook(svc.ledger, svc.auth, event)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class ActionQuickTripRequest(BaseModel):
    trip_date: date
    origin: str
    destination: str
    business_purpose: str
    miles: Decimal
    classification: str = "business"
    db_path: str | None = None


class PortalCalendarIcsPreviewRequest(BaseModel):
    program_id: str = "MAIN"
    employee_id: str
    ics_text: str
    regular_office_zip: str | None = None
    chain_daily_stops: bool = True
    as_of_date: date | None = None
    db_path: str | None = None


class PortalCalendarIcsConfirmRequest(BaseModel):
    program_id: str = "MAIN"
    employee_id: str
    trips: list[dict[str, Any]]
    ics_sha256: str = ""
    as_of_date: date | None = None
    db_path: str | None = None


class ActionCalendarIcsPreviewRequest(BaseModel):
    ics_text: str
    regular_office_zip: str | None = None
    chain_daily_stops: bool = True
    as_of_date: date | None = None
    db_path: str | None = None


class ActionCalendarIcsConfirmRequest(BaseModel):
    trips: list[dict[str, Any]]
    ics_sha256: str = ""
    as_of_date: date | None = None
    db_path: str | None = None


class AutonomousPrecloseRequest(BaseModel):
    program_id: str = "MAIN"
    program_ids: list[str] | None = None
    period_ym: str
    as_of_date: date | None = None
    reserve_budget_usd: Decimal = Decimal("500.00")
    drift_threshold_pct: Decimal = Decimal("0.10")
    auto_heal_strict_state_floor: bool | None = True
    db_path: str | None = None


class AutonomousCloseRequest(AutonomousPrecloseRequest):
    export_dir: str = "build/portal_exports"
    controller_override: bool = False


class PaycheckReconcileRequest(BaseModel):
    period_ym: str
    provider: str = "gusto"
    batch_ref: str = ""
    payouts: str | list[dict[str, Any]]
    db_path: str | None = None


@app.get("/manifest.webmanifest")
def pwa_manifest() -> JSONResponse:
    """Zero-install Driver PWA web app manifest."""
    return JSONResponse(
        content={
            "name": "OpenFAVR Driver",
            "short_name": "OpenFAVR",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0b101b",
            "theme_color": "#0b101b",
            "description": "Zero-install FAVR §6.06 Dec Page, VIN decode, and 1-tap business trip capture.",
        },
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def pwa_service_worker() -> Response:
    """Minimal cache-safe service worker for OpenFAVR Driver PWA shell."""
    js = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
    )
    return Response(content=js, media_type="application/javascript")


@app.get("/api/action/{action_token}/decode-vin")
def api_action_decode_vin(action_token: str, vin: str, db_path: str | None = None) -> dict[str, Any]:
    """Decode a VIN via NHTSA vPIC using a driver's active zero-login action token."""
    try:
        svc = _get_portal(db_path)
        return svc.decode_vin_via_action_token(action_token, vin)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/action/{action_token}/quick-trip")
def api_action_quick_trip(action_token: str, payload: ActionQuickTripRequest) -> dict[str, Any]:
    """Submit a 1-tap Driver PWA trip using a zero-login capability token."""
    try:
        svc = _get_portal(payload.db_path)
        return svc.submit_quick_trip_via_action_token(
            action_token,
            trip_date=payload.trip_date,
            origin=payload.origin,
            destination=payload.destination,
            business_purpose=payload.business_purpose,
            miles=payload.miles,
            classification=payload.classification,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/portal/driver/calendar-ics/preview")
def api_portal_driver_calendar_ics_preview(
    payload: PortalCalendarIcsPreviewRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Preview Rev. Rul. 99-7 business trips extracted from a driver's .ics calendar file."""
    try:
        svc = _get_portal(payload.db_path)
        return svc.driver_preview_ics_calendar(
            _resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            employee_id=payload.employee_id,
            ics_text=payload.ics_text,
            regular_office_zip=payload.regular_office_zip,
            chain_daily_stops=payload.chain_daily_stops,
            as_of_date=payload.as_of_date,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/portal/driver/calendar-ics/confirm")
def api_portal_driver_calendar_ics_confirm(
    payload: PortalCalendarIcsConfirmRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Persist user-reviewed calendar trips via the authenticated portal API."""
    try:
        svc = _get_portal(payload.db_path)
        return svc.driver_confirm_ics_trips(
            _resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            employee_id=payload.employee_id,
            trips_payload=payload.trips,
            ics_sha256=payload.ics_sha256,
            as_of_date=payload.as_of_date,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/action/{action_token}/calendar-ics/preview")
def api_action_calendar_ics_preview(
    action_token: str,
    payload: ActionCalendarIcsPreviewRequest,
) -> dict[str, Any]:
    """Preview .ics calendar trips via a zero-login driver capability token (does not consume)."""
    try:
        svc = _get_portal(payload.db_path)
        return svc.preview_ics_via_action_token(
            action_token,
            payload.ics_text,
            regular_office_zip=payload.regular_office_zip,
            chain_daily_stops=payload.chain_daily_stops,
            as_of_date=payload.as_of_date,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/action/{action_token}/calendar-ics/confirm")
def api_action_calendar_ics_confirm(
    action_token: str,
    payload: ActionCalendarIcsConfirmRequest,
) -> dict[str, Any]:
    """Confirm .ics calendar trips via a zero-login driver capability token."""
    try:
        svc = _get_portal(payload.db_path)
        return svc.confirm_ics_via_action_token(
            action_token,
            payload.trips,
            ics_sha256=payload.ics_sha256,
            as_of_date=payload.as_of_date,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/portal/admin/autonomous/drift")
def api_autonomous_drift(
    program_id: str = "MAIN",
    as_of_date: date | None = None,
    drift_threshold_pct: Decimal = Decimal("0.10"),
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Return closed-loop strict-state empirical Dec-Page vs. OpenRatebook drift diagnostics."""
    try:
        svc = _get_portal(db_path)
        svc.auth.require_role(_resolve_token(authorization, openfavr_session), {"admin", "payroll", "auditor"})
        store = svc._store(program_id=program_id)
        return evaluate_empirical_insurance_drift(
            svc.ledger,
            program_id,
            store,
            as_of_date=as_of_date,
            drift_threshold_pct=drift_threshold_pct,
        ).model_dump(mode="json")
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/portal/admin/autonomous/preclose")
def api_autonomous_preclose(
    payload: AutonomousPrecloseRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Execute T-5d pre-close dry-run, issue targeted nudges, and evaluate controller exceptions."""
    try:
        svc = _get_portal(payload.db_path)
        return run_preclose_t5_dry_run(
            svc,
            _resolve_token(authorization, openfavr_session),
            payload.period_ym,
            as_of_date=payload.as_of_date,
            program_id=payload.program_id,
            program_ids=payload.program_ids,
            reserve_budget_usd=payload.reserve_budget_usd,
            drift_threshold_pct=payload.drift_threshold_pct,
            auto_heal_strict_state_floor=payload.auto_heal_strict_state_floor,
            email_sender=SmtpEmailSender.from_env(),
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"TSA timestamp request failed: {exc}") from exc


@app.post("/api/portal/admin/autonomous/close")
def api_autonomous_close(
    payload: AutonomousCloseRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Seal month automatically when exception-free or require controller_override=true."""
    _enforce_no_path_override(payload.export_dir, "build/portal_exports")
    try:
        svc = _get_portal(payload.db_path)
        return execute_exception_only_close(
            svc,
            _resolve_token(authorization, openfavr_session),
            payload.period_ym,
            program_id=payload.program_id,
            program_ids=payload.program_ids,
            as_of_date=payload.as_of_date,
            export_dir=payload.export_dir,
            reserve_budget_usd=payload.reserve_budget_usd,
            drift_threshold_pct=payload.drift_threshold_pct,
            auto_heal_strict_state_floor=payload.auto_heal_strict_state_floor,
            controller_override=payload.controller_override,
            email_sender=SmtpEmailSender.from_env(),
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"TSA timestamp request failed: {exc}") from exc


@app.post("/api/portal/admin/autonomous/reconcile-paycheck")
def api_autonomous_reconcile_paycheck(
    payload: PaycheckReconcileRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Reconcile post-paycheck payroll disbursement batch against sealed period line items."""
    try:
        svc = _get_portal(payload.db_path)
        return reconcile_post_paycheck_batch(
            svc,
            _resolve_token(authorization, openfavr_session),
            payload.period_ym,
            payload.provider,
            payload.payouts,
            batch_ref=payload.batch_ref,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class SelfProvingBundleRequest(BaseModel):
    program_id: str = "MAIN"
    tax_year: int = 2026
    output_dir: str = "build/self_proving_bundle"
    tsa_url: str | None = None
    db_path: str | None = None


@app.post("/api/portal/auditor/self-proving-bundle")
def api_auditor_self_proving_bundle(
    payload: SelfProvingBundleRequest,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Export an RFC 6962 + RFC 3161 TSA anchored self-proving bundle for offline verification."""
    _enforce_no_path_override(payload.output_dir, "build/self_proving_bundle")
    try:
        svc = _get_portal(payload.db_path)
        return export_self_proving_bundle(
            svc,
            _resolve_token(authorization, openfavr_session),
            program_id=payload.program_id,
            tax_year=payload.tax_year,
            output_dir=payload.output_dir,
            tsa_url=payload.tsa_url,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"TSA timestamp request failed: {exc}") from exc


@app.get("/api/portal/auditor/anchors")
def api_auditor_anchors(
    tax_year: int | None = None,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """List persisted Rung-3 RFC 3161 Merkle tree anchors."""
    try:
        svc = _get_portal(db_path)
        svc.auth.require_role(_resolve_token(authorization, openfavr_session), {"auditor", "admin", "payroll"})
        anchors = svc.ledger.list_merkle_anchors(tax_year=tax_year)
        return {"anchors": anchors, "count": len(anchors)}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/portal/auditor/anchors/{anchor_id}/passport")
def api_auditor_anchor_passport(
    anchor_id: str,
    db_path: str | None = None,
    authorization: str | None = Header(default=None),
    openfavr_session: str | None = Cookie(default=None),
) -> Response:
    """Serve zero-dependency single-file WebCrypto audit_passport.html for a persisted Merkle anchor."""
    try:
        svc = _get_portal(db_path)
        svc.auth.require_role(_resolve_token(authorization, openfavr_session), {"auditor", "admin", "payroll"})
        anchors = svc.ledger.list_merkle_anchors()
        match = next((a for a in anchors if str(a["anchor_id"]) == anchor_id), None)
        if match is None:
            raise HTTPException(status_code=404, detail=f"Unknown anchor_id: {anchor_id}")
        b_dir = Path(str(match["bundle_dir"]))
        passport_file = b_dir / "audit_passport.html"
        if not passport_file.is_file():
            if not b_dir.is_dir():
                raise HTTPException(status_code=404, detail=f"Archived bundle directory missing: {b_dir}")
            from .audit_passport import build_audit_passport_html

            passport_file = build_audit_passport_html(b_dir)
        return Response(
            content=passport_file.read_text(encoding="utf-8"),
            media_type="text/html",
            headers={"Content-Disposition": f'inline; filename="{anchor_id}_audit_passport.html"'},
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
