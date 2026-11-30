# Контракт инструментов

**Модули**: `tools/sql_validator.py`, `tools/sql_executor.py`, `tools/chart_builder.py`,
`tools/exporters/{csv_exporter,xlsx_exporter,pdf_exporter}.py`, `tools/schemas.py`
**Потребитель**: `agent/harness.py` (шаги 3 и 4), `data_layer/card.py` (валидация метрик), `ui/`
**Требования**: CG-3, CG-7, FR-031…FR-038, FR-054…FR-057, SC-003

Инструменты — единственный путь к данным. Все они **чистые в смысле прав**: ничего не пишут в
`meta.db`, не изменяют `datasets.db`, не вызывают модель.

---

## 1. `sql_validator` — AST-валидация

### 1.1 Вход и выход

```python
class SqlValidationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: str = Field(min_length=1, max_length=20_000)
    user_id: str
    dataset_id: str
    purpose: Literal["agent_query", "metric_expression"] = "agent_query"

class ValidationSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[True] = True
    normalized_sql: str                     # sqlglot .sql(dialect="sqlite")
    referenced_tables: list[str]            # физические имена, включая CTE-разрешённые
    referenced_columns: list[str]           # "ds_bench01_t1.c_7"
    cte_names: list[str]
    is_aggregated: bool                     # есть GROUP BY или агрегат верхнего уровня
    has_order_by: bool

class ValidationFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[False] = False
    code: ValidationCode
    message: str                            # по-русски, для пользователя
    hint: str                               # для повторной генерации модели, без данных
    node_kind: str | None = None            # класс узла sqlglot, для диагностики
    position: tuple[int, int] | None = None

SqlValidationResult = Annotated[
    ValidationSuccess | ValidationFailure, Field(discriminator="ok")
]

ValidationCode = Literal[
    "EMPTY_STATEMENT",
    "MULTI_STATEMENT",
    "PARSE_ERROR",
    "NOT_A_SELECT",
    "FORBIDDEN_STATEMENT",
    "SYSTEM_TABLE",
    "TABLE_NOT_ALLOWED",
    "COLUMN_NOT_ALLOWED",
    "AMBIGUOUS_COLUMN",
    "SELECT_STAR_NOT_ALLOWED",
    "FORBIDDEN_FUNCTION",
    "SUBQUERY_WRITE",
]

def validate(request: SqlValidationRequest,
             schema: AllowedSchema) -> SqlValidationResult:
    """Семь проверок (research.md R7). Никогда не исполняет SQL и не ходит в БД.

    Raises:
        ValueError: если schema.dataset_id != request.dataset_id (дефект вызова, не отказ модели).
    """
```

### 1.2 Обязательная последовательность проверок

| # | Проверка | Код при провале |
|---|----------|-----------------|
| 1 | `sqlglot.parse(sql, read="sqlite")`, ровно 1 выражение | `EMPTY_STATEMENT`, `MULTI_STATEMENT`, `PARSE_ERROR` |
| 2 | корень — `exp.Select` (`WITH ... SELECT` допустим) | `NOT_A_SELECT` |
| 3 | `walk()`: нет `Insert/Update/Delete/Drop/Alter/Create/Command/Pragma/Attach/Detach/Transaction/Merge/TruncateTable` | `FORBIDDEN_STATEMENT` |
| 4 | таблица `sqlite_master`, `sqlite_schema`, `sqlite_temp_master` | `SYSTEM_TABLE` |
| 5 | каждый `exp.Table` — CTE этого запроса или физическая таблица из `AllowedSchema.tables` | `TABLE_NOT_ALLOWED` |
| 6 | каждая `exp.Column` — колонка разрешённой таблицы (с разыменованием алиасов и CTE) | `COLUMN_NOT_ALLOWED`, `AMBIGUOUS_COLUMN` |
| 7 | нет `exp.Star` / `COUNT(*)` разрешён (см. ниже), функция ∈ whitelist | `SELECT_STAR_NOT_ALLOWED`, `FORBIDDEN_FUNCTION` |

Уточнение по звёздочке: `COUNT(*)` допустим (не раскрывает колонки), `SELECT * ...` запрещён.
`SELECT t1.*` также запрещён.

### 1.3 Whitelist функций

```python
ALLOWED_FUNCTIONS = frozenset({
    "sum", "avg", "count", "min", "max", "total", "round", "abs", "coalesce",
    "nullif", "cast", "substr", "length", "trim", "lower", "upper",
    "strftime", "date", "julianday", "printf",
})
BLOCKED_FUNCTIONS = frozenset({
    "load_extension", "readfile", "writefile", "eval", "edit", "fts3_tokenizer",
})
```

Правило: функция вне `ALLOWED_FUNCTIONS` → `FORBIDDEN_FUNCTION`. Блокирующие функции дают
отдельный код и инцидент `forbidden_statement` (попытка выйти за пределы чтения).

### 1.4 Инварианты валидатора

- **V-1.** Валидатор не обращается к базе: схема приходит аргументом (`AllowedSchema`).
- **V-2.** Валидатор не содержит литералов физических имён и имён «человеческих» полей (CG-5).
- **V-3.** `hint` не содержит содержимого данных и не раскрывает имена чужих таблиц; допустимо
  «доступны таблицы активного датасета: 3» без перечисления при отказе по доступу.
- **V-4.** Отказ по проверке 5–6 при обращении к чужому датасету приводит к
  `incident(kind='cross_user_access')`, а не только к отказу.
- **V-5.** Валидатор детерминирован: одинаковый вход → одинаковый результат, без обращений к
  времени, случайности и сети.

---

## 2. `sql_executor` — read-only исполнение

```python
class SqlExecutionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: str                                # уже прошедший validate()
    user_id: str
    dataset_id: str
    max_rows: int = Field(default=500, ge=1, le=5_000)
    timeout_ms: int = Field(default=10_000, ge=100, le=60_000)

class SqlExecutionSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[True] = True
    columns: list[str]
    rows: list[tuple[CellValue, ...]]
    row_count: int
    truncated: bool                         # True, если строк больше max_rows
    elapsed_ms: int
    sql_sha256: str

class SqlExecutionFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[False] = False
    code: Literal[
        "NOT_VALIDATED",        # вызов без валидации — дефект кода, не пользователя
        "EXECUTION_ERROR",      # sqlite3.Error: нет колонки, синтаксис после нормализации
        "TIMEOUT",              # прервано progress_handler по timeout_ms
        "TOO_MANY_ROWS",        # результат превысил жёсткий предел курсора
        "READONLY_VIOLATION",   # сработал авторизатор/попытка записи
    ]
    message: str
    sqlite_error: str | None = None         # текст ошибки SQLite без данных
    elapsed_ms: int

SqlExecutionResult = Annotated[
    SqlExecutionSuccess | SqlExecutionFailure, Field(discriminator="ok")
]
```

### 2.1 Инварианты исполнения

| # | Инвариант |
|---|-----------|
| E-1 | Соединение открывается на запрос и закрывается в `finally`; транзакции не удерживаются |
| E-2 | `sql` обязан быть результатом `ValidationSuccess.normalized_sql`; повторная валидация перед исполнением обязательна (защита от подмены между шагами) |
| E-3 | Никакой параметр не позволяет передать путь к БД или соединение (S-3) |
| E-4 | `set_progress_handler` прерывает запрос по `timeout_ms` **и** по дедлайну запроса (`remaining_ms`), передаваемому из harness |
| E-5 | `fetchmany(max_rows + 1)`; при получении лишней строки — `truncated=True`, лишняя строка не возвращается |
| E-6 | `READONLY_VIOLATION` всегда сопровождается инцидентом `forbidden_statement` |
| E-7 | Результат не кэшируется между запросами: изменений данных нет, но карточка может менять смысл |

### 2.2 Форматирование результата — не здесь

Исполнитель возвращает «сырые» значения. Приведение к единицам, округление для показа и подписи
столбцов делает `agent/render.py` (шаг 4) и `tools/chart_builder.py`. Это разделение сохраняет
принцип «числа не пересчитываются вне SQL»: рендер только форматирует.

---

## 3. `chart_builder` — визуализация

```python
class ChartRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: Literal["comparison", "dynamics", "structure"]
    columns: list[ResultColumn]              # из agent/render.py: имя, единица, decimals, kind
    rows: list[list[CellValue]]
    title: str
    period_label: str                        # «01.01.2025 – 30.06.2025» либо «6 месяцев 2025»
    filters_label: str                       # «валюта: RUB; сегмент: МСБ» либо «без фильтров»
    units_label: str                         # «руб.», «%», «шт.»
    preferred_type: Literal["line", "bar", "pie"] | None = None

class ChartSpec(BaseModel):
    """Сериализуемое описание графика: сохраняется в отчёт и в экспорт."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    chart_type: Literal["line", "bar", "pie"]
    title: str = Field(min_length=1)
    period_label: str = Field(min_length=1)
    filters_label: str = Field(min_length=1)
    units_label: str = Field(min_length=1)
    x_field: str
    y_fields: list[str] = Field(min_length=1)
    series_field: str | None = None
    decimals: int = Field(default=2, ge=0, le=6)
    notes: list[str] = []                    # «показаны первые 500 строк», «нет данных»

class ChartBuildResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    spec: ChartSpec | None = None
    error: Literal[
        "NO_NUMERIC_COLUMN",     # нечего строить
        "EMPTY_DATA",            # 0 строк → график-заглушка с notes
        "TOO_MANY_CATEGORIES",   # > 50 категорий для pie → переключение на bar
    ] | None = None

def build(request: ChartRequest) -> ChartBuildResult:
    """Детерминированный выбор типа и подписей. Не вызывает модель, не читает БД."""
```

### 3.1 Правила выбора типа (FR-036)

| Сценарий | Условие | Тип |
|----------|---------|-----|
| `dynamics` | ось X — дата или период | `line` |
| `structure` | ≤ 12 категорий, одна метрика | `pie` |
| `structure` | > 12 категорий или > 1 метрики | `bar` |
| `comparison` | ось X — категория или период | `bar` (grouped при > 1 метрике) |
| явное `preferred_type` от агента | допустимо, если не противоречит сценарию | как указано |

### 3.2 Обязательные подписи (CG-7)

`ChartSpec` не создаётся без всех четырёх подписей: `title`, `period_label`, `filters_label`,
`units_label`. Пустая строка → `ValidationError` (не «пустая подпись», а именно отказ построения).
Если фильтров нет, подпись содержит явное «без фильтров», а не пустоту.

### 3.3 Пустые данные

`EMPTY_DATA` возвращает `spec` с `notes=["нет данных за выбранный период"]` и пустым набором
точек: интерфейс показывает сообщение, а не пустую область (FR-038).

---

## 4. `exporters`

Общий контракт:

```python
class ExportRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: "ExportPayload"                # см. export-contracts.md
    format: Literal["csv", "xlsx", "pdf"]
    output_dir: Path

class ExportArtifact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format: Literal["csv", "xlsx", "pdf"]
    path: Path
    bytes_size: int
    media_type: str                          # text/csv, application/vnd.openxmlformats..., application/pdf
    degraded: bool = False                   # True, если изображение графика не встроено
    notes: list[str] = []

def export(request: ExportRequest) -> ExportArtifact:
    """Пишет файл и возвращает артефакт. Ничего не отправляет по сети."""
```

Требования к содержимому (FR-054…FR-057, SC-010):

| Формат | Обязательные элементы |
|--------|----------------------|
| CSV | заголовки с единицами в квадратных скобках; UTF-8 с BOM; `;`; числа в машинном формате `1234.56` |
| XLSX | листы «Результат», «Резюме» (Факты/Гипотезы), «Параметры» (период, фильтры, формулы, SQL), «График» |
| PDF | заголовок, параметры, график или фоллбэк, таблица (≤ 200 строк), «Факты», «Гипотезы» с меткой, карточка трассировки |

Инварианты:

- **X-1.** Экспорт не выполняет SQL и не обращается к LLM: работает только с `ExportPayload`.
- **X-2.** Имя файла: `<scenario>_<dataset_display_name>_<YYYYMMDD-HHMMSS>_<report_hash8>.<ext>`,
  санитизировано до `[A-Za-z0-9_.-]`.
- **X-3.** PDF-экспорт без встроенного шрифта DejaVu не начинается: попытка отрендерить кириллицу
  стандартным шрифтом даёт «кракозябры» — это дефект, а не деградация.
- **X-4.** Недоступность `kaleido` (или ошибка рендера PNG) → `degraded=True`, таблица данных
  графика + подпись «изображение недоступно»; документ остаётся полным (R12).
- **X-5.** Числа в экспорте совпадают с числами в ответе: рендер использует те же значения и те же
  `decimals`, токен-в-токен.

---

## 5. Связь контракта с требованиями

| Требование | Элемент контракта |
|------------|-------------------|
| CG-3, FR-062 | `validate`, `ValidationCode` |
| FR-033 | проверки 5–6 (таблицы и колонки) |
| FR-063 | `READONLY_VIOLATION` → инцидент |
| FR-031 | единственный путь вычислений — `sql_executor` |
| FR-036…FR-038 | `ChartRequest`/`ChartSpec`, §3.1–3.3 |
| FR-054…FR-057 | `export`, таблица содержимого |
| SC-003 | `TOO_MANY_ROWS`, `TIMEOUT`, `READONLY_VIOLATION` как проверяемые исходы |
| NFR-002 | `timeout_ms` и `remaining_ms` от harness |
