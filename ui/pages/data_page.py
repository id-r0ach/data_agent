"""Страница «Данные»: загрузка .xlsx, отчёт об ошибках, профиль и список датасетов."""

from __future__ import annotations

import streamlit as st

from data_layer.db import Settings
from data_layer.importer import Importer
from data_layer.meta_store import DatasetStore
from data_layer.schemas import ImportRequest
from ui.components.profile_view import render_profile
from ui.theme import render_kpi_strip, render_page_header


def render_data_page(settings: Settings, user_id: str) -> None:
    render_page_header(
        "Источники данных (FR-1)",
        subtitle="Загрузка .xlsx (≤ 20 столбцов и ≤ 1 000 строк на лист, ≤ 20 МБ), автоматический профиль и контроль дефектов.",
        badge="READ-ONLY SANDBOX",
    )

    datasets = DatasetStore(settings).list_datasets(user_id)
    ready_count = len([ds for ds in datasets if ds.status == "ready"])
    render_kpi_strip(
        [
            ("Загружено датасетов", str(len(datasets)), ""),
            ("Готовых к работе", str(ready_count), "primary"),
            ("Аналитик (user_id)", user_id, "cobalt"),
        ]
    )

    with st.container(border=True):
        st.markdown('<div class="cl-section-title">Импорт файла Excel (.xlsx)</div>', unsafe_allow_html=True)
        uploaded = st.file_uploader("Загрузить Excel-файл (.xlsx)", type=["xlsx"])
        if uploaded is not None and st.button("Импортировать файл", type="primary"):
            result = Importer(settings).run(
                ImportRequest(
                    user_id=user_id,
                    file_bytes=uploaded.getvalue(),
                    source_filename=uploaded.name,
                )
            )
            if result.ok and result.profile is not None:
                st.session_state["active_dataset_id"] = result.dataset_id
                st.session_state["last_imported_profile"] = result.profile
                st.success(f"Датасет загружен: {result.profile.display_name} ({result.dataset_id})")
            else:
                st.error("Не удалось импортировать файл:")
                for err in result.errors:
                    location = " / ".join(
                        p
                        for p in (
                            f"лист {err.sheet}" if err.sheet else "",
                            f"строка {err.row_number}" if err.row_number else "",
                            f"колонка {err.column_name}" if err.column_name else "",
                        )
                        if p
                    )
                    loc_prefix = f"[{location}] " if location else ""
                    st.markdown(f"- **{err.code}** {loc_prefix}{err.message}. *Что сделать:* {err.action}")

    last_profile = st.session_state.get("last_imported_profile")
    if last_profile is not None and last_profile.user_id == user_id:
        render_profile(last_profile)

    st.markdown('<div class="cl-section-title" style="margin-top:14px;">Ваши датасеты</div>', unsafe_allow_html=True)
    if not datasets:
        st.info("Загруженных датасетов пока нет.")
        return

    st.dataframe(
        [
            {
                "ID": ds.dataset_id,
                "Название": ds.display_name,
                "Файл": ds.source_filename,
                "Статус": ds.status,
                "Таблиц": ds.n_tables,
                "Строк": ds.n_rows_total,
                "Загружен": ds.imported_at.strftime("%Y-%m-%d %H:%M"),
            }
            for ds in datasets
        ],
        width="stretch",
        hide_index=True,
    )


__all__ = ["render_data_page"]
