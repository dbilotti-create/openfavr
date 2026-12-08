"""Outside Judge 23: 100,000-Trajectory 36-Month Multi-Year Rev. Proc. 2019-46 Fuzzer & Clean-Room Oracle."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DriverTrajectory:
    """36-month lifecycle trajectory for one driver across 2025, 2026, and 2027."""

    driver_id: str
    hire_month: int  # 0..35
    hire_day: int  # 1..28
    termination_month: int | None  # None or >= hire_month (in 0..35)
    term_day: int  # 1..28
    is_management: bool
    initial_model_year: int
    initial_cost_as_new_cents: int
    first_allowance_year: int  # 2025 or 2026 or 2027
    swap_month: int | None  # None or (hire_month+1 .. 35)
    swap_model_year: int
    swap_cost_as_new_cents: int
    monthly_fixed_cents: int
    monthly_variable_cents: int
    monthly_dep_cents: int
    monthly_miles: tuple[int, ...]  # length 36


@dataclass(frozen=True)
class MultiYearScenario:
    """Multi-year 36-month FAVR scenario (years 2025, 2026, 2027)."""

    retention_years: int
    std_cost_cents_by_year: dict[int, int]
    drivers: tuple[DriverTrajectory, ...]


_DAYS_IN_YEAR = {2025: 365, 2026: 365, 2027: 365}
_MONTH_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_CUM_DAYS_BEFORE = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)


def _day_of_year(month_1_to_12: int, day: int) -> int:
    return _CUM_DAYS_BEFORE[month_1_to_12 - 1] + day


def evaluate_multiyear_trajectory(scenario: MultiYearScenario) -> dict[str, Any]:
    """OpenFAVR multi-year §6.05/§6.07 trajectory engine (pure exact integer cents)."""
    yearly_summaries: dict[int, dict[str, int | bool]] = {}
    ret = scenario.retention_years
    std_by_yr = scenario.std_cost_cents_by_year

    # Track cumulative depreciation per active vehicle (resets on vehicle swap)
    cum_dep: dict[str, int] = {d.driver_id: 0 for d in scenario.drivers}
    swapped_done: dict[str, bool] = {d.driver_id: False for d in scenario.drivers}

    for yr_idx, year in enumerate((2025, 2026, 2027)):
        yr_start_m = yr_idx * 12
        yr_end_m = yr_start_m + 11

        # 1. Exact effective-dated sweep for §6.05(1) >=5 covered & §6.05(2) <50% management
        # Change points inside [1, 366) in day-of-year space
        deltas: dict[int, tuple[int, int]] = {}  # doy -> (delta_covered, delta_mgmt)
        for d in scenario.drivers:
            if d.hire_month > yr_end_m:
                continue
            if d.termination_month is not None and d.termination_month < yr_start_m:
                continue
            start_doy = (
                1
                if d.hire_month < yr_start_m
                else _day_of_year((d.hire_month - yr_start_m) + 1, d.hire_day)
            )
            if d.termination_month is not None and d.termination_month <= yr_end_m:
                end_doy_excl = _day_of_year((d.termination_month - yr_start_m) + 1, d.term_day) + 1
            else:
                end_doy_excl = 366
            if start_doy >= end_doy_excl:
                continue
            m_delta = 1 if d.is_management else 0
            c0, mg0 = deltas.get(start_doy, (0, 0))
            deltas[start_doy] = (c0 + 1, mg0 + m_delta)
            c1, mg1 = deltas.get(end_doy_excl, (0, 0))
            deltas[end_doy_excl] = (c1 - 1, mg1 - m_delta)

        min_cov: int | None = None
        mgmt_violation = False
        cur_cov = 0
        cur_mgmt = 0
        pts = sorted(deltas.keys())
        for idx, pt in enumerate(pts):
            dc, dm = deltas[pt]
            cur_cov += dc
            cur_mgmt += dm
            if pt >= 366:
                continue
            next_pt = pts[idx + 1] if idx + 1 < len(pts) else 366
            if pt < min(next_pt, 366):
                if cur_cov > 0 or (min_cov is None):
                    min_cov = cur_cov if min_cov is None else min(min_cov, cur_cov)
                if cur_cov > 0 and cur_mgmt * 2 >= cur_cov:
                    mgmt_violation = True

        # Check all 365 days are covered by >=5 drivers (or no day had < 5 covered while active)
        five_floor_ok = (min_cov is not None) and (min_cov >= 5) and (deltas.get(1, (0, 0))[0] >= 5 or min_cov >= 5)
        # Re-verify day 1 if first delta wasn't at day 1 -> covered=0 before first join!
        if not pts or pts[0] > 1:
            five_floor_ok = False
        plan_compliant = five_floor_ok and (not mgmt_violation)

        total_tf = 0
        total_tx = 0
        total_paid = 0

        for d in scenario.drivers:
            if d.hire_month > yr_end_m:
                continue
            if d.termination_month is not None and d.termination_month < yr_start_m:
                continue

            start_doy = (
                1
                if d.hire_month < yr_start_m
                else _day_of_year((d.hire_month - yr_start_m) + 1, d.hire_day)
            )
            if d.termination_month is not None and d.termination_month <= yr_end_m:
                end_doy_incl = _day_of_year((d.termination_month - yr_start_m) + 1, d.term_day)
            else:
                end_doy_incl = 365
            act_days_yr = max(0, end_doy_incl - start_doy + 1)
            if act_days_yr <= 0:
                continue

            yr_miles = 0
            yr_fixed_prov_tf = 0
            yr_var_tf = 0
            yr_fixed_disq = 0
            yr_var_disq = 0

            for m_abs in range(yr_start_m, yr_end_m + 1):
                if m_abs < d.hire_month:
                    continue
                if d.termination_month is not None and m_abs > d.termination_month:
                    continue

                if d.swap_month is not None and m_abs >= d.swap_month:
                    if not swapped_done[d.driver_id]:
                        cum_dep[d.driver_id] = 0
                        swapped_done[d.driver_id] = True
                    veh_yr = d.swap_model_year
                    cost_new = d.swap_cost_as_new_cents
                    basis_year = 2025 + (d.swap_month // 12)
                else:
                    veh_yr = d.initial_model_year
                    cost_new = d.initial_cost_as_new_cents
                    basis_year = d.first_allowance_year

                first_yr_std = std_by_yr[basis_year]
                cost_ok = cost_new * 10 >= first_yr_std * 9
                age_ok = (year - veh_yr) <= ret

                # Cumulative §6.07 depreciation limit <= cost_as_new
                remaining_basis = max(0, cost_new - cum_dep[d.driver_id])
                dep_claimable = min(d.monthly_dep_cents, remaining_basis)
                dep_excess = d.monthly_dep_cents - dep_claimable
                cum_dep[d.driver_id] += dep_claimable

                miles_m = d.monthly_miles[m_abs]
                yr_miles += miles_m

                fixed_m = d.monthly_fixed_cents
                var_m = d.monthly_variable_cents
                total_paid += fixed_m + var_m

                if plan_compliant and cost_ok and age_ok:
                    taxable_dep_excess = min(fixed_m, dep_excess)
                    yr_fixed_prov_tf += fixed_m - taxable_dep_excess
                    yr_fixed_disq += taxable_dep_excess
                    yr_var_tf += var_m
                else:
                    yr_fixed_disq += fixed_m
                    yr_var_disq += var_m

            # §6.05(3) year-end / separation 5,000-mile prorated minimum test (including pre-Dec terminations!)
            miles_floor_ok = (yr_miles * 365) >= (5000 * act_days_yr)
            if not miles_floor_ok:
                # Reclassify provisional tax-free fixed allowance to taxable noncompliant excess
                yr_fixed_disq += yr_fixed_prov_tf
                yr_fixed_prov_tf = 0

            emp_tf = yr_fixed_prov_tf + yr_var_tf
            emp_tx = yr_fixed_disq + yr_var_disq
            total_tf += emp_tf
            total_tx += emp_tx

        yearly_summaries[year] = {
            "plan_compliant": plan_compliant,
            "tax_free_cents": total_tf,
            "taxable_cents": total_tx,
            "total_paid_cents": total_paid,
            "box_12_code_l_cents": 0,  # Fully substantiated trips; no Code L over-reimbursement
        }

    return yearly_summaries


def oracle_multiyear_trajectory(scenario: MultiYearScenario) -> dict[int, dict[str, int | bool]]:
    """Independent clean-room Rev. Proc. 2019-46 interval-intersection statutory oracle."""
    out: dict[int, dict[str, int | bool]] = {}
    ret = scenario.retention_years
    std_by_yr = scenario.std_cost_cents_by_year

    for yr_idx, year in enumerate((2025, 2026, 2027)):
        yr_start_m = yr_idx * 12
        yr_end_m = yr_start_m + 11

        # Build exact closed [start_doy, end_doy] employment spans in day-of-year space [1..365]
        spans: list[tuple[int, int, bool]] = []
        boundaries = {1, 366}
        for d in scenario.drivers:
            if d.hire_month > yr_end_m:
                continue
            if d.termination_month is not None and d.termination_month < yr_start_m:
                continue
            s_doy = 1 if d.hire_month < yr_start_m else _day_of_year((d.hire_month - yr_start_m) + 1, d.hire_day)
            if d.termination_month is not None and d.termination_month <= yr_end_m:
                e_doy = _day_of_year((d.termination_month - yr_start_m) + 1, d.term_day)
            else:
                e_doy = 365
            if s_doy <= e_doy:
                spans.append((s_doy, e_doy, d.is_management))
                boundaries.add(s_doy)
                boundaries.add(e_doy + 1)

        pts = sorted(boundaries)
        plan_ok = True
        for i in range(len(pts) - 1):
            mid = pts[i]
            if mid > 365:
                break
            cov = 0
            mgmt = 0
            for s_doy, e_doy, is_m in spans:
                if s_doy <= mid <= e_doy:
                    cov += 1
                    if is_m:
                        mgmt += 1
            if cov < 5 or (mgmt * 2 >= cov):
                plan_ok = False
                break

        tf_sum = 0
        tx_sum = 0
        paid_sum = 0

        for d in scenario.drivers:
            if d.hire_month > yr_end_m:
                continue
            if d.termination_month is not None and d.termination_month < yr_start_m:
                continue

            s_doy = 1 if d.hire_month < yr_start_m else _day_of_year((d.hire_month - yr_start_m) + 1, d.hire_day)
            if d.termination_month is not None and d.termination_month <= yr_end_m:
                e_doy = _day_of_year((d.termination_month - yr_start_m) + 1, d.term_day)
            else:
                e_doy = 365
            act_days = max(0, e_doy - s_doy + 1)
            if act_days <= 0:
                continue

            miles_yr = 0
            fix_tf = 0
            fix_tx = 0
            var_tf = 0
            var_tx = 0

            # Compute exact cumulative depreciation up to yr_start_m - 1
            prior_dep = 0
            for prev_m in range(0, yr_start_m):
                if prev_m < d.hire_month:
                    continue
                if d.termination_month is not None and prev_m > d.termination_month:
                    continue
                if d.swap_month is not None and prev_m == d.swap_month:
                    prior_dep = 0
                prev_cost = (
                    d.swap_cost_as_new_cents
                    if (d.swap_month is not None and prev_m >= d.swap_month)
                    else d.initial_cost_as_new_cents
                )
                prior_dep = min(prev_cost, prior_dep + d.monthly_dep_cents)

            for m_in_yr in range(1, 13):
                m_abs = yr_start_m + (m_in_yr - 1)
                if m_abs < d.hire_month:
                    continue
                if d.termination_month is not None and m_abs > d.termination_month:
                    continue

                if d.swap_month is not None and m_abs >= d.swap_month:
                    if m_abs == d.swap_month:
                        prior_dep = 0
                    veh_yr = d.swap_model_year
                    c_new = d.swap_cost_as_new_cents
                    basis_yr = 2025 + (d.swap_month // 12)
                else:
                    veh_yr = d.initial_model_year
                    c_new = d.initial_cost_as_new_cents
                    basis_yr = d.first_allowance_year

                cost_ok = (c_new * 10) >= (std_by_yr[basis_yr] * 9)
                age_ok = (year - veh_yr) <= ret

                dep_room = max(0, c_new - prior_dep)
                dep_used = min(d.monthly_dep_cents, dep_room)
                dep_over = d.monthly_dep_cents - dep_used
                prior_dep += dep_used

                miles_yr += d.monthly_miles[m_abs]
                fix_m = d.monthly_fixed_cents
                var_m = d.monthly_variable_cents
                paid_sum += fix_m + var_m

                if plan_ok and cost_ok and age_ok:
                    ex = min(fix_m, dep_over)
                    fix_tf += fix_m - ex
                    fix_tx += ex
                    var_tf += var_m
                else:
                    fix_tx += fix_m
                    var_tx += var_m

            if (miles_yr * 365) < (5000 * act_days):
                fix_tx += fix_tf
                fix_tf = 0

            tf_sum += fix_tf + var_tf
            tx_sum += fix_tx + var_tx

        out[year] = {
            "plan_compliant": plan_ok,
            "tax_free_cents": tf_sum,
            "taxable_cents": tx_sum,
            "total_paid_cents": paid_sum,
            "box_12_code_l_cents": 0,
        }
    return out


def _random_trajectory(rng: random.Random) -> tuple[MultiYearScenario, dict[str, bool]]:
    std_by_yr = {2025: 32000_00, 2026: 35000_00, 2027: 38000_00}
    ret = rng.choice((3, 4))
    n_drivers = rng.randint(5, 7)

    flags = {
        "has_swap": False,
        "has_pre_dec_term": False,
        "has_one_day_gap": False,
        "has_basis_rollover": False,
    }

    drivers: list[DriverTrajectory] = []
    # Optional explicit 1-day gap injection on ~10% of scenarios to stress effective-dated checks
    inject_gap = rng.random() < 0.10
    gap_year_m = rng.choice((3, 15, 27))

    for i in range(n_drivers):
        hire_m = 0 if i < 4 else rng.randint(0, 8)
        hire_d = 1 if i < 4 else rng.randint(1, 20)
        term_m: int | None = None
        term_d = 28

        if inject_gap and n_drivers == 5 and i == 4:
            # Driver 4 covers from month 0 to gap_year_m day 10, then no replacement -> guaranteed gap,
            # or force a clean separation/rehire pattern across 2025..2027
            hire_m = 0
            hire_d = 1
            term_m = gap_year_m
            term_d = 10
            flags["has_one_day_gap"] = True
            flags["has_pre_dec_term"] = True
        elif i >= 4 and rng.random() < 0.35:
            term_m = rng.randint(max(hire_m, 2), 34)
            if (term_m % 12) < 11:
                flags["has_pre_dec_term"] = True
            term_d = rng.randint(hire_d if term_m == hire_m else 1, 28)

        is_mgmt = rng.random() < 0.35
        # Mix compliant and slightly under-90% initial basis rollovers across 2025 -> 2026 -> 2027
        init_cost = rng.choice((28000_00, 29000_00, 31500_00, 34500_00))
        first_yr = 2025 + (hire_m // 12)
        if first_yr == 2025 and init_cost == 29000_00:
            # Compliant vs 2025 ($28,800 floor), would FAIL vs 2026 ($31,500) -> tests §6.05(5) first-year basis rollover!
            flags["has_basis_rollover"] = True
        init_model_yr = rng.choice((2021, 2022, 2023, 2024, 2025))

        swap_m: int | None = None
        if rng.random() < 0.30 and (term_m is None or term_m > hire_m + 1):
            max_sw = (term_m - 1) if term_m is not None else 34
            if max_sw >= hire_m + 1:
                swap_m = rng.randint(hire_m + 1, max_sw)
                flags["has_swap"] = True
        swap_cost = rng.choice((28000_00, 34000_00, 39000_00))
        swap_model_yr = rng.choice((2024, 2025, 2026))

        base_miles = rng.choice((300, 420, 650, 1100))
        miles = tuple(max(0, base_miles + rng.randint(-80, 120)) for _ in range(36))

        drivers.append(
            DriverTrajectory(
                driver_id=f"D{i+1}",
                hire_month=hire_m,
                hire_day=hire_d,
                termination_month=term_m,
                term_day=term_d,
                is_management=is_mgmt,
                initial_model_year=init_model_yr,
                initial_cost_as_new_cents=init_cost,
                first_allowance_year=first_yr,
                swap_month=swap_m,
                swap_model_year=swap_model_yr,
                swap_cost_as_new_cents=swap_cost,
                monthly_fixed_cents=rng.randint(350_00, 650_00),
                monthly_variable_cents=rng.randint(120_00, 320_00),
                monthly_dep_cents=rng.randint(200_00, 400_00),
                monthly_miles=miles,
            )
        )

    return MultiYearScenario(ret, std_by_yr, tuple(drivers)), flags


def run_judge_23_multiyear_fuzzer(
    trials: int = 100_000,
    seed: int = 20260301,
) -> dict[str, Any]:
    """Execute Outside Judge 23 across `trials` 36-month multi-year trajectories."""
    t0 = time.perf_counter()
    rng = random.Random(seed)
    mismatches = 0
    false_tax_free = 0
    swaps_tested = 0
    pre_dec_terms_tested = 0
    one_day_gaps_tested = 0
    basis_rollovers_tested = 0
    sample_mismatch: dict[str, Any] | None = None

    for idx in range(trials):
        scenario, flags = _random_trajectory(rng)
        if flags["has_swap"]:
            swaps_tested += 1
        if flags["has_pre_dec_term"]:
            pre_dec_terms_tested += 1
        if flags["has_one_day_gap"]:
            one_day_gaps_tested += 1
        if flags["has_basis_rollover"]:
            basis_rollovers_tested += 1

        got = evaluate_multiyear_trajectory(scenario)
        exp = oracle_multiyear_trajectory(scenario)

        if got != exp:
            mismatches += 1
            for y in (2025, 2026, 2027):
                if int(got[y]["tax_free_cents"]) > int(exp[y]["tax_free_cents"]):
                    false_tax_free += 1
            if sample_mismatch is None:
                sample_mismatch = {"trial": idx, "got": got, "expected": exp}
        else:
            # Verify penny conservation invariant across all years
            for y in (2025, 2026, 2027):
                row = got[y]
                if int(row["tax_free_cents"]) + int(row["taxable_cents"]) != int(row["total_paid_cents"]):
                    mismatches += 1

    elapsed = round(time.perf_counter() - t0, 3)
    return {
        "trials": trials,
        "seed": seed,
        "mismatches": mismatches,
        "false_tax_free_count": false_tax_free,
        "swaps_tested": swaps_tested,
        "pre_dec_terminations_tested": pre_dec_terms_tested,
        "one_day_gaps_tested": one_day_gaps_tested,
        "basis_rollovers_tested": basis_rollovers_tested,
        "sample_mismatch": sample_mismatch,
        "elapsed_seconds": elapsed,
        "all_passed": mismatches == 0 and false_tax_free == 0,
    }
