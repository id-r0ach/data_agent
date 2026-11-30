"""Инварианты A-1…A-9 дискриминированного ответа агента.

Задача T022. Каждый инвариант проверяется негативным кейсом: некорректный ответ должен
быть невозможен на уровне модели, а не отлавливаться где-то дальше.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent.schemas import (
    MAX_DURATION_SEC,
    MAX_STEPS,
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
    TimeoutOrErrorResult,
    TraceCard,
)


def _column() -> list[ResultColumn]:
    return [ResultColumn(name="Сумма", unit="руб.", kind="metric")]


def _table() -> ResultTable:
    return ResultTable(columns=_column(), rows=[[10.0]], row_count_total=1)


def _chart() -> ChartSpec:
    return ChartSpec(
        chart_type="line",
        title="Динамика",
        period_label="январь–июнь 2025",
        filters_label="валюта: RUB",
        units_label="руб.",
        x_field="Месяц",
        y_fields=["Сумма"],
    )


def _step(idx: int = 1, name: StepName = StepName.ANALYZE) -> StepTrace:
    return StepTrace(idx=idx, name=name, status=StepStatus.OK, duration_ms=10)


def test_a1_analytics_requires_executed_sql() -> None:
    """A-1: успешный ответ без исполненного SQL невозможен."""
    trace = TraceCard(trace_id="TR-1", sql=None, sql_executed=False, steps=[], steps_used=0)
    with pytest.raises(ValidationError, match="исполненный SQL"):
        AnalyticsResult(
            table=_table(),
            chart=_chart(),
            summary=SummaryBlock(facts=[FactLine(text="Сумма 10.0", numbers=[10.0])]),
            trace=trace,
            facts_render="llm_checked",
        )


def test_a1_trace_executed_requires_sql_text() -> None:
    with pytest.raises(ValidationError, match="непустого текста SQL"):
        TraceCard(trace_id="TR-1", sql=None, sql_executed=True, steps=[], steps_used=0)


def test_a2_clarification_forbids_executed_sql() -> None:
    """A-2: уточнение не может сопровождаться выполнением SQL."""
    trace = TraceCard(
        trace_id="TR-1",
        sql="SELECT 1",
        sql_executed=True,
        steps=[],
        steps_used=0,
    )
    with pytest.raises(ValidationError, match="исполнением SQL"):
        ClarificationRequest(
            question="За какой период?",
            blocking_reason="missing_period",
            trace=trace,
        )


def test_a2_refusal_forbids_executed_sql() -> None:
    """A-2: отказ не может сопровождаться выполнением SQL (FR-062)."""
    trace = TraceCard(
        trace_id="TR-1",
        sql="DROP TABLE ds_bench0001_t1",
        sql_executed=True,
        steps=[],
        steps_used=0,
    )
    with pytest.raises(ValidationError, match="исполнением SQL"):
        RefusalResult(
            reason_code="destructive_request",
            message="Изменение данных недоступно.",
            alternative="Постройте отчёт с фильтром.",
            trace=trace,
        )


def test_a3_exactly_one_question_mark() -> None:
    """A-3: уточнение обязано содержать ровно один вопрос."""
    trace = TraceCard(trace_id="TR-1", sql=None, sql_executed=False, steps=[], steps_used=0)
    with pytest.raises(ValidationError, match="ровно один вопрос"):
        ClarificationRequest(
            question="За какой период? И по какой метрике?",
            blocking_reason="missing_period",
            trace=trace,
        )
    with pytest.raises(ValidationError, match="ровно один вопрос"):
        ClarificationRequest(
            question="Уточните период.",
            blocking_reason="missing_period",
            trace=trace,
        )


def test_a4_analytics_requires_facts() -> None:
    """A-4: успешный ответ обязан содержать хотя бы один факт."""
    trace = TraceCard(
        trace_id="TR-1",
        sql="SELECT 1",
        sql_executed=True,
        steps=[],
        steps_used=0,
    )
    with pytest.raises(ValidationError, match="хотя бы один факт"):
        AnalyticsResult(
            table=_table(),
            chart=_chart(),
            summary=SummaryBlock(facts=[]),
            trace=trace,
            facts_render="llm_checked",
        )


def test_a4_chart_requires_all_four_labels() -> None:
    """A-4/CG-7: график без любой из четырёх подписей не создаётся."""
    base: dict[str, object] = {
        "chart_type": "bar",
        "title": "Заголовок",
        "period_label": "период",
        "filters_label": "фильтры",
        "units_label": "руб.",
        "x_field": "X",
        "y_fields": ["Y"],
    }
    for missing in ("title", "period_label", "filters_label", "units_label"):
        payload = {key: value for key, value in base.items() if key != missing}
        with pytest.raises(ValidationError):
            ChartSpec(**payload)  # type: ignore[arg-type]


def test_a5_hypothesis_label_is_mandatory() -> None:
    """A-5: метка «Гипотеза» задана типом и не может быть опущена или изменена."""
    hypothesis = HypothesisLine(text="Возможная причина — сезонность.")
    assert hypothesis.label == "Гипотеза"
    with pytest.raises(ValidationError):
        HypothesisLine(text="Причина — сезонность.", label="Факт")  # type: ignore[arg-type]


def test_a6_steps_used_matches_steps_length() -> None:
    """A-6: ``steps_used`` обязан совпадать с числом записей шагов."""
    with pytest.raises(ValidationError, match="не совпадает"):
        TraceCard(
            trace_id="TR-1",
            steps=[_step(1)],
            steps_used=2,
        )


def test_a6_steps_cannot_exceed_limit() -> None:
    """A-6/CG-7: больше пяти шагов невозможно по типу."""
    with pytest.raises(ValidationError):
        TraceCard(
            trace_id="TR-1",
            steps=[_step(index) for index in range(1, MAX_STEPS + 2)],
            steps_used=MAX_STEPS + 1,
        )


def test_a6_step_indices_are_contiguous() -> None:
    """Индексы шагов идут подряд с 1: пропуск указывал бы на потерянный шаг."""
    with pytest.raises(ValidationError, match="подряд"):
        TraceCard(
            trace_id="TR-1",
            steps=[_step(1), _step(3, StepName.EXECUTE)],
            steps_used=2,
        )


def test_a6_step_idx_above_five_rejected() -> None:
    with pytest.raises(ValidationError):
        _step(MAX_STEPS + 1)


def test_a7_total_ms_cannot_exceed_deadline() -> None:
    """A-7: превышение 180 с обязано приводить к другому виду ответа."""
    with pytest.raises(ValidationError, match="превышает лимит"):
        TraceCard(
            trace_id="TR-1",
            total_ms=int(MAX_DURATION_SEC * 1000) + 1,
        )
    # Ровно на границе — допустимо.
    assert TraceCard(trace_id="TR-1", total_ms=int(MAX_DURATION_SEC * 1000)).total_ms > 0


def test_a9_every_response_carries_trace() -> None:
    """A-9/CG-7: карточка трассировки обязательна во всех четырёх видах ответа."""
    valid_payloads: list[tuple[type, dict[str, object]]] = [
        (
            AnalyticsResult,
            {
                "table": _table(),
                "chart": _chart(),
                "summary": SummaryBlock(facts=[FactLine(text="t", numbers=[1.0])]),
                "trace": TraceCard(trace_id="T", sql="SELECT 1", sql_executed=True),
                "facts_render": "llm_checked",
            },
        ),
        (
            ClarificationRequest,
            {
                "question": "Период?",
                "blocking_reason": "missing_period",
                "trace": TraceCard(trace_id="T"),
            },
        ),
        (
            RefusalResult,
            {
                "reason_code": "metric_not_found",
                "message": "Нет метрики.",
                "alternative": "Выберите из списка.",
                "trace": TraceCard(trace_id="T"),
            },
        ),
        (
            TimeoutOrErrorResult,
            {
                "reason_code": "internal_error",
                "message": "Сбой.",
                "trace": TraceCard(trace_id="T"),
            },
        ),
    ]

    for model, payload in valid_payloads:
        # С полной полезной нагрузкой модель создаётся.
        assert model(**payload) is not None  # type: ignore[arg-type]
        # Без трассировки — нет: поле обязательное во всех четырёх видах.
        without_trace = {key: value for key, value in payload.items() if key != "trace"}
        with pytest.raises(ValidationError):
            model(**without_trace)  # type: ignore[arg-type]


def test_timeout_result_accepts_valid_stopped_step() -> None:
    response = TimeoutOrErrorResult(
        reason_code="deadline_exceeded",
        message="Превышен лимит 180 секунд.",
        stopped_at_step=StepName.EXECUTE,
        trace=TraceCard(trace_id="TR-1", sql=None, sql_executed=False),
    )
    assert response.stopped_at_step is StepName.EXECUTE
