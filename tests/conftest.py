"""Общие фикстуры тестов.

Задачи T009, T021-T023. Фикстуры намеренно не обращаются к сети и к модели: контрактные
тесты должны проходить на любой машине без ``LLM_API_KEY``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from data_layer.db import Settings, init_storage
from data_layer.schemas import (
    ColumnProfile,
    ColumnSemantics,
    DataCard,
    DatasetProfile,
    MetricDefinition,
    QualityIssue,
    QualityIssueCode,
    TableProfile,
    TableSemantics,
)

# --- Идентификаторы тестовых пользователей ----------------------------------

USER_A = "analyst-01"
USER_B = "analyst-02"


@pytest.fixture
def storage_dir(tmp_path: Path) -> Path:
    """Изолированный каталог хранилища для одного теста."""
    target = tmp_path / "storage"
    target.mkdir(parents=True, exist_ok=True)
    return target


@pytest.fixture
def settings(storage_dir: Path) -> Settings:
    """Инициализированные ``meta.db`` и ``datasets.db`` в временном каталоге."""
    resolved = Settings.from_storage_dir(storage_dir)
    init_storage(resolved)
    return resolved


@pytest.fixture
def meta_connection(settings: Settings) -> Iterator[sqlite3.Connection]:
    """Соединение записи с ``meta.db`` для подготовки данных в тесте."""
    connection = sqlite3.connect(str(settings.meta_db_path))
    connection.execute("PRAGMA foreign_keys = ON")
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def seeded_user(meta_connection: sqlite3.Connection) -> str:
    """Создаёт пользователя ``analyst-01`` и возвращает его идентификатор."""
    meta_connection.execute(
        "INSERT OR REPLACE INTO app_user (user_id, display_name, created_at) VALUES (?, ?, ?)",
        (USER_A, "Аналитик 1", datetime.now(UTC).isoformat()),
    )
    return USER_A


# --- Фабрики контрактных объектов -------------------------------------------


def make_column(
    column_id: str,
    table_id: str,
    index: int,
    *,
    header: str = "Колонка",
    inferred_type: str = "number",
    confidence: float = 1.0,
    n_missing: int = 0,
    pct_missing: float = 0.0,
    unit: str | None = None,
) -> ColumnProfile:
    """Создаёт профиль колонки с предсказуемыми значениями по умолчанию."""
    return ColumnProfile(
        column_id=column_id,
        table_id=table_id,
        physical_name=f"c_{index}",
        header_original=header,
        col_index=index,
        inferred_type=inferred_type,  # type: ignore[arg-type]
        type_confidence=confidence,
        n_missing=n_missing,
        pct_missing=pct_missing,
        n_distinct=None,
        unit_detected=unit,
        samples=[],
    )


def make_table(
    table_id: str = "tbl-1",
    *,
    dataset_id: str = "bench0001",
    sheet_index: int = 1,
    logical_name: str = "Лист1",
    n_rows: int = 10,
    columns: list[ColumnProfile] | None = None,
    is_usable: bool = True,
    unusable_reason: str | None = None,
) -> TableProfile:
    """Создаёт профиль таблицы; по умолчанию — одна числовая колонка."""
    resolved_columns = (
        columns
        if columns is not None
        else [make_column(f"{table_id}-c1", table_id, 1)]
    )
    return TableProfile(
        table_id=table_id,
        sheet_index=sheet_index,
        logical_name=logical_name,
        physical_name=f"ds_{dataset_id}_t{sheet_index}",
        n_rows=n_rows,
        n_cols=len(resolved_columns),
        is_usable=is_usable,
        unusable_reason=unusable_reason,
        columns=resolved_columns,
    )


def make_issue(
    code: QualityIssueCode = QualityIssueCode.EXACT_DUPLICATE_ROWS,
    *,
    issue_id: str = "issue-1",
    table_id: str | None = "tbl-1",
    column_id: str | None = None,
    message: str = "дефект",
) -> QualityIssue:
    """Создаёт дефект качества с корректной парой ``severity``/``blocks_metric``."""
    critical = code in {
        QualityIssueCode.MISSING_IN_KEY_FIELD,
        QualityIssueCode.EXACT_DUPLICATE_ROWS,
        QualityIssueCode.MIXED_UNITS_IN_COLUMN,
        QualityIssueCode.TABLE_NOT_USABLE,
    }
    return QualityIssue(
        issue_id=issue_id,
        code=code,
        severity="critical" if critical else "warning",
        blocks_metric=critical,
        message=message,
        table_id=table_id,
        column_id=column_id,
        detail={},
    )


def make_profile(
    *,
    dataset_id: str = "bench0001",
    user_id: str = USER_A,
    tables: list[TableProfile] | None = None,
    issues: list[QualityIssue] | None = None,
) -> DatasetProfile:
    """Создаёт профиль датасета; по умолчанию — одна таблица без дефектов."""
    resolved_tables = tables if tables is not None else [make_table(dataset_id=dataset_id)]
    total = sum(table.n_rows for table in resolved_tables)
    return DatasetProfile(
        dataset_id=dataset_id,
        user_id=user_id,
        display_name="Тестовый датасет",
        source_filename="test.xlsx",
        imported_at=datetime.now(UTC),
        n_rows_total=total,
        tables=resolved_tables,
        issues=issues if issues is not None else [],
    )


def make_card(
    *,
    dataset_id: str = "bench0001",
    user_id: str = USER_A,
    version: int = 1,
    columns: list[ColumnSemantics] | None = None,
    metrics: list[MetricDefinition] | None = None,
    tables: list[TableSemantics] | None = None,
) -> DataCard:
    """Создаёт карточку данных с одной измеряемой колонкой по умолчанию."""
    resolved_columns = (
        columns
        if columns is not None
        else [
            ColumnSemantics(
                column_id="tbl-1-c1",
                business_name="Сумма",
                unit="руб.",
                role="measure",
            )
        ]
    )
    return DataCard(
        card_id=f"card-{dataset_id}",
        dataset_id=dataset_id,
        user_id=user_id,
        version=version,
        updated_at=datetime.now(UTC),
        tables=tables if tables is not None else [],
        columns=resolved_columns,
        metrics=metrics if metrics is not None else [],
    )
