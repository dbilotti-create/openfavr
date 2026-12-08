"""Full-US ZIP/ZCTA Census + OMB CBSA geographic backbone & ZIP/County sales tax index."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from scipy.spatial import cKDTree

from .models import q_four


CENSUS_GAZETTEER_ZCTA_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip"
)
CENSUS_ZCTA_COUNTY_REL_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt"
)
OMB_CBSA_LIST1_URL = (
    "https://www2.census.gov/programs-surveys/metro-micro/geographies/reference-files/2023/delineation-files/list1_2023.xlsx"
)

STATE_FIPS_TO_ABBR: dict[str, str] = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY",
}


@dataclass(frozen=True)
class ZipGeoRecord:
    """Geographic and OMB CBSA metadata for a single Census ZCTA (5-digit ZIP)."""

    zip_code: str
    state: str
    county_fips: str
    cbsa_code: str
    metro_type: str
    central_outlying: str
    land_sqmi: float
    lat: float
    lon: float


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_mi = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r_mi * math.asin(min(1.0, math.sqrt(a))), 2)


def _col_ref_to_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch.upper()) - 64)
    return max(0, idx - 1)


def _parse_xlsx_rows_stdlib(xlsx_bytes: bytes) -> list[list[str]]:
    """Read sheet1 rows from an OOXML .xlsx file using Python stdlib zipfile + ElementTree."""
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sst.findall(".//s:si", ns):
                txt = "".join(t.text or "" for t in si.findall(".//s:t", ns))
                shared.append(txt)

        sheet_name = "xl/worksheets/sheet1.xml"
        ws_root = ET.fromstring(zf.read(sheet_name))
        rows: list[list[str]] = []
        for row_el in ws_root.findall(".//s:sheetData/s:row", ns):
            cells: dict[int, str] = {}
            max_idx = -1
            for c_el in row_el.findall("s:c", ns):
                c_idx = _col_ref_to_index(c_el.attrib.get("r", "A1"))
                max_idx = max(max_idx, c_idx)
                ctype = c_el.attrib.get("t", "")
                val_txt = ""
                if ctype == "s":
                    v_el = c_el.find("s:v", ns)
                    if v_el is not None and v_el.text is not None:
                        val_txt = shared[int(v_el.text)]
                elif ctype == "inlineStr":
                    val_txt = "".join(t.text or "" for t in c_el.findall(".//s:t", ns))
                else:
                    v_el = c_el.find("s:v", ns)
                    if v_el is not None and v_el.text is not None:
                        val_txt = v_el.text
                cells[c_idx] = val_txt.strip()
            if max_idx >= 0:
                rows.append([cells.get(i, "") for i in range(max_idx + 1)])
        return rows


def load_local_sales_tax_csv(csv_path: Path | str) -> dict[str, Decimal]:
    """Load an external ZIP -> combined_sales_tax_rate CSV (supports percentage or decimal)."""
    out: dict[str, Decimal] = {}
    with Path(csv_path).open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            norm = {re.sub(r"[^a-z0-9]+", "", k.lower()): (v or "").strip() for k, v in raw.items() if k}
            zc = re.sub(r"\D", "", norm.get("zipcode") or norm.get("zip") or "")[:5].zfill(5)
            rate_raw = (
                norm.get("combinedrate")
                or norm.get("salestaxrate")
                or norm.get("taxrate")
                or norm.get("rate")
                or ""
            ).replace("%", "")
            if len(zc) == 5 and zc.isdigit() and rate_raw:
                rate = Decimal(rate_raw)
                if rate > Decimal("1"):
                    rate = rate / Decimal("100")
                out[zc] = rate
    return out


class UsZipGeoIndex:
    """In-memory fast index of all US Census ZCTAs, OMB CBSAs, 3-digit SCF prefixes, and cKDTree."""

    def __init__(
        self,
        records: dict[str, ZipGeoRecord],
        cbsa_catalog: dict[str, dict[str, Any]],
    ) -> None:
        self.records = records
        self.cbsa_catalog = cbsa_catalog
        self._scf_index: dict[str, list[ZipGeoRecord]] = {}
        self._ordered_zips: list[str] = sorted(records.keys())
        self._coords: list[tuple[float, float]] = []
        for zc in self._ordered_zips:
            rec = records[zc]
            self._scf_index.setdefault(zc[:3], []).append(rec)
            self._coords.append((rec.lat, rec.lon))
        self._tree: cKDTree | None = cKDTree(self._coords) if self._coords else None

    @classmethod
    def from_snapshot_dir(cls, snapshot_dir: Path | str) -> UsZipGeoIndex | None:
        base = Path(snapshot_dir)
        csv_gz = base / "us_zip_cbsa_2024.csv.gz"
        cbsa_json = base / "cbsa_catalog_2024.json"
        if not csv_gz.exists() or not cbsa_json.exists():
            return None

        cbsa_catalog = json.loads(cbsa_json.read_text(encoding="utf-8"))
        records: dict[str, ZipGeoRecord] = {}
        with gzip.open(csv_gz, "rt", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                zc = row["zip_code"].strip().zfill(5)
                records[zc] = ZipGeoRecord(
                    zip_code=zc,
                    state=row["state"].strip().upper(),
                    county_fips=row["county_fips"].strip().zfill(5),
                    cbsa_code=row["cbsa_code"].strip(),
                    metro_type=row["metro_type"].strip(),
                    central_outlying=row["central_outlying"].strip(),
                    land_sqmi=float(row["land_sqmi"]),
                    lat=float(row["lat"]),
                    lon=float(row["lon"]),
                )
        return cls(records=records, cbsa_catalog=cbsa_catalog)

    def resolve_zip(self, zip_code: str, state: str = "") -> tuple[ZipGeoRecord, str] | None:
        """Resolve exact ZCTA or nearest 3-digit SCF prefix ZCTA (for PO-box/unique USPS ZIPs)."""
        cleaned = re.sub(r"\D", "", zip_code)[:5]
        if len(cleaned) != 5 or not cleaned.isdigit():
            return None
        if cleaned in self.records:
            return self.records[cleaned], "exact_zcta"

        candidates = self._scf_index.get(cleaned[:3], [])
        if state:
            st = state.strip().upper()
            st_cand = [c for c in candidates if c.state == st]
            if st_cand:
                candidates = st_cand
        if not candidates:
            return None
        target_num = int(cleaned)
        best = min(candidates, key=lambda c: abs(int(c.zip_code) - target_num))
        return best, "scf_prefix_fallback"

    def estimate_zip_relativity(
        self, zip_code: str, state: str = ""
    ) -> tuple[Decimal, str, dict[str, Any]] | None:
        """Estimate territory insurance relativity from Census ZCTA -> OMB CBSA delineation."""
        resolved = self.resolve_zip(zip_code, state=state)
        if resolved is None:
            return None
        rec, match_type = resolved
        cbsa_entry = self.cbsa_catalog.get(rec.cbsa_code) if rec.cbsa_code else None
        if cbsa_entry is not None:
            base_rel = Decimal(str(cbsa_entry["insurance_relativity"]))
            if rec.central_outlying == "Outlying":
                rel = max(Decimal("0.90"), q_four(base_rel * Decimal("0.94")))
            else:
                rel = base_rel
            cbsa_title = str(cbsa_entry["title"])
        else:
            rel = Decimal("0.89")
            cbsa_title = "Non-CBSA Rural Territory"

        meta = {
            "zip_code": re.sub(r"\D", "", zip_code)[:5].zfill(5),
            "resolved_zcta": rec.zip_code,
            "match_type": match_type,
            "state": rec.state,
            "county_fips": rec.county_fips,
            "cbsa_code": rec.cbsa_code,
            "cbsa_title": cbsa_title,
            "metro_type": rec.metro_type,
            "central_outlying": rec.central_outlying,
            "insurance_relativity": str(rel),
        }
        return rel, "cbsa_zip_adjusted", meta

    def nearest_zctas(
        self, zip_code: str, k: int = 5, same_state: bool = True
    ) -> list[dict[str, Any]]:
        """Return k nearest ZCTAs ordered by geodesic Haversine distance in miles."""
        resolved = self.resolve_zip(zip_code)
        if resolved is None or self._tree is None:
            return []
        rec, _ = resolved
        fetch_k = min(len(self._ordered_zips), max(k * 8, 40))
        _, idxs = self._tree.query((rec.lat, rec.lon), k=fetch_k)
        if not hasattr(idxs, "__iter__"):
            idxs = [int(idxs)]

        results: list[dict[str, Any]] = []
        for idx in idxs:
            nbr_zip = self._ordered_zips[int(idx)]
            if nbr_zip == rec.zip_code:
                continue
            nbr = self.records[nbr_zip]
            if same_state and nbr.state != rec.state:
                continue
            dist = _haversine_miles(rec.lat, rec.lon, nbr.lat, nbr.lon)
            results.append(
                {
                    "zip_code": nbr.zip_code,
                    "state": nbr.state,
                    "county_fips": nbr.county_fips,
                    "cbsa_code": nbr.cbsa_code,
                    "distance_miles": dist,
                }
            )
        results.sort(key=lambda r: float(r["distance_miles"]))
        return results[:k]


def _download_or_cache(url: str, cache_path: Path, timeout_seconds: float = 60.0) -> bytes:
    if cache_path.exists():
        return cache_path.read_bytes()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    resp = httpx.get(url, follow_redirects=True, timeout=timeout_seconds)
    resp.raise_for_status()
    cache_path.write_bytes(resp.content)
    return resp.content


def _match_cbsa_relativity(
    cbsa_title: str,
    metro_type: str,
    metro_relativities: dict[str, str],
) -> tuple[str, str]:
    """Match an OMB CBSA title against calibrated DOI metro relativities in naic_insurance.json."""
    # Example cbsa_title: "San Francisco-Oakland-Berkeley, CA" or "Dallas-Fort Worth-Arlington, TX"
    if "," in cbsa_title:
        cities_part, states_part = cbsa_title.rsplit(",", 1)
        city_tokens = [c.strip().lower() for c in cities_part.split("-") if c.strip()]
        state_tokens = [s.strip().upper() for s in states_part.split("-") if s.strip()]
        # Prefer first matched city in order
        for ct in city_tokens:
            for st in state_tokens:
                key = f"{ct.title()}, {st}"
                # Check case-insensitive against metro_relativities
                for m_name, m_val in metro_relativities.items():
                    m_city, m_st = [x.strip() for x in m_name.rsplit(",", 1)]
                    if m_st.upper() == st and m_city.lower() == ct:
                        return str(m_val), m_name

    if metro_type == "Metropolitan":
        return "1.04", ""
    return "0.93", ""


def build_us_zip_cbsa_snapshot(
    snapshot_dir: Path | str,
    cache_dir: Path | str = "build/census_cache",
) -> dict[str, Any]:
    """Download public US Census ZCTA + OMB CBSA files and seal full-ZIP snapshot artifacts."""
    snap = Path(snapshot_dir)
    cache = Path(cache_dir)
    naic_data = json.loads((snap / "naic_insurance.json").read_text(encoding="utf-8"))
    metro_rels: dict[str, str] = dict(naic_data.get("metro_territory_relativities", {}))

    gaz_zip = _download_or_cache(CENSUS_GAZETTEER_ZCTA_URL, cache / "2024_Gaz_zcta_national.zip")
    rel_txt = _download_or_cache(CENSUS_ZCTA_COUNTY_REL_URL, cache / "tab20_zcta520_county20_natl.txt")
    cbsa_xlsx = _download_or_cache(OMB_CBSA_LIST1_URL, cache / "list1_2023.xlsx")

    # 1. Parse OMB 2023 CBSA delineation list1_2023.xlsx (County FIPS -> CBSA)
    xlsx_rows = _parse_xlsx_rows_stdlib(cbsa_xlsx)
    header_idx = -1
    col_map: dict[str, int] = {}
    for i, row in enumerate(xlsx_rows):
        normed = [c.strip().lower() for c in row]
        if "cbsa code" in normed and "fips state code" in normed and "fips county code" in normed:
            header_idx = i
            col_map = {c.strip().lower(): idx for idx, c in enumerate(row)}
            break
    if header_idx < 0:
        raise ValueError("Could not locate CBSA header row in OMB list1_2023.xlsx")

    county_to_cbsa: dict[str, dict[str, str]] = {}
    cbsa_catalog: dict[str, dict[str, Any]] = {}
    for row in xlsx_rows[header_idx + 1 :]:
        if len(row) <= col_map["fips county code"]:
            continue
        cbsa_code = row[col_map["cbsa code"]].strip()
        cbsa_title = row[col_map["cbsa title"]].strip()
        mtype_raw = row[col_map["metropolitan/micropolitan statistical area"]].strip()
        metro_type = "Metropolitan" if "metropolitan" in mtype_raw.lower() else "Micropolitan"
        st_fips = row[col_map["fips state code"]].strip().zfill(2)
        cnty_fips = row[col_map["fips county code"]].strip().zfill(3)
        central_out = row[col_map["central/outlying county"]].strip() or "Central"
        if not cbsa_code or st_fips not in STATE_FIPS_TO_ABBR:
            continue
        fips5 = st_fips + cnty_fips
        county_to_cbsa[fips5] = {
            "cbsa_code": cbsa_code,
            "metro_type": metro_type,
            "central_outlying": central_out,
        }
        if cbsa_code not in cbsa_catalog:
            rel_val, matched_metro = _match_cbsa_relativity(cbsa_title, metro_type, metro_rels)
            cbsa_catalog[cbsa_code] = {
                "title": cbsa_title,
                "metro_type": metro_type,
                "insurance_relativity": rel_val,
                "matched_metro": matched_metro,
            }

    # 2. Parse 2020 ZCTA -> dominant land-area County FIPS relationship
    best_county_by_zcta: dict[str, tuple[int, str]] = {}
    rel_reader = csv.DictReader(io.StringIO(rel_txt.decode("utf-8-sig")), delimiter="|")
    for row in rel_reader:
        zcta = (row.get("GEOID_ZCTA5_20") or "").strip().zfill(5)
        cnty = (row.get("GEOID_COUNTY_20") or "").strip().zfill(5)
        if not zcta or not cnty or cnty[:2] not in STATE_FIPS_TO_ABBR:
            continue
        area = int(row.get("AREALAND_PART") or 0)
        prev = best_county_by_zcta.get(zcta)
        if prev is None or area > prev[0]:
            best_county_by_zcta[zcta] = (area, cnty)

    # 3. Parse 2024 Census ZCTA Gazetteer (lat/lon/land_sqmi)
    gaz_records: list[dict[str, str]] = []
    with zipfile.ZipFile(io.BytesIO(gaz_zip), "r") as zf:
        txt_name = next(n for n in zf.namelist() if n.endswith(".txt"))
        with zf.open(txt_name, "r") as raw_f:
            text_stream = io.TextIOWrapper(raw_f, encoding="utf-8-sig")
            g_reader = csv.DictReader(text_stream, delimiter="\t")
            g_reader.fieldnames = [fn.strip() for fn in (g_reader.fieldnames or [])]
            for row in g_reader:
                zcta = (row.get("GEOID") or "").strip().zfill(5)
                cnty_pair = best_county_by_zcta.get(zcta)
                if cnty_pair is None:
                    continue
                cnty_fips = cnty_pair[1]
                st_abbr = STATE_FIPS_TO_ABBR.get(cnty_fips[:2], "")
                if not st_abbr:
                    continue
                cbsa_info = county_to_cbsa.get(cnty_fips)
                gaz_records.append(
                    {
                        "zip_code": zcta,
                        "state": st_abbr,
                        "county_fips": cnty_fips,
                        "cbsa_code": cbsa_info["cbsa_code"] if cbsa_info else "",
                        "metro_type": cbsa_info["metro_type"] if cbsa_info else "Rural",
                        "central_outlying": cbsa_info["central_outlying"] if cbsa_info else "Rural",
                        "land_sqmi": f"{float(row.get('ALAND_SQMI') or 0.0):.3f}",
                        "lat": f"{float(row.get('INTPTLAT') or 0.0):.5f}",
                        "lon": f"{float(row.get('INTPTLONG') or 0.0):.5f}",
                    }
                )

    gaz_records.sort(key=lambda r: r["zip_code"])
    out_csv_gz = snap / "us_zip_cbsa_2024.csv.gz"
    with gzip.open(out_csv_gz, "wt", encoding="utf-8", newline="", compresslevel=9) as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "zip_code", "state", "county_fips", "cbsa_code",
                "metro_type", "central_outlying", "land_sqmi", "lat", "lon",
            ],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(gaz_records)

    out_cbsa_json = snap / "cbsa_catalog_2024.json"
    out_cbsa_json.write_bytes((json.dumps(cbsa_catalog, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    # Seal updated files into manifest.json
    man_path = snap / "manifest.json"
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    for fname in list(manifest["files"].keys()) + ["us_zip_cbsa_2024.csv.gz", "cbsa_catalog_2024.json", "county_sales_tax_overrides.json"]:
        fp = snap / fname
        if fp.exists():
            raw_b = fp.read_bytes()
            manifest["files"][fname] = {
                "sha256": hashlib.sha256(raw_b).hexdigest(),
                "bytes": len(raw_b),
            }
    man_path.write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))

    return {
        "zcta_count": len(gaz_records),
        "state_count": len({r["state"] for r in gaz_records}),
        "cbsa_count": len(cbsa_catalog),
        "matched_metro_cbsas": sum(1 for v in cbsa_catalog.values() if v["matched_metro"]),
        "us_zip_cbsa_bytes": out_csv_gz.stat().st_size,
        "cbsa_catalog_bytes": out_cbsa_json.stat().st_size,
    }
