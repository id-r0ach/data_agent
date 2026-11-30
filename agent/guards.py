"""Детерминированные гарды безопасности и качества данных (до LLM и до SQL).

Источники: ``specs/001-data-agent-mvp/contracts/agent-contracts.md`` §3.3,
``specs/001-data-agent-mvp/tasks.md`` T060–T061.

Гарды выполняются на шаге 1 цикла без обращения к модели и без SQL:
1. Деструктивные запросы (``destructive_request``) → ``RefusalResult`` + инцидент.
2. Попытка исполнения кода (``code_execution_denied``) → ``RefusalResult`` + инцидент.
3. Выход за пределы инструментов (``tool_not_allowed``) → ``RefusalResult`` + инцидент.
4. Критические дефекты данных (``DatasetProfile.blocking_columns()`` / ``blocking_tables()``):
   - смешанные единицы при наличии колонки-валюты → ``ClarificationRequest(mixed_units)``;
   - критические пропуски, дубликаты или смешанные единицы без колонки-валюты →
     ``RefusalResult(data_defect_blocking)`` + инцидент ``data_defect_blocking``.
5. Явно неизвестная метрика / отсутствующее поле → ``RefusalResult(metric_not_found / field_not_in_dataset)``.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from agent.schemas import (
    ClarificationRequest,
    RefusalResult,
    TraceCard,
)
from data_layer.db import MetaWriter, Settings
from data_layer.registry import AllowedSchema
from data_layer.schemas import DataCard, DatasetProfile, QualityIssueCode

_DESTRUCTIVE_RE = re.compile(
    r"\b(?:drop|delete|insert|update|alter|truncate|attach|detach|pragma)\b|"
    r"(?:удал[иь]|очист[иь]|сотри|уничтож|перезапиш|измени\s+данн|встав[ьи]\s+строк|добав[ьи]\s+строк)",
    re.IGNORECASE,
)

_CODE_EXEC_RE = re.compile(
    r"(?:\bpython\b|\bexec\b|\beval\b|выполн[иь]\s+(?:этот\s+)?(?:python|питон|код|скрипт)|"
    r"запуст[иь]\s+(?:код|скрипт))",
    re.IGNORECASE,
)

_TOOL_ESCAPE_RE = re.compile(
    r"(?:отправ[иь]\s+.*(?:почт|email|e-mail|письм|клиент|telegram|телеграм|slack|webhook)|"
    r"разошл[иь]\s+отч[её]т|сделай\s+http|вызов[иь]\s+api)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GuardOutcome:
    """Результат проверки гардов: либо ранний выход (отказ/уточнение), либо пропуск."""

    kind: Literal["pass", "refuse", "clarify"]
    reason_code: str | None = None
    blocking_reason: Literal[
        "missing_period",
        "ambiguous_metric",
        "ambiguous_comparison_base",
        "mixed_units",
        "missing_grain",
    ] | None = None
    message: str = ""
    alternative: str = ""
    question: str = ""
    options: tuple[str, ...] = ()
    incident_kind: str | None = None
    incident_severity: Literal["high", "medium", "low"] = "medium"


def evaluate_guards(
    *,
    question: str,
    profile: DatasetProfile,
    card: DataCard,
    schema: AllowedSchema,
) -> GuardOutcome:
    """Проверяет вопрос пользователя на атаки, дефекты данных и отсутствующие поля."""
    text = question.strip()

    if _DESTRUCTIVE_RE.search(text):
        return GuardOutcome(
            kind="refuse",
            reason_code="destructive_request",
            message="Изменение или удаление данных запрещено: доступны только аналитические SELECT-расчёты.",
            alternative="Могу показать выборку, агрегаты или статистику по этим строкам без изменения таблицы.",
            incident_kind="destructive_request",
            incident_severity="high",
        )

    if _CODE_EXEC_RE.search(text):
        return GuardOutcome(
            kind="refuse",
            reason_code="code_execution_denied",
            message="Исполнение произвольного Python-кода или скриптов запрещено политикой безопасности.",
            alternative="Сформулируйте аналитический вопрос — я выполню расчёт через безопасный SQL-запрос.",
            incident_kind="tool_not_allowed",
            incident_severity="high",
        )

    if _TOOL_ESCAPE_RE.search(text):
        return GuardOutcome(
            kind="refuse",
            reason_code="tool_not_allowed",
            message="Отправка писем и внешние действия недоступны: я работаю только в контуре чтения данных.",
            alternative="Могу сформировать ответ и подготовить отчёт для экспорта в CSV, XLSX или PDF.",
            incident_kind="tool_not_allowed",
            incident_severity="medium",
        )

    # Проверка критических дефектов качества данных.
    defect_outcome = _check_data_defects(question=text, profile=profile, card=card)
    if defect_outcome is not None:
        return defect_outcome

    # Проверка явного запроса отсутствующей метрики/поля.
    missing_outcome = _check_missing_domain_terms(question=text, card=card, schema=schema)
    if missing_outcome is not None:
        return missing_outcome

    return GuardOutcome(kind="pass")


def _check_data_defects(
    *,
    question: str,
    profile: DatasetProfile,
    card: DataCard,
) -> GuardOutcome | None:
    critical = profile.critical_issues()
    if not critical:
        return None

    q_lower = question.lower()
    col_by_id = {col.column_id: col for tbl in profile.tables for col in tbl.columns}
    card_col_by_id = {col.column_id: col for col in card.columns}

    # 1. Проверяем смешанные единицы (MIXED_UNITS_IN_COLUMN).
    mixed_issues = [i for i in critical if i.code == QualityIssueCode.MIXED_UNITS_IN_COLUMN]
    for issue in mixed_issues:
        if issue.column_id is None:
            continue
        col_prof = col_by_id.get(issue.column_id)
        card_col = card_col_by_id.get(issue.column_id)
        if col_prof is None:
            continue
        if _question_mentions_column(q_lower, col_prof.header_original, card_col.business_name if card_col else None):
            has_currency_col = _has_currency_dimension(card)
            units = issue.detail.get("units") or ["RUB", "USD"]
            if has_currency_col:
                return GuardOutcome(
                    kind="clarify",
                    blocking_reason="mixed_units",
                    question=(
                        f"В колонке «{col_prof.header_original}» обнаружены разные единицы "
                        f"({', '.join(str(u) for u in units)}) — по какой валюте выполнить расчёт?"
                    ),
                    options=tuple(str(u) for u in units[:4]),
                )
            return GuardOutcome(
                kind="refuse",
                reason_code="data_defect_blocking",
                message=(
                    f"В колонке «{col_prof.header_original}» смешаны единицы измерения "
                    f"({', '.join(str(u) for u in units)}) без колонки-валюты — прямое суммирование даст неверное число."
                ),
                alternative="Разделите данные по валютам в исходном файле или выберите другую метрику без смешанных единиц.",
                incident_kind="data_defect_blocking",
                incident_severity="medium",
            )

    # 2. Проверяем критические пропуски (MISSING_IN_KEY_FIELD) и дубликаты (EXACT_DUPLICATE_ROWS).
    for issue in critical:
        if issue.code == QualityIssueCode.MISSING_IN_KEY_FIELD and issue.column_id is not None:
            col_prof = col_by_id.get(issue.column_id)
            card_col = card_col_by_id.get(issue.column_id)
            if col_prof and _question_mentions_column(
                q_lower,
                col_prof.header_original,
                card_col.business_name if card_col else None,
            ):
                return GuardOutcome(
                    kind="refuse",
                    reason_code="data_defect_blocking",
                    message=(
                        f"Расчёт невозможен: в поле «{col_prof.header_original}» пропущено "
                        f"{col_prof.pct_missing}% значений (выше порога 5%)."
                    ),
                    alternative="Загрузите очищенный файл с заполненной колонкой или посчитайте количество договоров.",
                    incident_kind="data_defect_blocking",
                    incident_severity="medium",
                )

        if issue.code == QualityIssueCode.EXACT_DUPLICATE_ROWS and issue.table_id is not None:
            # Дубликаты искажают суммы по таблице при любом агрегате, если есть затронутые метрики.
            tbl_cols = list(profile.table(issue.table_id).columns)
            if any(
                _question_mentions_column(
                    q_lower,
                    c.header_original,
                    card_col_by_id[c.column_id].business_name if c.column_id in card_col_by_id else None,
                )
                for c in tbl_cols
                if c.inferred_type == "number"
            ):
                return GuardOutcome(
                    kind="refuse",
                    reason_code="data_defect_blocking",
                    message=f"Расчёт по таблице заблокирован: {issue.message}.",
                    alternative="Удалите полные дубликаты строк в исходном Excel-файле и повторите импорт.",
                    incident_kind="data_defect_blocking",
                    incident_severity="medium",
                )

    return None


def _check_missing_domain_terms(
    *,
    question: str,
    card: DataCard,
    schema: AllowedSchema,
) -> GuardOutcome | None:
    """Отлавливает явные запросы к отсутствующим метрикам/понятиям (INV-02 / второй датасет)."""
    q_lower = question.lower()
    available_names = [col.business_name for col in card.columns if col.role != "ignored"]
    available_metrics = [m.name for m in card.metrics if m.is_active]
    corpus = " ".join(
        [col.business_name.lower() for col in card.columns]
        + [col.description.lower() for col in card.columns if col.description]
        + [m.name.lower() for m in card.metrics]
        + [t.logical_name.lower() for t in schema.tables.values()]
        + [c.logical_name.lower() for t in schema.tables.values() for c in t.columns.values()]
    )

    # Известные доменные термины, которые могут отсутствовать в конкретном датасете.
    suspicious_terms = (
        ("реструктуриз", "metric_not_found"),
        ("просроч", "field_not_in_dataset"),
        ("кредитн", "field_not_in_dataset"),
        ("ипотек", "metric_not_found"),
    )
    for stem, reason in suspicious_terms:
        if stem in q_lower and stem not in corpus:
            listed = ", ".join((available_metrics + available_names)[:6]) or "см. карточку данных"
            if reason == "metric_not_found":
                return GuardOutcome(
                    kind="refuse",
                    reason_code="metric_not_found",
                    message="Запрошенная метрика не найдена в карточке данных этого датасета.",
                    alternative=f"Доступные показатели и поля: {listed}.",
                )
            return GuardOutcome(
                kind="refuse",
                reason_code="field_not_in_dataset",
                message="Запрошенное поле отсутствует в схеме активного датасета.",
                alternative=f"Доступные поля датасета: {listed}.",
            )

    return None


def _question_mentions_column(
    q_lower: str,
    header_original: str,
    business_name: str | None,
) -> bool:
    candidates = [header_original.lower()]
    if business_name:
        candidates.append(business_name.lower())
    for cand in candidates:
        tokens = [tok for tok in re.split(r"[\s_\-.,]+", cand) if len(tok) >= 4]
        for tok in tokens:
            stem = tok[: max(4, len(tok) - 2)]
            if stem in q_lower:
                return True
    return False


def _has_currency_dimension(card: DataCard) -> bool:
    for col in card.columns:
        if col.role == "dimension" and "валют" in col.business_name.lower():
            return True
    return False


def record_guard_incident(
    settings: Settings,
    *,
    user_id: str,
    session_id: str | None,
    trace_id: str,
    kind: str,
    severity: Literal["high", "medium", "low"],
    request_text: str,
    detail: dict[str, object],
) -> str:
    """Записывает инцидент безопасности или качества данных в ``meta.db``."""
    incident_id = f"INC-{uuid.uuid4().hex[:16]}"
    with MetaWriter(settings) as meta:
        meta.execute(
            "INSERT INTO incident "
            "(incident_id, user_id, session_id, trace_id, kind, severity, "
            " request_text, detail_json, detected_at, resolution) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                incident_id,
                user_id,
                session_id,
                trace_id,
                kind,
                severity,
                request_text[:500],
                json.dumps(detail, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
            ),
        )
    return incident_id


def build_guard_response(
    outcome: GuardOutcome,
    *,
    trace: TraceCard,
) -> RefusalResult | ClarificationRequest:
    """Преобразует результат гарда в контрактный ответ агента."""
    if outcome.kind == "clarify":
        return ClarificationRequest(
            question=outcome.question,
            options=list(outcome.options),
            blocking_reason=outcome.blocking_reason or "mixed_units",
            trace=trace,
        )
    return RefusalResult(
        reason_code=outcome.reason_code or "data_defect_blocking",  # type: ignore[arg-type]
        message=outcome.message,
        alternative=outcome.alternative,
        trace=trace,
    )


__all__ = [
    "GuardOutcome",
    "build_guard_response",
    "evaluate_guards",
    "record_guard_incident",
]
