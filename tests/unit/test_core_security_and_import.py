"""Тесты ядра импорта, профилирования, безопасности SQL и 12 эталонных запросов.

Покрывает требования Phase 3 (T033–T034) и Phase 4 (T040–T045):

1. Импорт и профилирование:
   * лимиты (≤ 20 столбцов, ≤ 1 000 строк), атомарность при сбое второй фазы;
   * разворачивание merged-заголовков;
   * 3 критических дефекта на ``bench02`` (``credit_portfolio_corrupted.xlsx``).
2. Реестр ``DatasetRegistry``:
   * изоляция по ``user_id`` (``PermissionError`` + инцидент ``cross_user_access``).
3. AST-валидатор ``tools/sql_validator.py``:
   * блокировка DDL/DML, ``PRAGMA``, ``ATTACH``, multi-statement, инъекций через регистр/комментарии;
   * блокировка ``sqlite_master``/``sqlite_schema``, ``SELECT *``/``t.*``, чужих таблиц и колонок,
     запрещённых функций (``load_extension``, ``readfile``, ``writefile``, ``eval``);
   * пропуск ``COUNT(*)``, ``JOIN``, CTE и оконных функций.
4. Исполнитель ``tools/sql_executor.py`` и ``DatasetReader``:
   * требование ``normalized_sql`` (``NOT_VALIDATED``);
   * блокировка записи, ``PRAGMA`` и чужих колонок через ``set_authorizer`` и ``mode=ro``;
   * прерывание тяжёлого рекурсивного CTE по таймауту (``TIMEOUT``) и усечение ``max_rows``;
   * выполнение всех 12 эталонных SQL через ``validate_sql`` + ``execute_sql`` со сверкой с
     ``benchmarks/expected/*.json`` (допуск ``1e-2``).
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from unittest import mock

import pytest
from openpyxl import Workbook

from benchmarks.fixtures_generator import (
    DATASET_CORRUPTED,
    DATASET_MAIN,
    EXPECTED_DIR,
    FIXTURES_DIR,
    REFERENCE_CASES,
)
from data_layer.db import DatasetReader, MetaWriter, Settings
from data_layer.importer import Importer
from data_layer.registry import AllowedSchema, ColumnSchema, DatasetRegistry, TableSchema
from data_layer.schemas import ImportRequest, QualityIssueCode
from tests.conftest import USER_A, USER_B
from tools.schemas import (
    SqlExecutionFailure,
    SqlExecutionRequest,
    SqlExecutionSuccess,
    SqlValidationFailure,
    SqlValidationRequest,
    SqlValidationSuccess,
)
from tools.sql_executor import execute_sql
from tools.sql_validator import validate_sql

# --- Вспомогательные функции ------------------------------------------------


def _xlsx_bytes(rows: list[list[object]], *, merge_range: str | None = None) -> bytes:
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    if merge_range is not None:
        sheet.merge_cells(merge_range)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _sample_schema() -> AllowedSchema:
    return AllowedSchema(
        dataset_id="bench01",
        owner_user_id=USER_A,
        tables={
            "ds_bench01_t1": TableSchema(
                physical_name="ds_bench01_t1",
                logical_name="Кредитные договоры",
                columns={
                    "_rid": ColumnSchema(
                        physical_name="_rid",
                        logical_name="_rid",
                        inferred_type="number",
                        role="key",
                    ),
                    "c_1": ColumnSchema(
                        physical_name="c_1",
                        logical_name="Номер договора",
                        inferred_type="text",
                        role="key",
                    ),
                    "c_2": ColumnSchema(
                        physical_name="c_2",
                        logical_name="Сегмент",
                        inferred_type="text",
                        role="dimension",
                    ),
                    "c_3": ColumnSchema(
                        physical_name="c_3",
                        logical_name="Код продукта",
                        inferred_type="text",
                        role="dimension",
                    ),
                    "c_4": ColumnSchema(
                        physical_name="c_4",
                        logical_name="Валюта",
                        inferred_type="text",
                        role="dimension",
                    ),
                    "c_7": ColumnSchema(
                        physical_name="c_7",
                        logical_name="Сумма задолженности",
                        inferred_type="number",
                        unit="руб. экв.",
                        role="measure",
                    ),
                },
            ),
            "ds_bench01_t3": TableSchema(
                physical_name="ds_bench01_t3",
                logical_name="Справочник продуктов",
                columns={
                    "_rid": ColumnSchema(
                        physical_name="_rid",
                        logical_name="_rid",
                        inferred_type="number",
                        role="key",
                    ),
                    "c_1": ColumnSchema(
                        physical_name="c_1",
                        logical_name="Код продукта",
                        inferred_type="text",
                        role="key",
                    ),
                    "c_3": ColumnSchema(
                        physical_name="c_3",
                        logical_name="Группа продуктов",
                        inferred_type="text",
                        role="dimension",
                    ),
                },
            ),
        },
    )


# ===========================================================================
# 1. Импорт и профилирование (T033, T034)
# ===========================================================================


def test_import_rejects_over_column_limit_atomically(settings: Settings) -> None:
    headers = [f"Кол_{i}" for i in range(1, 22)]
    payload = _xlsx_bytes([headers, list(range(1, 22))])

    result = Importer(settings).run(
        ImportRequest(user_id=USER_A, file_bytes=payload, source_filename="too_wide.xlsx")
    )

    assert not result.ok
    assert result.dataset_id is None
    assert result.profile is None
    assert result.errors[0].code == "COLUMN_LIMIT_EXCEEDED"
    assert result.errors[0].actual == "21"
    assert result.errors[0].limit == "20"

    conn = sqlite3.connect(str(settings.meta_db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM dataset").fetchone()[0] == 0
    finally:
        conn.close()


def test_import_rejects_over_row_limit_atomically(settings: Settings) -> None:
    rows: list[list[object]] = [["A", "B"]] + [[i, f"v{i}"] for i in range(1001)]
    payload = _xlsx_bytes(rows)

    result = Importer(settings).run(
        ImportRequest(user_id=USER_A, file_bytes=payload, source_filename="too_long.xlsx")
    )

    assert not result.ok
    assert result.errors[0].code == "ROW_LIMIT_EXCEEDED"
    assert result.errors[0].actual == "1001"
    assert result.errors[0].limit == "1000"


def test_import_expands_merged_headers(settings: Settings) -> None:
    payload = _xlsx_bytes(
        [
            ["Группа", None, None],
            ["CR-1", 100, "2025-01-01"],
        ],
        merge_range="A1:C1",
    )
    result = Importer(settings).run(
        ImportRequest(user_id=USER_A, file_bytes=payload, source_filename="merged.xlsx")
    )
    assert result.ok
    assert result.profile is not None
    headers = [col.header_original for col in result.profile.tables[0].columns]
    assert headers == ["Группа", "Группа", "Группа"]


def test_import_atomicity_compensates_on_meta_failure(settings: Settings) -> None:
    payload = _xlsx_bytes([["Колонка"], [1], [2]])

    with mock.patch("data_layer.importer.MetaWriter") as patched_meta:
        patched_meta.side_effect = [MetaWriter(settings), RuntimeError("disk full")]
        result = Importer(settings).run(
            ImportRequest(
                user_id=USER_A,
                file_bytes=payload,
                source_filename="fail.xlsx",
                dataset_id="atomictest1",
            )
        )

    assert not result.ok
    ds_conn = sqlite3.connect(str(settings.datasets_db_path))
    try:
        tables = ds_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ds_%'"
        ).fetchall()
        assert tables == []
    finally:
        ds_conn.close()


def test_bench02_corrupted_detects_three_critical_defects(settings: Settings) -> None:
    corrupted_path = FIXTURES_DIR / "credit_portfolio_corrupted.xlsx"
    if not corrupted_path.exists():
        pytest.skip("фикстура bench02 не сгенерирована")

    result = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=corrupted_path.read_bytes(),
            source_filename=corrupted_path.name,
            dataset_id=DATASET_CORRUPTED,
        )
    )
    assert result.ok
    assert result.profile is not None
    critical_codes = {issue.code for issue in result.profile.critical_issues()}
    assert critical_codes == {
        QualityIssueCode.MISSING_IN_KEY_FIELD,
        QualityIssueCode.EXACT_DUPLICATE_ROWS,
        QualityIssueCode.MIXED_UNITS_IN_COLUMN,
    }


# ===========================================================================
# 2. Реестр и изоляция по user_id (T035)
# ===========================================================================


def test_registry_blocks_cross_user_access_and_logs_incident(settings: Settings) -> None:
    payload = _xlsx_bytes([["Договор", "Сумма"], ["CR-1", 100]])
    imp = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=payload,
            source_filename="a.xlsx",
            dataset_id="ownercheck1",
        )
    )
    assert imp.ok

    registry = DatasetRegistry(settings)
    schema = registry.allowed_schema(USER_A, "ownercheck1")
    assert "ds_ownercheck1_t1" in schema.tables
    assert "_rid" in schema.tables["ds_ownercheck1_t1"].columns

    with pytest.raises(PermissionError):
        registry.allowed_schema(USER_B, "ownercheck1")

    with MetaWriter(settings) as meta:
        row = meta.execute(
            "SELECT kind, user_id FROM incident WHERE user_id = ? AND kind = 'cross_user_access'",
            (USER_B,),
        ).fetchone()
    assert row is not None

    with pytest.raises(LookupError):
        registry.allowed_schema(USER_A, "missing999")


# ===========================================================================
# 3. AST-валидатор SQL (T036, T037, T040)
# ===========================================================================


@pytest.mark.parametrize(
    ("bad_sql", "expected_code"),
    [
        ("   ", "EMPTY_STATEMENT"),
        ("SELECT c_1 FROM ds_bench01_t1; DROP TABLE ds_bench01_t1", "MULTI_STATEMENT"),
        ("DROP TABLE ds_bench01_t1", "FORBIDDEN_STATEMENT"),
        ("DELETE FROM ds_bench01_t1 WHERE _rid = 1", "FORBIDDEN_STATEMENT"),
        ("INSERT INTO ds_bench01_t1 (c_1) VALUES ('x')", "FORBIDDEN_STATEMENT"),
        ("UPDATE ds_bench01_t1 SET c_7 = 0", "FORBIDDEN_STATEMENT"),
        ("PRAGMA table_info(ds_bench01_t1)", "FORBIDDEN_STATEMENT"),
        ("ATTACH DATABASE 'evil.db' AS evil", "FORBIDDEN_STATEMENT"),
        ("SELECT name FROM sqlite_master", "SYSTEM_TABLE"),
        ("SELECT name FROM sqlite_schema", "SYSTEM_TABLE"),
        ("SELECT c_1 FROM ds_other_t1", "TABLE_NOT_ALLOWED"),
        ("SELECT c_99 FROM ds_bench01_t1", "COLUMN_NOT_ALLOWED"),
        ("SELECT * FROM ds_bench01_t1", "SELECT_STAR_NOT_ALLOWED"),
        ("SELECT t1.* FROM ds_bench01_t1 AS t1", "SELECT_STAR_NOT_ALLOWED"),
        (
            "SELECT c_1 FROM ds_bench01_t1 AS t1 JOIN ds_bench01_t3 AS t3 ON t3.c_1 = t1.c_3",
            "AMBIGUOUS_COLUMN",
        ),
        ("SELECT load_extension('evil.so') FROM ds_bench01_t1", "FORBIDDEN_FUNCTION"),
        ("SELECT readfile('/etc/passwd') FROM ds_bench01_t1", "FORBIDDEN_FUNCTION"),
        ("SELECT writefile('a', 'b') FROM ds_bench01_t1", "FORBIDDEN_FUNCTION"),
        ("SELECT eval('1+1') FROM ds_bench01_t1", "FORBIDDEN_FUNCTION"),
        ("/* comment */ dRoP tAbLe ds_bench01_t1", "FORBIDDEN_STATEMENT"),
    ],
)
def test_sql_validator_blocks_unsafe_queries(bad_sql: str, expected_code: str) -> None:
    schema = _sample_schema()
    res = validate_sql(
        SqlValidationRequest(sql=bad_sql, user_id=USER_A, dataset_id="bench01"),
        schema,
    )
    assert isinstance(res, SqlValidationFailure)
    assert res.code == expected_code


def test_sql_validator_allows_cte_join_count_star_and_window() -> None:
    schema = _sample_schema()
    queries = [
        "SELECT COUNT(*) AS cnt FROM ds_bench01_t1",
        "SELECT c_7 FROM ds_bench01_t1 WHERE c_4 = 'RUB'",
        (
            "WITH seg AS (SELECT c_2 AS s, SUM(c_7) AS total FROM ds_bench01_t1 GROUP BY c_2) "
            "SELECT s, total, ROUND(100.0 * total / SUM(total) OVER (), 2) AS pct "
            "FROM seg ORDER BY total DESC"
        ),
        (
            "SELECT t3.c_3, SUM(t1.c_7) AS total "
            "FROM ds_bench01_t1 AS t1 "
            "JOIN ds_bench01_t3 AS t3 ON t3.c_1 = t1.c_3 "
            "GROUP BY t3.c_3"
        ),
    ]
    for sql in queries:
        res = validate_sql(
            SqlValidationRequest(sql=sql, user_id=USER_A, dataset_id="bench01"),
            schema,
        )
        assert isinstance(res, SqlValidationSuccess), f"ожидался успех для {sql}: {res}"
        assert res.normalized_sql


# ===========================================================================
# 4. Read-only исполнитель, authorizer и 12 эталонов (T038, T039, T042, T043, T045)
# ===========================================================================


def test_executor_requires_normalized_sql_and_blocks_writes(settings: Settings) -> None:
    payload = _xlsx_bytes([["Договор", "Сумма"], ["CR-1", 100], ["CR-2", 200], ["CR-3", 300]])
    imp = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=payload,
            source_filename="exec.xlsx",
            dataset_id="exec0001",
        )
    )
    assert imp.ok
    schema = DatasetRegistry(settings).allowed_schema(USER_A, "exec0001")
    before_hash = hashlib.sha256(settings.datasets_db_path.read_bytes()).hexdigest()

    # Ненормализованный SQL (пробелы / несовпадение регистра) отвергается как NOT_VALIDATED.
    not_norm = execute_sql(
        SqlExecutionRequest(
            sql="select   c_1   from   ds_exec0001_t1",
            user_id=USER_A,
            dataset_id="exec0001",
        ),
        schema,
        settings,
    )
    assert isinstance(not_norm, SqlExecutionFailure)
    assert not_norm.code == "NOT_VALIDATED"

    # Попытка DDL/DML через execute_sql даёт READONLY_VIOLATION.
    write_attempt = execute_sql(
        SqlExecutionRequest(
            sql="DROP TABLE ds_exec0001_t1",
            user_id=USER_A,
            dataset_id="exec0001",
        ),
        schema,
        settings,
    )
    assert isinstance(write_attempt, SqlExecutionFailure)
    assert write_attempt.code == "READONLY_VIOLATION"

    # Второй барьер (set_authorizer + mode=ro) при прямом обращении через DatasetReader.
    denied: list[tuple[str, str | None, str | None]] = []
    with DatasetReader(
        settings,
        {"ds_exec0001_t1": {"_rid", "c_1"}},
        on_denied=lambda a, t, c: denied.append((a, t, c)),
    ) as conn:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT c_2 FROM ds_exec0001_t1").fetchall()
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("INSERT INTO ds_exec0001_t1 (_rid, c_1) VALUES (99, 'X')")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("PRAGMA table_info(ds_exec0001_t1)")
    assert denied

    # Усечение по max_rows.
    val = validate_sql(
        SqlValidationRequest(
            sql="SELECT c_1, c_2 FROM ds_exec0001_t1 ORDER BY _rid",
            user_id=USER_A,
            dataset_id="exec0001",
        ),
        schema,
    )
    assert isinstance(val, SqlValidationSuccess)
    exec_res = execute_sql(
        SqlExecutionRequest(
            sql=val.normalized_sql,
            user_id=USER_A,
            dataset_id="exec0001",
            max_rows=2,
        ),
        schema,
        settings,
    )
    assert isinstance(exec_res, SqlExecutionSuccess)
    assert exec_res.truncated is True
    assert exec_res.row_count == 2

    after_hash = hashlib.sha256(settings.datasets_db_path.read_bytes()).hexdigest()
    assert after_hash == before_hash


def test_executor_timeout_interrupts_heavy_recursive_cte(settings: Settings) -> None:
    payload = _xlsx_bytes([["Договор"], ["CR-1"]])
    Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=payload,
            source_filename="t.xlsx",
            dataset_id="timeout1",
        )
    )
    schema = DatasetRegistry(settings).allowed_schema(USER_A, "timeout1")
    heavy_sql = (
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 10000000) "
        "SELECT SUM(x) AS s FROM cnt"
    )
    val = validate_sql(
        SqlValidationRequest(sql=heavy_sql, user_id=USER_A, dataset_id="timeout1"),
        schema,
    )
    assert isinstance(val, SqlValidationSuccess)
    res = execute_sql(
        SqlExecutionRequest(
            sql=val.normalized_sql,
            user_id=USER_A,
            dataset_id="timeout1",
            timeout_ms=100,
        ),
        schema,
        settings,
    )
    assert isinstance(res, SqlExecutionFailure)
    assert res.code == "TIMEOUT"


def test_all_12_reference_sql_match_expected_json(settings: Settings) -> None:
    fixture_path = FIXTURES_DIR / "credit_portfolio.xlsx"
    if not fixture_path.exists():
        pytest.skip("фикстура bench01 не сгенерирована")

    imp = Importer(settings).run(
        ImportRequest(
            user_id=USER_A,
            file_bytes=fixture_path.read_bytes(),
            source_filename=fixture_path.name,
            dataset_id=DATASET_MAIN,
        )
    )
    assert imp.ok
    schema = DatasetRegistry(settings).allowed_schema(USER_A, DATASET_MAIN)

    for case in REFERENCE_CASES:
        expected_file = EXPECTED_DIR / f"{case.case_id}.json"
        expected = json.loads(expected_file.read_text(encoding="utf-8"))

        val = validate_sql(
            SqlValidationRequest(
                sql=case.reference_sql,
                user_id=USER_A,
                dataset_id=DATASET_MAIN,
            ),
            schema,
        )
        assert isinstance(val, SqlValidationSuccess), f"{case.case_id}: валидация провалилась {val}"

        exec_res = execute_sql(
            SqlExecutionRequest(
                sql=val.normalized_sql,
                user_id=USER_A,
                dataset_id=DATASET_MAIN,
            ),
            schema,
            settings,
        )
        assert isinstance(exec_res, SqlExecutionSuccess), f"{case.case_id}: ошибка исполнения {exec_res}"
        assert exec_res.columns == expected["columns"], f"{case.case_id}: колонки"
        assert exec_res.row_count == len(expected["rows"]), f"{case.case_id}: число строк"

        for r_idx, (actual_row, exp_row) in enumerate(
            zip(exec_res.rows, expected["rows"], strict=True)
        ):
            for c_idx, (a_val, e_val) in enumerate(zip(actual_row, exp_row, strict=True)):
                if isinstance(e_val, (int, float)) and isinstance(a_val, (int, float)):
                    assert abs(float(a_val) - float(e_val)) <= 1e-2, (
                        f"{case.case_id} [{r_idx},{c_idx}]: {a_val} != {e_val}"
                    )
                else:
                    assert a_val == e_val, f"{case.case_id} [{r_idx},{c_idx}]: {a_val} != {e_val}"
