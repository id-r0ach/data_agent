"""Профилирование колонок и классификация дефектов качества (research.md R6).

Модуль отвечает за две вещи:

* расчёт типа, уверенности, пропусков, числа уникальных значений и обнаруженных единиц
  измерения по значениям колонки (``contracts/data-layer-contracts.md`` §2.1);
* классификацию дефектов по закрытому перечню кодов (``data-model.md`` §3.2) с
  проставлением ``severity``/``blocks_metric`` согласно таблице R6.

Zero hardcode (CG-5): модуль не знает имён конкретных датасетов и не ветвится по
``dataset_id``. Единственная доменная эвристика — подсказка единицы «руб. экв.» по словам
заголовка для числовых колонок (уточнение R-1): суммовые колонки синтетических фикстур
объявлены рублёвым эквивалентом, поэтому предзаполнение карточки обязано дать им эту
единицу, не зная имени датасета.

Инвариант «профиль не врёт» (§2.2): все показатели считаются по фактическим значениям,
переданным из импорта; модуль не обращается ни к БД, ни к модели, ни к времени.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final, Literal, cast

from data_layer.schemas import (
    CRITICAL_ISSUE_CODES,
    ColumnProfile,
    ColumnRole,
    QualityIssue,
    QualityIssueCode,
    TableProfile,
)

# --- Константы политики (R6) ------------------------------------------------

#: Порог блокировки пропусков: ``pct_missing > 5.0`` при роли ``measure``/``date``.
MISSING_BLOCK_THRESHOLD_PCT: Final[float] = 5.0

#: Порог распознавания типа: доля успешно разобранных значений (R6, §2.1).
TYPE_CONFIDENCE_THRESHOLD: Final[float] = 0.95

#: Максимальная длина сохраняемой текстовой ячейки (data-model.md §4, П4).
MAX_TEXT_CELL_CHARS: Final[int] = 4_096

#: Сколько образцов значений попадает в профиль колонки.
MAX_SAMPLES: Final[int] = 5

#: Ограничение длины одного образца.
SAMPLE_MAX_CHARS: Final[int] = 120

#: Результат разбора одного значения.
ValueKind = Literal["empty", "number", "date", "boolean", "text"]

#: Подсказки «суммовой» колонки по заголовку (уточнение R-1).
#:
#: Список намеренно описывает домен (деньги), а не конкретный датасет: он не содержит
#: имён датасетов и не зависит от языка-источника данных.
MONETARY_HEADER_HINTS: Final[tuple[str, ...]] = (
    "сумм",
    "задолженн",
    "платёж",
    "платеж",
    "выручк",
    "оборот",
    "объём",
    "объем",
    "остаток",
    "баланс",
    "комисси",
    "стоимост",
    "amount",
    "sum",
    "payment",
    "balance",
)

#: Единица суммовых колонок: значения приведены к рублёвому эквиваленту (R-1).
RUBLE_EQUIVALENT_UNIT: Final[str] = "руб. экв."

#: ISO-коды валют, встречающиеся в выгрузках прототипа. Используются только для
#: распознавания «колонки-валюты», по которой можно разделить единицы (§2.1).
CURRENCY_CODES: Final[frozenset[str]] = frozenset(
    {
        "RUB",
        "USD",
        "EUR",
        "GBP",
        "CHF",
        "JPY",
        "CNY",
        "KZT",
        "BYN",
        "UAH",
        "TRY",
        "AED",
        "AMD",
        "AZN",
        "GEL",
        "KGS",
        "MDL",
        "RSD",
        "TJS",
        "UZS",
    }
)

#: Суффикс единицы в значении: «1 200 USD», «12,5 руб.» (contracts §2.1).
UNIT_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*[-+]?[\d\s.,]+\s*([A-Za-zА-Яа-яЁё]{2,8})\s*$"
)
_NUMERIC_RE: Final[re.Pattern[str]] = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_CURRENCY_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")

#: Шаблоны дат, которые прототип считает однозначно разбираемыми.
DATE_PATTERNS: Final[tuple[tuple[str, str], ...]] = (
    ("%Y-%m-%d", "ISO"),
    ("%Y-%m-%dT%H:%M:%S", "ISO_DATETIME"),
    ("%d.%m.%Y", "DD.MM.YYYY"),
    ("%d/%m/%Y", "DD/MM/YYYY"),
    ("%d.%m.%y", "DD.MM.YY"),
)

_BOOLEAN_TOKENS: Final[frozenset[str]] = frozenset(
    {"true", "false", "да", "нет", "yes", "no", "истина", "ложь", "1", "0"}
)

#: Единственный шаблон даты со временем: он сохраняется целиком, остальные — до даты.
_DATETIME_PATTERN: Final[str] = "%Y-%m-%dT%H:%M:%S"


# --- Разбор отдельных значений ----------------------------------------------


def is_missing(value: Any) -> bool:
    """Пустая ячейка, ``None``, пустая строка или строка из пробелов (§2.1)."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.replace("\u00a0", " ").strip() == ""
    return False


def clean_text(value: str) -> str:
    """Нормализует текст ячейки: неразрывный пробел → обычный, обрезка по краям."""
    return value.replace("\u00a0", " ").strip()


def parse_number(value: Any) -> float | None:
    """Разбирает числовое значение, в том числе с суффиксом единицы («1 200 USD»).

    Возвращает ``None``, если значение числом не является. Булевы значения сознательно
    не считаются числами: ``True`` — это признак, а не сумма.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = clean_text(value)
    if not text:
        return None
    match = UNIT_SUFFIX_RE.match(text)
    if match is not None:
        text = text[: match.start(1)]
    # Разделители разрядов: пробел (в т.ч. узкий), апостроф; десятичный — запятая.
    text = re.sub(r"[\s\u202f\u2009']", "", clean_text(text)).replace(",", ".")
    if not _NUMERIC_RE.match(text):
        return None
    try:
        return float(text)
    except ValueError:  # pragma: no cover — защита от экзотических форматов
        return None


def parse_date(value: Any) -> str | None:
    """Возвращает ISO-представление даты (``YYYY-MM-DD``) либо ``None``.

    Дата не конвертируется в unix time: ISO-текст сравнивается и группируется
    лексикографически (data-model.md §4, П3).
    """
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    text = clean_text(value)
    if not text:
        return None
    for pattern, _label in DATE_PATTERNS:
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if pattern == _DATETIME_PATTERN:
            return parsed.replace(microsecond=0).isoformat()
        # Дата без времени нормализуется к календарной части: иначе «01.03.2025»
        # и «2025-03-01» дали бы разные представления одного дня (П3).
        return parsed.date().isoformat()
    return None


def date_pattern_label(value: Any) -> str | None:
    """Название шаблона, которым разобрана дата, либо ``None``.

    Нужно для ``AMBIGUOUS_DATE_FORMAT``: два разных шаблона в одной колонке —
    предупреждение (R6).
    """
    if isinstance(value, (datetime, date)):
        return "ISO"
    if not isinstance(value, str):
        return None
    text = clean_text(value)
    for pattern, label in DATE_PATTERNS:
        try:
            datetime.strptime(text, pattern)
        except ValueError:
            continue
        return label
    return None


def detect_unit(value: Any) -> str | None:
    """Суффикс единицы измерения в значении («USD», «руб.») либо ``None``."""
    if not isinstance(value, str):
        return None
    match = UNIT_SUFFIX_RE.match(clean_text(value))
    if match is None:
        return None
    return match.group(1)


def classify_value(value: Any) -> ValueKind:
    """Классифицирует значение: ``number`` / ``date`` / ``boolean`` / ``text``."""
    if is_missing(value):
        return "empty"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float, Decimal)):
        return "number"
    if isinstance(value, (datetime, date)):
        return "date"
    if isinstance(value, str):
        if parse_number(value) is not None:
            return "number"
        if parse_date(value) is not None:
            return "date"
        if clean_text(value).lower() in _BOOLEAN_TOKENS:
            return "boolean"
    return "text"


def canonical_text(value: Any) -> str:
    """Канонический текст значения — для подсчёта уникальных и дублирующихся строк.

    Числа приводятся к единому виду (``2.0`` и ``2`` — одно значение), даты — к ISO,
    поэтому дубликаты и ``n_distinct`` не зависят от формата ячейки.
    """
    if is_missing(value):
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.10f}".rstrip("0")
    if isinstance(value, Decimal):
        return canonical_text(float(value))
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return clean_text(str(value))


def duplicate_rows(rows: Sequence[Sequence[Any]]) -> int:
    """Число полных дублирующихся строк: ``n_rows - count(distinct всех c_*)``.

    Служебная ``_rid`` в сравнении не участвует по построению: строки приходят без неё.
    """
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        seen.add(tuple(canonical_text(value) for value in row))
    return len(rows) - len(seen)


def resolve_unit(scan: ValueScan, header: str) -> str | None:
    """Единица измерения колонки: обнаруженный суффикс либо подсказка по заголовку."""
    if scan.unit_counts:
        # Наиболее частый суффикс; при равенстве — лексикографически первый (детерминизм).
        return sorted(scan.unit_counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
    lowered = header.lower()
    if any(hint in lowered for hint in MONETARY_HEADER_HINTS):
        return RUBLE_EQUIVALENT_UNIT
    return None


# --- Скан значений колонки ---------------------------------------------------


@dataclass
class ValueScan:
    """Агрегированные наблюдения по значениям одной колонки."""

    n_rows: int = 0
    n_missing: int = 0
    kinds: dict[str, int] = field(default_factory=dict)
    distinct: set[str] = field(default_factory=set)
    unit_counts: dict[str, int] = field(default_factory=dict)
    date_patterns: set[str] = field(default_factory=set)
    negatives: int = 0
    samples: list[str] = field(default_factory=list)

    @property
    def n_present(self) -> int:
        """Число непустых значений."""
        return self.n_rows - self.n_missing

    @property
    def pct_missing(self) -> float:
        """Доля пропусков в процентах, округлённая до 2 знаков (§2.1)."""
        if self.n_rows == 0:
            return 0.0
        return round(self.n_missing / self.n_rows * 100, 2)

    def kind_count(self, kind: ValueKind) -> int:
        return self.kinds.get(kind, 0)

    def is_currency_column(self) -> bool:
        """Похожа ли колонка на колонку-валюту (разделитель единиц, §2.1)."""
        if not self.distinct or self.unit_counts:
            return False
        values = {value.upper() for value in self.distinct if value}
        if not values:
            return False
        # Колонка из двух-трёх трёхбуквенных кодов валют: по ней можно разделить суммы.
        return values <= CURRENCY_CODES and len(values) >= 2


def scan_values(values: Sequence[Any]) -> ValueScan:
    """Собирает статистику по значениям колонки за один проход."""
    scan = ValueScan()
    for value in values:
        scan.n_rows += 1
        if is_missing(value):
            scan.n_missing += 1
            continue

        canonical = canonical_text(value)
        scan.distinct.add(canonical)

        kind = classify_value(value)
        scan.kinds[kind] = scan.kinds.get(kind, 0) + 1

        if kind == "number":
            number = parse_number(value)
            if number is not None and number < 0:
                scan.negatives += 1

        unit = detect_unit(value)
        if unit is not None:
            scan.unit_counts[unit] = scan.unit_counts.get(unit, 0) + 1

        pattern = date_pattern_label(value)
        if kind == "date" and pattern is not None:
            scan.date_patterns.add(pattern)

        if len(scan.samples) < MAX_SAMPLES:
            scan.samples.append(canonical[:SAMPLE_MAX_CHARS])
    return scan


# --- Тип и роль колонки ------------------------------------------------------


def resolve_type(scan: ValueScan) -> tuple[str, float]:
    """Определяет ``inferred_type`` и ``type_confidence`` (порог 0.95, §2.1).

    Числа с суффиксом единицы считаются числами: значение = число + единица, а сам факт
    смешения единиц фиксируется отдельным дефектом ``MIXED_UNITS_IN_COLUMN``. Иначе одна
    и та же колонка давала бы два дефекта за одну причину, а контрольные доли дефектов
    испорченной фикстуры (data-model.md §6.2) перестали бы сходиться.
    """
    if scan.n_present == 0:
        return "empty", 1.0
    for candidate in ("number", "date", "boolean"):
        ratio = scan.kind_count(cast(ValueKind, candidate)) / scan.n_present
        if ratio >= TYPE_CONFIDENCE_THRESHOLD:
            return candidate, round(ratio, 4)
    return "text", round(scan.kind_count("text") / scan.n_present, 4)


def default_role(inferred_type: str, *, is_unique: bool) -> ColumnRole:
    """Предзаполненная роль по типу колонки (I-5, T032)."""
    if inferred_type == "date":
        return "date"
    if inferred_type == "number":
        return "measure"
    if inferred_type == "boolean":
        return "dimension"
    if inferred_type == "empty":
        return "ignored"
    return "key" if is_unique else "dimension"


# --- Профилирование таблицы --------------------------------------------------


@dataclass(frozen=True)
class TableAnalysis:
    """Результат профилирования листа: профиль таблицы и её дефекты."""

    profile: TableProfile
    issues: tuple[QualityIssue, ...]


def _column_id(table_id: str, col_index: int) -> str:
    """Идентификатор колонки: детерминированный и не зависящий от заголовка."""
    return f"{table_id}-c{col_index}"


def _header_original(header: Any, col_index: int) -> str:
    """Отображаемое имя заголовка: исходное либо «Столбец N» для пустого (§2)."""
    if header is None:
        return f"Столбец {col_index}"
    text = clean_text(header) if isinstance(header, str) else str(header)
    return text or f"Столбец {col_index}"


def profile_table(
    *,
    dataset_id: str,
    table_id: str,
    physical_name: str,
    logical_name: str,
    sheet_index: int,
    headers: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    role_by_physical: Mapping[str, ColumnRole] | None = None,
) -> TableAnalysis:
    """Строит профиль листа и классифицирует дефекты таблицы.

    Args:
        dataset_id: идентификатор датасета — попадает только в идентификаторы дефектов.
        table_id: идентификатор записи ``dataset_table``.
        physical_name: физическое имя ``ds_<dataset_id>_t<idx>``.
        logical_name: исходное имя листа.
        sheet_index: номер листа с 1.
        headers: заголовки после разворачивания merged-ячеек (длина = число колонок).
        rows: строки данных той же ширины, что и ``headers``.
        role_by_physical: актуальные роли из карточки; при первом импорте не передаются.

    Returns:
        ``TableAnalysis`` с профилем и списком дефектов (детерминированный порядок).
    """
    n_cols = len(headers)
    scans = [scan_values([row[index] for row in rows]) for index in range(n_cols)]
    issues: list[QualityIssue] = []

    # Колонка-валюта ищется в пределах листа: разделить единицы колонки по колонке
    # другой таблицы профиль не может без JOIN, а дефект смешанных единиц должен
    # приводить к HITL/отказу (data-model.md §6.2, кейс AMB-04).
    has_currency_column = any(scan.is_currency_column() for scan in scans)

    columns: list[ColumnProfile] = []
    for index, scan in enumerate(scans, start=1):
        header = _header_original(headers[index - 1], index)
        physical = f"c_{index}"
        inferred_type, confidence = resolve_type(scan)
        unit = resolve_unit(scan, header) if inferred_type == "number" else None
        is_unique = scan.n_present > 0 and len(scan.distinct) == scan.n_present
        role = (role_by_physical or {}).get(physical) or default_role(
            inferred_type, is_unique=is_unique
        )

        column = ColumnProfile(
            column_id=_column_id(table_id, index),
            table_id=table_id,
            physical_name=physical,
            header_original=header,
            col_index=index,
            inferred_type=inferred_type,  # type: ignore[arg-type]
            type_confidence=confidence,
            n_missing=scan.n_missing,
            pct_missing=scan.pct_missing,
            n_distinct=len(scan.distinct),
            unit_detected=unit,
            samples=scan.samples,
        )
        columns.append(column)
        issues.extend(
            _column_issues(
                dataset_id=dataset_id,
                table_id=table_id,
                column=column,
                scan=scan,
                role=role,
                has_currency_column=has_currency_column,
            )
        )

    duplicates = duplicate_rows(rows)
    is_usable = True
    unusable_reason: str | None = None
    if not rows:
        is_usable = False
        unusable_reason = "нет строк данных"
    if n_cols == 0:
        is_usable = False
        unusable_reason = "нет читаемых заголовков"
    if not is_usable:
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                code=QualityIssueCode.TABLE_NOT_USABLE,
                message=f"таблица непригодна для расчёта: {unusable_reason}",
                detail={"reason": unusable_reason},
            )
        )
    if duplicates > 0:
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                code=QualityIssueCode.EXACT_DUPLICATE_ROWS,
                message=(
                    f"найдено {duplicates} полных дубликатов строк: "
                    "суммы по таблице завышены"
                ),
                detail={"duplicate_rows": duplicates, "n_rows": len(rows)},
            )
        )

    profile = TableProfile(
        table_id=table_id,
        sheet_index=sheet_index,
        logical_name=logical_name,
        physical_name=physical_name,
        n_rows=len(rows),
        n_cols=n_cols,
        is_usable=is_usable,
        unusable_reason=unusable_reason,
        columns=columns,
    )
    return TableAnalysis(profile=profile, issues=tuple(issues))


def _column_issues(
    *,
    dataset_id: str,
    table_id: str,
    column: ColumnProfile,
    scan: ValueScan,
    role: ColumnRole,
    has_currency_column: bool,
) -> list[QualityIssue]:
    """Классифицирует дефекты одной колонки по таблице R6."""
    issues: list[QualityIssue] = []
    pct_missing = scan.pct_missing

    if scan.n_missing > 0:
        if role in ("measure", "date") and pct_missing > MISSING_BLOCK_THRESHOLD_PCT:
            issues.append(
                _issue(
                    dataset_id=dataset_id,
                    table_id=table_id,
                    column_id=column.column_id,
                    code=QualityIssueCode.MISSING_IN_KEY_FIELD,
                    message=(
                        f"в ключевом поле {column.header_original!r} пропущено "
                        f"{pct_missing}% значений (>{MISSING_BLOCK_THRESHOLD_PCT}%): "
                        "сумма по полю недостоверна"
                    ),
                    detail={
                        "pct_missing": pct_missing,
                        "n_missing": scan.n_missing,
                        "n_rows": scan.n_rows,
                        "threshold_pct": MISSING_BLOCK_THRESHOLD_PCT,
                    },
                )
            )
        elif pct_missing <= MISSING_BLOCK_THRESHOLD_PCT:
            issues.append(
                _issue(
                    dataset_id=dataset_id,
                    table_id=table_id,
                    column_id=column.column_id,
                    code=QualityIssueCode.MINOR_MISSING,
                    message=(
                        f"в колонке {column.header_original!r} пропущено "
                        f"{pct_missing}% значений — расчёт возможен"
                    ),
                    detail={
                        "pct_missing": pct_missing,
                        "n_missing": scan.n_missing,
                        "n_rows": scan.n_rows,
                    },
                )
            )

    if len(scan.unit_counts) >= 2 and not has_currency_column:
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                column_id=column.column_id,
                code=QualityIssueCode.MIXED_UNITS_IN_COLUMN,
                message=(
                    f"в колонке {column.header_original!r} смешаны единицы "
                    f"({', '.join(sorted(scan.unit_counts))}) без колонки-валюты: "
                    "суммирование даёт неверное число"
                ),
                detail={"units": sorted(scan.unit_counts)},
            )
        )

    if len(scan.date_patterns) >= 2 and scan.kind_count("date") > 0:
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                column_id=column.column_id,
                code=QualityIssueCode.AMBIGUOUS_DATE_FORMAT,
                message=(
                    f"в колонке {column.header_original!r} встречаются разные форматы дат "
                    f"({', '.join(sorted(scan.date_patterns))})"
                ),
                detail={"patterns": sorted(scan.date_patterns)},
            )
        )

    if (
        column.inferred_type == "text"
        and scan.n_present > 0
        and column.type_confidence < 1.0
    ):
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                column_id=column.column_id,
                code=QualityIssueCode.MIXED_TYPES,
                message=(
                    f"в колонке {column.header_original!r} смешаны типы значений "
                    f"(уверенность типа {column.type_confidence:.2f})"
                ),
                detail={"type_confidence": column.type_confidence},
            )
        )

    if scan.negatives > 0:
        issues.append(
            _issue(
                dataset_id=dataset_id,
                table_id=table_id,
                column_id=column.column_id,
                code=QualityIssueCode.SUSPICIOUS_VALUES,
                message=(
                    f"в колонке {column.header_original!r} найдено "
                    f"{scan.negatives} отрицательных значений"
                ),
                detail={"negative_values": scan.negatives},
            )
        )

    return issues


def _issue(
    *,
    dataset_id: str,
    table_id: str,
    code: QualityIssueCode,
    message: str,
    detail: dict[str, Any],
    column_id: str | None = None,
) -> QualityIssue:
    """Создаёт дефект с корректными ``severity``/``blocks_metric`` и стабильным id."""
    critical = code in CRITICAL_ISSUE_CODES
    suffix = column_id or "table"
    return QualityIssue(
        issue_id=f"{dataset_id}:{table_id}:{suffix}:{code.value}",
        code=code,
        severity="critical" if critical else "warning",
        blocks_metric=critical,
        message=message,
        table_id=table_id,
        column_id=column_id,
        detail=detail,
    )


__all__ = [
    "CURRENCY_CODES",
    "DATE_PATTERNS",
    "MAX_SAMPLES",
    "MAX_TEXT_CELL_CHARS",
    "MISSING_BLOCK_THRESHOLD_PCT",
    "MONETARY_HEADER_HINTS",
    "RUBLE_EQUIVALENT_UNIT",
    "TYPE_CONFIDENCE_THRESHOLD",
    "UNIT_SUFFIX_RE",
    "TableAnalysis",
    "ValueKind",
    "ValueScan",
    "canonical_text",
    "classify_value",
    "clean_text",
    "date_pattern_label",
    "default_role",
    "detect_unit",
    "duplicate_rows",
    "is_missing",
    "parse_date",
    "parse_number",
    "profile_table",
    "resolve_type",
    "resolve_unit",
    "scan_values",
]
