"""Multi-state SERFF directory compiler, Census ZCTA neighbor builder, and Path B3 calibration."""

from __future__ import annotations

import re
import tempfile
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any, Iterable

from ..data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore, sha256_file
from ..models import q_cent, q_four
from ..zip_geo import UsZipGeoIndex
from .carrier_parsers import CarrierFamily, FilingSourceType, compile_carrier_serff_pdf
from .models import CompiledCarrierFiling
from .multistate import get_state_doi_adapter
from .serff_compiler import verify_filing_worked_examples
from .spatial import cross_check_against_doi_survey, validate_spatial_continuity
from .store import OpenRatebookStore


def parse_sources_md(sources_md_path: Path | str) -> dict[str, str]:
    """Parse '<sha256> <filename>' lines from a state SOURCES.md provenance file."""
    text = Path(sources_md_path).read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-f]{64})\s+(\S+)$", line.strip())
        if m:
            out[m.group(2)] = m.group(1)
    return out


def write_state_sources_md(raw_dir: Path | str, filenames: Iterable[str] | None = None) -> Path:
    """Compute SHA-256 checksums for PDF/CSV files in raw_dir and write SOURCES.md."""
    root = Path(raw_dir)
    targets = (
        [root / fn for fn in filenames]
        if filenames is not None
        else sorted([p for p in root.iterdir() if p.is_file() and p.suffix.lower() in {".pdf", ".csv"}])
    )
    lines = ["# State Filing Provenance Checksums (SHA-256)", ""]
    for fp in targets:
        lines.append(f"{sha256_file(fp)}  {fp.name}")
    out = root / "SOURCES.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def verify_state_sources_md(
    raw_dir: Path | str,
    required_files: Iterable[str] | None = None,
) -> dict[str, str]:
    """Verify SHA-256 digests of raw SERFF/DOI files in raw_dir against SOURCES.md."""
    root = Path(raw_dir)
    sources_path = root / "SOURCES.md"
    if not sources_path.exists():
        raise FileNotFoundError(f"Missing SOURCES.md in {root}")
    expected = parse_sources_md(sources_path)
    targets = (
        list(required_files)
        if required_files is not None
        else [p.name for p in sorted(root.iterdir()) if p.is_file() and p.suffix.lower() == ".pdf"]
    )
    verified: dict[str, str] = {}
    for rel in targets:
        fp = root / rel
        if not fp.exists():
            raise FileNotFoundError(f"Required raw source missing: {fp}")
        if rel not in expected:
            raise KeyError(f"SHA-256 entry missing in SOURCES.md for {rel}")
        actual = sha256_file(fp)
        if actual != expected[rel]:
            raise ValueError(f"SHA-256 mismatch for {rel}: expected {expected[rel]}, got {actual}")
        verified[rel] = actual
    return verified


def populate_census_zcta_neighbors(
    store: OpenRatebookStore,
    state: str,
    zip_geo: UsZipGeoIndex,
    *,
    scope_zips: Iterable[str] | None = None,
    k: int = 5,
) -> int:
    """Populate OpenRatebook zcta_neighbors using real Census ZCTA cKDTree Haversine proximity."""
    st = state.strip().upper()
    if scope_zips is not None:
        zips = sorted({z.strip().zfill(5) for z in scope_zips if z.strip()})
    else:
        zips = sorted(z for z, rec in zip_geo.records.items() if rec.state == st)

    adjacency: dict[str, list[str]] = {}
    for zc in zips:
        nbrs = zip_geo.nearest_zctas(zc, k=k, same_state=True)
        if nbrs:
            adjacency[zc] = [n["zip_code"] for n in nbrs]
    store.upsert_zcta_neighbors(st, adjacency)
    return len(adjacency)


def compile_state_serff_directory(
    state: str,
    raw_dir: Path | str,
    db_path: Path | str,
    *,
    verify_sources_md: bool = True,
    carrier_family: CarrierFamily = "auto",
    benchmark_csv: Path | str | None = None,
    snapshot_dir: Path | str = DEFAULT_SNAPSHOT_DIR,
    source_type: FilingSourceType = "serff_pdf",
) -> dict[str, Any]:
    """Compile all SERFF carrier PDFs for a state into OpenRatebook SQLite and cross-check."""
    st = state.strip().upper()
    root = Path(raw_dir)
    pdfs = sorted(root.glob("*.pdf"))
    if not pdfs:
        raise FileNotFoundError(f"No SERFF PDF files found in {root}")

    verified_hashes: dict[str, str] = {}
    if verify_sources_md:
        verified_hashes = verify_state_sources_md(root, required_files=[p.name for p in pdfs])

    zip_geo = UsZipGeoIndex.from_snapshot_dir(snapshot_dir)

    compiled_filings: list[CompiledCarrierFiling] = []
    worked_summary: dict[str, bool] = {}
    worked_status: dict[str, str] = {}
    compiled_zips: set[str] = set()
    for pdf in pdfs:
        filing = compile_carrier_serff_pdf(
            pdf,
            state=st,
            carrier_family=carrier_family,
            source_type=source_type,
            zip_geo=zip_geo,
        )
        ok_ex, checks = verify_filing_worked_examples(filing, require_examples=False)
        if not ok_ex:
            raise ValueError(f"Worked example verification failed for {pdf.name} ({filing.carrier})")
        has_examples = bool(filing.worked_examples)
        worked_summary[filing.serff_tracking_number or filing.filing_id] = has_examples
        worked_status[filing.serff_tracking_number or filing.filing_id] = (
            "verified" if has_examples else "unverified_no_examples"
        )
        compiled_filings.append(filing)
        compiled_zips.update(filing.zip_to_territory.keys())

    adjacency: dict[str, list[str]] = {}
    if zip_geo is not None:
        for zc in sorted(compiled_zips):
            nbrs = zip_geo.nearest_zctas(zc, k=5, same_state=True)
            if nbrs:
                adjacency[zc] = [n["zip_code"] for n in nbrs]

    # Stage full state build in isolated temp DB and validate before touching published db_path (#18)
    with tempfile.TemporaryDirectory(prefix="openfavr_rb_stage_") as stage_tmp:
        stage_store = OpenRatebookStore(Path(stage_tmp) / "stage.sqlite")
        stage_store.replace_state_data(st, compiled_filings, adjacency)
        spatial_report = validate_spatial_continuity(stage_store, st)

        benchmark_result: dict[str, Any] | None = None
        if benchmark_csv is not None:
            adapter = get_state_doi_adapter(st)
            b_rows = adapter.parser(Path(benchmark_csv))
            by_zip: dict[str, list[Decimal]] = {}
            for row in b_rows:
                if row.get("vehicle_class") == "compact_suv":
                    by_zip.setdefault(row["zip_code"], []).append(Decimal(row["annual_premium"]))
            survey_map = {
                zc: q_cent(sum(vals, Decimal("0")) / Decimal(len(vals)))
                for zc, vals in by_zip.items()
                if vals
            }
            if survey_map:
                benchmark_result = cross_check_against_doi_survey(
                    stage_store, survey_map, state=st, vehicle_class="compact_suv"
                )

    rstore = OpenRatebookStore(db_path)
    rstore.replace_state_data(st, compiled_filings, adjacency)
    neighbors_indexed = len(adjacency)

    return {
        "state": st,
        "db_path": str(Path(db_path).resolve()),
        "filings_compiled": len(compiled_filings),
        "carriers": [f.carrier for f in compiled_filings],
        "serff_tracking_numbers": [f.serff_tracking_number for f in compiled_filings],
        "unique_zips_compiled": len(compiled_zips),
        "census_neighbors_indexed": neighbors_indexed,
        "sources_md_verified": verify_sources_md,
        "verified_sha256_count": len(verified_hashes),
        "worked_examples_passed": all(worked_summary.values()),
        "worked_examples_status": worked_status,
        "spatial_continuity": spatial_report.model_dump(mode="json"),
        "benchmark_crosscheck": benchmark_result,
    }


def calibrate_openratebook_against_dec_pages(
    dec_page_samples: list[dict[str, Any]],
    store: SnapshotStore,
    *,
    drift_threshold_pct: Decimal = Decimal("0.15"),
) -> dict[str, Any]:
    """Path B3: Detect under-priced ZIPs by comparing anonymized driver Dec-Page premiums vs OpenRatebook."""
    observations: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    drift_vals: list[float] = []

    for sample in dec_page_samples:
        st = str(sample["state"]).strip().upper()
        zc = str(sample["zip_code"]).strip().zfill(5)
        city = str(sample.get("city", "")).strip()
        vclass = str(sample.get("vehicle_class", "compact_suv")).strip()
        actual_annual = q_cent(Decimal(str(sample["annualized_policy_premium"])))

        est_raw, granularity, _unc, citations = store.get_insurance_estimate_with_citations(
            city, st, vclass, zc
        )
        est = q_cent(est_raw)
        if est <= Decimal("0.00"):
            continue

        drift_ratio = q_four((actual_annual - est) / est)
        drift_vals.append(float(drift_ratio))
        rec = {
            "state": st,
            "zip_code": zc,
            "vehicle_class": vclass,
            "observed_dec_page_annual": str(actual_annual),
            "openratebook_estimate": str(est),
            "drift_pct": str(q_cent(drift_ratio * Decimal("100"))),
            "granularity": granularity,
            "citations": citations,
        }
        observations.append(rec)
        if drift_ratio > drift_threshold_pct:
            alerts.append(
                {
                    **rec,
                    "recommended_annual_buffer": str(q_cent(actual_annual - est)),
                    "action": f"Update OpenRatebook ZIP {zc} ({st}) or add strict-state true-up reserve",
                }
            )

    med_drift_pct = (
        str(q_cent(Decimal(str(median(drift_vals))) * Decimal("100")))
        if drift_vals
        else "0.00"
    )
    return {
        "samples_analyzed": len(observations),
        "drift_threshold_pct": str(q_cent(drift_threshold_pct * Decimal("100"))),
        "median_drift_pct": med_drift_pct,
        "underpriced_zip_alert_count": len(alerts),
        "underpriced_zip_alerts": alerts,
        "observations": observations,
    }
