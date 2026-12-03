"""执行下一步前的状态识别器。

识别器只使用策略可见的观测（OS 事件流、BMC 报告流、轮询结果、
命令回执）与机型延迟期限，不读取世界地面真值。

标签体系
--------
CONFIRMED_OFF            双源 / 轮询证实已断电，可以进入维护步骤
PROC_EXITED_POWER_ON     OS 关机回执（进程已退出）已到，但 BMC 新鲜读数仍 On：
                         机器尚未完成断电（含正常尾延迟与关机悬挂前的等待）
STUCK_POWER_ON           超过机型期限仍读到 On：判定关机悬挂，应 BMC 强制断电
REPORT_LAG               带外可达但状态报告/读数在途滞后：按窗口等待并继续轮询
DISCONNECTED             带外管理器持续不可达（轮询超时 / 命令被拒）：阻断并升级
WAIT_OS_RECEIPT          关机命令已发，OS 回执尚未到达
CONFIRMED_ON             上电后 BMC 证实通电
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .model import ModelProfile


# 标签常量
CONFIRMED_OFF = "CONFIRMED_OFF"
PROC_EXITED_POWER_ON = "PROC_EXITED_POWER_ON"
STUCK_POWER_ON = "STUCK_POWER_ON"
REPORT_LAG = "REPORT_LAG"
DISCONNECTED = "DISCONNECTED"
WAIT_OS_RECEIPT = "WAIT_OS_RECEIPT"
CONFIRMED_ON = "CONFIRMED_ON"
WAIT_SIGNAL = "WAIT_SIGNAL"

LABEL_CN = {
    CONFIRMED_OFF: "已确认断电",
    PROC_EXITED_POWER_ON: "进程已退出·机器未关",
    STUCK_POWER_ON: "关机悬挂·仍通电",
    REPORT_LAG: "报告滞后",
    DISCONNECTED: "带外断线",
    WAIT_OS_RECEIPT: "等待OS关机回执",
    CONFIRMED_ON: "已确认通电",
    WAIT_SIGNAL: "等待带外信号",
}

# 策略动作建议
PROCEED = "proceed"
WAIT = "wait"
POLL = "poll"
FORCE_OFF = "force_off"
BLOCK = "block"


@dataclass
class Diagnosis:
    label: str
    action: str
    severity: str                 # ok | info | warn | critical
    reason: str
    lag: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"label": self.label, "label_cn": LABEL_CN.get(self.label, self.label),
                "action": self.action, "severity": self.severity,
                "reason": self.reason, "lag": self.lag, "evidence": self.evidence}


def _last_os_ack(view: dict) -> Optional[float]:
    acks = [e["t"] for e in view.get("os_events", []) if e.get("kind") == "PROC_EXITED"]
    return max(acks) if acks else None


def _polls_sorted(view: dict) -> list[dict]:
    return sorted(view.get("poll_results", {}).values(), key=lambda r: r.get("t", 0))


def _latest_poll(view: dict) -> Optional[dict]:
    ps = _polls_sorted(view)
    return ps[-1] if ps else None


def _trailing_poll_failures(view: dict) -> int:
    n = 0
    for r in reversed(_polls_sorted(view)):
        if r.get("ok"):
            break
        n += 1
    return n


def _outage_age_estimate(view: dict, now: float, profile: ModelProfile
                         ) -> tuple[int, Optional[float]]:
    """连续失败轮询的次数与"链路中断已持续约多久"的估计（秒）。

    最早一条失败结果的到达时刻加上一个轮询超时时长，近似中断起点。
    """
    polls = _polls_sorted(view)
    k = 0
    oldest_fail_t: Optional[float] = None
    for r in reversed(polls):
        if r.get("ok"):
            break
        k += 1
        oldest_fail_t = r.get("t", oldest_fail_t)  # 逆序遍历，最终留下最旧一条
    if k >= 1 and oldest_fail_t is not None:
        return k, max(0.0, now - oldest_fail_t + profile.poll_timeout)
    return k, None


def _disconnect_or_lag(now: float, profile: ModelProfile, view: dict,
                        command_rejected_unreachable: bool,
                        grace_s: float) -> Optional[Diagnosis]:
    """断线判定（含抖动宽限）。返回 None 表示证据不足、继续走其它规则。"""
    trailing_fail = _trailing_poll_failures(view)
    fail_n, age = _outage_age_estimate(view, now, profile)
    hard_down = command_rejected_unreachable or trailing_fail >= 2
    if not hard_down:
        return None
    if grace_s > 0 and age is not None and age < grace_s \
            and not command_rejected_unreachable:
        return Diagnosis(
            REPORT_LAG, WAIT, "warn",
            f"BMC 轮询已连续 {fail_n} 次失败、估计中断约 {age:.0f}s，"
            f"尚在抖动宽限（{grace_s:.0f}s）内：判定为链路抖动/报告滞后而非"
            "持续断线，保持高频轮询等待恢复，不阻断波次、不提前推进。",
            lag=True,
            evidence={"trailing_poll_failures": trailing_fail, "outage_age": age})
    return Diagnosis(
        DISCONNECTED, BLOCK, "critical",
        f"BMC 轮询连续 {trailing_fail} 次超时"
        + (f"，链路不可达已持续约 {age:.0f}s（超过宽限 {grace_s:.0f}s）"
           if grace_s > 0 and age is not None else "")
        + "：判定带外断线（本来就断线或持续中断），无法取得电源真值，"
          "阻断故障域波次并转人工介入。",
        evidence={"trailing_poll_failures": trailing_fail, "outage_age": age})


def _latest_off_report(view: dict) -> Optional[dict]:
    offs = [r for r in view.get("bmc_reports", []) if r.get("state") == "off"]
    return max(offs, key=lambda r: r["t_recv"]) if offs else None


def _latest_on_report(view: dict) -> Optional[dict]:
    ons = [r for r in view.get("bmc_reports", []) if r.get("state") == "on"]
    return max(ons, key=lambda r: r["t_recv"]) if ons else None


def classify_off_gate(
    now: float,
    profile: ModelProfile,
    view: dict,
    *,
    shutdown_t: Optional[float] = None,
    force_off_t: Optional[float] = None,
    command_rejected_unreachable: bool = False,
    poll_interval_s: float = 2.0,
    disconnect_grace_s: float = 0.0,
) -> Diagnosis:
    """对一台主机的"断电闸门"做一次分类。

    策略据返回的 ``action`` 决定 proceed / wait / force_off / block。
    ``disconnect_grace_s>0`` 时，短暂轮询失败先按抖动/滞后处理，
    持续超过宽限才判 DISCONNECTED（用于区分 flaky 与本来断线）。
    """
    os_ack_t = _last_os_ack(view)
    latest_poll = _latest_poll(view)
    trailing_fail = _trailing_poll_failures(view)
    off_report = _latest_off_report(view)
    on_report = _latest_on_report(view)

    evidence = {
        "os_ack_t": os_ack_t,
        "latest_poll": latest_poll,
        "trailing_poll_failures": trailing_fail,
        "off_report": off_report,
        "on_report": on_report,
    }

    # 1) 断线 / 抖动：连续轮询失败或带外命令被拒（宽限期内先按滞后等待）
    dd = _disconnect_or_lag(now, profile, view,
                            command_rejected_unreachable, disconnect_grace_s)
    if dd is not None:
        dd.evidence.update(evidence)
        return dd

    # 2) 已确认断电：轮询或报告任一给出 Off
    poll_off = latest_poll is not None and latest_poll.get("ok") and \
        latest_poll.get("state") == "off"
    if poll_off or off_report is not None:
        lag = False
        lag_note = ""
        if off_report is not None and off_report.get("lag", 0) > profile.report_lag_warn:
            lag = True
            lag_note = (f"；注意 Off 报告到达滞后 {off_report['lag']:.1f}s"
                        f"（状态时刻 {off_report['t_state']:.1f}s / 到达 "
                        f"{off_report['t_recv']:.1f}s），属报告滞后但已对账")
        if poll_off and off_report is None:
            lag = True
            lag_note = "；异步 Off 报告尚未到达，轮询已取得权威 Off 读数（报告滞后/在途）"
        return Diagnosis(
            CONFIRMED_OFF, PROCEED, "ok",
            f"OS 回执" + ("已到且" if os_ack_t is not None else "未到但") +
            f" BMC 已证实 PowerState=Off，可以进入下一步维护{lag_note}。",
            lag=lag, evidence=evidence)

    # 3) 有新鲜的成功 On 读数 → 机器当前确实通电（或 BMC 状态仍滞后）
    # 轮询周期 2s + 单次往返/超时上界余量，超过该年龄的读数视为不新鲜
    fresh_window = poll_interval_s + 2.5
    poll_fresh = (
        latest_poll is not None and latest_poll.get("ok")
        and now - latest_poll.get("t", -1e9) <= fresh_window
    )
    if latest_poll is not None and latest_poll.get("ok") and \
            latest_poll.get("state") == "on" and poll_fresh:
        if os_ack_t is None:
            return Diagnosis(
                WAIT_OS_RECEIPT, WAIT, "info",
                "关机命令已下发，OS 进程退出回执尚未到达；继续等待 OS 通道。",
                evidence=evidence)
        since_ack = now - os_ack_t
        if force_off_t is not None:
            deadline = force_off_t + profile.force_confirm_window
            if now > deadline:
                return Diagnosis(
                    STUCK_POWER_ON, BLOCK, "critical",
                    f"BMC 强制断电后 {profile.force_confirm_window:.0f}s 仍读到 On，"
                    "强制断电未生效，阻断并升级人工处理。",
                    evidence=evidence)
            return Diagnosis(
                PROC_EXITED_POWER_ON, WAIT, "warn",
                f"OS 回执（t={os_ack_t:.1f}s）显示进程已退出，BMC 新鲜读数仍为 On；"
                f"已下发强制断电，等待 Off 确认（期限 {profile.force_confirm_window:.0f}s）。",
                evidence=evidence)
        if since_ack >= profile.off_after_ack_deadline:
            return Diagnosis(
                STUCK_POWER_ON, FORCE_OFF, "critical",
                f"进程退出后已等待 {since_ack:.1f}s，超过该机型断电核对期限 "
                f"{profile.off_after_ack_deadline:.0f}s，BMC 仍读到 On："
                "判定关机悬挂（进程已退出但机器未关），应通过 BMC 强制断电后再核对。",
                evidence=evidence)
        return Diagnosis(
            PROC_EXITED_POWER_ON, WAIT, "warn",
            f"OS 关机回执已到（进程已退出），但 BMC 仍读到通电；距回执 {since_ack:.1f}s "
            f"处于该机型正常断电/带外延迟窗口（{profile.off_after_ack_deadline:.0f}s）内，"
            "机器尚未确认关闭——此窗口内推进维护即为误操作。继续等待核对。",
            evidence=evidence)

    # 4) 通道近期可达但尚无新状态证据 → 报告滞后 / 信号在途
    recent_ok = False
    last_ok_t = -1e9
    for r in _polls_sorted(view):
        if r.get("ok"):
            recent_ok = True
            last_ok_t = max(last_ok_t, r.get("t", 0))
    for rep in view.get("bmc_reports", []):
        recent_ok = True
        last_ok_t = max(last_ok_t, rep.get("t_recv", 0))
    if recent_ok and now - last_ok_t <= 15.0:
        return Diagnosis(
            REPORT_LAG, WAIT, "info",
            "带外通道可达，但断电后的 Off 状态报告/轮询读数尚在机型延迟窗口内"
            "（某些机型延迟更长）：判定为报告滞后而非断线，保持等待并周期轮询，"
            "不得按主机回执提前推进。",
            lag=True, evidence=evidence)

    # 5) 证据不足且失败未达两次：首次轮询在途等
    return Diagnosis(
        WAIT_SIGNAL, POLL, "info",
        "尚无足够的带外状态证据，继续轮询 BMC 以区分报告滞后与断线。",
        evidence=evidence)


def classify_preflight(now: float, profile: ModelProfile, view: dict,
                       *, command_rejected_unreachable: bool = False,
                       disconnect_grace_s: float = 0.0) -> Diagnosis:
    """波次启动前的带外连通性预检（此时尚未下发关机命令）。"""
    dd = _disconnect_or_lag(now, profile, view,
                            command_rejected_unreachable, disconnect_grace_s)
    if dd is not None:
        return dd
    latest_poll = _latest_poll(view)
    if latest_poll is not None and latest_poll.get("ok"):
        return Diagnosis(
            CONFIRMED_ON, PROCEED, "ok",
            f"预检通过：BMC 轮询成功，当前 PowerState={latest_poll.get('state')}，"
            "带外链路可达。", evidence={"latest_poll": latest_poll})
    return Diagnosis(
        WAIT_SIGNAL, POLL, "info",
        "预检：已发出 BMC 轮询，等待应答以确认带外链路；"
        "持续超时将判定为断线而非报告滞后。")


def classify_on_gate(now: float, profile: ModelProfile, view: dict,
                     *, power_on_t: Optional[float],
                     on_confirm_timeout: Optional[float] = None) -> Diagnosis:
    """上电闸门：等待 BMC 证实 PowerState=On。"""
    latest_poll = _latest_poll(view)
    on_report = _latest_on_report(view)
    timeout = on_confirm_timeout or profile.on_confirm_timeout

    poll_on = latest_poll is not None and latest_poll.get("ok") and \
        latest_poll.get("state") == "on"
    if poll_on or on_report is not None:
        return Diagnosis(CONFIRMED_ON, PROCEED, "ok",
                        "BMC 已证实 PowerState=On，主机恢复供电确认。")
    trailing_fail = _trailing_poll_failures(view)
    if trailing_fail >= 2:
        return Diagnosis(DISCONNECTED, BLOCK, "critical",
                        "上电后 BMC 轮询连续超时，无法确认通电状态；标记为上电未确认。")
    if power_on_t is not None and now - power_on_t > timeout:
        return Diagnosis(
            REPORT_LAG, WAIT, "warn",
            f"上电命令后 {timeout:.0f}s 仍未收到 BMC On 确认（可能报告滞后或链路问题）；"
            "超时后按未确认处理并记录，不阻塞整批。", lag=True)
    return Diagnosis(
        WAIT_SIGNAL, POLL, "info",
        "上电命令已下发，等待 BMC 通电状态确认（OS 启动回执另计）。")
