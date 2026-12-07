"""Multi-state OpenRatebook DOI & SERFF CSV adapters (TX, FL, NY, IL, CA)."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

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


def _parse_generic_doi_csv(
    csv_path: Path | str,
    *,
    default_citation: str,
    default_effective_date: str = "2026-01-01",
    allow_serff_column: bool = False,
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

            if vclass:
                out.append(
                    {
                        "carrier": carrier,
                        "zip_code": zip_digits,
                        "vehicle_class": vclass,
                        "territory_code": territory,
                        "annual_premium": str(base_annual),
                        "effective_date": eff,
                        "market_share_weight": weight,
                        "serff_tracking_number": citation,
                    }
                )
            else:
                for cls_name, rel in VEHICLE_CLASS_RELATIVITIES.items():
                    out.append(
                        {
                            "carrier": carrier,
                            "zip_code": zip_digits,
                            "vehicle_class": cls_name,
                            "territory_code": territory,
                            "annual_premium": str(q_cent(base_annual * rel)),
                            "effective_date": eff,
                            "market_share_weight": weight,
                            "serff_tracking_number": citation,
                        }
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
    return _parse_generic_doi_csv(csv_path, default_citation="IL-DOI-SERFF", allow_serff_column=True)


def _parse_ca_cdi_wrapped(csv_path: Path | str) -> list[dict[str, str]]:
    rows = parse_cdi_survey_csv(csv_path)
    for r in rows:
        r.setdefault("serff_tracking_number", "DOI-SURVEY-CA")
    return rows


STATE_DOI_ADAPTERS: dict[str, StateDoiAdapterMeta] = {
    "CA": StateDoiAdapterMeta(
        state="CA",
        agency="California Department of Insurance (CDI)",
        portal_url="https://interactive.web.insurance.ca.gov/apex_extprd/f?p=111:10",
        default_citation="DOI-SURVEY-CA",
        parser=_parse_ca_cdi_wrapped,
    ),
    "TX": StateDoiAdapterMeta(
        state="TX",
        agency="Texas Department of Insurance (TDI HelpInsure)",
        portal_url="https://www.helpinsure.com/auto.html",
        default_citation="TX-TDI-HELPINSURE",
        parser=parse_tx_helpinsure_csv,
    ),
    "FL": StateDoiAdapterMeta(
        state="FL",
        agency="Florida Office of Insurance Regulation (OIR CHOICES)",
        portal_url="https://floir.com/property-casualty/auto-insurance-rate-comparisons",
        default_citation="FL-OIR-CHOICES",
        parser=parse_fl_choices_csv,
    ),
    "NY": StateDoiAdapterMeta(
        state="NY",
        agency="New York Department of Financial Services (DFS)",
        portal_url="https://www.dfs.ny.gov/consumers/auto_insurance",
        default_citation="NY-DFS-GUIDE",
        parser=parse_ny_dfs_csv,
    ),
    "IL": StateDoiAdapterMeta(
        state="IL",
        agency="Illinois Department of Insurance (IDOI)",
        portal_url="https://idoi.illinois.gov/",
        default_citation="IL-DOI-SERFF",
        parser=parse_il_doi_csv,
    ),
}


def ingest_state_doi_csv(
    state: str,
    csv_path: Path | str,
    db_path: Path | str,
    data_origin: str = "state_doi_survey",
) -> dict[str, Any]:
    """Parse a State DOI / SERFF CSV for CA/TX/FL/NY/IL and persist into OpenRatebook SQLite."""
    st = state.strip().upper()
    if st not in STATE_DOI_ADAPTERS:
        supported = ", ".join(sorted(STATE_DOI_ADAPTERS))
        raise ValueError(f"Unsupported state '{state}' for DOI adapter. Supported: {supported}")
    meta = STATE_DOI_ADAPTERS[st]
    src = Path(csv_path)
    rows = meta.parser(src)
    for r in rows:
        r["source_type"] = data_origin
        r.setdefault("serff_tracking_number", meta.default_citation)

    digest = sha256_file(src)
    store = OpenRatebookStore(db_path)
    inserted = store.upsert_cdi_survey_rows(rows, state=st, source_sha256=digest)
    return {
        "state": st,
        "agency": meta.agency,
        "portal_url": meta.portal_url,
        "data_origin": data_origin,
        "source_sha256": digest,
        "rows_inserted": inserted,
        "unique_zips": len({r["zip_code"] for r in rows}),
        "carriers": sorted({r["carrier"] for r in rows}),
    }
