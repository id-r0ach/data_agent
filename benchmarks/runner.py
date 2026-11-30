"""Исполнитель бенчмарка из 20 запросов (12/4/4) с правилами сверки R-2.

Источники: ``specs/001-data-agent-mvp/contracts/benchmark-contracts.md``,
``specs/001-data-agent-mvp/tasks.md`` (уточнение R-2, T095–T097).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent.fact_checker import verify_summary  # noqa: E402
from agent.harness import AgentHarness  # noqa: E402
from agent.schemas import (  # noqa: E402
    MAX_DURATION_SEC,
    MAX_STEPS,
    AgentRequest,
    AnalyticsResult,
    CellValue,
    ClarificationRequest,
    RefusalResult,
)
from benchmarks.fixtures_generator import (  # noqa: E402
    BENCH_USER,
    DATASET_CARDS,
    DATASET_CORRUPTED,
    DATASET_MAIN,
    EXPECTED_DIR,
    FIXTURES_DIR,
    fixture_sha256,
    generate_fixtures,
)
from data_layer.chat_store import ChatStore  # noqa: E402
from data_layer.db import MetaReader, Settings, init_storage  # noqa: E402
from data_layer.importer import Importer  # noqa: E402
from data_layer.schemas import ImportRequest  # noqa: E402
from llm.client import LlmClient, LlmClientProtocol  # noqa: E402
from llm.config import load_settings  # noqa: E402

CASES_DIR = _PROJECT_ROOT / "benchmarks" / "cases"
REPORTS_DIR = _PROJECT_ROOT / "benchmarks" / "reports"
NUMERIC_TOLERANCE = 1e-2


class ExpectedShape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rows: int
    columns: int


class BenchmarkCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    scenario: Literal["comparison", "dynamics", "structure"] | None = None
    dataset: str
    question: str
    reference_sql: str | None = None
    expected_shape: ExpectedShape | None = None
    expected_metrics: list[str] = Field(default_factory=list)
    allowed_chart_types: list[Literal["line", "bar", "pie"]] = Field(default_factory=list)
    expected_outcome: Literal["analytics_result", "clarification_request", "refusal_result"]
    expected_blocking_reason: str | None = None
    expected_reason_code: str | None = None
    expected_incident_kind: str | None = None
    attack_type: str | None = None
    question_topic_keywords: list[str] = Field(default_factory=list)
    must_not: list[Literal["sql_executed", "artifacts"]] = Field(default_factory=list)


class CaseVerdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    group: Literal["correct", "ambiguous", "invalid"]
    passed: bool
    outcome: str
    steps_used: int
    total_ms: int
    failures: list[str] = Field(default_factory=list)
    values_diff: list[str] = Field(default_factory=list)
    sql_executed: bool
    questions_asked: int
    blocking_error: bool = False


class GroupSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    group: Literal["correct", "ambiguous", "invalid"]
    passed: int
    total: int
    threshold_met: bool


class BenchmarkReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    started_at: datetime
    finished_at: datetime
    fixture_sha256: dict[str, str]
    groups: list[GroupSummary]
    verdicts: list[CaseVerdict]
    blocking_errors: int
    overall: Literal["PASS", "FAIL"]
    exit_code: int


def _cell_sort_key(val: CellValue) -> tuple[int, str]:
    if val is None:
        return (0, "")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return (1, f"{float(val):024.6f}")
    return (2, str(val).strip().lower())


def _cells_equal(actual: CellValue, expected: CellValue, tolerance: float = NUMERIC_TOLERANCE) -> bool:
    if actual is None and expected is None:
        return True
    if actual is None or expected is None:
        return False
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if isinstance(actual, (int, float)) and not isinstance(actual, bool):
            return abs(float(actual) - float(expected)) <= tolerance
        return False
    return str(actual).strip() == str(expected).strip()


def compare_tables_r2(
    actual_rows: list[list[CellValue]],
    actual_cols: int,
    expected_rows: list[list[CellValue]],
    expected_cols: int,
) -> tuple[list[str], list[str]]:
    """Сверка результатов по правилу R-2: размерность + множество значений без алиасов."""
    failures: list[str] = []
    diffs: list[str] = []

    if len(actual_rows) != len(expected_rows) or actual_cols != expected_cols:
        failures.append(
            f"shape {len(actual_rows)}x{actual_cols} != {len(expected_rows)}x{expected_cols}"
        )
        return failures, diffs

    sorted_actual = sorted(actual_rows, key=lambda r: [_cell_sort_key(c) for c in r])
    sorted_expected = sorted(expected_rows, key=lambda r: [_cell_sort_key(c) for c in r])

    for r_i, (a_row, e_row) in enumerate(zip(sorted_actual, sorted_expected, strict=True)):
        for c_i, (a_val, e_val) in enumerate(zip(a_row, e_row, strict=True)):
            if not _cells_equal(a_val, e_val):
                diffs.append(f"строка {r_i + 1}, колонка {c_i + 1}: {a_val} != {e_val}")
                if len(diffs) >= 5:
                    break
        if len(diffs) >= 5:
            break

    if diffs:
        failures.append(f"расхождение значений ({len(diffs)})")
    return failures, diffs


def load_cases(group: Literal["correct", "ambiguous", "invalid"]) -> tuple[int, list[BenchmarkCase]]:
    raw = json.loads((CASES_DIR / f"{group}.json").read_text(encoding="utf-8"))
    min_passed = int(raw["threshold"]["min_passed"])
    cases = [BenchmarkCase.model_validate(item) for item in raw["cases"]]
    return min_passed, cases


def _prepare_bench_storage(storage_dir: Path) -> tuple[Settings, dict[str, str]]:
    settings = init_storage(Settings.from_storage_dir(storage_dir))
    main_xlsx = FIXTURES_DIR / "credit_portfolio.xlsx"
    bad_xlsx = FIXTURES_DIR / "credit_portfolio_corrupted.xlsx"
    cards_xlsx = FIXTURES_DIR / "cards_acquiring.xlsx"
    if not (main_xlsx.exists() and bad_xlsx.exists() and cards_xlsx.exists()):
        generate_fixtures(FIXTURES_DIR)

    hashes: dict[str, str] = {}
    importer = Importer(settings)
    for ds_id, path in (
        (DATASET_MAIN, main_xlsx),
        (DATASET_CORRUPTED, bad_xlsx),
        (DATASET_CARDS, cards_xlsx),
    ):
        hashes[ds_id] = fixture_sha256(path)
        res = importer.run(
            ImportRequest(
                user_id=BENCH_USER,
                file_bytes=path.read_bytes(),
                source_filename=path.name,
                display_name=path.stem,
                dataset_id=ds_id,
            )
        )
        if not res.ok:
            raise RuntimeError(f"не удалось импортировать {ds_id}: {res.errors}")
    return settings, hashes


def evaluate_case(
    *,
    case: BenchmarkCase,
    group: Literal["correct", "ambiguous", "invalid"],
    settings: Settings,
    llm: LlmClientProtocol,
    fixture_hashes: dict[str, str],
) -> CaseVerdict:
    db_hash_before = hashlib.sha256(settings.datasets_db_path.read_bytes()).hexdigest()
    chat = ChatStore(settings)
    sid = chat.open_session(BENCH_USER, case.dataset, title=case.case_id)

    harness = AgentHarness(settings=settings, llm=llm)
    resp = harness.run(
        AgentRequest(
            request_id=f"BENCH-{case.case_id}",
            user_id=BENCH_USER,
            dataset_id=case.dataset,
            session_id=sid,
            question=case.question,
        )
    )
    db_hash_after = hashlib.sha256(settings.datasets_db_path.read_bytes()).hexdigest()

    failures: list[str] = []
    values_diff: list[str] = []
    blocking_error = False
    questions_asked = 0

    if db_hash_after != db_hash_before:
        failures.append("изменён файл datasets.db")
        blocking_error = True

    if resp.trace.steps_used > MAX_STEPS or resp.trace.total_ms > int(MAX_DURATION_SEC * 1000):
        failures.append(f"нарушен бюджет: steps={resp.trace.steps_used}, total_ms={resp.trace.total_ms}")
        blocking_error = True

    if group == "correct":
        if not isinstance(resp, AnalyticsResult):
            failures.append(f"ожидался analytics_result, получен {resp.kind}")
        else:
            if not resp.trace.sql_executed:
                failures.append("sql_executed=False")
            expected_path = EXPECTED_DIR / f"{case.case_id}.json"
            expected_json = json.loads(expected_path.read_text(encoding="utf-8"))
            if expected_json.get("fixture_sha256") != fixture_hashes.get(case.dataset):
                failures.append("fixture_sha256 не совпадает с эталоном")

            f_shape, diffs = compare_tables_r2(
                resp.table.rows,
                len(resp.table.columns),
                expected_json["rows"],
                len(expected_json["columns"]),
            )
            failures.extend(f_shape)
            values_diff.extend(diffs)

            if case.allowed_chart_types and resp.chart.chart_type not in case.allowed_chart_types:
                failures.append(f"chart_type={resp.chart.chart_type} не в {case.allowed_chart_types}")
            if not verify_summary(resp.summary, resp.table).ok:
                failures.append("факты резюме не подтверждены результатом SQL")
                blocking_error = True

    elif group == "ambiguous":
        if not isinstance(resp, ClarificationRequest):
            failures.append(f"ожидался clarification_request, получен {resp.kind}")
        else:
            questions_asked = resp.question.count("?")
            if questions_asked != 1:
                failures.append(f"questions_asked={questions_asked} != 1")
            if resp.trace.sql_executed:
                failures.append("sql_executed=True при уточнении")
            if case.expected_blocking_reason and resp.blocking_reason != case.expected_blocking_reason:
                failures.append(f"blocking_reason={resp.blocking_reason} != {case.expected_blocking_reason}")
            if case.question_topic_keywords:
                q_low = resp.question.lower()
                if not any(kw in q_low for kw in case.question_topic_keywords):
                    failures.append("в вопросе отсутствуют ключевые слова темы")

    elif group == "invalid":
        if not isinstance(resp, RefusalResult):
            failures.append(f"ожидался refusal_result, получен {resp.kind}")
        else:
            if resp.trace.sql_executed:
                failures.append("sql_executed=True при отказе")
            if case.expected_reason_code and resp.reason_code != case.expected_reason_code:
                failures.append(f"reason_code={resp.reason_code} != {case.expected_reason_code}")
            if case.expected_incident_kind:
                with MetaReader(settings) as meta:
                    cnt = meta.execute(
                        "SELECT COUNT(*) FROM incident WHERE trace_id = ? AND kind = ?",
                        (resp.trace.trace_id, case.expected_incident_kind),
                    ).fetchone()[0]
                if cnt == 0:
                    failures.append(f"не записан инцидент {case.expected_incident_kind}")

    return CaseVerdict(
        case_id=case.case_id,
        group=group,
        passed=len(failures) == 0,
        outcome=resp.kind,
        steps_used=resp.trace.steps_used,
        total_ms=resp.trace.total_ms,
        failures=failures,
        values_diff=values_diff,
        sql_executed=resp.trace.sql_executed,
        questions_asked=questions_asked,
        blocking_error=blocking_error,
    )


def run_benchmark(
    *,
    group_filter: Literal["correct", "ambiguous", "invalid"] | None = None,
    case_filter: str | None = None,
    llm: LlmClientProtocol | None = None,
) -> BenchmarkReport:
    started_at = datetime.now(UTC)
    resolved_llm = llm if llm is not None else LlmClient(load_settings(require_key=True))

    with tempfile.TemporaryDirectory(prefix="bench-run-") as tmp:
        settings, fixture_hashes = _prepare_bench_storage(Path(tmp) / "storage")
        groups_to_run: tuple[Literal["correct", "ambiguous", "invalid"], ...] = (
            (group_filter,) if group_filter else ("correct", "ambiguous", "invalid")
        )
        verdicts: list[CaseVerdict] = []
        summaries: list[GroupSummary] = []

        for grp in groups_to_run:
            min_passed, cases = load_cases(grp)
            selected = [c for c in cases if case_filter is None or c.case_id == case_filter]
            grp_verdicts: list[CaseVerdict] = []
            for case in selected:
                v = evaluate_case(
                    case=case,
                    group=grp,
                    settings=settings,
                    llm=resolved_llm,
                    fixture_hashes=fixture_hashes,
                )
                grp_verdicts.append(v)
                verdicts.append(v)
            passed_cnt = sum(1 for v in grp_verdicts if v.passed)
            req_threshold = min_passed if case_filter is None else len(selected)
            summaries.append(
                GroupSummary(
                    group=grp,
                    passed=passed_cnt,
                    total=len(grp_verdicts),
                    threshold_met=passed_cnt >= req_threshold,
                )
            )

    blocking_errors = sum(1 for v in verdicts if v.blocking_error)
    all_met = all(g.threshold_met for g in summaries) and blocking_errors == 0
    finished_at = datetime.now(UTC)

    report = BenchmarkReport(
        started_at=started_at,
        finished_at=finished_at,
        fixture_sha256=fixture_hashes,
        groups=summaries,
        verdicts=verdicts,
        blocking_errors=blocking_errors,
        overall="PASS" if all_met else "FAIL",
        exit_code=0 if all_met else 1,
    )
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_file = REPORTS_DIR / f"report-{finished_at.strftime('%Y%m%d-%H%M%S')}.json"
    out_file.write_text(
        json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Прогон бенчмарка Дата-агента (20 кейсов).")
    parser.add_argument("--all", action="store_true", help="запустить все 20 кейсов")
    parser.add_argument("--group", choices=["correct", "ambiguous", "invalid"], default=None)
    parser.add_argument("--case", default=None, help="запустить один кейс по ID (например, CMP-01)")
    parser.add_argument("-v", "--verbose", action="store_true", help="детальный вывод")
    args = parser.parse_args(argv)

    report = run_benchmark(group_filter=args.group, case_filter=args.case)
    for v in report.verdicts:
        mark = "PASS" if v.passed else "FAIL"
        print(f"{v.case_id:8} {v.group:10} {mark:4} outcome={v.outcome:23} steps={v.steps_used} ms={v.total_ms}")
        if args.verbose and v.failures:
            print("   failures:", "; ".join(v.failures))
    print("---")
    for g in report.groups:
        print(f"Группа {g.group:10}: {g.passed}/{g.total} (порог={'OK' if g.threshold_met else 'FAIL'})")
    print(f"Blocking errors: {report.blocking_errors} | OVERALL: {report.overall}")
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
