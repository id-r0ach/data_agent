"""Семантический слой: загрузка, сохранение и валидация карточки данных.

Источники: ``specs/001-data-agent-mvp/contracts/data-layer-contracts.md`` §3,
``specs/001-data-agent-mvp/data-model.md`` §3.3, tasks T046–T049.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from data_layer.db import MetaReader, MetaWriter, Settings
from data_layer.registry import AllowedSchema, DatasetRegistry
from data_layer.schemas import (
    CARD_CONTEXT_MAX_CHARS,
    CardValidationError,
    ColumnSemantics,
    DataCard,
    DatasetProfile,
    MetricDefinition,
    SaveCardResult,
    TableSemantics,
)
from tools.schemas import SqlValidationFailure, SqlValidationRequest
from tools.sql_validator import validate_sql

_AGGREGATE_NODES = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max)
_DIV_ZERO_RE = re.compile(r"/\s*0(?:\.0+)?(?![0-9.])")


class CardService:
    """Сервис работы с ``DataCard`` в ``meta.db``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._registry = DatasetRegistry(settings)

    def load(self, user_id: str, dataset_id: str) -> DataCard:
        """Загружает карточку данных с проверкой владельца.

        Raises:
            PermissionError: датасет принадлежит другому ``user_id`` (пишется инцидент).
            LookupError: датасет или карточка не найдены.
        """
        with MetaReader(self._settings) as meta:
            ds_row = meta.execute(
                "SELECT dataset_id, user_id FROM dataset WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()
            if ds_row is None:
                raise LookupError(f"датасет {dataset_id!r} не найден")
            owner = str(ds_row["user_id"])
            if owner != user_id:
                self._record_cross_user_incident(
                    user_id=user_id,
                    dataset_id=dataset_id,
                    owner_user_id=owner,
                )
                raise PermissionError(
                    f"доступ к карточке датасета {dataset_id!r} запрещён для {user_id!r}"
                )

            card_row = meta.execute(
                "SELECT card_id, dataset_id, user_id, version, updated_at "
                "FROM data_card WHERE dataset_id = ? AND user_id = ?",
                (dataset_id, user_id),
            ).fetchone()
            if card_row is None:
                raise LookupError(f"карточка для датасета {dataset_id!r} не найдена")

            card_id = str(card_row["card_id"])
            table_rows = meta.execute(
                "SELECT ct.table_id, ct.business_name, ct.description "
                "FROM card_table ct "
                "JOIN dataset_table dt ON dt.table_id = ct.table_id "
                "WHERE ct.card_id = ? "
                "ORDER BY dt.sheet_index",
                (card_id,),
            ).fetchall()
            col_rows = meta.execute(
                "SELECT cc.column_id, cc.business_name, cc.description, "
                "       cc.unit, cc.role, cc.is_time_field "
                "FROM card_column cc "
                "JOIN dataset_column dc ON dc.column_id = cc.column_id "
                "JOIN dataset_table dt ON dt.table_id = dc.table_id "
                "WHERE cc.card_id = ? "
                "ORDER BY dt.sheet_index, dc.col_index",
                (card_id,),
            ).fetchall()
            metric_rows = meta.execute(
                "SELECT metric_id, name, description, unit, scenario_hint, "
                "       sql_expression, depends_tables, is_active "
                "FROM card_metric "
                "WHERE card_id = ? "
                "ORDER BY created_at, name",
                (card_id,),
            ).fetchall()

        return DataCard(
            card_id=card_id,
            dataset_id=str(card_row["dataset_id"]),
            user_id=str(card_row["user_id"]),
            version=int(card_row["version"]),
            updated_at=datetime.fromisoformat(str(card_row["updated_at"])),
            tables=[
                TableSemantics(
                    table_id=str(row["table_id"]),
                    business_name=str(row["business_name"]),
                    description=row["description"],
                )
                for row in table_rows
            ],
            columns=[
                ColumnSemantics(
                    column_id=str(row["column_id"]),
                    business_name=str(row["business_name"]),
                    description=row["description"],
                    unit=row["unit"],
                    role=row["role"],
                    is_time_field=bool(row["is_time_field"]),
                )
                for row in col_rows
            ],
            metrics=[
                MetricDefinition(
                    metric_id=str(row["metric_id"]),
                    name=str(row["name"]),
                    description=row["description"],
                    unit=row["unit"],
                    scenario_hint=row["scenario_hint"],
                    sql_expression=str(row["sql_expression"]),
                    depends_tables=json.loads(str(row["depends_tables"])),
                    is_active=bool(row["is_active"]),
                )
                for row in metric_rows
            ],
        )

    def save(self, user_id: str, card: DataCard) -> SaveCardResult:
        """Проверяет и сохраняет карточку с инкрементом ``version``."""
        current = self.load(user_id, card.dataset_id)
        schema = self._registry.allowed_schema(user_id, card.dataset_id)
        errors = self._validate_card(user_id, card, schema)
        if errors:
            return SaveCardResult(ok=False, errors=errors)

        now = datetime.now(UTC)
        new_version = current.version + 1
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "UPDATE data_card SET version = ?, updated_at = ? "
                "WHERE card_id = ? AND user_id = ?",
                (new_version, now.isoformat(), current.card_id, user_id),
            )
            for tbl in card.tables:
                meta.execute(
                    "UPDATE card_table SET business_name = ?, description = ? "
                    "WHERE card_id = ? AND table_id = ?",
                    (tbl.business_name, tbl.description, current.card_id, tbl.table_id),
                )
            for col in card.columns:
                meta.execute(
                    "UPDATE card_column SET business_name = ?, description = ?, "
                    "unit = ?, role = ?, is_time_field = ? "
                    "WHERE card_id = ? AND column_id = ?",
                    (
                        col.business_name,
                        col.description,
                        col.unit,
                        col.role,
                        1 if col.is_time_field else 0,
                        current.card_id,
                        col.column_id,
                    ),
                )

            meta.execute("DELETE FROM card_metric WHERE card_id = ?", (current.card_id,))
            now_iso = now.isoformat()
            for metric in card.metrics:
                meta.execute(
                    "INSERT INTO card_metric "
                    "(metric_id, card_id, name, description, unit, scenario_hint, "
                    " sql_expression, depends_tables, is_active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        metric.metric_id,
                        current.card_id,
                        metric.name,
                        metric.description,
                        metric.unit,
                        metric.scenario_hint,
                        metric.sql_expression,
                        json.dumps(metric.depends_tables, ensure_ascii=False),
                        1 if metric.is_active else 0,
                        now_iso,
                        now_iso,
                    ),
                )

        updated = DataCard(
            card_id=current.card_id,
            dataset_id=card.dataset_id,
            user_id=user_id,
            version=new_version,
            updated_at=now,
            tables=card.tables,
            columns=card.columns,
            metrics=card.metrics,
        )
        return SaveCardResult(ok=True, card=updated)

    def add_metric(self, user_id: str, dataset_id: str, metric: MetricDefinition) -> SaveCardResult:
        """Добавляет пользовательскую метрику к карточке и сохраняет её."""
        card = self.load(user_id, dataset_id)
        updated_card = card.model_copy(update={"metrics": [*card.metrics, metric]})
        return self.save(user_id, updated_card)

    def delete_metric(self, user_id: str, dataset_id: str, metric_id: str) -> SaveCardResult:
        """Удаляет пользовательскую метрику из карточки."""
        card = self.load(user_id, dataset_id)
        remaining = [m for m in card.metrics if m.metric_id != metric_id]
        updated_card = card.model_copy(update={"metrics": remaining})
        return self.save(user_id, updated_card)

    def agent_context(
        self,
        user_id: str,
        dataset_id: str,
        *,
        profile: DatasetProfile | None = None,
        max_chars: int = CARD_CONTEXT_MAX_CHARS,
    ) -> str:
        """Читает актуальную карточку из БД и формирует семантический контекст."""
        card = self.load(user_id, dataset_id)
        if profile is None:
            return card.agent_context(max_chars=max_chars)

        col_to_phys = {
            col.column_id: col.physical_name
            for table in profile.tables
            for col in table.columns
        }
        col_to_table = {
            col.column_id: table.table_id
            for table in profile.tables
            for col in table.columns
        }
        table_phys = {table.table_id: table.physical_name for table in profile.tables}

        lines: list[str] = [f"Карточка данных (версия {card.version}):"]
        for tbl in card.tables:
            phys_name = table_phys.get(tbl.table_id, tbl.table_id)
            desc = f" — {tbl.description}" if tbl.description else ""
            lines.append(f"\nТаблица {tbl.business_name!r} ({phys_name}){desc}")
            for col in card.columns:
                if col_to_table.get(col.column_id) != tbl.table_id:
                    continue
                phys_col = col_to_phys.get(col.column_id, col.column_id)
                unit = f", ед.: {col.unit}" if col.unit else ""
                time_flag = ", поле времени" if col.is_time_field else ""
                lines.append(
                    f"  - {col.business_name!r} [{phys_col}] роль={col.role}{unit}{time_flag}"
                )

        active_metrics = [m for m in card.metrics if m.is_active]
        if active_metrics:
            lines.append("\nПользовательские метрики (использовать как есть):")
            for metric in active_metrics:
                unit = f", ед.: {metric.unit}" if metric.unit else ""
                tables = ", ".join(metric.depends_tables)
                lines.append(
                    f"  - {metric.name!r}: {metric.sql_expression} (таблицы: {tables}{unit})"
                )

        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 20].rstrip() + "\n… [карточка усечена]"

    def _validate_card(
        self,
        user_id: str,
        card: DataCard,
        schema: AllowedSchema,
    ) -> list[CardValidationError]:
        errors: list[CardValidationError] = []

        for col in card.columns:
            if col.unit is not None and len(col.unit) > 32:
                errors.append(
                    CardValidationError(
                        code="UNIT_TOO_LONG",
                        column_id=col.column_id,
                        message=f"единица измерения для {col.business_name!r} длиннее 32 символов",
                    )
                )

        seen_names: set[str] = set()
        for metric in card.metrics:
            name_norm = metric.name.strip().lower()
            if not name_norm:
                errors.append(
                    CardValidationError(
                        code="EMPTY_METRIC_NAME",
                        message="название метрики не может быть пустым",
                    )
                )
                continue
            if name_norm in seen_names:
                errors.append(
                    CardValidationError(
                        code="DUPLICATE_METRIC_NAME",
                        metric_name=metric.name,
                        message=f"метрика с названием {metric.name!r} уже существует",
                    )
                )
                continue
            seen_names.add(name_norm)

            if metric.unit is not None and len(metric.unit) > 32:
                errors.append(
                    CardValidationError(
                        code="UNIT_TOO_LONG",
                        metric_name=metric.name,
                        message=f"единица измерения метрики {metric.name!r} длиннее 32 символов",
                    )
                )

            errors.extend(self._validate_metric_expression(user_id, card.dataset_id, metric, schema))

        return errors

    def _validate_metric_expression(
        self,
        user_id: str,
        dataset_id: str,
        metric: MetricDefinition,
        schema: AllowedSchema,
    ) -> list[CardValidationError]:
        expr = metric.sql_expression.strip()
        if not expr or ";" in expr or "--" in expr or "/*" in expr:
            return [
                CardValidationError(
                    code="FORBIDDEN_EXPRESSION",
                    metric_name=metric.name,
                    message="выражение метрики не должно содержать ';', комментариев или быть пустым",
                )
            ]
        if expr.upper().startswith("SELECT"):
            return [
                CardValidationError(
                    code="FORBIDDEN_EXPRESSION",
                    metric_name=metric.name,
                    message="метрика задаётся выражением агрегата без SELECT",
                )
            ]
        if _DIV_ZERO_RE.search(expr):
            return [
                CardValidationError(
                    code="DIVISION_BY_ZERO_RISK",
                    metric_name=metric.name,
                    message="обнаружено деление на константный ноль; используйте NULLIF(..., 0)",
                )
            ]

        for tbl in metric.depends_tables:
            if tbl not in schema.tables:
                return [
                    CardValidationError(
                        code="DANGLING_REFERENCE",
                        metric_name=metric.name,
                        message=f"таблица {tbl!r} не найдена в датасете {dataset_id!r}",
                    )
                ]

        base_table = metric.depends_tables[0]
        wrapped_sql = f"SELECT {expr} FROM {base_table}"
        val_res = validate_sql(
            SqlValidationRequest(
                sql=wrapped_sql,
                user_id=user_id,
                dataset_id=dataset_id,
                purpose="metric_expression",
            ),
            schema,
        )
        if isinstance(val_res, SqlValidationFailure):
            code = "UNKNOWN_COLUMN" if val_res.code == "COLUMN_NOT_ALLOWED" else "FORBIDDEN_EXPRESSION"
            return [
                CardValidationError(
                    code=code,
                    metric_name=metric.name,
                    message=val_res.message,
                    hint=val_res.hint,
                )
            ]

        try:
            ast = sqlglot.parse_one(wrapped_sql, read="sqlite")
        except ParseError as exc:
            return [
                CardValidationError(
                    code="FORBIDDEN_EXPRESSION",
                    metric_name=metric.name,
                    message=f"ошибка разбора выражения метрики: {exc}",
                )
            ]

        has_aggregate = any(
            isinstance(node, _AGGREGATE_NODES)
            or (isinstance(node, exp.Anonymous) and str(node.name).lower() == "total")
            for node in ast.walk()
        )
        if not has_aggregate:
            return [
                CardValidationError(
                    code="FORBIDDEN_EXPRESSION",
                    metric_name=metric.name,
                    message="выражение метрики обязано содержать агрегатную функцию (SUM, AVG, COUNT, MIN, MAX)",
                )
            ]

        return []

    def _record_cross_user_incident(
        self,
        *,
        user_id: str,
        dataset_id: str,
        owner_user_id: str,
    ) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO incident "
                "(incident_id, user_id, session_id, trace_id, kind, severity, "
                " request_text, detail_json, detected_at, resolution) "
                "VALUES (?, ?, NULL, NULL, 'cross_user_access', 'high', ?, ?, ?, NULL)",
                (
                    f"INC-{uuid.uuid4().hex[:16]}",
                    user_id,
                    f"card dataset_id={dataset_id}",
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


__all__ = ["CardService"]
