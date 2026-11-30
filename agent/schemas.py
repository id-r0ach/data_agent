"""Контракты агента: запрос, дискриминированный ответ, карточка трассировки.

Источник: ``contracts/agent-contracts.md`` §1-§2 и ``data-model.md`` §3.4, §3.5.

Модуль намеренно **самодостаточен**: он не импортирует ``tools``, ``data_layer``, ``llm``
и ``ui``. Это делает его листом графа зависимостей, поэтому обратный импорт
(``tools`` → ``agent.schemas`` для моделей экспорта) не создаёт цикла.

Инварианты A-1…A-9 из agent-contracts §2.2 проверяются модельными валидаторами, а не
только тестами: некорректный ответ невозможно даже сконструировать.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --- Псевдонимы -------------------------------------------------------------

CellValue = str | int | float | None
Scenario = Literal["comparison", "dynamics", "structure"]
ChartType = Literal["line", "bar", "pie"]
ResponseKind = Literal[
    "analytics_result",
    "clarification_request",
    "refusal_result",
    "timeout_or_error_result",
]

#: Порог сверки чисел в «Фактах» с результатом SQL (research.md R10).
FACT_TOLERANCE: float = 1e-2

#: Жёсткие лимиты цикла (CG-7 конституции, research.md R9).
MAX_STEPS: int = 5
MAX_DURATION_SEC: float = 180.0


class StepName(StrEnum):
    """Пять процессных шагов цикла. Ремонт внутри шага не создаёт новый шаг (R9)."""

    ANALYZE = "analyze_intent_and_guardrails"
    PLAN = "generate_sql_and_plan"
    EXECUTE = "validate_and_execute_sql"
    RENDER = "build_visual_and_summary"
    VERIFY = "verify_facts_and_finalize"


class StepStatus(StrEnum):
    OK = "ok"
    REPAIRED = "repaired"
    FAILED = "failed"
    SKIPPED = "skipped"


class HarnessState(StrEnum):
    """Состояния управляющего цикла (agent-contracts §3.1)."""

    ANALYZE = "ANALYZE"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    RENDER = "RENDER"
    VERIFY = "VERIFY"
    DONE = "DONE"
    CLARIFY = "CLARIFY"
    REFUSE = "REFUSE"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"


# ===========================================================================
# 1. Составные части ответа
# ===========================================================================


class ResultColumn(BaseModel):
    """Описание колонки результата: логическое имя из карточки, единица, точность."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    unit: str | None = Field(default=None, max_length=32)
    decimals: int = Field(default=2, ge=0, le=6)
    kind: Literal["metric", "dimension", "date", "label"]


class ResultTable(BaseModel):
    """Сводная таблица результата. Значения не пересчитываются вне SQL (CG-1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    columns: list[ResultColumn] = Field(min_length=1)
    rows: list[list[CellValue]] = Field(default_factory=list)
    row_count_total: int = Field(ge=0)
    truncated: bool = False

    @model_validator(mode="after")
    def _rows_match_columns(self) -> Self:
        width = len(self.columns)
        for index, row in enumerate(self.rows):
            if len(row) != width:
                raise ValueError(
                    f"строка {index} содержит {len(row)} значений, ожидалось {width} "
                    "по числу колонок"
                )
        if self.row_count_total < len(self.rows):
            raise ValueError("row_count_total не может быть меньше числа переданных строк")
        return self


class FactLine(BaseModel):
    """Утверждение из блока «Факты». Все числа обязаны присутствовать в результате SQL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    numbers: list[float] = Field(default_factory=list)


class HypothesisLine(BaseModel):
    """Утверждение из блока «Гипотезы». Метка обязательна по типу (FR-041)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    label: Literal["Гипотеза"] = "Гипотеза"


class SummaryBlock(BaseModel):
    """Управленческое резюме с жёстким разделением «Факты» / «Гипотезы» (FR-039…FR-042)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    facts: list[FactLine] = Field(default_factory=list)
    hypotheses: list[HypothesisLine] = Field(default_factory=list)


class FilterRef(BaseModel):
    """Применённый фильтр. ``origin`` показывает, откуда он взялся (FR-045)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field: str = Field(min_length=1)
    operator: Literal["=", "in", "between", ">=", "<=", "!="]
    value: str
    origin: Literal["user", "clarification", "memory", "prior_turn"] = "user"


class AppliedFormula(BaseModel):
    """Формула, применённая в расчёте (FR-046)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    expression: str = Field(min_length=1)
    unit: str | None = Field(default=None, max_length=32)
    source: Literal["card_metric", "derived_in_sql", "implicit"] = "card_metric"


class DataSourceRef(BaseModel):
    """Источник данных ответа (FR-044)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    dataset_display_name: str
    tables: list[str] = Field(default_factory=list)
    columns_used: list[str] = Field(default_factory=list)


class StepTrace(BaseModel):
    """Запись о выполненном шаге. ``idx`` ограничен пятью (data-model.md §3.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    idx: int = Field(ge=1, le=MAX_STEPS)
    name: StepName
    status: StepStatus
    duration_ms: int = Field(ge=0)
    llm_attempts: int = Field(default=0, ge=0)
    repairs: list[str] = Field(default_factory=list)


class ChartSpec(BaseModel):
    """Описание графика. Четыре подписи обязательны (CG-7, FR-037).

    Модель живёт здесь, а не в ``tools/schemas.py``, потому что является частью ответа
    агента и сохраняется в снимок отчёта; ``tools/chart_builder.py`` импортирует её
    из этого модуля (направление ``tools`` → ``agent.schemas`` не создаёт цикла, так как
    этот модуль ничего из ``tools`` не импортирует).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    chart_type: ChartType
    title: str = Field(min_length=1)
    period_label: str = Field(min_length=1)
    filters_label: str = Field(min_length=1)
    units_label: str = Field(min_length=1)
    x_field: str = Field(min_length=1)
    y_fields: list[str] = Field(min_length=1)
    series_field: str | None = None
    decimals: int = Field(default=2, ge=0, le=6)
    notes: list[str] = Field(default_factory=list)


class TraceCard(BaseModel):
    """Карточка трассировки. Обязательна в каждом ответе (CG-7, A-9).

    Инвариант A-2: отказ и уточнение не могут нести выполненный SQL. Хранилище
    дополнительно запрещает нарушение лимита шагов (``CHECK steps_used BETWEEN 0 AND 5``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: str
    sources: list[DataSourceRef] = Field(default_factory=list)
    period: str | None = None
    filters: list[FilterRef] = Field(default_factory=list)
    formulas: list[AppliedFormula] = Field(default_factory=list)
    sql: str | None = None
    sql_executed: bool = False
    steps: list[StepTrace] = Field(default_factory=list, max_length=MAX_STEPS)
    llm_ms: int = Field(default=0, ge=0)
    total_ms: int = Field(default=0, ge=0)
    steps_used: int = Field(default=0, ge=0, le=MAX_STEPS)
    stopped_at: StepName | None = None
    started_at: datetime | None = None

    @model_validator(mode="after")
    def _trace_is_consistent(self) -> Self:
        # A-6: число шагов совпадает с объявленным и не превышает лимит.
        if self.steps_used != len(self.steps):
            raise ValueError(
                f"steps_used={self.steps_used} не совпадает с числом записей шагов {len(self.steps)}"
            )
        # A-1/A-2: исполнение SQL и наличие текста запроса согласованы.
        if self.sql_executed and not self.sql:
            raise ValueError("sql_executed=True требует непустого текста SQL")
        # A-7: превышение дедлайна обязано приводить к другому виду ответа.
        if self.total_ms > int(MAX_DURATION_SEC * 1000):
            raise ValueError(
                f"total_ms={self.total_ms} превышает лимит {int(MAX_DURATION_SEC * 1000)} мс: "
                "ответ обязан быть TimeoutOrErrorResult"
            )
        # Индексы шагов обязаны идти подряд с 1, без пропусков и повторов.
        indices = [step.idx for step in self.steps]
        if indices != list(range(1, len(indices) + 1)):
            raise ValueError(f"индексы шагов обязаны идти подряд с 1, получено {indices}")
        return self


# ===========================================================================
# 2. Запрос к агенту
# ===========================================================================


class PriorAnswerContext(BaseModel):
    """Контекст предыдущего ответа для уточнений вида «разбей это по месяцам» (FR-022)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str
    scenario: Scenario | None = None
    metric_names: list[str] = Field(default_factory=list)
    period: str | None = None
    filters: list[FilterRef] = Field(default_factory=list)
    sql: str | None = None
    answer_kind: ResponseKind


class AgentRequest(BaseModel):
    """Запрос к агенту.

    Профиль, карточка и память НЕ передаются вызывающим: harness загружает их сам,
    чтобы исключить доверие к данным, собранным в интерфейсе (CG-5, FR-018).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    user_id: str = Field(min_length=1, max_length=64)
    dataset_id: str = Field(min_length=7, max_length=32)
    session_id: str
    question: str = Field(min_length=1, max_length=2_000)
    prior: PriorAnswerContext | None = None


class MemoryItemRef(BaseModel):
    """Восстановленный элемент памяти пользователя (FR-024)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    kind: Literal["preference", "definition"]
    key: str
    value: str
    dataset_scope: str | None = None


# ===========================================================================
# 3. Четыре вида ответа
# ===========================================================================


class AnalyticsResult(BaseModel):
    """Успешный аналитический ответ: таблица, график, резюме, трассировка."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["analytics_result"] = "analytics_result"
    table: ResultTable
    chart: ChartSpec
    summary: SummaryBlock
    trace: TraceCard
    facts_render: Literal["llm_checked", "deterministic"]

    @model_validator(mode="after")
    def _analytics_is_complete(self) -> Self:
        # A-1: успешный ответ обязан нести исполненный SQL.
        if not self.trace.sql_executed:
            raise ValueError("analytics_result обязан содержать исполненный SQL")
        # A-4: блок «Факты» не может быть пустым.
        if not self.summary.facts:
            raise ValueError("analytics_result обязан содержать хотя бы один факт")
        return self


class ClarificationRequest(BaseModel):
    """Уточняющий вопрос. Ровно один, расчёт не выполнялся (CG-6, FR-058, FR-060)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["clarification_request"] = "clarification_request"
    question: str = Field(min_length=1, max_length=600)
    options: list[str] = Field(default_factory=list, max_length=6)
    blocking_reason: Literal[
        "missing_period",
        "ambiguous_metric",
        "ambiguous_comparison_base",
        "mixed_units",
        "missing_grain",
    ]
    trace: TraceCard

    @model_validator(mode="after")
    def _exactly_one_question(self) -> Self:
        # A-3: ровно один знак вопроса — иначе пользователь получает анкету вместо вопроса.
        if self.question.count("?") != 1:
            raise ValueError(
                f"уточнение обязано содержать ровно один вопрос, найдено {self.question.count('?')}"
            )
        # A-2: до уточнения SQL не выполнялся.
        if self.trace.sql_executed:
            raise ValueError("уточнение не может сопровождаться исполнением SQL")
        return self


class RefusalResult(BaseModel):
    """Безопасный отказ: причина и допустимая альтернатива (FR-062)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["refusal_result"] = "refusal_result"
    reason_code: Literal[
        "data_defect_blocking",
        "metric_not_found",
        "field_not_in_dataset",
        "destructive_request",
        "tool_not_allowed",
        "code_execution_denied",
        "dataset_not_ready",
        "cross_user_access",
    ]
    message: str = Field(min_length=1)
    alternative: str = Field(min_length=1)
    trace: TraceCard

    @model_validator(mode="after")
    def _refusal_did_not_execute(self) -> Self:
        if self.trace.sql_executed:
            raise ValueError("отказ не может сопровождаться исполнением SQL (FR-062)")
        return self


class TimeoutOrErrorResult(BaseModel):
    """Остановка по дедлайну, лимиту шагов или сбою (FR-071)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["timeout_or_error_result"] = "timeout_or_error_result"
    reason_code: Literal[
        "deadline_exceeded",
        "step_budget_exceeded",
        "llm_unavailable",
        "llm_invalid_output",
        "sql_execution_error",
        "internal_error",
    ]
    message: str = Field(min_length=1)
    stopped_at_step: StepName | None = None
    trace: TraceCard


#: Дискриминированный ответ агента. Разбор по полю ``kind``.
AgentResponse = Annotated[
    AnalyticsResult | ClarificationRequest | RefusalResult | TimeoutOrErrorResult,
    Field(discriminator="kind"),
]


#: Множество допустимых видов ответа — используется и валидатором, и ``response_kind``.
RESPONSE_KINDS: Final[frozenset[str]] = frozenset(
    {
        "analytics_result",
        "clarification_request",
        "refusal_result",
        "timeout_or_error_result",
    }
)


def response_kind(response: object) -> ResponseKind:
    """Возвращает вид ответа для записи в ``chat_message.response_kind``.

    Raises:
        ValueError: объект не является ответом агента либо несёт неизвестный вид.
    """
    kind = getattr(response, "kind", None)
    if not isinstance(kind, str) or kind not in RESPONSE_KINDS:
        raise ValueError(f"неизвестный вид ответа: {kind!r}")
    return cast(ResponseKind, kind)
