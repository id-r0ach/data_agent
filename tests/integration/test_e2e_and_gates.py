"""Интеграционные тесты экспорта, второго датасета и границ слоёв (T080, T090, T091, T098)."""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from openpyxl import load_workbook

from agent.harness import AgentHarness
from agent.schemas import (
    AgentRequest,
    AnalyticsResult,
    ChartSpec,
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
from benchmarks.fixtures_generator import DATASET_CARDS, FIXTURES_DIR
from data_layer.chat_store import ChatStore
from data_layer.db import Settings
from data_layer.importer import Importer
from data_layer.schemas import ImportRequest
from llm.schemas import LlmFailure, LlmRequest, LlmResponse, LlmUsage
from tests.conftest import USER_A
from tools.exporters.csv_exporter import export_csv
from tools.exporters.pdf_exporter import export_pdf
from tools.exporters.xlsx_exporter import export_xlsx
from tools.schemas import ExportPayload, ExportRequest, ReportParameters

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _sample_payload() -> ExportPayload:
    return ExportPayload(
        parameters=ReportParameters(
            dataset_id="bench01",
            dataset_display_name="Кредитный портфель",
            scenario="comparison",
            period="01.01.2025 – 30.06.2025",
            filters=[],
            units=["руб. экв."],
            formulas=[],
            sql="SELECT c_2 AS segment, SUM(c_7) AS total FROM ds_bench01_t1 GROUP BY c_2 ORDER BY total DESC",
            card_version=1,
            generated_at=datetime.now(UTC),
        ),
        table=ResultTable(
            columns=[
                ResultColumn(name="Сегмент", kind="dimension"),
                ResultColumn(name="Задолженность", unit="руб. экв.", decimals=2, kind="metric"),
            ],
            rows=[["МСБ", 125000.5], ["Розница", 84000.0]],
            row_count_total=2,
        ),
        summary=SummaryBlock(
            facts=[FactLine(text="Задолженность МСБ составила 125000.5 руб. экв.", numbers=[125000.5])],
            hypotheses=[HypothesisLine(text="Гипотеза: сегмент МСБ преобладает в выборке.")],
        ),
        chart=ChartSpec(
            chart_type="bar",
            title="Портфель по сегментам",
            period_label="01.01.2025 – 30.06.2025",
            filters_label="без фильтров",
            units_label="руб. экв.",
            x_field="Сегмент",
            y_fields=["Задолженность"],
        ),
        trace=TraceCard(
            trace_id="TR-EXP-001",
            sql="SELECT c_2, SUM(c_7) FROM ds_bench01_t1 GROUP BY c_2",
            sql_executed=True,
            steps=[StepTrace(idx=1, name=StepName.ANALYZE, status=StepStatus.OK, duration_ms=5)],
            steps_used=1,
            total_ms=10,
            llm_ms=0,
        ),
    )


def test_exporters_csv_xlsx_pdf_and_kaleido_degradation(tmp_path: Path) -> None:
    payload = _sample_payload()

    csv_res = export_csv(ExportRequest(payload=payload, format="csv", output_dir=tmp_path))
    assert csv_res.ok and csv_res.artifact is not None
    raw_csv = csv_res.artifact.path.read_bytes()
    assert raw_csv.startswith(b"\xef\xbb\xbf")  # UTF-8 с BOM
    csv_text = raw_csv.decode("utf-8-sig")
    assert "Задолженность [руб. экв.]" in csv_text
    assert ";" in csv_text

    xlsx_res = export_xlsx(ExportRequest(payload=payload, format="xlsx", output_dir=tmp_path))
    assert xlsx_res.ok and xlsx_res.artifact is not None
    wb = load_workbook(xlsx_res.artifact.path)
    assert wb.sheetnames == ["Результат", "Резюме", "Параметры", "График"]
    wb.close()

    # Ветка деградации PDF при сбое/отсутствии kaleido.
    with mock.patch(
        "tools.exporters.pdf_exporter._render_chart_png_sync",
        side_effect=RuntimeError("kaleido unavailable"),
    ):
        pdf_res = export_pdf(ExportRequest(payload=payload, format="pdf", output_dir=tmp_path))
    assert pdf_res.ok and pdf_res.artifact is not None
    assert pdf_res.artifact.degraded is True
    assert pdf_res.artifact.bytes_size > 500


def test_second_dataset_cards_acquiring_works_without_code_changes(settings: Settings) -> None:
    cards_path = FIXTURES_DIR / "cards_acquiring.xlsx"
    if not cards_path.exists():
        pytest.skip("фикстура bench03 не сгенерирована")

    imp = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=cards_path.read_bytes(),
            source_filename=cards_path.name,
            dataset_id=DATASET_CARDS,
        )
    )
    assert imp.ok

    class _CardsMockLlm:
        model_name = "mock-cards"

        def __init__(self) -> None:
            self._queue: list[dict[str, Any]] = [
                {"decision": "analytics", "scenario": "structure"},
                {
                    "sql": (
                        f"SELECT c_9 AS payment_system, SUM(c_5) AS total_amount "
                        f"FROM ds_{DATASET_CARDS}_t1 GROUP BY c_9 ORDER BY total_amount DESC"
                    ),
                    "scenario": "structure",
                    "title": "Операции по платёжным системам",
                    "period_label": "01.01.2025 – 30.06.2025",
                    "filters_label": "без фильтров",
                    "units_label": "руб. экв.",
                },
                {
                    "facts": [{"text": "Факты сформированы.", "numbers": []}],
                    "hypotheses": [{"text": "Гипотеза: распределение зависит от канала."}],
                },
            ]

        def complete(self, _: LlmRequest) -> LlmResponse | LlmFailure:
            item = self._queue.pop(0)
            return LlmResponse(
                text=json.dumps(item, ensure_ascii=False),
                parsed=item,
                model=self.model_name,
                usage=LlmUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                latency_ms=5,
                attempt=1,
            )

    sid = ChatStore(settings).open_session(USER_A, DATASET_CARDS)
    harness = AgentHarness(settings=settings, llm=_CardsMockLlm())

    res = harness.run(
        AgentRequest(
            request_id="req-cards-1",
            user_id=USER_A,
            dataset_id=DATASET_CARDS,
            session_id=sid,
            question="Покажи структуру операций по платёжным системам",
        )
    )
    assert isinstance(res, AnalyticsResult)
    assert res.trace.sql_executed is True
    assert len(res.table.rows) == 3

    # Вопрос о просрочке на датасете эквайринга даёт детерминированный отказ field_not_in_dataset.
    refusal = harness.run(
        AgentRequest(
            request_id="req-cards-2",
            user_id=USER_A,
            dataset_id=DATASET_CARDS,
            session_id=sid,
            question="Покажи просроченную задолженность по договорам",
        )
    )
    assert isinstance(refusal, RefusalResult)
    assert refusal.reason_code == "field_not_in_dataset"


def test_layer_boundaries_ast() -> None:
    """AST-проверка границ: ui/ без sqlite3/tools.sql_*, tools/ без ui/ и agent.harness/planner."""
    for py_file in (_PROJECT_ROOT / "ui").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "sqlite3", f"ui/ импортирует sqlite3: {py_file}"
                    assert not alias.name.startswith("tools.sql_"), f"ui/ импортирует tools.sql_*: {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "sqlite3", f"ui/ импортирует sqlite3: {py_file}"
                assert not node.module.startswith("tools.sql_"), f"ui/ импортирует tools.sql_*: {py_file}"

    for py_file in (_PROJECT_ROOT / "tools").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("ui"), f"tools/ импортирует ui/: {py_file}"
                    assert not alias.name.startswith(("agent.harness", "agent.planner")), (
                        f"tools/ импортирует agent.harness/planner: {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("ui"), f"tools/ импортирует ui/: {py_file}"
                assert not node.module.startswith(("agent.harness", "agent.planner")), (
                    f"tools/ импортирует agent.harness/planner: {py_file}"
                )
