"""零依赖手写 SVG 图表（遵循 dataviz 调色板与排版规范）。

策略颜色固定跟随实体：
  host_receipt      蓝 #2a78d6（调色板 slot 1，相邻对校验通过）
  domain_reconcile  橙 #eb6834（slot 2）
状态/警示色仅用于"阻断"等状态标注，不参与系列编码。
"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any, Optional

BLUE = "#2a78d6"
ORANGE = "#eb6834"
INK = "#0b0b0b"
INK_2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
SURFACE = "#fcfcfb"
CRITICAL = "#d03b3b"
FONT = ("system-ui, -apple-system, 'Segoe UI', 'PingFang SC', "
        "'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif")

POLICY_COLOR = {"host_receipt": BLUE, "domain_reconcile": ORANGE}
POLICY_SHORT = {"host_receipt": "主机回执策略", "domain_reconcile": "域核对策略"}


def esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def nice_ceil(v: float) -> float:
    if v <= 0:
        return 1.0
    exp = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * exp:
            return m * exp
    return 10 * exp


def _tick_values(ymax: float, n: int = 5) -> list[float]:
    return [ymax * i / n for i in range(n + 1)]


def _text(x: float, y: float, s: str, *, size: int = 12, fill: str = INK_2,
          anchor: str = "start", weight: int = 400, rotate: Optional[float] = None,
          family: str = FONT, cls: str = "") -> str:
    rot = f' transform="rotate({rotate} {x} {y})"' if rotate is not None else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-family="{family}" '
            f'font-size="{size}" font-weight="{weight}" fill="{fill}" '
            f'text-anchor="{anchor}"{rot} class="{cls}">{esc(s)}</text>')


def _bar_element(x: float, y_top: float, w: float, h: float, color: str,
                  tip: str, r: float = 3.5) -> str:
    """顶部圆角的柱体，内嵌 <title> 悬停提示。"""
    r = min(r, w / 2, max(h, 0))
    yb = y_top + h
    title = f"<title>{esc(tip)}</title>"
    if h <= r:
        return (f'<rect x="{x:.1f}" y="{y_top:.1f}" width="{w:.1f}" '
                f'height="{max(h, 1.5):.1f}" fill="{color}" rx="1.5">{title}</rect>')
    d = (f"M{x:.1f},{yb:.1f} L{x:.1f},{y_top + r:.1f} "
         f"Q{x:.1f},{y_top:.1f} {x + r:.1f},{y_top:.1f} "
         f"L{x + w - r:.1f},{y_top:.1f} "
         f"Q{x + w:.1f},{y_top:.1f} {x + w:.1f},{y_top + r:.1f} "
         f"L{x + w:.1f},{yb:.1f} Z")
    return f'<path d="{d}" fill="{color}">{title}</path>'


def _legend(x: float, y: float, series: list[dict]) -> str:
    out = []
    cx = x
    for s in series:
        out.append(f'<rect x="{cx:.1f}" y="{y - 11:.1f}" width="13" height="13" rx="3" '
                   f'fill="{s["color"]}"/>')
        out.append(_text(cx + 20, y, s["name"], size=13, fill=INK, weight=600))
        cx += 20 + len(s["name"]) * 13 + 34
    return "".join(out)


def grouped_bar_svg(*, title: str, subtitle: str, categories: list[str],
                    series: list[dict], y_label: str, note: str = "",
                    annotations: Optional[dict[int, list[str]]] = None,
                    value_fmt: str = "{:.0f}") -> str:
    """分组柱状图。series: [{name,color,values:[float|None]}]。

    annotations: {category_index: [标注文本...]} 画在该组最高柱上方。
    """
    W, H = 980, 580
    ml, mr, mt, mb = 78, 28, 96, 132
    pw, ph = W - ml - mr, H - mt - mb
    flat = [v for s in series for v in s["values"] if v is not None]
    ymax = nice_ceil(max(flat) * 1.18) if flat else 1.0
    ticks = _tick_values(ymax)
    ncat = len(categories)
    nser = len(series)
    cat_step = pw / ncat
    group_w = cat_step * 0.66
    slot_w = group_w / nser
    bar_w = slot_w * 0.72

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
             f'viewBox="0 0 {W} {H}" role="img" aria-label="{esc(title)}">',
             f'<rect width="{W}" height="{H}" fill="{SURFACE}"/>',
             f'<title>{esc(title)}</title>']
    parts.append(_text(ml, 38, title, size=19, fill=INK, weight=700))
    parts.append(_text(ml, 62, subtitle, size=13, fill=INK_2))
    parts.append(_legend(W - mr - 360, 88, series))

    # 网格 + Y 轴刻度
    for tv in ticks:
        y = mt + ph - ph * tv / ymax
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                     f'stroke="{GRID}" stroke-width="1"/>')
        parts.append(_text(ml - 10, y + 4, value_fmt.format(tv), size=11.5,
                           fill=MUTED, anchor="end", cls="tnum"))
    parts.append(f'<line x1="{ml}" x2="{ml}" y1="{mt}" y2="{mt + ph}" '
                 f'stroke="{AXIS}" stroke-width="1.2"/>')
    parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{mt + ph}" y2="{mt + ph}" '
                 f'stroke="{AXIS}" stroke-width="1.2"/>')
    parts.append(_text(22, mt + ph / 2, y_label, size=13, fill=INK_2,
                       anchor="middle", rotate=-90))

    annotations = annotations or {}
    for ci, cat in enumerate(categories):
        gx = ml + ci * cat_step + (cat_step - group_w) / 2
        cat_max = max((s["values"][ci] or 0) for s in series)
        for si, s in enumerate(series):
            v = s["values"][ci]
            x = gx + si * slot_w + (slot_w - bar_w) / 2
            if v is None or v <= 0:
                # 零值：基线处画一小段色标 + 0 标签
                if v == 0:
                    parts.append(f'<rect x="{x:.1f}" y="{mt + ph - 2:.1f}" '
                                 f'width="{bar_w:.1f}" height="2.5" rx="1" '
                                 f'fill="{s["color"]}"><title>{esc(s["name"])} · '
                                 f'{esc(cat)}: 0</title></rect>')
                    parts.append(_text(x + bar_w / 2, mt + ph - 8, "0", size=10.5,
                                       fill=INK_2, anchor="middle"))
                continue
            h = ph * v / ymax
            y_top = mt + ph - h
            tip = f'{s["name"]} · {cat}: {value_fmt.format(v)} {y_label}'
            parts.append(_bar_element(x, y_top, bar_w, h, s["color"], tip))
            parts.append(_text(x + bar_w / 2, y_top - 6, value_fmt.format(v),
                               size=11, fill=INK_2, anchor="middle",
                               weight=600, cls="tnum"))
        # 类别标签（旋转）
        cx = ml + ci * cat_step + cat_step / 2
        parts.append(_text(cx, mt + ph + 26, cat, size=12.5, fill=INK,
                           anchor="end", rotate=-24))
        # 状态标注（如阻断）
        for j, note_txt in enumerate(annotations.get(ci, [])):
            ay = mt + ph - ph * cat_max / ymax - 26 - j * 15
            parts.append(_text(cx, ay, note_txt, size=11.5, fill=CRITICAL,
                               anchor="middle", weight=700))

    if note:
        parts.append(_text(ml, H - 16, note, size=11.5, fill=MUTED))
    parts.append("</svg>")
    return "\n".join(parts)


def scatter_svg(*, title: str, subtitle: str, series: list[dict],
                x_label: str, y_label: str, note: str = "") -> str:
    W, H = 980, 580
    ml, mr, mt, mb = 82, 30, 96, 78
    pw, ph = W - ml - mr, H - mt - mb
    xs = [p[0] for s in series for p in s["points"]]
    ys = [p[1] for s in series for p in s["points"]]
    xmax = nice_ceil(max(xs) * 1.08) if xs else 10
    ymax = nice_ceil(max(ys) * 1.12) if ys else 10
    xt = _tick_values(xmax)
    yt = _tick_values(ymax)

    def X(v: float) -> float:
        return ml + pw * v / xmax

    def Y(v: float) -> float:
        return mt + ph - ph * v / ymax

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
             f'viewBox="0 0 {W} {H}" role="img" aria-label="{esc(title)}">',
             f'<rect width="{W}" height="{H}" fill="{SURFACE}"/>',
             f'<title>{esc(title)}</title>',
             _text(ml, 38, title, size=19, fill=INK, weight=700),
             _text(ml, 62, subtitle, size=13, fill=INK_2),
             _legend(W - mr - 300, 88, series)]

    for tv in yt:
        y = Y(tv)
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                     f'stroke="{GRID}"/>')
        parts.append(_text(ml - 10, y + 4, f"{tv:.0f}", size=11.5,
                           fill=MUTED, anchor="end", cls="tnum"))
    for tv in xt:
        x = X(tv)
        parts.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{mt}" y2="{mt + ph}" '
                     f'stroke="{GRID}" stroke-opacity="0.55"/>')
        parts.append(_text(x, mt + ph + 22, f"{tv:.0f}", size=11.5,
                           fill=MUTED, anchor="middle", cls="tnum"))
    parts.append(f'<line x1="{ml}" x2="{ml}" y1="{mt}" y2="{mt + ph}" '
                 f'stroke="{AXIS}" stroke-width="1.2"/>')
    parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{mt + ph}" '
                 f'y2="{mt + ph}" stroke="{AXIS}" stroke-width="1.2"/>')
    parts.append(_text(ml + pw / 2, H - 24, x_label, size=13, fill=INK_2,
                       anchor="middle"))
    parts.append(_text(22, mt + ph / 2, y_label, size=13, fill=INK_2,
                       anchor="middle", rotate=-90))

    for s in series:
        for (x, y, label) in s["points"]:
            cx, cy = X(x), Y(y)
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5.5" fill="{s["color"]}" '
                f'fill-opacity="0.85" stroke="{SURFACE}" stroke-width="2">'
                f'<title>{esc(s["name"])}｜{esc(label)}｜{x_label}={x:.1f}s，'
                f'{y_label}={y:.1f}s</title></circle>')
    if note:
        parts.append(_text(ml, H - 8, note, size=11.5, fill=MUTED))
    parts.append("</svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 高层图表构造（直接消费 experiment 聚合结果 / 行）
# ---------------------------------------------------------------------------

def _agg_map(agg: list[dict]) -> dict[tuple[str, str], dict]:
    return {(a["group"], a["policy"]): a for a in agg}


def build_duration_chart(agg: list[dict], out_path: Path) -> Path:
    groups = [g for g in dict.fromkeys(a["group"] for a in agg)]
    cats = [next(a["group_cn"] for a in agg if a["group"] == g) for g in groups]
    amap = _agg_map(agg)
    series = []
    annotations: dict[int, list[str]] = {}
    for policy, color in (("host_receipt", BLUE), ("domain_reconcile", ORANGE)):
        vals = [amap.get((g, policy), {}).get("makespan_mean", 0.0) for g in groups]
        series.append({"name": POLICY_SHORT[policy], "color": color, "values": vals})
    for ci, g in enumerate(groups):
        d = amap.get((g, "domain_reconcile"))
        if d and d["n_blocked"] > 0:
            annotations[ci] = [f"域核对 {d['n_blocked']}/{d['n']} 组场景预检阻断"]
    svg = grouped_bar_svg(
        title="维护战役时长对比（跨种子均值，秒）",
        subtitle="同一机群时间线、相同作业量；柱顶为均值",
        categories=cats, series=series, y_label="维护时长 (s)",
        note="注：「带外本来断线」组中域核对策略在预检阶段即阻断，柱高为发现断线并停止的时刻，非完整作业时长；详见报告状态列。",
        annotations=annotations)
    out_path.write_text(svg, encoding="utf-8")
    return out_path


def build_exposure_chart(agg: list[dict], out_path: Path) -> Path:
    groups = [g for g in dict.fromkeys(a["group"] for a in agg)]
    cats = [next(a["group_cn"] for a in agg if a["group"] == g) for g in groups]
    amap = _agg_map(agg)
    series = []
    for policy, color in (("host_receipt", BLUE), ("domain_reconcile", ORANGE)):
        vals = [amap.get((g, policy), {}).get("exposure_mean", 0.0) for g in groups]
        series.append({"name": POLICY_SHORT[policy], "color": color, "values": vals})
    svg = grouped_bar_svg(
        title="误操作窗口总时长对比（跨种子均值，秒）",
        subtitle="维护作业区间与地面真值「目标仍通电」区间的重叠时长；越短越安全",
        categories=cats, series=series, y_label="误操作窗口 (s)",
        note="误操作窗口 = 策略放行维护步骤后、机器在地面真值中真正断电前的暴露区间；"
             "域核对策略在全部场景中为 0（断线场景在作业前阻断）。")
    out_path.write_text(svg, encoding="utf-8")
    return out_path


def build_tradeoff_chart(rows: list[dict], out_path: Path) -> Path:
    series = []
    for policy, color in (("host_receipt", BLUE), ("domain_reconcile", ORANGE)):
        pts = []
        for r in rows:
            if r["policy"] != policy or r["finished_at"] <= 0:
                continue
            pts.append((r["finished_at"], r["exposure_s"],
                        f'{r["group"]} seed={r["seed"]} ({r["status"]})'))
        series.append({"name": POLICY_SHORT[policy], "color": color, "points": pts})
    svg = scatter_svg(
        title="时长 — 误操作窗口权衡（每个点 = 一个场景 × 种子）",
        subtitle="左下 = 又快又安全；主机回执策略整体偏左上（快但有暴露），域核对策略贴底（零暴露）",
        series=series, x_label="维护战役时长 (s)", y_label="误操作窗口总时长 (s)",
        note="悬停节点查看场景与种子；断线组域核对点位于 x≈预检耗时、y=0。")
    out_path.write_text(svg, encoding="utf-8")
    return out_path


def build_all_charts(agg: list[dict], rows: list[dict], out_dir: Path) -> list[Path]:
    chart_dir = out_dir / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    return [
        build_duration_chart(agg, chart_dir / "duration.svg"),
        build_exposure_chart(agg, chart_dir / "exposure.svg"),
        build_tradeoff_chart(rows, chart_dir / "tradeoff.svg"),
    ]
