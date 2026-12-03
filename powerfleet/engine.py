"""仿真运行循环与对比指标计算。

核心指标
--------
makespan_s            策略宣告整个维护战役结束的仿真时刻
exposure_s            误操作窗口总时长：维护作业区间与地面真值"目标仍通电"
                      区间的重叠长度之和（主机作业看本机电源轨；共享设备
                      作业看故障域内任一主机通电的并集）
unsafe_starts         作业开始瞬间目标仍通电的作业数（误操作实际发生次数）
unverified_starts     作业开始前策略未取得任何 BMC Off 确认的作业数
on_unverified         上电后未能核对 On 的主机数
final_unpowered       战役结束时地面真值仍处于断电的主机数（无法恢复供电）
status                completed / blocked / timeout
"""

from __future__ import annotations

from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from typing import Any, Optional

from .model import Scenario
from .policies import BasePolicy, make_policy
from .simulator import ServiceRecord, World


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    lo = max(a0, b0)
    hi = min(a1, b1)
    if hi == float("inf") and a1 == float("inf"):
        return 0.0
    return max(0.0, hi - lo) if hi != float("inf") else max(0.0, a1 - lo)


def _record_exposure(world: World, rec: ServiceRecord) -> tuple[float, bool]:
    """返回 (该作业的误操作窗口时长, 作业开始时是否不安全)。"""
    if rec.target_type == "host":
        unsafe_intervals = [(s, e) for (s, e, st) in
                            world.power_intervals(rec.target_id) if st == "on"]
        start_unsafe = world.truth_at(rec.t_start, rec.target_id)["rail_power"] == "on"
    else:
        unsafe_intervals = world.domain_on_intervals(rec.domain_id)
        members = world.domain_members(rec.domain_id)
        start_unsafe = any(
            world.truth_at(rec.t_start, h)["rail_power"] == "on" for h in members)
    total = sum(_overlap(rec.t_start, rec.t_end, s, e)
                for s, e in unsafe_intervals)
    return total, start_unsafe


@dataclass
class RunResult:
    scenario_name: str
    group: str
    seed: int
    policy: str
    policy_cn: str
    status: str
    finished_at: Optional[float]
    horizon_s: float
    waves_total: int
    waves_done: int
    waves_blocked: int
    services_expected: int
    services_started: int
    exposure_s: float
    unsafe_starts: int
    max_window_s: float
    unverified_starts: int
    on_unverified: int
    final_unpowered: list[str]
    force_off_count: int
    poll_count: int
    diagnosis_counts: dict[str, int]
    blocked_waves: list[dict]
    trace: list[dict]
    audit: list[dict]
    service_windows: list[dict]
    power_log: list[tuple[float, str, str]]
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        """扁平指标行（用于 CSV / 聚合 / 图表）。"""
        return {
            "scenario": self.scenario_name,
            "group": self.group,
            "seed": self.seed,
            "policy": self.policy,
            "policy_cn": self.policy_cn,
            "status": self.status,
            "finished_at": round(self.finished_at or -1, 2),
            "waves_total": self.waves_total,
            "waves_done": self.waves_done,
            "waves_blocked": self.waves_blocked,
            "services_expected": self.services_expected,
            "services_started": self.services_started,
            "exposure_s": round(self.exposure_s, 2),
            "unsafe_starts": self.unsafe_starts,
            "max_window_s": round(self.max_window_s, 2),
            "unverified_starts": self.unverified_starts,
            "on_unverified": self.on_unverified,
            "final_unpowered": len(self.final_unpowered),
            "force_off_count": self.force_off_count,
            "poll_count": self.poll_count,
            "diag_CONFIRMED_OFF": self.diagnosis_counts.get("CONFIRMED_OFF", 0),
            "diag_PROC_EXITED_POWER_ON": self.diagnosis_counts.get("PROC_EXITED_POWER_ON", 0),
            "diag_STUCK_POWER_ON": self.diagnosis_counts.get("STUCK_POWER_ON", 0),
            "diag_REPORT_LAG": self.diagnosis_counts.get("REPORT_LAG", 0),
            "diag_DISCONNECTED": self.diagnosis_counts.get("DISCONNECTED", 0),
            "diag_WAIT_OS_RECEIPT": self.diagnosis_counts.get("WAIT_OS_RECEIPT", 0),
            "diag_WAIT_SIGNAL": self.diagnosis_counts.get("WAIT_SIGNAL", 0),
            "diag_CONFIRMED_ON": self.diagnosis_counts.get("CONFIRMED_ON", 0),
        }

    def to_dict(self) -> dict[str, Any]:
        d = self.to_row()
        d.update({
            "final_unpowered_hosts": self.final_unpowered,
            "blocked_waves": self.blocked_waves,
            "trace": self.trace,
            "audit": self.audit,
            "service_windows": self.service_windows,
            "power_log": [list(x) for x in self.power_log],
            "diagnosis_counts": self.diagnosis_counts,
        })
        return d


POLICY_CN = {
    "host_receipt": "按主机回执推进",
    "domain_reconcile": "按故障域核对推进",
}


def run_simulation(scenario: Scenario, policy_name: str,
                   seed: Optional[int] = None) -> RunResult:
    """运行单个场景 × 单个策略，返回完整结果。"""
    sc = dc_replace(scenario, seed=seed if seed is not None else scenario.seed)
    world = World(sc, policy=policy_name)
    policy: BasePolicy = make_policy(policy_name, sc)

    now = 0.0
    prev_results: list = []
    while now < sc.horizon_s and not policy.is_finished:
        now = min(now + sc.tick_s, sc.horizon_s)
        world.process_due(now)
        views = world.snapshot()
        actions = policy.step(now, views, prev_results)
        prev_results = [world.apply(a, now) for a in actions]

    if not policy.is_finished:
        status = "timeout"
    elif policy.blocked_waves:
        status = "blocked"
    else:
        status = "completed"

    # ---- 指标计算 ----
    exposure_total = 0.0
    unsafe_starts = 0
    max_window = 0.0
    unverified = 0
    service_windows: list[dict] = []
    for rec in world.services:
        overlap, start_unsafe = _record_exposure(world, rec)
        exposure_total += overlap
        max_window = max(max_window, overlap)
        unsafe_starts += int(start_unsafe)
        if rec.target_type == "host":
            confirmed = rec.target_id in policy.off_confirmed
        else:
            members = world.domain_members(rec.domain_id)
            confirmed = all(m in policy.off_confirmed for m in members)
        if not confirmed:
            unverified += 1
        service_windows.append({
            "target_type": rec.target_type, "target": rec.target_id,
            "domain": rec.domain_id, "t_start": round(rec.t_start, 2),
            "t_end": round(rec.t_end, 2), "duration": round(rec.t_end - rec.t_start, 2),
            "exposure_s": round(overlap, 2), "unsafe_at_start": start_unsafe,
            "off_confirmed": confirmed,
        })

    waves_total = len(policy.waves)
    waves_done = sum(1 for wr in policy.wr.values() if wr.phase == "done")
    waves_blocked = sum(1 for wr in policy.wr.values() if wr.phase == "blocked")
    services_expected = sum(
        len(w.hosts) + (1 if w.shared_target else 0) for w in policy.waves)

    on_unverified = sum(1 for rt in policy.rt.values() if rt.on_unverified)
    final_unpowered = [h for h in sc.host_ids() if world.final_power(h) == "off"]

    # 审计行附加地面真值，便于核对分类是否正确
    for row in policy.audit:
        h = row.get("host")
        if h and h in world.hosts:
            row["truth"] = world.truth_at(float(row["t"]), h)

    return RunResult(
        scenario_name=sc.name,
        group=sc.group or "custom",
        seed=sc.seed,
        policy=policy_name,
        policy_cn=POLICY_CN[policy_name],
        status=status,
        finished_at=policy.finished_at,
        horizon_s=sc.horizon_s,
        waves_total=waves_total,
        waves_done=waves_done,
        waves_blocked=waves_blocked,
        services_expected=services_expected,
        services_started=len(world.services),
        exposure_s=exposure_total,
        unsafe_starts=unsafe_starts,
        max_window_s=max_window,
        unverified_starts=unverified,
        on_unverified=on_unverified,
        final_unpowered=final_unpowered,
        force_off_count=policy.force_off_count,
        poll_count=policy.poll_count,
        diagnosis_counts=dict(policy.diagnosis_counts),
        blocked_waves=list(policy.blocked_waves),
        trace=list(policy.trace),
        audit=list(policy.audit),
        service_windows=service_windows,
        power_log=list(world.power_log),
    )
