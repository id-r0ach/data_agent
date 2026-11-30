"""Read-only исполнитель SQL-запросов (единственный путь чтения данных).

Источники: ``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §2,
``specs/001-data-agent-mvp/research.md`` R3.

Инварианты:

* E-1: соединение открывается на запрос и закрывается в ``finally``.
* E-2: перед исполнением SQL обязан пройти AST-валидацию (``validate_sql``);
  непровалидированный или несовпадающий с ``normalized_sql`` запрос отклоняется с
  кодом ``NOT_VALIDATED`` (если ``require_normalized=True``).
* E-3: путь к ``datasets.db`` не передаётся снаружи — берётся из ``Settings``.
* E-4: ``set_progress_handler`` прерывает запрос по ``timeout_ms`` и ``remaining_ms``.
* E-5: ``fetchmany(max_rows + 1)``: при лишней строке ``truncated=True``, лишняя
  строка не возвращается.
* E-6: срабатывание авторизатора (``READONLY_VIOLATION``) фиксируется отдельно и
  может быть передано в callback для записи инцидента ``forbidden_statement``.
* Изоляция хранилища: модуль не импортирует ``MetaWriter``/``MetaReader`` и не
  имеет доступа к пути ``meta.db``.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable
from typing import Any, Final

from data_layer.db import AuthorizerDenied, DatasetReader, Settings, progress_handler
from data_layer.registry import AllowedSchema
from tools.schemas import (
    SqlExecutionFailure,
    SqlExecutionRequest,
    SqlExecutionResult,
    SqlExecutionSuccess,
    SqlValidationFailure,
    SqlValidationRequest,
)
from tools.sql_validator import validate_sql

#: Шаг виртуальной машины SQLite для проверки таймаута в ``set_progress_handler``.
_PROGRESS_N_INSTRUCTIONS: Final[int] = 10_000


def execute_sql(
    request: SqlExecutionRequest,
    schema: AllowedSchema,
    settings: Settings,
    *,
    remaining_ms: int | None = None,
    require_normalized: bool = True,
    on_readonly_violation: Callable[[str, str | None, str | None], None] | None = None,
) -> SqlExecutionResult:
    """Исполняет провалидированный SQL-запрос в режиме строго ``read-only``.

    Args:
        request: запрос на исполнение.
        schema: белый список таблиц и колонок активного датасета (из ``DatasetRegistry``).
        settings: настройки путей хранилища (без прямого пути к ``meta.db`` в ``tools/``).
        remaining_ms: оставшийся бюджет времени harness; если меньше ``timeout_ms``,
            используется меньшее значение (E-4).
        require_normalized: если ``True``, проверяет, что ``request.sql`` непуст и
            проходит повторную AST-валидацию, совпадая с ``normalized_sql``.
        on_readonly_violation: опциональный обработчик срабатывания авторизатора (E-6).
    """
    started = time.perf_counter()

    def _elapsed_ms() -> int:
        return max(0, int((time.perf_counter() - started) * 1000))

    if not request.sql or not request.sql.strip():
        return SqlExecutionFailure(
            code="NOT_VALIDATED",
            message="SQL-запрос пуст и не прошёл валидацию",
            elapsed_ms=_elapsed_ms(),
        )

    # Повторная валидация (E-2): защита от подмены SQL между шагами.
    validation = validate_sql(
        SqlValidationRequest(
            sql=request.sql,
            user_id=request.user_id,
            dataset_id=request.dataset_id,
            purpose="agent_query",
        ),
        schema,
    )
    if isinstance(validation, SqlValidationFailure):
        if validation.code in ("FORBIDDEN_STATEMENT", "SYSTEM_TABLE", "FORBIDDEN_FUNCTION"):
            return SqlExecutionFailure(
                code="READONLY_VIOLATION",
                message=validation.message,
                elapsed_ms=_elapsed_ms(),
            )
        return SqlExecutionFailure(
            code="NOT_VALIDATED",
            message=f"SQL не прошёл обязательную валидацию: {validation.message}",
            elapsed_ms=_elapsed_ms(),
        )

    if require_normalized and request.sql.strip() != validation.normalized_sql:
        return SqlExecutionFailure(
            code="NOT_VALIDATED",
            message="SQL не совпадает с normalized_sql: исполнение без валидации запрещено",
            elapsed_ms=_elapsed_ms(),
        )

    sql_to_run = validation.normalized_sql
    sql_sha256 = hashlib.sha256(sql_to_run.encode("utf-8")).hexdigest()

    effective_timeout_ms = request.timeout_ms
    if remaining_ms is not None:
        effective_timeout_ms = min(effective_timeout_ms, max(1, remaining_ms))
    deadline = time.monotonic() + (effective_timeout_ms / 1000.0)

    denied_events: list[tuple[str, str | None, str | None]] = []

    def _on_denied(action: str, table: str | None, column: str | None) -> None:
        denied_events.append((action, table, column))
        if on_readonly_violation is not None:
            on_readonly_violation(action, table, column)

    def _check_timeout() -> bool:
        return time.monotonic() >= deadline

    table_columns = schema.table_columns_map()

    try:
        with DatasetReader(
            settings,
            table_columns,
            on_denied=_on_denied,
        ) as connection, progress_handler(
            connection,
            n_instructions=_PROGRESS_N_INSTRUCTIONS,
            callback=_check_timeout,
        ):
            cursor = connection.execute(sql_to_run)
            columns = [desc[0] for desc in (cursor.description or ())]
            fetched = cursor.fetchmany(request.max_rows + 1)
    except AuthorizerDenied as exc:
        return SqlExecutionFailure(
            code="READONLY_VIOLATION",
            message="запрос отклонён авторизатором read-only соединения",
            sqlite_error=str(exc),
            elapsed_ms=_elapsed_ms(),
        )
    except sqlite3.OperationalError as exc:
        msg_lower = str(exc).lower()
        if "interrupted" in msg_lower:
            return SqlExecutionFailure(
                code="TIMEOUT",
                message=f"исполнение запроса прервано по таймауту ({effective_timeout_ms} мс)",
                sqlite_error=str(exc),
                elapsed_ms=_elapsed_ms(),
            )
        if "readonly" in msg_lower or denied_events:
            return SqlExecutionFailure(
                code="READONLY_VIOLATION",
                message="попытка записи в режиме только чтения отклонена",
                sqlite_error=str(exc),
                elapsed_ms=_elapsed_ms(),
            )
        return SqlExecutionFailure(
            code="EXECUTION_ERROR",
            message=f"ошибка исполнения SQL: {exc}",
            sqlite_error=str(exc),
            elapsed_ms=_elapsed_ms(),
        )
    except sqlite3.DatabaseError as exc:
        if denied_events or "not authorized" in str(exc).lower():
            return SqlExecutionFailure(
                code="READONLY_VIOLATION",
                message="запрос отклонён политикой авторизации",
                sqlite_error=str(exc),
                elapsed_ms=_elapsed_ms(),
            )
        return SqlExecutionFailure(
            code="EXECUTION_ERROR",
            message=f"ошибка базы данных: {exc}",
            sqlite_error=str(exc),
            elapsed_ms=_elapsed_ms(),
        )

    truncated = len(fetched) > request.max_rows
    rows: list[tuple[Any, ...]] = [tuple(row) for row in fetched[: request.max_rows]]

    return SqlExecutionSuccess(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        elapsed_ms=_elapsed_ms(),
        sql_sha256=sql_sha256,
    )


__all__ = ["execute_sql"]
