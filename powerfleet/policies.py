"""两种维护推进策略。

HostReceiptPolicy（按主机回执推进）
    每台主机独立状态机：一旦收到 OS 的 PROC_EXITED 关机回执（进程已退出），
    立即开始该主机的维护作业；不等待 BMC 断电核对、不做域级屏障。
    共享设备作业在"域内所有主机都有 OS 回执"后即开始；主机维护结束后
    各自立即上电。调度仍遵守 batch 域的波次容量（n-K）。

DomainReconcilePolicy（按故障域核对推进）
    以故障域波次为单位设置屏障：先做 BMC 预检（识别本来断线），再下发
    关机；随后用 Diagnostician 对波次内每台主机做双通道核对，区分
    进程退出未关机 / 报告滞后 / 断线 / 关机悬挂，并对悬挂机型执行
    BMC 强制断电；**所有成员 CONFIRMED_OFF 后**才统一开始维护作业；
    作业结束后统一上电并核对 On。任一成员断线且无法核对 → 整波阻断。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .diagnose import (
    CONFIRMED_OFF, CONFIRMED_ON, DISCONNECTED, FORCE_OFF,
    LABEL_CN, REPORT_LAG, STUCK_POWER_ON, WAIT_OS_RECEIPT, WAIT_SIGNAL,
    classify_off_gate, classify_on_gate, classify_preflight,
)
from .model import Scenario, get_profile
from .simulator import Action


POLL_INTERVAL_S = 2.0
# 带外连续不可达多久才确认为"断线"并阻断；更短的失败按链路抖动/报告滞后等待
LINK_OUTAGE_GRACE_S = 12.0
# 命令被拒证据的有效窗口
CMD_REJECT_FRESH_S = 8.0


# ---------------------------------------------------------------------------
# 计划：把场景展开为故障域波次
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Wave:
    id: str
    domain_id: str
    mode: str               # shared | batch
    hosts: tuple[str, ...]
    shared_target: Optional[str]
    host_service_s: float
    shared_service_s: float


def build_waves(scenario: Scenario) -> list[Wave]:
    waves: list[Wave] = []
    for dom in scenario.domains:
        if dom.mode == "shared":
            waves.append(Wave(
                id=f"{dom.id}#w0", domain_id=dom.id, mode="shared",
                hosts=tuple(h.id for h in dom.hosts),
                shared_target=f"shared:{dom.id}",
                host_service_s=dom.host_service_s,
                shared_service_s=dom.shared_service_s,
            ))
        else:
            size = dom.wave_size
            ids = [h.id for h in dom.hosts]
            for i, start in enumerate(range(0, len(ids), size)):
                cohort = ids[start:start + size]
                waves.append(Wave(
                    id=f"{dom.id}#w{i}", domain_id=dom.id, mode="batch",
                    hosts=tuple(cohort), shared_target=None,
                    host_service_s=dom.host_service_s, shared_service_s=0.0,
                ))
    return waves


@dataclass
class HostRT:
    host: str
    wave_id: str = ""
    phase: str = "idle"     # idle | shutdown_sent | service | on_wait | done | blocked
    shutdown_t: Optional[float] = None
    ack_t: Optional[float] = None
    service_end: Optional[float] = None
    service_start_t: Optional[float] = None
    poweron_t: Optional[float] = None
    poll_pid: Optional[int] = None
    last_poll_t: Optional[float] = None
    force_sent: bool = False
    force_t: Optional[float] = None
    on_unverified: bool = False
    cmd_reject_t: Optional[float] = None
    last_label: Optional[str] = None
    gate_released_t: Optional[float] = None
    block_armed: bool = False          # 断线候选已发起即时确认探针
    block_probe_pid: Optional[int] = None


@dataclass
class WaveRT:
    wave: Wave
    phase: str = "pending"  # pending | preflight | reconcile | service | poweron | done | blocked
    launched_t: Optional[float] = None
    service_end: Optional[float] = None
    shared_started: bool = False
    shared_end: Optional[float] = None
    poweron_issued: bool = False
    block_reason: Optional[str] = None
    block_t: Optional[float] = None


class BasePolicy:
    name = "base"
    display_name = "基类"

    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.waves = build_waves(scenario)
        self.wr: dict[str, WaveRT] = {w.id: WaveRT(wave=w) for w in self.waves}
        self.rt: dict[str, HostRT] = {h: HostRT(host=h)
                                      for h in scenario.host_ids()}
        self.trace: list[dict] = []
        self.audit: list[dict] = []
        self.diagnosis_counts: dict[str, int] = {}
        self.force_off_count = 0
        self.poll_count = 0
        self.blocked_waves: list[dict] = []
        self.off_confirmed: set[str] = set()   # 已取得 BMC Off 核对的主机
        self._aid = 0
        self._pid = 0
        self._aid_meta: dict[int, tuple[str, str]] = {}
        self.finished_at: Optional[float] = None

    # -- 工具 ----------------------------------------------------------------

    def _next_aid(self) -> int:
        self._aid += 1
        return self._aid

    def _action(self, kind: str, host: Optional[str] = None, **kw) -> Action:
        aid = self._next_aid()
        self._aid_meta[aid] = (kind, host or "")
        return Action(kind=kind, aid=aid, host=host, **kw)

    def _poll_action(self, host: str) -> Action:
        self._pid += 1
        self.poll_count += 1
        return self._action("bmc_poll", host=host, pid=self._pid)

    def event(self, t: float, text: str, level: str = "info", **extra) -> None:
        rec = {"t": round(t, 2), "level": level, "text": text}
        rec.update(extra)
        self.trace.append(rec)

    def count_diag(self, label: str) -> None:
        self.diagnosis_counts[label] = self.diagnosis_counts.get(label, 0) + 1

    def audit_row(self, t: float, wave_id: str, host: str, phase: str,
                 diag, basis: str) -> None:
        self.audit.append({
            "t": round(t, 2), "wave": wave_id, "host": host, "phase": phase,
            "basis": basis,
            "label": diag.label, "label_cn": LABEL_CN.get(diag.label, diag.label),
            "action": diag.action, "severity": diag.severity,
            "reason": diag.reason, "lag": diag.lag,
        })

    def _consume_results(self, results) -> None:
        for r in results or []:
            meta = self._aid_meta.get(r.aid)
            if meta and not r.ok:
                kind, host = meta
                if host and kind in ("bmc_power_off", "bmc_power_on", "bmc_poll"):
                    rt = self.rt.get(host)
                    if rt is not None:
                        rt.cmd_reject_t = self._now_hint
                    self.event(self._now_hint,
                               f"{host}: {kind} 被世界拒绝 —— {r.detail}",
                               level="warn", host=host)

    _now_hint: float = 0.0

    def _poll_if_needed(self, actions: list[Action], rt: HostRT, views: dict,
                        now: float, *, force: bool = False) -> None:
        """按固定节拍补发 BMC 轮询（默认每 POLL_INTERVAL_S 秒一发）。

        不再等待上一个轮询的结果才发下一个：链路抖动恢复后，节拍上的新探针
        能立刻拿到成功读数并重置连续失败计数，避免"恢复前发出的探针超时、
        而策略一直等它"造成的假断线。在途轮询的结果仍全部进入视图供分类。
        """
        view = views[rt.host]
        if rt.poll_pid is not None and rt.poll_pid in view.get("poll_results", {}):
            rt.poll_pid = None
        due = force or rt.last_poll_t is None or \
            now - rt.last_poll_t >= POLL_INTERVAL_S - 1e-9
        if due:
            actions.append(self._poll_action(rt.host))
            rt.last_poll_t = now
            rt.poll_pid = self._pid

    def _reset_disconnect_arm(self, rt: HostRT) -> None:
        rt.block_armed = False
        rt.block_probe_pid = None

    def _disconnect_confirm(self, now: float, rt: HostRT, views: dict,
                           actions: list[Action], host: str) -> bool:
        """DISCONNECTED 候选的"阻断前即时确认探针"状态机。

        分类器基于历史超时流给出断线候选后，不立即阻断，而是新发一个探针：
          - 探针成功 → 链路当前可达，此前是抖动/报告滞后，撤销阻断继续核对；
          - 探针仍失败 → 证实当前持续不可达，返回 True 由调用方阻断；
          - 探针在途 → 返回 False，下一拍继续等待其结果。
        """
        view = views[host]
        if not rt.block_armed:
            rt.block_armed = True
            probe = self._poll_action(host)
            actions.append(probe)
            rt.block_probe_pid = self._pid
            rt.last_poll_t = now
            self.event(now,
                       f"{host}: 识别为持续断线候选；阻断前发起即时确认探针 "
                       f"pid={self._pid}（若链路已恢复，探针成功即撤销阻断）",
                       level="warn", host=host)
            return False
        pr = view.get("poll_results", {}).get(rt.block_probe_pid)
        if pr is None:
            return False
        if pr.get("ok"):
            self._reset_disconnect_arm(rt)
            self.event(now,
                       f"{host}: 阻断前确认探针成功（PowerState="
                       f"{pr.get('state', '?')}），链路已恢复——判定为此前的"
                       f"链路抖动/报告滞后，撤销断线阻断，继续域核对",
                       level="ok", host=host)
            return False
        self.event(now,
                   f"{host}: 阻断前确认探针 pid={rt.block_probe_pid} 仍失败"
                   f"（{pr.get('error', 'timeout')}），证实当前带外持续不可达",
                   level="critical", host=host)
        return True

    def _on_confirmed(self, now: float, rt: HostRT, views: dict,
                      profile) -> bool:
        """上电闸门：BMC On 证据是否已出现。"""
        view = views[rt.host]
        latest = None
        ps = sorted(view.get("poll_results", {}).values(), key=lambda r: r.get("t", 0))
        if ps:
            latest = ps[-1]
        if latest is not None and latest.get("ok") and latest.get("state") == "on":
            return True
        ons = [r for r in view.get("bmc_reports", []) if r.get("state") == "on"]
        if ons and rt.poweron_t is not None and max(r["t_recv"] for r in ons) >= rt.poweron_t - 1:
            return True
        return False

    def _all_waves_terminal(self) -> bool:
        return all(w.phase in ("done", "blocked") for w in self.wr.values())

    @property
    def is_finished(self) -> bool:
        return self._all_waves_terminal()

    # -- 主入口（子类实现 step） ---------------------------------------------

    def step(self, now: float, views: dict, results=None) -> list[Action]:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 策略 A：按主机回执推进
# ---------------------------------------------------------------------------

class HostReceiptPolicy(BasePolicy):
    name = "host_receipt"
    display_name = "按主机回执推进"

    def __init__(self, scenario: Scenario):
        super().__init__(scenario)

    def step(self, now: float, views: dict, results=None) -> list[Action]:
        self._now_hint = now
        self._consume_results(results)
        actions: list[Action] = []

        # 调度：同域前一波结束后才启动下一波（batch 容量约束）
        for dom in self.scenario.domains:
            domain_waves = [w for w in self.waves if w.domain_id == dom.id]
            active = [w for w in domain_waves
                      if self.wr[w.id].phase not in ("pending", "done", "blocked")]
            if active:
                continue
            nxt = next((w for w in domain_waves
                        if self.wr[w.id].phase == "pending"), None)
            if nxt is not None:
                wr = self.wr[nxt.id]
                wr.phase = "running"
                wr.launched_t = now
                for h in nxt.hosts:
                    rt = self.rt[h]
                    rt.wave_id = nxt.id
                    rt.phase = "shutdown_sent"
                    rt.shutdown_t = now
                    actions.append(self._action("os_shutdown", host=h))
                self.event(now, f"波次 {nxt.id} 启动：下发 OS 关机 "
                                f"{list(nxt.hosts)}（容量 {len(nxt.hosts)}）",
                           wave=nxt.id)

        # 推进所有在跑波次中的主机状态机
        for wave in self.waves:
            wr = self.wr[wave.id]
            if wr.phase != "running":
                continue
            for h in wave.hosts:
                rt = self.rt[h]
                view = views[h]

                if rt.phase == "shutdown_sent":
                    acks = [e for e in view["os_events"]
                            if e.get("kind") == "PROC_EXITED"
                            and e["t"] >= (rt.shutdown_t or 0) - 1e-6]
                    if acks:
                        ack_t = max(e["t"] for e in acks)
                        rt.ack_t = ack_t
                        # 反事实诊断：如果此刻用域核对逻辑会怎么判（仅记录）
                        prof = get_profile(self._model_of(h))
                        diag = classify_off_gate(
                            now, prof, view, shutdown_t=rt.shutdown_t,
                            command_rejected_unreachable=(
                                rt.cmd_reject_t is not None
                                and now - rt.cmd_reject_t < CMD_REJECT_FRESH_S))
                        self.count_diag(diag.label)
                        self.audit_row(now, wave.id, h, "host_receipt_gate",
                                       diag, basis="os_proc_exited")
                        # ★ 基线策略的关键动作：仅凭主机回执立即开始维护
                        actions.append(self._action(
                            "start_service", target=h,
                            duration=wave.host_service_s))
                        rt.phase = "service"
                        rt.service_start_t = now
                        rt.service_end = now + wave.host_service_s
                        self.event(
                            now,
                            f"{h}: 收到 OS 关机回执（进程已退出，t={ack_t:.1f}s）"
                            f"→ 按主机回执立即开始维护（未核对 BMC 断电状态）"
                            f"｜同期诊断={diag.label_cn if hasattr(diag,'label_cn') else LABEL_CN[diag.label]}",
                            level="warn", host=h, wave=wave.id,
                            diagnosis=diag.label)

                elif rt.phase == "service":
                    if now >= (rt.service_end or float("inf")):
                        actions.append(self._action("bmc_power_on", host=h))
                        rt.phase = "on_wait"
                        rt.poweron_t = now
                        self.event(now, f"{h}: 主机维护作业结束，下发 BMC 上电",
                                   host=h, wave=wave.id)

                elif rt.phase == "on_wait":
                    prof = get_profile(self._model_of(h))
                    self._poll_if_needed(actions, rt, views, now)
                    if self._on_confirmed(now, rt, views, prof):
                        rt.phase = "done"
                        self.event(now, f"{h}: BMC 证实通电，主机恢复完成",
                                   level="ok", host=h, wave=wave.id)
                    elif now - (rt.poweron_t or now) > prof.on_confirm_timeout:
                        rt.phase = "done"
                        rt.on_unverified = True
                        self.event(
                            now,
                            f"{h}: 上电后 {prof.on_confirm_timeout:.0f}s 未取得 BMC On "
                            f"确认（链路不可达/报告滞后），按未确认收尾——该主机可能仍处于断电状态",
                            level="critical", host=h, wave=wave.id)

            # 共享设备作业：域内所有主机都有 OS 回执即开始（仍是"按主机回执"）
            if wave.shared_target and not wr.shared_started:
                if all(self.rt[h].ack_t is not None for h in wave.hosts):
                    wr.shared_started = True
                    wr.shared_end = now + wave.shared_service_s
                    actions.append(self._action(
                        "start_service", target=wave.shared_target,
                        duration=wave.shared_service_s))
                    self.event(
                        now,
                        f"{wave.shared_target}: 域内 {len(wave.hosts)} 台主机的 OS 回执"
                        f"均已到 → 按主机回执聚合即开始共享设备维护"
                        f"（未逐台核对 BMC 断电）",
                        level="warn", wave=wave.id, target=wave.shared_target)

            # 波次完成条件
            hosts_done = all(self.rt[h].phase == "done" for h in wave.hosts)
            shared_done = (not wave.shared_target or
                            (wr.shared_started and now >= (wr.shared_end or float("inf"))))
            if hosts_done and shared_done:
                wr.phase = "done"
                if self.finished_at is None and self._all_waves_terminal():
                    self.finished_at = now
                self.event(now, f"波次 {wave.id} 完成（按主机回执推进）",
                           level="ok", wave=wave.id)

        if self._all_waves_terminal() and self.finished_at is None:
            self.finished_at = now
        return actions

    def _model_of(self, host: str) -> str:
        for d in self.scenario.domains:
            for h in d.hosts:
                if h.id == host:
                    return h.model
        raise KeyError(host)


# ---------------------------------------------------------------------------
# 策略 B：按故障域核对推进
# ---------------------------------------------------------------------------

class DomainReconcilePolicy(BasePolicy):
    name = "domain_reconcile"
    display_name = "按故障域核对推进"

    def step(self, now: float, views: dict, results=None) -> list[Action]:
        self._now_hint = now
        self._consume_results(results)
        actions: list[Action] = []

        for dom in self.scenario.domains:
            domain_waves = [w for w in self.waves if w.domain_id == dom.id]
            # 同域串行波次；不同域可并行
            active = [w for w in domain_waves
                      if self.wr[w.id].phase not in ("pending", "done", "blocked")]
            if active:
                wave = active[0]
            else:
                wave = next((w for w in domain_waves
                             if self.wr[w.id].phase == "pending"), None)
                if wave is None:
                    continue
                wr = self.wr[wave.id]
                wr.phase = "preflight"
                wr.launched_t = now
                for h in wave.hosts:
                    self.rt[h].wave_id = wave.id
                self.event(now, f"故障域 {dom.id} 波次 {wave.id} 开始："
                                f"先做带外连通性预检（{len(wave.hosts)} 台）",
                           wave=wave.id)

            wr = self.wr[wave.id]
            self._step_wave(now, wave, wr, views, actions)

        if self._all_waves_terminal() and self.finished_at is None:
            self.finished_at = now
        return actions

    def _step_wave(self, now: float, wave: Wave, wr: WaveRT,
                   views: dict, actions: list[Action]) -> None:
        if wr.phase == "preflight":
            self._step_preflight(now, wave, wr, views, actions)
        elif wr.phase == "reconcile":
            self._step_reconcile(now, wave, wr, views, actions)
        elif wr.phase == "service":
            if now >= (wr.service_end or float("inf")):
                self._begin_poweron(now, wave, wr, actions)
        elif wr.phase == "poweron":
            self._step_poweron(now, wave, wr, views, actions)

    # -- 预检 ----------------------------------------------------------------

    def _step_preflight(self, now: float, wave: Wave, wr: WaveRT,
                        views: dict, actions: list[Action]) -> None:
        unreachable: list[str] = []
        ready_count = 0
        for h in wave.hosts:
            rt = self.rt[h]
            prof = get_profile(self._model_of(h))
            self._poll_if_needed(actions, rt, views, now)
            diag = classify_preflight(
                now, prof, views[h],
                command_rejected_unreachable=(
                    rt.cmd_reject_t is not None
                    and now - rt.cmd_reject_t < CMD_REJECT_FRESH_S),
                disconnect_grace_s=LINK_OUTAGE_GRACE_S)
            self.count_diag(diag.label)
            if rt.last_label != diag.label:
                rt.last_label = diag.label
                self.audit_row(now, wave.id, h, "preflight", diag,
                               basis="domain_reconcile_preflight")
                self.event(now, f"[预检] {h}: {LABEL_CN[diag.label]} —— {diag.reason}",
                           level=diag.severity if diag.severity != "ok" else "info",
                           host=h, wave=wave.id, diagnosis=diag.label)
            if diag.label == DISCONNECTED:
                if self._disconnect_confirm(now, rt, views, actions, h):
                    unreachable.append(h)
                # 探针在途或探针成功恢复：本拍不计 ready、不阻断，下拍继续
            elif diag.label == CONFIRMED_ON:
                self._reset_disconnect_arm(rt)
                # 必须有本轮成功轮询才算可达（历史报告不能证明当前链路）
                ready_count += 1
            else:
                self._reset_disconnect_arm(rt)
        if unreachable:
            wr.phase = "blocked"
            wr.block_t = now
            wr.block_reason = f"带外断线: {unreachable}"
            self.blocked_waves.append({
                "wave": wave.id, "domain": wave.domain_id, "t": round(now, 2),
                "reason": wr.block_reason, "hosts": unreachable, "phase": "preflight",
            })
            for h in unreachable:
                self.rt[h].phase = "blocked"
            self.event(now,
                       f"✋ 波次 {wave.id} 阻断：{unreachable} 的 BMC 本来就断线/不可达，"
                       f"在下发任何关机命令前停止该故障域，转人工介入（不产生误操作窗口）",
                       level="critical", wave=wave.id)
            return
        # 所有主机都至少有一次成功带外应答后，才下发关机
        if ready_count == len(wave.hosts):
            wr.phase = "reconcile"
            for h in wave.hosts:
                rt = self.rt[h]
                rt.phase = "shutdown_sent"
                rt.shutdown_t = now
                actions.append(self._action("os_shutdown", host=h))
            self.event(now, f"预检通过（{ready_count}/{len(wave.hosts)} 带外可达）："
                            f"对波次 {wave.id} 统一下发 OS 关机，进入双通道核对",
                       level="ok", wave=wave.id)

    # -- 断电核对（核心闸门） -------------------------------------------------

    def _step_reconcile(self, now: float, wave: Wave, wr: WaveRT,
                        views: dict, actions: list[Action]) -> None:
        all_confirmed = True
        for h in wave.hosts:
            rt = self.rt[h]
            prof = get_profile(self._model_of(h))
            self._poll_if_needed(actions, rt, views, now)
            diag = classify_off_gate(
                now, prof, views[h], shutdown_t=rt.shutdown_t,
                force_off_t=rt.force_t,
                command_rejected_unreachable=(
                    rt.cmd_reject_t is not None
                    and now - rt.cmd_reject_t < CMD_REJECT_FRESH_S),
                disconnect_grace_s=LINK_OUTAGE_GRACE_S)
            self.count_diag(diag.label)
            if rt.last_label != diag.label or diag.label == STUCK_POWER_ON:
                if rt.last_label != diag.label:
                    self.audit_row(now, wave.id, h, "off_reconcile", diag,
                                   basis="domain_reconcile")
                    self.event(now,
                               f"[核对] {h}: {LABEL_CN[diag.label]} → 建议 {diag.action}"
                               f"｜{diag.reason}",
                               level=("critical" if diag.severity == "critical"
                                      else "warn" if diag.severity == "warn" else "info"),
                               host=h, wave=wave.id, diagnosis=diag.label)
                rt.last_label = diag.label

            if diag.label == DISCONNECTED:
                if not self._disconnect_confirm(now, rt, views, actions, h):
                    # 确认探针在途或探针成功（链路恢复）：本拍不放行、不阻断
                    all_confirmed = False
                    continue
                wr.phase = "blocked"
                wr.block_t = now
                wr.block_reason = f"核对中带外断线（即时探针证实不可达）: {h}（{diag.reason}）"
                self.blocked_waves.append({
                    "wave": wave.id, "domain": wave.domain_id, "t": round(now, 2),
                    "reason": wr.block_reason, "hosts": [h], "phase": "reconcile",
                })
                rt.phase = "blocked"
                self.event(now, f"✋ 波次 {wave.id} 阻断：{h} 经即时确认探针证实带外"
                                f"持续不可达，停止后续步骤并升级", level="critical",
                           host=h, wave=wave.id)
                return

            self._reset_disconnect_arm(rt)

            if diag.action == FORCE_OFF and not rt.force_sent:
                rt.force_sent = True
                rt.force_t = now
                self.force_off_count += 1
                actions.append(self._action("bmc_power_off", host=h, force=True))
                self.event(now,
                           f"⚡ {h}: 判定关机悬挂（进程已退出但机器未关且超期限），"
                           f"经 BMC 下发强制断电，随后继续核对 Off",
                           level="critical", host=h, wave=wave.id)
                all_confirmed = False
                continue

            if diag.label == CONFIRMED_OFF:
                rt.phase = "ready"
                self.off_confirmed.add(h)
                if rt.gate_released_t is None:
                    rt.gate_released_t = now
                    wait_s = now - (rt.shutdown_t or now)
                    self.event(now,
                               f"✓ {h}: 双通道核对一致（OS 回执 + BMC Off"
                               f"{'，含滞后报告' if diag.lag else ''}），"
                               f"断电核对耗时 {wait_s:.1f}s",
                               level="ok", host=h, wave=wave.id)
            else:
                all_confirmed = False

        if all_confirmed and wr.phase == "reconcile":
            wr.phase = "service"
            t0 = now
            durations = []
            for h in wave.hosts:
                actions.append(self._action("start_service", target=h,
                                            duration=wave.host_service_s))
                durations.append(wave.host_service_s)
            if wave.shared_target:
                actions.append(self._action("start_service", target=wave.shared_target,
                                            duration=wave.shared_service_s))
                durations.append(wave.shared_service_s)
                self.event(now,
                           f"域级屏障放行：波次 {wave.id} 全部 {len(wave.hosts)} 台"
                           f"核对为 Off，同时开始主机维护与共享设备 "
                           f"{wave.shared_target} 维护",
                           level="ok", wave=wave.id)
            else:
                self.event(now,
                           f"域级屏障放行：波次 {wave.id} 全部 {len(wave.hosts)} 台"
                           f"核对为 Off，开始批次主机维护（{wave.host_service_s:.0f}s）",
                           level="ok", wave=wave.id)
            wr.service_end = t0 + max(durations)

    # -- 上电核对 -------------------------------------------------------------

    def _begin_poweron(self, now: float, wave: Wave, wr: WaveRT,
                       actions: list[Action]) -> None:
        wr.phase = "poweron"
        wr.poweron_issued = True
        for h in wave.hosts:
            rt = self.rt[h]
            rt.phase = "on_wait"
            rt.poweron_t = now
            actions.append(self._action("bmc_power_on", host=h))
        self.event(now, f"维护作业完成：波次 {wave.id} 统一经 BMC 上电并核对通电状态",
                   level="ok", wave=wave.id)

    def _step_poweron(self, now: float, wave: Wave, wr: WaveRT,
                      views: dict, actions: list[Action]) -> None:
        all_done = True
        for h in wave.hosts:
            rt = self.rt[h]
            if rt.phase == "done":
                continue
            prof = get_profile(self._model_of(h))
            self._poll_if_needed(actions, rt, views, now)
            diag = classify_on_gate(now, prof, views[h],
                                    power_on_t=rt.poweron_t)
            self.count_diag(diag.label)
            if diag.label == CONFIRMED_ON and self._on_confirmed(now, rt, views, prof):
                rt.phase = "done"
                self.event(now, f"✓ {h}: BMC 通电核对一致，恢复在线",
                           level="ok", host=h, wave=wave.id)
                continue
            if now - (rt.poweron_t or now) > prof.on_confirm_timeout:
                rt.phase = "done"
                rt.on_unverified = True
                self.event(now, f"{h}: 上电确认超时，标记未确认并记录",
                           level="critical", host=h, wave=wave.id)
            else:
                all_done = False
        if all_done:
            wr.phase = "done"
            if self.finished_at is None and self._all_waves_terminal():
                self.finished_at = now
            self.event(now, f"波次 {wave.id} 完成（故障域核对推进）",
                       level="ok", wave=wave.id)

    def _model_of(self, host: str) -> str:
        for d in self.scenario.domains:
            for h in d.hosts:
                if h.id == host:
                    return h.model
        raise KeyError(host)


POLICIES = {
    "host_receipt": HostReceiptPolicy,
    "domain_reconcile": DomainReconcilePolicy,
}


def make_policy(name: str, scenario: Scenario) -> BasePolicy:
    if name not in POLICIES:
        raise KeyError(f"未知策略 {name!r}，可选 {sorted(POLICIES)}")
    return POLICIES[name](scenario)
