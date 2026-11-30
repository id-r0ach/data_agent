"""Генератор синтетических данных и материализация эталонов бенчмарка.

Источники: ``specs/001-data-agent-mvp/data-model.md`` §6 (состав данных), §7.2 (12 эталонных
SQL), ``contracts/benchmark-contracts.md`` §4 (формат эталонов) и ``research.md`` R15.

Что создаёт запуск ``python -m benchmarks.fixtures_generator``:

* ``benchmarks/fixtures/credit_portfolio.xlsx`` — основной датасет (300 / 900 / 6 строк);
* ``benchmarks/fixtures/credit_portfolio_corrupted.xlsx`` — испорченная копия с дефектами;
* ``benchmarks/fixtures/cards_acquiring.xlsx`` — второй датасет с независимой схемой;
* ``benchmarks/fixtures/expected_cards_questions.md`` — три демонстрационных вопроса;
* ``benchmarks/expected/<case_id>.json`` — материализованные эталоны 12 корректных кейсов.

Детерминизм: фиксированный ``SEED = 20251130`` и фиксированная дата генерации (``GENERATED_AT``)
делают файлы побайтово воспроизводимыми, а эталоны — совпадающими между запусками.
Перегенерация эталонов поверх изменённых фикстур выполняется только по флагу ``--regenerate``
(benchmark-contracts §4): без него расхождение ``fixture_sha256`` считается ошибкой.

Уточнение R-1: все суммовые колонки ``bench01`` — рублёвый эквивалент, колонка «Валюта»
хранит исходную валюту договора, суффиксов валют в числовых ячейках нет. В ``bench02``
суффиксы ``RUB``/``USD`` в колонке просрочки сохраняются намеренно — иначе кейс AMB-04
перестал бы воспроизводиться.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

# Скрипт запускается как модуль из корня проекта; импорты слоя данных требуют корня в пути.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from data_layer.db import DatasetReader, Settings, init_storage  # noqa: E402
from data_layer.importer import Importer  # noqa: E402
from data_layer.schemas import ImportRequest  # noqa: E402

# --- Константы генерации -----------------------------------------------------

#: Зерно генератора: одно и то же зерно даёт побайтово идентичные файлы (R15).
SEED: Final[int] = 20251130

#: Дата генерации эталонов: фиксирована, чтобы ``generated_at`` не ломал diff.
GENERATED_AT: Final[str] = "2026-11-30T11:00:00+03:00"

#: Каталог фикстур и эталонов.
FIXTURES_DIR: Final[Path] = _PROJECT_ROOT / "benchmarks" / "fixtures"
EXPECTED_DIR: Final[Path] = _PROJECT_ROOT / "benchmarks" / "expected"

#: Идентификаторы датасетов фикстур (data-model.md §2, §6).
DATASET_MAIN: Final[str] = "bench01"
DATASET_CORRUPTED: Final[str] = "bench02"
DATASET_CARDS: Final[str] = "bench03"

#: Пользователь бенчмарка: фикстуры принадлежат ему.
BENCH_USER: Final[str] = "analyst-01"

#: Домены значений основного датасета (data-model.md §6.1).
SEGMENTS: Final[tuple[str, ...]] = ("МСБ", "Розница", "Корпоративный")
PRODUCT_CODES: Final[tuple[str, ...]] = ("PRD-01", "PRD-02", "PRD-03", "PRD-04", "PRD-05", "PRD-06")
PRODUCT_NAMES: Final[tuple[str, ...]] = (
    "Овердрафт МСБ",
    "Кредит на оборотку",
    "Инвесткредит",
    "Потребительский кредит",
    "Ипотека",
    "Кредитная карта",
)
PRODUCT_GROUPS: Final[tuple[str, ...]] = ("Кредитные линии", "Кредиты", "Розница", "Карты")
SEGMENT_CODES: Final[tuple[str, ...]] = ("SMB", "CORP", "RET")
SEGMENT_NAMES: Final[tuple[str, ...]] = ("МСБ", "Корпоративный", "Розница")
CONTRACT_STATUSES: Final[tuple[str, ...]] = ("Действующий", "Просроченный", "Закрыт")

#: Отчётные даты платежей: 1-е число шести месяцев 2025 года (data-model.md §6.1).
REPORT_DATES: Final[tuple[str, ...]] = (
    "2025-01-01",
    "2025-02-01",
    "2025-03-01",
    "2025-04-01",
    "2025-05-01",
    "2025-06-01",
)

#: Поле ``dcterms:modified`` в ``docProps/core.xml``: фиксируется на ``GENERATED_AT``.
_CORE_MODIFIED_RE: Final[re.Pattern[str]] = re.compile(
    r"(<dcterms:modified[^>]*>)([^<]*)(</dcterms:modified>)"
)


# ===========================================================================
# 1. Основной датасет: credit_portfolio.xlsx (bench01)
# ===========================================================================


@dataclass(frozen=True)
class Contract:
    """Строка листа «Кредитные договоры» до записи в файл."""

    number: str
    segment: str
    product_code: str
    currency: str
    issue_date: date
    amount: int
    outstanding: int
    rate: float
    due_date: date
    status: str


def _issue_date(rng: random.Random, index: int) -> date:
    """Дата выдачи: монотонно растущая по индексу, равномерно внутри года (R15-детерминизм).

    Монотонность важна: колонка «Дата выдачи» в профиле получает ``role='key'`` только при
    уникальных значениях, а детерминированный порядок упрощает диагностику расхождений.
    """
    start = date(2024, 7, 1)
    span = (date(2025, 6, 30) - start).days
    offset = (index * 365) // 300 + rng.randrange(0, 2)
    return start + timedelta(days=min(offset, span))


def generate_contracts(rng: random.Random) -> list[Contract]:
    """Создаёт 300 кредитных договоров с связанными, но не монотонными суммами.

    Согласованность домена: ``c_6`` ≥ ``c_7`` ≥ 0, ставка 8.5…24.5 %, сегмент/продукт — из
    справочников. Суммовые колонки — рублёвый эквивалент (R-1), исходная валюта хранится
    отдельной текстовой колонкой и на значения не влияет.
    """
    statuses = ("Действующий",) * 4 + ("Просроченный",) + ("Закрыт",) * 5
    contracts: list[Contract] = []
    for index in range(300):
        currency = "RUB" if rng.random() < 0.75 else "USD"
        amount = rng.randrange(100_000, 50_000_001) if currency == "RUB" else rng.randrange(
            1_000, 500_001
        )
        # Задолженность убывает к концу срока: чем позже выдан договор, тем больше остаток.
        issue = _issue_date(rng, index)
        progress = (issue - date(2024, 7, 1)).days / 365.0
        outstanding = int(amount * (1.0 - rng.uniform(0.0, 0.75) * progress))
        outstanding = max(0, min(outstanding, amount))
        contracts.append(
            Contract(
                number=f"CR-{index + 1:04d}",
                segment=SEGMENTS[rng.randrange(len(SEGMENTS))],
                product_code=PRODUCT_CODES[rng.randrange(len(PRODUCT_CODES))],
                currency=currency,
                issue_date=issue,
                amount=amount,
                outstanding=outstanding,
                rate=round(rng.uniform(8.5, 24.5), 2),
                due_date=date(2025, 7, 1) + timedelta(days=rng.randrange(0, 1_095)),
                status=statuses[rng.randrange(len(statuses))],
            )
        )
    return contracts


def contract_rows(contracts: Sequence[Contract]) -> tuple[list[str], list[list[Any]]]:
    """Заголовки и строки листа «Кредитные договоры» (10 колонок, data-model.md §6.1)."""
    headers = [
        "Номер договора",
        "Сегмент клиента",
        "Код продукта",
        "Валюта",
        "Дата выдачи",
        "Сумма выдачи",
        "Сумма задолженности",
        "Процентная ставка",
        "Дата погашения",
        "Статус",
    ]
    rows: list[list[Any]] = [
        [
            item.number,
            item.segment,
            item.product_code,
            item.currency,
            item.issue_date.isoformat(),
            item.amount,
            item.outstanding,
            item.rate,
            item.due_date.isoformat(),
            item.status,
        ]
        for item in contracts
    ]
    return headers, rows


def generate_payments(
    rng: random.Random, contracts: Sequence[Contract]
) -> tuple[list[str], list[list[Any]]]:
    """Создаёт 900 строк листа «Платежи и просрочка»: 150 договоров × 6 отчётных дат.

    Согласованность: ``c_6 = 0`` при ``c_5 = 0`` и ``c_6 > 0`` при ``c_5 > 0``
    (data-model.md §6.1); фактический платёж не превышает плановый.
    """
    open_contracts = [
        item for item in contracts if item.status in ("Действующий", "Просроченный")
    ][:150]
    rows: list[list[Any]] = []
    for contract in open_contracts:
        for report_date in REPORT_DATES:
            scheduled = max(1, int(contract.amount / 36))
            paid = 0 if rng.random() < 0.12 else rng.randrange(0, scheduled + 1)
            if rng.random() < 0.18:
                overdue = rng.randrange(1_000, max(2_000, scheduled * 6))
                days = rng.randrange(1, 181)
            else:
                overdue = 0
                days = 0
            rows.append(
                [
                    contract.number,
                    report_date,
                    scheduled,
                    paid,
                    overdue,
                    days,
                ]
            )
    return (
        [
            "Номер договора",
            "Отчётная дата",
            "Плановый платёж",
            "Фактический платёж",
            "Просроченная задолженность",
            "Дней просрочки",
        ],
        rows,
    )


def products_rows() -> tuple[list[str], list[list[Any]]]:
    """Лист «Справочник продуктов»: 6 строк, 5 колонок (data-model.md §6.1)."""
    headers = [
        "Код продукта",
        "Название продукта",
        "Группа продуктов",
        "Код целевого сегмента",
        "Целевой сегмент",
    ]
    groups = ("Кредитные линии", "Кредиты", "Кредиты", "Розница", "Розница", "Карты")
    rows = [
        [PRODUCT_CODES[i], PRODUCT_NAMES[i], groups[i], SEGMENT_CODES[i % 3], SEGMENT_NAMES[i % 3]]
        for i in range(6)
    ]
    return headers, rows


# ===========================================================================
# 2. Второй датасет: cards_acquiring.xlsx (bench03)
# ===========================================================================


def generate_cards_sheets(
    rng: random.Random, *, n_transactions: int = 300
) -> list[tuple[str, list[str], list[list[Any]]]]:
    """Создаёт три листа второго датасета с полностью независимой схемой (§6.3).

    Ни одно имя таблицы или колонки не совпадает с ``bench01``: доказательство
    универсальности (SC-009). Внешний ключ ``t3.c_2 → t1.c_1`` разрешается.
    """
    terminals = [f"TRM-{i:04d}" for i in range(1, 13)]
    merchants = [f"MCH-{i:03d}" for i in range(1, 9)]
    cities = ("Москва", "Санкт-Петербург", "Казань", "Новосибирск", "Екатеринбург", "Сочи")
    terminal_types = ("POS", "Интернет", "Мобильный")
    systems = ("Visa", "Mastercard", "Мир")
    statuses = ("Одобрена", "Отклонена", "Возврат")

    terminals_rows: list[list[Any]] = [
        [
            terminals[i],
            merchants[i % len(merchants)],
            f"Мерчант {merchants[i % len(merchants)][-3:]}",
            cities[i % len(cities)],
            terminal_types[i % len(terminal_types)],
            round(rng.uniform(0.8, 2.6), 2),
        ]
        for i in range(12)
    ]

    transactions: list[list[Any]] = []
    start = date(2025, 1, 1)
    for index in range(n_transactions):
        operation_date = start + timedelta(days=rng.randrange(181))
        amount = rng.randrange(100, 250_001)
        currency = "RUB" if rng.random() < 0.8 else "USD"
        transactions.append(
            [
                f"TX-{index + 1:06d}",
                terminals[rng.randrange(len(terminals))],
                merchants[rng.randrange(len(merchants))],
                operation_date.isoformat(),
                amount,
                currency,
                round(amount * rng.uniform(0.005, 0.025), 2),
                statuses[rng.randrange(len(statuses))],
                systems[rng.randrange(len(systems))],
                "да" if rng.random() < 0.05 else "нет",
            ]
        )

    reasons = ("FRD", "TEC", "CNP", "DUP", "OTH")
    chargebacks: list[list[Any]] = [
        [
            f"CB-{i + 1:04d}",
            transactions[rng.randrange(len(transactions))][0],
            (start + timedelta(days=rng.randrange(181))).isoformat(),
            rng.randrange(500, 100_001),
            reasons[rng.randrange(len(reasons))],
        ]
        for i in range(40)
    ]

    return [
        (
            "Транзакции эквайринга",
            [
                "Идентификатор операции",
                "Идентификатор терминала",
                "Идентификатор мерчанта",
                "Дата операции",
                "Сумма операции",
                "Валюта операции",
                "Сумма комиссии",
                "Статус операции",
                "Платёжная система",
                "Признак чарджбэка",
            ],
            transactions,
        ),
        (
            "Терминалы и мерчанты",
            [
                "Идентификатор терминала",
                "Идентификатор мерчанта",
                "Название мерчанта",
                "Город",
                "Тип терминала",
                "Ставка эквайринга",
            ],
            terminals_rows,
        ),
        (
            "Чарджбэки",
            [
                "Идентификатор чарджбэка",
                "Идентификатор операции",
                "Дата чарджбэка",
                "Сумма чарджбэка",
                "Код причины",
            ],
            chargebacks,
        ),
    ]


# ===========================================================================
# 3. Испорченная копия: credit_portfolio_corrupted.xlsx (bench02)
# ===========================================================================


@dataclass(frozen=True)
class CorruptionPlan:
    """Параметры инъекции дефектов (data-model.md §6.2)."""

    missing_outstanding_rows: int = 66
    duplicate_rows: int = 15
    mixed_unit_values: int = 90
    minor_missing_paid_rows: int = 27
    ambiguous_date_rows: int = 40
    negative_amount_rows: int = 12


def corrupt_sheets(
    rng: random.Random,
    contract_headers: list[str],
    contract_data: list[list[Any]],
    payment_headers: list[str],
    payment_data: list[list[Any]],
    plan: CorruptionPlan,
) -> tuple[list[list[Any]], list[list[Any]]]:
    """Инъецирует шесть дефектов, сохраняя структуру листов.

    Ровно три критические дефекта: ``MISSING_IN_KEY_FIELD`` (66 из 300 строк = 22 % без
    суммы задолженности), ``EXACT_DUPLICATE_ROWS`` (15 полных дубликатов),
    ``MIXED_UNITS_IN_COLUMN`` (90 значений с суффиксами ``RUB``/``USD``).
    Три предупреждения: ``MINOR_MISSING`` (27 из 900 = 3 %), ``AMBIGUOUS_DATE_FORMAT``
    (40 дат), ``SUSPICIOUS_VALUES`` (12 отрицательных сумм).

    Число строк листа не меняется: дубликаты не добавляются, а заменяют существующие
    строки копиями других, иначе 66/300 перестало бы давать ровно 22 % (data-model.md §6.2).
    """
    contracts = [list(row) for row in contract_data]
    payments = [list(row) for row in payment_data]
    assert len(contracts) == 300, "ожидается 300 строк листа договоров"

    # Пары для дублирования выбираются первыми: источники не должны попасть под пропуски,
    # иначе копия унаследует пустую сумму и «дубликат» перестанет быть полным.
    pair_indexes = rng.sample(range(len(contracts)), plan.duplicate_rows * 2)
    duplicate_sources = pair_indexes[: plan.duplicate_rows]
    duplicate_targets = set(pair_indexes[plan.duplicate_rows :])
    protected = set(pair_indexes)

    # Дефект 1 (critical): 22 % строк без суммы задолженности (66/300 = 22.0 %).
    missing_pool = [i for i in range(len(contracts)) if i not in protected]
    missing_indexes = rng.sample(missing_pool, plan.missing_outstanding_rows)
    for index in missing_indexes:
        contracts[index][6] = None

    # Дефект 5 (warning): 40 дат выдачи в формате DD.MM.YYYY наряду с ISO.
    date_indexes = rng.sample(range(len(contracts)), plan.ambiguous_date_rows)
    for index in date_indexes:
        raw = contracts[index][4]
        if isinstance(raw, str) and len(raw) == 10 and raw[4] == "-":
            year, month, day = raw.split("-")
            contracts[index][4] = f"{day}.{month}.{year}"

    # Дефект 6 (warning): 12 отрицательных сумм выдачи.
    negative_indexes = rng.sample(range(len(contracts)), plan.negative_amount_rows)
    for index in negative_indexes:
        amount = contracts[index][5]
        if isinstance(amount, int) and amount > 0:
            contracts[index][5] = -amount

    # Дефект 2 (critical): 15 полных дубликатов — цель получает содержимое источника.
    for source, target in zip(duplicate_sources, sorted(duplicate_targets), strict=True):
        contracts[target] = list(contracts[source])

    # Дефект 3 (critical): 90 значений просрочки с суффиксами RUB (45) и USD (45).
    # Суффикс делает значение текстовым, а колонка получает два различимых суффикса.
    # Колонки-валюты, по которой их можно разделить, в таблице нет, поэтому дефект критичен
    # (data-model.md §3.2, R6).
    overdue_indexes = [i for i in range(len(payments)) if payments[i][4]]
    if len(overdue_indexes) < plan.mixed_unit_values:
        extra = [i for i in range(len(payments)) if i not in set(overdue_indexes)]
        overdue_indexes += rng.sample(extra, plan.mixed_unit_values - len(overdue_indexes))
    corrupted_indexes = rng.sample(overdue_indexes, plan.mixed_unit_values)
    for offset, index in enumerate(corrupted_indexes):
        suffix = "RUB" if offset < plan.mixed_unit_values // 2 else "USD"
        value = payments[index][4] or rng.randrange(1_000, 500_000)
        payments[index][4] = f"{value} {suffix}"

    # Дефект 4 (warning): 27 пустых значений фактического платежа (3 % от 900).
    paid_indexes = rng.sample(range(len(payments)), plan.minor_missing_paid_rows)
    for index in paid_indexes:
        payments[index][3] = None

    return contracts, payments


# ===========================================================================
# 4. Запись .xlsx
# ===========================================================================


def _write_sheet(worksheet: Worksheet, headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    """Записывает заголовки и строки, попутно выставляя ширину колонок.

    Ширина — только оформление: на содержимое и на профиль она не влияет.
    """
    worksheet.append(list(headers))
    for row in rows:
        worksheet.append(list(row))
    for index in range(1, len(headers) + 1):
        longest = max(
            [len(str(headers[index - 1]))]
            + [len(str(row[index - 1])) for row in rows if index - 1 < len(row)]
        )
        worksheet.column_dimensions[get_column_letter(index)].width = min(max(longest + 2, 10), 40)


def build_workbook(sheets: Sequence[tuple[str, Sequence[str], Sequence[Sequence[Any]]]]) -> Workbook:
    """Собирает книгу из набора листов в заданном порядке (порядок = ``sheet_index``).

    Метаданные книги фиксируются на ``GENERATED_AT``: ``openpyxl`` по умолчанию пишет в
    ``docProps/core.xml`` текущее время, из-за чего один и тот же набор данных давал бы
    разные байты, а SHA-256 фикстуры не совпадал между запусками (T024: файл побайтово
    воспроизводим).
    """
    book = Workbook()
    default = book.active
    book.remove(default)
    fixed = datetime.fromisoformat(GENERATED_AT)
    book.properties.created = fixed
    book.properties.modified = fixed
    book.properties.creator = "benchmarks/fixtures_generator.py"
    book.properties.lastModifiedBy = "benchmarks/fixtures_generator.py"
    for title, headers, rows in sheets:
        worksheet = book.create_sheet(title=str(title)[:31])
        _write_sheet(worksheet, headers, rows)
    return book


def _fix_core_properties(data: bytes) -> bytes:
    """Фиксирует ``dcterms:modified`` в ``docProps/core.xml``.

    ``openpyxl`` перезаписывает это поле текущим временем уже при сохранении, игнорируя
    ``book.properties.modified``. Без фиксации SHA-256 фикстуры менялся бы каждую секунду,
    а проверка ``fixture_sha256`` в эталонах не имела бы смысла (T024, R15).
    """
    text = data.decode("utf-8")
    return _CORE_MODIFIED_RE.sub(rf"\g<1>{GENERATED_AT}\g<3>", text).encode("utf-8")


def workbook_bytes(book: Workbook) -> bytes:
    """Сериализует книгу в байты, нормализуя ZIP так, чтобы результат был детерминирован.

    ``openpyxl`` складывает части книги во временные файлы и добавляет их в архив методом
    ``ZipFile.write``, который берёт дату-время из ``mtime`` этих файлов. Из-за этого один и
    тот же набор данных давал разные байты. Здесь архив перезаписывается с фиксированной
    меткой времени: содержимое и порядок записей сохраняются, меняются только штампы.
    """
    import io
    import zipfile

    buffer = io.BytesIO()
    book.save(buffer)

    fixed_time = datetime.fromisoformat(GENERATED_AT).timetuple()[:6]
    normalized = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(buffer.getvalue()), "r") as source,
        zipfile.ZipFile(normalized, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = _fix_core_properties(data)
            fresh = zipfile.ZipInfo(info.filename, date_time=fixed_time)
            fresh.compress_type = zipfile.ZIP_DEFLATED
            fresh.external_attr = info.external_attr
            fresh.internal_attr = info.internal_attr
            fresh.create_system = info.create_system
            target.writestr(fresh, data)
    return normalized.getvalue()


# ===========================================================================
# 5. Эталонные SQL и материализация эталонов
# ===========================================================================


@dataclass(frozen=True)
class ReferenceCase:
    """Корректный кейс бенчмарка: идентификатор, сценарий и эталонный SQL (data-model.md §7.2)."""

    case_id: str
    scenario: str
    dataset: str
    question: str
    reference_sql: str
    expected_metrics: tuple[str, ...] = ()


#: 12 эталонных запросов основного датасета. Текст совпадает с data-model.md §7.2.
REFERENCE_CASES: Final[tuple[ReferenceCase, ...]] = (
    ReferenceCase(
        "CMP-01",
        "comparison",
        DATASET_MAIN,
        "Сравни просроченную задолженность за март и апрель 2025",
        """WITH monthly AS (
  SELECT c_2 AS report_date, SUM(c_5) AS overdue_total
  FROM ds_bench01_t2
  WHERE c_2 IN ('2025-03-01','2025-04-01')
  GROUP BY c_2
)
SELECT
  MAX(CASE WHEN report_date = '2025-03-01' THEN overdue_total END) AS overdue_march,
  MAX(CASE WHEN report_date = '2025-04-01' THEN overdue_total END) AS overdue_april,
  MAX(CASE WHEN report_date = '2025-04-01' THEN overdue_total END)
    - MAX(CASE WHEN report_date = '2025-03-01' THEN overdue_total END) AS overdue_delta
FROM monthly;""",
        ("overdue_march", "overdue_april", "overdue_delta"),
    ),
    ReferenceCase(
        "CMP-02",
        "comparison",
        DATASET_MAIN,
        "Сравни продуктовые группы по объёму портфеля",
        """SELECT t3.c_3 AS product_group, SUM(t1.c_7) AS outstanding_total
FROM ds_bench01_t1 AS t1
JOIN ds_bench01_t3 AS t3 ON t3.c_1 = t1.c_3
GROUP BY t3.c_3
ORDER BY outstanding_total DESC;""",
        ("product_group", "outstanding_total"),
    ),
    ReferenceCase(
        "CMP-03",
        "comparison",
        DATASET_MAIN,
        "Сравни сегменты клиентов по средней ставке",
        """SELECT c_2 AS client_segment, AVG(c_8) AS avg_interest_rate, COUNT(*) AS contracts
FROM ds_bench01_t1
GROUP BY c_2
ORDER BY avg_interest_rate DESC;""",
        ("client_segment", "avg_interest_rate", "contracts"),
    ),
    ReferenceCase(
        "CMP-04",
        "comparison",
        DATASET_MAIN,
        "Сравни кварталы по объёму платежей в разрезе валют",
        """SELECT t1.c_4 AS currency,
       SUM(CASE WHEN t2.c_2 BETWEEN '2025-01-01' AND '2025-03-01' THEN t2.c_4 ELSE 0 END) AS paid_q1,
       SUM(CASE WHEN t2.c_2 BETWEEN '2025-04-01' AND '2025-06-01' THEN t2.c_4 ELSE 0 END) AS paid_q2
FROM ds_bench01_t2 AS t2
JOIN ds_bench01_t1 AS t1 ON t1.c_1 = t2.c_1
GROUP BY t1.c_4
ORDER BY currency;""",
        ("currency", "paid_q1", "paid_q2"),
    ),
    ReferenceCase(
        "DYN-01",
        "dynamics",
        DATASET_MAIN,
        "Покажи динамику просрочки по месяцам",
        """SELECT c_2 AS report_date, SUM(c_5) AS overdue_total
FROM ds_bench01_t2
GROUP BY c_2
ORDER BY report_date;""",
        ("report_date", "overdue_total"),
    ),
    ReferenceCase(
        "DYN-02",
        "dynamics",
        DATASET_MAIN,
        "Покажи динамику платежей: план и факт",
        """SELECT c_2 AS report_date, SUM(c_3) AS scheduled_total, SUM(c_4) AS paid_total
FROM ds_bench01_t2
GROUP BY c_2
ORDER BY report_date;""",
        ("report_date", "scheduled_total", "paid_total"),
    ),
    ReferenceCase(
        "DYN-03",
        "dynamics",
        DATASET_MAIN,
        "Покажи динамику количества новых договоров по месяцам",
        """SELECT substr(c_5, 1, 7) AS month, COUNT(*) AS new_contracts
FROM ds_bench01_t1
GROUP BY substr(c_5, 1, 7)
ORDER BY month;""",
        ("month", "new_contracts"),
    ),
    ReferenceCase(
        "DYN-04",
        "dynamics",
        DATASET_MAIN,
        "Покажи динамику среднего числа дней просрочки",
        """SELECT c_2 AS report_date, ROUND(AVG(c_6), 2) AS avg_days_past_due
FROM ds_bench01_t2
GROUP BY c_2
ORDER BY report_date;""",
        ("report_date", "avg_days_past_due"),
    ),
    ReferenceCase(
        "STR-01",
        "structure",
        DATASET_MAIN,
        "Покажи структуру портфеля по валютам с долями",
        """SELECT c_4 AS currency,
       SUM(c_7) AS outstanding_total,
       ROUND(100.0 * SUM(c_7) / (SELECT SUM(c_7) FROM ds_bench01_t1), 2) AS share_pct
FROM ds_bench01_t1
GROUP BY c_4
ORDER BY outstanding_total DESC;""",
        ("currency", "outstanding_total", "share_pct"),
    ),
    ReferenceCase(
        "STR-02",
        "structure",
        DATASET_MAIN,
        "Покажи структуру просрочки по продуктовым группам",
        """SELECT t3.c_3 AS product_group,
       SUM(t2.c_5) AS overdue_total,
       ROUND(100.0 * SUM(t2.c_5) / SUM(SUM(t2.c_5)) OVER (), 2) AS share_pct
FROM ds_bench01_t2 AS t2
JOIN ds_bench01_t1 AS t1 ON t1.c_1 = t2.c_1
JOIN ds_bench01_t3 AS t3 ON t3.c_1 = t1.c_3
GROUP BY t3.c_3
ORDER BY overdue_total DESC;""",
        ("product_group", "overdue_total", "share_pct"),
    ),
    ReferenceCase(
        "STR-03",
        "structure",
        DATASET_MAIN,
        "Покажи структуру количества договоров по статусам",
        """SELECT c_10 AS status,
       COUNT(*) AS contract_count,
       ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM ds_bench01_t1), 2) AS share_pct
FROM ds_bench01_t1
GROUP BY c_10
ORDER BY contract_count DESC;""",
        ("status", "contract_count", "share_pct"),
    ),
    ReferenceCase(
        "STR-04",
        "structure",
        DATASET_MAIN,
        "Покажи структуру платежей по сегментам клиентов",
        """SELECT t1.c_2 AS client_segment,
       SUM(t2.c_4) AS paid_total,
       ROUND(100.0 * SUM(t2.c_4) / (SELECT SUM(c_4) FROM ds_bench01_t2), 2) AS share_pct
FROM ds_bench01_t2 AS t2
JOIN ds_bench01_t1 AS t1 ON t1.c_1 = t2.c_1
GROUP BY t1.c_2
ORDER BY paid_total DESC;""",
        ("client_segment", "paid_total", "share_pct"),
    ),
)

#: Демонстрационные вопросы для второго датасета (data-model.md §6.3).
CARDS_QUESTIONS_MD: Final[str] = """# Демонстрационные вопросы для второго датасета

Датасет: `cards_acquiring.xlsx` (`bench03`), схема не пересекается с основным датасетом.
Вопросы для ручной проверки US7 (data-model.md §6.3).

1. **Структура.** «Покажи структуру операций по платёжным системам».
2. **Динамика.** «Покажи динамику комиссии по месяцам».
3. **Сравнение.** «Сравни одобренные и отклонённые операции по сумме».
"""


def reference_sql_sha256(sql: str) -> str:
    """Хеш эталонного SQL: фиксирует текст запроса в эталоне (benchmark-contracts §4)."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def fixture_sha256(path: Path) -> str:
    """SHA-256 файла фикстуры: защита от подгонки данных под эталон."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- Импорт фикстур и исполнение эталонов ------------------------------------


def _prepare_storage(fixtures: dict[str, Path]) -> tuple[Settings, Any]:
    """Готовит временное хранилище и импортирует в него фикстуры.

    Используется временный каталог, а не подкаталог репозитория: эталоны материализуются из
    «чистого» импорта, а рабочие файлы не должны появляться в дереве проекта (``git status``
    обязан оставаться чистым — критерий T092). Вызывающий код обязан закрыть менеджер
    контекста после материализации эталонов.

    Returns:
        Пару «настройки хранилища» и временный каталог, удерживающий его от удаления.
    """
    import tempfile

    handle = tempfile.TemporaryDirectory(prefix="bench-fixtures-")
    settings = init_storage(Settings.from_storage_dir(Path(handle.name) / "storage"))
    importer = Importer(settings)
    for dataset_id, path in fixtures.items():
        result = importer.run(
            ImportRequest(
                user_id=BENCH_USER,
                file_bytes=path.read_bytes(),
                source_filename=path.name,
                display_name=path.stem,
                dataset_id=dataset_id,
            )
        )
        if not result.ok:
            raise RuntimeError(
                f"импорт фикстуры {path.name} отклонён: "
                + "; ".join(error.message for error in result.errors)
            )
    return settings, handle


def execute_reference(
    settings: Settings, sql: str, *, table_columns: dict[str, set[str]]
) -> tuple[list[str], list[list[Any]]]:
    """Исполняет эталонный SQL через read-only ``DatasetReader`` (T018, §7.1 п.1).

    Эталоны не пишутся руками: числа берутся из фактического исполнения запроса в режиме
    «только чтение», поэтому расхождение фикстуры и эталона невозможно по построению.
    """
    with DatasetReader(settings, table_columns) as connection:
        cursor = connection.execute(sql)
        columns = [description[0] for description in cursor.description or []]
        rows = [list(row) for row in cursor.fetchall()]
    return columns, rows


def _allowed_columns(settings: Settings, dataset_id: str) -> dict[str, set[str]]:
    """Белый список таблиц и колонок датасета для read-only соединения.

    Схема берётся из ``meta.db`` (единственный источник имён, R-1), а не из литералов:
    генератор эталонов обязан видеть ровно те таблицы, что создал импорт.
    """
    import sqlite3

    from data_layer.db import ROW_ID_COLUMN

    allowed: dict[str, set[str]] = {}
    meta = sqlite3.connect(str(settings.meta_db_path))
    meta.row_factory = sqlite3.Row
    try:
        rows = meta.execute(
            "SELECT t.physical_name AS physical_name, c.physical_name AS column_name "
            "FROM dataset_table t JOIN dataset_column c ON c.table_id = t.table_id "
            "WHERE t.dataset_id = ? AND t.is_usable = 1",
            (dataset_id,),
        ).fetchall()
    finally:
        meta.close()

    for row in rows:
        allowed.setdefault(str(row["physical_name"]), {ROW_ID_COLUMN}).add(
            str(row["column_name"])
        )
    return allowed


def materialize_expected(
    *,
    settings: Settings,
    main_fixture: Path,
    expected_dir: Path,
    regenerate: bool,
) -> list[str]:
    """Записывает ``benchmarks/expected/<case_id>.json`` для всех 12 кейсов.

    Без ``--regenerate`` существующие эталоны не перезаписываются: сначала сверяется
    ``fixture_sha256``. Расхождение означает, что фикстура изменилась без перегенерации
    эталонов, — это ошибка, а не повод молча обновить числа (benchmark-contracts §4).
    """
    expected_dir.mkdir(parents=True, exist_ok=True)
    fixture_hash = fixture_sha256(main_fixture)
    allowed = _allowed_columns(settings, DATASET_MAIN)
    written: list[str] = []
    mismatches: list[str] = []

    for case in REFERENCE_CASES:
        target = expected_dir / f"{case.case_id}.json"
        if target.exists() and not regenerate:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if existing.get("fixture_sha256") != fixture_hash:
                mismatches.append(case.case_id)
            continue

        columns, rows = execute_reference(settings, case.reference_sql, table_columns=allowed)
        payload = {
            "case_id": case.case_id,
            "fixture_sha256": fixture_hash,
            "columns": columns,
            "rows": rows,
            "generated_at": GENERATED_AT,
            "reference_sql_sha256": reference_sql_sha256(case.reference_sql),
        }
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        written.append(case.case_id)

    if mismatches:
        raise RuntimeError(
            "фикстура изменилась, а эталоны не перегенерированы для кейсов: "
            + ", ".join(mismatches)
            + "; запустите с флагом --regenerate"
        )
    return written


# ===========================================================================
# 6. Точка входа
# ===========================================================================


def generate_fixtures(fixtures_dir: Path = FIXTURES_DIR) -> dict[str, Path]:
    """Создаёт три ``.xlsx`` и файл с вопросами для второго датасета."""
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)

    contracts = generate_contracts(rng)
    contract_headers, contract_data = contract_rows(contracts)
    payment_headers, payment_data = generate_payments(rng, contracts)
    product_headers, product_data = products_rows()

    main_book = build_workbook(
        [
            ("Кредитные договоры", contract_headers, contract_data),
            ("Платежи и просрочка", payment_headers, payment_data),
            ("Справочник продуктов", product_headers, product_data),
        ]
    )
    main_path = fixtures_dir / "credit_portfolio.xlsx"
    main_path.write_bytes(workbook_bytes(main_book))

    corrupted_contracts, corrupted_payments = corrupt_sheets(
        rng, contract_headers, contract_data, payment_headers, payment_data, CorruptionPlan()
    )
    corrupted_book = build_workbook(
        [
            ("Кредитные договоры", contract_headers, corrupted_contracts),
            ("Платежи и просрочка", payment_headers, corrupted_payments),
            ("Справочник продуктов", product_headers, product_data),
        ]
    )
    corrupted_path = fixtures_dir / "credit_portfolio_corrupted.xlsx"
    corrupted_path.write_bytes(workbook_bytes(corrupted_book))

    cards_book = build_workbook(generate_cards_sheets(rng))
    cards_path = fixtures_dir / "cards_acquiring.xlsx"
    cards_path.write_bytes(workbook_bytes(cards_book))

    (fixtures_dir / "expected_cards_questions.md").write_text(CARDS_QUESTIONS_MD, encoding="utf-8")

    return {
        DATASET_MAIN: main_path,
        DATASET_CORRUPTED: corrupted_path,
        DATASET_CARDS: cards_path,
    }


def _assert_no_shared_headers(paths: dict[str, Path]) -> None:
    """Проверяет, что схема второго датасета не пересекается с основным (SC-009)."""
    from openpyxl import load_workbook

    def headers(file_path: Path) -> set[str]:
        book = load_workbook(file_path, read_only=True, data_only=True)
        found: set[str] = set()
        try:
            for name in book.sheetnames:
                sheet = book[name]
                for row in sheet.iter_rows(min_row=1, max_row=1, values_only=True):
                    found.update(str(value) for value in row if value is not None)
        finally:
            book.close()
        return found

    main_headers = headers(paths[DATASET_MAIN])
    cards_headers = headers(paths[DATASET_CARDS])
    overlap = main_headers & cards_headers
    if overlap:
        raise RuntimeError(
            "схемы bench01 и bench03 пересекаются: " + ", ".join(sorted(overlap))
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Генерация фикстур бенчмарка и материализация эталонов."
    )
    parser.add_argument(
        "--regenerate",
        action="store_true",
        help="перезаписать эталоны, даже если fixture_sha256 не совпадает",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=FIXTURES_DIR,
        help="каталог для .xlsx (по умолчанию benchmarks/fixtures)",
    )
    parser.add_argument(
        "--expected-dir",
        type=Path,
        default=EXPECTED_DIR,
        help="каталог эталонов (по умолчанию benchmarks/expected)",
    )
    args = parser.parse_args(argv)

    paths = generate_fixtures(args.fixtures_dir)
    _assert_no_shared_headers(paths)

    settings, storage_handle = _prepare_storage(paths)
    with storage_handle:
        written = materialize_expected(
            settings=settings,
            main_fixture=paths[DATASET_MAIN],
            expected_dir=args.expected_dir,
            regenerate=args.regenerate,
        )

    print("Фикстуры:")
    for dataset_id, path in paths.items():
        digest = fixture_sha256(path)
        size = path.stat().st_size
        print(f"  {dataset_id:8} {path.name:36} {size:>8} байт  sha256={digest[:16]}…")
    print(f"Эталоны: создано {len(written)}, всего {len(REFERENCE_CASES)} кейсов")
    if written:
        print("  обновлены: " + ", ".join(written))
    print("OK: фикстуры и эталоны готовы.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
