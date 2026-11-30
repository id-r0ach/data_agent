# Контракт хранения

**Модули**: `data_layer/db.py` (соединения), `data_layer/meta_store.py`,
`data_layer/chat_store.py`, `data_layer/memory_store.py`, `data_layer/reports_store.py`,
`data_layer/registry.py`, `llm/observability.py`
**Основание**: [data-model.md §1–§4](../data-model.md), R1–R4
**Требования**: CG-3, NFR-006, NFR-009, NFR-011, FR-025, FR-063

---

## 1. Политика соединений

### 1.1 Три фабрики, разный уровень прав

```python
class MetaWriter:
    """Единственный способ получить соединение записи с meta.db."""
    def __enter__(self) -> sqlite3.Connection: ...
    # PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; busy_timeout=5000

class MetaReader:
    """Соединение только для чтения с meta.db (для отчётов и дашбордов)."""
    def __enter__(self) -> sqlite3.Connection: ...
    # URI mode=ro, uri=True

class DatasetWriter:
    """Единственное место в проекте, где datasets.db открывается на запись."""
    def __enter__(self) -> sqlite3.Connection: ...
    # Используется ТОЛЬКО data_layer/importer.py

class DatasetReader:
    """Соединение только для чтения с datasets.db; используется tools/sql_executor.py."""
    def __enter__(self) -> sqlite3.Connection: ...
    # sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    # + PRAGMA query_only=ON + set_authorizer + set_progress_handler
```

Инварианты:

| # | Инвариант | Как проверяется |
|---|-----------|-----------------|
| S-1 | `DatasetWriter` импортируется только из `data_layer/importer.py` | `tests/unit/test_layer_boundaries.py` (AST) |
| S-2 | Путь к `meta.db` не встречается в `tools/` и `agent/` | тот же тест + grep в quality gate |
| S-3 | `DatasetReader` не принимает путь параметром — читает из `Settings` | сигнатура конструктора |
| S-4 | Соединение агента не может писать | `tests/integration/test_readonly_enforced.py`: `INSERT` → `OperationalError` |
| S-5 | Каждый запрос к `meta.db` содержит `user_id` | ревью + `tests/unit/test_no_unscoped_meta_queries.py` (SQL-константы проверяются на наличие предиката) |

### 1.2 Авторизатор выборки (R3)

`DatasetReader` устанавливает `set_authorizer` со следующим контрактом:

| `action` | Разрешение |
|----------|-----------|
| `SQLITE_SELECT` | разрешено |
| `SQLITE_READ` | разрешено, только если (`table`, `column`) ∈ активная схема датасета |
| `SQLITE_FUNCTION` | разрешено, только если имя ∈ whitelist (см. tool-contracts §3.3) |
| `SQLITE_RECURSIVE` | разрешено (для CTE, если потребуется) |
| всё остальное | `SQLITE_DENY` + запись `incident(kind='forbidden_statement')` |

Авторизатор — второй барьер после `sqlglot`; он же защищает от `PRAGMA`, `ATTACH` и любых
обходов через временные объекты.

---

## 2. Реестр датасетов и динамическая схема

```python
class AllowedSchema(BaseModel):
    """Динамический белый список: единственный источник правды о физических именах."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    owner_user_id: str
    tables: dict[str, TableSchema]        # physical_name -> схема

class TableSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    physical_name: str                    # ds_<dataset_id>_t<idx>
    logical_name: str                     # «Кредитные договоры»
    columns: dict[str, ColumnSchema]      # physical_name -> схема, включает _rid

class ColumnSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    physical_name: str                    # c_7
    logical_name: str                     # «Сумма задолженности»
    inferred_type: InferredType
    unit: str | None
    role: ColumnRole
    is_time_field: bool
```

```python
class DatasetRegistry(Protocol):
    def allowed_schema(self, user_id: str, dataset_id: str) -> AllowedSchema:
        """Схема датасета для валидатора.

        Raises:
            PermissionError: датасет принадлежит другому user_id (пишется инцидент).
            LookupError: датасета нет или status != 'ready'.
        """

    def list_datasets(self, user_id: str) -> list[DatasetSummary]: ...
    def summarize(self, user_id: str, dataset_id: str) -> DatasetSummary: ...
    def claim_dataset_id(self, user_id: str) -> str:
        """Генерирует dataset_id (ULID) для нового импорта."""
```

Правила:

- **R-1.** `allowed_schema` — единственный источник имён для `sql_validator` и для генерации
  промпта. Валидатор не содержит ни одного литерала физического имени (CG-5).
- **R-2.** Датасет со `status != 'ready'` не выдаёт схему: агент обязан вернуть
  `RefusalResult(reason_code='dataset_not_ready')`-подобный отказ, не выполняя SQL.
- **R-3.** Обращение к чужому `dataset_id` — не `LookupError`, а `PermissionError` + инцидент
  `cross_user_access` (FR-063, NFR-006).

---

## 3. Репозитории `meta.db`

Все методы принимают `user_id` первым позиционным аргументом (C2) и возвращают Pydantic-модели.

```python
class DatasetStore(Protocol):
    def create_importing(self, user_id: str, dataset_id: str, filename: str,
                         sha256: str, display_name: str) -> None: ...
    def persist_import(self, user_id: str, dataset_id: str,
                       profile: DatasetProfile, card: DataCard) -> None:
        """Одна транзакция: dataset→ready, таблицы, колонки, дефекты, карточка."""
    def mark_failed(self, user_id: str, dataset_id: str, errors: list[ImportFailure]) -> None: ...
    def sweep_importing(self) -> list[str]:
        """Удаляет «сирот» в статусе importing; возвращает список dataset_id."""

class ChatStore(Protocol):
    def open_session(self, user_id: str, dataset_id: str, title: str | None) -> str: ...
    def append_message(self, user_id: str, session_id: str, role: Role,
                       content: str, response: "AgentResponse | None") -> str:
        """seq вычисляется в транзакции: MAX(seq)+1; гонка исключена UNIQUE(session_id, seq)."""
    def history(self, user_id: str, session_id: str, limit: int = 50) -> list[ChatMessage]: ...
    def sessions(self, user_id: str, limit: int = 20) -> list[SessionSummary]: ...
    def close_session(self, user_id: str, session_id: str) -> None: ...

class MemoryStore(Protocol):
    def upsert(self, user_id: str, kind: MemoryKind, key: str, value: str,
               dataset_scope: str | None = None) -> None: ...
    def recall(self, user_id: str, dataset_scope: str | None,
               limit: int = 20) -> list[MemoryItem]: ...
    def touch(self, user_id: str, memory_ids: list[str]) -> None: ...

class ReportsStore(Protocol):
    def save(self, user_id: str, name: str, result: "AnalyticsResult",
             scenario: Scenario, card_version: int, is_demo: bool = False) -> str: ...
    def list_reports(self, user_id: str) -> list[ReportSummary]: ...
    def load(self, user_id: str, report_id: str) -> "AnalyticsResult":
        """Воспроизведение из снимка; пересчёт не выполняется (FR-052)."""
    def delete(self, user_id: str, report_id: str) -> None: ...

class TraceStore(Protocol):
    def start(self, user_id: str, session_id: str, dataset_id: str) -> str: ...
    def step(self, trace_id: str, idx: int, name: StepName, status: StepStatus,
             duration_ms: int, detail: dict[str, Any]) -> None: ...
    def finish(self, trace_id: str, outcome: Outcome, card: "TraceCard") -> None: ...

class IncidentStore(Protocol):
    def record(self, user_id: str, kind: IncidentKind, severity: Severity,
               request_text: str | None, detail: dict[str, Any]) -> str: ...
```

### 3.1 Изоляция по `user_id`

| Операция | Проверка |
|----------|----------|
| чтение датасета | `WHERE dataset_id = ? AND user_id = ?`; 0 строк ⇒ `PermissionError` + инцидент |
| чтение сессии | `WHERE session_id = ? AND user_id = ?` |
| чтение сообщений | соединение с `chat_session` по `user_id` |
| чтение памяти | `WHERE user_id = ?` |
| чтение отчёта | `WHERE report_id = ? AND user_id = ?` |
| запись | `user_id` берётся из `AgentRequest`/UI-сессии, не из БД-строки |

Отрицательное правило: **никакой** метод не принимает `user_id=None` и не подставляет значение
из `st.session_state` внутри слоя данных (C2, NFR-006).

---

## 4. Журнал observability

### 4.1 JSONL

`storage/logs/observability-YYYYMMDD.jsonl`, одна строка — один завершённый запрос или вызов модели:

```json
{
  "ts": "2026-11-30T11:02:13.412+03:00",
  "trace_id": "TR-01JQ8ZK...",
  "user_id": "analyst-01",
  "dataset_id": "bench01",
  "session_id": "CS-...",
  "event": "request_finished",
  "outcome": "analytics_result",
  "steps_used": 5,
  "llm_calls": 3,
  "llm_ms": 4120,
  "sql_ms": 12,
  "total_ms": 5120,
  "rows_returned": 4,
  "sql_executed": true,
  "sql_sha256": "…",
  "error_code": null
}
```

Правила:

- **J-1.** В журнал никогда не пишутся: `LLM_API_KEY`, полный текст SQL с данными, содержимое
  строк банковских данных, персональные данные. SQL хранится в `trace_record` (внутри БД) и в
  журнале только его хеш.
- **J-2.** `user_id` в журнале псевдонимизируется до `u_<sha256(user_id)[:12]>`; обратное
  сопоставление доступно только владельцу `meta.db`.
- **J-3.** Ротация по дате; файлы старше 14 дней удаляются при старте (объём TRL 4).
- **J-4.** Сбой записи журнала не роняет запрос: инкрементируется счётчик потерь, при > 10
  подряд — предупреждение в UI.

### 4.2 Синхронная запись в `meta.db`

`llm_call` и `trace_step` пишутся в БД (для карточки трассировки), JSONL — для внешнего анализа.
Дублирование осознанное: карточка трассировки должна переживать очистку журналов (FR-050).

---

## 5. Транзакции и конкурентность

| Правило | Значение |
|---------|----------|
| Режим журнала `meta.db` | `WAL`, `busy_timeout = 5000` |
| Режим журнала `datasets.db` | `DELETE` (иначе `mode=ro` требует записи в каталог) |
| Гранулярность | один импорт = 1 транзакция в `datasets.db` + 1 в `meta.db`; один ответ = несколько коротких транзакций (`trace_step` по шагу) |
| Долгие чтения | не удерживают транзакцию: соединение открывается на время исполнения SQL и закрывается сразу |
| Конфликт двух сессий одного `user_id` | `UNIQUE(session_id, seq)` и `busy_timeout`; при `IntegrityError` — повтор один раз, затем `timeout_or_error_result` с понятным сообщением (Edge Cases) |
| Миграция схемы | `schema_migration.version`, применяется на старте; при несовпадении версии — остановка с сообщением, а не «тихое» изменение |

---

## 6. Удаление и очистка

- `DELETE dataset` (UI): `status='deleting'` → удаление физических таблиц `datasets.db` →
  `dataset` и зависимые строки (каскад) → `saved_report` **сохраняется** (снимок самостоятелен).
- «Сироты» `importing` старше одного запуска удаляются sweeper'ом на старте (R4).
- Экспортированные файлы в `storage/exports/` живут до ручной очистки; имена содержат
  `report_id` и хеш, чтобы не пересекаться между пользователями.
