"""Заполнение трёх демонстрационных отчётов на ``bench01`` (T079).

Запуск: ``python scripts/seed_demo_reports.py``.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent.facts_renderer import render_deterministic_summary  # noqa: E402
from agent.render import render_result_table  # noqa: E402
from agent.schemas import (  # noqa: E402
    AnalyticsResult,
    AppliedFormula,
    ChartSpec,
    DataSourceRef,
    HypothesisLine,
    StepName,
    StepStatus,
    StepTrace,
    TraceCard,
)
from benchmarks.fixtures_generator import (  # noqa: E402
    BENCH_USER,
    DATASET_MAIN,
    FIXTURES_DIR,
    REFERENCE_CASES,
    generate_fixtures,
)
from data_layer.card import CardService  # noqa: E402
from data_layer.db import Settings, init_storage  # noqa: E402
from data_layer.importer import Importer  # noqa: E402
from data_layer.registry import DatasetRegistry  # noqa: E402
from data_layer.reports_store import DuplicateReportNameError, ReportsStore  # noqa: E402
from data_layer.schemas import ImportRequest  # noqa: E402
from tools.chart_builder import build_chart  # noqa: E402
from tools.schemas import (  # noqa: E402
    ChartRequest,
    SqlExecutionRequest,
    SqlExecutionSuccess,
    SqlValidationRequest,
    SqlValidationSuccess,
)
from tools.sql_executor import execute_sql  # noqa: E402
from tools.sql_validator import validate_sql  # noqa: E402

_DEMO_SPECS = (
    ("CMP-02", "Демо: Портфель по продуктовым группам (сравнение)", "comparison", "весь период", "руб. экв."),
    ("DYN-01", "Демо: Динамика просрочки по месяцам", "dynamics", "01.01.2025 – 01.06.2025", "руб. экв."),
    ("STR-01", "Демо: Структура портфеля по валютам", "structure", "весь период", "руб. экв., %"),
)


def seed_demo_reports(settings: Settings | None = None) -> list[str]:
    """Создаёт 3 демо-отчёта (сравнение, динамика, структура) на ``bench01``."""
    resolved = settings or Settings.default()
    init_storage(resolved)

    main_xlsx = FIXTURES_DIR / "credit_portfolio.xlsx"
    if not main_xlsx.exists():
        generate_fixtures(FIXTURES_DIR)

    registry = DatasetRegistry(resolved)
    try:
        registry.summarize(BENCH_USER, DATASET_MAIN)
    except LookupError:
        imp = Importer(resolved).run(
            ImportRequest(
                user_id=BENCH_USER,
                file_bytes=main_xlsx.read_bytes(),
                source_filename=main_xlsx.name,
                display_name="Кредитный портфель (bench01)",
                dataset_id=DATASET_MAIN,
            )
        )
        if not imp.ok:
            raise RuntimeError(f"не удалось импортировать bench01: {imp.errors}") from None

    schema = registry.allowed_schema(BENCH_USER, DATASET_MAIN)
    card = CardService(resolved).load(BENCH_USER, DATASET_MAIN)
    reports = ReportsStore(resolved)
    cases_by_id = {c.case_id: c for c in REFERENCE_CASES}
    created: list[str] = []

    for case_id, title, scenario, period_label, units_label in _DEMO_SPECS:
        case = cases_by_id[case_id]
        val = validate_sql(
            SqlValidationRequest(sql=case.reference_sql, user_id=BENCH_USER, dataset_id=DATASET_MAIN),
            schema,
        )
        assert isinstance(val, SqlValidationSuccess)
        exec_res = execute_sql(
            SqlExecutionRequest(sql=val.normalized_sql, user_id=BENCH_USER, dataset_id=DATASET_MAIN),
            schema,
            resolved,
        )
        assert isinstance(exec_res, SqlExecutionSuccess)

        table = render_result_table(exec_res, card=card, schema=schema, units_label=units_label)
        chart_res = build_chart(
            ChartRequest(
                scenario=scenario,  # type: ignore[arg-type]
                columns=table.columns,
                rows=table.rows,
                title=title,
                period_label=period_label,
                filters_label="без фильтров",
                units_label=units_label,
            )
        )
        assert chart_res.ok and isinstance(chart_res.spec, ChartSpec)

        summary = render_deterministic_summary(
            table,
            hypotheses=[HypothesisLine(text="Гипотеза: структура отражает текущее распределение портфеля.")],
        )
        trace = TraceCard(
            trace_id=f"TR-DEMO-{case_id}",
            sources=[
                DataSourceRef(
                    dataset_id=DATASET_MAIN,
                    dataset_display_name="Кредитный портфель (bench01)",
                    tables=val.referenced_tables,
                    columns_used=val.referenced_columns,
                )
            ],
            period=period_label,
            formulas=[AppliedFormula(name=case_id, expression=val.normalized_sql, unit=units_label)],
            sql=val.normalized_sql,
            sql_executed=True,
            steps=[
                StepTrace(idx=1, name=StepName.ANALYZE, status=StepStatus.OK, duration_ms=1),
                StepTrace(idx=2, name=StepName.PLAN, status=StepStatus.OK, duration_ms=1),
                StepTrace(idx=3, name=StepName.EXECUTE, status=StepStatus.OK, duration_ms=exec_res.elapsed_ms),
                StepTrace(idx=4, name=StepName.RENDER, status=StepStatus.OK, duration_ms=1),
                StepTrace(idx=5, name=StepName.VERIFY, status=StepStatus.OK, duration_ms=1),
            ],
            llm_ms=0,
            total_ms=max(5, exec_res.elapsed_ms + 4),
            steps_used=5,
            started_at=datetime.now(UTC),
        )
        analytics = AnalyticsResult(
            table=table,
            chart=chart_res.spec,
            summary=summary,
            trace=trace,
            facts_render="deterministic",
        )
        try:
            rid = reports.save(
                BENCH_USER,
                dataset_id=DATASET_MAIN,
                name=title,
                scenario=scenario,  # type: ignore[arg-type]
                card_version=card.version,
                snapshot_json=json.dumps(analytics.model_dump(mode="json"), ensure_ascii=False),
                is_demo=True,
            )
            created.append(rid)
        except DuplicateReportNameError:
            continue

    return created


def main() -> int:
    created = seed_demo_reports()
    print(f"OK: создано демо-отчётов: {len(created)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
