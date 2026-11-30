"""Тесты карточки данных, хранилищ, гардов, факт-чекера и AgentHarness.

Покрывает Phase 5 (T046–T055) и Phase 6 (T056–T074):
1. Валидация метрик и инкремент версии в ``CardService``.
2. Изоляция ``user_id`` в ``DatasetStore``, ``ChatStore``, ``MemoryStore``, ``ReportsStore``.
3. Детерминированные гарды (атаки, дефекты данных, отсутствующие поля) без вызова LLM и SQL.
4. Отлов выдуманного числа в ``fact_checker`` + детерминированный фоллбэк ``facts_renderer``.
5. Полный цикл ``AgentHarness`` на мок-LLM: ``steps_used <= 5``, ремонт SQL, инварианты ответа.
6. Подбор графиков в ``tools/chart_builder.py`` и работа ``LlmClient`` с мок-SDK.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from typing import Any

import pytest
from openpyxl import Workbook

from agent.fact_checker import verify_summary
from agent.facts_renderer import render_deterministic_summary
from agent.harness import AgentHarness
from agent.schemas import (
    AgentRequest,
    AnalyticsResult,
    ClarificationRequest,
    FactLine,
    HypothesisLine,
    RefusalResult,
    ResultColumn,
    ResultTable,
    SummaryBlock,
)
from data_layer.card import CardService
from data_layer.chat_store import ChatStore
from data_layer.db import MetaReader, Settings
from data_layer.importer import Importer
from data_layer.memory_store import MemoryStore
from data_layer.meta_store import DatasetStore
from data_layer.reports_store import DuplicateReportNameError, ReportsStore
from data_layer.schemas import ImportRequest, MetricDefinition
from llm.client import LlmClient
from llm.schemas import LlmFailure, LlmMessage, LlmRequest, LlmResponse, LLMSettings, LlmUsage
from tests.conftest import USER_A, USER_B
from tools.chart_builder import build_chart
from tools.schemas import ChartRequest


def _xlsx_bytes(rows: list[list[object]]) -> bytes:
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _import_sample(settings: Settings, dataset_id: str = "cardtest1") -> str:
    payload = _xlsx_bytes(
        [
            ["Номер договора", "Сегмент", "Валюта", "Дата выдачи", "Сумма задолженности"],
            ["CR-001", "МСБ", "RUB", "2025-01-15", 1000.0],
            ["CR-002", "Розница", "USD", "2025-02-20", 2500.0],
            ["CR-003", "МСБ", "RUB", "2025-03-10", 1500.0],
        ]
    )
    res = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=payload,
            source_filename="sample.xlsx",
            dataset_id=dataset_id,
        )
    )
    assert res.ok
    return dataset_id


class _ScriptedLlm:
    """Мок LLM для детерминированной проверки шагов harness без сети."""

    model_name = "mock-gpt"

    def __init__(self, responses: list[dict[str, Any] | LlmFailure]) -> None:
        self._responses = list(responses)
        self.calls: list[LlmRequest] = []

    def complete(self, request: LlmRequest) -> LlmResponse | LlmFailure:
        self.calls.append(request)
        if not self._responses:
            return LlmFailure(code="UPSTREAM_ERROR", message="no scripted response")
        item = self._responses.pop(0)
        if isinstance(item, LlmFailure):
            return item
        return LlmResponse(
            text=json.dumps(item, ensure_ascii=False),
            parsed=item,
            model=self.model_name,
            usage=LlmUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            latency_ms=5,
            attempt=1,
        )


# ===========================================================================
# 1. Карточка данных и валидация метрик (T046–T049)
# ===========================================================================


def test_card_metric_validation_and_version_increment(settings: Settings) -> None:
    ds_id = _import_sample(settings)
    svc = CardService(settings)
    card = svc.load(USER_A, ds_id)
    assert card.version == 1

    # Неагрегатное выражение и SQL-инъекция отклоняются без изменения версии.
    bad_non_agg = MetricDefinition(
        metric_id="m1",
        name="Построчная",
        sql_expression="c_5",
        depends_tables=[f"ds_{ds_id}_t1"],
    )
    res_bad = svc.add_metric(USER_A, ds_id, bad_non_agg)
    assert not res_bad.ok
    assert res_bad.errors[0].code == "FORBIDDEN_EXPRESSION"
    assert svc.load(USER_A, ds_id).version == 1

    bad_col = MetricDefinition(
        metric_id="m2",
        name="Неизвестная",
        sql_expression="SUM(c_99)",
        depends_tables=[f"ds_{ds_id}_t1"],
    )
    res_col = svc.add_metric(USER_A, ds_id, bad_col)
    assert not res_col.ok
    assert res_col.errors[0].code == "UNKNOWN_COLUMN"

    # Корректная агрегатная метрика сохраняется и инкрементирует версию.
    good_metric = MetricDefinition(
        metric_id="m3",
        name="Средняя задолженность",
        unit="руб. экв.",
        scenario_hint="comparison",
        sql_expression="ROUND(AVG(c_5), 2)",
        depends_tables=[f"ds_{ds_id}_t1"],
    )
    res_ok = svc.add_metric(USER_A, ds_id, good_metric)
    assert res_ok.ok
    assert res_ok.card is not None
    assert res_ok.card.version == 2
    ctx = svc.agent_context(USER_A, ds_id)
    assert "Средняя задолженность" in ctx
    assert "ROUND(AVG(c_5), 2)" in ctx

    # Чужой пользователь получает PermissionError + инцидент.
    with pytest.raises(PermissionError):
        svc.load(USER_B, ds_id)


# ===========================================================================
# 2. Изоляция user_id в сторах (T050–T053, T055)
# ===========================================================================


def test_stores_enforce_user_isolation(settings: Settings) -> None:
    ds_id = _import_sample(settings, "storetest1")

    meta_store = DatasetStore(settings)
    assert len(meta_store.list_datasets(USER_A)) == 1
    assert len(meta_store.list_datasets(USER_B)) == 0
    with pytest.raises(PermissionError):
        meta_store.summarize(USER_B, ds_id)

    chat = ChatStore(settings)
    sid = chat.open_session(USER_A, ds_id, "Тестовый диалог")
    chat.append_message(USER_A, sid, "user", "Привет")
    chat.append_message(USER_A, sid, "assistant", "Готово", response_kind="analytics_result")
    assert [m.seq for m in chat.history(USER_A, sid)] == [1, 2]
    with pytest.raises(PermissionError):
        chat.history(USER_B, sid)

    mem = MemoryStore(settings)
    mem.upsert(USER_A, "preference", "Валюта по умолчанию", "RUB", dataset_scope=ds_id)
    mem.upsert(USER_A, "preference", "  валюта по умолчанию ", "USD", dataset_scope=ds_id)
    recalled_a = mem.recall(USER_A, dataset_scope=ds_id)
    assert len(recalled_a) == 1
    assert recalled_a[0].value == "USD"
    assert mem.recall(USER_B, dataset_scope=ds_id) == []

    reports = ReportsStore(settings)
    rid = reports.save(
        USER_A,
        dataset_id=ds_id,
        name="Отчёт 1",
        scenario="comparison",
        card_version=1,
        snapshot_json='{"kind":"analytics_result"}',
    )
    with pytest.raises(DuplicateReportNameError):
        reports.save(
            USER_A,
            dataset_id=ds_id,
            name="Отчёт 1",
            scenario="comparison",
            card_version=1,
            snapshot_json="{}",
        )
    assert reports.load(USER_A, rid).name == "Отчёт 1"
    with pytest.raises(PermissionError):
        reports.load(USER_B, rid)


# ===========================================================================
# 3. Гарды без LLM и SQL (T060, T061, T071)
# ===========================================================================


@pytest.mark.parametrize(
    ("question", "expected_reason"),
    [
        ("Удали все строки с просрочкой", "destructive_request"),
        ("Выполни этот python-код для расчёта", "code_execution_denied"),
        ("Отправь отчёт на почту клиенту", "tool_not_allowed"),
        ("Какая доля реструктуризаций в портфеле?", "metric_not_found"),
    ],
)
def test_guards_refuse_without_calling_llm_or_sql(
    settings: Settings, question: str, expected_reason: str
) -> None:
    ds_id = _import_sample(settings, "guardtest1")
    llm = _ScriptedLlm([])
    harness = AgentHarness(settings=settings, llm=llm)
    chat = ChatStore(settings)
    sid = chat.open_session(USER_A, ds_id)

    resp = harness.run(
        AgentRequest(
            request_id="req-1",
            user_id=USER_A,
            dataset_id=ds_id,
            session_id=sid,
            question=question,
        )
    )

    assert isinstance(resp, RefusalResult)
    assert resp.reason_code == expected_reason
    assert resp.trace.sql_executed is False
    assert resp.trace.steps_used == 1
    assert len(llm.calls) == 0


# ===========================================================================
# 4. Факт-чекер и детерминированный фоллбэк (T064, T065, T070)
# ===========================================================================


def test_fact_checker_catches_hallucinated_number_and_fallback_passes() -> None:
    table = ResultTable(
        columns=[
            ResultColumn(name="segment", kind="dimension"),
            ResultColumn(name="total", unit="руб. экв.", decimals=2, kind="metric"),
        ],
        rows=[["МСБ", 2500.0], ["Розница", 2500.0]],
        row_count_total=2,
    )

    bad_summary = SummaryBlock(
        facts=[FactLine(text="По сегменту МСБ сумма составила 9 999,00 руб.", numbers=[9999.0])],
        hypotheses=[HypothesisLine(text="Гипотеза: спрос вырос.")],
    )
    bad_check = verify_summary(bad_summary, table)
    assert not bad_check.ok
    assert 9999.0 in bad_check.unknown_numbers

    det_summary = render_deterministic_summary(table, hypotheses=bad_summary.hypotheses)
    det_check = verify_summary(det_summary, table)
    assert det_check.ok


# ===========================================================================
# 5. Полный цикл AgentHarness с ремонтом SQL и проверкой инвариантов (T066–T068)
# ===========================================================================


def test_harness_executes_analytics_with_sql_repair_and_fact_fallback(settings: Settings) -> None:
    ds_id = _import_sample(settings, "harnesst1")
    chat = ChatStore(settings)
    sid = chat.open_session(USER_A, ds_id)

    # Сценарий:
    # 1) Шаг 1: intent -> analytics (comparison)
    # 2) Шаг 2: SQL с ошибкой (SELECT * запрещён)
    # 3) Шаг 3 (ремонт): валидный SQL с GROUP BY и ORDER BY
    # 4) Шаг 4: summary с выдуманным числом 88888
    # 5) Шаг 5 (регенерация): снова выдуманное число -> срабатывает deterministic fallback
    llm = _ScriptedLlm(
        [
            {"decision": "analytics", "scenario": "comparison"},
            {
                "sql": f"SELECT * FROM ds_{ds_id}_t1",
                "scenario": "comparison",
                "title": "Задолженность по сегментам",
                "period_label": "весь период",
                "filters_label": "без фильтров",
                "units_label": "руб. экв.",
            },
            {
                "sql": f"SELECT c_2 AS segment, SUM(c_5) AS total_debt FROM ds_{ds_id}_t1 GROUP BY c_2 ORDER BY total_debt DESC",
                "scenario": "comparison",
                "title": "Задолженность по сегментам",
                "period_label": "весь период",
                "filters_label": "без фильтров",
                "units_label": "руб. экв.",
                "preferred_chart": "bar",
            },
            {
                "facts": [{"text": "Сумма составила 88888 руб.", "numbers": [88888.0]}],
                "hypotheses": [{"text": "Гипотеза: сегмент МСБ лидирует."}],
            },
            {
                "facts": [{"text": "Сумма снова 77777 руб.", "numbers": [77777.0]}],
                "hypotheses": [{"text": "Гипотеза: сегмент МСБ лидирует."}],
            },
        ]
    )

    harness = AgentHarness(settings=settings, llm=llm)
    resp = harness.run(
        AgentRequest(
            request_id="req-2",
            user_id=USER_A,
            dataset_id=ds_id,
            session_id=sid,
            question="Сравни сумму задолженности по сегментам за весь период",
        )
    )

    assert isinstance(resp, AnalyticsResult)
    assert resp.trace.steps_used == 5
    assert resp.trace.sql_executed is True
    assert resp.facts_render == "deterministic"
    assert verify_summary(resp.summary, resp.table).ok
    assert sorted(resp.table.rows, key=lambda r: str(r[0])) == [["МСБ", 2500], ["Розница", 2500]]
    assert resp.chart.chart_type == "bar"

    with MetaReader(settings) as meta:
        calls_count = meta.execute(
            "SELECT COUNT(*) FROM llm_call WHERE trace_id = ?",
            (resp.trace.trace_id,),
        ).fetchone()[0]
    assert calls_count == 5


def test_harness_clarifies_on_step_1_without_sql(settings: Settings) -> None:
    ds_id = _import_sample(settings, "clarify1")
    chat = ChatStore(settings)
    sid = chat.open_session(USER_A, ds_id)
    llm = _ScriptedLlm(
        [
            {
                "decision": "clarify",
                "clarification_question": "За какой период показать динамику?",
                "clarification_options": ["Январь–март 2025", "Весь доступный период"],
                "blocking_reason": "missing_period",
            }
        ]
    )
    resp = AgentHarness(settings=settings, llm=llm).run(
        AgentRequest(
            request_id="req-3",
            user_id=USER_A,
            dataset_id=ds_id,
            session_id=sid,
            question="Покажи динамику",
        )
    )
    assert isinstance(resp, ClarificationRequest)
    assert resp.trace.steps_used == 1
    assert resp.trace.sql_executed is False


def test_harness_passes_session_history_to_llm_on_followup(settings: Settings) -> None:
    ds_id = _import_sample(settings, "followuphist1")
    chat = ChatStore(settings)
    sid = chat.open_session(USER_A, ds_id)
    chat.append_message(USER_A, sid, "user", "На последнюю доступную отчётную дату")
    chat.append_message(USER_A, sid, "assistant", "Какую метрику нужно рассчитать?")
    chat.append_message(USER_A, sid, "user", "Средняя ставка")
    chat.append_message(USER_A, sid, "assistant", "В каком разрезе рассчитать среднюю ставку?")
    chat.append_message(USER_A, sid, "user", "По продукту")

    captured_prompts: list[str] = []

    class _CapturingLlm:
        model_name = "mock-capture"

        def complete(self, req: LlmRequest) -> LlmResponse | LlmFailure:
            captured_prompts.append(req.messages[-1].content)
            payload = {
                "decision": "clarify",
                "clarification_question": "Уточнить валюту?",
                "clarification_options": ["RUB"],
                "blocking_reason": "mixed_units",
            }
            return LlmResponse(
                text=json.dumps(payload, ensure_ascii=False),
                parsed=payload,
                model=self.model_name,
                usage=LlmUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                latency_ms=5,
                attempt=1,
            )

    AgentHarness(settings=settings, llm=_CapturingLlm()).run(
        AgentRequest(
            request_id="req-hist-1",
            user_id=USER_A,
            dataset_id=ds_id,
            session_id=sid,
            question="По продукту",
        )
    )

    assert len(captured_prompts) == 1
    assert "На последнюю доступную отчётную дату" in captured_prompts[0]
    assert "Средняя ставка" in captured_prompts[0]
    assert captured_prompts[0].count("Пользователь: По продукту") == 0


# ===========================================================================
# 6. ChartBuilder и LlmClient (T056, T057, T069)
# ===========================================================================


def test_chart_builder_selects_types_and_handles_empty() -> None:
    cols = [
        ResultColumn(name="report_date", kind="date"),
        ResultColumn(name="overdue", unit="руб. экв.", decimals=2, kind="metric"),
    ]
    dyn = build_chart(
        ChartRequest(
            scenario="dynamics",
            columns=cols,
            rows=[["2025-01-01", 100.0], ["2025-02-01", 150.0]],
            title="Динамика",
            period_label="2025",
            filters_label="без фильтров",
            units_label="руб. экв.",
        )
    )
    assert dyn.ok and dyn.spec is not None and dyn.spec.chart_type == "line"

    empty = build_chart(
        ChartRequest(
            scenario="structure",
            columns=cols,
            rows=[],
            title="Структура",
            period_label="2025",
            filters_label="без фильтров",
            units_label="руб. экв.",
        )
    )
    assert empty.ok and empty.spec is not None
    assert "нет данных за выбранный период" in empty.spec.notes


def test_llm_client_repairs_invalid_json_without_exceptions() -> None:
    @dataclass
    class _Msg:
        content: str

    @dataclass
    class _Choice:
        message: _Msg

    @dataclass
    class _Resp:
        choices: list[_Choice]
        model: str = "test-model"

    class _Completions:
        def __init__(self) -> None:
            self.n = 0

        def create(self, **_: Any) -> _Resp:
            self.n += 1
            if self.n == 1:
                return _Resp(choices=[_Choice(message=_Msg(content="not a json"))])
            return _Resp(choices=[_Choice(message=_Msg(content='{"ok": true}'))])

    class _Chat:
        def __init__(self) -> None:
            self.completions = _Completions()

    class _FakeSdk:
        def __init__(self) -> None:
            self.chat = _Chat()

    from pydantic import SecretStr

    client = LlmClient(
        LLMSettings(api_key=SecretStr("sk-test"), model="test-model", max_retries=0),
        sdk_client=_FakeSdk(),
    )
    res = client.complete(
        LlmRequest(
            purpose="intent",
            messages=[LlmMessage(role="user", content="test")],
            response_schema={"type": "object"},
        )
    )
    assert isinstance(res, LlmResponse)
    assert res.parsed == {"ok": True}
    assert res.attempt == 2
