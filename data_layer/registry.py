"""Реестр датасетов и динамическая схема разрешённых таблиц/колонок.

Источники: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §2,
``specs/001-data-agent-mvp/data-model.md`` §3.2, §5.4.

Гарантии:

* ``allowed_schema(user_id, dataset_id)`` проверяет владельца в ``meta.db``.
  Обращение к чужому датасету фиксирует инцидент ``cross_user_access`` и
  поднимает ``PermissionError`` (не ``LookupError``).
* Разрешённая схема включает физические имена таблиц (``ds_*``) и колонок
  (``c_*`` + служебная ``_rid``) только для пригодных таблиц готового датасета.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from data_layer.db import ROW_ID_COLUMN, MetaReader, MetaWriter, Settings
from data_layer.importer import new_dataset_id
from data_layer.schemas import ColumnRole, InferredType


class ColumnSchema(BaseModel):
    """Схема одной колонки для валидатора и контекста."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    physical_name: str
    logical_name: str
    inferred_type: InferredType
    unit: str | None = None
    role: ColumnRole
    is_time_field: bool = False


class TableSchema(BaseModel):
    """Схема одной физической таблицы датасета."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    physical_name: str
    logical_name: str
    columns: dict[str, ColumnSchema] = Field(default_factory=dict)


class AllowedSchema(BaseModel):
    """Динамический белый список: единственный источник правды о физических именах."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    owner_user_id: str
    tables: dict[str, TableSchema] = Field(default_factory=dict)

    def table_columns_map(self) -> dict[str, frozenset[str]]:
        """Отображение ``physical_table -> frozenset(physical_columns)`` для ``DatasetReader``."""
        return {
            table_name.lower(): frozenset(col.lower() for col in table.columns)
            for table_name, table in self.tables.items()
        }


class DatasetSummary(BaseModel):
    """Краткая сводка датасета для списка и карточки."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    user_id: str
    display_name: str
    source_filename: str
    imported_at: datetime
    status: str
    n_tables: int
    n_rows_total: int


class DatasetRegistry:
    """Репозиторий чтения реестра датасетов и построения ``AllowedSchema``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def allowed_schema(self, user_id: str, dataset_id: str) -> AllowedSchema:
        """Возвращает белый список таблиц и колонок готового датасета.

        Raises:
            PermissionError: датасет принадлежит другому ``user_id`` (пишется инцидент).
            LookupError: датасет не найден или его статус отличается от ``ready``.
        """
        with MetaReader(self._settings) as meta:
            dataset_row = meta.execute(
                "SELECT dataset_id, user_id, status FROM dataset WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()

            if dataset_row is None:
                raise LookupError(f"датасет {dataset_id!r} не найден")

            owner = str(dataset_row["user_id"])
            if owner != user_id:
                self._record_cross_user_incident(
                    user_id=user_id,
                    dataset_id=dataset_id,
                    owner_user_id=owner,
                )
                raise PermissionError(
                    f"доступ к датасету {dataset_id!r} запрещён для пользователя {user_id!r}"
                )

            if str(dataset_row["status"]) != "ready":
                raise LookupError(
                    f"датасет {dataset_id!r} не готов (status={dataset_row['status']!r})"
                )

            table_rows = meta.execute(
                "SELECT table_id, logical_name, physical_name "
                "FROM dataset_table "
                "WHERE dataset_id = ? AND is_usable = 1 "
                "ORDER BY sheet_index",
                (dataset_id,),
            ).fetchall()

            card_row = meta.execute(
                "SELECT card_id FROM data_card WHERE dataset_id = ? AND user_id = ?",
                (dataset_id, user_id),
            ).fetchone()
            card_id = str(card_row["card_id"]) if card_row is not None else None

            tables: dict[str, TableSchema] = {}
            for table_row in table_rows:
                table_id = str(table_row["table_id"])
                physical_table = str(table_row["physical_name"])
                logical_table = str(table_row["logical_name"])

                col_rows = meta.execute(
                    "SELECT dc.column_id, dc.physical_name, dc.header_original, "
                    "       dc.inferred_type, dc.unit_detected, "
                    "       cc.unit AS card_unit, cc.role AS card_role, "
                    "       cc.is_time_field AS card_is_time "
                    "FROM dataset_column dc "
                    "LEFT JOIN card_column cc "
                    "  ON cc.column_id = dc.column_id AND cc.card_id = ? "
                    "WHERE dc.table_id = ? "
                    "ORDER BY dc.col_index",
                    (card_id, table_id),
                ).fetchall()

                columns: dict[str, ColumnSchema] = {
                    ROW_ID_COLUMN: ColumnSchema(
                        physical_name=ROW_ID_COLUMN,
                        logical_name=ROW_ID_COLUMN,
                        inferred_type="number",
                        unit=None,
                        role="key",
                        is_time_field=False,
                    )
                }
                for col_row in col_rows:
                    col_phys = str(col_row["physical_name"])
                    inferred: InferredType = col_row["inferred_type"]
                    unit = (
                        col_row["card_unit"]
                        if col_row["card_unit"] is not None
                        else col_row["unit_detected"]
                    )
                    role: ColumnRole = (
                        col_row["card_role"]
                        if col_row["card_role"] is not None
                        else _fallback_role(inferred)
                    )
                    is_time = bool(col_row["card_is_time"]) if col_row["card_is_time"] is not None else (
                        inferred == "date"
                    )
                    columns[col_phys] = ColumnSchema(
                        physical_name=col_phys,
                        logical_name=str(col_row["header_original"]),
                        inferred_type=inferred,
                        unit=str(unit) if unit is not None else None,
                        role=role,
                        is_time_field=is_time,
                    )

                tables[physical_table] = TableSchema(
                    physical_name=physical_table,
                    logical_name=logical_table,
                    columns=columns,
                )

        return AllowedSchema(
            dataset_id=dataset_id,
            owner_user_id=owner,
            tables=tables,
        )

    def list_datasets(self, user_id: str) -> list[DatasetSummary]:
        """Возвращает список датасетов пользователя от новых к старым."""
        with MetaReader(self._settings) as meta:
            rows = meta.execute(
                "SELECT dataset_id, user_id, display_name, source_filename, "
                "       imported_at, status, n_tables, n_rows_total "
                "FROM dataset "
                "WHERE user_id = ? "
                "ORDER BY imported_at DESC",
                (user_id,),
            ).fetchall()
        return [
            DatasetSummary(
                dataset_id=str(row["dataset_id"]),
                user_id=str(row["user_id"]),
                display_name=str(row["display_name"]),
                source_filename=str(row["source_filename"]),
                imported_at=datetime.fromisoformat(str(row["imported_at"])),
                status=str(row["status"]),
                n_tables=int(row["n_tables"]),
                n_rows_total=int(row["n_rows_total"]),
            )
            for row in rows
        ]

    def summarize(self, user_id: str, dataset_id: str) -> DatasetSummary:
        """Возвращает сводку одного датасета с проверкой владельца."""
        with MetaReader(self._settings) as meta:
            row = meta.execute(
                "SELECT dataset_id, user_id, display_name, source_filename, "
                "       imported_at, status, n_tables, n_rows_total "
                "FROM dataset "
                "WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"датасет {dataset_id!r} не найден")
        owner = str(row["user_id"])
        if owner != user_id:
            self._record_cross_user_incident(
                user_id=user_id,
                dataset_id=dataset_id,
                owner_user_id=owner,
            )
            raise PermissionError(
                f"доступ к датасету {dataset_id!r} запрещён для пользователя {user_id!r}"
            )
        return DatasetSummary(
            dataset_id=str(row["dataset_id"]),
            user_id=owner,
            display_name=str(row["display_name"]),
            source_filename=str(row["source_filename"]),
            imported_at=datetime.fromisoformat(str(row["imported_at"])),
            status=str(row["status"]),
            n_tables=int(row["n_tables"]),
            n_rows_total=int(row["n_rows_total"]),
        )

    def claim_dataset_id(self, user_id: str) -> str:
        """Генерирует новый уникальный ``dataset_id`` (ULID) для импорта."""
        if not user_id:
            raise ValueError("user_id обязателен")
        return new_dataset_id()

    def _record_cross_user_incident(
        self,
        *,
        user_id: str,
        dataset_id: str,
        owner_user_id: str,
    ) -> None:
        """Фиксирует попытку обращения к чужому датасету в таблице ``incident``."""
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO incident "
                "(incident_id, user_id, session_id, trace_id, kind, severity, "
                " request_text, detail_json, detected_at, resolution) "
                "VALUES (?, ?, NULL, NULL, 'cross_user_access', 'high', ?, ?, ?, NULL)",
                (
                    f"INC-{uuid.uuid4().hex[:16]}",
                    user_id,
                    f"dataset_id={dataset_id}",
                    json.dumps(
                        {
                            "dataset_id": dataset_id,
                            "owner_user_id": owner_user_id,
                            "actor_user_id": user_id,
                        },
                        ensure_ascii=False,
                    ),
                    datetime.now(UTC).isoformat(),
                ),
            )


def _fallback_role(inferred_type: InferredType) -> ColumnRole:
    if inferred_type == "date":
        return "date"
    if inferred_type == "number":
        return "measure"
    if inferred_type == "empty":
        return "ignored"
    return "dimension"


__all__ = [
    "AllowedSchema",
    "ColumnSchema",
    "DatasetRegistry",
    "DatasetSummary",
    "TableSchema",
]
