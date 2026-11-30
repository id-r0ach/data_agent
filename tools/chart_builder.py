"""Детерминированный построитель спецификации графика (``ChartSpec``).

Источники: ``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §3,
``specs/001-data-agent-mvp/tasks.md`` T069.
"""

from __future__ import annotations

from agent.schemas import ChartSpec, ChartType, ResultColumn
from tools.schemas import ChartBuildResult, ChartRequest

MAX_PIE_CATEGORIES = 12


def build_chart(request: ChartRequest) -> ChartBuildResult:
    """Строит ``ChartSpec`` без вызова модели и без обращения к БД."""
    numeric_cols: list[ResultColumn] = [
        col for col in request.columns if col.kind == "metric"
    ]
    if not numeric_cols:
        # Фоллбэк: проверяем фактические значения первой не-первой колонки.
        numeric_cols = _infer_numeric_columns(request)

    if not numeric_cols:
        return ChartBuildResult(ok=False, error="NO_NUMERIC_COLUMN")

    x_col = _pick_x_column(request.columns, numeric_cols)
    if request.scenario == "structure" and len(numeric_cols) > 1:
        # Для структуры выбираем одну основную метрику, чтобы не смешивать разные масштабы
        primary = next(
            (c for c in numeric_cols if any(k in c.name.lower() for k in ("amount", "sum", "debt", "volume", "balance", "rub"))),
            numeric_cols[0],
        )
        numeric_cols = [primary]
    elif len(numeric_cols) > 1:
        # Для динамики/сравнения не смешиваем на одной оси Y метрики разных единиц (например, руб. и %/шт.)
        primary = next(
            (c for c in numeric_cols if any(k in c.name.lower() for k in ("amount", "sum", "debt", "volume", "balance", "rub"))),
            numeric_cols[0],
        )
        if primary.unit:
            same_unit = [c for c in numeric_cols if c.unit == primary.unit]
            if same_unit:
                numeric_cols = same_unit
        else:
            numeric_cols = [primary]
    y_fields = [col.name for col in numeric_cols]
    decimals = numeric_cols[0].decimals

    if not request.rows:
        spec = ChartSpec(
            chart_type=_choose_chart_type(request, n_categories=0, n_metrics=len(y_fields)),
            title=request.title,
            period_label=request.period_label,
            filters_label=request.filters_label,
            units_label=request.units_label,
            x_field=x_col.name,
            y_fields=y_fields,
            decimals=decimals,
            notes=["нет данных за выбранный период"],
        )
        return ChartBuildResult(ok=True, spec=spec)

    n_categories = len(request.rows)
    chart_type = _choose_chart_type(request, n_categories=n_categories, n_metrics=len(y_fields))

    notes: list[str] = []
    if request.preferred_type == "pie" and chart_type == "bar":
        if n_categories > MAX_PIE_CATEGORIES:
            notes.append("слишком много категорий для круговой диаграммы — переключено на столбчатую")
        elif len(y_fields) > 1:
            notes.append("несколько показателей — переключено на столбчатую диаграмму")

    spec = ChartSpec(
        chart_type=chart_type,
        title=request.title,
        period_label=request.period_label,
        filters_label=request.filters_label,
        units_label=request.units_label,
        x_field=x_col.name,
        y_fields=y_fields,
        decimals=decimals,
        notes=notes,
    )
    return ChartBuildResult(ok=True, spec=spec)


def _infer_numeric_columns(request: ChartRequest) -> list[ResultColumn]:
    if not request.rows:
        return []
    found: list[ResultColumn] = []
    for idx, col in enumerate(request.columns):
        if idx == 0 and len(request.columns) > 1:
            continue
        values = [row[idx] for row in request.rows if row[idx] is not None]
        if values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            found.append(col)
    return found


def _pick_x_column(
    columns: list[ResultColumn],
    numeric_cols: list[ResultColumn],
) -> ResultColumn:
    numeric_names = {col.name for col in numeric_cols}
    for col in columns:
        if col.kind in ("date", "dimension", "label"):
            return col
    for col in columns:
        if col.name not in numeric_names:
            return col
    return columns[0]


def _choose_chart_type(
    request: ChartRequest,
    *,
    n_categories: int,
    n_metrics: int,
) -> ChartType:
    if request.scenario == "dynamics":
        if request.preferred_type in ("line", "bar"):
            return request.preferred_type
        return "line"

    if request.scenario == "structure":
        if n_categories <= MAX_PIE_CATEGORIES and n_metrics == 1:
            if request.preferred_type in ("pie", "bar"):
                return request.preferred_type
            return "pie"
        return "bar"

    # comparison
    if request.preferred_type == "line" and n_metrics == 1:
        return "line"
    return "bar"


# Псевдоним из контракта tool-contracts.md §3.
build = build_chart

__all__ = ["MAX_PIE_CATEGORIES", "build", "build_chart"]
