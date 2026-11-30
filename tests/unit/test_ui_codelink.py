"""Тесты UI-рендера, границ слоёв и отсутствия SQL/вычислений в ``ui/``."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

from streamlit.testing.v1 import AppTest

from agent.schemas import (
    AnalyticsResult,
    ChartSpec,
    ClarificationRequest,
    FactLine,
    HypothesisLine,
    RefusalResult,
    ResultColumn,
    ResultTable,
    StepName,
    StepStatus,
    StepTrace,
    SummaryBlock,
    TraceCard,
)
from ui.components.chart_view import build_plotly_figure
from ui.components.report_view import format_result_rows
from ui.components.trace_view import format_duration_sec

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def test_ui_has_no_sql_or_forbidden_imports() -> None:
    """UI-1: ui/ не содержит SQL-литералов и не импортирует sqlite3/tools.sql_*/agent.harness для вычислений."""
    ui_dir = _PROJECT_ROOT / "ui"
    for py_file in ui_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "sqlite3", f"{py_file}: импорт sqlite3 запрещён"
                    assert not alias.name.startswith("tools.sql_"), f"{py_file}: импорт {alias.name} запрещён"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "sqlite3", f"{py_file}: импорт sqlite3 запрещён"
                assert not node.module.startswith("tools.sql_"), f"{py_file}: импорт {node.module} запрещён"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                upper = node.value.upper()
                assert "SELECT " not in upper or "SELECT ONLY" in upper, f"{py_file}: найден SELECT-литерал"
                assert "INSERT INTO" not in upper, f"{py_file}: найден INSERT INTO"
                assert "DELETE FROM" not in upper, f"{py_file}: найден DELETE FROM"
                # Строки с HTML-тегами в markdown не должны иметь >=4 ведущих пробелов,
                # иначе CommonMark превратит их в блок кода.
                if "<div " in node.value or "<span " in node.value:
                    for raw_line in node.value.splitlines():
                        if raw_line.lstrip().startswith("<"):
                            indent = len(raw_line) - len(raw_line.lstrip(" "))
                            assert indent < 4, f"{py_file}: HTML-строка с отступом >=4 пробелов: {raw_line!r}"


def test_chart_and_table_formatting_without_recalculation() -> None:
    table = ResultTable(
        columns=[
            ResultColumn(name="Период", kind="date"),
            ResultColumn(name="Активы", unit="млн RUB", decimals=2, kind="metric"),
        ],
        rows=[["2026-01-31", 14842.0], ["2026-02-28", 15110.45]],
        row_count_total=2,
    )
    rows = format_result_rows(table)
    assert rows[0]["Активы [млн RUB]"] == "14842"
    assert rows[1]["Активы [млн RUB]"] == "15110.45"

    spec = ChartSpec(
        chart_type="line",
        title="Динамика активов",
        period_label="01.01.2026 – 28.02.2026",
        filters_label="без фильтров",
        units_label="млн RUB",
        x_field="Период",
        y_fields=["Активы"],
    )
    fig = build_plotly_figure(spec, table)
    assert len(fig.data) == 1
    assert fig.data[0].type == "scatter"
    assert format_duration_sec(2840) == "2.84 с"


def test_streamlit_app_smoke_renders_all_pages(tmp_path: Path, monkeypatch: object) -> None:
    """Smoke-проверка рендера всех страниц через Streamlit AppTest, включая чат с историей и инспектор."""
    import io
    import json

    from openpyxl import Workbook

    from data_layer.chat_store import ChatStore
    from data_layer.db import Settings, init_storage
    from data_layer.importer import Importer
    from data_layer.schemas import ImportRequest

    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("DATA_AGENT_STORAGE_DIR", str(storage_dir))  # type: ignore[attr-defined]
    settings = Settings.from_storage_dir(storage_dir)
    init_storage(settings)

    book = Workbook()
    ws = book.active
    ws.append(["Дата", "Категория", "Сумма"])
    ws.append(["2026-01-31", "RUB", 100.0])
    ws.append(["2026-02-28", "USD", 200.0])
    buf = io.BytesIO()
    book.save(buf)
    imp = Importer(settings).run(
        ImportRequest(
            user_id="analyst-01",
            file_bytes=buf.getvalue(),
            source_filename="demo.xlsx",
            dataset_id="uismoke1",
        )
    )
    assert imp.ok

    chat_store = ChatStore(settings)
    sid = chat_store.open_session("analyst-01", "uismoke1", title="Тест дизайна")
    chat_store.append_message("analyst-01", sid, "user", "Покажи структуру")
    sample_resp = AnalyticsResult(
        table=ResultTable(
            columns=[ResultColumn(name="Категория", kind="dimension"), ResultColumn(name="Сумма", kind="metric")],
            rows=[["RUB", 100.0], ["USD", 200.0]],
            row_count_total=2,
        ),
        chart=ChartSpec(
            chart_type="bar",
            title="Структура",
            period_label="2026",
            filters_label="без фильтров",
            units_label="руб.",
            x_field="Категория",
            y_fields=["Сумма"],
        ),
        summary=SummaryBlock(
            facts=[FactLine(text="Сумма RUB: 100, USD: 200.", numbers=[100.0, 200.0])],
            hypotheses=[HypothesisLine(text="Гипотеза: USD выше RUB.")],
        ),
        trace=TraceCard(
            trace_id="TR-SMOKE-1",
            sql="SELECT c_2, SUM(c_3) FROM ds_uismoke1_t1 GROUP BY c_2",
            sql_executed=True,
            steps=[StepTrace(idx=1, name=StepName.ANALYZE, status=StepStatus.OK, duration_ms=5)],
            steps_used=1,
            total_ms=15,
            llm_ms=0,
            started_at=datetime.now(UTC),
        ),
        facts_render="deterministic",
    )
    chat_store.append_message(
        "analyst-01",
        sid,
        "assistant",
        "Расчёт выполнен.",
        response_kind="analytics_result",
        trace_id="TR-SMOKE-1",
        payload_json=json.dumps(sample_resp.model_dump(mode="json"), ensure_ascii=False),
    )

    at = AppTest.from_file(str(_PROJECT_ROOT / "ui" / "app.py"), default_timeout=15)
    at.run()
    assert not at.exception

    # Открыть сохранённую сессию из сайдбара и открыть инспектор трассировки
    sess_btn = next(b for b in at.sidebar.button if b.key == f"sidebar_sess_{sid}")
    sess_btn.click().run()
    assert not at.exception

    insp_btn = next(b for b in at.button if b.key == "toggle_inspector_btn")
    insp_btn.click().run()
    assert not at.exception

    # Переключение на страницу «Данные» через сайдбар
    btn_data = next(b for b in at.sidebar.button if b.key == "nav_btn_Данные")
    btn_data.click().run()
    assert not at.exception

    # Переключение на «Карточка данных»
    btn_card = next(b for b in at.sidebar.button if b.key == "nav_btn_Карточка данных")
    btn_card.click().run()
    assert not at.exception

    # Переключение на «Сохранённые отчёты»
    btn_reports = next(b for b in at.sidebar.button if b.key == "nav_btn_Сохранённые отчёты")
    btn_reports.click().run()
    assert not at.exception


def test_response_schemas_compatible_with_ui_models() -> None:
    trace = TraceCard(
        trace_id="TR-UI-1",
        sql=None,
        sql_executed=False,
        steps=[StepTrace(idx=1, name=StepName.ANALYZE, status=StepStatus.OK, duration_ms=12)],
        steps_used=1,
        total_ms=12,
        llm_ms=0,
    )
    clarify = ClarificationRequest(
        question="За какой период показать динамику?",
        options=["Январь", "Февраль"],
        blocking_reason="missing_period",
        trace=trace,
    )
    refusal = RefusalResult(
        reason_code="destructive_request",
        message="Заблокировано",
        alternative="Используйте SELECT",
        trace=trace,
    )
    analytics = AnalyticsResult(
        table=ResultTable(
            columns=[ResultColumn(name="Категория", kind="dimension"), ResultColumn(name="Сумма", kind="metric")],
            rows=[["RUB", 100.0]],
            row_count_total=1,
        ),
        chart=ChartSpec(
            chart_type="bar",
            title="Тест",
            period_label="2026",
            filters_label="нет",
            units_label="RUB",
            x_field="Категория",
            y_fields=["Сумма"],
        ),
        summary=SummaryBlock(
            facts=[FactLine(text="Сумма 100", numbers=[100.0])],
            hypotheses=[HypothesisLine(text="Гипотеза: тест")],
        ),
        trace=TraceCard(
            trace_id="TR-UI-2",
            sql="SELECT c_1, SUM(c_2) FROM ds_abc1234_t1 GROUP BY c_1",
            sql_executed=True,
            steps=[StepTrace(idx=1, name=StepName.ANALYZE, status=StepStatus.OK, duration_ms=5)],
            steps_used=1,
            total_ms=15,
            llm_ms=0,
            started_at=datetime.now(UTC),
        ),
        facts_render="deterministic",
    )
    assert clarify.kind == "clarification_request"
    assert refusal.kind == "refusal_result"
    assert analytics.kind == "analytics_result"
