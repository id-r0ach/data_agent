"""Сайдбар Streamlit в стилистике CODELINK Data-Agent: навигация, источники, отчёты, история."""

from __future__ import annotations

import html

import streamlit as st

from agent.schemas import MAX_DURATION_SEC
from data_layer.chat_store import ChatStore
from data_layer.db import META_SCHEMA_VERSION, Settings
from data_layer.meta_store import DatasetStore
from data_layer.reports_store import ReportsStore
from llm.config import LLMConfigError, describe_settings, load_settings
from ui.theme import logo_svg

DEFAULT_USER_ID = "analyst-01"
PAGES: tuple[str, ...] = ("Чат", "Данные", "Карточка данных", "Сохранённые отчёты")


def _reset_chat_session() -> None:
    for key in (
        "active_session_id",
        "prior_context",
        "last_agent_response",
        "last_question",
        "chat_busy",
        "pending_question",
        "opened_report_id",
        "opened_report_record",
    ):
        st.session_state.pop(key, None)


def render_sidebar(settings: Settings) -> tuple[str, str | None, str]:
    """Отрисовывает сайдбар CODELINK и возвращает ``(user_id, active_dataset_id, active_page)``."""
    if st.session_state.get("active_page") not in PAGES:
        st.session_state["active_page"] = "Чат"

    with st.sidebar:
        st.markdown(
            f'<div class="cl-brand-header">{logo_svg(34)}'
            f'<div><div class="cl-brand-title">CODELINK</div>'
            f'<div class="cl-brand-subtitle">Data-Agent • TRL 4</div></div></div>',
            unsafe_allow_html=True,
        )

        if st.button("＋ Новый чат", type="primary", width="stretch", key="sidebar_new_chat"):
            _reset_chat_session()
            st.session_state["active_page"] = "Чат"
            st.rerun()

        # Разделы приложения
        st.markdown('<div class="cl-sidebar-section">Навигация</div>', unsafe_allow_html=True)
        current_page = str(st.session_state.get("active_page", "Чат"))
        nav_cols = st.columns(2)
        nav_labels = {
            "Чат": "Чат",
            "Данные": "Данные",
            "Карточка данных": "Карточка",
            "Сохранённые отчёты": "Отчёты",
        }
        for idx, page_name in enumerate(PAGES):
            is_active = current_page == page_name
            label = f"● {nav_labels[page_name]}" if is_active else nav_labels[page_name]
            if nav_cols[idx % 2].button(
                label,
                key=f"nav_btn_{page_name}",
                width="stretch",
            ):
                st.session_state["active_page"] = page_name
                st.rerun()

        # Профиль пользователя (UI-4: явный виджет, сброс контекста при смене)
        st.markdown('<div class="cl-sidebar-section">Профиль аналитика</div>', unsafe_allow_html=True)
        prev_user = st.session_state.get("user_id", DEFAULT_USER_ID)
        user_id = st.text_input("ID пользователя", value=prev_user, key="user_id_input").strip()
        if not user_id:
            user_id = DEFAULT_USER_ID

        if user_id != prev_user:
            st.session_state["user_id"] = user_id
            st.session_state.pop("active_dataset_id", None)
            _reset_chat_session()
        else:
            st.session_state["user_id"] = user_id

        # Источники данных (FR-1 / FR-2)
        st.markdown('<div class="cl-sidebar-section">Источники данных (FR-1)</div>', unsafe_allow_html=True)
        datasets = DatasetStore(settings).list_datasets(user_id)
        ready = [ds for ds in datasets if ds.status == "ready"]
        if ready:
            options = {ds.dataset_id: f"{ds.display_name} ({ds.n_rows_total} стр.)" for ds in ready}
            ds_ids = list(options.keys())
            current_ds = st.session_state.get("active_dataset_id")
            idx = ds_ids.index(current_ds) if current_ds in ds_ids else 0
            selected_ds = st.selectbox(
                "Активный датасет",
                options=ds_ids,
                index=idx,
                format_func=lambda k: options[k],
                label_visibility="collapsed",
            )
            if selected_ds != current_ds:
                st.session_state["active_dataset_id"] = selected_ds
                _reset_chat_session()

            active_summary = next((d for d in ready if d.dataset_id == selected_ds), ready[0])
            st.markdown(
                f'<div class="cl-source-meta">'
                f'<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{html.escape(active_summary.source_filename)}</span>'
                f'<span class="cl-pill">{active_summary.n_rows_total} строк</span>'
                f'</div>',
                unsafe_allow_html=True,
            )
        else:
            st.session_state["active_dataset_id"] = None
            st.info("Нет готовых датасетов. Загрузите .xlsx во вкладке «Данные».")

        if st.button("Словарь метрик (FR-2)", key="sidebar_open_card", width="stretch"):
            st.session_state["active_page"] = "Карточка данных"
            st.rerun()

        # Сохранённые отчёты (быстрый доступ)
        reports = ReportsStore(settings).list_reports(user_id)
        if reports:
            st.markdown('<div class="cl-sidebar-section">Сохранённые отчёты</div>', unsafe_allow_html=True)
            for rep in reports[:4]:
                short_name = rep.name if len(rep.name) <= 28 else f"{rep.name[:26]}…"
                if st.button(short_name, key=f"sidebar_rep_{rep.report_id}", width="stretch"):
                    st.session_state["active_page"] = "Сохранённые отчёты"
                    st.session_state["selected_report_id"] = rep.report_id
                    st.rerun()

        # История диалогов (FR-8)
        sessions = ChatStore(settings).sessions(user_id, limit=5)
        if sessions:
            st.markdown('<div class="cl-sidebar-section">История диалогов</div>', unsafe_allow_html=True)
            active_sid = st.session_state.get("active_session_id")
            for sess in sessions:
                title = (sess.title or f"Диалог {sess.session_id[:8]}").strip()
                if len(title) > 26:
                    title = f"{title[:24]}…"
                prefix = "▸ " if sess.session_id == active_sid else ""
                if st.button(f"{prefix}{title}", key=f"sidebar_sess_{sess.session_id}", width="stretch"):
                    st.session_state["active_dataset_id"] = sess.dataset_id
                    st.session_state["active_session_id"] = sess.session_id
                    st.session_state["active_page"] = "Чат"
                    st.session_state.pop("last_agent_response", None)
                    st.session_state.pop("prior_context", None)
                    st.rerun()

        # Статус контура безопасности и LLM
        try:
            llm_cfg = describe_settings(load_settings(require_key=True))
            llm_line = f"LLM: {html.escape(llm_cfg.model)} • Лимит {int(MAX_DURATION_SEC)} с"
        except LLMConfigError:
            llm_line = "LLM не настроен (.env)"

        st.markdown(
            f'<div class="cl-sidebar-footer">'
            f'<strong style="color:#0B3EF5;">Контур безопасности (NFR-1/2):</strong><br />'
            f'Read-Only SQL • Изоляция по user_id<br />'
            f'<span style="color:#64748B;">Схема v{META_SCHEMA_VERSION} • {llm_line}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

        return user_id, st.session_state.get("active_dataset_id"), str(st.session_state["active_page"])


__all__ = ["DEFAULT_USER_ID", "PAGES", "render_sidebar"]
