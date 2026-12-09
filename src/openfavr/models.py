"""Core domain models for OpenFAVR using Pydantic v2 and Decimal precision."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, Field, field_validator


CENT = Decimal("0.01")
FOUR_DP = Decimal("0.0001")


def q_cent(value: Decimal | int | float | str) -> Decimal:
    """Quantize a numeric value to two decimal places using ROUND_HALF_UP."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def q_four(value: Decimal | int | float | str) -> Decimal:
    """Quantize a numeric value to four decimal places using ROUND_HALF_UP."""
    return Decimal(str(value)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)


class Locality(BaseModel):
    """Geographic locality for residence (fixed) or driving territory (variable)."""

    city: str
    state: str
    zip_code: str = ""

    @field_validator("state")
    @classmethod
    def _normalize_state(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("city")
    @classmethod
    def _normalize_city(cls, value: str) -> str:
        return value.strip()


class StandardAutomobile(BaseModel):
    """Baseline vehicle selected by the FAVR program."""

    id: str
    year: int
    make: str
    model: str
    trim: str = ""
    drivetrain: str = ""
    vehicle_class: str
    msrp: Decimal
    invoice_price: Decimal | None = None
    fuel_type: Literal["gasoline", "electric"] = "gasoline"
    epa_combined_mpg: Decimal | None = None
    epa_kwh_per_100mi: Decimal | None = None
    source: str = "EPA/DOE FuelEconomy.gov"


class FavrProgramConfig(BaseModel):
    """Employer FAVR plan configuration under IRS Rev. Proc. 2019-46 §6."""

    program_name: str
    tax_year: int = 2026
    standard_vehicle_id: str
    custom_standard_auto: StandardAutomobile | None = None
    standard_auto_cost_override: Decimal | None = None
    retention_years: int = 4
    custom_residual_pct: Decimal | None = None
    projected_annual_business_miles: int = 15000
    projected_total_annual_miles: int = 20000
    payment_cadence: Literal["weekly", "biweekly", "semi_monthly", "monthly", "quarterly"] = "monthly"
    first_pay_date: date | None = None
    required_insurance_limits: str = "100/300/50"
    optional_high_mileage_rate: Decimal = Decimal("0.00")
    high_mileage_threshold: int | None = None
    apply_bls_insurance_cpi: bool = True


class Employee(BaseModel):
    """Covered or candidate employee participant."""

    employee_id: str
    name: str
    residence: Locality
    driving_territory: Locality
    hire_date: date
    termination_date: date | None = None
    is_control_employee: bool = False
    is_management: bool = False
    projected_annual_business_miles: int = 15000
    projected_total_annual_miles: int = 20000
    department: str = ""
    cost_center: str = ""
    program_id: str = "MAIN"


class VehicleDeclaration(BaseModel):
    """Employee initial or annual written vehicle declaration per Rev. Proc. 2019-46 §6.06."""

    employee_id: str
    declaration_type: Literal["initial", "annual"]
    submitted_date: date
    coverage_start_date: date
    make: str
    model: str
    model_year: int
    vin: str = ""
    purchase_or_cap_cost: Decimal
    ownership_type: Literal["owned", "leased"] = "owned"
    cost_as_new: Decimal | None = None
    first_allowance_year: int | None = None
    first_year_standard_auto_cost: Decimal | None = None
    insurance_limits_verified: bool
    insurance_limits_str: str = "100/300/50"
    policy_expiration_date: date | None = None
    odometer_reading: int
    no_prohibited_depreciation_attested: bool
    attestation_text: str = ""
    signer_name: str = ""
    annualized_insurance_premium: Decimal | None = None


class MileageTrip(BaseModel):
    """Contemporaneous business mileage trip record per IRC §274(d)."""

    trip_id: str
    employee_id: str
    trip_date: date
    submitted_date: date
    origin: str
    destination: str
    business_purpose: str
    miles: Decimal
    classification: Literal["business", "personal", "commute", "unknown"] = "business"


class RateBreakdown(BaseModel):
    """Component breakdown of localized FAVR fixed and variable costs."""

    standard_auto_cost: Decimal
    local_standard_auto_cost: Decimal | None = None
    local_standard_auto_ceiling: Decimal | None = None
    residual_pct: Decimal
    residual_source: str
    annual_depreciation: Decimal
    annual_sales_tax: Decimal
    annual_registration_and_property_tax: Decimal
    annual_insurance: Decimal
    insurance_granularity: str
    insurance_uncertainty_pct: Decimal
    insurance_serff_citations: list[str] = Field(default_factory=list)
    dmv_citation: str
    total_annual_fixed_cost: Decimal
    raw_business_use_pct: Decimal
    effective_business_use_pct: Decimal
    business_use_capped: bool
    annual_fixed_payment: Decimal
    monthly_fixed_payment: Decimal
    prorated_annual_fixed_payment: Decimal
    fuel_price_used: Decimal
    fuel_unit: str
    fuel_per_mile: Decimal
    maintenance_tires_per_mile: Decimal
    variable_rate_per_mile: Decimal
    full_cost_per_mile_at_15k: Decimal


class DriverRate(BaseModel):
    """Calculated localized FAVR rates for one driver."""

    employee_id: str
    employee_name: str
    residence: Locality
    driving_territory: Locality
    covered_days: int
    days_in_year: int
    proration_factor: Decimal
    breakdown: RateBreakdown


class ComplianceViolation(BaseModel):
    """Single statutory compliance finding linked to an exact IRS/state citation."""

    rule_id: str
    severity: Literal["ERROR", "WARNING"]
    scope: Literal["plan", "employee"]
    employee_id: str | None = None
    citation: str
    message: str


class ComplianceReport(BaseModel):
    """Full IRS Rev. Proc. 2019-46 §6 plan and participant compliance verdict."""

    tax_year: int
    plan_compliant: bool
    initial_covered_count: int
    qualifying_covered_count: int
    min_simultaneous_qualifying: int
    management_count: int
    disqualified_employee_ids: list[str]
    employee_status: dict[str, bool]
    violations: list[ComplianceViolation]


class TripAuditIssue(BaseModel):
    """Single IRC §274(d) / Treas. Reg. §1.62-2 trip-level audit finding."""

    trip_id: str
    employee_id: str
    severity: Literal["ERROR", "WARNING"]
    rule_id: str
    citation: str
    message: str


class EmployeeMileageSummary(BaseModel):
    """Per-employee substantiated vs. rejected mileage summary and pacing status."""

    employee_id: str
    total_submitted_trips: int
    valid_trip_count: int
    rejected_trip_count: int
    substantiated_business_miles: Decimal
    h1_substantiated_miles: Decimal
    h2_substantiated_miles: Decimal
    rejected_miles: Decimal
    required_min_miles: Decimal
    meets_min_mileage: bool
    pacing_alert: bool
    odometer_consistent: bool
    odometer_delta: int | None = None


class MileageAuditResult(BaseModel):
    """Aggregate IRC §274(d) audit output across all uploaded trips."""

    valid_trips: list[MileageTrip]
    rejected_trips: list[MileageTrip]
    issues: list[TripAuditIssue]
    by_employee: dict[str, EmployeeMileageSummary]


class PeriodReconciliation(BaseModel):
    """Annual payroll taxability reconciliation for one driver."""

    employee_id: str
    employee_name: str
    compliant: bool
    substantiated_miles: Decimal
    fixed_paid: Decimal
    variable_paid: Decimal
    high_mileage_paid: Decimal
    total_favr_paid: Decimal
    irs_standard_mileage_cap: Decimal
    tax_free_reimbursement: Decimal
    taxable_high_mileage_wages: Decimal
    taxable_noncompliant_excess: Decimal
    total_taxable_wages: Decimal
    employer_fica_tax: Decimal


class ShortfallScenario(BaseModel):
    """Single deterministic expense shock scenario for a strict-indemnification employee."""

    scenario_name: str
    description: str
    actual_annual_cost: Decimal
    favr_annual_payout: Decimal
    shortfall: Decimal
    statutory_interest: Decimal
    paga_exposure: Decimal
    total_legal_exposure: Decimal


class EmployeeIndemnificationRisk(BaseModel):
    """CA Labor Code §2802 / strict-state exposure summary for one employee."""

    employee_id: str
    employee_name: str
    state: str
    statute: str
    baseline_favr_payout: Decimal
    baseline_full_cost_estimate: Decimal
    scenarios: list[ShortfallScenario]
    mc_p50_shortfall: Decimal
    mc_p95_shortfall: Decimal
    mc_p99_shortfall: Decimal
    recommended_true_up_reserve: Decimal
    worst_case_legal_exposure: Decimal


class StateIndemnificationReport(BaseModel):
    """Fleet-wide strict-state indemnification red-team report."""

    strict_state_employee_count: int
    total_recommended_true_up_reserve: Decimal
    total_worst_case_legal_exposure: Decimal
    employees: list[EmployeeIndemnificationRisk]
    escape_hatch_policy_clause: str


class ProgramAlternative(BaseModel):
    """Annual employer/employee cost summary for one reimbursement structure."""

    name: str
    annual_reimbursement_paid: Decimal
    annual_saas_fee: Decimal
    annual_employer_fica: Decimal
    annual_true_up_reserve: Decimal
    total_employer_cost: Decimal
    estimated_employee_tax_drag: Decimal
    net_employee_benefit: Decimal
    notes: str


class ProgramComparisonReport(BaseModel):
    """Four-way CFO comparison across reimbursement structures."""

    employee_count: int
    total_projected_business_miles: int
    alternatives: list[ProgramAlternative]
    per_driver_rows: list[dict[str, str]]
    savings_vs_flat_allowance: Decimal
    savings_vs_commercial_saas: Decimal
    savings_vs_irs_cpm: Decimal


class AuditPackResult(BaseModel):
    """Result returned by generating a forensic audit pack."""

    output_dir: str
    snapshot_id: str
    snapshot_manifest_sha256: str
    files: dict[str, str]
    elapsed_seconds: float
