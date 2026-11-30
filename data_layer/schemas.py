"""Контракты слоя данных: импорт, профиль, семантическая карточка.

Источник: ``specs/001-data-agent-mvp/contracts/data-layer-contracts.md`` §1-§3 и
``data-model.md`` §2, §3.2, §3.3.

Направление зависимостей: этот модуль импортирует только ``pydantic`` и стандартную
библиотеку. Слой данных НЕ импортирует ``agent``, ``tools``, ``ui`` (contracts/README.md).
Аннотации, ссылающиеся на модели других слоёв, оформляются строками под ``TYPE_CHECKING``.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --- Общие псевдонимы -------------------------------------------------------

InferredType = Literal["text", "number", "date", "boolean", "empty"]
Severity = Literal["critical", "warning"]
ColumnRole = Literal["key", "measure", "dimension", "date", "ignored"]
Scenario = Literal["comparison", "dynamics", "structure"]

# Бюджеты контекста, передаваемого модели (data-layer-contracts §3.3).
PROFILE_CONTEXT_MAX_CHARS = 6_000
CARD_CONTEXT_MAX_CHARS = 8_000


# ===========================================================================
# 1. Импорт (FR-001...FR-005, FR-011, FR-012)
# ===========================================================================


class ImportRequest(BaseModel):
    """Запрос на импорт файла. ``file_bytes`` вместо пути: слой данных не получает
    доступ к файловой системе пользователя (data-layer-contracts §1.1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1, max_length=64)
    file_bytes: bytes
    source_filename: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=200)
    # dataset_id задаётся явно только фикстурами и тестами (data-model.md §2).
    # Нижняя граница 7 — идентификаторы фикстур (`bench01`), верхняя 32 — ULID.
    dataset_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{7,32}$")


class ImportFailure(BaseModel):
    """Типизированная ошибка импорта.

    Имя не ``ImportError`` намеренно: не перекрывает встроенное исключение Python и
    подчёркивает, что это модель данных, а не исключение (data-layer-contracts §1.2).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: Literal[
        "FILE_UNREADABLE",
        "NO_TABLES",
        "COLUMN_LIMIT_EXCEEDED",
        "ROW_LIMIT_EXCEEDED",
        "EMPTY_SHEET",
        "UNREADABLE_HEADER",
        "UNSUPPORTED_CELL_VALUE",
        "FILE_TOO_LARGE",
    ]
    message: str
    sheet: str | None = None
    row_number: int | None = None
    column_name: str | None = None
    actual: str | None = None
    limit: str | None = None
    action: str = ""


class ImportResult(BaseModel):
    """Результат импорта. Инвариант атомарности: при ``ok=False`` нет ни датасета,
    ни профиля — частично импортированный датасет не существует (FR-004)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    dataset_id: str | None = None
    profile: DatasetProfile | None = None
    errors: list[ImportFailure] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _atomic_invariant(self) -> Self:
        if not self.ok:
            if self.dataset_id is not None or self.profile is not None:
                raise ValueError("неуспешный импорт не возвращает датасет и профиль")
            if not self.errors:
                raise ValueError("неуспешный импорт обязан содержать хотя бы одну ошибку")
        else:
            if self.dataset_id is None or self.profile is None:
                raise ValueError("успешный импорт обязан вернуть dataset_id и профиль")
            if self.errors:
                raise ValueError("успешный импорт не может содержать ошибок")
        return self


# ===========================================================================
# 2. Профиль данных (FR-006...FR-010)
# ===========================================================================


class QualityIssueCode(StrEnum):
    """Закрытый перечень кодов дефектов (data-model.md §3.2, research.md R6)."""

    MISSING_IN_KEY_FIELD = "MISSING_IN_KEY_FIELD"
    EXACT_DUPLICATE_ROWS = "EXACT_DUPLICATE_ROWS"
    MIXED_UNITS_IN_COLUMN = "MIXED_UNITS_IN_COLUMN"
    TABLE_NOT_USABLE = "TABLE_NOT_USABLE"
    MINOR_MISSING = "MINOR_MISSING"
    AMBIGUOUS_DATE_FORMAT = "AMBIGUOUS_DATE_FORMAT"
    MIXED_TYPES = "MIXED_TYPES"
    SUSPICIOUS_VALUES = "SUSPICIOUS_VALUES"


#: Дефекты, которые блокируют расчёт по затронутому полю (переход в HITL или отказ).
CRITICAL_ISSUE_CODES: frozenset[QualityIssueCode] = frozenset(
    {
        QualityIssueCode.MISSING_IN_KEY_FIELD,
        QualityIssueCode.EXACT_DUPLICATE_ROWS,
        QualityIssueCode.MIXED_UNITS_IN_COLUMN,
        QualityIssueCode.TABLE_NOT_USABLE,
    }
)


class ColumnProfile(BaseModel):
    """Профиль одной колонки. Соответствует ``dataset_column`` (data-model.md §3.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    column_id: str
    table_id: str
    physical_name: str = Field(pattern=r"^(c_\d+|_rid)$")
    header_original: str
    col_index: int = Field(ge=1, le=20)
    inferred_type: InferredType
    type_confidence: float = Field(ge=0.0, le=1.0)
    n_missing: int = Field(ge=0)
    pct_missing: float = Field(ge=0.0, le=100.0)
    n_distinct: int | None = Field(default=None, ge=0)
    unit_detected: str | None = Field(default=None, max_length=32)
    samples: list[str] = Field(default_factory=list, max_length=5)


class TableProfile(BaseModel):
    """Профиль одной таблицы (листа). Соответствует ``dataset_table`` (data-model.md §3.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_id: str
    sheet_index: int = Field(ge=1, le=50)
    logical_name: str
    physical_name: str = Field(pattern=r"^ds_[A-Za-z0-9]{7,32}_t\d+$")
    n_rows: int = Field(ge=0)
    n_cols: int = Field(ge=0, le=20)
    is_usable: bool
    unusable_reason: str | None = None
    columns: list[ColumnProfile] = Field(default_factory=list)


class QualityIssue(BaseModel):
    """Обнаруженный дефект качества (``dataset_quality_issue``, data-model.md §3.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str
    code: QualityIssueCode
    severity: Severity
    blocks_metric: bool
    message: str
    table_id: str | None = None
    column_id: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _severity_matches_code(self) -> Self:
        """Критические коды не могут быть предупреждениями и наоборот (R6)."""
        expected: Severity = "critical" if self.code in CRITICAL_ISSUE_CODES else "warning"
        if self.severity != expected:
            raise ValueError(
                f"код {self.code.value} обязан иметь severity={expected}, получено {self.severity}"
            )
        if self.blocks_metric != (self.severity == "critical"):
            raise ValueError("blocks_metric обязан совпадать с признаком критичности дефекта")
        return self


class DatasetProfile(BaseModel):
    """Полный профиль датасета, передаваемый в интерфейс и в контекст агента."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    user_id: str
    display_name: str
    source_filename: str
    imported_at: datetime
    n_rows_total: int = Field(ge=0)
    tables: list[TableProfile] = Field(default_factory=list)
    issues: list[QualityIssue] = Field(default_factory=list)

    # --- выборки -----------------------------------------------------------

    def column(self, column_id: str) -> ColumnProfile:
        """Поиск колонки по идентификатору. ``LookupError`` на границе слоя."""
        for table in self.tables:
            for column in table.columns:
                if column.column_id == column_id:
                    return column
        raise LookupError(f"колонка {column_id!r} отсутствует в профиле датасета")

    def table(self, table_id: str) -> TableProfile:
        for table in self.tables:
            if table.table_id == table_id:
                return table
        raise LookupError(f"таблица {table_id!r} отсутствует в профиле датасета")

    def blocking_columns(self) -> frozenset[str]:
        """``column_id``, расчёт по которым запрещён до уточнения или отказа (FR-059)."""
        return frozenset(
            issue.column_id
            for issue in self.issues
            if issue.blocks_metric and issue.column_id is not None
        )

    def blocking_tables(self) -> frozenset[str]:
        """``table_id`` с критическими дефектами уровня таблицы."""
        blocked = {
            issue.table_id
            for issue in self.issues
            if issue.blocks_metric and issue.table_id is not None
        }
        # Непригодная таблица блокирует расчёт целиком, даже без отдельной записи дефекта.
        blocked.update(table.table_id for table in self.tables if not table.is_usable)
        return frozenset(blocked)

    def critical_issues(self) -> list[QualityIssue]:
        return [issue for issue in self.issues if issue.severity == "critical"]

    def warning_issues(self) -> list[QualityIssue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    # --- контекст для модели ----------------------------------------------

    def agent_context(self, max_chars: int = PROFILE_CONTEXT_MAX_CHARS) -> str:
        """Компактное представление профиля для контекста модели.

        Усечение затрагивает только образцы значений и тексты дефектов: имена колонок,
        типы, проценты пропусков и коды критических дефектов не обрезаются никогда
        (data-layer-contracts §3.3).
        """
        lines: list[str] = [
            f"Датасет: {self.display_name} (id={self.dataset_id})",
            f"Всего строк: {self.n_rows_total}; таблиц: {len(self.tables)}",
        ]
        for table in self.tables:
            state = "" if table.is_usable else f" [НЕПРИГОДНА: {table.unusable_reason or '—'}]"
            lines.append(
                f"\nТаблица {table.logical_name!r} ({table.physical_name}) — "
                f"{table.n_rows} строк, {table.n_cols} колонок{state}"
            )
            for col in table.columns:
                unit = f", ед.: {col.unit_detected}" if col.unit_detected else ""
                lines.append(
                    f"  - {col.header_original!r} [{col.physical_name}] "
                    f"тип={col.inferred_type} (уверенность {col.type_confidence:.2f}), "
                    f"пропусков {col.n_missing} ({col.pct_missing:.2f}%){unit}"
                )

        critical = self.critical_issues()
        if critical:
            lines.append("\nКРИТИЧЕСКИЕ ДЕФЕКТЫ (блокируют расчёт по затронутому полю):")
            for issue in critical:
                lines.append(f"  - {issue.code.value}: {issue.message}")

        warnings = self.warning_issues()
        if warnings:
            lines.append("\nПредупреждения качества:")
            for issue in warnings:
                lines.append(f"  - {issue.code.value}: {issue.message}")

        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 20].rstrip() + "\n… [профиль усечён]"


# ===========================================================================
# 3. Семантический слой — карточка данных (FR-013...FR-020)
# ===========================================================================


class TableSemantics(BaseModel):
    """Бизнес-описание таблицы (``card_table``, data-model.md §3.3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_id: str
    business_name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)


class ColumnSemantics(BaseModel):
    """Бизнес-описание колонки: единица измерения и роль (``card_column``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    column_id: str
    business_name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)
    unit: str | None = Field(default=None, max_length=32)
    role: ColumnRole
    is_time_field: bool = False


class MetricDefinition(BaseModel):
    """Пользовательская метрика (``card_metric``).

    ``sql_expression`` — агрегатное выражение БЕЗ ``SELECT``, использующее только
    физические имена колонок активного датасета. Валидируется AST-валидатором
    (data-layer-contracts §3.2, FR-019).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric_id: str
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2_000)
    unit: str | None = Field(default=None, max_length=32)
    scenario_hint: Scenario | None = None
    sql_expression: str = Field(min_length=1, max_length=4_000)
    depends_tables: list[str] = Field(min_length=1)
    is_active: bool = True


class DataCard(BaseModel):
    """Карточка данных — единственный источник метаинформации для агента (CG-5).

    ``version`` инкрементируется при каждом сохранении; ``saved_report.card_version``
    фиксирует версию на момент снимка (FR-020).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    dataset_id: str
    user_id: str
    version: int = Field(ge=1)
    updated_at: datetime
    tables: list[TableSemantics] = Field(default_factory=list)
    columns: list[ColumnSemantics] = Field(default_factory=list)
    metrics: list[MetricDefinition] = Field(default_factory=list)

    # --- выборки -----------------------------------------------------------

    def measure_columns(self) -> list[ColumnSemantics]:
        """Колонки с ``role='measure'`` — кандидаты в числовые метрики."""
        return [column for column in self.columns if column.role == "measure"]

    def time_columns(self) -> list[ColumnSemantics]:
        """Колонки, пригодные для сценария «Динамика» (``role='date'`` + ``is_time_field``)."""
        return [
            column for column in self.columns if column.role == "date" and column.is_time_field
        ]

    def units_map(self) -> dict[str, str | None]:
        """``column_id`` → единица измерения. Используется форматтером и подписями графиков."""
        return {column.column_id: column.unit for column in self.columns}

    def column(self, column_id: str) -> ColumnSemantics:
        for column in self.columns:
            if column.column_id == column_id:
                return column
        raise LookupError(f"колонка {column_id!r} отсутствует в карточке данных")

    def metric(self, name: str) -> MetricDefinition:
        for metric in self.metrics:
            if metric.name == name:
                return metric
        raise LookupError(f"метрика {name!r} отсутствует в карточке данных")

    # --- контекст для модели ----------------------------------------------

    def agent_context(self, max_chars: int = CARD_CONTEXT_MAX_CHARS) -> str:
        """Текст карточки для контекста модели.

        Не обрезаются: бизнес-имена, единицы измерения, выражения метрик и роли колонок
        (data-layer-contracts §3.3). Усекаются только свободные описания.
        """
        lines: list[str] = [f"Карточка данных (версия {self.version}):"]
        table_names = {table.table_id: table.business_name for table in self.tables}
        for table in self.tables:
            lines.append(f"\nТаблица {table.business_name!r} ({table.table_id})")
            for column in self.columns:
                # Привязка колонок к таблице выполняется вызывающим слоем; здесь
                # перечисляются все колонки с их ролями и единицами.
                unit = f", единица: {column.unit}" if column.unit else ", единица не задана"
                time_flag = ", поле времени" if column.is_time_field else ""
                lines.append(
                    f"  - {column.business_name!r} [{column.column_id}] "
                    f"роль={column.role}{unit}{time_flag}"
                )
            if not table_names:
                continue

        if self.metrics:
            lines.append("\nПользовательские метрики (использовать как есть, не переписывать):")
            for metric in self.metrics:
                if not metric.is_active:
                    continue
                unit = f", единица: {metric.unit}" if metric.unit else ""
                hint = f", сценарий: {metric.scenario_hint}" if metric.scenario_hint else ""
                tables = ", ".join(metric.depends_tables)
                lines.append(
                    f"  - {metric.name!r}: {metric.sql_expression} "
                    f"(таблицы: {tables}{unit}{hint})"
                )
        else:
            lines.append("\nПользовательские метрики не заданы.")

        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 20].rstrip() + "\n… [карточка усечена]"


class CardValidationError(BaseModel):
    """Ошибка валидации карточки (data-layer-contracts §3.1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: Literal[
        "UNKNOWN_COLUMN",
        "DANGLING_REFERENCE",
        "FORBIDDEN_EXPRESSION",
        "DIVISION_BY_ZERO_RISK",
        "DUPLICATE_METRIC_NAME",
        "EMPTY_METRIC_NAME",
        "UNIT_TOO_LONG",
    ]
    message: str
    metric_name: str | None = None
    column_id: str | None = None
    hint: str | None = None


class SaveCardResult(BaseModel):
    """Результат сохранения карточки. При ``ok=False`` карточка не изменялась."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    card: DataCard | None = None
    errors: list[CardValidationError] = Field(default_factory=list)

    @model_validator(mode="after")
    def _result_is_consistent(self) -> Self:
        if self.ok and self.card is None:
            raise ValueError("успешное сохранение обязано вернуть карточку")
        if self.ok and self.errors:
            raise ValueError("успешное сохранение не может содержать ошибок")
        if not self.ok and not self.errors:
            raise ValueError("неуспешное сохранение обязано содержать причину")
        return self
