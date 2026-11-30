"""Компонент отображения сообщений диалога всех четырёх видов ответа (CODELINK)."""

from __future__ import annotations

import html

import streamlit as st

from agent.schemas import (
    AgentResponse,
    AnalyticsResult,
    ClarificationRequest,
    RefusalResult,
    TimeoutOrErrorResult,
)
from ui.components.report_view import render_analytics_result
from ui.components.trace_view import render_harness_steps, render_trace


def render_agent_response(response: AgentResponse) -> None:
    """Отрисовывает любой из 4 видов ``AgentResponse`` в оформлении CODELINK."""
    render_harness_steps(response.trace)

    if isinstance(response, AnalyticsResult):
        render_analytics_result(response)
    elif isinstance(response, ClarificationRequest):
        st.markdown(
            f'<div class="cl-hitl-card">'
            f'<div class="cl-card-kicker cobalt">Требуется уточнение параметров до расчёта (HITL • {html.escape(response.blocking_reason)})</div>'
            f'<div style="font-size:14px;line-height:1.55;color:var(--text-primary);">{html.escape(response.question)}</div>'
            f'</div>',
            unsafe_allow_html=True,
        )
        render_trace(response.trace)
    elif isinstance(response, RefusalResult):
        st.markdown(
            f'<div class="cl-alert-card danger">'
            f'<div class="cl-card-kicker danger">Операция отклонена политикой безопасности / качества ({html.escape(response.reason_code)})</div>'
            f'<p style="font-size:14px;line-height:1.55;margin-bottom:8px;color:var(--text-primary);">{html.escape(response.message)}</p>'
            f'<div style="font-size:12.5px;color:#7F1D1D;"><strong>Альтернатива:</strong> {html.escape(response.alternative)}</div>'
            f'</div>',
            unsafe_allow_html=True,
        )
        render_trace(response.trace)
    elif isinstance(response, TimeoutOrErrorResult):
        stopped = response.stopped_at_step.value if response.stopped_at_step else "—"
        st.markdown(
            f'<div class="cl-alert-card warning">'
            f'<div class="cl-card-kicker warning">Остановка выполнения ({html.escape(response.reason_code)}) • Шаг: {html.escape(stopped)}</div>'
            f'<p style="font-size:14px;line-height:1.55;margin:0;color:var(--text-primary);">{html.escape(response.message)}</p>'
            f'</div>',
            unsafe_allow_html=True,
        )
        render_trace(response.trace)


__all__ = ["render_agent_response"]
