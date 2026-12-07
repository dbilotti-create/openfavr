# Contributing to OpenFAVR

OpenFAVR is built with **outside judge verification** (`src/openfavr/*judges*.py`): every core compliance rule, calculation, payroll close, and security boundary must pass independent invariants rather than self-reported unit checks.

## Local Setup & Tests
```powershell
git clone <repo-url>
cd openfavr
pip install -e . pytest
python -m pytest -v -s
```

## Coding & Verification Standards
1. All currency & rate calculations must use `decimal.Decimal` (`q_cent` / `q_four`), never binary floats.
2. Always open files with `encoding="utf-8"` so Windows compatibility is preserved (`§`, `¢`, em-dashes).
3. Keep `OPENFAVR_PRODUCTION=1` lock-downs backward-compatible with local dev/test harnesses.
4. Any new State DOI adapter in `src/openfavr/openratebook/` must cite exact agency names, URLs, and distinguish `state_doi_survey` / `serff_zip_filed` from synthetic fixtures (`synthetic_fixture_test`).
5. Run `python -m pytest -v -s` and ensure all Judges (1–14) pass before submitting a PR.
