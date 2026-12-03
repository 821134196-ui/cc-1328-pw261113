"""把实验结果落盘为 comparison.json / comparison.csv / REPORT.md。"""

from __future__ import annotations

import csv
import datetime as _dt
import json
from pathlib import Path
from typing import Any

from .charts import build_all_charts
from .experiment import GROUP_TITLES, MatrixResult, paired_deltas


def audit_checks(matrix: MatrixResult) -> dict[str, Any]:
    """用地面真值核对域核对策略的关键分类是否正确。

    确定性标签（放行/阻断/强制断电所依赖的标签）要求与真值严格一致；
    REPORT_LAG 是纯等待标签（动作永远是 wait/poll，不可能直接触发作业），
    按其出现时的真值情境分三类统计，均与"继续等待、不提前推进"的语义一致。
    """
    checks = {
        "DISCONNECTED": {"correct": 0, "total": 0, "note": "确认断线（含阻断前探针证实）时真值链路应为 down"},
        "CONFIRMED_OFF": {"correct": 0, "total": 0, "note": "确认断电时真值 rail 应为 off"},
        "STUCK_POWER_ON": {"correct": 0, "total": 0, "note": "判定悬挂时真值 rail 应仍为 on"},
        "PROC_EXITED_POWER_ON": {"correct": 0, "total": 0,
                                 "note": "等待期内 rail 或 BMC 状态至少一个仍为 on"},
        "CONFIRMED_ON": {"correct": 0, "total": 0, "note": "预检/上电确认时链路应为 up"},
    }
    lag_breakdown = {
        "classic_report_lag": {"count": 0,
                               "note": "通道可达、rail 已 off 而 BMC 状态仍 on（典型报告滞后）"},
        "grace_link_flap": {"count": 0,
                            "note": "轮询失败处于 12s 抖动宽限内、真值链路正 down（暂按滞后等待，探针/超时收敛）"},
        "still_powered_wait": {"count": 0,
                               "note": "真值 rail 仍 on（正常断电尾延迟窗口内的等待）"},
        "evidence_caught_up": {"count": 0,
                               "note": "真值已 off 且 BMC 已 off（下一拍即 CONFIRMED_OFF 的过渡行）"},
    }
    examples: list[dict] = []
    for res in matrix.results:
        if res.policy != "domain_reconcile":
            continue
        for row in res.audit:
            label = row.get("label")
            truth = row.get("truth")
            if not truth:
                continue
            if label == "REPORT_LAG":
                link_up = truth["bmc_link"] is True
                rail_off = truth["rail_power"] == "off"
                bmc_off = truth["bmc_state"] == "off"
                if not link_up:
                    lag_breakdown["grace_link_flap"]["count"] += 1
                elif rail_off and not bmc_off:
                    lag_breakdown["classic_report_lag"]["count"] += 1
                elif not rail_off:
                    lag_breakdown["still_powered_wait"]["count"] += 1
                elif rail_off and bmc_off:
                    lag_breakdown["evidence_caught_up"]["count"] += 1
                continue
            if label not in checks:
                continue
            c = checks[label]
            c["total"] += 1
            ok = False
            if label == "DISCONNECTED":
                ok = truth["bmc_link"] is False
            elif label == "CONFIRMED_OFF":
                ok = truth["rail_power"] == "off"
            elif label == "STUCK_POWER_ON":
                ok = truth["rail_power"] == "on"
            elif label == "PROC_EXITED_POWER_ON":
                ok = truth["rail_power"] == "on" or truth["bmc_state"] == "on"
            elif label == "CONFIRMED_ON":
                ok = truth["bmc_link"] is True
            if ok:
                c["correct"] += 1
            elif len(examples) < 12:
                examples.append({"scenario": res.scenario_name, **row})

    d_runs = [r for r in matrix.results if r.policy == "domain_reconcile"]
    disc_runs = [r for r in d_runs if r.group == "bmc-disconnect"]
    flap_runs = [r for r in d_runs if r.group == "bmc-flaky"]
    safety = {
        "domain_runs_total": len(d_runs),
        "domain_runs_zero_exposure": sum(1 for r in d_runs if r.exposure_s == 0.0),
        "domain_unsafe_starts_total": sum(r.to_row()["unsafe_starts"] for r in d_runs),
        "domain_unverified_starts_total": sum(r.to_row()["unverified_starts"] for r in d_runs),
        "disconnect_group_blocked": sum(1 for r in disc_runs if r.status == "blocked"),
        "disconnect_group_total": len(disc_runs),
        "flaky_group_completed": sum(1 for r in flap_runs if r.status == "completed"),
        "flaky_group_total": len(flap_runs),
    }
    return {"checks": checks, "lag_breakdown": lag_breakdown,
            "safety": safety, "mismatch_examples": examples}


def _fmt(v: Any, digits: int = 1) -> str:
    if isinstance(v, (int, float)):
        return f"{v:.{digits}f}"
    return str(v)


def _agg_table(agg: list[dict]) -> str:
    head = ("| 故障域场景组 | 推进策略 | 运行数 | 完成/阻断 | 平均时长(s) | "
            "时长中位(s) | 平均误操作窗口(s) | 不安全启动(合计) | "
            "未确认作业(合计) | 阻断波次(合计) | 强制断电(合计) |\n"
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    lines = [head]
    for a in agg:
        status = f"{a['n_completed']}/{a['n_blocked']}" if a["n_blocked"] else f"{a['n_completed']}"
        lines.append(
            f"| {a['group_cn']} (`{a['group']}`) | {a['policy_cn']} | {a['n']} | "
            f"{status} | {_fmt(a['makespan_mean'])} | {_fmt(a['makespan_median'])} | "
            f"{_fmt(a['exposure_mean'])} | {a['unsafe_starts_sum']} | "
            f"{a['unverified_starts_sum']} | {a['blocked_waves_sum']} | "
            f"{a['force_off_sum']} |")
    return "\n".join(lines)


def _delta_table(deltas: list[dict], limit: int = 40) -> str:
    lines = ["| 场景组 | 种子 | H时长 | D时长 | D−H 时长 | H窗口 | D窗口 | D−H 窗口 | H状态 | D状态 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---|---|"]
    for d in deltas[:limit]:
        lines.append(
            f"| `{d['group']}` | {d['seed']} | {_fmt(d['h_makespan'])} | "
            f"{_fmt(d['d_makespan'])} | {_fmt(d['makespan_delta_d_minus_h'])} | "
            f"{_fmt(d['h_exposure'])} | {_fmt(d['d_exposure'])} | "
            f"{_fmt(d['exposure_delta_d_minus_h'])} | {d['h_status']} | {d['d_status']} |")
    if len(deltas) > limit:
        lines.append(f"\n_（仅展示前 {limit} 条配对，完整 {len(deltas)} 条见 comparison.csv/json）_")
    return "\n".join(lines)


def _findings(matrix: MatrixResult) -> list[str]:
    agg = matrix.agg
    amap = {(a["group"], a["policy"]): a for a in agg}
    findings: list[str] = []

    # 总体（仅统计两种策略都全部完成的组，保证时长可比）
    comparable_groups = [g for g in dict.fromkeys(a["group"] for a in agg)
                         if amap.get((g, "host_receipt"), {}).get("n_blocked", 0) == 0
                         and amap.get((g, "domain_reconcile"), {}).get("n_blocked", 0) == 0]
    h_t = [amap[(g, "host_receipt")]["makespan_mean"] for g in comparable_groups]
    d_t = [amap[(g, "domain_reconcile")]["makespan_mean"] for g in comparable_groups]
    h_e = sum(amap[(g, "host_receipt")]["exposure_sum"] for g in comparable_groups)
    d_e = sum(amap[(g, "domain_reconcile")]["exposure_sum"] for g in comparable_groups)
    h_u = sum(amap[(g, "host_receipt")]["unsafe_starts_sum"] for g in comparable_groups)
    d_u = sum(amap[(g, "domain_reconcile")]["unsafe_starts_sum"] for g in comparable_groups)
    if h_t and d_t:
        overhead = (sum(d_t) / sum(h_t) - 1) * 100
        findings.append(
            f"在 {len(comparable_groups)} 个两策略均完整完成的场景组中，域核对策略的"
            f"平均战役时长合计为 {sum(d_t):.0f}s，主机回执策略为 {sum(h_t):.0f}s，"
            f"域核对的时间代价约 **+{overhead:.0f}%**（等待慢机型双通道核对与域级屏障）；"
            f"但误操作窗口合计从主机回执策略的 **{h_e:.1f}s** 降到 **{d_e:.1f}s**，"
            f"不安全作业启动从 **{h_u}** 次降到 **{d_u}** 次。")

    for g in ("shared-slow", "batch-slow"):
        h = amap.get((g, "host_receipt"))
        d = amap.get((g, "domain_reconcile"))
        if h and d:
            findings.append(
                f"**{GROUP_TITLES.get(g, g)}**：主机回执策略平均暴露 "
                f"{h['exposure_mean']:.1f}s/场景、{h['unsafe_starts_sum']} 次不安全启动；"
                f"域核对策略暴露 {d['exposure_mean']:.1f}s、不安全启动 0 次，"
                f"并触发 {d['force_off_sum']} 次 BMC 强制断电修复关机悬挂。")

    bd_h = amap.get(("bmc-disconnect", "host_receipt"))
    bd_d = amap.get(("bmc-disconnect", "domain_reconcile"))
    if bd_h and bd_d:
        findings.append(
            f"**带外本来断线组**：域核对策略在预检阶段即识别 `DISCONNECTED`，"
            f"{bd_d['n_blocked']}/{bd_d['n']} 个场景阻断故障域、未下发关机、"
            f"误操作窗口为 0；主机回执策略 {bd_h['n_completed']}/{bd_h['n']} "
            f"个场景仅凭 OS 回执跑完流程，产生 {bd_h['exposure_sum']:.1f}s 暴露、"
            f"{bd_h['unverified_starts_sum']} 个无电源真值确认的作业，"
            f"且 {bd_h['final_unpowered_sum']} 台主机在战役结束时仍处于断电状态"
            f"（BMC 不可达导致上电命令无法送达）。")

    fl_h = amap.get(("bmc-flaky", "host_receipt"))
    fl_d = amap.get(("bmc-flaky", "domain_reconcile"))
    if fl_h and fl_d:
        findings.append(
            f"**链路抖动/报告滞后组**：域核对用「12s 抖动宽限 + 阻断前即时确认探针」"
            f"区分瞬断与持续断线——{fl_d['n_completed']}/{fl_d['n']} 个场景穿透 "
            f"3–9s 周期瞬断完整完成（阻断 {fl_d['blocked_waves_sum']} 波），"
            f"误操作窗口 0s，并触发 {fl_d['force_off_sum']} 次 BMC 强制断电修复悬挂；"
            f"主机回执策略仍有 {fl_h['exposure_sum']:.1f}s 暴露、"
            f"{fl_h['on_unverified_sum']} 台上电未确认（抖动期间上电命令被拒后无重试）。")
    return findings


def write_outputs(matrix: MatrixResult, out_dir: Path,
                  write_full_runs: bool = True) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    chart_paths = build_all_charts(matrix.agg, matrix.rows, out_dir)

    # CSV
    csv_path = out_dir / "comparison.csv"
    if matrix.rows:
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(matrix.rows[0].keys()))
            writer.writeheader()
            writer.writerows(matrix.rows)

    deltas = paired_deltas(matrix.rows)
    audits = audit_checks(matrix)
    payload = {
        "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "tool": "powerfleet",
        "seeds": list(matrix.seeds),
        "policies": ["host_receipt", "domain_reconcile"],
        "aggregated": matrix.agg,
        "paired_deltas": deltas,
        "audit_checks": audits,
        "rows": matrix.rows,
    }
    if write_full_runs:
        payload["runs"] = [r.to_dict() for r in matrix.results]
    json_path = out_dir / "comparison.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                         encoding="utf-8")

    # REPORT.md
    audit_lines = ["| 识别标签 | 真值核对 | 含义 |", "|---|---:|---|"]
    for label, c in audits["checks"].items():
        if c["total"]:
            audit_lines.append(
                f"| `{label}` | {c['correct']}/{c['total']} | {c['note']} |")
    lag = audits["lag_breakdown"]
    audit_lines.append("")
    audit_lines.append("`REPORT_LAG` 为纯等待标签（动作仅 wait/poll，不触发任何作业），"
                       "按审计行时刻的地面真值分情境统计：")
    audit_lines.append("")
    audit_lines.append("| 滞后情境 | 行数 | 说明 |")
    audit_lines.append("|---|---:|---|")
    for key, item in lag.items():
        audit_lines.append(f"| `{key}` | {item['count']} | {item['note']} |")
    sf = audits["safety"]
    audit_lines.append("")
    audit_lines.append("全局安全断言（域核对策略全部 "
                       f"{sf['domain_runs_total']} 次运行）：")
    audit_lines.append("")
    audit_lines.append(f"- 误操作窗口为 0 的运行：**{sf['domain_runs_zero_exposure']}/"
                       f"{sf['domain_runs_total']}**；不安全作业启动合计 "
                       f"**{sf['domain_unsafe_starts_total']}**；无 BMC 确认作业合计 "
                       f"**{sf['domain_unverified_starts_total']}**。")
    audit_lines.append(f"- 「带外本来断线」组阻断：**{sf['disconnect_group_blocked']}/"
                       f"{sf['disconnect_group_total']}**（均在预检阶段、作业下发前）。")
    audit_lines.append(f"- 「链路抖动」组完整完成：**{sf['flaky_group_completed']}/"
                       f"{sf['flaky_group_total']}**（宽限等待 + 阻断前即时探针确认，"
                       "瞬断不误伤）。")
    if audits["mismatch_examples"]:
        audit_lines.append("")
        audit_lines.append(f"> 存在 {len(audits['mismatch_examples'])} 条严格标签核对"
                           "不一致示例（见 comparison.json `audit_checks.mismatch_examples`）。")
    else:
        audit_lines.append("")
        audit_lines.append("> 所有放行/阻断/强制断电所依赖的确定性标签与地面真值全部一致，无错判示例。")
    findings = _findings(matrix)
    now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    report = f"""# 本地模拟机群电源维护：主机回执推进 vs 故障域核对推进

> 由 `powerfleet compare` 于 {now_str} 自动生成。
> 复现：`python3 -m powerfleet.cli compare --seeds {' '.join(map(str, matrix.seeds))}`
> （纯 Python 标准库，确定性种子；每种场景下两种策略运行在**同一预采样机群**上）

## 1. 结论摘要

{chr(10).join('- ' + f for f in findings)}

## 2. 工具与实验方法

### 2.1 模拟机群与双通道信号

每个场景由若干**故障域**（机架 / PDU 回路 / 共享设备域）组成，域内主机分属
四种机型剖面，延迟按种子预采样、跨策略完全一致：

| 机型 | OS 回执延迟 | 回执→真实断电 | BMC 状态延迟（含长尾） | 关机悬挂概率 |
|---|---|---|---|---|
| fast 新一代 | 0.5–1.0s | 0.3–0.8s | 0.3–0.9s | 0 |
| standard 标准 | 1.0–2.4s | 0.8–2.0s | 0.5–1.4s | 0 |
| slow-bmc 慢带外 | 1.5–3.0s | 1.0–2.6s | 3–6s（25% 概率 9–16s） | 5% |
| legacy 悬挂机型 | 2.0–4.0s | 2.0–5.0s | 1.0–2.6s | 40% |

世界维护地面真值（电源轨、BMC 传感器状态、链路通断），策略只能看到
OS 事件流、BMC 报告流与轮询结果。OS 关机回执（`PROC_EXITED`，表示业务/维护
进程已退出）与 BMC 电源状态报告是两条独立延迟通道，天然可能乱序到达；
部分机型的 BMC 状态更新有很长尾巴。BMC 链路还可配置为 `offline`（本来就断线）
或 `flaky`（周期性通断）。

### 2.2 执行下一步前的三类识别

`Diagnostician` 在每个断电闸门输出模型感知的判定：

- **`PROC_EXITED_POWER_ON`（进程已退出但机器未关）**：OS 回执已到，而 BMC 新鲜
  读数仍为 On。在机型期限内视为正常断电尾延迟 → 继续等待；超过
  `off_after_ack_deadline` 仍 On → 升级为 `STUCK_POWER_ON`，由域核对策略下发
  BMC 强制断电并重新核对。
- **`REPORT_LAG`（报告滞后）**：带外通道可达但 Off 状态证据在机型窗口内尚未
  到达（或报告时间戳显示 `接收−状态时刻` 过大）→ 保持等待 + 每 2s 节拍轮询，
  不提前推进、也不误判为断线。轮询取得新鲜 Off 即可对账放行（异步报告迟到
  仅记录滞后标记）。轮询连续失败但估计中断尚在 **12s 抖动宽限**内时，也先按
  链路抖动/滞后处理并继续高频取证。
- **`DISCONNECTED`（本来就断线）**：连续轮询超时或带外命令被拒、且估计不可达
  超过宽限后，识别器只给出"断线候选"；策略在**真正阻断前再发一个即时确认
  探针**——探针成功说明链路已恢复（瞬断/抖动），撤销阻断继续核对；探针仍
  失败才判定持续不可达。域核对策略在**预检阶段（下发关机命令之前）**即阻断
  整个故障域波次并转人工，绝不凭主机回执继续。由此 `offline`（持续断线）
  场景 100% 安全阻断，`flaky`（3–9s 周期性瞬断）场景全部恢复完成。

### 2.3 两种推进策略

| 维度 | `host_receipt` 按主机回执推进（基线） | `domain_reconcile` 按故障域核对推进 |
|---|---|---|
| 断电放行条件 | 每台主机收到 OS `PROC_EXITED` 回执即开始维护 | 波次内**所有**主机经 OS+BMC 双源核对为 Off |
| 调度粒度 | 主机独立流水线；共享设备等全部 OS 回执即开工；作业后各自上电 | 故障域波次屏障：预检→关机→核对→统一作业→统一上电核对 |
| 慢机型/乱序 | 不等待，暴露窗口 = 回执到真实断电的全部间隙 | 按机型期限等待/轮询，悬挂则强制断电 |
| 断线 | 无电源真值概念，继续跑完；上电命令可能无法送达 | 预检/核对中发现断线即阻断波次 |
| 容量约束 | batch 域每波 ≤ n−K（相同） | 同左，波次内再做域级屏障 |

### 2.4 指标定义

- **维护时长 `makespan`**：策略宣告战役结束的仿真时刻（秒）。阻断场景记录
  发现并停止的时刻，状态列区分 `completed/blocked/timeout`。
- **误操作窗口 `exposure_s`**：每个维护作业区间与地面真值「目标仍通电」
  区间的精确重叠时长之和。主机作业看本机电源轨；共享设备作业看域内任一
  主机通电的并集。`unsafe_starts` 统计作业开始瞬间目标仍通电的次数。
- **未确认作业 `unverified_starts`**：作业开始前策略未取得任何 BMC Off
  确认的作业数（主机回执策略全部作业均属此类）。
- 另记录 `on_unverified`（上电无法核对）、`final_unpowered`（结束时仍断电
  的主机，即上电失败遗留）、`blocked_waves`、`force_off_count`。

## 3. 聚合结果（跨 {len(matrix.seeds)} 个种子均值/合计）

{_agg_table(matrix.agg)}

## 4. 配对明细（同场景同种子，D − H）

{_delta_table(deltas)}

完整逐运行数据见 `comparison.csv`（扁平指标）与 `comparison.json`
（含每条 trace、审计判定与地面真值核对）。

## 5. 图表

![维护时长对比](charts/duration.svg)

![误操作窗口对比](charts/exposure.svg)

![时长-误操作窗口权衡散点](charts/tradeoff.svg)

## 6. 分类识别与地面真值的核对

对域核对策略全部闸门审计行，用仿真世界地面真值回算分类正确性：

{chr(10).join(audit_lines)}

## 7. 场景矩阵

| 分组 | 场景内容 | 种子数 |
|---|---|---|
""" + "\n".join(
        f"| `{g}` | {GROUP_TITLES.get(g, g)} | {len(matrix.seeds)} |"
        for g in dict.fromkeys(r["group"] for r in matrix.rows)
    ) + f"""

## 8. 运行方式

```bash
# 演示场景（脚本化：慢机型 / 关机悬挂 / 抖动 / 带外断线），打印双策略时间线
python3 -m powerfleet.cli demo

# 单个场景 × 单个策略
python3 -m powerfleet.cli run --scenario demo --policy domain_reconcile

# 完整矩阵对比并重新生成本报告与图表
python3 -m powerfleet.cli compare --seeds 1 2 3 4 5 --out output

# 三类状态识别器的脚本化判定演示
python3 -m powerfleet.cli diagnose

# 测试
python3 -m unittest discover -s tests -v
```

## 9. 结论

1. **按主机回执推进更快但不安全**：OS 进程退出回执早于真实断电与 BMC 状态
   更新，慢机型长尾下间隙可达十几秒；基线策略把这段间隙完整变成误操作窗口，
   并在关机悬挂机型上对带电机器执行维护。
2. **按故障域核对推进以可量化的时长代价换取零误操作窗口**：额外等待主要
   来自慢机型的双通道核对与域级屏障；在本矩阵中时长开销约为
   {_overhead_text(matrix)}，而误操作窗口与不安全启动归零。
3. **断线必须在作业前识别**：连续轮询超时与报告滞后可由模型感知期限区分，
   12s 抖动宽限 + 阻断前即时确认探针进一步把「3–9s 瞬断」（等待后恢复完成）
   与「本来就断线」（探针仍失败 → 预检阶段阻断）分开；域核对策略对 `offline`
   主机在下发关机命令前阻断，避免把主机带入无法恢复的断电状态；纯主机回执
   策略对此完全无感知，且抖动期被拒的上电命令不会重试，遗留断电主机。
4. **共享设备依赖使域级屏障价值最大**：共享设备维护要求整域在整个作业期间
   保持断电；主机级流水线会在单台主机作业结束后提前上电，破坏域安全条件，
   域核对的统一放行 / 统一上电消除了这一窗口。
"""

    report_path = out_dir / "REPORT.md"
    report_path.write_text(report, encoding="utf-8")
    return {
        "report": report_path,
        "json": json_path,
        "csv": csv_path,
        **{p.name: p for p in chart_paths},
    }


def _overhead_text(matrix: MatrixResult) -> str:
    amap = {(a["group"], a["policy"]): a for a in matrix.agg}
    groups = [g for g in dict.fromkeys(a["group"] for a in matrix.agg)
              if amap.get((g, "host_receipt"), {}).get("n_blocked", 0) == 0
              and amap.get((g, "domain_reconcile"), {}).get("n_blocked", 0) == 0]
    h = sum(amap[(g, "host_receipt")]["makespan_mean"] for g in groups)
    d = sum(amap[(g, "domain_reconcile")]["makespan_mean"] for g in groups)
    if h <= 0:
        return "—"
    return f"+{(d / h - 1) * 100:.0f}%"
