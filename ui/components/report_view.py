"""Компонент отображения результата аналитики (таблица, график, «Факты/Гипотезы») в стиле CODELINK."""

from __future__ import annotations

import html

import streamlit as st

from agent.schemas import AnalyticsResult, ResultTable
from ui.components.chart_view import render_chart
from ui.components.trace_view import render_trace
from ui.theme import render_kpi_strip


def format_result_rows(table: ResultTable) -> list[dict[str, str]]:
    """Форматирует значения ``ResultTable`` для показа без пересчёта (UI-8)."""
    records: list[dict[str, str]] = []
    for row in table.rows:
        item: dict[str, str] = {}
        for col, val in zip(table.columns, row, strict=True):
            header = f"{col.name} [{col.unit}]" if col.unit else col.name
            if val is None:
                item[header] = "—"
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                num = float(val)
                item[header] = (
                    f"{int(val)}"
                    if isinstance(val, int) or num.is_integer()
                    else f"{num:.{col.decimals}f}"
                )
            else:
                item[header] = str(val)
        records.append(item)
    return records


def _format_cell_display(val: object, decimals: int, unit: str | None) -> str:
    if val is None:
        return "—"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        num = float(val)
        formatted = f"{int(val):,}".replace(",", " ") if (isinstance(val, int) or num.is_integer()) else f"{num:,.{decimals}f}".replace(",", " ")
        return f"{formatted} {unit}" if unit else formatted
    return str(val)


def render_analytics_result(result: AnalyticsResult) -> None:
    """Рендерит полный ``AnalyticsResult`` в карточке CODELINK."""
    # Мета-полоса из готовых полей ответа (без вычислений)
    metric_cols = [c for c in result.table.columns if c.kind == "metric"]
    kpi_items: list[tuple[str, str, str]] = [
        ("Строк в ответе", str(result.table.row_count_total), ""),
        ("Период", result.chart.period_label, "primary"),
        ("Единицы измерения", result.chart.units_label, "cobalt"),
    ]
    if metric_cols and result.table.rows:
        y_first = result.chart.y_fields[0] if result.chart.y_fields else None
        target_metric = next((c for c in metric_cols if c.name == y_first), metric_cols[0])
        m_idx = result.table.columns.index(target_metric)
        target_row = result.table.rows[0] if result.chart.chart_type == "pie" else result.table.rows[-1]
        val_display = _format_cell_display(target_row[m_idx], target_metric.decimals, target_metric.unit)
        label = f"{target_metric.name} ({target_row[0]})"
        kpi_items[0] = (label, val_display, "")

    render_kpi_strip(kpi_items)  # type: ignore[arg-type]

    # График и таблица в единой сетке
    col_chart, col_table = st.columns([1.15, 1.0], gap="medium")
    with col_chart:
        st.markdown('<div class="cl-section-title">Визуализация</div>', unsafe_allow_html=True)
        render_chart(result.chart, result.table)

    with col_table:
        st.markdown('<div class="cl-section-title">Таблица результатов</div>', unsafe_allow_html=True)
        if result.table.truncated:
            st.caption(
                f"Показаны первые {len(result.table.rows)} строк (всего {result.table.row_count_total})."
            )
        st.dataframe(format_result_rows(result.table), width="stretch", hide_index=True)

    # Управленческое резюме: строгое разделение «Факты» / «Гипотезы»
    facts_html = "".join(
        f"<li>{html.escape(fact.text)}</li>" for fact in result.summary.facts
    )
    hyps_html = "".join(
        f'<li><span class="cl-hypothesis-badge">{html.escape(hyp.label)}</span>'
        f'<span style="color:var(--text-secondary);">{html.escape(hyp.text)}</span></li>'
        for hyp in result.summary.hypotheses
    )
    facts_mode_badge = (
        "LLM + FactChecker" if result.facts_render == "llm_checked" else "Детерминированный шаблон"
    )

    hyps_section = (
        '<div style="font-size:12px;font-weight:700;color:var(--text-secondary);margin:8px 0 4px;">Гипотезы</div>'
        f'<ul class="cl-summary-list">{hyps_html}</ul>'
        if hyps_html
        else ""
    )

    st.markdown(
        f'<div class="cl-report-card">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">'
        f'<div class="cl-section-title" style="margin:0;">Управленческое резюме</div>'
        f'<span class="cl-pill">{html.escape(facts_mode_badge)}</span>'
        f"</div>"
        f'<div style="font-size:12px;font-weight:700;color:var(--brand-cobalt);margin-bottom:4px;">Факты (подтверждены SQL)</div>'
        f'<ul class="cl-summary-list">{facts_html}</ul>'
        f"{hyps_section}"
        f"</div>",
        unsafe_allow_html=True,
    )

    render_trace(result.trace)


__all__ = ["format_result_rows", "render_analytics_result"]
