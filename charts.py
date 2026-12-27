"""Accessible, CSP-safe inline SVG chart builders for Profit & Loss reports.

Every loss is distinguished by direction/position, shape or diagonal hatching,
and explicit text ("Loss"), never by colour alone.
"""

from __future__ import annotations

from decimal import Decimal
from markupsafe import Markup, escape


def _nice_bounds(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 100.0
    lo = min(0.0, min(values))
    hi = max(0.0, max(values))
    if lo == 0.0 and hi == 0.0:
        return 0.0, 100.0
    span = hi - lo
    pad = max(span * 0.16, 10.0)
    if lo < 0:
        lo -= pad
    if hi > 0:
        hi += pad
    return lo, hi


def _short_inr(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 100000:
        return f"{sign}₹{av / 100000:.1f}L"
    if av >= 1000:
        return f"{sign}₹{av / 1000:.1f}k" if av % 1000 else f"{sign}₹{int(av // 1000)}k"
    return f"{sign}₹{av:.0f}"


def _status_label(val: float, fmt_fn) -> str:
    if val < 0:
        return f"Loss {fmt_fn(abs(val))}"
    return f"Profit {fmt_fn(val)}"


def _empty_svg(message: str) -> Markup:
    return Markup(
        f'<div class="chart-empty">{escape(message)}</div>'
    )


def build_daily_line_chart(rows: list, fmt_fn) -> Markup:
    """Line chart of daily profit/loss with circle (profit) & triangle (loss) markers."""
    if not rows:
        return _empty_svg("No daily records in this date range.")

    w, h = 720, 270
    ml, mr, mt, mb = 68, 28, 30, 56
    pw, ph = w - ml - mr, h - mt - mb

    values = [float(r["profit"]) for r in rows]
    lo, hi = _nice_bounds(values)
    span = hi - lo or 1.0

    def y_of(v: float) -> float:
        return mt + (hi - v) / span * ph

    def x_of(i: int) -> float:
        if len(rows) == 1:
            return ml + pw / 2
        return ml + (i / (len(rows) - 1)) * pw

    zero_y = y_of(0.0)
    parts = [
        f'<svg class="pnl-svg" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="Daily profit and loss line chart with {len(rows)} days">'
    ]

    # Grid lines
    ticks = 4
    for t in range(ticks + 1):
        tv = lo + (span * t / ticks)
        ty = y_of(tv)
        parts.append(
            f'<line x1="{ml}" y1="{ty:.1f}" x2="{w - mr}" y2="{ty:.1f}" class="svg-grid"/>'
            f'<text x="{ml - 8}" y="{ty + 4:.1f}" text-anchor="end" class="svg-axis-label">'
            f'{escape(_short_inr(tv))}</text>'
        )

    # Zero break-even baseline
    parts.append(
        f'<line x1="{ml}" y1="{zero_y:.1f}" x2="{w - mr}" y2="{zero_y:.1f}" class="svg-zero"/>'
        f'<text x="{w - mr}" y="{zero_y - 5:.1f}" text-anchor="end" class="svg-zero-label">₹0 break-even</text>'
    )

    # Connecting line
    if len(rows) > 1:
        pts = " ".join(f"{x_of(i):.1f},{y_of(float(r['profit'])):.1f}" for i, r in enumerate(rows))
        parts.append(f'<polyline points="{pts}" class="svg-line" fill="none"/>')

    # Points with shape differentiation
    step_x = max(1, (len(rows) + 7) // 8)
    for i, r in enumerate(rows):
        val = float(r["profit"])
        cx, cy = x_of(i), y_of(val)
        day_lbl = str(r["day"])
        short_day = day_lbl[5:]  # MM-DD
        tip = f"{day_lbl}: {_status_label(val, fmt_fn)}"
        if val < 0:
            # Downward triangle for Loss
            pts_tri = f"{cx:.1f},{cy + 6:.1f} {cx - 6:.1f},{cy - 5:.1f} {cx + 6:.1f},{cy - 5:.1f}"
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<polygon points="{pts_tri}" class="svg-loss-mark"/>'
                f'<title>{escape(tip)}</title></g>'
            )
        else:
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5" class="svg-gain-mark"/>'
                f'<title>{escape(tip)}</title></g>'
            )

        if i == 0 or i == len(rows) - 1 or i % step_x == 0:
            parts.append(
                f'<text x="{cx:.1f}" y="{h - mb + 20}" text-anchor="middle" class="svg-axis-label">'
                f'{escape(short_day)}</text>'
            )

        if len(rows) <= 10:
            dy = -10 if val >= 0 else 18
            lbl_cls = "svg-val-loss" if val < 0 else "svg-val-gain"
            txt = f"Loss {_short_inr(abs(val))}" if val < 0 else _short_inr(val)
            parts.append(
                f'<text x="{cx:.1f}" y="{cy + dy:.1f}" text-anchor="middle" class="{lbl_cls}">'
                f'{escape(txt)}</text>'
            )

    parts.append("</svg>")
    return Markup("".join(parts))


def build_monthly_bar_chart(rows: list, fmt_fn) -> Markup:
    """Vertical bar chart of monthly profit/loss (chronological order) with hatched loss bars."""
    if not rows:
        return _empty_svg("No monthly records in this date range.")

    ordered = sorted(rows, key=lambda r: r["month"])
    w, h = 720, 275
    ml, mr, mt, mb = 68, 24, 34, 62
    pw, ph = w - ml - mr, h - mt - mb

    values = [float(r["profit"]) for r in ordered]
    lo, hi = _nice_bounds(values)
    span = hi - lo or 1.0

    def y_of(v: float) -> float:
        return mt + (hi - v) / span * ph

    zero_y = y_of(0.0)
    slot_w = pw / len(ordered)
    bar_w = min(68.0, slot_w * 0.58)

    parts = [
        f'<svg class="pnl-svg" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="Monthly profit and loss bar chart with {len(ordered)} months">'
        '<defs>'
        '<pattern id="loss-hatch-monthly" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="8" height="8" fill="#fdeceb"/>'
        '<line x1="0" y1="0" x2="0" y2="8" stroke="#b3261e" stroke-width="3"/>'
        '</pattern>'
        '</defs>'
    ]

    for t in range(5):
        tv = lo + (span * t / 4)
        ty = y_of(tv)
        parts.append(
            f'<line x1="{ml}" y1="{ty:.1f}" x2="{w - mr}" y2="{ty:.1f}" class="svg-grid"/>'
            f'<text x="{ml - 8}" y="{ty + 4:.1f}" text-anchor="end" class="svg-axis-label">'
            f'{escape(_short_inr(tv))}</text>'
        )

    parts.append(
        f'<line x1="{ml}" y1="{zero_y:.1f}" x2="{w - mr}" y2="{zero_y:.1f}" class="svg-zero"/>'
    )

    for i, r in enumerate(ordered):
        val = float(r["profit"])
        cx = ml + slot_w * i + slot_w / 2
        bx = cx - bar_w / 2
        by = y_of(max(0.0, val))
        bh = max(2.0, abs(y_of(val) - zero_y))
        tip = f"{r['month']}: {_status_label(val, fmt_fn)}"

        if val < 0:
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<rect x="{bx:.1f}" y="{zero_y:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="3" fill="url(#loss-hatch-monthly)" class="svg-bar-loss"/>'
                f'<text x="{cx:.1f}" y="{zero_y + bh + 14:.1f}" text-anchor="middle" class="svg-val-loss">'
                f'Loss {escape(_short_inr(abs(val)))}</text>'
                f'<title>{escape(tip)}</title></g>'
            )
        else:
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="3" class="svg-bar-gain"/>'
                f'<text x="{cx:.1f}" y="{by - 6:.1f}" text-anchor="middle" class="svg-val-gain">'
                f'{escape(_short_inr(val))}</text>'
                f'<title>{escape(tip)}</title></g>'
            )

        parts.append(
            f'<text x="{cx:.1f}" y="{h - 18}" text-anchor="middle" class="svg-axis-label">'
            f'{escape(r["month"])}</text>'
        )

    parts.append("</svg>")
    return Markup("".join(parts))


def build_product_bar_chart(rows: list, fmt_fn) -> Markup:
    """Horizontal diverging bar chart of product-wise profit/loss."""
    if not rows:
        return _empty_svg("No product records in this date range.")

    row_h = 34
    mt, mb = 30, 34
    ml, mr = 175, 118
    w = 720
    h = max(160, mt + mb + row_h * len(rows))
    pw = w - ml - mr

    values = [float(r["profit"]) for r in rows]
    lo, hi = _nice_bounds(values)
    span = hi - lo or 1.0

    def x_of(v: float) -> float:
        return ml + (v - lo) / span * pw

    zero_x = x_of(0.0)
    parts = [
        f'<svg class="pnl-svg" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="Product-wise profit and loss bar chart with {len(rows)} products">'
        '<defs>'
        '<pattern id="loss-hatch-prod" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="8" height="8" fill="#fdeceb"/>'
        '<line x1="0" y1="0" x2="0" y2="8" stroke="#b3261e" stroke-width="3"/>'
        '</pattern>'
        '</defs>'
        f'<line x1="{zero_x:.1f}" y1="{mt - 6}" x2="{zero_x:.1f}" y2="{h - mb + 6}" class="svg-zero"/>'
        f'<text x="{zero_x:.1f}" y="{mt - 12}" text-anchor="middle" class="svg-zero-label">₹0</text>'
    ]

    for i, r in enumerate(rows):
        val = float(r["profit"])
        cy = mt + i * row_h + row_h / 2
        bh = 20
        by = cy - bh / 2
        full_name = str(r["product"])
        short_name = full_name if len(full_name) <= 23 else full_name[:22] + "…"
        tip = f"{full_name}: {_status_label(val, fmt_fn)}"

        parts.append(
            f'<text x="{ml - 10}" y="{cy + 4:.1f}" text-anchor="end" class="svg-prod-label">'
            f'{escape(short_name)}<title>{escape(full_name)}</title></text>'
        )

        if val < 0:
            bx = x_of(val)
            bw = max(3.0, zero_x - bx)
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh}" '
                f'rx="3" fill="url(#loss-hatch-prod)" class="svg-bar-loss"/>'
                f'<text x="{w - mr + 8}" y="{cy + 4:.1f}" text-anchor="start" class="svg-val-loss">'
                f'Loss {escape(fmt_fn(abs(val)))}</text>'
                f'<title>{escape(tip)}</title></g>'
            )
        else:
            bx = zero_x
            bw = max(3.0, x_of(val) - zero_x)
            parts.append(
                f'<g class="svg-point" tabindex="0" data-tip="{escape(tip)}">'
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh}" '
                f'rx="3" class="svg-bar-gain"/>'
                f'<text x="{w - mr + 8}" y="{cy + 4:.1f}" text-anchor="start" class="svg-val-gain">'
                f'Profit {escape(fmt_fn(val))}</text>'
                f'<title>{escape(tip)}</title></g>'
            )

    parts.append("</svg>")
    return Markup("".join(parts))


def sum_profits(rows: list) -> Decimal:
    return sum((Decimal(str(r["profit"])) for r in rows), Decimal("0.00"))
