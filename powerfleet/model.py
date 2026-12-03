"""数据模型：机型延迟剖面、主机、故障域与维护场景。

所有时间单位均为秒（仿真时间）。延迟分布在场景构建时按固定种子
预采样为每台主机的 ``HostTiming``，保证两种策略面对**完全相同**的
机群世界，对比才公平。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# 机型剖面
# ---------------------------------------------------------------------------

def U(a: float, b: float) -> Callable[[random.Random], float]:
    """均匀分布延迟采样器。"""
    return lambda rng: rng.uniform(a, b)


def MIX(p: float, fast: Callable[[random.Random], float],
        slow: Callable[[random.Random], float]) -> Callable[[random.Random], float]:
    """以概率 p 取长尾慢分支（用于某些机型的长延迟尾巴）。"""
    def _sample(rng: random.Random) -> float:
        return slow(rng) if rng.random() < p else fast(rng)
    return _sample


@dataclass(frozen=True)
class ModelProfile:
    """一类机型的双通道时间行为与识别器使用的期限。

    时间线（一次 OS 优雅关机）::

        关机命令 t0
          ├─ drain 后：OS 代理发出 PROC_EXITED 关机回执（业务/维护进程已退出）
          │     └─ 再经过 tail：主板真正切断电源（rail ON→OFF）
          │            └─ bmc_state_delay：BMC 传感器/缓存更新为 Off
          │                   └─ report_delay：BMC 状态报告送达工具（可能乱序/滞后）
          └─ stuck_prob：该机型关机悬挂——OS 已退出但 rail 一直 On，
                         必须由 BMC 强制断电才能关闭
    """

    key: str
    label: str
    drain: Callable[[random.Random], float]          # 关机命令 → OS PROC_EXITED 回执
    tail: Callable[[random.Random], float]           # OS 回执 → 真实断电
    stuck_prob: float                                # 关机悬挂概率
    bmc_state_delay: Callable[[random.Random], float]  # 真实断电 → BMC 可读到新状态
    report_delay: Callable[[random.Random], float]   # BMC 状态更新 → 报告到达工具
    poll_rtt: Callable[[random.Random], float]       # BMC 轮询往返
    poll_timeout: float                             # BMC 轮询超时
    power_on_act: Callable[[random.Random], float]   # BMC 上电命令 → 真实通电
    boot: Callable[[random.Random], float]           # 通电 → OS 启动完成回执
    # —— 识别器 / 策略使用的模型感知期限 ——
    off_after_ack_deadline: float = 12.0
    """OS 回执到达后，超过该秒数仍读到 BMC On，则怀疑关机悬挂。"""
    force_confirm_window: float = 12.0
    """BMC 强制断电命令后，等待 Off 确认的最长时间。"""
    report_lag_warn: float = 3.0
    """报告 ``接收时刻 - 状态时刻`` 超过该值即判定报告滞后。"""
    on_confirm_timeout: float = 40.0
    """上电后等待 BMC On 确认的超时（基线策略也会用）。"""


MODEL_PROFILES: dict[str, ModelProfile] = {
    "fast": ModelProfile(
        key="fast",
        label="新一代机型 (fast)",
        drain=U(0.5, 1.0),
        tail=U(0.3, 0.8),
        stuck_prob=0.0,
        bmc_state_delay=U(0.3, 0.9),
        report_delay=U(0.2, 0.6),
        poll_rtt=U(0.15, 0.4),
        poll_timeout=2.0,
        power_on_act=U(0.4, 1.0),
        boot=U(2.5, 4.5),
        off_after_ack_deadline=5.0,
        force_confirm_window=6.0,
        report_lag_warn=1.5,
        on_confirm_timeout=20.0,
    ),
    "standard": ModelProfile(
        key="standard",
        label="标准机型 (standard)",
        drain=U(1.0, 2.4),
        tail=U(0.8, 2.0),
        stuck_prob=0.0,
        bmc_state_delay=U(0.5, 1.4),
        report_delay=U(0.3, 0.9),
        poll_rtt=U(0.2, 0.6),
        poll_timeout=3.0,
        power_on_act=U(0.6, 1.6),
        boot=U(3.0, 6.0),
        off_after_ack_deadline=8.0,
        force_confirm_window=8.0,
        report_lag_warn=2.0,
        on_confirm_timeout=30.0,
    ),
    "slow-bmc": ModelProfile(
        key="slow-bmc",
        label="慢带外老机型 (slow-bmc)",
        drain=U(1.5, 3.0),
        tail=U(1.0, 2.6),
        stuck_prob=0.05,
        # 25% 概率出现 9~16s 的超长 BMC 状态延迟（某些机型延迟更长）
        bmc_state_delay=MIX(0.25, U(3.0, 6.0), U(9.0, 16.0)),
        report_delay=U(0.5, 2.2),
        poll_rtt=U(0.4, 1.3),
        poll_timeout=4.0,
        power_on_act=U(1.0, 2.6),
        boot=U(5.0, 9.0),
        off_after_ack_deadline=26.0,
        force_confirm_window=22.0,
        report_lag_warn=4.0,
        on_confirm_timeout=45.0,
    ),
    "legacy": ModelProfile(
        key="legacy",
        label=" legacy 关机悬挂机型 (legacy)",
        drain=U(2.0, 4.0),
        tail=U(2.0, 5.0),
        stuck_prob=0.40,  # 高概率 OS 退出后电源不断
        bmc_state_delay=U(1.0, 2.6),
        report_delay=U(0.8, 2.2),
        poll_rtt=U(0.3, 0.9),
        poll_timeout=3.0,
        power_on_act=U(1.0, 2.2),
        boot=U(6.0, 10.0),
        off_after_ack_deadline=14.0,
        force_confirm_window=12.0,
        report_lag_warn=3.0,
        on_confirm_timeout=45.0,
    ),
}


def get_profile(model: str) -> ModelProfile:
    try:
        return MODEL_PROFILES[model]
    except KeyError as exc:
        raise ValueError(f"未知机型 {model!r}，可选：{sorted(MODEL_PROFILES)}") from exc


# ---------------------------------------------------------------------------
# 舰队 / 场景
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HostSpec:
    """一台模拟主机。

    bmc_mode:
        connected —— 带外管理器始终可达，报告按机型延迟到达
        offline   —— 带外链路本来就断线（整个任务周期不可达）
        flaky     —— 带外链路周期性通断（抖动 / 间歇断线）
    stuck: 脚本化覆盖关机悬挂行为（None 表示按机型概率预采样）。
    """

    id: str
    model: str = "standard"
    bmc_mode: str = "connected"
    stuck: Optional[bool] = None

    def __post_init__(self) -> None:
        if self.bmc_mode not in ("connected", "offline", "flaky"):
            raise ValueError(f"{self.id}: 非法 bmc_mode={self.bmc_mode}")
        get_profile(self.model)  # 尽早校验


@dataclass(frozen=True)
class DomainSpec:
    """一个故障域（机架 / PDU 回路 / 共享设备域）。

    mode="shared":
        域内实例依赖同一共享设备（共享存储 / 交换机 / PDU），维护共享设备
        要求整域主机全部断电，按**整域波次**推进。
    mode="batch":
        域内运行需要保持一批在线的冗余服务，``min_online=K`` 规定任何时刻
        至少 K 台在线；每波最多 ``n-K`` 台同时下电维护。
    """

    id: str
    hosts: list[HostSpec] = field(default_factory=list)
    mode: str = "batch"
    min_online: int = 0
    shared_device: Optional[str] = None
    host_service_s: float = 9.0
    shared_service_s: float = 14.0

    def __post_init__(self) -> None:
        if self.mode not in ("shared", "batch"):
            raise ValueError(f"{self.id}: 非法 mode={self.mode}")
        if not self.hosts:
            raise ValueError(f"故障域 {self.id} 没有主机")
        n = len(self.hosts)
        if self.mode == "batch" and not (0 <= self.min_online < n):
            raise ValueError(
                f"{self.id}: batch 域要求 0 <= min_online({self.min_online}) < n({n})"
            )
        if self.mode == "shared" and self.shared_device is None:
            object.__setattr__(self, "shared_device", f"SD-{self.id}")

    @property
    def wave_size(self) -> int:
        """batch 域单波最大同时下电台数。"""
        if self.mode == "shared":
            return len(self.hosts)
        return max(1, len(self.hosts) - self.min_online)


@dataclass(frozen=True)
class Scenario:
    """一次完整的维护演练场景。"""

    name: str
    domains: list[DomainSpec]
    seed: int = 42
    horizon_s: float = 1200.0
    tick_s: float = 0.5
    group: str = ""
    description: str = ""

    def host_ids(self) -> list[str]:
        return [h.id for d in self.domains for h in d.hosts]

    def domain_of(self, host_id: str) -> DomainSpec:
        for d in self.domains:
            for h in d.hosts:
                if h.id == host_id:
                    return d
        raise KeyError(host_id)
