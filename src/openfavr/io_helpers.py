"""Shared file parsers for program YAML, employee roster CSV, and declarations JSON."""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Iterable

import yaml

from .models import Employee, FavrProgramConfig, Locality, VehicleDeclaration


def load_program_config(path: Path | str) -> FavrProgramConfig:
    """Load a FavrProgramConfig from YAML or JSON."""
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    return FavrProgramConfig(**raw)


REQUIRED_ROSTER_COLUMNS = (
    "employee_id",
    "name",
    "residence_city",
    "residence_state",
    "hire_date",
)


def _parse_roster_rows(reader: csv.DictReader | Iterable[dict[str, str]]) -> list[Employee]:
    if hasattr(reader, "fieldnames"):
        fields = [str(f or "").strip() for f in (reader.fieldnames or [])]
        missing = [col for col in REQUIRED_ROSTER_COLUMNS if col not in fields]
        if missing:
            raise ValueError(
                f"Roster CSV is missing required columns {missing}. "
                f"Required columns: {', '.join(REQUIRED_ROSTER_COLUMNS)} "
                "(optional: residence_zip, territory_city, territory_state, territory_zip, "
                "termination_date, is_control_employee, is_management, projected_annual_business_miles, "
                "projected_total_annual_miles, department, cost_center, program_id)."
            )
    employees: list[Employee] = []
    for row in reader:
        term = (row.get("termination_date") or "").strip()
        employees.append(
            Employee(
                employee_id=row["employee_id"].strip(),
                name=row["name"].strip(),
                residence=Locality(
                    city=row["residence_city"].strip(),
                    state=row["residence_state"].strip(),
                    zip_code=(row.get("residence_zip") or "").strip(),
                ),
                driving_territory=Locality(
                    city=(row.get("territory_city") or row["residence_city"]).strip(),
                    state=(row.get("territory_state") or row["residence_state"]).strip(),
                    zip_code=(row.get("territory_zip") or "").strip(),
                ),
                hire_date=date.fromisoformat(row["hire_date"].strip()),
                termination_date=date.fromisoformat(term) if term else None,
                is_control_employee=row.get("is_control_employee", "false").strip().lower() == "true",
                is_management=row.get("is_management", "false").strip().lower() == "true",
                projected_annual_business_miles=int(row.get("projected_annual_business_miles") or 15000),
                projected_total_annual_miles=int(row.get("projected_total_annual_miles") or 20000),
                department=(row.get("department") or "").strip(),
                cost_center=(row.get("cost_center") or "").strip(),
                program_id=(row.get("program_id") or "MAIN").strip() or "MAIN",
            )
        )
    return employees


def load_roster_csv_text(csv_text: str) -> list[Employee]:
    """Load Employee list from an in-memory CSV string."""
    return _parse_roster_rows(csv.DictReader(io.StringIO(csv_text.strip())))


def load_roster_csv(path: Path | str) -> list[Employee]:
    """Load Employee list from a roster CSV file."""
    p = Path(path)
    with p.open("r", encoding="utf-8", newline="") as fh:
        return _parse_roster_rows(csv.DictReader(fh))


def load_declarations_json(path: Path | str) -> list[VehicleDeclaration]:
    """Load VehicleDeclaration list from JSON."""
    p = Path(path)
    raw = json.loads(p.read_text(encoding="utf-8"))
    return [VehicleDeclaration(**item) for item in raw]
