"""内置场景：单场景演示与对比实验矩阵。

矩阵覆盖两类耦合关系与三类信号故障：
- shared-* ：实例依赖共享设备，整域断电维护
- batch-*  ：需要保持一批主机在线（K 冗余），分批波次维护
- disconnect / flaky：带外本来就断线 / 链路抖动
- slow / legacy：某些机型延迟更长、关机悬挂
"""

from __future__ import annotations

from .model import DomainSpec, HostSpec, Scenario


def _h(hid: str, model: str = "standard", bmc: str = "connected",
       stuck: bool | None = None) -> HostSpec:
    return HostSpec(id=hid, model=model, bmc_mode=bmc, stuck=stuck)


def demo_scenario(seed: int = 7) -> Scenario:
    """脚本化的丰富演示场景：三个故障域分别展示不同情况。

    rack-a 共享设备域：含慢带外机型与脚本化关机悬挂机型（展示
        PROC_EXITED_POWER_ON → 期限判定 → BMC 强制断电 → 核对确认）。
    rack-b 在线批域：8 台、K=5，每波最多 3 台，含一台 flaky BMC。
    rack-c 共享设备域：含一台 bmc=offline 的主机（展示预检识别断线并阻断）。
    """
    rack_a = DomainSpec(
        id="rack-a", mode="shared",
        shared_device="SD-rack-a-存储柜",
        host_service_s=9.0, shared_service_s=14.0,
        hosts=[
            _h("a1", "fast"),
            _h("a2", "standard"),
            _h("a3", "slow-bmc"),
            _h("a4", "legacy", stuck=True),   # 脚本化：OS 退出后电源不断
        ],
    )
    rack_b = DomainSpec(
        id="rack-b", mode="batch", min_online=5,
        host_service_s=8.0,
        hosts=[
            _h("b1", "fast"), _h("b2", "fast"),
            _h("b3", "standard"), _h("b4", "standard"),
            _h("b5", "standard"), _h("b6", "slow-bmc"),
            _h("b7", "legacy", stuck=False),
            _h("b8", "standard", bmc="flaky"),
        ],
    )
    rack_c = DomainSpec(
        id="rack-c", mode="shared",
        shared_device="SD-rack-c-机柜PDU",
        host_service_s=9.0, shared_service_s=12.0,
        hosts=[
            _h("c1", "standard"),
            _h("c2", "slow-bmc"),
            _h("c3", "standard", bmc="offline"),   # 带外本来就断线
        ],
    )
    return Scenario(
        name="demo-fleet",
        group="demo",
        seed=seed,
        description="脚本化演示：慢机型 / 关机悬挂 / 抖动 / 带外断线",
        domains=[rack_a, rack_b, rack_c],
        horizon_s=900.0,
    )


def diagnose_showcase_scenario() -> Scenario:
    """仅供 `powerfleet diagnose` 使用的最小场景（分类器脚本演示不跑全流程）。"""
    return Scenario(
        name="diagnose-showcase",
        group="diagnose",
        seed=1,
        domains=[DomainSpec(id="d0", mode="batch", min_online=0,
                            hosts=[_h("d0-1", "slow-bmc")])],
        horizon_s=100.0,
    )


def matrix_scenarios(seeds: tuple[int, ...] = (1, 2, 3, 4, 5)) -> list[Scenario]:
    """生成对比矩阵：每个分组 × 每个随机种子一个场景。

    同一种子下两种策略运行的是同一个预采样机群（见 simulator.World）。
    """
    scenarios: list[Scenario] = []

    def add(group: str, desc: str, domains: list[DomainSpec]) -> None:
        for seed in seeds:
            scenarios.append(Scenario(
                name=f"{group}-s{seed}", group=group, seed=seed,
                description=desc, domains=domains, horizon_s=1200.0,
            ))

    # 1) 共享设备 + 快速/标准机型：基线有序场景
    add("shared-fast", "共享设备域，机型延迟小且有序到达", [
        DomainSpec(id="SA", mode="shared", shared_device="SD-SA",
                   hosts=[_h(f"sa{i}", m) for i, m in enumerate(
                       ["fast", "fast", "standard", "standard", "fast", "standard"])]),
    ])

    # 2) 共享设备 + 慢带外 / 悬挂机型：延迟压力
    add("shared-slow", "共享设备域，含慢带外与关机悬挂机型", [
        DomainSpec(id="SB", mode="shared", shared_device="SD-SB",
                   host_service_s=10.0, shared_service_s=16.0,
                   hosts=[
                       _h("sb1", "standard"), _h("sb2", "standard"),
                       _h("sb3", "slow-bmc"), _h("sb4", "slow-bmc"),
                       _h("sb5", "slow-bmc"), _h("sb6", "legacy"),
                   ]),
    ])

    # 3) 在线批 + 常规机型：K 冗余分批
    add("batch-normal", "在线批 8 台、K=5，每波最多 3 台", [
        DomainSpec(id="BA", mode="batch", min_online=5, host_service_s=8.0,
                   hosts=[_h(f"ba{i}", m) for i, m in enumerate(
                       ["fast", "fast", "standard", "standard", "standard",
                        "fast", "standard", "standard"])]),
    ])

    # 4) 在线批 + 慢机型：波次核对代价
    add("batch-slow", "在线批 8 台、K=4，含慢带外/悬挂/抖动", [
        DomainSpec(id="BB", mode="batch", min_online=4, host_service_s=9.0,
                   hosts=[
                       _h("bb1", "slow-bmc"), _h("bb2", "slow-bmc"),
                       _h("bb3", "standard"), _h("bb4", "standard"),
                       _h("bb5", "legacy"), _h("bb6", "legacy", stuck=False),
                       _h("bb7", "fast"), _h("bb8", "standard", bmc="flaky"),
                   ]),
    ])

    # 5) 带外断线：D 应预检阻断，H 盲目推进
    add("bmc-disconnect", "共享域含 2 台带外本来断线的主机", [
        DomainSpec(id="SC", mode="shared", shared_device="SD-SC",
                   host_service_s=9.0, shared_service_s=14.0,
                   hosts=[
                       _h("sc1", "standard"), _h("sc2", "fast"),
                       _h("sc3", "slow-bmc"),
                       _h("sc4", "standard", bmc="offline"),
                       _h("sc5", "slow-bmc", bmc="offline"),
                       _h("sc6", "standard"),
                   ]),
    ])

    # 6) 链路抖动 + 报告滞后：区分滞后与断线
    add("bmc-flaky", "共享域含 2 台周期性抖动的带外链路", [
        DomainSpec(id="SD", mode="shared", shared_device="SD-SD",
                   hosts=[
                       _h("sd1", "standard"), _h("sd2", "slow-bmc"),
                       _h("sd3", "legacy"), _h("sd4", "standard", bmc="flaky"),
                       _h("sd5", "slow-bmc", bmc="flaky"),
                   ]),
    ])

    # 7) 混合舰队：一个共享慢域 + 一个在线批慢域
    add("mixed-fleet", "混合舰队：共享慢域 + 在线批慢域", [
        DomainSpec(id="SE", mode="shared", shared_device="SD-SE",
                   host_service_s=10.0, shared_service_s=16.0,
                   hosts=[
                       _h("se1", "standard"), _h("se2", "slow-bmc"),
                       _h("se3", "slow-bmc"), _h("se4", "legacy"),
                   ]),
        DomainSpec(id="BF", mode="batch", min_online=3, host_service_s=8.0,
                   hosts=[
                       _h("bf1", "fast"), _h("bf2", "standard"),
                       _h("bf3", "slow-bmc"), _h("bf4", "standard"),
                       _h("bf5", "legacy"), _h("bf6", "fast"),
                   ]),
    ])

    return scenarios


SCENARIO_FACTORIES = {
    "demo": demo_scenario,
}


def get_named_scenario(name: str, seed: int | None = None) -> Scenario:
    if name == "demo":
        return demo_scenario(seed=seed if seed is not None else 7)
    raise KeyError(
        f"未知内置场景 {name!r}；可用：demo（对比矩阵由 compare 命令自动生成）"
    )
