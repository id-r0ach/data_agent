"""Страница «Сохранённые отчёты»: воспроизведение из снимка без SQL и экспорт."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import streamlit as st

from agent.schemas import AnalyticsResult
from data_layer.db import Settings
from data_layer.reports_store import ReportsStore
from tools.exporters.csv_exporter import export_csv
from tools.exporters.pdf_exporter import export_pdf
from tools.exporters.xlsx_exporter import export_xlsx
from tools.schemas import ExportPayload, ExportRequest, ReportParameters
from ui.components.report_view import render_analytics_result
from ui.theme import render_kpi_strip, render_page_header


def render_reports_page(settings: Settings, user_id: str) -> None:
    render_page_header(
        "Сохранённые отчёты",
        subtitle="Неизменяемые снимки результатов (открытие без повторного выполнения SQL) и экспорт в CSV, XLSX, PDF.",
        badge="SNAPSHOT ARCHIVE",
    )

    store = ReportsStore(settings)
    items = store.list_reports(user_id)
    if not items:
        st.info("Сохранённых отчётов пока нет.")
        return

    demo_count = len([i for i in items if i.is_demo])
    render_kpi_strip(
        [
            ("Всего отчётов", str(len(items)), ""),
            ("Демо-отчётов", str(demo_count), "primary"),
            ("Пользовательских", str(len(items) - demo_count), "cobalt"),
        ]
    )

    selected_id = st.session_state.get("selected_report_id")

    for item in items:
        demo_badge = " [Демо]" if item.is_demo else ""
        expanded = selected_id == item.report_id
        with st.expander(
            f"{item.name}{demo_badge} — {item.scenario} (v{item.card_version}, {item.created_at.strftime('%Y-%m-%d %H:%M')})",
            expanded=expanded,
        ):
            record = store.load(user_id, item.report_id)
            analytics = AnalyticsResult.model_validate(json.loads(record.snapshot_json))
            render_analytics_result(analytics)

            payload = ExportPayload(
                parameters=ReportParameters(
                    dataset_id=record.dataset_id,
                    dataset_display_name=record.dataset_id,
                    scenario=record.scenario,
                    period=analytics.chart.period_label,
                    filters=analytics.trace.filters,
                    units=[analytics.chart.units_label],
                    formulas=analytics.trace.formulas,
                    sql=analytics.trace.sql,
                    card_version=record.card_version,
                    generated_at=datetime.now(UTC),
                ),
                table=analytics.table,
                summary=analytics.summary,
                chart=analytics.chart,
                trace=analytics.trace,
            )

            col1, col2, col3, col4 = st.columns(4)
            with col1:
                if st.button("Экспорт CSV", key=f"csv_{item.report_id}", width="stretch"):
                    res = export_csv(ExportRequest(payload=payload, format="csv", output_dir=settings.exports_dir))
                    if res.ok and res.artifact:
                        st.download_button("Скачать CSV", res.artifact.path.read_bytes(), res.artifact.path.name, key=f"dl_csv_{item.report_id}")
            with col2:
                if st.button("Экспорт XLSX", key=f"xlsx_{item.report_id}", width="stretch"):
                    res = export_xlsx(ExportRequest(payload=payload, format="xlsx", output_dir=settings.exports_dir))
                    if res.ok and res.artifact:
                        st.download_button("Скачать XLSX", res.artifact.path.read_bytes(), res.artifact.path.name, key=f"dl_xlsx_{item.report_id}")
            with col3:
                if st.button("Экспорт PDF", key=f"pdf_{item.report_id}", width="stretch"):
                    res = export_pdf(ExportRequest(payload=payload, format="pdf", output_dir=settings.exports_dir))
                    if res.ok and res.artifact:
                        st.download_button("Скачать PDF", res.artifact.path.read_bytes(), res.artifact.path.name, key=f"dl_pdf_{item.report_id}")
            with col4:
                if st.button("Удалить", key=f"del_{item.report_id}", width="stretch"):
                    store.delete(user_id, item.report_id)
                    if selected_id == item.report_id:
                        st.session_state.pop("selected_report_id", None)
                    st.rerun()


__all__ = ["render_reports_page"]
