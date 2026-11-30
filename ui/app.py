"""Точка входа Streamlit-приложения CODELINK Data-Agent (T083)."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import streamlit as st  # noqa: E402

from data_layer.db import SchemaVersionError, Settings, init_storage, sweep_importing  # noqa: E402
from ui.pages.card_page import render_card_page  # noqa: E402
from ui.pages.chat_page import render_chat_page  # noqa: E402
from ui.pages.data_page import render_data_page  # noqa: E402
from ui.pages.reports_page import render_reports_page  # noqa: E402
from ui.sidebar import render_sidebar  # noqa: E402
from ui.theme import inject_codelink_css  # noqa: E402


def main() -> None:
    st.set_page_config(
        page_title="CODELINK Data-Agent • Аналитический ассистент",
        page_icon="💠",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    inject_codelink_css()
    settings = Settings.default()

    try:
        init_storage(settings)
        sweep_importing(settings)
    except SchemaVersionError as exc:
        st.error(f"Ошибка версии схемы БД: {exc}")
        return

    user_id, active_dataset_id, page = render_sidebar(settings)

    if page == "Чат":
        render_chat_page(settings, user_id, active_dataset_id)
    elif page == "Данные":
        render_data_page(settings, user_id)
    elif page == "Карточка данных":
        render_card_page(settings, user_id, active_dataset_id)
    elif page == "Сохранённые отчёты":
        render_reports_page(settings, user_id)


if __name__ == "__main__":
    main()
