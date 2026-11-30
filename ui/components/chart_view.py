"""Компонент отрисовки графика Plotly строго из ``ChartSpec`` (UI-3) в палитре CODELINK."""

from __future__ import annotations

import html

import plotly.graph_objects as go
import streamlit as st

from agent.schemas import ChartSpec, ResultTable

_PALETTE = ["#229CFA", "#0B3EF5", "#51B5F4", "#1889E3", "#0284C7", "#6366F1"]


def build_plotly_figure(spec: ChartSpec, table: ResultTable) -> go.Figure:
    """Строит ``plotly.graph_objects.Figure`` строго по полям ``ChartSpec``."""
    col_idx = {col.name: idx for idx, col in enumerate(table.columns)}
    x_i = col_idx.get(spec.x_field, 0)
    x_vals = [row[x_i] for row in table.rows]

    fig = go.Figure()
    if spec.chart_type == "pie" and spec.y_fields:
        y_i = col_idx.get(spec.y_fields[0], min(1, len(table.columns) - 1))
        y_vals = [row[y_i] for row in table.rows]
        fig.add_trace(
            go.Pie(
                labels=x_vals,
                values=y_vals,
                name=spec.y_fields[0],
                hole=0.42,
                marker={"colors": _PALETTE, "line": {"color": "#FFFFFF", "width": 2}},
                textinfo="label+percent",
            )
        )
    else:
        for idx, y_name in enumerate(spec.y_fields):
            y_i = col_idx.get(y_name, min(1, len(table.columns) - 1))
            y_vals = [row[y_i] for row in table.rows]
            color = _PALETTE[idx % len(_PALETTE)]
            if spec.chart_type == "line":
                fig.add_trace(
                    go.Scatter(
                        x=x_vals,
                        y=y_vals,
                        mode="lines+markers",
                        name=y_name,
                        line={"color": color, "width": 3},
                        marker={"color": "#0B3EF5", "size": 7, "line": {"color": "#FFFFFF", "width": 1.5}},
                        fill="tozeroy" if len(spec.y_fields) == 1 else None,
                        fillcolor="rgba(238, 247, 255, 0.75)" if len(spec.y_fields) == 1 else None,
                    )
                )
            else:
                fig.add_trace(
                    go.Bar(
                        x=x_vals,
                        y=y_vals,
                        name=y_name,
                        marker={"color": color, "line": {"width": 0}},
                    )
                )

    fig.update_layout(
        title={
            "text": (
                f"<b>{html.escape(spec.title)}</b><br>"
                f"<sup style='color:#64748B;'>Период: {html.escape(spec.period_label)} | "
                f"Фильтры: {html.escape(spec.filters_label)} | "
                f"Единицы: {html.escape(spec.units_label)}</sup>"
            ),
            "font": {"size": 14, "color": "#0F172A"},
        },
        font={"family": "Manrope, Segoe UI, sans-serif", "color": "#0F172A", "size": 12},
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
        margin={"l": 44, "r": 20, "t": 62, "b": 42},
        hovermode="x unified" if spec.chart_type == "line" else "closest",
        xaxis_title=spec.x_field if spec.chart_type != "pie" else None,
        yaxis_title=spec.units_label if spec.chart_type != "pie" else None,
        xaxis={"gridcolor": "#F1F5F9", "linecolor": "#E2EEFA"},
        yaxis={"gridcolor": "#E2EEFA", "zerolinecolor": "#CBE5FF"},
        legend={"orientation": "h", "yanchor": "bottom", "y": -0.22, "xanchor": "left", "x": 0},
    )
    return fig


def render_chart(spec: ChartSpec, table: ResultTable) -> None:
    """Отображает график или сообщение при пустых данных."""
    st.markdown(
        f'<div class="cl-panel-box" style="padding:8px 12px;margin-bottom:8px;">'
        f'<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">'
        f'<span class="cl-pill">Период: {html.escape(spec.period_label)}</span>'
        f'<span class="cl-pill">Фильтры: {html.escape(spec.filters_label)}</span>'
        f'<span class="cl-pill">Единицы: {html.escape(spec.units_label)}</span>'
        f'</div>'
        f'</div>',
        unsafe_allow_html=True,
    )
    if not table.rows:
        st.info("; ".join(spec.notes) if spec.notes else "Нет данных за выбранный период.")
        return
    if spec.notes:
        st.caption("; ".join(spec.notes))
    fig = build_plotly_figure(spec, table)
    st.plotly_chart(fig, width="stretch")


__all__ = ["build_plotly_figure", "render_chart"]
