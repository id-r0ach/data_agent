"""Страница «Карточка данных»: редактор семантики, единиц, ролей и словаря метрик (FR-2)."""

from __future__ import annotations

import uuid

import streamlit as st

from data_layer.card import CardService
from data_layer.db import Settings
from data_layer.registry import DatasetRegistry
from data_layer.schemas import ColumnRole, ColumnSemantics, MetricDefinition, TableSemantics
from ui.theme import render_kpi_strip, render_page_header


def render_card_page(settings: Settings, user_id: str, dataset_id: str | None) -> None:
    render_page_header(
        "Словарь метрик и карточка данных (FR-2)",
        subtitle="Единственный источник бизнес-смысла полей, единиц измерения и SQL-формул для агента.",
        badge=f"DATASET: {dataset_id}" if dataset_id else "НЕ ВЫБРАН",
    )
    if not dataset_id:
        st.info("Выберите или загрузите датасет для настройки карточки.")
        return

    svc = CardService(settings)
    registry = DatasetRegistry(settings)
    try:
        card = svc.load(user_id, dataset_id)
        schema = registry.allowed_schema(user_id, dataset_id)
    except (PermissionError, LookupError) as exc:
        st.error(str(exc))
        return

    render_kpi_strip(
        [
            ("Версия карточки", f"v{card.version}", "primary"),
            ("Таблиц / колонок", f"{len(card.tables)} / {len(card.columns)}", ""),
            ("Активных метрик", str(len([m for m in card.metrics if m.is_active])), "cobalt"),
        ]
    )

    with st.form("card_semantics_form"):
        st.markdown('<div class="cl-section-title">Таблицы и колонки</div>', unsafe_allow_html=True)
        updated_tables: list[TableSemantics] = []
        for tbl in card.tables:
            bname = st.text_input(f"Таблица ({tbl.table_id})", value=tbl.business_name, key=f"t_name_{tbl.table_id}")
            desc = st.text_input("Описание таблицы", value=tbl.description or "", key=f"t_desc_{tbl.table_id}")
            updated_tables.append(
                TableSemantics(
                    table_id=tbl.table_id,
                    business_name=bname.strip() or tbl.business_name,
                    description=desc.strip() or None,
                )
            )

        roles: tuple[ColumnRole, ...] = ("key", "measure", "dimension", "date", "ignored")
        updated_cols: list[ColumnSemantics] = []
        for col in card.columns:
            c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
            with c1:
                cname = st.text_input("Колонка", value=col.business_name, key=f"c_name_{col.column_id}")
            with c2:
                cunit = st.text_input("Единица", value=col.unit or "", key=f"c_unit_{col.column_id}")
            with c3:
                crole = st.selectbox(
                    "Роль",
                    options=roles,
                    index=roles.index(col.role),
                    key=f"c_role_{col.column_id}",
                )
            with c4:
                ctime = st.checkbox("Поле времени", value=col.is_time_field, key=f"c_time_{col.column_id}")
            updated_cols.append(
                ColumnSemantics(
                    column_id=col.column_id,
                    business_name=cname.strip() or col.business_name,
                    description=col.description,
                    unit=cunit.strip() or None,
                    role=crole,
                    is_time_field=ctime,
                )
            )

        if st.form_submit_button("Сохранить описание и роли", type="primary"):
            new_card = card.model_copy(update={"tables": updated_tables, "columns": updated_cols})
            res = svc.save(user_id, new_card)
            if res.ok and res.card is not None:
                st.success(f"Карточка сохранена (версия v{res.card.version}).")
                st.rerun()
            else:
                for err in res.errors:
                    st.error(f"[{err.code}] {err.message}")

    st.markdown('<div class="cl-section-title" style="margin-top:14px;">Пользовательские метрики</div>', unsafe_allow_html=True)
    available_cols = ", ".join(
        f"{t_name}: {', '.join(t.columns.keys())}" for t_name, t in schema.tables.items()
    )
    st.caption(f"Доступные физические колонки для формул: `{available_cols}`")

    for m in card.metrics:
        with st.container(border=True):
            col_a, col_b = st.columns([5, 1])
            with col_a:
                st.markdown(f"**{m.name}** ({m.unit or '—'}): `{m.sql_expression}`")
            with col_b:
                if st.button("Удалить", key=f"del_m_{m.metric_id}", width="stretch"):
                    svc.delete_metric(user_id, dataset_id, m.metric_id)
                    st.rerun()

    with st.form("add_metric_form"):
        m_name = st.text_input("Название метрики")
        m_unit = st.text_input("Единица (например, руб. экв., %)")
        m_table = st.selectbox("Основная таблица", options=list(schema.tables.keys()))
        m_expr = st.text_input("SQL-выражение агрегата (без SELECT), например SUM(c_5)")
        if st.form_submit_button("Добавить метрику", type="primary"):
            metric = MetricDefinition(
                metric_id=f"MET-{uuid.uuid4().hex[:12]}",
                name=m_name.strip(),
                unit=m_unit.strip() or None,
                sql_expression=m_expr.strip(),
                depends_tables=[m_table],
            )
            m_res = svc.add_metric(user_id, dataset_id, metric)
            if m_res.ok:
                st.success("Метрика добавлена.")
                st.rerun()
            else:
                for err in m_res.errors:
                    st.error(f"[{err.code}] {err.message}")

    with st.expander("Что увидит агент", expanded=False):
        st.text(svc.agent_context(user_id, dataset_id))


__all__ = ["render_card_page"]
