"""Детерминированный генератор блока «Факты» из строк результата SQL (T065)."""

from __future__ import annotations

from agent.schemas import FactLine, HypothesisLine, ResultTable, SummaryBlock


def render_deterministic_summary(
    table: ResultTable,
    *,
    max_facts: int = 8,
    hypotheses: list[HypothesisLine] | None = None,
) -> SummaryBlock:
    """Формирует ``SummaryBlock`` строго из значений ``ResultTable`` (``facts_render='deterministic'``)."""
    facts: list[FactLine] = []

    if not table.rows:
        facts.append(FactLine(text="По выбранным условиям строки отсутствуют.", numbers=[]))
        return SummaryBlock(facts=facts, hypotheses=hypotheses or [])

    for row in table.rows[:max_facts]:
        parts: list[str] = []
        row_numbers: list[float] = []
        for col, val in zip(table.columns, row, strict=True):
            if val is None:
                parts.append(f"{col.name}: нет данных")
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                num_val = float(val)
                row_numbers.append(num_val)
                formatted = (
                    f"{int(val)}"
                    if isinstance(val, int) or num_val.is_integer()
                    else f"{num_val:.{col.decimals}f}"
                )
                unit_suffix = f" ({col.unit})" if col.unit else ""
                parts.append(f"{col.name}: {formatted}{unit_suffix}")
            else:
                parts.append(f"{col.name}: {val}")

        facts.append(FactLine(text="; ".join(parts) + ".", numbers=row_numbers))

    if len(table.rows) > max_facts:
        facts.append(
            FactLine(
                text=f"Всего показано первых строк: {max_facts}.",
                numbers=[float(max_facts)],
            )
        )

    return SummaryBlock(facts=facts, hypotheses=hypotheses or [])


__all__ = ["render_deterministic_summary"]
