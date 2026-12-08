"""Multi-state OpenRatebook DOI & SERFF CSV/PDF adapters across all 50 US states + DC."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import pymupdf

from ..data_loader import sha256_file
from ..models import q_cent
from ..paths import resolve_snapshot_dir
from ..zip_geo import UsZipGeoIndex
from .serff_compiler import parse_cdi_survey_csv
from .store import OpenRatebookStore


MAJOR_COUNTY_FIPS_BY_STATE: dict[str, dict[str, str]] = {
    "FL": {
        "MIAMI-DADE": "12086",
        "MIAMIDADE": "12086",
        "BROWARD": "12011",
        "PALM BEACH": "12099",
        "HILLSBOROUGH": "12057",
        "ORANGE": "12095",
        "DUVAL": "12031",
    },
    "TX": {
        "HARRIS": "48201",
        "DALLAS": "48113",
        "TARRANT": "48439",
        "BEXAR": "48029",
        "TRAVIS": "48453",
        "COLLIN": "48085",
    },
    "NY": {
        "NEW YORK": "36061",
        "MANHATTAN": "36061",
        "KINGS": "36047",
        "BROOKLYN": "36047",
        "QUEENS": "36081",
        "BRONX": "36005",
        "RICHMOND": "36085",
        "STATEN ISLAND": "36085",
        "SUFFOLK": "36103",
        "NASSAU": "36059",
        "WESTCHESTER": "36119",
        "ERIE": "36029",
    },
    "IL": {
        "COOK": "17031",
        "DUPAGE": "17043",
        "LAKE": "17097",
        "WILL": "17197",
        "KANE": "17089",
    },
}


def _norm_county_name(raw: str) -> str:
    head = raw.split(",")[0].strip().upper()
    head = re.sub(r"\b(COUNTY|PARISH|BOROUGH)\b", "", head).strip()
    return re.sub(r"\s+", " ", head)


def _lookup_county_fips(state: str, county_raw: str) -> str:
    st = state.strip().upper()
    cleaned = re.sub(r"\D", "", county_raw)
    if len(cleaned) == 5 and cleaned.isdigit():
        return cleaned
    norm_name = _norm_county_name(county_raw)
    if not norm_name:
        return ""
    if st in MAJOR_COUNTY_FIPS_BY_STATE and norm_name in MAJOR_COUNTY_FIPS_BY_STATE[st]:
        return MAJOR_COUNTY_FIPS_BY_STATE[st][norm_name]
    try:
        overrides_path = resolve_snapshot_dir() / "county_sales_tax_overrides.json"
        if overrides_path.exists():
            counties = json.loads(overrides_path.read_text(encoding="utf-8")).get("counties", {})
            for fips, meta in counties.items():
                label = str(meta.get("county", ""))
                st_suffix = label.split(",")[-1].strip().upper() if "," in label else ""
                if (not st or not st_suffix or st_suffix == st) and _norm_county_name(label) == norm_name:
                    return str(fips).zfill(5)
    except Exception:
        pass
    return ""


def _expand_zips_from_geography(
    *,
    state: str,
    zip_geo: UsZipGeoIndex | None,
    county_fips: str,
    county_name: str,
    cbsa_code: str,
) -> list[str]:
    if zip_geo is None:
        return []
    st = state.strip().upper()
    target_fips = _lookup_county_fips(st, county_fips or county_name)
    target_cbsa = re.sub(r"\D", "", cbsa_code).zfill(5) if cbsa_code.strip() else ""
    if not target_fips and not target_cbsa:
        return []
    matched = [
        rec.zip_code
        for rec in zip_geo.records.values()
        if (not st or rec.state == st)
        and ((target_fips and rec.county_fips == target_fips) or (target_cbsa and rec.cbsa_code == target_cbsa))
    ]
    return sorted(matched)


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
    state: str = "",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[dict[str, str]]:
    path = Path(csv_path)
    out: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            n = _normalize_row(raw)
            carrier = _first_val(n, ("companyname", "company", "insurer", "carrier", "groupname"))
            if not carrier:
                continue

            annual_raw = _first_val(n, ("annualpremium", "annualrate", "fullcoverageannual", "premium"))
            six_mo_raw = _first_val(n, ("sixmonthpremium", "6monthpremium", "semiannualpremium"))
            if annual_raw:
                base_annual = _parse_money(annual_raw)
            elif six_mo_raw:
                base_annual = q_cent(_parse_money(six_mo_raw) * Decimal("2"))
            else:
                continue

            zip_raw = _first_val(n, ("zipcode", "zip", "postalcode", "ratingzip"))
            zip_digits_clean = re.sub(r"\D", "", zip_raw)
            if len(zip_digits_clean) >= 5:
                target_zips = [zip_digits_clean[:5].zfill(5)]
            else:
                target_zips = _expand_zips_from_geography(
                    state=state or _first_val(n, ("state",)),
                    zip_geo=zip_geo,
                    county_fips=_first_val(n, ("countyfips", "fips")),
                    county_name=_first_val(n, ("county", "countyname", "borough")),
                    cbsa_code=_first_val(n, ("cbsacode", "cbsa")),
                )
            if not target_zips:
                continue

            territory = _first_val(n, ("territorycode", "territory", "county", "countyname", "ratingregion", "region"), "DOI")
            eff = _first_val(n, ("effectivedate", "rateeffectivedate", "surveydate"), default_effective_date)
            weight = _first_val(n, ("marketshareweight", "marketshare", "weight"), "0.15")
            vclass = _first_val(n, ("vehicleclass", "class"))
            citation = default_citation
            if allow_serff_column:
                serff = _first_val(n, ("serfftrackingnumber", "serffid", "trackingnumber"))
                if serff:
                    citation = serff

            for zc in target_zips:
                out.extend(
                    _expand_class_rows(
                        carrier=carrier,
                        zip_code=zc,
                        base_annual=base_annual,
                        territory=territory,
                        effective_date=eff,
                        weight=weight,
                        citation=citation,
                        vehicle_class=vclass,
                    )
                )
    return out


def parse_tx_helpinsure_csv(
    csv_path: Path | str,
    *,
    state: str = "TX",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[dict[str, str]]:
    """Parse Texas Department of Insurance (TDI) HelpInsure auto rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="TX-TDI-HELPINSURE", state=state, zip_geo=zip_geo)


def parse_fl_choices_csv(
    csv_path: Path | str,
    *,
    state: str = "FL",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[dict[str, str]]:
    """Parse Florida Office of Insurance Regulation (OIR) CHOICES rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="FL-OIR-CHOICES", state=state, zip_geo=zip_geo)


def parse_ny_dfs_csv(
    csv_path: Path | str,
    *,
    state: str = "NY",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[dict[str, str]]:
    """Parse New York Department of Financial Services (DFS) auto rating territory CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="NY-DFS-GUIDE", state=state, zip_geo=zip_geo)


def parse_il_doi_csv(
    csv_path: Path | str,
    *,
    state: str = "IL",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[dict[str, str]]:
    """Parse Illinois Department of Insurance / SERFF rate comparison CSV."""
    return _parse_generic_doi_csv(csv_path, default_citation="IL-DOI-SERFF", state=state, zip_geo=zip_geo)


def _parse_ca_cdi_wrapped(csv_path: Path | str) -> list[dict[str, str]]:
    rows = parse_cdi_survey_csv(csv_path)
    for r in rows:
        r.setdefault("serff_tracking_number", "DOI-SURVEY-CA")
    return rows


def _make_doi_csv_parser(default_citation: str, state: str = "") -> Callable[..., list[dict[str, str]]]:
    def _parser(
        csv_path: Path | str,
        *,
        state: str = state,
        zip_geo: UsZipGeoIndex | None = None,
    ) -> list[dict[str, str]]:
        return _parse_generic_doi_csv(
            csv_path,
            default_citation=default_citation,
            allow_serff_column=True,
            state=state,
            zip_geo=zip_geo,
        )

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
    zip_geo: UsZipGeoIndex | None = None,
) -> dict[str, Any]:
    """Parse a State DOI / SERFF CSV for any US state + DC (including county/CBSA rows) into SQLite."""
    meta = get_state_doi_adapter(state)
    src = Path(csv_path)
    if meta.state == "CA":
        rows = meta.parser(src)
    else:
        geo = zip_geo or UsZipGeoIndex.from_snapshot_dir(resolve_snapshot_dir())
        rows = meta.parser(src, state=meta.state, zip_geo=geo)  # type: ignore[call-arg]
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
