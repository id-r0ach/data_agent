"""Импорт ``.xlsx``: разбор, профилирование и двухфазная запись с компенсацией.

Источники: ``contracts/data-layer-contracts.md`` §1, ``data-model.md`` §2, §4, §6 и
``research.md`` R4 (атомарность), R5 (чтение ``.xlsx``).

Четыре фазы импорта (R4):

1. **Разбор и валидация в памяти.** ``openpyxl.load_workbook(..., data_only=True)``,
   разворачивание объединённых ячеек в строке заголовков, отбрасывание пустых строк и
   хвостовых пустых столбцов, проверка лимитов (≤ 20 столбцов, ≤ 1 000 строк, ≤ 20 МБ)
   **до** первой записи. Отчёт об ошибках собирается по всем листам за один проход.
2. **Резервирование ``dataset_id``.** Идентификатор либо задан явно (фикстуры, тесты),
   либо сгенерирован. В ``meta.db`` создаётся строка ``dataset`` со статусом ``importing``
   — она же метка для sweeper'а, если процесс упадёт между фазами.
3. **Запись ``datasets.db``.** Одна транзакция: физические таблицы ``ds_<id>_t<idx>``
   (``_rid INTEGER PRIMARY KEY``, ``c_1``…``c_N``) и строки ``_import_manifest``.
4. **Запись ``meta.db``.** Одна транзакция: ``dataset.status='ready'``, таблицы, колонки,
   дефекты качества и стартовая карточка данных.

Компенсация: сбой фазы 4 удаляет созданные физические таблицы и переводит датасет в
``failed``. Если не удалась и компенсация — статус остаётся ``importing``, пишется инцидент,
а сироту уберёт ``data_layer.db.sweep_importing`` на старте приложения.

Zero hardcode (CG-5): модуль не содержит ветвлений по имени датасета, имени колонки или
имени файла. Все решения принимаются по фактическим значениям и заголовкам.
"""

from __future__ import annotations

import hashlib
import io
import json
import random
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from data_layer.db import (
    DatasetWriter,
    MetaWriter,
    Settings,
    StorageError,
)
from data_layer.profiler import (
    MAX_TEXT_CELL_CHARS,
    canonical_text,
    default_role,
    is_missing,
    parse_date,
    parse_number,
    profile_table,
)
from data_layer.schemas import (
    ColumnProfile,
    ColumnRole,
    DatasetProfile,
    ImportFailure,
    ImportRequest,
    ImportResult,
)

# --- Лимиты файла и листа (data-model.md §8, FR-001, NFR-004) ---------------

#: Максимум столбцов на лист.
MAX_COLUMNS_PER_SHEET: Final[int] = 20

#: Максимум строк данных на лист.
MAX_ROWS_PER_SHEET: Final[int] = 1_000

#: Практический предел числа листов прототипа: превышение даёт предупреждение, не отказ.
MAX_SHEETS_PER_FILE: Final[int] = 20

#: Максимальный размер загружаемого файла.
MAX_FILE_BYTES: Final[int] = 20 * 1024 * 1024

#: Код инцидента при неудачной компенсации.
#:
#: Закрытый перечень ``incident.kind`` (data-model.md §3.5) не содержит вида для сбоя
#: уборки хранилища, поэтому используется ближайший по смыслу операционный код. Пометка
#: для T102: при синхронизации документов перечень следует дополнить отдельным видом.
COMPENSATION_INCIDENT_KIND: Final[str] = "data_defect_blocking"

#: Уровень важности инцидента компенсации.
COMPENSATION_INCIDENT_SEVERITY: Final[str] = "high"

#: Действие для сообщения о превышении лимита столбцов.
_COLUMN_LIMIT_ACTION: Final[str] = "разделите файл по листам или удалите лишние столбцы"

#: Действие для сообщения о превышении лимита строк.
_ROW_LIMIT_ACTION: Final[str] = "разделите выгрузку на несколько файлов по 1 000 строк"

#: Физическое имя таблицы датасета: проверяется перед любым динамическим SQL (R2).
_PHYSICAL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"ds_[A-Za-z0-9]{8,32}_t\d+")


# --- Внутренние ошибки -------------------------------------------------------


class ImportInternalError(StorageError):
    """Дефект вызова, а не отказ модели: повторный импорт с занятым ``dataset_id``."""


class ImportFailedError(RuntimeError):
    """Внутренний сигнал прерывания импорта с готовым типизированным отчётом."""

    def __init__(self, errors: list[ImportFailure], warnings: list[str]) -> None:
        self.errors = errors
        self.warnings = warnings
        super().__init__("; ".join(error.message for error in errors) or "импорт отклонён")


class CompensationFailedError(RuntimeError):
    """Компенсация фазы 4 не удалась: физические таблицы остались в ``datasets.db``."""


# --- Представление листа в памяти -------------------------------------------


@dataclass(frozen=True)
class SheetData:
    """Разобранный лист: заголовки и строки данных, уже очищенные от пустых строк."""

    sheet_index: int
    logical_name: str
    headers: list[str]
    rows: list[list[Any]]
    dropped_rows: int = 0
    merged_header_cells: int = 0


@dataclass
class ParsedWorkbook:
    """Результат разбора файла: пригодные листы и накопленные ошибки."""

    sheets: list[SheetData] = field(default_factory=list)
    errors: list[ImportFailure] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --- Генерация dataset_id ----------------------------------------------------


_ULID_ALPHABET: Final[str] = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_dataset_id() -> str:
    """Генерирует ULID-подобный ``dataset_id`` (26 символов Crockford base32).

    Формат совпадает с ``^[A-Za-z0-9]{8,32}$`` (data-model.md §2) и монотонен по времени:
    первые 10 символов — метка времени, что упрощает сортировку списка датасетов.
    """
    timestamp_ms = int(time.time() * 1000)
    time_part = ""
    value = timestamp_ms
    for _ in range(10):
        time_part = _ULID_ALPHABET[value & 0x1F] + time_part
        value >>= 5
    random_part = "".join(random.SystemRandom().choice(_ULID_ALPHABET) for _ in range(16))
    return time_part + random_part


# --- Разбор файла ------------------------------------------------------------


def _expand_merged_headers(
    worksheet: Worksheet, header_row: int, n_cols: int
) -> tuple[list[str], int]:
    """Разворачивает объединённые ячейки строки заголовков (R5, NFR-014).

    Значение верхней левой ячейки диапазона копируется во все ячейки строки заголовков,
    которые диапазон накрывает. Пустой заголовок получает отображаемое имя «Столбец N»
    (data-model.md §2).
    """
    values: list[Any] = [None] * n_cols
    for column in range(1, n_cols + 1):
        values[column - 1] = worksheet.cell(row=header_row, column=column).value

    expanded = 0
    for merged_range in worksheet.merged_cells.ranges:
        if not (merged_range.min_row <= header_row <= merged_range.max_row):
            continue
        source = worksheet.cell(row=merged_range.min_row, column=merged_range.min_col).value
        for column in range(merged_range.min_col, merged_range.max_col + 1):
            if column > n_cols:
                break
            values[column - 1] = source
            expanded += 1

    headers: list[str] = []
    for index, value in enumerate(values, start=1):
        if is_missing(value):
            headers.append(f"Столбец {index}")
        else:
            headers.append(canonical_text(value))
    return headers, expanded


def _iter_sheet_rows(worksheet: Worksheet) -> list[list[Any]]:
    """Возвращает все строки листа как списки значений (по фактической ширине листа)."""
    n_cols = max(worksheet.max_column or 0, 0)
    rows: list[list[Any]] = []
    for row in worksheet.iter_rows(
        min_row=1, max_row=worksheet.max_row or 0, min_col=1, max_col=n_cols, values_only=True
    ):
        rows.append(list(row))
    return rows


def _formula_cells(worksheet: Worksheet) -> set[tuple[int, int]]:
    """Координаты ячеек с формулами: нужно для выявления невычисленных значений (R5)."""
    found: set[tuple[int, int]] = set()
    for row in worksheet.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                found.add((cell.row, cell.column))
    return found


def _drop_empty_rows(rows: Sequence[Sequence[Any]]) -> tuple[list[list[Any]], int]:
    """Убирает полностью пустые строки, сохраняя порядок остальных (R5)."""
    kept = [list(row) for row in rows if any(not is_missing(value) for value in row)]
    return kept, len(rows) - len(kept)


def _drop_trailing_empty_columns(
    headers: Sequence[str], rows: Sequence[Sequence[Any]]
) -> tuple[list[str], list[list[Any]], int]:
    """Убирает пустые столбцы на правом краю листа.

    Пустые столбцы внутри данных сохраняются: их отсутствие запрещено (data-model.md §4,
    П1) — они профилируются как ``empty``. Отбрасывается только «хвост» от форматирования
    Excel, иначе он ложно нарушал бы лимит столбцов (R5).
    """
    last_used = 0
    for index in range(len(headers)):
        column_values = [row[index] if index < len(row) else None for row in rows]
        has_value = any(not is_missing(value) for value in column_values)
        if has_value or not headers[index].startswith("Столбец "):
            last_used = index + 1
    if last_used >= len(headers):
        return list(headers), [list(row) for row in rows], 0
    dropped = len(headers) - last_used
    trimmed_rows = [list(row[:last_used]) for row in rows]
    return list(headers[:last_used]), trimmed_rows, dropped


def _parse_sheet(
    worksheet: Worksheet,
    formulas: Worksheet | None,
    *,
    sheet_index: int,
) -> SheetData | ImportFailure:
    """Разбирает один лист: заголовки, строки, применение лимитов.

    Возвращает либо данные листа, либо типизированную ошибку уровня листа. Ошибки уровня
    файла здесь не возникают: они проверяются до разбора.
    """
    sheet_name = worksheet.title
    raw_rows = _iter_sheet_rows(worksheet)
    if not raw_rows or not any(any(not is_missing(v) for v in row) for row in raw_rows):
        return ImportFailure(
            code="EMPTY_SHEET",
            message=f"лист {sheet_name!r} не содержит данных",
            sheet=sheet_name,
            action="удалите пустой лист или заполните его",
        )

    header_row = next(
        index
        for index, row in enumerate(raw_rows, start=1)
        if any(not is_missing(value) for value in row)
    )
    data_rows = raw_rows[header_row:]
    n_cols = max((len(row) for row in raw_rows), default=0)

    headers, merged = _expand_merged_headers(worksheet, header_row, n_cols)
    data_rows, dropped = _drop_empty_rows(data_rows)
    headers, data_rows, _ = _drop_trailing_empty_columns(headers, data_rows)

    if not headers:
        return ImportFailure(
            code="UNREADABLE_HEADER",
            message=f"на листе {sheet_name!r} не удалось восстановить строку заголовков",
            sheet=sheet_name,
            row_number=header_row,
            action="проверьте, что первая заполненная строка содержит названия колонок",
        )

    if len(headers) > MAX_COLUMNS_PER_SHEET:
        return ImportFailure(
            code="COLUMN_LIMIT_EXCEEDED",
            message=(
                f"на листе {sheet_name!r} {len(headers)} столбцов, "
                f"допустимо не более {MAX_COLUMNS_PER_SHEET}"
            ),
            sheet=sheet_name,
            actual=str(len(headers)),
            limit=str(MAX_COLUMNS_PER_SHEET),
            action=_COLUMN_LIMIT_ACTION,
        )

    if len(data_rows) > MAX_ROWS_PER_SHEET:
        return ImportFailure(
            code="ROW_LIMIT_EXCEEDED",
            message=(
                f"на листе {sheet_name!r} {len(data_rows)} строк данных, "
                f"допустимо не более {MAX_ROWS_PER_SHEET}"
            ),
            sheet=sheet_name,
            actual=str(len(data_rows)),
            limit=str(MAX_ROWS_PER_SHEET),
            action=_ROW_LIMIT_ACTION,
        )

    if formulas is not None:
        uncalculated = _first_uncalculated_formula(formulas, header_row, data_rows)
        if uncalculated is not None:
            row_number, col_index = uncalculated
            return ImportFailure(
                code="UNSUPPORTED_CELL_VALUE",
                message=(
                    f"на листе {sheet_name!r} в строке {row_number} есть формула без "
                    "вычисленного значения: файл сохранён без пересчёта"
                ),
                sheet=sheet_name,
                row_number=row_number,
                column_name=headers[col_index - 1] if col_index <= len(headers) else None,
                action="откройте файл в Excel, пересчитайте формулы и сохраните заново",
            )

    return SheetData(
        sheet_index=sheet_index,
        logical_name=sheet_name,
        headers=headers,
        rows=data_rows,
        dropped_rows=dropped,
        merged_header_cells=merged,
    )


def _first_uncalculated_formula(
    formulas: Worksheet, header_row: int, data_rows: Sequence[Sequence[Any]]
) -> tuple[int, int] | None:
    """Ищет формулу, значение которой не вычислено (``data_only=True`` дал пусто).

    Иначе невычисленная формула стала бы «тихим нулем»/пустой ячейкой и исказила суммы
    (CG-4, R5).
    """
    n_data_rows = len(data_rows)
    for row_number, col_index in sorted(_formula_cells(formulas)):
        if row_number <= header_row:
            continue
        if row_number - header_row > n_data_rows:
            continue
        return (row_number, col_index)
    return None


def parse_workbook(file_bytes: bytes) -> ParsedWorkbook:
    """Разбирает ``.xlsx`` целиком в памяти, не выполняя ни одной записи (I-1)."""
    if len(file_bytes) > MAX_FILE_BYTES:
        return ParsedWorkbook(
            errors=[
                ImportFailure(
                    code="FILE_TOO_LARGE",
                    message=(
                        f"размер файла {len(file_bytes)} байт превышает предел "
                        f"{MAX_FILE_BYTES} байт"
                    ),
                    actual=str(len(file_bytes)),
                    limit=str(MAX_FILE_BYTES),
                    action="выгрузите данные меньшими частями",
                )
            ]
        )

    try:
        values_book = load_workbook(io.BytesIO(file_bytes), data_only=True)
    except (InvalidFileException, OSError, ValueError, KeyError, TypeError) as exc:
        return ParsedWorkbook(
            errors=[
                ImportFailure(
                    code="FILE_UNREADABLE",
                    message=f"файл не удалось прочитать как .xlsx: {type(exc).__name__}",
                    action=(
                        "убедитесь, что это файл .xlsx без пароля; "
                        "файлы .xls сохраните в формате .xlsx"
                    ),
                )
            ]
        )

    try:
        formulas_book = load_workbook(io.BytesIO(file_bytes), data_only=False)
    except (InvalidFileException, OSError, ValueError, KeyError, TypeError):
        formulas_book = None

    parsed = ParsedWorkbook()
    try:
        names = list(values_book.sheetnames)
        if len(names) > MAX_SHEETS_PER_FILE:
            parsed.warnings.append(
                f"в файле {len(names)} листов: обработаны все, но прототип рассчитан "
                f"на {MAX_SHEETS_PER_FILE}"
            )

        for sheet_index, name in enumerate(names, start=1):
            worksheet = values_book[name]
            formulas = None if formulas_book is None else formulas_book[name]
            outcome = _parse_sheet(worksheet, formulas, sheet_index=sheet_index)
            if isinstance(outcome, ImportFailure):
                parsed.errors.append(outcome)
            else:
                parsed.sheets.append(outcome)
                if outcome.dropped_rows:
                    parsed.warnings.append(
                        f"на листе {outcome.logical_name!r} отброшено пустых строк: "
                        f"{outcome.dropped_rows}"
                    )
    finally:
        values_book.close()
        if formulas_book is not None:
            formulas_book.close()

    if not parsed.sheets and not parsed.errors:
        parsed.errors.append(
            ImportFailure(
                code="NO_TABLES",
                message="в файле нет ни одного листа с данными",
                action="добавьте лист с таблицей и повторите загрузку",
            )
        )
    return parsed


# --- Типы хранения и привязка значений --------------------------------------


def _affinity(inferred_type: str, rows: Sequence[Sequence[Any]], col_index: int) -> str:
    """SQLite affinity колонки по ``inferred_type`` (data-model.md §4)."""
    if inferred_type == "number":
        for row in rows:
            value = row[col_index - 1] if col_index - 1 < len(row) else None
            number = parse_number(value)
            if number is None:
                continue
            if not float(number).is_integer():
                return "REAL"
        return "INTEGER"
    if inferred_type == "boolean":
        return "INTEGER"
    return "TEXT"


def _bind_value(value: Any, inferred_type: str) -> Any:
    """Преобразует значение ячейки к виду, пригодному для записи (data-model.md §4).

    Число с суффиксом единицы молча не превращается в число: если разбор не удался,
    значение сохраняется текстом (П4) — иначе потерялся бы признак смешанных единиц.
    """
    if is_missing(value):
        return None
    if inferred_type == "number":
        number = parse_number(value)
        if number is None:
            return canonical_text(value)[:MAX_TEXT_CELL_CHARS]
        return int(number) if float(number).is_integer() else float(number)
    if inferred_type == "date":
        iso = parse_date(value)
        return iso if iso is not None else canonical_text(value)[:MAX_TEXT_CELL_CHARS]
    if inferred_type == "boolean":
        if isinstance(value, bool):
            return 1 if value else 0
        return 1 if canonical_text(value).lower() in {"1", "true", "да", "yes"} else 0
    if inferred_type == "empty":
        return None
    return canonical_text(value)[:MAX_TEXT_CELL_CHARS]


# --- Импортёр ----------------------------------------------------------------


@dataclass(frozen=True)
class PreparedTable:
    """Лист, полностью подготовленный к записи: данные, имена и результат профилирования."""

    sheet: SheetData
    table_id: str
    physical_name: str
    analysis: Any  # TableAnalysis — импорт ослаблен, чтобы не тянуть профиль в аннотацию

    @property
    def profile(self) -> Any:
        """Профиль таблицы (``TableProfile``)."""
        return self.analysis.profile

    @property
    def issues(self) -> tuple[Any, ...]:
        """Дефекты качества таблицы (``tuple[QualityIssue, ...]``)."""
        return self.analysis.issues


class Importer:
    """Импорт одного файла в хранилище.

    Класс не хранит состояния между вызовами: каждый ``run`` независим, что упрощает
    прогон фикстур и тестов (I-7: повторная загрузка создаёт новый ``dataset_id``).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._now = now or (lambda: datetime.now(UTC))

    # --- публичный вход ----------------------------------------------------

    def run(self, request: ImportRequest) -> ImportResult:
        """Выполняет импорт: при любой ошибке не оставляет следов (FR-004)."""
        parsed = parse_workbook(request.file_bytes)
        if parsed.errors:
            return ImportResult(ok=False, errors=parsed.errors, warnings=parsed.warnings)

        dataset_id = request.dataset_id or new_dataset_id()
        display_name = request.display_name or Path(request.source_filename).stem
        source_sha256 = hashlib.sha256(request.file_bytes).hexdigest()

        prepared: list[PreparedTable] = []
        for sheet in parsed.sheets:
            table_id = f"{dataset_id}-t{sheet.sheet_index}"
            physical_name = f"ds_{dataset_id}_t{sheet.sheet_index}"
            analysis = profile_table(
                dataset_id=dataset_id,
                table_id=table_id,
                physical_name=physical_name,
                logical_name=sheet.logical_name,
                sheet_index=sheet.sheet_index,
                headers=sheet.headers,
                rows=sheet.rows,
            )
            parsed.warnings.extend(
                f"{sheet.logical_name}: {issue.message}" for issue in analysis.issues
            )
            prepared.append(
                PreparedTable(
                    sheet=sheet,
                    table_id=table_id,
                    physical_name=physical_name,
                    analysis=analysis,
                )
            )

        profile = self._build_profile(
            request=request,
            dataset_id=dataset_id,
            display_name=display_name,
            prepared=prepared,
        )

        created_physical_names = [item.physical_name for item in prepared]
        self._create_importing(
            user_id=request.user_id,
            dataset_id=dataset_id,
            display_name=display_name,
            source_filename=request.source_filename,
            source_sha256=source_sha256,
        )
        try:
            self._write_datasets(dataset_id, prepared)
        except Exception as exc:
            self._safe_mark_failed(dataset_id, [self._internal_failure(exc)])
            return ImportResult(
                ok=False,
                errors=[self._internal_failure(exc)],
                warnings=parsed.warnings,
            )

        try:
            self._write_meta(
                request=request,
                dataset_id=dataset_id,
                display_name=display_name,
                source_sha256=source_sha256,
                profile=profile,
                prepared=prepared,
            )
        except Exception as exc:
            compensated = self._compensate(
                user_id=request.user_id,
                dataset_id=dataset_id,
                physical_names=created_physical_names,
                failure=self._internal_failure(exc),
            )
            return ImportResult(
                ok=False,
                errors=[self._internal_failure(exc)],
                warnings=parsed.warnings + ([] if compensated else ["компенсация не удалась"]),
            )

        return ImportResult(
            ok=True,
            dataset_id=dataset_id,
            profile=profile,
            warnings=parsed.warnings,
        )

    # --- построение профиля ------------------------------------------------

    def _build_profile(
        self,
        *,
        request: ImportRequest,
        dataset_id: str,
        display_name: str,
        prepared: Sequence[PreparedTable],
    ) -> DatasetProfile:
        """Собирает ``DatasetProfile`` из профилей листов (детерминированный порядок)."""
        return DatasetProfile(
            dataset_id=dataset_id,
            user_id=request.user_id,
            display_name=display_name,
            source_filename=request.source_filename,
            imported_at=self._now(),
            n_rows_total=sum(item.profile.n_rows for item in prepared),
            tables=[item.profile for item in prepared],
            issues=[issue for item in prepared for issue in item.issues],
        )

    # --- фазы записи -------------------------------------------------------

    def _ensure_user(self, connection: sqlite3.Connection, user_id: str) -> None:
        """Гарантирует наличие пользователя: ``dataset.user_id`` — внешний ключ."""
        connection.execute(
            "INSERT OR IGNORE INTO app_user (user_id, display_name, created_at) "
            "VALUES (?, ?, ?)",
            (user_id, user_id, self._now().isoformat()),
        )

    def _create_importing(
        self,
        *,
        user_id: str,
        dataset_id: str,
        display_name: str,
        source_filename: str,
        source_sha256: str,
    ) -> None:
        """Фаза 2: помечает датасет как ``importing`` (метка для sweeper'а, R4)."""
        with MetaWriter(self._settings) as meta:
            self._ensure_user(meta, user_id)
            existing = meta.execute(
                "SELECT status FROM dataset WHERE dataset_id = ?", (dataset_id,)
            ).fetchone()
            if existing is not None:
                raise ImportInternalError(
                    f"датасет {dataset_id!r} уже существует: "
                    "явный dataset_id задаётся только для новой загрузки"
                )
            meta.execute(
                "INSERT INTO dataset (dataset_id, user_id, display_name, source_filename, "
                "source_sha256, imported_at, status, n_tables, n_rows_total) "
                "VALUES (?, ?, ?, ?, ?, ?, 'importing', 0, 0)",
                (
                    dataset_id,
                    user_id,
                    display_name,
                    source_filename,
                    source_sha256,
                    self._now().isoformat(),
                ),
            )

    def _write_datasets(self, dataset_id: str, prepared: Sequence[PreparedTable]) -> None:
        """Фаза 3: одна транзакция в ``datasets.db`` — таблицы и манифест."""
        with DatasetWriter(self._settings) as datasets:
            for item in prepared:
                sheet = item.sheet
                profile = item.profile
                columns_sql = ", ".join(
                    f'"c_{column.col_index}" '
                    f"{_affinity(column.inferred_type, sheet.rows, column.col_index)}"
                    for column in profile.columns
                )
                definition = '"_rid" INTEGER PRIMARY KEY'
                if columns_sql:
                    definition = f"{definition}, {columns_sql}"
                datasets.execute(f'CREATE TABLE "{profile.physical_name}" ({definition})')

                if profile.columns and sheet.rows:
                    column_names = [f'"c_{column.col_index}"' for column in profile.columns]
                    placeholders = ", ".join("?" for _ in column_names)
                    sql = (
                        f'INSERT INTO "{profile.physical_name}" '
                        f'("_rid", {", ".join(column_names)}) VALUES (?, {placeholders})'
                    )
                    payload = [
                        (
                            row_index,
                            *[
                                _bind_value(
                                    row[column.col_index - 1]
                                    if column.col_index - 1 < len(row)
                                    else None,
                                    column.inferred_type,
                                )
                                for column in profile.columns
                            ],
                        )
                        for row_index, row in enumerate(sheet.rows, start=1)
                    ]
                    datasets.executemany(sql, payload)

                datasets.execute(
                    "INSERT INTO _import_manifest "
                    "(physical_table, dataset_id, table_idx, n_rows, imported_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        profile.physical_name,
                        dataset_id,
                        profile.sheet_index,
                        profile.n_rows,
                        self._now().isoformat(),
                    ),
                )

    def _write_meta(
        self,
        *,
        request: ImportRequest,
        dataset_id: str,
        display_name: str,
        source_sha256: str,
        profile: DatasetProfile,
        prepared: Sequence[PreparedTable],
    ) -> None:
        """Фаза 4: одна транзакция в ``meta.db`` — статус, таблицы, колонки, дефекты, карточка."""
        with MetaWriter(self._settings) as meta:
            cursor = meta.execute(
                "UPDATE dataset SET status = 'ready', n_tables = ?, n_rows_total = ?, "
                "display_name = ?, source_sha256 = ?, imported_at = ?, error_json = NULL "
                "WHERE dataset_id = ? AND user_id = ?",
                (
                    len(profile.tables),
                    profile.n_rows_total,
                    display_name,
                    source_sha256,
                    profile.imported_at.isoformat(),
                    dataset_id,
                    request.user_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ImportInternalError(
                    f"датасет {dataset_id!r} не найден для пользователя {request.user_id!r}"
                )

            for table in profile.tables:
                meta.execute(
                    "INSERT INTO dataset_table (table_id, dataset_id, sheet_index, logical_name, "
                    "physical_name, n_rows, n_cols, is_usable, unusable_reason) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        table.table_id,
                        dataset_id,
                        table.sheet_index,
                        table.logical_name,
                        table.physical_name,
                        table.n_rows,
                        table.n_cols,
                        1 if table.is_usable else 0,
                        table.unusable_reason,
                    ),
                )
                for column in table.columns:
                    meta.execute(
                        "INSERT INTO dataset_column (column_id, table_id, col_index, "
                        "physical_name, header_original, inferred_type, type_confidence, "
                        "n_missing, pct_missing, n_distinct, unit_detected, sample_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            column.column_id,
                            table.table_id,
                            column.col_index,
                            column.physical_name,
                            column.header_original,
                            column.inferred_type,
                            column.type_confidence,
                            column.n_missing,
                            column.pct_missing,
                            column.n_distinct,
                            column.unit_detected,
                            json.dumps(column.samples, ensure_ascii=False),
                        ),
                    )

            for issue in profile.issues:
                meta.execute(
                    "INSERT INTO dataset_quality_issue (issue_id, dataset_id, table_id, "
                    "column_id, severity, code, blocks_metric, message, detail_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        issue.issue_id,
                        dataset_id,
                        issue.table_id,
                        issue.column_id,
                        issue.severity,
                        issue.code.value,
                        1 if issue.blocks_metric else 0,
                        issue.message,
                        json.dumps(issue.detail, ensure_ascii=False),
                    ),
                )

            self._write_start_card(meta, request.user_id, profile)

    def _write_start_card(
        self, meta: sqlite3.Connection, user_id: str, profile: DatasetProfile
    ) -> None:
        """Стартовая карточка: роли по типу, единицы числовых колонок (I-5, T032)."""
        card_id = f"{profile.dataset_id}-card"
        meta.execute(
            "INSERT INTO data_card (card_id, dataset_id, user_id, version, updated_at, notes) "
            "VALUES (?, ?, ?, 1, ?, ?)",
            (
                card_id,
                profile.dataset_id,
                user_id,
                self._now().isoformat(),
                "карточка создана автоматически при импорте",
            ),
        )
        for table in profile.tables:
            meta.execute(
                "INSERT INTO card_table (card_table_id, card_id, table_id, business_name, "
                "description) VALUES (?, ?, ?, ?, ?)",
                (
                    f"{card_id}-{table.table_id}",
                    card_id,
                    table.table_id,
                    table.logical_name,
                    None,
                ),
            )
            for column in table.columns:
                role = _default_role_for(column)
                meta.execute(
                    "INSERT INTO card_column (card_column_id, card_id, column_id, "
                    "business_name, description, unit, role, is_time_field) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"{card_id}-{column.column_id}",
                        card_id,
                        column.column_id,
                        column.header_original,
                        None,
                        column.unit_detected,
                        role,
                        1 if role == "date" else 0,
                    ),
                )

    # --- компенсация -------------------------------------------------------

    def _compensate(
        self,
        *,
        user_id: str,
        dataset_id: str,
        physical_names: Sequence[str],
        failure: ImportFailure,
    ) -> bool:
        """Удаляет физические таблицы и помечает датасет ``failed`` (R4).

        При неудаче оставляет статус ``importing`` и пишет инцидент: сироту уберёт
        ``sweep_importing`` при следующем старте.
        """
        try:
            with DatasetWriter(self._settings) as datasets:
                for physical_name in physical_names:
                    if not _is_safe_physical_name(physical_name):
                        continue
                    datasets.execute(f'DROP TABLE IF EXISTS "{physical_name}"')
                    datasets.execute(
                        "DELETE FROM _import_manifest WHERE physical_table = ?",
                        (physical_name,),
                    )
        except Exception:
            self._safe_record_incident(user_id, dataset_id, failure)
            return False

        try:
            with MetaWriter(self._settings) as meta:
                meta.execute(
                    "UPDATE dataset SET status = 'failed', n_tables = 0, n_rows_total = 0, "
                    "error_json = ? WHERE dataset_id = ?",
                    (
                        json.dumps(
                            [failure.model_dump(mode="json")], ensure_ascii=False
                        ),
                        dataset_id,
                    ),
                )
        except Exception:
            self._safe_record_incident(user_id, dataset_id, failure)
            return False
        return True

    def _safe_mark_failed(self, dataset_id: str, errors: list[ImportFailure]) -> None:
        """Помечает датасет ``failed``, не поднимая исключение наружу."""
        try:
            with MetaWriter(self._settings) as meta:
                meta.execute(
                    "UPDATE dataset SET status = 'failed', n_tables = 0, n_rows_total = 0, "
                    "error_json = ? WHERE dataset_id = ?",
                    (json.dumps([item.model_dump(mode="json") for item in errors],
                                ensure_ascii=False), dataset_id),
                )
        except Exception:
            return

    def _safe_record_incident(
        self, user_id: str, dataset_id: str, failure: ImportFailure
    ) -> None:
        """Best-effort инцидент: сбой записи не должен скрывать исходную ошибку."""
        try:
            with MetaWriter(self._settings) as meta:
                meta.execute(
                    "INSERT INTO incident (incident_id, user_id, session_id, trace_id, kind, "
                    "severity, request_text, detail_json, detected_at) "
                    "VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?)",
                    (
                        f"INC-{dataset_id}-compensation",
                        user_id,
                        COMPENSATION_INCIDENT_KIND,
                        COMPENSATION_INCIDENT_SEVERITY,
                        f"импорт датасета {dataset_id}",
                        json.dumps(
                            {
                                "stage": "rollback",
                                "dataset_id": dataset_id,
                                "error": failure.model_dump(mode="json"),
                            },
                            ensure_ascii=False,
                        ),
                        self._now().isoformat(),
                    ),
                )
        except Exception:
            return

    @staticmethod
    def _internal_failure(exc: BaseException) -> ImportFailure:
        """Превращает внутренний сбой в типизированную ошибку без трассировки стека."""
        return ImportFailure(
            code="FILE_UNREADABLE",
            message=f"импорт прерван внутренней ошибкой хранилища: {type(exc).__name__}",
            action="повторите загрузку; если ошибка повторяется, проверьте свободное место",
        )


def _default_role_for(column: ColumnProfile) -> ColumnRole:
    """Предзаполненная роль колонки в карточке (I-5): та же политика, что в профиле."""
    is_unique = column.n_missing == 0 and (column.n_distinct or 0) > 0
    return default_role(column.inferred_type, is_unique=is_unique)


def _is_safe_physical_name(name: str) -> bool:
    """Проверяет, что имя действительно является физическим именем таблицы датасета."""
    return _PHYSICAL_NAME_RE.fullmatch(name) is not None


def import_file(
    settings: Settings, request: ImportRequest, *, now: Callable[[], datetime] | None = None
) -> ImportResult:
    """Функциональная обёртка над :class:`Importer` для вызывающих слоёв."""
    return Importer(settings, now=now).run(request)


def iter_created_tables(profile: Any) -> Iterable[str]:
    """Физические имена таблиц профиля — удобно для диагностики и уборки."""
    for table in profile.tables:
        yield table.physical_name


__all__ = [
    "COMPENSATION_INCIDENT_KIND",
    "COMPENSATION_INCIDENT_SEVERITY",
    "MAX_COLUMNS_PER_SHEET",
    "MAX_FILE_BYTES",
    "MAX_ROWS_PER_SHEET",
    "MAX_SHEETS_PER_FILE",
    "CompensationFailedError",
    "ImportFailedError",
    "ImportInternalError",
    "Importer",
    "ParsedWorkbook",
    "PreparedTable",
    "SheetData",
    "import_file",
    "iter_created_tables",
    "new_dataset_id",
    "parse_workbook",
]
