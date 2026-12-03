"""powerfleet 命令行入口。

子命令
------
demo       运行脚本化演示舰队，打印双策略时间线与指标对比，并落盘完整 trace
diagnose   对三类状态识别做脚本化判定演示
run        运行单个场景 × 单个策略，输出指标（可选 --json / --trace）
compare    运行完整矩阵，生成 comparison.json/csv、SVG 图表与 REPORT.md
scenarios  列出内置场景分组
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from . import __version__
from .diagnose import LABEL_CN, classify_off_gate, classify_preflight
from .engine import run_simulation
from .experiment import GROUP_TITLES, run_matrix
from .model import get_profile
from .report import write_outputs
from .scenarios import demo_scenario, get_named_scenario, matrix_scenarios


LEVEL_TAG = {"info": "INFO ", "ok": " OK  ", "warn": "WARN ", "critical": "CRIT "}


def _print_trace(result, limit: Optional[int] = None) -> None:
    lines = result.trace
    if limit:
        lines = lines[-limit:]
    for rec in lines:
        tag = LEVEL_TAG.get(rec.get("level", "info"), "INFO ")
        print(f"  {rec['t']:7.1f}s [{tag}] {rec['text']}")


def _print_metrics(result) -> None:
    r = result.to_row()
    print(f"  状态={r['status']}  结束时刻={r['finished_at']}s  "
          f"波次 {r['waves_done']}/{r['waves_total']} 完成 / "
          f"{r['waves_blocked']} 阻断")
    print(f"  维护时长(makespan)      : {r['finished_at']} s")
    print(f"  误操作窗口合计(exposure): {r['exposure_s']} s  "
          f"(最大单作业 {r['max_window_s']}s)")
    print(f"  不安全作业启动          : {r['unsafe_starts']} 次")
    print(f"  无BMC确认作业           : {r['unverified_starts']} 个")
    print(f"  上电未确认主机          : {r['on_unverified']} 台")
    print(f"  结束时仍断电主机        : {r['final_unpowered']} 台 "
          f"{result.final_unpowered}")
    print(f"  BMC强制断电             : {r['force_off_count']} 次  "
          f"轮询 {r['poll_count']} 次")
    if result.blocked_waves:
        for b in result.blocked_waves:
            print(f"  ✋ 阻断波次 {b['wave']} @{b['t']}s: {b['reason']}")


# ---------------------------------------------------------------------------
# demo
# ---------------------------------------------------------------------------

def cmd_demo(args) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    sc = demo_scenario(seed=args.seed)
    print("=" * 78)
    print("powerfleet 演示舰队 demo-fleet")
    print("=" * 78)
    for d in sc.domains:
        kind = "共享设备域" if d.mode == "shared" else f"在线批域(K={d.min_online})"
        models = ", ".join(f"{h.id}:{h.model}" +
                           (f"/BMC={h.bmc_mode}" if h.bmc_mode != "connected" else "")
                           + ("/卡关机" if h.stuck else "")
                           for h in d.hosts)
        print(f"  [{d.id}] {kind} 共享设备={d.shared_device or '-'}")
        print(f"      {models}")
    print()

    policies = ["host_receipt", "domain_reconcile"] if args.policy == "both" \
        else [args.policy]
    results = {}
    for p in policies:
        res = run_simulation(sc, p)
        results[p] = res
        (out_dir / f"demo_trace_{p}.txt").write_text(
            "\n".join(f"{r['t']:7.1f}s [{r['level']:>7}] {r['text']}"
                      for r in res.trace), encoding="utf-8")
        print("-" * 78)
        print(f"策略：{res.policy_cn}（{p}）")
        print("-" * 78)
        _print_metrics(res)
        print()

    if args.policy in ("both", "domain_reconcile"):
        print("=" * 78)
        print("故障域核对策略时间线（关键识别与闸门动作）")
        print("=" * 78)
        _print_trace(results["domain_reconcile"], limit=args.trace_limit)
        print()
        print(f"完整时间线已写入 {out_dir / 'demo_trace_domain_reconcile.txt'}")
        print(f"主机回执策略时间线已写入 {out_dir / 'demo_trace_host_receipt.txt'}")
    return 0


# ---------------------------------------------------------------------------
# diagnose
# ---------------------------------------------------------------------------

def _view(os_events=None, reports=None, polls=None) -> dict:
    return {"os_events": os_events or [], "bmc_reports": reports or [],
            "poll_results": {i + 1: p for i, p in enumerate(polls or [])}}


def cmd_diagnose(args) -> int:
    print("=" * 78)
    print("执行下一步前的三类状态识别 —— 脚本化判定演示")
    print("=" * 78)

    cases = []

    # 案例 1：进程已退出，机器仍在正常断电尾延迟窗口
    v1 = _view(
        os_events=[{"kind": "PROC_EXITED", "t": 4.0}],
        polls=[{"pid": 1, "ok": True, "t": 5.6, "state": "on",
                "observed_at": 5.6}])
    cases.append(("案例1 进程已退出但机器未关（慢机型窗口内）",
                  classify_off_gate(6.0, get_profile("slow-bmc"), v1,
                                    shutdown_t=0.5)))

    # 案例 2：超过机型期限仍 On → 关机悬挂
    v2 = _view(
        os_events=[{"kind": "PROC_EXITED", "t": 6.0}],
        polls=[{"pid": 1, "ok": True, "t": 19.5, "state": "on",
                "observed_at": 19.5}])
    cases.append(("案例2 关机悬挂（超期限仍通电）→ 强制断电",
                  classify_off_gate(20.0, get_profile("legacy"), v2,
                                    shutdown_t=2.0)))

    # 案例 3a：报告滞后（通道可达，Off 报告在途）
    v3a = _view(reports=[{"seq": 1, "state": "on", "t_state": 0.2,
                          "t_recv": 4.6, "lag": 4.4}])
    cases.append(("案例3a 报告滞后（Off 状态证据在途，通道可达）",
                  classify_off_gate(5.0, get_profile("standard"), v3a,
                                    shutdown_t=0.0)))

    # 案例 3b：滞后的 Off 报告最终到达并对账
    v3b = _view(
        os_events=[{"kind": "PROC_EXITED", "t": 2.0}],
        reports=[{"seq": 1, "state": "off", "t_state": 3.0,
                  "t_recv": 9.0, "lag": 6.0}])
    cases.append(("案例3b 滞后 Off 报告到达（接收−状态=6s）→ 对账放行",
                  classify_off_gate(9.2, get_profile("standard"), v3b,
                                    shutdown_t=0.0)))

    # 案例 4：本来就断线（连续轮询超时）
    v4 = _view(polls=[{"pid": 1, "ok": False, "t": 3.0, "error": "timeout"},
                      {"pid": 2, "ok": False, "t": 6.2, "error": "timeout"}])
    cases.append(("案例4 带外本来就断线（连续 2 次超时）",
                  classify_preflight(7.0, get_profile("standard"), v4)))

    action_cn = {"proceed": "放行下一步", "wait": "继续等待/轮询",
                 "poll": "继续轮询取证", "force_off": "BMC 强制断电",
                 "block": "阻断故障域并升级"}
    for title, d in cases:
        print(f"\n■ {title}")
        print(f"  判定标签 : {d.label}（{LABEL_CN.get(d.label, d.label)}）"
              f"  严重度={d.severity}")
        print(f"  建议动作 : {action_cn.get(d.action, d.action)}")
        print(f"  依据     : {d.reason}")
    print("\n说明：识别器只使用策略可见的通道观测与机型期限，不读取仿真地面真值；")
    print("完整舰队中这些判定由 DomainReconcilePolicy 在每个闸门持续执行，")
    print("并用地面真值在 output/comparison.json 的 audit_checks 中回算正确率。")
    return 0


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def cmd_run(args) -> int:
    sc = get_named_scenario(args.scenario, seed=args.seed)
    res = run_simulation(sc, args.policy, seed=args.seed)
    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"场景 {sc.name}（{sc.group}）× 策略 {res.policy_cn}")
    _print_metrics(res)
    if args.trace:
        print("\n时间线：")
        _print_trace(res)
    return 0


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------

def cmd_scenarios(args) -> int:
    print("内置演示场景：")
    print("  demo            脚本化三故障域（慢机型/悬挂/抖动/断线）")
    print("\n对比矩阵分组（compare 命令按种子展开）：")
    for g, title in GROUP_TITLES.items():
        if g == "demo":
            continue
        print(f"  {g:<16} {title}")
    print(f"\n矩阵场景总数：{len(matrix_scenarios((1,2,3,4,5)))} "
          f"（7 组 × 5 种子；compare --seeds 可调整）")
    return 0


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------

def cmd_compare(args) -> int:
    seeds = tuple(args.seeds or [1, 2, 3, 4, 5])
    out_dir = Path(args.out)
    print(f"运行对比矩阵：{len(matrix_scenarios(seeds))} 个场景 × 2 策略 "
          f"= {2 * len(matrix_scenarios(seeds))} 次仿真，种子 {seeds}")
    matrix = run_matrix(seeds=seeds, verbose=not args.quiet)
    paths = write_outputs(matrix, out_dir)
    print("\n" + "=" * 96)
    print(f"{'场景组':<22}{'策略':<14}{'状态':<10}{'时长s':>8}{'窗口s':>9}"
          f"{'不安全':>7}{'未确认':>7}{'阻断波':>7}{'强断电':>7}")
    print("-" * 96)
    for a in matrix.agg:
        status = (f"完成{a['n_completed']}/阻断{a['n_blocked']}"
                  if a["n_blocked"] else f"完成{a['n_completed']}")
        print(f"{a['group_cn']:<20}{a['policy_cn']:<14}{status:<12}"
              f"{a['makespan_mean']:>8.1f}{a['exposure_mean']:>9.1f}"
              f"{a['unsafe_starts_sum']:>7}{a['unverified_starts_sum']:>7}"
              f"{a['blocked_waves_sum']:>7}{a['force_off_sum']:>7}")
    print("-" * 96)
    print("产物：")
    for name, p in paths.items():
        print(f"  {name:<12} {p}")
    print(f"\n报告：{paths['report']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="powerfleet",
        description="本地模拟机群电源维护工具：主机回执推进 vs 故障域核对推进对比")
    parser.add_argument("--version", action="version", version=f"powerfleet {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行脚本化演示舰队")
    p_demo.add_argument("--seed", type=int, default=7)
    p_demo.add_argument("--policy", choices=["both", "host_receipt", "domain_reconcile"],
                        default="both")
    p_demo.add_argument("--trace-limit", type=int, default=80)
    p_demo.add_argument("--out", default="output")
    p_demo.set_defaults(func=cmd_demo)

    p_diag = sub.add_parser("diagnose", help="三类状态识别判定演示")
    p_diag.set_defaults(func=cmd_diagnose)

    p_run = sub.add_parser("run", help="运行单个场景×策略")
    p_run.add_argument("--scenario", default="demo")
    p_run.add_argument("--policy", choices=["host_receipt", "domain_reconcile"],
                       default="domain_reconcile")
    p_run.add_argument("--seed", type=int, default=None)
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("--trace", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_sc = sub.add_parser("scenarios", help="列出场景分组")
    p_sc.set_defaults(func=cmd_scenarios)

    p_cmp = sub.add_parser("compare", help="运行矩阵对比并生成报告/图表")
    p_cmp.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3, 4, 5])
    p_cmp.add_argument("--out", default="output")
    p_cmp.add_argument("--quiet", action="store_true")
    p_cmp.set_defaults(func=cmd_compare)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
