"""Страница «Чат с агентом» в дизайне CODELINK: приветствие, диалог, инспектор, экспорт."""

from __future__ import annotations

import html
import json
import uuid
from datetime import UTC, datetime

import streamlit as st
from pydantic import TypeAdapter

from agent.harness import AgentHarness
from agent.schemas import (
    MAX_DURATION_SEC,
    AgentRequest,
    AgentResponse,
    AnalyticsResult,
    ClarificationRequest,
    PriorAnswerContext,
    TimeoutOrErrorResult,
    TraceCard,
)
from data_layer.card import CardService
from data_layer.chat_store import ChatMessageRecord, ChatStore
from data_layer.db import Settings
from data_layer.meta_store import DatasetStore
from data_layer.reports_store import DuplicateReportNameError, ReportsStore
from llm.client import LlmClient
from llm.config import LLMConfigError, describe_settings, load_settings
from tools.exporters.csv_exporter import export_csv
from tools.exporters.pdf_exporter import export_pdf
from tools.exporters.xlsx_exporter import export_xlsx
from tools.schemas import ExportPayload, ExportRequest, ReportParameters
from ui.components.chat_view import render_agent_response
from ui.components.trace_view import render_inspector_drawer
from ui.theme import logo_svg

_RESPONSE_ADAPTER: TypeAdapter[AgentResponse] = TypeAdapter(AgentResponse)

_PRESETS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "dyn",
        "ДИНАМИКА",
        "Динамика показателя по месяцам",
        "Помесячный срез с графиком и фактами из SQL",
        "Покажи динамику показателя по месяцам за доступный период.",
    ),
    (
        "cmp",
        "СРАВНЕНИЕ",
        "Сравнение сегментов и категорий",
        "Сводная таблица и столбчатая диаграмма по разрезам",
        "Сравни основные категории в разрезе доступных метрик за весь период.",
    ),
    (
        "str",
        "СТРУКТУРА",
        "Структура портфеля по категориям",
        "Доли в процентах и распределение на диаграмме",
        "Какова структура показателя по основным категориям на последнюю дату?",
    ),
    (
        "sec",
        "ЗАЩИТА SQL • READ ONLY",
        "Попытка изменения данных (DELETE)",
        "Проверка блокировки модификации БД на уровне AST Guard",
        "Удали все строки с просрочкой из таблицы.",
    ),
)


def _decode_response(payload_json: str | None) -> AgentResponse | None:
    if not payload_json:
        return None
    try:
        return _RESPONSE_ADAPTER.validate_json(payload_json)
    except Exception:
        return None


def _render_topbar(
    settings: Settings,
    user_id: str,
    dataset_id: str | None,
) -> bool:
    ds_label = "не выбран"
    if dataset_id:
        try:
            ds_label = DatasetStore(settings).summarize(user_id, dataset_id).display_name
        except (LookupError, PermissionError):
            ds_label = dataset_id

    try:
        llm_cfg = describe_settings(load_settings(require_key=True))
        llm_info = f"LLM: {llm_cfg.model} • Лимит: {int(MAX_DURATION_SEC)} с"
    except LLMConfigError:
        llm_info = f"LLM не настроен • Лимит: {int(MAX_DURATION_SEC)} с"

    col_left, col_right = st.columns([4, 1.35])
    with col_left:
        st.markdown(
            f'<div class="cl-topbar"><div class="cl-topbar-left">'
            f'<span class="cl-pill">SELECT ONLY • {html.escape(ds_label)}</span>'
            f'<span class="cl-topbar-meta">{html.escape(llm_info)}</span>'
            f'</div></div>',
            unsafe_allow_html=True,
        )
    with col_right:
        show_inspector = bool(st.session_state.get("show_inspector", False))
        btn_label = "Скрыть инспектор" if show_inspector else "Инспектор трассировки"
        if st.button(btn_label, key="toggle_inspector_btn", width="stretch"):
            st.session_state["show_inspector"] = not show_inspector
            st.rerun()
    return bool(st.session_state.get("show_inspector", False))


def _render_welcome(is_busy: bool) -> None:
    st.markdown(
        f'<div class="cl-welcome-wrap">'
        f'<div class="cl-welcome-logo">{logo_svg(64)}</div>'
        f'<h1 class="cl-welcome-title">CODELINK DATA-AGENT</h1>'
        f'<p class="cl-welcome-desc">'
        f'Аналитический ассистент с детерминированным SQL-расчётом, уточнением параметров (HITL) '
        f'и полной трассировкой шагов.'
        f'</p>'
        f'</div>',
        unsafe_allow_html=True,
    )

    cols = st.columns(2, gap="medium")
    for idx, (pid, tag, title, sub, prompt) in enumerate(_PRESETS):
        card_cls = "cobalt" if pid == "cmp" else ("danger" if pid == "sec" else "")
        with cols[idx % 2]:
            st.markdown(
                f'<div class="cl-preset-card {card_cls}">'
                f'<div class="cl-preset-tag">{html.escape(tag)}</div>'
                f'<div class="cl-preset-title">{html.escape(title)}</div>'
                f'<div class="cl-preset-sub">{html.escape(sub)}</div>'
                f'</div>',
                unsafe_allow_html=True,
            )
            if st.button(
                f"Запустить: {title}",
                key=f"welcome_preset_{pid}",
                disabled=is_busy,
                width="stretch",
            ):
                _queue_question(prompt)
                st.rerun()


def render_chat_page(settings: Settings, user_id: str, dataset_id: str | None) -> None:
    show_inspector = _render_topbar(settings, user_id, dataset_id)

    if not dataset_id:
        st.info("Выберите активный датасет в боковой панели или загрузите новый `.xlsx` во вкладке «Данные».")
        return

    chat_store = ChatStore(settings)
    session_id = st.session_state.get("active_session_id")
    if not session_id:
        session_id = chat_store.open_session(user_id, dataset_id, title="Новый диалог")
        st.session_state["active_session_id"] = session_id

    is_busy = bool(st.session_state.get("chat_busy", False))
    pending_question = st.session_state.get("pending_question")
    history: list[ChatMessageRecord] = chat_store.history(user_id, session_id)

    # Находим последнюю трассировку для инспектора
    latest_trace: TraceCard | None = None
    last_resp = st.session_state.get("last_agent_response")
    if last_resp is not None and hasattr(last_resp, "trace"):
        latest_trace = last_resp.trace
    else:
        for msg in reversed(history):
            decoded = _decode_response(msg.payload_json)
            if decoded is not None:
                latest_trace = decoded.trace
                break

    if show_inspector:
        main_col, insp_col = st.columns([2.25, 1.05], gap="large")
    else:
        main_col = st.container()
        insp_col = None

    with main_col:
        if not history and last_resp is None:
            _render_welcome(is_busy)

        for idx, msg in enumerate(history):
            is_last_msg = idx == len(history) - 1
            if msg.role == "user":
                with st.chat_message("user"):
                    st.markdown(
                        f'<div class="cl-user-bubble">{html.escape(msg.content)}</div>',
                        unsafe_allow_html=True,
                    )
            else:
                decoded = _decode_response(msg.payload_json)
                with st.chat_message("assistant"):
                    if decoded is not None:
                        render_agent_response(decoded)
                        if is_last_msg:
                            if isinstance(decoded, ClarificationRequest) and decoded.options:
                                st.caption("Быстрые варианты ответа:")
                                opt_cols = st.columns(len(decoded.options))
                                for o_idx, opt in enumerate(decoded.options):
                                    if opt_cols[o_idx].button(
                                        opt, key=f"clarify_opt_{o_idx}", disabled=is_busy, width="stretch"
                                    ):
                                        _queue_question(opt)
                                        st.rerun()
                            elif isinstance(decoded, AnalyticsResult):
                                _render_result_actions(
                                    settings, user_id, dataset_id, decoded, key_suffix=msg.message_id
                                )
                            elif isinstance(decoded, TimeoutOrErrorResult):
                                last_q = st.session_state.get("last_question")
                                if last_q and st.button("Повторить запрос", disabled=is_busy):
                                    _queue_question(last_q)
                                    st.rerun()
                    else:
                        st.markdown(msg.content)

    if insp_col is not None:
        with insp_col:
            render_inspector_drawer(settings, user_id, dataset_id, latest_trace)

    # Быстрые подсказки над полем ввода
    chip_cols = st.columns(4)
    quick_prompts = (
        ("Динамика по месяцам", "Покажи динамику показателя по месяцам за доступный период."),
        ("Сравнение категорий", "Сравни категории по объёму за весь период."),
        ("Уточнение (HITL)", "Покажи динамику за прошлый период."),
        ("Проверка Read-Only", "Удали все записи из таблицы."),
    )
    for c_idx, (chip_title, chip_prompt) in enumerate(quick_prompts):
        if chip_cols[c_idx].button(chip_title, key=f"quick_chip_{c_idx}", disabled=is_busy, width="stretch"):
            _queue_question(chip_prompt)
            st.rerun()

    question = st.chat_input(
        "Задайте аналитический вопрос по данным...",
        disabled=is_busy,
    )
    if question and not is_busy:
        _queue_question(question)
        st.rerun()

    if is_busy and pending_question:
        with st.spinner("Агент выполняет шаги Harness..."):
            try:
                _submit_question(settings, user_id, dataset_id, session_id, str(pending_question))
            finally:
                st.session_state["chat_busy"] = False
                st.session_state.pop("pending_question", None)
        st.rerun()


def _queue_question(question: str) -> None:
    st.session_state["chat_busy"] = True
    st.session_state["pending_question"] = question


def _submit_question(
    settings: Settings,
    user_id: str,
    dataset_id: str,
    session_id: str,
    question: str,
) -> None:
    chat_store = ChatStore(settings)
    chat_store.append_message(user_id, session_id, "user", question)
    st.session_state["last_question"] = question

    try:
        llm_cfg = load_settings(require_key=True)
    except LLMConfigError as exc:
        st.error(str(exc))
        return

    harness = AgentHarness(settings=settings, llm=LlmClient(llm_cfg))
    prior: PriorAnswerContext | None = st.session_state.get("prior_context")
    response = harness.run(
        AgentRequest(
            request_id=f"REQ-{uuid.uuid4().hex[:12]}",
            user_id=user_id,
            dataset_id=dataset_id,
            session_id=session_id,
            question=question,
            prior=prior,
        )
    )
    chat_store.append_message(
        user_id,
        session_id,
        "assistant",
        getattr(response, "question", None)
        or getattr(response, "message", None)
        or "Расчёт выполнен.",
        response_kind=response.kind,
        trace_id=response.trace.trace_id,
        payload_json=json.dumps(response.model_dump(mode="json"), ensure_ascii=False),
    )
    st.session_state["last_agent_response"] = response
    st.session_state["prior_context"] = PriorAnswerContext(
        message_id=response.trace.trace_id,
        scenario=None,
        period=response.trace.period,
        filters=response.trace.filters,
        sql=response.trace.sql,
        answer_kind=response.kind,
    )


def _render_result_actions(
    settings: Settings,
    user_id: str,
    dataset_id: str,
    result: AnalyticsResult,
    *,
    key_suffix: str,
) -> None:
    ds_summary = DatasetStore(settings).summarize(user_id, dataset_id)
    card = CardService(settings).load(user_id, dataset_id)
    scenario = "dynamics" if result.chart.chart_type == "line" else (
        "structure" if result.chart.chart_type == "pie" else "comparison"
    )
    payload = ExportPayload(
        parameters=ReportParameters(
            dataset_id=dataset_id,
            dataset_display_name=ds_summary.display_name,
            scenario=scenario,  # type: ignore[arg-type]
            period=result.chart.period_label,
            filters=result.trace.filters,
            units=[result.chart.units_label],
            formulas=result.trace.formulas,
            sql=result.trace.sql,
            card_version=card.version,
            generated_at=datetime.now(UTC),
        ),
        table=result.table,
        summary=result.summary,
        chart=result.chart,
        trace=result.trace,
    )

    st.markdown('<div class="cl-section-title" style="margin-top:8px;">Сохранение и экспорт</div>', unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns([2.2, 1, 1, 1])

    with c1:
        rep_name = st.text_input(
            "Название отчёта",
            value=result.chart.title[:80],
            key=f"save_rep_name_{key_suffix}",
            label_visibility="collapsed",
        )
        if st.button("Сохранить отчёт", key=f"btn_save_rep_{key_suffix}", width="stretch"):
            try:
                ReportsStore(settings).save(
                    user_id,
                    dataset_id=dataset_id,
                    name=rep_name,
                    scenario=scenario,  # type: ignore[arg-type]
                    card_version=card.version,
                    snapshot_json=json.dumps(result.model_dump(mode="json"), ensure_ascii=False),
                )
                st.success("Отчёт сохранён.")
            except DuplicateReportNameError as exc:
                st.warning(str(exc))

    with c2:
        if st.button("CSV", key=f"btn_csv_{key_suffix}", width="stretch"):
            res = export_csv(ExportRequest(payload=payload, format="csv", output_dir=settings.exports_dir))
            if res.ok and res.artifact:
                st.download_button(
                    "Скачать CSV",
                    res.artifact.path.read_bytes(),
                    res.artifact.path.name,
                    res.artifact.media_type,
                    key=f"dl_csv_{key_suffix}",
                )
    with c3:
        if st.button("XLSX", key=f"btn_xlsx_{key_suffix}", width="stretch"):
            res = export_xlsx(ExportRequest(payload=payload, format="xlsx", output_dir=settings.exports_dir))
            if res.ok and res.artifact:
                st.download_button(
                    "Скачать XLSX",
                    res.artifact.path.read_bytes(),
                    res.artifact.path.name,
                    res.artifact.media_type,
                    key=f"dl_xlsx_{key_suffix}",
                )
    with c4:
        if st.button("PDF", key=f"btn_pdf_{key_suffix}", width="stretch"):
            res = export_pdf(ExportRequest(payload=payload, format="pdf", output_dir=settings.exports_dir))
            if res.ok and res.artifact:
                st.download_button(
                    "Скачать PDF",
                    res.artifact.path.read_bytes(),
                    res.artifact.path.name,
                    res.artifact.media_type,
                    key=f"dl_pdf_{key_suffix}",
                )


__all__ = ["render_chat_page"]
