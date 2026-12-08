"""Multi-state OpenRatebook DOI & SERFF CSV/PDF adapters across all 50 US states + DC."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import pymupdf

from ..data_loader import sha256_file
from ..models import q_cent
from .serff_compiler import parse_cdi_survey_csv
from .store import OpenRatebookStore


VEHICLE_CLASS_RELATIVITIES: dict[str, Decimal] = {
    "small_sedan": Decimal("0.92"),
    "medium_sedan": Decimal("0.98"),
    "compact_suv": Decimal("1.00"),
    "midsize_suv": Decimal("1.06"),
    "pickup": Decimal("1.08"),
    "ev": Decimal("1.15"),
}

VALID_US_STATES: frozenset[str] = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
        "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
        "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
        "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
        "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
        "WY",
    }
)


@dataclass(frozen=True)
class StateDoiAdapterMeta:
    """Provenance and portal metadata for a supported State DOI / rate survey schema."""

    state: str
    agency: str
    portal_url: str
    default_citation: str
    parser: Callable[[Path | str], list[dict[str, str]]]


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.strip().lower())


def _normalize_row(raw: dict[str, str]) -> dict[str, str]:
    return {_norm_key(k): (v or "").strip() for k, v in raw.items() if k is not None}


def _first_val(norm: dict[str, str], keys: tuple[str, ...], default: str = "") -> str:
    for k in keys:
        if k in norm and norm[k]:
            return norm[k]
    return default


def _parse_money(raw: str) -> Decimal:
    cleaned = raw.replace("$", "").replace(",", "").strip()
    return q_cent(Decimal(cleaned))


def _expand_class_rows(
    *,
    carrier: str,
    zip_code: str,
    base_annual: Decimal,
    territory: str,
    effective_date: str,
    weight: str,
    citation: str,
    vehicle_class: str = "",
) -> list[dict[str, str]]:
    """Expand a carrier ZIP base rate across FAVR vehicle classes or emit a single explicit class."""
    if vehicle_class:
        return [
            {
                "carrier": carrier,
                "zip_code": zip_code,
                "vehicle_class": vehicle_class,
                "territory_code": territory,
                "annual_premium": str(base_annual),
                "effective_date": effective_date,
                "market_share_weight": weight,
                "serff_tracking_number": citation,
            }
        ]
    return [
        {
            "carrier": carrier,
            "zip_code": zip_code,
            "vehicle_class": cls_name,
            "territory_code": territory,
            "annual_premium": str(q_cent(base_annual * rel)),
            "effective_date": effective_date,
            "market_share_weight": weight,
            "serff_tracking_number": citation,
        }
        for cls_name, rel in VEHICLE_CLASS_RELATIVITIES.items()
    ]


def _parse_generic_doi_csv(
    csv_path: Path | str,
    *,
    default_citation: str,
    default_effective_date: str = "2026-01-01",
    allow_serff_column: bool = True,
) -> list[dict[str, str]]:
    path = Path(csv_path)
    out: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            n = _normalize_row(raw)
            carrier = _first_val(n, ("companyname", "company", "insurer", "carrier", "groupname"))
            zip_raw = _first_val(n, ("zipcode", "zip", "postalcode", "ratingzip"))
            zip_digits = re.sub(r"\D", "", zip_raw)[:5].zfill(5)
            if not carrier or len(zip_digits) != 5 or not zip_digits.isdigit():
                continue

            annual_raw = _first_val(n, ("annualpremium", "annualrate", "fullcoverageannual", "premium"))
            six_mo_raw = _first_val(n, ("sixmonthpremium", "6monthpremium", "semiannualpremium"))
            if annual_raw:
                base_annual = _parse_money(annual_raw)
            elif six_mo_raw:
                base_annual = q_cent(_parse_money(six_mo_raw) * Decimal("2"))
            else:
                continue

            territory = _first_val(n, ("territorycode", "territory", "county", "ratingregion", "region"), "DOI")
            eff = _first_val(n, ("effectivedate", "rateeffectivedate", "surveydate"), default_effective_date)
            weight = _first_val(n, ("marketshareweight", "marketshare", "weight"), "0.15")
            vclass = _first_val(n, ("vehicleclass", "class"))
            citation = default_citation
            if allow_serff_column:
                serff = _first_val(n, ("serfftrackingnumber", "serffid", "trackingnumber"))
                if serff:
                    citation = serff

            out.extend(
                _expand_class_rows(
                    carrier=carrier,
                    zip_code=zip_digits,
                    base_annual=base_annual,
                    territory=territory,
                    effective_date=eff,
                    weight=weight,
                    citation=citation,
                    vehicle_class=vclass,
                )
            )
    return out


def parse_tx_helpinsure_csv(csv_path: Path | str) -> list[dict[str, str]]:
    """Parse Texas Department of Insurance (TDI) HelpInsure auto rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="TX-TDI-HELPINSURE")


def parse_fl_choices_csv(csv_path: Path | str) -> list[dict[str, str]]:
    """Parse Florida Office of Insurance Regulation (OIR) CHOICES rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="FL-OIR-CHOICES")


def parse_ny_dfs_csv(csv_path: Path | str) -> list[dict[str, str]]:
    """Parse New York Department of Financial Services (DFS) auto rating territory CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="NY-DFS-GUIDE")


def parse_il_doi_csv(csv_path: Path | str) -> list[dict[str, str]]:
    """Parse Illinois Department of Insurance / SERFF rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="IL-DOI-SERFF")


def _parse_ca_cdi_wrapped(csv_path: Path | str) -> list[dict[str, str]]:
    rows = parse_cdi_survey_csv(csv_path)
    for r in rows:
        r.setdefault("serff_tracking_number", "DOI-SURVEY-CA")
    return rows


def _make_doi_csv_parser(default_citation: str) -> Callable[[Path | str], list[dict[str, str]]]:
    def _parser(csv_path: Path | str) -> list[dict[str, str]]:
        return _parse_generic_doi_csv(csv_path, default_citation=default_citation, allow_serff_column=True)

    return _parser


def _adp(state: str, agency: str, url: str, citation: str, parser: Callable[[Path | str], list[dict[str, str]]] | None = None) -> tuple[str, StateDoiAdapterMeta]:
    return (
        state,
        StateDoiAdapterMeta(
            state=state,
            agency=agency,
            portal_url=url,
            default_citation=citation,
            parser=parser or _make_doi_csv_parser(citation),
        ),
    )


STATE_DOI_ADAPTERS: dict[str, StateDoiAdapterMeta] = dict(
    [
        _adp("CA", "California Department of Insurance (CDI)", "https://interactive.web.insurance.ca.gov/apex_extprd/f?p=111:10", "DOI-SURVEY-CA", _parse_ca_cdi_wrapped),
        _adp("TX", "Texas Department of Insurance (TDI HelpInsure)", "https://www.helpinsure.com/auto.html", "TX-TDI-HELPINSURE", parse_tx_helpinsure_csv),
        _adp("FL", "Florida Office of Insurance Regulation (OIR CHOICES)", "https://floir.com/property-casualty/auto-insurance-rate-comparisons", "FL-OIR-CHOICES", parse_fl_choices_csv),
        _adp("NY", "New York Department of Financial Services (DFS)", "https://www.dfs.ny.gov/consumers/auto_insurance", "NY-DFS-GUIDE", parse_ny_dfs_csv),
        _adp("IL", "Illinois Department of Insurance (IDOI)", "https://idoi.illinois.gov/", "IL-DOI-SERFF", parse_il_doi_csv),
        _adp("NJ", "New Jersey Dept. of Banking & Insurance (DOBI)", "https://www.nj.gov/dobi/division_consumers/insurance/auto.html", "NJ-DOBI-GUIDE"),
        _adp("PA", "Pennsylvania Insurance Department (PID)", "https://www.pa.gov/agencies/insurance.html", "PA-PID-SERFF"),
        _adp("OH", "Ohio Department of Insurance (ODI)", "https://insurance.ohio.gov/", "OH-ODI-SERFF"),
        _adp("GA", "Georgia Office of Commissioner of Insurance (OCI)", "https://oci.georgia.gov/", "GA-OCI-SERFF"),
        _adp("NC", "North Carolina Dept. of Insurance / NCRB", "https://www.ncdoi.gov/", "NC-DOI-RATEBUREAU"),
        _adp("MI", "Michigan Dept. of Insurance & Financial Services (DIFS)", "https://www.michigan.gov/difs", "MI-DIFS-SERFF"),
        _adp("VA", "Virginia SCC Bureau of Insurance", "https://www.scc.virginia.gov/pages/Auto-Insurance", "VA-SCC-GUIDE"),
        _adp("WA", "Washington Office of the Insurance Commissioner (OIC)", "https://www.insurance.wa.gov/", "WA-OIC-SERFF"),
        _adp("AZ", "Arizona Dept. of Insurance & Financial Institutions (DIFI)", "https://difi.az.gov/", "AZ-DIFI-SERFF"),
        _adp("MA", "Massachusetts Division of Insurance (DOI)", "https://www.mass.gov/orgs/division-of-insurance", "MA-DOI-SERFF"),
        _adp("CO", "Colorado Division of Insurance (DORA)", "https://doi.colorado.gov/", "CO-DORA-SERFF"),
        _adp("MD", "Maryland Insurance Administration (MIA)", "https://insurance.maryland.gov/", "MD-MIA-GUIDE"),
        _adp("DC", "DC Dept. of Insurance, Securities & Banking (DISB)", "https://disb.dc.gov/", "DC-DISB-GUIDE"),
        _adp("TN", "Tennessee Dept. of Commerce & Insurance (TDCI)", "https://www.tn.gov/commerce/insurance-division.html", "TN-TDCI-SERFF"),
        _adp("IN", "Indiana Department of Insurance (IDOI)", "https://www.in.gov/idoi/", "IN-IDOI-SERFF"),
        _adp("MO", "Missouri Dept. of Commerce & Insurance (DCI)", "https://insurance.mo.gov/", "MO-DCI-SERFF"),
    ]
)


def get_state_doi_adapter(state: str) -> StateDoiAdapterMeta:
    """Return explicit DOI adapter for mapped states, or SERFF filing adapter for all 50 US states + DC."""
    st = state.strip().upper()
    if st in STATE_DOI_ADAPTERS:
        return STATE_DOI_ADAPTERS[st]
    if st not in VALID_US_STATES:
        raise ValueError(f"Unsupported jurisdiction '{state}'. Expected a valid 2-letter US state or DC code.")
    citation = f"SERFF-FILING-{st}"
    return StateDoiAdapterMeta(
        state=st,
        agency=f"{st} State DOI / SERFF Public Access",
        portal_url=f"https://filingaccess.serff.com/sfa/home/{st}",
        default_citation=citation,
        parser=_make_doi_csv_parser(citation),
    )


def list_supported_state_adapters() -> list[dict[str, str]]:
    """Return sorted metadata for all explicit State DOI adapters."""
    return [
        {
            "state": meta.state,
            "agency": meta.agency,
            "portal_url": meta.portal_url,
            "default_citation": meta.default_citation,
        }
        for meta in (STATE_DOI_ADAPTERS[k] for k in sorted(STATE_DOI_ADAPTERS))
    ]


_PDF_ROW_RE = re.compile(
    r"^(?P<carrier>[A-Za-z0-9&.,'\- /]+?)\s+"
    r"(?P<zip>\d{5})\s+"
    r"(?:(?P<territory>[A-Za-z0-9_\-]+)\s+)?"
    r"\$?(?P<premium>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?)"
    r"(?:\s+(?P<serff>[A-Z]{2,6}-\d{5,}|[A-Z]{2}-[A-Z0-9\-]{4,}))?$"
)


def parse_state_doi_pdf_table(
    pdf_path: Path | str,
    *,
    state: str,
    default_citation: str,
    default_effective_date: str = "2026-01-01",
) -> list[dict[str, str]]:
    """Extract tabular State DOI rate comparison PDF rows (Carrier, ZIP, [Territory], Annual $Premium, [SERFF])."""
    doc = pymupdf.open(str(Path(pdf_path)))
    try:
        text = "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()

    rows: list[dict[str, str]] = []
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        m = _PDF_ROW_RE.match(line)
        if not m:
            continue
        carrier = m.group("carrier").strip(" -|")
        zip_digits = m.group("zip")
        territory = (m.group("territory") or f"{state.upper()}-DOI").strip()
        prem = _parse_money(m.group("premium"))
        citation = (m.group("serff") or default_citation).strip()
        rows.extend(
            _expand_class_rows(
                carrier=carrier,
                zip_code=zip_digits,
                base_annual=prem,
                territory=territory,
                effective_date=default_effective_date,
                weight="0.15",
                citation=citation,
            )
        )
    return rows


def _persist_doi_rows(
    *,
    meta: StateDoiAdapterMeta,
    rows: list[dict[str, str]],
    src: Path,
    db_path: Path | str,
    data_origin: str,
) -> dict[str, Any]:
    for r in rows:
        r["source_type"] = data_origin
        r.setdefault("serff_tracking_number", meta.default_citation)

    digest = sha256_file(src)
    store = OpenRatebookStore(db_path)
    inserted = store.upsert_cdi_survey_rows(rows, state=meta.state, source_sha256=digest)
    return {
        "state": meta.state,
        "agency": meta.agency,
        "portal_url": meta.portal_url,
        "data_origin": data_origin,
        "source_sha256": digest,
        "rows_inserted": inserted,
        "unique_zips": len({r["zip_code"] for r in rows}),
        "carriers": sorted({r["carrier"] for r in rows}),
    }


def ingest_state_doi_csv(
    state: str,
    csv_path: Path | str,
    db_path: Path | str,
    data_origin: str = "state_doi_survey",
) -> dict[str, Any]:
    """Parse a State DOI / SERFF CSV for any US state + DC and persist into OpenRatebook SQLite."""
    meta = get_state_doi_adapter(state)
    src = Path(csv_path)
    rows = meta.parser(src)
    return _persist_doi_rows(meta=meta, rows=rows, src=src, db_path=db_path, data_origin=data_origin)


def ingest_state_doi_pdf(
    state: str,
    pdf_path: Path | str,
    db_path: Path | str,
    data_origin: str = "state_doi_survey",
) -> dict[str, Any]:
    """Parse a tabular State DOI / SERFF rate comparison PDF and persist into OpenRatebook SQLite."""
    meta = get_state_doi_adapter(state)
    src = Path(pdf_path)
    rows = parse_state_doi_pdf_table(src, state=meta.state, default_citation=meta.default_citation)
    if not rows:
        raise ValueError(f"No tabular ZIP rate rows extracted from PDF: {src}")
    return _persist_doi_rows(meta=meta, rows=rows, src=src, db_path=db_path, data_origin=data_origin)
