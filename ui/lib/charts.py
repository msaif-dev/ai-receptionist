"""Chart builders (Altair). Palette: the dataviz reference instance, validated light and dark:
slot 1 blue, slot 2 orange. Light-mode orange is under 3:1 on white, so every chart has a
legend and a data-table view beside it. Thin marks, 2px lines, rounded bar ends, recessive
axes, hover tooltips, one y-axis per chart.
"""

from __future__ import annotations

from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

LIGHT = {"series": ["#257de0", "#f47230"], "text": "#191919", "muted": "#666666", "grid": "#e7e7e7",
         "axis": "#c2c2c2", "surface": "#ffffff", "ref": "#666666"}
DARK = {"series": ["#338ced", "#e76624"], "text": "#efefef", "muted": "#9c9c9c", "grid": "#303030",
        "axis": "#474747", "surface": "#191919", "ref": "#9c9c9c"}
FONT = "system-ui, -apple-system, 'Segoe UI', sans-serif"


def tokens() -> dict[str, Any]:
    try:
        return DARK if st.context.theme.type == "dark" else LIGHT
    except Exception:
        return LIGHT


def _style(chart: Any, t: dict[str, Any], height: int = 260) -> Any:
    return (chart.properties(height=height, background="transparent")
            .configure_view(strokeWidth=0)
            .configure_axis(labelColor=t["muted"], titleColor=t["muted"], gridColor=t["grid"], domainColor=t["axis"],
                            tickColor=t["axis"], labelFont=FONT, titleFont=FONT, labelFontSize=11, titleFontSize=11,
                            titleFontWeight="normal")
            .configure_legend(labelColor=t["muted"], titleColor=t["muted"], labelFont=FONT, titleFont=FONT,
                              orient="top", direction="horizontal", title=None, symbolStrokeWidth=2)
            .configure_text(font=FONT))


def two_series_lines(df: pd.DataFrame, x: str, series: list[str], labels: list[str], y_title: str) -> alt.Chart:
    """Change over time for up to two series, with a crosshair tooltip and end-of-line labels."""
    t = tokens()
    long = df.melt(id_vars=[x], value_vars=series, var_name="key", value_name="value")
    long["series"] = long["key"].map(dict(zip(series, labels, strict=True)))
    color = alt.Color("series:N", scale=alt.Scale(domain=labels, range=t["series"][: len(labels)]),
                      legend=alt.Legend(symbolType="stroke"))
    base = alt.Chart(long).encode(x=alt.X(f"{x}:T", title=None, axis=alt.Axis(format="%d %b", grid=False,
                                                                                 labelOverlap=True)))
    lines = base.mark_line(strokeWidth=2, interpolate="monotone").encode(
        y=alt.Y("value:Q", title=y_title, axis=alt.Axis(tickMinStep=1, grid=True)), color=color)
    hover = alt.selection_point(fields=[x], nearest=True, on="pointerover", empty=False, clear="pointerout")
    # The crosshair reads the wide table: one row per date, every series in the tooltip.
    rule = alt.Chart(df).mark_rule(color=t["axis"], strokeWidth=1).encode(
        x=f"{x}:T",
        opacity=alt.condition(hover, alt.value(1), alt.value(0)),
        tooltip=[alt.Tooltip(f"{x}:T", title="Date", format="%a %d %b")]
        + [alt.Tooltip(f"{s}:Q", title=lab) for s, lab in zip(series, labels, strict=True)],
    ).add_params(hover)
    points = lines.mark_point(size=60, filled=True, strokeWidth=2, stroke=t["surface"]).encode(
        opacity=alt.condition(hover, alt.value(1), alt.value(0)))
    last = long[long[x] == long[x].max()]
    end_labels = alt.Chart(last).mark_text(align="left", dx=6, fontSize=11, color=t["text"]).encode(
        x=f"{x}:T", y="value:Q", text="series:N")
    return _style(alt.layer(lines, points, rule, end_labels), t)


def grouped_bars(df: pd.DataFrame, x: str, series: list[str], labels: list[str], y_title: str) -> alt.Chart:
    """Two series per day as side-by-side bars with rounded tops and a surface gap."""
    t = tokens()
    long = df.melt(id_vars=[x], value_vars=series, var_name="key", value_name="value")
    long["series"] = long["key"].map(dict(zip(series, labels, strict=True)))
    chart = alt.Chart(long).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, stroke=t["surface"],
                                     strokeWidth=2).encode(
        x=alt.X(f"{x}:T", title=None, timeUnit="yearmonthdate", axis=alt.Axis(format="%d %b", grid=False,
                                                                              labelOverlap=True)),
        xOffset=alt.XOffset("series:N", sort=labels),
        y=alt.Y("value:Q", title=y_title, axis=alt.Axis(tickMinStep=1)),
        color=alt.Color("series:N", scale=alt.Scale(domain=labels, range=t["series"][: len(labels)])),
        tooltip=[alt.Tooltip(f"{x}:T", title="Date", format="%a %d %b"), alt.Tooltip("series:N", title="Series"),
                 alt.Tooltip("value:Q", title="Count")],
    )
    return _style(chart, t)


def ranked_bars(df: pd.DataFrame, label: str, value: str, value_title: str, fmt: str = ",.0f",
                reference: float | None = None, reference_label: str = "") -> alt.Chart:
    """One series, sorted largest first, with value labels at the bar ends and an optional reference line."""
    t = tokens()
    base = alt.Chart(df).encode(y=alt.Y(f"{label}:N", sort="-x", title=None, axis=alt.Axis(grid=False, ticks=False)))
    bars = base.mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4, color=t["series"][0], height=16).encode(
        x=alt.X(f"{value}:Q", title=value_title, axis=alt.Axis(format=fmt)),
        tooltip=[alt.Tooltip(f"{label}:N", title=label.replace("_", " ").title()),
                 alt.Tooltip(f"{value}:Q", title=value_title, format=fmt)])
    text = base.mark_text(align="left", dx=4, fontSize=11, color=t["text"]).encode(
        x=f"{value}:Q", text=alt.Text(f"{value}:Q", format=fmt))
    layers: list[Any] = [bars, text]
    if reference is not None:
        ref = alt.Chart(pd.DataFrame({"v": [reference], "l": [reference_label]}))
        layers.append(ref.mark_rule(color=t["ref"], strokeDash=[4, 4], strokeWidth=1).encode(x="v:Q"))
        layers.append(ref.mark_text(align="left", dx=4, dy=-6, fontSize=11, color=t["muted"], baseline="bottom")
                      .encode(x="v:Q", y=alt.value(0), text="l:N"))
    height = max(80, 32 * len(df) + 20)
    return _style(alt.layer(*layers), t, height=height)
