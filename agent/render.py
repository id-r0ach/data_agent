"""Формирование ``ResultTable`` из «сырых» строк SQL без пересчёта (T063)."""

from __future__ import annotations

from agent.schemas import CellValue, ResultColumn, ResultTable
from data_layer.registry import AllowedSchema
from data_layer.schemas import DataCard
from tools.schemas import SqlExecutionSuccess

_DISPLAY_MAX_ROWS = 500


def render_result_table(
    exec_result: SqlExecutionSuccess,
    *,
    card: DataCard,
    schema: AllowedSchema,
    units_label: str | None = None,
) -> ResultTable:
    """Строит ``ResultTable`` по результату ``sql_executor``, не изменяя числа."""
    col_units: dict[str, str | None] = {}
    col_roles: dict[str, str] = {}
    card_units = card.units_map()
    card_cols = {c.column_id: c for c in card.columns}

    for tbl in schema.tables.values():
        for c_name, c_schema in tbl.columns.items():
            col_units[c_name.lower()] = c_schema.unit
            col_roles[c_name.lower()] = c_schema.role
    for c_id, c_sem in card_cols.items():
        if c_id in card_units:
            col_units[c_sem.business_name.lower()] = card_units[c_id]

    result_columns: list[ResultColumn] = []
    for col_idx, col_name in enumerate(exec_result.columns):
        kind = _infer_column_kind(col_idx, col_name, exec_result.rows, col_roles)
        unit = col_units.get(col_name.lower())
        if unit is None and kind == "metric":
            lower_name = col_name.lower()
            if lower_name.endswith(("_cnt", "_count")) or lower_name in ("cnt", "count"):
                unit = "шт."
            elif lower_name.endswith(("_pct", "_share", "_rate")) or "pct" in lower_name or "rate" in lower_name:
                unit = "%"
            elif units_label and any(k in lower_name for k in ("amount", "sum", "debt", "volume", "balance", "rub")):
                unit = units_label
        decimals = 0 if _all_ints(col_idx, exec_result.rows) else 2
        result_columns.append(
            ResultColumn(
                name=col_name,
                unit=unit,
                decimals=decimals,
                kind=kind,
            )
        )

    rows_list: list[list[CellValue]] = [
        list(row) for row in exec_result.rows[:_DISPLAY_MAX_ROWS]
    ]
    truncated = exec_result.truncated or len(exec_result.rows) > _DISPLAY_MAX_ROWS

    return ResultTable(
        columns=result_columns,
        rows=rows_list,
        row_count_total=exec_result.row_count,
        truncated=truncated,
    )


def _infer_column_kind(
    col_idx: int,
    col_name: str,
    rows: list[tuple[object, ...]],
    col_roles: dict[str, str],
) -> str:
    lower = col_name.lower()
    if lower in ("report_date", "month", "date", "period") or "date" in lower or "month" in lower:
        return "date"
    role = col_roles.get(lower)
    if role == "date":
        return "date"
    if role in ("dimension", "key"):
        return "dimension"

    non_null = [row[col_idx] for row in rows if row[col_idx] is not None]
    if non_null and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        return "metric"
    if col_idx == 0 and len(rows) > 0:
        return "dimension"
    return "label"


def _all_ints(col_idx: int, rows: list[tuple[object, ...]]) -> bool:
    non_null = [row[col_idx] for row in rows if row[col_idx] is not None]
    if not non_null:
        return False
    return all(isinstance(v, int) and not isinstance(v, bool) for v in non_null)


__all__ = ["render_result_table"]
