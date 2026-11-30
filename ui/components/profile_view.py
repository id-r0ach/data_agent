"""Компонент отображения профиля датасета и дефектов качества."""

from __future__ import annotations

import streamlit as st

from data_layer.schemas import DatasetProfile


def render_profile(profile: DatasetProfile) -> None:
    """Показывает сводку таблиц, колонок и дефектов из ``DatasetProfile``."""
    st.subheader(f"Профиль: {profile.display_name}")
    st.caption(
        f"ID: {profile.dataset_id} | Файл: {profile.source_filename} | "
        f"Всего строк: {profile.n_rows_total}"
    )

    critical = profile.critical_issues()
    warnings = profile.warning_issues()

    if critical:
        st.error(f"Критических дефектов: {len(critical)} (блокируют расчёт по затронутым полям)")
        for issue in critical:
            st.markdown(f"- **{issue.code.value}**: {issue.message}")
    if warnings:
        st.warning(f"Предупреждений качества: {len(warnings)}")
        for issue in warnings:
            st.markdown(f"- **{issue.code.value}**: {issue.message}")
    if not critical and not warnings:
        st.success("Дефекты качества не обнаружены.")

    for table in profile.tables:
        with st.expander(
            f"Лист {table.sheet_index}: {table.logical_name} ({table.n_rows} строк, {table.n_cols} колонок)",
            expanded=True,
        ):
            rows = [
                {
                    "Физическое имя": col.physical_name,
                    "Заголовок": col.header_original,
                    "Тип": col.inferred_type,
                    "Уверенность": col.type_confidence,
                    "Пропуски, %": col.pct_missing,
                    "Уникальных": col.n_distinct,
                    "Единица": col.unit_detected or "—",
                }
                for col in table.columns
            ]
            st.dataframe(rows, width="stretch", hide_index=True)


__all__ = ["render_profile"]
