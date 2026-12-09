"""Move 37 — Zero-Spyware Calendar-Derived IRC §274(d) .ics Trip Harvester."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from .mileage_validator import VAGUE_PURPOSES
from .models import q_cent
from .zip_geo import UsZipGeoIndex, _haversine_miles

ROAD_CIRCUITY_FACTOR = Decimal("1.22")

_VIRTUAL_KEYWORDS = (
    "zoom.us",
    "teams.microsoft.com",
    "meet.google.com",
    "webex.com",
    "gotomeeting",
    "whereby.com",
    "bluejeans.com",
    "phone call",
    "dial-in",
    "dial in",
    "conference call",
    "slack huddle",
    "microsoft teams",
    "google meet",
    "zoom meeting",
    "virtual",
    "remote",
    "teleconference",
)

_PERSONAL_KEYWORDS = (
    "dentist",
    "doctor",
    "medical",
    "therapy",
    "haircut",
    "gym",
    "workout",
    "personal",
    "pto",
    "vacation",
    "daycare",
    "school pickup",
    "soccer",
    "birthday",
)

_COMMUTE_KEYWORDS = (
    "commute",
    "home to office",
    "office to home",
    "daily drive to office",
)

_STATE_ZIP_RE = re.compile(r"\b[A-Z]{2},?\s+(\d{5})(?:-\d{4})?\b")
_ANY_ZIP_RE = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


@dataclass(frozen=True)
class IcsCalendarEvent:
    """Normalized RFC 5545 VEVENT extracted from an .ics calendar feed."""

    uid: str
    summary: str
    location: str
    description: str
    event_date: date
    start_sort_key: str
    status: str = "CONFIRMED"
    geo: tuple[float, float] | None = None


@dataclass
class HarvestedTripCandidate:
    """Preview/confirmed business travel leg derived from a calendar VEVENT."""

    trip_id: str
    trip_date: str
    origin: str
    destination: str
    business_purpose: str
    estimated_miles: str
    classification: str
    distance_source: str
    event_uid: str
    selected_by_default: bool
    needs_review: bool
    review_reasons: list[str] = field(default_factory=list)
    origin_zip: str | None = None
    destination_zip: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "trip_date": self.trip_date,
            "origin": self.origin,
            "destination": self.destination,
            "business_purpose": self.business_purpose,
            "estimated_miles": self.estimated_miles,
            "classification": self.classification,
            "distance_source": self.distance_source,
            "event_uid": self.event_uid,
            "selected_by_default": self.selected_by_default,
            "needs_review": self.needs_review,
            "review_reasons": list(self.review_reasons),
            "origin_zip": self.origin_zip,
            "destination_zip": self.destination_zip,
        }


def _unfold_ics_lines(ics_text: str) -> list[str]:
    """Unfold RFC 5545 §3.1 CRLF/LF continuation lines starting with space or horizontal tab."""
    normalized = ics_text.replace("\r\n", "\n").replace("\r", "\n")
    unfolded: list[str] = []
    for raw_line in normalized.split("\n"):
        if raw_line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += raw_line[1:]
        else:
            unfolded.append(raw_line)
    return unfolded


def _unescape_ics_text(val: str) -> str:
    return (
        val.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_dtstart(raw_val: str) -> tuple[date, str]:
    cleaned = raw_val.strip()
    if len(cleaned) < 8 or not cleaned[:8].isdigit():
        raise ValueError(f"Unsupported DTSTART value: {raw_val!r}")
    y, m, d = int(cleaned[:4]), int(cleaned[4:6]), int(cleaned[6:8])
    ev_date = date(y, m, d)
    if "T" in cleaned and len(cleaned) >= 15 and cleaned[9:15].isdigit():
        return ev_date, f"{ev_date.isoformat()}T{cleaned[9:11]}:{cleaned[11:13]}:{cleaned[13:15]}"
    return ev_date, f"{ev_date.isoformat()}T00:00:00"


def _parse_ics_geo(raw_val: str) -> tuple[float, float] | None:
    if ";" not in raw_val:
        return None
    parts = raw_val.split(";", 1)
    try:
        return float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        return None


def parse_ics_events(ics_text: str) -> list[IcsCalendarEvent]:
    """Parse RFC 5545 VCALENDAR/VEVENT records deterministically with stdlib only."""
    if not isinstance(ics_text, str) or "BEGIN:VEVENT" not in ics_text.upper():
        return []
    lines = _unfold_ics_lines(ics_text)
    events: list[IcsCalendarEvent] = []
    in_event = False
    props: dict[str, str] = {}

    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            in_event = True
            props = {}
            continue
        if upper == "END:VEVENT":
            in_event = False
            dt_raw = props.get("DTSTART", "")
            if dt_raw:
                try:
                    ev_date, sort_key = _parse_ics_dtstart(dt_raw)
                except ValueError:
                    ev_date = None
                    sort_key = ""
            else:
                ev_date = None
                sort_key = ""
            if ev_date is not None:
                uid = props.get("UID", "").strip() or hashlib.sha256(
                    f"{sort_key}|{props.get('SUMMARY','')}|{props.get('LOCATION','')}".encode("utf-8")
                ).hexdigest()[:16]
                events.append(
                    IcsCalendarEvent(
                        uid=uid,
                        summary=_unescape_ics_text(props.get("SUMMARY", "")),
                        location=_unescape_ics_text(props.get("LOCATION", "")),
                        description=_unescape_ics_text(props.get("DESCRIPTION", "")),
                        event_date=ev_date,
                        start_sort_key=sort_key,
                        status=(props.get("STATUS", "CONFIRMED") or "CONFIRMED").strip().upper(),
                        geo=_parse_ics_geo(props.get("GEO", "")) if "GEO" in props else None,
                    )
                )
            continue
        if not in_event or ":" not in line:
            continue
        raw_name, raw_val = line.split(":", 1)
        prop_name = raw_name.split(";", 1)[0].strip().upper()
        if prop_name and prop_name not in props:
            props[prop_name] = raw_val.strip()
    return events


def classify_ics_event(ev: IcsCalendarEvent) -> tuple[str, list[str]]:
    """Classify a parsed VEVENT under IRS §274(d) & Rev. Rul. 99-7 rules."""
    if ev.status == "CANCELLED":
        return "cancelled", ["cancelled_event"]
    loc_low = ev.location.strip().lower()
    if not loc_low and ev.geo is None:
        return "no_location", ["missing_location"]

    sum_low = ev.summary.strip().lower()
    desc_low = ev.description.strip().lower()
    combined = f"{sum_low} {loc_low} {desc_low}"

    for kw in _VIRTUAL_KEYWORDS:
        if kw in loc_low or kw in sum_low:
            return "virtual_meeting", [f"virtual_keyword:{kw}"]
    if loc_low.startswith(("http://", "https://", "tel:")):
        return "virtual_meeting", ["virtual_url_location"]

    for kw in _PERSONAL_KEYWORDS:
        if kw in sum_low or kw in loc_low:
            return "personal", [f"personal_keyword:{kw}"]

    for kw in _COMMUTE_KEYWORDS:
        if kw in combined:
            return "commute", [f"commute_keyword:{kw}"]

    reasons: list[str] = []
    purpose = (ev.summary or ev.description or "").strip()
    vague_set = set(VAGUE_PURPOSES) | {"meeting", "sync", "errand", "visit", "lunch", "coffee", "check-in"}
    if purpose.lower() in vague_set or len(purpose) < 4:
        reasons.append("vague_business_purpose")
    return "business", reasons


def _extract_us_zip(location: str, zip_geo: UsZipGeoIndex | None) -> str | None:
    if not location:
        return None
    m_state = _STATE_ZIP_RE.findall(location)
    if m_state:
        return m_state[-1]
    candidates = _ANY_ZIP_RE.findall(location)
    if not candidates:
        return None
    if zip_geo is not None:
        for z in reversed(candidates):
            if zip_geo.resolve_zip(z) is not None:
                return z
    return candidates[-1]


def resolve_location_coords(
    location: str,
    zip_geo: UsZipGeoIndex | None,
    geo: tuple[float, float] | None = None,
) -> tuple[float | None, float | None, str | None, str]:
    """Resolve an event location into (lat, lon, resolved_zip, distance_source)."""
    extracted_zip = _extract_us_zip(location, zip_geo)
    if geo is not None:
        return geo[0], geo[1], extracted_zip, "geo_coords_x1.22"
    if extracted_zip and zip_geo is not None:
        resolved = zip_geo.resolve_zip(extracted_zip)
        if resolved is not None:
            rec, match_type = resolved
            src = "zcta_centroid_x1.22" if match_type == "exact_zcta" else "scf_prefix_x1.22"
            return rec.lat, rec.lon, rec.zip_code, src
    return None, None, extracted_zip, "unresolved_needs_miles"


def _compute_leg_miles(
    orig_coords: tuple[float | None, float | None, str | None, str],
    dest_coords: tuple[float | None, float | None, str | None, str],
) -> tuple[Decimal, str, list[str]]:
    o_lat, o_lon, o_zip, o_src = orig_coords
    d_lat, d_lon, d_zip, d_src = dest_coords
    if o_zip and d_zip and o_zip == d_zip and "geo_coords" not in (o_src, d_src):
        return Decimal("0.00"), "same_zip_needs_exact_miles", ["same_zip_or_unresolved_enter_miles"]
    if o_lat is None or o_lon is None or d_lat is None or d_lon is None:
        return Decimal("0.00"), "unresolved_needs_miles", ["same_zip_or_unresolved_enter_miles"]
    straight = Decimal(str(_haversine_miles(o_lat, o_lon, d_lat, d_lon)))
    road_est = q_cent(straight * ROAD_CIRCUITY_FACTOR)
    src = o_src if o_src == d_src else f"{o_src}+{d_src}"
    return road_est, src, []


def _format_purpose(ev: IcsCalendarEvent) -> str:
    summary = ev.summary.strip()
    desc = ev.description.strip()
    if summary and desc and desc.lower() not in summary.lower():
        snippet = desc.replace("\n", " ").strip()[:80]
        return f"{summary} — {snippet}"
    return summary or desc or "Business meeting"


def harvest_ics_trips(
    ics_text: str,
    *,
    employee_id: str,
    home_zip: str,
    home_label: str = "Home Office",
    regular_office_zip: str | None = None,
    regular_office_label: str = "Regular Office",
    zip_geo: UsZipGeoIndex | None = None,
    chain_daily_stops: bool = True,
    received_date: date | None = None,
) -> dict[str, Any]:
    """Convert raw RFC 5545 .ics calendar text into structured IRS §274(d) & Rev. Rul. 99-7 trip candidates."""
    events = parse_ics_events(ics_text)
    ics_sha256 = hashlib.sha256(ics_text.encode("utf-8")).hexdigest()
    eff_home_zip = re.sub(r"\D", "", home_zip)[:5]
    eff_reg_zip = re.sub(r"\D", "", regular_office_zip)[:5] if regular_office_zip else None

    if eff_reg_zip:
        anchor_label = f"{regular_office_label} ({eff_reg_zip})"
        anchor_coords = resolve_location_coords(eff_reg_zip, zip_geo)
        rev_rul_mode = "regular_office_anchored_rev_rul_99_7"
    else:
        anchor_label = f"{home_label} ({eff_home_zip})" if eff_home_zip else home_label
        anchor_coords = resolve_location_coords(eff_home_zip, zip_geo)
        rev_rul_mode = "qualifying_home_office_rev_rul_99_7"

    skipped: list[dict[str, Any]] = []
    by_day: dict[date, list[tuple[IcsCalendarEvent, list[str]]]] = {}
    for ev in events:
        cls_name, reasons = classify_ics_event(ev)
        if cls_name != "business":
            skipped.append(
                {
                    "uid": ev.uid,
                    "trip_date": ev.event_date.isoformat(),
                    "summary": ev.summary,
                    "location": ev.location,
                    "classification": cls_name,
                    "reasons": reasons,
                }
            )
            continue
        by_day.setdefault(ev.event_date, []).append((ev, reasons))

    candidates: list[HarvestedTripCandidate] = []
    for day in sorted(by_day):
        day_events = sorted(by_day[day], key=lambda item: (item[0].start_sort_key, item[0].uid))
        stops: list[tuple[IcsCalendarEvent, list[str], tuple[float | None, float | None, str | None, str]]] = []
        for ev, reasons in day_events:
            coords = resolve_location_coords(ev.location, zip_geo, ev.geo)
            stop_zip = coords[2]
            if eff_reg_zip and stop_zip and stop_zip == eff_reg_zip:
                skipped.append(
                    {
                        "uid": ev.uid,
                        "trip_date": ev.event_date.isoformat(),
                        "summary": ev.summary,
                        "location": ev.location,
                        "classification": "commute_excluded",
                        "reasons": ["regular_office_destination_rev_rul_99_7"],
                    }
                )
                continue
            stops.append((ev, reasons, coords))

        if not stops:
            continue

        if chain_daily_stops:
            prev_label = anchor_label
            prev_coords = anchor_coords
            for idx, (ev, ev_reasons, stop_coords) in enumerate(stops, start=1):
                miles, dist_src, dist_reasons = _compute_leg_miles(prev_coords, stop_coords)
                all_reasons = [*ev_reasons, *dist_reasons]
                needs_review = bool(all_reasons) or miles <= Decimal("0.00")
                tid_raw = f"{employee_id}|{ev.uid}|{idx}|{day.isoformat()}"
                trip_id = f"{employee_id}-ICS-{hashlib.sha256(tid_raw.encode('utf-8')).hexdigest()[:12]}"
                candidates.append(
                    HarvestedTripCandidate(
                        trip_id=trip_id,
                        trip_date=day.isoformat(),
                        origin=prev_label,
                        destination=ev.location or ev.summary,
                        business_purpose=_format_purpose(ev),
                        estimated_miles=str(miles),
                        classification="business",
                        distance_source=dist_src,
                        event_uid=ev.uid,
                        selected_by_default=(miles > Decimal("0.00") and not needs_review),
                        needs_review=needs_review,
                        review_reasons=all_reasons,
                        origin_zip=prev_coords[2],
                        destination_zip=stop_coords[2],
                    )
                )
                prev_label = ev.location or ev.summary
                prev_coords = stop_coords

            # Return leg back to anchor
            ret_miles, ret_src, ret_reasons = _compute_leg_miles(prev_coords, anchor_coords)
            last_ev = stops[-1][0]
            ret_needs_review = bool(ret_reasons) or ret_miles <= Decimal("0.00")
            ret_raw = f"{employee_id}|{last_ev.uid}|return|{day.isoformat()}"
            ret_id = f"{employee_id}-ICS-{hashlib.sha256(ret_raw.encode('utf-8')).hexdigest()[:12]}"
            candidates.append(
                HarvestedTripCandidate(
                    trip_id=ret_id,
                    trip_date=day.isoformat(),
                    origin=prev_label,
                    destination=anchor_label,
                    business_purpose=f"Return travel from {_format_purpose(last_ev)}",
                    estimated_miles=str(ret_miles),
                    classification="business",
                    distance_source=ret_src,
                    event_uid=f"{last_ev.uid}#return",
                    selected_by_default=(ret_miles > Decimal("0.00") and not ret_needs_review),
                    needs_review=ret_needs_review,
                    review_reasons=ret_reasons,
                    origin_zip=prev_coords[2],
                    destination_zip=anchor_coords[2],
                )
            )
        else:
            for ev, ev_reasons, stop_coords in stops:
                miles_oneway, dist_src, dist_reasons = _compute_leg_miles(anchor_coords, stop_coords)
                miles = q_cent(miles_oneway * Decimal("2"))
                all_reasons = [*ev_reasons, *dist_reasons]
                needs_review = bool(all_reasons) or miles <= Decimal("0.00")
                tid_raw = f"{employee_id}|{ev.uid}|rt|{day.isoformat()}"
                trip_id = f"{employee_id}-ICS-{hashlib.sha256(tid_raw.encode('utf-8')).hexdigest()[:12]}"
                candidates.append(
                    HarvestedTripCandidate(
                        trip_id=trip_id,
                        trip_date=day.isoformat(),
                        origin=anchor_label,
                        destination=f"{ev.location or ev.summary} (Round Trip)",
                        business_purpose=_format_purpose(ev),
                        estimated_miles=str(miles),
                        classification="business",
                        distance_source=dist_src,
                        event_uid=ev.uid,
                        selected_by_default=(miles > Decimal("0.00") and not needs_review),
                        needs_review=needs_review,
                        review_reasons=all_reasons,
                        origin_zip=anchor_coords[2],
                        destination_zip=stop_coords[2],
                    )
                )

    total_est_miles = q_cent(
        sum((Decimal(c.estimated_miles) for c in candidates if c.selected_by_default), Decimal("0.00"))
    )
    return {
        "employee_id": employee_id,
        "ics_sha256": ics_sha256,
        "received_date": (received_date or date.today()).isoformat(),
        "rev_rul_99_7_mode": rev_rul_mode,
        "anchor_origin": anchor_label,
        "road_circuity_factor": str(ROAD_CIRCUITY_FACTOR),
        "total_events_parsed": len(events),
        "skipped_count": len(skipped),
        "candidate_count": len(candidates),
        "default_selected_count": sum(1 for c in candidates if c.selected_by_default),
        "default_estimated_miles": str(total_est_miles),
        "candidates": [c.to_dict() for c in candidates],
        "skipped_events": skipped,
    }


def harvested_trips_to_csv(
    candidates: list[dict[str, Any]],
    *,
    employee_id: str,
    submitted_date: date | None = None,
) -> str:
    """Serialize selected harvested calendar trips into canonical OpenFAVR mileage CSV."""
    sub_iso = (submitted_date or date.today()).isoformat()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "trip_id",
            "employee_id",
            "trip_date",
            "submitted_date",
            "origin",
            "destination",
            "business_purpose",
            "miles",
            "classification",
        ]
    )
    for c in candidates:
        writer.writerow(
            [
                str(c.get("trip_id", "")).strip(),
                employee_id,
                str(c.get("trip_date", "")).strip(),
                sub_iso,
                str(c.get("origin", "")).strip(),
                str(c.get("destination", "")).strip(),
                str(c.get("business_purpose", "")).strip(),
                str(c.get("estimated_miles", c.get("miles", "0.00"))).strip(),
                str(c.get("classification", "business")).strip() or "business",
            ]
        )
    return buf.getvalue()
