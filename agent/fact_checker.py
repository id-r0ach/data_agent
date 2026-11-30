"""Детерминированная верификация чисел в «Фактах» и «Гипотезах» (T064, R10).

Источники: ``specs/001-data-agent-mvp/tasks.md`` T064,
``specs/001-data-agent-mvp/research.md`` R10.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent.schemas import FACT_TOLERANCE, ResultTable, SummaryBlock

# Ищем числа вида: 1 234,56 | -1234.56 | 35.3 | 100
_NUMBER_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9_])[-+]?\d+(?:[\s\u00a0]\d{3})*(?:[.,]\d+)?")


@dataclass(frozen=True)
class FactCheckResult:
    """Результат сверки чисел резюме с числами из таблицы результата SQL."""

    ok: bool
    extracted_numbers: tuple[float, ...]
    unknown_numbers: tuple[float, ...]
    hypothesis_unknown_numbers: tuple[float, ...]


def extract_numbers(text: str) -> list[float]:
    """Извлекает и нормализует числа из строки (``1 234,56`` → ``1234.56``)."""
    found: list[float] = []
    for raw in _NUMBER_RE.findall(text):
        cleaned = raw.replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            found.append(float(cleaned))
        except ValueError:
            continue
    return found


def table_numbers(table: ResultTable) -> list[float]:
    """Собирает все числовые значения из ``ResultTable``."""
    nums: list[float] = []
    for row in table.rows:
        for cell in row:
            if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                nums.append(float(cell))
            elif isinstance(cell, str):
                # На случай, если в ячейке-подписи (например, '2025-03-01') есть год/месяц.
                nums.extend(extract_numbers(cell))
    return nums


def _is_number_in_result(value: float, result_nums: list[float], tolerance: float) -> bool:
    return any(abs(value - candidate) <= tolerance for candidate in result_nums)


def verify_summary(
    summary: SummaryBlock,
    table: ResultTable,
    *,
    tolerance: float = FACT_TOLERANCE,
) -> FactCheckResult:
    """Сверяет числа в ``facts`` и ``hypotheses`` с результатом SQL."""
    result_nums = table_numbers(table)
    extracted: list[float] = []
    unknown: list[float] = []
    hyp_unknown: list[float] = []

    for fact in summary.facts:
        nums_in_fact = extract_numbers(fact.text)
        extracted.extend(nums_in_fact)
        for num in nums_in_fact:
            if not _is_number_in_result(num, result_nums, tolerance):
                unknown.append(num)

    for hyp in summary.hypotheses:
        for num in extract_numbers(hyp.text):
            if not _is_number_in_result(num, result_nums, tolerance):
                hyp_unknown.append(num)

    ok = len(unknown) == 0 and len(summary.facts) > 0
    return FactCheckResult(
        ok=ok,
        extracted_numbers=tuple(extracted),
        unknown_numbers=tuple(unknown),
        hypothesis_unknown_numbers=tuple(hyp_unknown),
    )


__all__ = ["FactCheckResult", "extract_numbers", "table_numbers", "verify_summary"]
