"""Компонент раскрываемой карточки трассировки и бокового инспектора аудита (UI-7)."""

from __future__ import annotations

import html

import streamlit as st

from agent.schemas import MAX_DURATION_SEC, MAX_STEPS, StepName, TraceCard
from data_layer.card import CardService
from data_layer.db import Settings

_STEP_LABELS: dict[StepName, str] = {
    StepName.ANALYZE: "1. Контекст и гарды",
    StepName.PLAN: "2. План NL2SQL",
    StepName.EXECUTE: "3. Валидация и SQL",
    StepName.RENDER: "4. График и резюме",
    StepName.VERIFY: "5. Сверка фактов",
}


def format_duration_sec(ms: int) -> str:
    """Форматирует миллисекунды в секунды (только форматирование, без расчётов)."""
    return f"{ms / 1000.0:.2f} с"


def render_harness_steps(trace: TraceCard) -> None:
    """Отображает компактную плашку Harness с шагами и таймингом как в дизайн-макете."""
    pills_html: list[str] = []
    for step in trace.steps:
        label = _STEP_LABELS.get(step.name, step.name.value)
        dur = f"{step.duration_ms / 1000.0:.2f}с"
        css_cls = "ok"
        icon = "✓"
        if step.status.value == "repaired":
            css_cls = "repaired"
            icon = "↻"
        elif step.status.value == "failed":
            css_cls = "failed"
            icon = "✕"
        elif step.status.value == "skipped":
            css_cls = ""
            icon = "·"
        pills_html.append(
            f'<span class="cl-step-pill {css_cls}">{icon} {html.escape(label)} ({dur})</span>'
        )

    if not pills_html:
        pills_html.append('<span class="cl-step-pill">Шаги не зафиксированы</span>')

    sql_ms = max(0, trace.total_ms - trace.llm_ms)
    timing_text = (
        f"{format_duration_sec(trace.total_ms)} / {int(MAX_DURATION_SEC)} с "
        f"(LLM: {format_duration_sec(trace.llm_ms)}, прочее/SQL: {format_duration_sec(sql_ms)})"
    )
    sql_badge = (
        '<span class="cl-pill success">SQL EXECUTED</span>'
        if trace.sql_executed
        else '<span class="cl-pill warning">NO SQL</span>'
    )

    st.markdown(
        f'<div class="cl-harness-box">'
        f'<div class="cl-harness-header">'
        f'<span>✓ Ход рассуждений и Harness ({trace.steps_used}/{MAX_STEPS} шагов)</span>'
        f'<span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        f'{sql_badge}'
        f'<span class="cl-harness-timing">{html.escape(timing_text)}</span>'
        f'</span>'
        f'</div>'
        f'<div class="cl-harness-steps">{"".join(pills_html)}</div>'
        f'</div>',
        unsafe_allow_html=True,
    )


def render_trace(trace: TraceCard) -> None:
    """Отображает карточку трассировки под любым видом ответа агента."""
    with st.expander(
        f"Трассировка ({trace.trace_id}): шагов {trace.steps_used}/{MAX_STEPS}, "
        f"время {trace.total_ms} мс, LLM {trace.llm_ms} мс",
        expanded=False,
    ):
        if trace.sources:
            src_lines = [
                f"{s.dataset_display_name} ({', '.join(s.tables)})"
                for s in trace.sources
            ]
            st.markdown(f"**Источники:** {'; '.join(src_lines)}")
        if trace.period:
            st.markdown(f"**Период:** {trace.period}")
        if trace.filters:
            f_text = ", ".join(f"{f.field} {f.operator} {f.value}" for f in trace.filters)
            st.markdown(f"**Фильтры:** {f_text}")
        if trace.formulas:
            for f in trace.formulas:
                st.markdown(f"- Формула `{f.name}`: `{f.expression}`")
        if trace.sql:
            st.code(trace.sql, language="sql")
        if trace.steps:
            st.dataframe(
                [
                    {
                        "Шаг": s.idx,
                        "Этап": _STEP_LABELS.get(s.name, s.name.value),
                        "Статус": s.status.value,
                        "Длительность, мс": s.duration_ms,
                        "Попытки LLM": s.llm_attempts,
                        "Ремонт": ", ".join(s.repairs) if s.repairs else "—",
                    }
                    for s in trace.steps
                ],
                width="stretch",
                hide_index=True,
            )


def render_inspector_drawer(
    settings: Settings,
    user_id: str,
    dataset_id: str | None,
    trace: TraceCard | None,
) -> None:
    """Правая панель «Инспектор аудита и трассировки»: вкладки Трассировка и Словарь."""
    st.markdown(
        '<div class="cl-inspector-panel">'
        '<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">'
        '<div style="font-family:var(--font-heading);font-size:17px;font-weight:600;letter-spacing:0.03em;">'
        'ИНСПЕКТОР АУДИТА И ТРАССИРОВКИ</div>'
        '<span class="cl-pill">AST GUARD</span>'
        '</div></div>',
        unsafe_allow_html=True,
    )

    tab_trace, tab_dict = st.tabs(["Трассировка", "Словарь метрик"])

    with tab_trace:
        if trace is None:
            st.markdown(
                '<div class="cl-inspector-card">'
                '<div style="font-weight:700;color:var(--brand-cobalt);margin-bottom:6px;">SQL-валидатор (AST Guard)</div>'
                '<div class="cl-mono-box">Задайте вопрос агенту, чтобы увидеть проверенный SQL, шаги и тайминги.</div>'
                '</div>',
                unsafe_allow_html=True,
            )
        else:
            sql_preview = trace.sql or "SQL не выполнялся (остановка на шаге анализа / HITL / отказ)"
            limit_ms = int(MAX_DURATION_SEC * 1000)
            total_pct = min(100, max(2, int(trace.total_ms * 100 / limit_ms))) if trace.total_ms else 0
            llm_pct = min(100, max(2, int(trace.llm_ms * 100 / limit_ms))) if trace.llm_ms else 0
            st.markdown(
                f'<div class="cl-inspector-card">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">'
                f'<span style="font-weight:700;color:var(--brand-cobalt);">SQL-валидатор (AST Guard)</span>'
                f'<span class="cl-pill {"success" if trace.sql_executed else "warning"}">{"READ-ONLY OK" if trace.sql_executed else "NO SQL"}</span>'
                f'</div>'
                f'<div class="cl-mono-box">{html.escape(sql_preview)}</div>'
                f'</div>'
                f'<div class="cl-inspector-card">'
                f'<div style="font-weight:700;margin-bottom:8px;">Тайминги Harness (лимит {int(MAX_DURATION_SEC)} с)</div>'
                f'<div>Общее время: <strong>{format_duration_sec(trace.total_ms)}</strong> ({trace.total_ms} мс)</div>'
                f'<div class="cl-progress-track"><div class="cl-progress-fill" style="width:{total_pct}%;"></div></div>'
                f'<div>Время LLM: <strong>{format_duration_sec(trace.llm_ms)}</strong> ({trace.llm_ms} мс)</div>'
                f'<div class="cl-progress-track"><div class="cl-progress-fill" style="width:{llm_pct}%;"></div></div>'
                f'<div style="color:var(--text-secondary);font-size:11.5px;">Шагов выполнено: <strong>{trace.steps_used}/{MAX_STEPS}</strong> • ID: <code>{html.escape(trace.trace_id)}</code></div>'
                f'</div>',
                unsafe_allow_html=True,
            )
            if trace.formulas:
                formulas_html = "".join(
                    f'<div style="margin-top:6px;"><strong>{html.escape(f.name)}</strong>'
                    f'<div class="cl-mono-box" style="margin-top:3px;">{html.escape(f.expression)}</div></div>'
                    for f in trace.formulas
                )
                st.markdown(
                    f'<div class="cl-inspector-card"><div style="font-weight:700;">Применённые формулы</div>{formulas_html}</div>',
                    unsafe_allow_html=True,
                )

    with tab_dict:
        if not dataset_id:
            st.info("Выберите активный датасет в боковой панели.")
            return
        try:
            card = CardService(settings).load(user_id, dataset_id)
        except (PermissionError, LookupError) as exc:
            st.warning(str(exc))
            return

        st.caption(f"Версия карточки: v{card.version} • Пользовательских метрик: {len(card.metrics)}")
        if card.metrics:
            for m in card.metrics:
                unit_badge = f'<span class="cl-pill">{html.escape(m.unit or "—")}</span>'
                st.markdown(
                    f'<div class="cl-inspector-card">'
                    f'<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;font-weight:700;">'
                    f'<span>{html.escape(m.name)}</span>'
                    f'{unit_badge}'
                    f'</div>'
                    f'<div class="cl-mono-box" style="margin-top:6px;">{html.escape(m.sql_expression)}</div>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
        else:
            st.caption("Пользовательских метрик пока нет. Поля с ролью measure:")
            for col in card.measure_columns()[:8]:
                st.markdown(
                    f'<div class="cl-inspector-card">'
                    f'<div style="display:flex;justify-content:space-between;align-items:center;font-weight:700;">'
                    f'<span>{html.escape(col.business_name)}</span>'
                    f'<span class="cl-pill">{html.escape(col.unit or "ед. не задана")}</span>'
                    f'</div>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
        if st.button("Открыть редактор карточки", key="inspector_open_card_btn", width="stretch"):
            st.session_state["active_page"] = "Карточка данных"
            st.rerun()


__all__ = [
    "format_duration_sec",
    "render_harness_steps",
    "render_inspector_drawer",
    "render_trace",
]
