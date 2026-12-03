"""对比实验：场景矩阵 × 两种策略 × 多个随机种子，并聚合指标。"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from .engine import RunResult, run_simulation
from .scenarios import matrix_scenarios


GROUP_TITLES: dict[str, str] = {
    "demo": "演示舰队（混合）",
    "shared-fast": "共享设备·快速有序",
    "shared-slow": "共享设备·慢机型/悬挂",
    "batch-normal": "在线批·常规 K=5",
    "batch-slow": "在线批·慢机型 K=4",
    "bmc-disconnect": "带外本来断线",
    "bmc-flaky": "链路抖动·报告滞后",
    "mixed-fleet": "混合舰队（共享+批）",
}

GROUP_ORDER = [
    "shared-fast", "shared-slow", "batch-normal", "batch-slow",
    "bmc-disconnect", "bmc-flaky", "mixed-fleet", "demo",
]

POLICY_ORDER = ["host_receipt", "domain_reconcile"]


@dataclass
class MatrixResult:
    rows: list[dict[str, Any]]
    agg: list[dict[str, Any]]
    seeds: tuple[int, ...]
    scenario_names: list[str]
    results: list[RunResult]


def _median(vals: list[float]) -> float:
    return round(statistics.median(vals), 2) if vals else 0.0


def _mean(vals: list[float]) -> float:
    return round(statistics.mean(vals), 2) if vals else 0.0


def aggregate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (group, policy) 聚合跨种子指标。"""
    out: list[dict[str, Any]] = []
    groups = [g for g in GROUP_ORDER if any(r["group"] == g for r in rows)]
    groups += sorted({r["group"] for r in rows} - set(groups))
    for group in groups:
        for policy in POLICY_ORDER:
            grp = [r for r in rows if r["group"] == group and r["policy"] == policy]
            if not grp:
                continue
            completed = [r for r in grp if r["status"] == "completed"]
            blocked = [r for r in grp if r["status"] == "blocked"]
            timeout = [r for r in grp if r["status"] == "timeout"]
            makespans = [r["finished_at"] for r in grp if r["finished_at"] > 0]
            exposure = [r["exposure_s"] for r in grp]
            out.append({
                "group": group,
                "group_cn": GROUP_TITLES.get(group, group),
                "policy": policy,
                "policy_cn": grp[0]["policy_cn"],
                "n": len(grp),
                "n_completed": len(completed),
                "n_blocked": len(blocked),
                "n_timeout": len(timeout),
                "makespan_mean": _mean(makespans),
                "makespan_median": _median(makespans),
                "exposure_mean": _mean(exposure),
                "exposure_median": _median(exposure),
                "exposure_sum": round(sum(exposure), 2),
                "unsafe_starts_sum": sum(r["unsafe_starts"] for r in grp),
                "unsafe_starts_mean": _mean([r["unsafe_starts"] for r in grp]),
                "unverified_starts_sum": sum(r["unverified_starts"] for r in grp),
                "on_unverified_sum": sum(r["on_unverified"] for r in grp),
                "final_unpowered_sum": sum(r["final_unpowered"] for r in grp),
                "blocked_waves_sum": sum(r["waves_blocked"] for r in grp),
                "force_off_sum": sum(r["force_off_count"] for r in grp),
                "diag_counts": {
                    label: sum(r.get(f"diag_{label}", 0) for r in grp)
                    for label in ("CONFIRMED_OFF", "PROC_EXITED_POWER_ON",
                                   "STUCK_POWER_ON", "REPORT_LAG", "DISCONNECTED",
                                   "WAIT_OS_RECEIPT", "WAIT_SIGNAL", "CONFIRMED_ON")
                },
            })
    return out


def paired_deltas(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同场景同种子下 D 相对 H 的配对差值。"""
    by_key: dict[tuple[str, int, str], dict] = {
        (r["group"], r["seed"], r["policy"]): r for r in rows
    }
    deltas = []
    for group in sorted({r["group"] for r in rows}):
        for seed in sorted({r["seed"] for r in rows if r["group"] == group}):
            h = by_key.get((group, seed, "host_receipt"))
            d = by_key.get((group, seed, "domain_reconcile"))
            if not h or not d:
                continue
            deltas.append({
                "group": group, "seed": seed,
                "h_makespan": h["finished_at"], "d_makespan": d["finished_at"],
                "makespan_delta_d_minus_h": round(d["finished_at"] - h["finished_at"], 2),
                "h_exposure": h["exposure_s"], "d_exposure": d["exposure_s"],
                "exposure_delta_d_minus_h": round(d["exposure_s"] - h["exposure_s"], 2),
                "h_status": h["status"], "d_status": d["status"],
            })
    return deltas


def run_matrix(seeds: tuple[int, ...] = (1, 2, 3, 4, 5),
               verbose: bool = False) -> MatrixResult:
    scenarios = matrix_scenarios(seeds)
    rows: list[dict[str, Any]] = []
    results: list[RunResult] = []
    for sc in scenarios:
        for policy in POLICY_ORDER:
            res = run_simulation(sc, policy)
            results.append(res)
            rows.append(res.to_row())
            if verbose:
                print(f"  [{sc.group} seed={sc.seed} {policy}] "
                      f"status={res.status} t={res.finished_at} "
                      f"exposure={res.exposure_s:.1f} unsafe={res.unsafe_starts}")
    agg = aggregate_rows(rows)
    return MatrixResult(
        rows=rows, agg=agg, seeds=seeds,
        scenario_names=[s.name for s in scenarios], results=results)
