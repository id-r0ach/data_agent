"""Планировщик запросов: анализ намерения и генерация ``QueryPlan`` через LLM.

Источники: ``specs/001-data-agent-mvp/tasks.md`` T062,
``specs/001-data-agent-mvp/contracts/agent-contracts.md``.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent.schemas import ChartType, PriorAnswerContext, Scenario
from data_layer.registry import AllowedSchema
from llm.client import LlmClientProtocol
from llm.prompts import INTENT_SYSTEM, REPAIR_HINT, SQL_SYSTEM
from llm.schemas import LlmMessage, LlmRequest, LlmResult


class IntentDecision(BaseModel):
    """Результат шага 1: аналитика, уточнение или отказ."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    decision: Literal["analytics", "clarify", "refuse"]
    scenario: Scenario | None = None
    clarification_question: str | None = None
    clarification_options: list[str] = Field(default_factory=list)
    blocking_reason: Literal[
        "missing_period",
        "ambiguous_metric",
        "ambiguous_comparison_base",
        "mixed_units",
        "missing_grain",
    ] | None = None
    refusal_reason: Literal["metric_not_found", "field_not_in_dataset"] | None = None
    refusal_message: str | None = None
    refusal_alternative: str | None = None

    @field_validator("clarification_options", mode="before")
    @classmethod
    def _none_to_empty_list(cls, v: Any) -> Any:
        return [] if v is None else v


class FormulaPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str
    expression: str
    unit: str | None = None


class QueryPlan(BaseModel):
    """Структурированный план SQL-запроса и визуализации от LLM."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    sql: str = Field(min_length=1)
    scenario: Scenario
    title: str = Field(min_length=1)
    period_label: str = Field(min_length=1)
    filters_label: str = Field(default="без фильтров", min_length=1)
    units_label: str = Field(default="ед.", min_length=1)
    preferred_chart: ChartType | None = None
    x_column: str | None = None
    y_columns: list[str] = Field(default_factory=list)
    formulas: list[FormulaPlan] = Field(default_factory=list)

    @field_validator("y_columns", "formulas", mode="before")
    @classmethod
    def _none_list(cls, v: Any) -> Any:
        return [] if v is None else v

    @field_validator("filters_label", mode="before")
    @classmethod
    def _none_filters(cls, v: Any) -> Any:
        return "без фильтров" if not v else v

    @field_validator("units_label", mode="before")
    @classmethod
    def _none_units(cls, v: Any) -> Any:
        return "ед." if not v else v


def format_schema_context(schema: AllowedSchema) -> str:
    """Компактное описание разрешённых таблиц и колонок для промпта."""
    lines: list[str] = [f"Физическая схема SQLite (dataset_id={schema.dataset_id}):"]
    for t_name, t_schema in schema.tables.items():
        lines.append(f"Таблица {t_name} ({t_schema.logical_name}):")
        for c_name, c_schema in t_schema.columns.items():
            unit = f", unit={c_schema.unit}" if c_schema.unit else ""
            time_flag = ", time_field" if c_schema.is_time_field else ""
            lines.append(
                f"  - {c_name}: {c_schema.logical_name!r} "
                f"(type={c_schema.inferred_type}, role={c_schema.role}{unit}{time_flag})"
            )
    return "\n".join(lines)


def _format_prior_and_memory(
    prior: PriorAnswerContext | None,
    memory_lines: list[str],
) -> str:
    parts: list[str] = []
    if prior is not None:
        parts.append(
            "Контекст предыдущего ответа: "
            + json.dumps(prior.model_dump(mode="json"), ensure_ascii=False)
        )
    if memory_lines:
        parts.append("Память пользователя:\n" + "\n".join(f"- {m}" for m in memory_lines))
    return "\n\n".join(parts)


def analyze_intent(
    *,
    llm: LlmClientProtocol,
    question: str,
    profile_context: str,
    card_context: str,
    schema: AllowedSchema,
    prior: PriorAnswerContext | None,
    memory_lines: list[str],
    history_lines: list[str] | None = None,
    remaining_budget_sec: float,
) -> tuple[IntentDecision | None, LlmResult]:
    """Шаг 1: классификация намерения через LLM."""
    user_parts = [
        f"Текущее сообщение пользователя: {question}",
        format_schema_context(schema),
        profile_context,
        card_context,
    ]
    if history_lines:
        user_parts.append(
            "История текущего диалога (объединяй уточнённые пользователем параметры):\n"
            + "\n".join(history_lines)
        )
    extra = _format_prior_and_memory(prior, memory_lines)
    if extra:
        user_parts.append(extra)

    req = LlmRequest(
        purpose="intent",
        messages=[
            LlmMessage(role="system", content=INTENT_SYSTEM),
            LlmMessage(role="user", content="\n\n".join(user_parts)),
        ],
        response_schema={"type": "object"},
        temperature=0.0,
        remaining_budget_sec=remaining_budget_sec,
    )
    res = llm.complete(req)
    if not hasattr(res, "parsed") or res.parsed is None:  # type: ignore[union-attr]
        return None, res
    try:
        decision = IntentDecision.model_validate(res.parsed)  # type: ignore[union-attr]
        return decision, res
    except Exception:
        return None, res


def generate_query_plan(
    *,
    llm: LlmClientProtocol,
    question: str,
    scenario_hint: Scenario | None,
    profile_context: str,
    card_context: str,
    schema: AllowedSchema,
    prior: PriorAnswerContext | None,
    memory_lines: list[str],
    history_lines: list[str] | None = None,
    remaining_budget_sec: float,
    repair_error: str | None = None,
    previous_sql: str | None = None,
) -> tuple[QueryPlan | None, LlmResult]:
    """Шаг 2 (или ремонт на шаге 3): генерация ``QueryPlan`` с SQLite SQL."""
    user_parts = [
        f"Текущее сообщение пользователя: {question}",
        format_schema_context(schema),
        card_context,
        profile_context,
    ]
    if history_lines:
        user_parts.append(
            "История текущего диалога (учитывай все уточнённые пользователем параметры):\n"
            + "\n".join(history_lines)
        )
    if scenario_hint is not None:
        user_parts.append(f"Определённый сценарий: {scenario_hint}")
    extra = _format_prior_and_memory(prior, memory_lines)
    if extra:
        user_parts.append(extra)
    if repair_error is not None:
        user_parts.append(
            f"{REPAIR_HINT}\nПредыдущий SQL:\n{previous_sql or ''}\nОшибка валидатора: {repair_error}"
        )

    purpose: Literal["sql", "repair"] = "repair" if repair_error is not None else "sql"
    req = LlmRequest(
        purpose=purpose,
        messages=[
            LlmMessage(role="system", content=SQL_SYSTEM),
            LlmMessage(role="user", content="\n\n".join(user_parts)),
        ],
        response_schema={"type": "object"},
        temperature=0.0,
        remaining_budget_sec=remaining_budget_sec,
    )
    res = llm.complete(req)
    parsed: dict[str, Any] | None = getattr(res, "parsed", None)
    if parsed is None:
        return None, res
    try:
        plan = QueryPlan.model_validate(parsed)
        return plan, res
    except Exception:
        return None, res


__all__ = [
    "FormulaPlan",
    "IntentDecision",
    "QueryPlan",
    "analyze_intent",
    "format_schema_context",
    "generate_query_plan",
]
