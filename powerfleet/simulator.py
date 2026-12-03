"""本地模拟机群世界（离散时间 + 事件堆）。

世界持有**地面真值**（真实电源轨状态、BMC 传感器状态、链路通断），
策略只能通过 :meth:`World.snapshot` 看到通道投递上来的观测，
因此"识别三类状态"是真实的推理问题而非读真值。

两种策略运行时使用相同种子重建 World，且每台主机的延迟在构造时
按主机顺序预采样，保证跨策略的机群时间线完全一致。
"""

from __future__ import annotations

import heapq
import random
from dataclasses import dataclass, field
from typing import Any, Optional

from .model import ModelProfile, Scenario, get_profile


TICK_EPS = 1e-9


# ---------------------------------------------------------------------------
# 动作（策略 → 世界）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    kind: str                       # os_shutdown | bmc_poll | bmc_power_off | bmc_power_on | start_service
    aid: int = 0                    # 策略侧自增序号，用于结果关联
    host: Optional[str] = None
    pid: Optional[int] = None       # bmc_poll 的轮询编号
    target: Optional[str] = None    # start_service 的目标：host id 或 "shared:<domain>"
    duration: float = 0.0
    force: bool = False


@dataclass
class ActionResult:
    aid: int
    ok: bool
    detail: str = ""


# ---------------------------------------------------------------------------
# 预采样的每主机时间参数（跨策略一致）
# ---------------------------------------------------------------------------

@dataclass
class HostTiming:
    profile: ModelProfile
    drain: float
    tail: float
    stuck: bool
    bmc_state_delay: float
    report_delay: float
    poll_rtt: float
    poll_timeout: float
    power_on_act: float
    boot: float
    link_events: list[tuple[float, str]] = field(default_factory=list)  # (t, up/down)


@dataclass
class HostTruth:
    spec_id: str
    model: str
    bmc_mode: str
    power: str = "on"               # 地面真值：电源轨 on/off
    os_phase: str = "up"            # up | shutting | exited | booting
    bmc_state: str = "on"           # BMC 传感器当前状态（受 bmc_state_delay 滞后）
    bmc_link: bool = True           # BMC 链路当前是否可达（真值，策略不可直接见）
    last_bmc_state_t: float = 0.0   # bmc_state 最近一次更新的时刻
    timing: Optional[HostTiming] = None


@dataclass
class ServiceRecord:
    """一次维护作业在世界中的时间区间（用于事后计算误操作窗口）。"""
    target_type: str                # host | domain
    target_id: str
    domain_id: str
    t_start: float
    t_end: float
    policy: str
    aid: int = 0


class World:
    """离散事件机群。"""

    def __init__(self, scenario: Scenario, policy: str = "unknown"):
        self.scenario = scenario
        self.policy = policy
        self.t = 0.0
        self._heap: list[tuple[float, int, str, Optional[str], dict[str, Any]]] = []
        self._seq = 0
        self._aid_seq = 0

        self.hosts: dict[str, HostTruth] = {}
        self.timings: dict[str, HostTiming] = {}

        # —— 通道观测日志（策略可见） ——
        self.os_events: dict[str, list[dict]] = {h: [] for h in scenario.host_ids()}
        self.bmc_reports: dict[str, list[dict]] = {h: [] for h in scenario.host_ids()}
        self.poll_results: dict[int, dict] = {}
        self.command_log: list[dict] = []

        # —— 地面真值审计日志（实验/测试用，策略不可见） ——
        self.power_log: list[tuple[float, str, str]] = []   # (t, host, power)
        self.bmc_state_log: list[tuple[float, str, str]] = []
        self.link_log: list[tuple[float, str, bool]] = []
        self.world_notes: list[dict] = []
        self.services: list[ServiceRecord] = []

        self._build_timings()
        self._init_hosts()

    # ------------------------------------------------------------------ setup

    def _build_timings(self) -> None:
        rng = random.Random(self.scenario.seed * 7919 + 101)
        for dom in self.scenario.domains:
            for spec in dom.hosts:
                prof = get_profile(spec.model)
                stuck = spec.stuck if spec.stuck is not None else (
                    rng.random() < prof.stuck_prob
                )
                timing = HostTiming(
                    profile=prof,
                    drain=prof.drain(rng),
                    tail=prof.tail(rng),
                    stuck=stuck,
                    bmc_state_delay=prof.bmc_state_delay(rng),
                    report_delay=prof.report_delay(rng),
                    poll_rtt=prof.poll_rtt(rng),
                    poll_timeout=prof.poll_timeout,
                    power_on_act=prof.power_on_act(rng),
                    boot=prof.boot(rng),
                )
                if spec.bmc_mode == "offline":
                    timing.link_events = [(0.0, "down")]
                elif spec.bmc_mode == "flaky":
                    t = rng.uniform(6.0, 14.0)
                    while t < self.scenario.horizon_s:
                        down_for = rng.uniform(3.0, 9.0)
                        up_for = rng.uniform(10.0, 26.0)
                        timing.link_events.append((t, "down"))
                        timing.link_events.append((t + down_for, "up"))
                        t += down_for + up_for
                self.timings[spec.id] = timing

    def _init_hosts(self) -> None:
        for hid, timing in self.timings.items():
            spec = self._spec(hid)
            link_up = spec.bmc_mode != "offline"
            self.hosts[hid] = HostTruth(
                spec_id=hid, model=spec.model, bmc_mode=spec.bmc_mode,
                bmc_link=link_up, timing=timing,
            )
            self.power_log.append((0.0, hid, "on"))
            self.bmc_state_log.append((0.0, hid, "on"))
            self.link_log.append((0.0, hid, link_up))
            for due, state in timing.link_events:
                if due > 0:
                    self._schedule(due, f"LINK_{state.upper()}", hid)
            if spec.bmc_mode == "offline":
                self._schedule(0.0, "LINK_DOWN", hid)

    def _spec(self, host_id: str):
        for d in self.scenario.domains:
            for h in d.hosts:
                if h.id == host_id:
                    return h
        raise KeyError(host_id)

    def domain_members(self, domain_id: str) -> list[str]:
        for d in self.scenario.domains:
            if d.id == domain_id:
                return [h.id for h in d.hosts]
        raise KeyError(domain_id)

    # ------------------------------------------------------------------ events

    def _schedule(self, due: float, kind: str, host: Optional[str] = None,
                  **payload: Any) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (max(0.0, due), self._seq, kind, host, payload))

    def process_due(self, now: float) -> None:
        """投递所有 due <= now 的事件（按 (due, seq) 有序）。"""
        while self._heap and self._heap[0][0] <= now + TICK_EPS:
            due, _seq, kind, host, payload = heapq.heappop(self._heap)
            self._dispatch(due, kind, host, payload)
        self.t = now

    def _dispatch(self, due: float, kind: str, host: Optional[str],
                 p: dict[str, Any]) -> None:
        if kind == "OS_PROC_EXITED":
            assert host is not None
            st = self.hosts[host]
            st.os_phase = "exited"
            self.os_events[host].append({
                "seq": len(self.os_events[host]) + 1,
                "kind": "PROC_EXITED",
                "t": due,
            })
            self.world_notes.append({"t": due, "kind": "os_receipt", "host": host})

        elif kind == "OS_BOOTED":
            assert host is not None
            self.hosts[host].os_phase = "up"
            self.os_events[host].append({
                "seq": len(self.os_events[host]) + 1,
                "kind": "BOOTED",
                "t": due,
            })

        elif kind == "POWER_RAIL":
            assert host is not None
            state = p["state"]
            st = self.hosts[host]
            if st.power == state:
                return
            st.power = state
            self.power_log.append((due, host, state))
            # BMC 传感器经过机型相关延迟才更新
            delay = st.timing.bmc_state_delay if st.timing else 1.0
            self._schedule(due + delay, "BMC_STATE", host, state=state,
                           rail_t=due)

        elif kind == "BMC_STATE":
            assert host is not None
            state = p["state"]
            st = self.hosts[host]
            st.bmc_state = state
            st.last_bmc_state_t = due
            self.bmc_state_log.append((due, host, state))
            # 状态报告再经过一段传输/排队延迟才到达工具（可能与 OS 回执乱序）
            delay = st.timing.report_delay if st.timing else 0.5
            self._schedule(due + delay, "BMC_REPORT", host, state=state,
                           t_state=due)

        elif kind == "BMC_REPORT":
            assert host is not None
            st = self.hosts[host]
            if not st.bmc_link:
                # 链路断开期间报告被丢弃（断线，不是滞后）
                self.world_notes.append({
                    "t": due, "kind": "report_dropped_link_down", "host": host,
                    "state": p["state"],
                })
                return
            self.bmc_reports[host].append({
                "seq": len(self.bmc_reports[host]) + 1,
                "state": p["state"],
                "t_state": p["t_state"],
                "t_recv": due,
                "lag": due - p["t_state"],
            })

        elif kind == "POLL_RESP":
            pid = p["pid"]
            st = self.hosts[host]
            if not st.bmc_link:
                # 发出时链路正常、返回时已断 → 按超时处理
                self.poll_results[pid] = {"pid": pid, "ok": False,
                                          "t": due, "error": "link_down_in_flight"}
            else:
                self.poll_results[pid] = {
                    "pid": pid, "ok": True, "t": due,
                    "state": st.bmc_state,
                    "observed_at": st.last_bmc_state_t,
                }

        elif kind == "POLL_TIMEOUT":
            pid = p["pid"]
            self.poll_results[pid] = {"pid": pid, "ok": False,
                                      "t": due, "error": "timeout"}

        elif kind == "LINK_UP":
            assert host is not None
            st = self.hosts[host]
            st.bmc_link = True
            self.link_log.append((due, host, True))
            # 恢复后 BMC 重新同步当前状态报告
            self._schedule(due + 0.6, "BMC_REPORT", host,
                           state=st.bmc_state, t_state=st.last_bmc_state_t)
            self.world_notes.append({"t": due, "kind": "link_up", "host": host})

        elif kind == "LINK_DOWN":
            assert host is not None
            self.hosts[host].bmc_link = False
            self.link_log.append((due, host, False))
            self.world_notes.append({"t": due, "kind": "link_down", "host": host})

    # ------------------------------------------------------------------ commands

    def apply(self, action: Action, now: float) -> ActionResult:
        """执行策略动作，返回接受 / 拒绝结果。"""
        self._aid_seq = max(self._aid_seq, action.aid)
        kind = action.kind

        if kind == "os_shutdown":
            h = action.host
            st = self.hosts[h]
            self.command_log.append({"t": now, "kind": "os_shutdown", "host": h,
                                     "aid": action.aid})
            if st.os_phase != "up" or st.power == "off":
                return ActionResult(action.aid, False, f"{h}: 已在关机流程/已断电")
            st.os_phase = "shutting"
            tm = st.timing
            ack_t = now + tm.drain
            self._schedule(ack_t, "OS_PROC_EXITED", h)
            if not tm.stuck:
                self._schedule(ack_t + tm.tail, "POWER_RAIL", h, state="off")
            else:
                self.world_notes.append({
                    "t": now, "kind": "poweroff_hang_scheduled", "host": h,
                    "reason": "model_stuck",
                })
            return ActionResult(action.aid, True, f"{h}: OS 关机已下发")

        if kind == "bmc_poll":
            h = action.host
            pid = action.pid
            st = self.hosts[h]
            self.command_log.append({"t": now, "kind": "bmc_poll", "host": h,
                                     "pid": pid, "aid": action.aid})
            if st.bmc_link:
                self._schedule(now + st.timing.poll_rtt, "POLL_RESP", h, pid=pid)
            else:
                self._schedule(now + st.timing.poll_timeout, "POLL_TIMEOUT", h, pid=pid)
            return ActionResult(action.aid, True, f"{h}: poll#{pid} 已发出")

        if kind in ("bmc_power_off", "bmc_power_on"):
            h = action.host
            st = self.hosts[h]
            self.command_log.append({"t": now, "kind": kind, "host": h,
                                     "force": action.force, "aid": action.aid})
            if not st.bmc_link:
                return ActionResult(action.aid, False,
                                    f"{h}: BMC 不可达，命令未送达")
            if kind == "bmc_power_off":
                if st.power == "off":
                    return ActionResult(action.aid, True, f"{h}: 已处于 Off")
                delay = 0.5 if action.force else 1.2
                self._schedule(now + delay, "POWER_RAIL", h, state="off")
                return ActionResult(action.aid, True,
                                    f"{h}: BMC {'强制' if action.force else ''}断电")
            else:
                if st.power == "on":
                    return ActionResult(action.aid, True, f"{h}: 已处于 On")
                self._schedule(now + st.timing.power_on_act, "POWER_RAIL", h,
                               state="on")
                # OS 启动完成回执（信息性，策略不依赖）
                self._schedule(now + st.timing.power_on_act + st.timing.boot,
                               "OS_BOOTED", h)
                return ActionResult(action.aid, True, f"{h}: BMC 上电已下发")

        if kind == "start_service":
            target = action.target or ""
            if target.startswith("shared:"):
                did = target.split(":", 1)[1]
                target_type, target_id, domain_id = "domain", did, did
            else:
                target_type, target_id = "host", target
                domain_id = self.scenario.domain_of(target).id
            self.services.append(ServiceRecord(
                target_type=target_type, target_id=target_id, domain_id=domain_id,
                t_start=now, t_end=now + action.duration,
                policy=self.policy, aid=action.aid,
            ))
            return ActionResult(action.aid, True, f"维护作业开始: {target}")

        return ActionResult(action.aid, False, f"未知动作 {kind}")

    # ------------------------------------------------------------------ snapshot

    def snapshot(self) -> dict[str, dict]:
        """策略可见的观测快照（不含地面真值链路 / 电源轨）。"""
        return {
            hid: {
                "id": hid,
                "model": st.model,
                "bmc_mode": st.bmc_mode,
                "os_events": list(self.os_events[hid]),
                "bmc_reports": list(self.bmc_reports[hid]),
                "poll_results": {pid: dict(r) for pid, r in self.poll_results.items()
                                 if self._pid_host(pid) == hid},
            }
            for hid, st in self.hosts.items()
        }

    def _pid_host(self, pid: int) -> Optional[str]:
        for c in self.command_log:
            if c.get("kind") == "bmc_poll" and c.get("pid") == pid:
                return c["host"]
        return None

    def all_poll_results(self) -> dict[int, dict]:
        return dict(self.poll_results)

    # ------------------------------------------------------------------ truth helpers

    def power_intervals(self, host_id: str) -> list[tuple[float, float, str]]:
        """返回主机电源状态区间 [(start, end_or_inf, state), ...]。"""
        transitions = [(t, s) for (t, h, s) in self.power_log if h == host_id]
        intervals: list[tuple[float, float, str]] = []
        for i, (t, s) in enumerate(transitions):
            end = transitions[i + 1][0] if i + 1 < len(transitions) else float("inf")
            intervals.append((t, end, s))
        return intervals

    def domain_on_intervals(self, domain_id: str) -> list[tuple[float, float]]:
        """域内任一主机通电的并集区间（共享设备作业的安全条件）。"""
        members = self.domain_members(domain_id)
        edges: list[tuple[float, int]] = []
        for h in members:
            for start, end, state in self.power_intervals(h):
                if state == "on":
                    edges.append((start, +1))
                    if end != float("inf"):
                        edges.append((end, -1))
        edges.sort(key=lambda x: (x[0], x[1]))
        out: list[tuple[float, float]] = []
        depth = 0
        seg_start: Optional[float] = None
        for t, delta in edges:
            if delta > 0:
                if depth == 0:
                    seg_start = t
                depth += 1
            else:
                depth -= 1
                if depth == 0 and seg_start is not None:
                    out.append((seg_start, t))
                    seg_start = None
        if depth > 0 and seg_start is not None:
            out.append((seg_start, float("inf")))
        return out

    def truth_at(self, t: float, host_id: str) -> dict:
        """审计用：某时刻的地面真值。"""
        power = "on"
        for tt, h, s in self.power_log:
            if h == host_id and tt <= t + TICK_EPS:
                power = s
            elif h == host_id and tt > t + TICK_EPS:
                break
        bmc_state = "on"
        for tt, h, s in self.bmc_state_log:
            if h == host_id and tt <= t + TICK_EPS:
                bmc_state = s
            elif h == host_id and tt > t + TICK_EPS:
                break
        link = True
        for tt, h, up in self.link_log:
            if h == host_id and tt <= t + TICK_EPS:
                link = up
            elif h == host_id and tt > t + TICK_EPS:
                break
        return {"rail_power": power, "bmc_state": bmc_state, "bmc_link": link}

    def final_power(self, host_id: str) -> str:
        return self.hosts[host_id].power
