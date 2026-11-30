# Контракт слоя данных

**Модули**: `data_layer/importer.py`, `data_layer/profiler.py`, `data_layer/card.py`,
`data_layer/schemas.py`
**Потребители**: `ui/` (страницы «Данные», «Карточка данных»), `agent/` (профиль и карточка в
контекст), `benchmarks/`
**Требования**: FR-001…FR-020, R4, R5, R6

---

## 1. Импорт `.xlsx`

### 1.1 Запрос

```python
class ImportRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1, max_length=64)
    file_bytes: bytes                     # содержимое .xlsx, не путь
    source_filename: str                  # для отображения и отчёта
    display_name: str | None = None
    dataset_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{8,32}$")
    # dataset_id задаётся явно только фикстурами и тестами (data-model.md §2)
```

`file_bytes` вместо пути — осознанно: интерфейс не даёт слою данных доступ к файловой системе
пользователя, а тест может импортировать данные без временных файлов.

### 1.2 Результат

Имя `ImportFailure` выбрано намеренно: не перекрывает встроенное исключение Python `ImportError`
и подчёркивает, что это модель данных, а не исключение.

```python
class ImportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: Literal[
        "FILE_UNREADABLE",        # не zip/xlsx, повреждён, защищён паролем
        "NO_TABLES",              # нет ни одного листа с данными
        "COLUMN_LIMIT_EXCEEDED",  # > 20 столбцов
        "ROW_LIMIT_EXCEEDED",     # > 1 000 строк данных
        "EMPTY_SHEET",
        "UNREADABLE_HEADER",      # заголовки не восстанавливаются
        "UNSUPPORTED_CELL_VALUE", # формула без вычисленного значения в ключевом поле
        "FILE_TOO_LARGE",         # > 20 МБ
    ]
    message: str                          # по-русски, без трассировки стека
    sheet: str | None = None
    row_number: int | None = None
    column_name: str | None = None
    actual: str | None = None             # фактические значения (для лимитов)
    limit: str | None = None              # допустимый предел
    action: str                           # что сделать пользователю

class ImportResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    dataset_id: str | None = None
    profile: DatasetProfile | None = None
    errors: list[ImportFailure] = []
    warnings: list[str] = []

    @model_validator(mode="after")
    def _atomic_invariant(self) -> "ImportResult":
        # при ok=False не может быть ни dataset_id, ни profile (FR-004)
        if not self.ok and (self.dataset_id is not None or self.profile is not None):
            raise ValueError("неуспешный импорт не возвращает датасет")
        if self.ok and (self.dataset_id is None or self.profile is None):
            raise ValueError("успешный импорт обязан вернуть профиль")
        return self
```

### 1.3 Инварианты импорта

| # | Инвариант |
|---|-----------|
| I-1 | Парсинг и валидация целиком в памяти; запись начинается только при `ok=True` (R4, фаза 1) |
| I-2 | `ok=False` ⇒ в `meta.db` нет записи `dataset`, в `datasets.db` нет физических таблиц (компенсация + sweeper) |
| I-3 | Порядок листов сохраняется (`sheet_index` = 1..N), включая пустые листы (они получают `is_usable=0`) |
| I-4 | Для каждого листа ровно одна строка `dataset_table` и по одной `dataset_column` на столбец, включая пустые |
| I-5 | После успеха создаётся пустая `data_card` (`version=1`) с предзаполненными `role`: `date` для распознанных дат, `measure` для чисел, `dimension` для текста, `key` для полей с уникальными значениями |
| I-6 | `_rid` присутствует в каждой физической таблице и в динамическом списке колонок, но не показывается в интерфейсе карточки |
| I-7 | Повторная загрузка файла создаёт новый `dataset_id`; существующие датасеты и отчёты не изменяются (FR-011) |
| I-8 | Импорт не выполняет SQL, сформированный моделью; ни один путь импорта не вызывает `llm/` |

### 1.4 Поведение по ошибкам

- `COLUMN_LIMIT_EXCEEDED` / `ROW_LIMIT_EXCEEDED` — сообщение содержит `actual` и `limit`
  (`"21 столбец"`, `"20 столбцов"`), действие: «разделите файл или удалите лишние столбцы».
- Ошибки уровня листа не прерывают анализ остальных листов: отчёт содержит все найденные ошибки,
  чтобы пользователь исправил файл за один проход.
- Ошибка уровня файла (`FILE_UNREADABLE`, `FILE_TOO_LARGE`, `NO_TABLES`) — единственная в отчёте.

---

## 2. Профиль данных

```python
InferredType = Literal["text", "number", "date", "boolean", "empty"]
Severity = Literal["critical", "warning"]

class ColumnProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column_id: str
    table_id: str
    physical_name: str                    # c_<idx> | _rid
    header_original: str
    col_index: int
    inferred_type: InferredType
    type_confidence: float = Field(ge=0.0, le=1.0)
    n_missing: int = Field(ge=0)
    pct_missing: float = Field(ge=0.0, le=100.0)
    n_distinct: int | None = None
    unit_detected: str | None = None      # суффикс единицы, обнаруженный в значениях
    samples: list[str] = Field(default_factory=list)   # до 5 значений, обрезаны

class TableProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    table_id: str
    sheet_index: int = Field(ge=1)
    logical_name: str                     # исходное имя листа
    physical_name: str                    # ds_<dataset_id>_t<idx>
    n_rows: int = Field(ge=0)
    n_cols: int = Field(ge=0, le=20)
    is_usable: bool
    unusable_reason: str | None = None
    columns: list[ColumnProfile]

class QualityIssueCode(str, Enum):
    MISSING_IN_KEY_FIELD = "MISSING_IN_KEY_FIELD"
    EXACT_DUPLICATE_ROWS = "EXACT_DUPLICATE_ROWS"
    MIXED_UNITS_IN_COLUMN = "MIXED_UNITS_IN_COLUMN"
    TABLE_NOT_USABLE = "TABLE_NOT_USABLE"
    MINOR_MISSING = "MINOR_MISSING"
    AMBIGUOUS_DATE_FORMAT = "AMBIGUOUS_DATE_FORMAT"
    MIXED_TYPES = "MIXED_TYPES"
    SUSPICIOUS_VALUES = "SUSPICIOUS_VALUES"

class QualityIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str
    code: QualityIssueCode
    severity: Severity
    blocks_metric: bool
    message: str
    table_id: str | None = None
    column_id: str | None = None
    detail: dict[str, Any] = {}           # напр. {"duplicate_rows": 15, "pct_missing": 22.0}

class DatasetProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    user_id: str
    display_name: str
    source_filename: str
    imported_at: datetime
    n_rows_total: int
    tables: list[TableProfile]
    issues: list[QualityIssue]

    def blocking_columns(self) -> frozenset[str]:
        """column_id, расчёт по которым запрещён до уточнения/отказа (FR-059)."""

    def blocking_tables(self) -> frozenset[str]:
        """table_id с критическими дефектами уровня таблицы (дубликаты, непригодность)."""

    def column(self, column_id: str) -> ColumnProfile:
        """Lookup по идентификатору; KeyError превращается в ValueError на границе."""

    def agent_context(self, max_chars: int = 6_000) -> str:
        """Компактное текстовое представление профиля для контекста модели."""
```

### 2.1 Правила вычисления (R6)

| Показатель | Правило |
|-----------|---------|
| `inferred_type` | доля успешно разобранных значений: `number` / `date` / `boolean` при ≥ 0.95, иначе `text`; `empty` при 0 непустых |
| `type_confidence` | доля значений, соответствующих выбранному типу |
| `pct_missing` | `n_missing / n_rows * 100`, округление до 2 знаков |
| `n_missing` | пустая ячейка, `None`, `""`, `" "` |
| `unit_detected` | если ≥ 1 значение матчит `^\s*[-+]?[\d\s.,]+\s*([A-Za-zА-Яа-я]{2,8})\s*$` — наиболее частый суффикс |
| `duplicates` | `n_rows - count(distinct всех c_*)`; `_rid` исключается |
| `MIXED_UNITS_IN_COLUMN` | ≥ 2 различных `unit_detected`-суффикса в колонке **и** в датасете нет отдельной колонки-валюты/единицы с `role='dimension'`, по которой можно разделить |

Порог блокировки пропусков: `pct_missing > 5.0` при `role IN ('measure','date')`. Порог — константа
политики `MISSING_BLOCK_THRESHOLD_PCT = 5.0` в `data_layer/profiler.py`, не в конфигурации ядра.
`role` берётся из карточки; при первом импорте используется предзаполненная роль (I-5).

### 2.2 Инвариант «профиль не врёт»

- `sum(pct_missing)`, `n_rows`, `n_cols` для таблицы совпадают с фактическим содержимым хранилища
  на момент импорта; расхождение обнаруживается тестом `test_profile_matches_storage`.
- Профиль неизменяем: правка карточки меняет `role` (и, следовательно, пороги), но не значения
  `n_missing`/`type_confidence`. Пересчёт профиля — отдельная операция, меняющая `dataset.version`
  (в текущем объёме не реализуется; при изменении `role` HITL-проверка выполняется по актуальной
  роли).

---

## 3. Карточка данных (семантический слой)

```python
ColumnRole = Literal["key", "measure", "dimension", "date", "ignored"]

class TableSemantics(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    table_id: str
    business_name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)

class ColumnSemantics(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column_id: str
    business_name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)
    unit: str | None = Field(default=None, max_length=32)   # «руб.», «USD», «%», «шт.»
    role: ColumnRole
    is_time_field: bool = False

class MetricDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    metric_id: str
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2_000)
    unit: str | None = Field(default=None, max_length=32)
    scenario_hint: Literal["comparison", "dynamics", "structure"] | None = None
    sql_expression: str                   # агрегат без SELECT, только c_*/_rid активного датасета
    depends_tables: list[str] = Field(min_length=1)

class DataCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    dataset_id: str
    user_id: str
    version: int = Field(ge=1)
    updated_at: datetime
    tables: list[TableSemantics]
    columns: list[ColumnSemantics]
    metrics: list[MetricDefinition] = []

    def measure_columns(self) -> list[ColumnSemantics]:
        """Колонки с role='measure' — кандидаты в числовые метрики."""

    def time_columns(self) -> list[ColumnSemantics]:
        """Колонки с role='date' и is_time_field=True — доступные периоды."""

    def units_map(self) -> dict[str, str | None]:
        """column_id → единица измерения; используется форматтером и подписями графиков."""

    def agent_context(self, max_chars: int = 8_000) -> str:
        """Текст карточки для контекста модели: таблицы, колонки, метрики, единицы."""
```

### 3.1 Операции

| Операция | Вход | Выход | Инвариант |
|----------|------|-------|-----------|
| `CardService.load(user_id, dataset_id)` | — | `DataCard` | владелец датасета проверен, иначе `PermissionError` |
| `CardService.save(user_id, card)` | `DataCard` | `SaveCardResult` | `version` инкрементируется; `updated_at` обновляется; чужая карточка не сохраняется |
| `CardService.add_metric(...)` | метрика | `MetricSaveResult` | выражение прошло AST-валидацию (ниже) |
| `CardService.delete_metric(...)` | `metric_id` | `None` | удаление не влияет на сохранённые отчёты (FR-020) |
| `CardService.agent_context(...)` | — | `str` | всегда отражает последнюю версию (FR-018) |

```python
class SaveCardResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    card: DataCard | None = None
    errors: list[CardValidationError] = []

class CardValidationError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: Literal[
        "UNKNOWN_COLUMN",              # столбец не из этого датасета
        "DANGLING_REFERENCE",          # выражение ссылается на несуществующее поле
        "FORBIDDEN_EXPRESSION",        # не агрегат/содержит запрещённые узлы
        "DIVISION_BY_ZERO_RISK",       # потенциальный деление на константный 0
        "DUPLICATE_METRIC_NAME",
        "EMPTY_METRIC_NAME",
        "UNIT_TOO_LONG",
    ]
    message: str
    metric_name: str | None = None
    column_id: str | None = None
    hint: str | None = None
```

### 3.2 Валидация пользовательской метрики (FR-019, CG-3)

1. `sql_expression` не может содержать `;`, комментарии `--`/`/*`, и не может начинаться с
   `SELECT` (иначе это подзапрос с обходом моделью белого списка).
2. Выражение оборачивается: `SELECT <sql_expression> FROM <depends_tables[0]>` и передаётся в
   `tools.sql_validator.validate(...)` с той же схемой датасета.
3. Дополнительно: выражение обязано быть агрегатным или арифметикой над агрегатами (наличие
   `SUM`/`AVG`/`COUNT`/`MIN`/`MAX` либо арифметики над ними), иначе список метрик превращается в
   способ вытащить построчные данные в обход результата.
4. Допустимые функции в метриках — тот же whitelist, что для запросов (см. tool-contracts §3).
5. Ошибка валидации ⇒ метрика не сохраняется, карточка остаётся неизменной.

### 3.3 Передача карточки в контекст

- `agent/` получает `profile.agent_context()` и `card.agent_context()` **при каждом запросе**,
  из хранилища, а не из кэша процесса (FR-018).
- Размер контекста ограничен: профиль ≤ 6 000 символов (только используемые таблицы, топ-дефекты),
  карточка ≤ 8 000 символов. При превышении обрезаются описания, но **никогда** не обрезаются:
  имена колонок, единицы измерения, выражения метрик, коды критических дефектов.
- Карточка и профиль передаются в LLM как отдельные системные сообщения с явной маркировкой
  «источник истины о данных».

---

## 4. Связь контракта с требованиями

| Требование | Где реализуется контракт |
|------------|--------------------------|
| FR-001, FR-012 | `ImportRequest`, `ImportFailure.actual/limit` |
| FR-002 | `TableProfile.sheet_index`, `logical_name` |
| FR-003, FR-025 | обязательный `user_id` во всех операциях (C2) |
| FR-004 | `_atomic_invariant`, I-1/I-2 |
| FR-005 | `ImportResult.errors` с `action` |
| FR-006…FR-010 | `DatasetProfile`, `QualityIssue` |
| FR-013…FR-018 | `DataCard`, `CardService`, `agent_context` |
| FR-019 | `CardValidationError`, §3.2 |
| FR-020 | `saved_report.card_version` (data-model.md §3.4) |
