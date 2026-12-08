"""Top-10 fleet state SERFF acquisition playbooks, multi-state ratebook builder, and coverage status."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..db import open_sqlite_connection
from .ca_serff_parsers import build_real_ca_openratebook_db
from .multistate import VALID_US_STATES, get_state_doi_adapter
from .state_pipeline import compile_state_serff_directory
from .store import OpenRatebookStore


@dataclass(frozen=True)
class StateAcquisitionPlaybook:
    """Acquisition guidance for pulling public SERFF auto rate manuals & DOI benchmarks."""

    state: str
    agency: str
    serff_sfa_url: str
    doi_benchmark_url: str
    statutory_coverage_notes: str
    target_carrier_families: tuple[str, ...]
    search_criteria: str


STATE_ACQUISITION_PLAYBOOKS: dict[str, StateAcquisitionPlaybook] = {
    "TX": StateAcquisitionPlaybook(
        state="TX",
        agency="Texas Department of Insurance (TDI)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/TX",
        doi_benchmark_url="https://www.helpinsure.com/auto.html",
        statutory_coverage_notes="Tort state; standard 100/300/50 BI/PD + UM/UIM + Comp/Coll without mandatory No-Fault PIP.",
        target_carrier_families=("Progressive", "GEICO", "State Farm", "Allstate"),
        search_criteria="Line of Business: 19.01 Private Passenger Auto; Type: Rate/Rule; Status: Approved/Closed.",
    ),
    "FL": StateAcquisitionPlaybook(
        state="FL",
        agency="Florida Office of Insurance Regulation (FLOIR)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/FL",
        doi_benchmark_url="https://floir.com/property-casualty/auto-insurance-rate-comparisons",
        statutory_coverage_notes="No-fault PIP state ($10,000 mandatory PIP folded alongside BI/PD/Comp/Coll/UM); IRFS & CHOICES cover 67 counties.",
        target_carrier_families=("Progressive", "GEICO", "State Farm", "Allstate"),
        search_criteria="FLOIR IRFS / SERFF SFA FL; TOI 19.01 Private Passenger Auto rate/rule manuals excluding trade-secret redactions.",
    ),
    "NY": StateAcquisitionPlaybook(
        state="NY",
        agency="New York Department of Financial Services (NY DFS)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/NY",
        doi_benchmark_url="https://www.dfs.ny.gov/consumers/auto_insurance",
        statutory_coverage_notes="No-fault PIP state ($50,000 mandatory Basic PIP + SUM folded into FAVR fixed insurance); strict prior-approval rate filings.",
        target_carrier_families=("GEICO", "Progressive", "State Farm", "Allstate"),
        search_criteria="SERFF SFA NY; TOI 19.01 Private Passenger Auto Prior Approval base-rate + territorial factor exhibits.",
    ),
    "IL": StateAcquisitionPlaybook(
        state="IL",
        agency="Illinois Department of Insurance (IDOI)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/IL",
        doi_benchmark_url="https://idoi.illinois.gov/",
        statutory_coverage_notes="Tort state (employer strict-expense risk under IWPCA 820 ILCS 115/9.5); use ZIP-direct territory base x multipliers.",
        target_carrier_families=("State Farm", "Allstate", "Progressive", "GEICO"),
        search_criteria="SERFF SFA IL; TOI 19.01 Private Passenger Auto territory definitions (Chicago/Cook vs. collar counties/downstate).",
    ),
    "NJ": StateAcquisitionPlaybook(
        state="NJ",
        agency="New Jersey Dept. of Banking & Insurance (DOBI)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/NJ",
        doi_benchmark_url="https://www.nj.gov/dobi/division_consumers/insurance/auto.html",
        statutory_coverage_notes="Choice no-fault PIP ($15k-$250k PIP options); fold PIP into BI/PI component matching OpenRatebook 5-coverage schema.",
        target_carrier_families=("GEICO", "Progressive", "NJM", "Allstate"),
        search_criteria="SERFF SFA NJ; Private Passenger Auto standard policy rate manual + rating territory ZIP table.",
    ),
    "PA": StateAcquisitionPlaybook(
        state="PA",
        agency="Pennsylvania Insurance Department (PID)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/PA",
        doi_benchmark_url="https://www.pa.gov/agencies/insurance.html",
        statutory_coverage_notes="Choice first-party medical benefits + full tort option required for corporate FAVR safety parity.",
        target_carrier_families=("State Farm", "Progressive", "GEICO", "Erie"),
        search_criteria="SERFF SFA PA; TOI 19.01 Private Passenger Auto Full-Tort territory factor & base-rate exhibits.",
    ),
    "GA": StateAcquisitionPlaybook(
        state="GA",
        agency="Georgia Office of Commissioner of Insurance (OCI)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/GA",
        doi_benchmark_url="https://oci.georgia.gov/",
        statutory_coverage_notes="Tort state; standard 100/300/50 BI/PD + Comp/Coll/UM across Atlanta metro & outstate rating territories.",
        target_carrier_families=("State Farm", "Progressive", "GEICO", "Allstate"),
        search_criteria="SERFF SFA GA; TOI 19.01 Private Passenger Auto approved manual & ZIP crosswalk.",
    ),
    "OH": StateAcquisitionPlaybook(
        state="OH",
        agency="Ohio Department of Insurance (ODI)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/OH",
        doi_benchmark_url="https://insurance.ohio.gov/",
        statutory_coverage_notes="Tort state; standard 5-coverage schema across Cleveland, Columbus, Cincinnati & rural rating bands.",
        target_carrier_families=("Progressive", "State Farm", "GEICO", "Allstate"),
        search_criteria="SERFF SFA OH; TOI 19.01 Private Passenger Auto approved territory manual.",
    ),
    "NC": StateAcquisitionPlaybook(
        state="NC",
        agency="North Carolina Dept. of Insurance / NCRB",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/NC",
        doi_benchmark_url="https://www.ncdoi.gov/",
        statutory_coverage_notes="NC Rate Bureau advisory territory base rates + carrier deviations filed on SERFF; check NCRB territory crosswalk.",
        target_carrier_families=("Nationwide", "State Farm", "Progressive", "GEICO"),
        search_criteria="SERFF SFA NC / NCRB Private Passenger Auto territory rate pages & deviation filings.",
    ),
    "WA": StateAcquisitionPlaybook(
        state="WA",
        agency="Washington Office of the Insurance Commissioner (OIC)",
        serff_sfa_url="https://filingaccess.serff.com/sfa/home/WA",
        doi_benchmark_url="https://www.insurance.wa.gov/",
        statutory_coverage_notes="Tort state with optional PIP; strict employer expense reimbursement posture in Seattle/King County.",
        target_carrier_families=("Progressive", "PEMCO", "State Farm", "GEICO"),
        search_criteria="WA OIC / SERFF SFA WA; TOI 19.01 Private Passenger Auto rate/rule exhibit & ZIP territory definitions.",
    ),
}


def get_state_acquisition_playbook(state: str) -> StateAcquisitionPlaybook:
    """Return the acquisition playbook for Top-10 states or a generic SERFF SFA template for any US state."""
    st = state.strip().upper()
    if st not in VALID_US_STATES:
        raise ValueError(f"Unsupported jurisdiction '{state}'. Expected valid 2-letter US state or DC.")
    if st in STATE_ACQUISITION_PLAYBOOKS:
        return STATE_ACQUISITION_PLAYBOOKS[st]
    doi_meta = get_state_doi_adapter(st)
    return StateAcquisitionPlaybook(
        state=st,
        agency=doi_meta.agency,
        serff_sfa_url=f"https://filingaccess.serff.com/sfa/home/{st}",
        doi_benchmark_url=doi_meta.portal_url,
        statutory_coverage_notes="Standard private-passenger 100/300/50 + $250 Comp / $500 Coll rating schema (fold PIP/UM if statutory).",
        target_carrier_families=("Progressive", "GEICO", "State Farm", "Allstate"),
        search_criteria=f"SERFF SFA {st}; TOI 19.01 Private Passenger Auto approved rate/rule manual & territory ZIP table.",
    )


def scaffold_state_acquisition_dir(state: str, out_dir: Path | str) -> dict[str, Any]:
    """Create README.md, SOURCES.md checksum template, and FOIA_REQUEST.md for a target state."""
    pb = get_state_acquisition_playbook(state)
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)

    readme_path = root / "README.md"
    sources_path = root / "SOURCES.md"
    foia_path = root / "FOIA_REQUEST.md"

    readme_txt = (
        f"# {pb.state} OpenRatebook SERFF & DOI Acquisition Guide\n\n"
        f"- **Regulator:** {pb.agency}\n"
        f"- **SERFF Public Access (SFA):** {pb.serff_sfa_url}\n"
        f"- **State DOI Consumer Benchmark:** {pb.doi_benchmark_url}\n"
        f"- **Target Carrier Families (Pull >= 3):** {', '.join(pb.target_carrier_families)}\n"
        f"- **SERFF Filter:** {pb.search_criteria}\n"
        f"- **Coverage Notes:** {pb.statutory_coverage_notes}\n\n"
        "## Workflow\n"
        f"1. Save approved carrier rate manual PDFs into `{root.as_posix()}/`.\n"
        "2. Record every PDF filename, SERFF tracking ID, effective date, and SHA-256 hash in `SOURCES.md`.\n"
        f"3. Compile into OpenRatebook SQLite:\n   ```bash\n   openfavr ratebook build-state --state {pb.state} --raw-dir {root.as_posix()} --db build/openratebook_multistate.sqlite\n   ```\n"
        f"4. Optionally ingest county/ZIP State DOI survey CSV/PDF rows:\n   ```bash\n   openfavr ratebook ingest-state-csv --state {pb.state} --csv <doi_survey.csv> --db build/openratebook_multistate.sqlite\n   ```\n"
    )
    sources_txt = (
        f"# {pb.state} Private Passenger Auto Filing Sources\n\n"
        "Record exact SHA-256 checksums (`sha256sum <file>.pdf`) for every filing placed in this folder.\n\n"
        "| Carrier | SERFF Tracking Number | Effective Date | File |\n"
        "| --- | --- | --- | --- |\n"
        f"| Example Carrier | {pb.state}-SERFF-PENDING | 2026-01-01 | carrier-manual.pdf |\n\n"
        "## SHA-256 checksums\n\n"
        "```text\n"
        "# <64-hex-sha256>  carrier-manual.pdf\n"
        "```\n"
    )
    foia_txt = (
        f"# Public Records / Actuarial Rate Manual Request — {pb.agency} ({pb.state})\n\n"
        "Subject: Public Records Request — Approved Private Passenger Automobile Rating Manuals & Consumer Survey Data\n\n"
        f"Dear Public Information Officer ({pb.agency}),\n\n"
        "Pursuant to applicable state open-records law, please provide electronic copies (PDF/CSV/XLSX) of:\n"
        f"1. Approved private passenger automobile rate/rule manuals, base rate pages, and ZIP-to-territory assignment exhibits "
        f"for the top market-share carriers ({', '.join(pb.target_carrier_families)}) active in {pb.state}.\n"
        f"2. Any machine-readable ZIP- or county-level auto insurance rate comparison survey tables published under {pb.doi_benchmark_url}.\n\n"
        "Please provide the records electronically if available. Thank you.\n"
    )

    readme_path.write_bytes(readme_txt.encode("utf-8"))
    sources_path.write_bytes(sources_txt.encode("utf-8"))
    foia_path.write_bytes(foia_txt.encode("utf-8"))

    return {
        "state": pb.state,
        "output_dir": str(root.resolve()),
        "files_created": [readme_path.name, sources_path.name, foia_path.name],
        "serff_sfa_url": pb.serff_sfa_url,
        "doi_benchmark_url": pb.doi_benchmark_url,
    }


def build_multistate_ratebook(raw_root: Path | str, db_path: Path | str) -> dict[str, Any]:
    """Compile all per-state raw filing folders under raw_root/<ST> into one shared SQLite DB atomically per state."""
    root = Path(raw_root)
    if not root.exists():
        raise FileNotFoundError(f"Raw filings root directory not found: {root}")

    compiled_states: list[str] = []
    skipped_states: list[str] = []
    errors_by_state: dict[str, str] = {}
    results_by_state: dict[str, Any] = {}

    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        st = child.name.strip().upper()
        if st not in VALID_US_STATES:
            continue
        pdfs = sorted(child.rglob("*.pdf"))
        if not pdfs:
            skipped_states.append(st)
            continue
        try:
            if st == "CA" and (child / "manuals" / "auto-club-IACA-134127792-pp70-164.pdf").exists():
                results_by_state[st] = build_real_ca_openratebook_db(raw_ca_dir=child, output_db_path=db_path)
            else:
                bench = child / "survey.csv"
                results_by_state[st] = compile_state_serff_directory(
                    state=st,
                    raw_dir=child,
                    db_path=db_path,
                    verify_sources_md=(child / "SOURCES.md").exists(),
                    benchmark_csv=bench if bench.exists() else None,
                )
            compiled_states.append(st)
        except Exception as exc:
            errors_by_state[st] = str(exc)

    status = summarize_ratebook_status(db_path) if Path(db_path).exists() else {"states": {}, "total_states": 0}
    return {
        "raw_root": str(root.resolve()),
        "db_path": str(Path(db_path).resolve()),
        "compiled_states": compiled_states,
        "skipped_states": skipped_states,
        "errors_by_state": errors_by_state,
        "results_by_state": results_by_state,
        "ratebook_status": status,
    }


def summarize_ratebook_status(db_path: Path | str) -> dict[str, Any]:
    """Return per-state OpenRatebook coverage summary (filings, carriers, unique ZIPs, source types, dates)."""
    target = Path(db_path)
    if not target.exists():
        raise FileNotFoundError(f"OpenRatebook database not found: {target}")

    # Ensure schema exists cleanly before querying
    OpenRatebookStore(target)
    conn = open_sqlite_connection(target)
    try:
        filing_rows = conn.execute(
            """
            SELECT state, COUNT(*) AS filing_count,
                   COUNT(DISTINCT carrier) AS carrier_count,
                   MAX(effective_date) AS latest_effective_date
            FROM filings
            GROUP BY state
            ORDER BY state ASC
            """
        ).fetchall()
        src_rows = conn.execute(
            """
            SELECT state, source_type, COUNT(*) AS cnt
            FROM filings
            GROUP BY state, source_type
            """
        ).fetchall()
        zip_rows = conn.execute(
            """
            SELECT state, COUNT(DISTINCT zip_code) AS unique_zips, COUNT(*) AS rate_rows
            FROM zip_rates
            GROUP BY state
            """
        ).fetchall()
    finally:
        conn.close()

    src_by_state: dict[str, dict[str, int]] = {}
    for sr in src_rows:
        src_by_state.setdefault(str(sr["state"]), {})[str(sr["source_type"])] = int(sr["cnt"])

    zip_by_state: dict[str, tuple[int, int]] = {
        str(zr["state"]): (int(zr["unique_zips"]), int(zr["rate_rows"])) for zr in zip_rows
    }

    states_summary: dict[str, Any] = {}
    for fr in filing_rows:
        st = str(fr["state"])
        uz, rr = zip_by_state.get(st, (0, 0))
        states_summary[st] = {
            "filing_count": int(fr["filing_count"]),
            "carrier_count": int(fr["carrier_count"]),
            "unique_zips": uz,
            "rate_rows": rr,
            "latest_effective_date": str(fr["latest_effective_date"] or ""),
            "source_types": src_by_state.get(st, {}),
        }

    return {
        "db_path": str(target.resolve()),
        "total_states": len(states_summary),
        "total_unique_zips": sum(v["unique_zips"] for v in states_summary.values()),
        "states": states_summary,
    }
