"""SQLite-backed ZIP-level insurance store with market-share weighting and ZCTA fallback."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator

from ..models import q_cent, q_four
from .models import (
    CarrierZipQuote,
    CompiledCarrierFiling,
    ZipInsuranceLookupResult,
)
from .serff_compiler import rate_zip_for_filing


class OpenRatebookStore:
    """Persistent SQLite repository for compiled SERFF filings, DOI surveys, and ZCTA neighbors."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS filings (
                    filing_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    carrier TEXT NOT NULL,
                    serff_tracking_number TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    market_share_weight TEXT NOT NULL,
                    filing_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zip_rates (
                    filing_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    zip_code TEXT NOT NULL,
                    vehicle_class TEXT NOT NULL,
                    territory_code TEXT NOT NULL,
                    bi TEXT NOT NULL,
                    pd TEXT NOT NULL,
                    coll TEXT NOT NULL,
                    comp TEXT NOT NULL,
                    um TEXT NOT NULL,
                    annual_premium TEXT NOT NULL,
                    market_share_weight TEXT NOT NULL,
                    serff_tracking_number TEXT NOT NULL,
                    PRIMARY KEY (filing_id, state, zip_code, vehicle_class)
                );
                CREATE INDEX IF NOT EXISTS idx_zip_rates_lookup
                    ON zip_rates (state, zip_code, vehicle_class);
                CREATE TABLE IF NOT EXISTS zcta_neighbors (
                    state TEXT NOT NULL,
                    zip_code TEXT NOT NULL,
                    neighbor_zip TEXT NOT NULL,
                    PRIMARY KEY (state, zip_code, neighbor_zip)
                );
                """
            )

    def upsert_compiled_filing(
        self,
        filing: CompiledCarrierFiling,
        vehicle_classes: list[str] | None = None,
    ) -> int:
        """Compile all ZIP x vehicle_class rates for a filing and persist into SQLite."""
        classes = vehicle_classes or list(filing.vehicle_class_symbols.keys())
        rows_to_insert: list[tuple[str, ...]] = []
        for zip_code in sorted(filing.zip_to_territory.keys()):
            for vclass in classes:
                quote = rate_zip_for_filing(filing, zip_code, vclass)
                rows_to_insert.append(
                    (
                        filing.filing_id,
                        filing.state.upper(),
                        zip_code,
                        vclass,
                        quote.territory_code,
                        str(quote.bi),
                        str(quote.pd),
                        str(quote.coll),
                        str(quote.comp),
                        str(quote.um),
                        str(quote.annual_premium),
                        str(quote.market_share_weight),
                        quote.serff_tracking_number,
                    )
                )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO filings (
                    filing_id, state, carrier, serff_tracking_number,
                    effective_date, source_type, source_sha256,
                    market_share_weight, filing_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filing.filing_id,
                    filing.state.upper(),
                    filing.carrier,
                    filing.serff_tracking_number,
                    filing.effective_date,
                    filing.source_type,
                    filing.source_sha256,
                    str(filing.market_share_weight),
                    filing.model_dump_json(),
                ),
            )
            conn.execute("DELETE FROM zip_rates WHERE filing_id = ?", (filing.filing_id,))
            conn.executemany(
                """
                INSERT INTO zip_rates (
                    filing_id, state, zip_code, vehicle_class, territory_code,
                    bi, pd, coll, comp, um, annual_premium,
                    market_share_weight, serff_tracking_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
        return len(rows_to_insert)

    def upsert_cdi_survey_rows(
        self,
        rows: Iterable[dict[str, str]],
        state: str = "CA",
        source_sha256: str = "",
    ) -> int:
        """Ingest parsed State DOI rate comparison survey rows directly into zip_rates."""
        st = state.strip().upper()
        count = 0
        with self._connect() as conn:
            for row in rows:
                carrier = row["carrier"].strip()
                filing_id = f"DOI-{st}-{carrier.upper().replace(' ', '_')}"
                eff = row.get("effective_date", "2026-01-01").strip()
                weight = row.get("market_share_weight", "0.10").strip()
                zip_code = row["zip_code"].strip().zfill(5)
                vclass = row["vehicle_class"].strip()
                terr = row.get("territory_code", "DOI").strip()
                source_type = row.get("source_type", "state_doi_survey").strip() or "state_doi_survey"
                citation = row.get("serff_tracking_number", f"DOI-SURVEY-{st}").strip() or f"DOI-SURVEY-{st}"
                prem = q_cent(Decimal(row["annual_premium"].strip()))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO filings (
                        filing_id, state, carrier, serff_tracking_number,
                        effective_date, source_type, source_sha256,
                        market_share_weight, filing_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        filing_id,
                        st,
                        carrier,
                        citation,
                        eff,
                        source_type,
                        source_sha256,
                        weight,
                        json.dumps({"carrier": carrier, "state": st, "source_type": source_type}),
                    ),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO zip_rates (
                        filing_id, state, zip_code, vehicle_class, territory_code,
                        bi, pd, coll, comp, um, annual_premium,
                        market_share_weight, serff_tracking_number
                    ) VALUES (?, ?, ?, ?, ?, '0.00', '0.00', '0.00', '0.00', '0.00', ?, ?, ?)
                    """,
                    (filing_id, st, zip_code, vclass, terr, str(prem), weight, citation),
                )
                count += 1
        return count

    def upsert_zcta_neighbors(self, state: str, adjacency: dict[str, list[str]]) -> None:
        """Persist ZCTA neighbor graph for spatial continuity audits and PO-box fallback."""
        st = state.strip().upper()
        pairs = [
            (st, z.strip().zfill(5), nz.strip().zfill(5))
            for z, neighbors in adjacency.items()
            for nz in neighbors
            if z.strip() and nz.strip()
        ]
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO zcta_neighbors (state, zip_code, neighbor_zip) VALUES (?, ?, ?)",
                pairs,
            )

    def list_filings(self, state: str | None = None) -> list[dict[str, str]]:
        """Return filing provenance summary rows."""
        with self._connect() as conn:
            if state:
                rows = conn.execute(
                    "SELECT filing_id, state, carrier, serff_tracking_number, effective_date, source_type, source_sha256, market_share_weight FROM filings WHERE state = ? ORDER BY carrier",
                    (state.strip().upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT filing_id, state, carrier, serff_tracking_number, effective_date, source_type, source_sha256, market_share_weight FROM filings ORDER BY state, carrier"
                ).fetchall()
        return [dict(r) for r in rows]

    def replace_state_data(
        self,
        state: str,
        filings: Iterable[CompiledCarrierFiling],
        zcta_adjacency: dict[str, list[str]],
        vehicle_classes: list[str] | None = None,
    ) -> int:
        """Atomically replace all filings, rates, and ZCTA neighbors for one state without touching other states."""
        st = state.strip().upper()
        filing_rows: list[tuple[str, str, str, str, str, str, str, str, str]] = []
        rate_rows: list[tuple[str, ...]] = []
        for filing in filings:
            classes = vehicle_classes or list(filing.vehicle_class_symbols.keys())
            filing_rows.append(
                (
                    filing.filing_id,
                    st,
                    filing.carrier,
                    filing.serff_tracking_number,
                    filing.effective_date,
                    filing.source_type,
                    filing.source_sha256,
                    str(filing.market_share_weight),
                    filing.model_dump_json(),
                )
            )
            for zip_code in sorted(filing.zip_to_territory.keys()):
                for vclass in classes:
                    quote = rate_zip_for_filing(filing, zip_code, vclass)
                    rate_rows.append(
                        (
                            filing.filing_id,
                            st,
                            zip_code,
                            vclass,
                            quote.territory_code,
                            str(quote.bi),
                            str(quote.pd),
                            str(quote.coll),
                            str(quote.comp),
                            str(quote.um),
                            str(quote.annual_premium),
                            str(quote.market_share_weight),
                            quote.serff_tracking_number,
                        )
                    )
        neighbor_pairs = [
            (st, z.strip().zfill(5), nz.strip().zfill(5))
            for z, neighbors in zcta_adjacency.items()
            for nz in neighbors
            if z.strip() and nz.strip()
        ]

        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM zip_rates WHERE state = ?", (st,))
            conn.execute("DELETE FROM filings WHERE state = ?", (st,))
            conn.execute("DELETE FROM zcta_neighbors WHERE state = ?", (st,))
            conn.executemany(
                """
                INSERT INTO filings (
                    filing_id, state, carrier, serff_tracking_number,
                    effective_date, source_type, source_sha256,
                    market_share_weight, filing_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                filing_rows,
            )
            conn.executemany(
                """
                INSERT INTO zip_rates (
                    filing_id, state, zip_code, vehicle_class, territory_code,
                    bi, pd, coll, comp, um, annual_premium,
                    market_share_weight, serff_tracking_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rate_rows,
            )
            conn.executemany(
                "INSERT OR IGNORE INTO zcta_neighbors (state, zip_code, neighbor_zip) VALUES (?, ?, ?)",
                neighbor_pairs,
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        return len(rate_rows)

    def _fetch_exact_quotes(
        self,
        conn: sqlite3.Connection,
        state: str,
        zip_code: str,
        vehicle_class: str,
        as_of_date: date | str | None = None,
    ) -> list[CarrierZipQuote]:
        cutoff_iso = (
            as_of_date.isoformat()
            if isinstance(as_of_date, date)
            else (str(as_of_date).strip()[:10] if as_of_date is not None else None)
        )
        rows = conn.execute(
            """
            SELECT r.territory_code, r.bi, r.pd, r.coll, r.comp, r.um, r.annual_premium,
                   r.market_share_weight, r.serff_tracking_number, f.carrier,
                   f.source_type, f.effective_date
            FROM zip_rates r
            JOIN filings f ON r.filing_id = f.filing_id
            WHERE r.state = ? AND r.zip_code = ? AND r.vehicle_class = ?
            ORDER BY f.effective_date DESC, CAST(r.market_share_weight AS REAL) DESC, f.carrier ASC
            """,
            (state, zip_code, vehicle_class),
        ).fetchall()
        seen_carriers: set[str] = set()
        out: list[CarrierZipQuote] = []
        for r in rows:
            eff = str(r["effective_date"] or "").strip()[:10]
            if cutoff_iso is not None and eff and eff > cutoff_iso:
                continue
            carrier_key = str(r["carrier"]).strip().lower()
            if carrier_key in seen_carriers:
                continue
            seen_carriers.add(carrier_key)
            out.append(
                CarrierZipQuote(
                    carrier=r["carrier"],
                    serff_tracking_number=r["serff_tracking_number"],
                    territory_code=r["territory_code"],
                    bi=Decimal(r["bi"]),
                    pd=Decimal(r["pd"]),
                    coll=Decimal(r["coll"]),
                    comp=Decimal(r["comp"]),
                    um=Decimal(r["um"]),
                    annual_premium=Decimal(r["annual_premium"]),
                    market_share_weight=Decimal(r["market_share_weight"]),
                    source_type=str(r["source_type"] or "serff_pdf"),
                    effective_date=eff,
                )
            )
        return out

    @staticmethod
    def _weighted_average(quotes: list[CarrierZipQuote]) -> Decimal:
        total_w = sum((q.market_share_weight for q in quotes), Decimal("0"))
        if total_w <= Decimal("0"):
            return q_cent(sum((q.annual_premium for q in quotes), Decimal("0")) / Decimal(len(quotes)))
        weighted_sum = sum((q.annual_premium * q.market_share_weight for q in quotes), Decimal("0"))
        return q_cent(weighted_sum / total_w)

    def lookup_zip(
        self,
        state: str,
        zip_code: str,
        vehicle_class: str,
        as_of_date: date | str | None = None,
    ) -> ZipInsuranceLookupResult | None:
        """Resolve market-share-weighted ZIP premium with effective-date supersession & accurate provenance."""
        st = state.strip().upper()
        zc = zip_code.strip().zfill(5) if zip_code.strip() else ""
        if not zc or len(zc) != 5 or not zc.isdigit():
            return None

        with self._connect() as conn:
            exact = self._fetch_exact_quotes(conn, st, zc, vehicle_class, as_of_date=as_of_date)
            if exact:
                survey_only = all(q.source_type == "state_doi_survey" for q in exact)
                granularity = "doi_survey_zip" if survey_only else "serff_zip_filed"
                uncertainty = Decimal("0.08") if survey_only else Decimal("0.04")
                return ZipInsuranceLookupResult(
                    state=st,
                    zip_code=zc,
                    vehicle_class=vehicle_class,
                    annual_premium=self._weighted_average(exact),
                    granularity=granularity,  # type: ignore[arg-type]
                    uncertainty_pct=uncertainty,
                    carrier_count=len({q.carrier for q in exact}),
                    serff_tracking_numbers=sorted({q.serff_tracking_number for q in exact}),
                    carrier_quotes=exact,
                )

            # ZCTA neighbor fallback for PO-box or unmapped ZIPs
            neighbor_rows = conn.execute(
                "SELECT neighbor_zip FROM zcta_neighbors WHERE state = ? AND zip_code = ? ORDER BY neighbor_zip",
                (st, zc),
            ).fetchall()
            candidate_zips = [r["neighbor_zip"] for r in neighbor_rows]

            if not candidate_zips:
                prefix_rows = conn.execute(
                    "SELECT DISTINCT zip_code FROM zip_rates WHERE state = ? AND zip_code LIKE ? AND vehicle_class = ? ORDER BY zip_code LIMIT 5",
                    (st, f"{zc[:3]}%", vehicle_class),
                ).fetchall()
                candidate_zips = [r["zip_code"] for r in prefix_rows]

            neighbor_premiums: list[Decimal] = []
            used_zips: list[str] = []
            all_citations: set[str] = set()
            sample_quotes: list[CarrierZipQuote] = []
            all_neighbor_quotes: list[CarrierZipQuote] = []
            for nz in candidate_zips:
                nq = self._fetch_exact_quotes(conn, st, nz, vehicle_class, as_of_date=as_of_date)
                if nq:
                    neighbor_premiums.append(self._weighted_average(nq))
                    used_zips.append(nz)
                    all_citations.update(q.serff_tracking_number for q in nq)
                    all_neighbor_quotes.extend(nq)
                    if not sample_quotes:
                        sample_quotes = nq

            if not neighbor_premiums:
                return None

            avg_prem = q_cent(sum(neighbor_premiums, Decimal("0")) / Decimal(len(neighbor_premiums)))
            survey_fallback = all(q.source_type == "state_doi_survey" for q in all_neighbor_quotes)
            fb_granularity = "doi_survey_zcta_neighbor_fallback" if survey_fallback else "serff_zcta_neighbor_fallback"
            fb_uncertainty = Decimal("0.12") if survey_fallback else Decimal("0.08")
            return ZipInsuranceLookupResult(
                state=st,
                zip_code=zc,
                vehicle_class=vehicle_class,
                annual_premium=avg_prem,
                granularity=fb_granularity,  # type: ignore[arg-type]
                uncertainty_pct=fb_uncertainty,
                carrier_count=len({q.carrier for q in sample_quotes}),
                serff_tracking_numbers=sorted(all_citations),
                carrier_quotes=sample_quotes,
                fallback_source_zips=used_zips,
            )

    def get_all_zips(self, state: str) -> list[str]:
        """Return sorted list of all ZIP codes present in zip_rates or zcta_neighbors for a state."""
        st = state.strip().upper()
        with self._connect() as conn:
            r1 = conn.execute("SELECT DISTINCT zip_code FROM zip_rates WHERE state = ?", (st,)).fetchall()
            r2 = conn.execute("SELECT DISTINCT zip_code FROM zcta_neighbors WHERE state = ?", (st,)).fetchall()
        return sorted({r["zip_code"] for r in r1} | {r["zip_code"] for r in r2})

    def inject_zip_rate_for_test(self, state: str, zip_code: str, vehicle_class: str, multiplier: Decimal) -> None:
        """Multiply stored premiums for a single ZIP (used by Spatial Judge OCR-fault test)."""
        st = state.strip().upper()
        zc = zip_code.strip().zfill(5)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT filing_id, annual_premium FROM zip_rates WHERE state = ? AND zip_code = ? AND vehicle_class = ?",
                (st, zc, vehicle_class),
            ).fetchall()
            for r in rows:
                new_prem = q_cent(Decimal(r["annual_premium"]) * multiplier)
                conn.execute(
                    "UPDATE zip_rates SET annual_premium = ? WHERE filing_id = ? AND state = ? AND zip_code = ? AND vehicle_class = ?",
                    (str(new_prem), r["filing_id"], st, zc, vehicle_class),
                )
