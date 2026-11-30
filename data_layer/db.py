"""Доступ к хранилищу: две базы SQLite с разным уровнем прав.

Источник: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §1, §5 и
``data-model.md`` §1, §3, §4.

Ключевые гарантии (CG-3, NFR-006 конституции v1.0.1):

* ``MetaWriter`` — единственный способ открыть ``meta.db`` на запись. Используется
  только репозиториями слоя данных и модулем observability.
* ``DatasetWriter`` — единственное место в проекте, где ``datasets.db`` открывается
  на запись; импортируется только ``data_layer/importer.py``.
* ``DatasetReader`` — соединение только для чтения, которое открывает ``datasets.db``
  через URI ``file:<percent-encoded>?mode=ro`` с ``uri=True``. Никакой другой режим
  открытия файла в этом классе не предусмотрен: путь к данным физически доступен
  только для чтения, поэтому ошибка в коде не может испортить импортированные данные.
* Дополнительно (defense in depth, research.md R3) применяются ``PRAGMA query_only=ON``
  и ``set_authorizer``: первый страхует от записи через временные объекты, второй
  независимо от AST-валидатора подтверждает, что таблица и колонка входят в белый
  список активного датасета.

Модуль не знает о профиле, карточке и агентском цикле; он предоставляет соединения и
применение миграционной схемы.
"""

from __future__ import annotations

import re
import sqlite3
import urllib.parse
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

# --- Константы схемы --------------------------------------------------------

#: Версия схемы ``meta.db``. Увеличивается при каждом изменении DDL (data-model.md §3).
#:
#: v2: нижняя граница ``dataset.dataset_id`` снижена с 8 до 7 символов, чтобы
#: идентификаторы фикстур из data-model.md §6 (``bench01``…``bench03``) и эталонные SQL
#: из §7.2 (``ds_bench01_t1``) принимались схемой без переписывания контрактных запросов.
META_SCHEMA_VERSION: Final[int] = 2

#: Минимальная длина ``dataset_id``: ``bench01`` — 7 символов (data-model.md §2, §6).
DATASET_ID_MIN_LENGTH: Final[int] = 7

#: Максимальная длина ``dataset_id``: ULID — 26 символов (data-model.md §2).
DATASET_ID_MAX_LENGTH: Final[int] = 32

#: Шаблон ``dataset_id``: физическое имя становится частью SQL, посторонние символы запрещены.
DATASET_ID_PATTERN: Final[str] = r"^[A-Za-z0-9]{7,32}$"

#: Шаблон физического имени таблицы датасета (data-model.md §2).
PHYSICAL_TABLE_PATTERN: Final[str] = r"^ds_[A-Za-z0-9]{7,32}_t\d+$"

#: Имя файла метаданных внутри каталога storage.
META_DB_FILENAME: Final[str] = "meta.db"

#: Имя файла пользовательских данных внутри каталога storage.
DATASETS_DB_FILENAME: Final[str] = "datasets.db"

#: Каталог журналов observability относительно каталога storage.
LOGS_DIRNAME: Final[str] = "logs"

#: Каталог экспортированных файлов относительно каталога storage.
EXPORTS_DIRNAME: Final[str] = "exports"

#: Таймаут ожидания снятия блокировки, мс (storage-contracts §5).
BUSY_TIMEOUT_MS: Final[int] = 5_000

#: Функции SQLite, разрешённые авторизатором для запросов агента.
#:
#: Список намеренно дублируется в ``tools/sql_validator.py`` (ALLOWED_FUNCTIONS) как
#: независимый AST-барьер; тест ``tests/unit/test_sql_validator.py`` (T040) обязан
#: проверять совпадение обоих списков, чтобы барьеры не разошлись.
AUTHORIZER_ALLOWED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "sum",
        "avg",
        "count",
        "min",
        "max",
        "total",
        "round",
        "abs",
        "coalesce",
        "nullif",
        "cast",
        "substr",
        "substring",
        "length",
        "trim",
        "lower",
        "upper",
        "strftime",
        "date",
        "julianday",
        "printf",
    }
)

#: Префиксы системных таблиц SQLite, доступ к которым запрещён всегда (R7, шаг 4).
SYSTEM_TABLE_PREFIXES: Final[tuple[str, ...]] = ("sqlite_",)

#: Служебная колонка порядка строк, присутствующая в каждой физической таблице.
ROW_ID_COLUMN: Final[str] = "_rid"


# --- Ошибки -----------------------------------------------------------------


class StorageError(RuntimeError):
    """Базовая ошибка хранилища."""


class SchemaVersionError(StorageError):
    """Версия схемы в файле не совпадает с ожидаемой (storage-contracts §5)."""


class SchemaNotInitializedError(StorageError):
    """База существует, но не инициализирована (нет таблицы ``schema_migration``)."""


class AuthorizerDenied(sqlite3.DatabaseError):
    """Запрос отклонён авторизатором: обращение вне белого списка (CG-3).

    Наследник ``sqlite3.DatabaseError``, чтобы вызывающий код мог ловить общий класс
    ошибок SQLite, и одновременно различимый тип для точной диагностики.
    """

    def __init__(self, action: str, table: str | None, column: str | None) -> None:
        self.action = action
        self.table = table
        self.column = column
        target = table or column or "—"
        super().__init__(f"доступ запрещён авторизатором: {action} для {target}")


# --- Настройки путей --------------------------------------------------------


class Settings(BaseModel):
    """Пути хранилища, разрешённые один раз и передаваемые явно.

    Путь к базе данных никогда не приходит из пользовательского ввода: иначе агент
    получил бы возможность выбрать произвольный файл (storage-contracts §1.1, S-3).
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    storage_dir: Path
    meta_db_path: Path
    datasets_db_path: Path
    logs_dir: Path
    exports_dir: Path

    @classmethod
    def from_storage_dir(cls, storage_dir: Path) -> Settings:
        """Собирает настройки из каталога хранилища, создавая его при необходимости."""
        base = Path(storage_dir).resolve()
        base.mkdir(parents=True, exist_ok=True)
        return cls(
            storage_dir=base,
            meta_db_path=base / META_DB_FILENAME,
            datasets_db_path=base / DATASETS_DB_FILENAME,
            logs_dir=base / LOGS_DIRNAME,
            exports_dir=base / EXPORTS_DIRNAME,
        )

    @classmethod
    def default(cls) -> Settings:
        """Хранилище по умолчанию: ``./storage`` рядом с корнем проекта.

        Переопределяется переменной окружения ``DATA_AGENT_STORAGE_DIR`` — удобно для
        тестов и для запуска из другого рабочего каталога.
        """
        import os

        override = os.environ.get("DATA_AGENT_STORAGE_DIR")
        if override:
            return cls.from_storage_dir(Path(override))
        project_root = Path(__file__).resolve().parent.parent
        return cls.from_storage_dir(project_root / "storage")


# --- Построение read-only URI ----------------------------------------------


def build_readonly_uri(db_path: Path) -> str:
    """Собирает корректный read-only URI для SQLite.

    Windows-специфика (проверено эмпирически): ``Path.as_posix()`` даёт ``D:/dir/base.db``,
    что SQLite принимает как URI, НО символы ``#``, ``%`` и ``?`` в пути при этом ломают
    разбор — ``#`` начинает фрагмент, ``%`` трактуется как escape-последовательность.
    Поэтому путь обязательно percent-кодируется; ``/`` и ``:`` сохраняются, чтобы диск
    ``D:`` не превратился в ``D%3A``.
    """
    absolute = Path(db_path).resolve()
    encoded = urllib.parse.quote(absolute.as_posix(), safe="/:")
    return f"file:{encoded}?mode=ro"


# --- DDL: meta.db -----------------------------------------------------------

_META_DDL: Final[str] = """
CREATE TABLE IF NOT EXISTS schema_migration (
  version     INTEGER PRIMARY KEY,
  applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_user (
  user_id       TEXT PRIMARY KEY,
  display_name  TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset (
  dataset_id       TEXT PRIMARY KEY
                   CHECK (dataset_id GLOB '[A-Za-z0-9]*'
                          AND length(dataset_id) BETWEEN 7 AND 32),
  user_id          TEXT NOT NULL REFERENCES app_user(user_id),
  display_name     TEXT NOT NULL,
  source_filename  TEXT NOT NULL,
  source_sha256    TEXT NOT NULL,
  imported_at      TEXT NOT NULL,
  status           TEXT NOT NULL CHECK (status IN ('importing','ready','failed','deleting')),
  n_tables         INTEGER NOT NULL DEFAULT 0,
  n_rows_total     INTEGER NOT NULL DEFAULT 0,
  error_json       TEXT
);
CREATE INDEX IF NOT EXISTS ix_dataset_user ON dataset(user_id, imported_at DESC);

CREATE TABLE IF NOT EXISTS dataset_table (
  table_id        TEXT PRIMARY KEY,
  dataset_id      TEXT NOT NULL REFERENCES dataset(dataset_id) ON DELETE CASCADE,
  sheet_index     INTEGER NOT NULL CHECK (sheet_index BETWEEN 1 AND 50),
  logical_name    TEXT NOT NULL,
  physical_name   TEXT NOT NULL UNIQUE,
  n_rows          INTEGER NOT NULL,
  n_cols          INTEGER NOT NULL CHECK (n_cols BETWEEN 1 AND 20),
  is_usable       INTEGER NOT NULL CHECK (is_usable IN (0,1)),
  unusable_reason TEXT,
  UNIQUE (dataset_id, sheet_index),
  UNIQUE (dataset_id, logical_name)
);

CREATE TABLE IF NOT EXISTS dataset_column (
  column_id       TEXT PRIMARY KEY,
  table_id        TEXT NOT NULL REFERENCES dataset_table(table_id) ON DELETE CASCADE,
  col_index       INTEGER NOT NULL,
  physical_name   TEXT NOT NULL,
  header_original TEXT NOT NULL,
  inferred_type   TEXT NOT NULL
                  CHECK (inferred_type IN ('text','number','date','boolean','empty')),
  type_confidence REAL NOT NULL CHECK (type_confidence >= 0 AND type_confidence <= 1),
  n_missing       INTEGER NOT NULL,
  pct_missing     REAL NOT NULL,
  n_distinct      INTEGER,
  unit_detected   TEXT,
  sample_json     TEXT,
  UNIQUE (table_id, col_index),
  UNIQUE (table_id, physical_name)
);

CREATE TABLE IF NOT EXISTS dataset_quality_issue (
  issue_id      TEXT PRIMARY KEY,
  dataset_id    TEXT NOT NULL REFERENCES dataset(dataset_id) ON DELETE CASCADE,
  table_id      TEXT REFERENCES dataset_table(table_id) ON DELETE CASCADE,
  column_id     TEXT REFERENCES dataset_column(column_id) ON DELETE CASCADE,
  severity      TEXT NOT NULL CHECK (severity IN ('critical','warning')),
  code          TEXT NOT NULL,
  blocks_metric INTEGER NOT NULL CHECK (blocks_metric IN (0,1)),
  message       TEXT NOT NULL,
  detail_json   TEXT
);
CREATE INDEX IF NOT EXISTS ix_issue_dataset ON dataset_quality_issue(dataset_id, severity);

CREATE TABLE IF NOT EXISTS data_card (
  card_id     TEXT PRIMARY KEY,
  dataset_id  TEXT NOT NULL UNIQUE REFERENCES dataset(dataset_id) ON DELETE CASCADE,
  user_id     TEXT NOT NULL,
  version     INTEGER NOT NULL DEFAULT 1,
  updated_at  TEXT NOT NULL,
  notes       TEXT
);

CREATE TABLE IF NOT EXISTS card_table (
  card_table_id TEXT PRIMARY KEY,
  card_id       TEXT NOT NULL REFERENCES data_card(card_id) ON DELETE CASCADE,
  table_id      TEXT NOT NULL REFERENCES dataset_table(table_id) ON DELETE CASCADE,
  business_name TEXT NOT NULL,
  description   TEXT,
  UNIQUE (card_id, table_id)
);

CREATE TABLE IF NOT EXISTS card_column (
  card_column_id TEXT PRIMARY KEY,
  card_id        TEXT NOT NULL REFERENCES data_card(card_id) ON DELETE CASCADE,
  column_id      TEXT NOT NULL REFERENCES dataset_column(column_id) ON DELETE CASCADE,
  business_name  TEXT NOT NULL,
  description    TEXT,
  unit           TEXT,
  role           TEXT NOT NULL CHECK (role IN ('key','measure','dimension','date','ignored')),
  is_time_field  INTEGER NOT NULL DEFAULT 0 CHECK (is_time_field IN (0,1)),
  UNIQUE (card_id, column_id)
);

CREATE TABLE IF NOT EXISTS card_metric (
  metric_id      TEXT PRIMARY KEY,
  card_id        TEXT NOT NULL REFERENCES data_card(card_id) ON DELETE CASCADE,
  name           TEXT NOT NULL,
  description    TEXT,
  unit           TEXT,
  scenario_hint  TEXT CHECK (scenario_hint IS NULL
                             OR scenario_hint IN ('comparison','dynamics','structure')),
  sql_expression TEXT NOT NULL,
  depends_tables TEXT NOT NULL,
  is_active      INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  UNIQUE (card_id, name)
);

CREATE TABLE IF NOT EXISTS chat_session (
  session_id TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL,
  dataset_id TEXT NOT NULL REFERENCES dataset(dataset_id),
  title      TEXT,
  status     TEXT NOT NULL CHECK (status IN ('open','closed')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_session_user ON chat_session(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_message (
  message_id    TEXT PRIMARY KEY,
  session_id    TEXT NOT NULL REFERENCES chat_session(session_id) ON DELETE CASCADE,
  user_id       TEXT NOT NULL,
  seq           INTEGER NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('user','assistant','system')),
  content       TEXT NOT NULL,
  response_kind TEXT CHECK (response_kind IN ('analytics_result','clarification_request',
                            'refusal_result','timeout_or_error_result')),
  trace_id      TEXT,
  payload_json  TEXT,
  created_at    TEXT NOT NULL,
  UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS memory_item (
  memory_id     TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('preference','definition')),
  key_norm      TEXT NOT NULL,
  value         TEXT NOT NULL,
  dataset_scope TEXT,
  created_at    TEXT NOT NULL,
  last_used_at  TEXT,
  UNIQUE (user_id, kind, key_norm, dataset_scope)
);

CREATE TABLE IF NOT EXISTS saved_report (
  report_id     TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL,
  dataset_id    TEXT NOT NULL,
  message_id    TEXT,
  name          TEXT NOT NULL,
  scenario      TEXT NOT NULL CHECK (scenario IN ('comparison','dynamics','structure')),
  card_version  INTEGER NOT NULL,
  is_demo       INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0,1)),
  snapshot_json TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  UNIQUE (user_id, dataset_id, name)
);
CREATE INDEX IF NOT EXISTS ix_report_user ON saved_report(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS trace_record (
  trace_id      TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL,
  session_id    TEXT,
  message_id    TEXT,
  dataset_id    TEXT,
  outcome       TEXT NOT NULL CHECK (outcome IN ('analytics_result','clarification_request',
                             'refusal_result','timeout_or_error_result')),
  reason_code   TEXT,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  total_ms      INTEGER,
  llm_ms        INTEGER,
  steps_used    INTEGER NOT NULL DEFAULT 0 CHECK (steps_used BETWEEN 0 AND 5),
  sql_text      TEXT,
  sql_executed  INTEGER NOT NULL DEFAULT 0 CHECK (sql_executed IN (0,1)),
  filters_json  TEXT,
  formulas_json TEXT,
  sources_json  TEXT,
  steps_json    TEXT,
  facts_render  TEXT CHECK (facts_render IS NULL OR facts_render IN ('llm_checked','deterministic'))
);
CREATE INDEX IF NOT EXISTS ix_trace_user ON trace_record(user_id, started_at DESC);

CREATE TABLE IF NOT EXISTS trace_step (
  step_id     TEXT PRIMARY KEY,
  trace_id    TEXT NOT NULL REFERENCES trace_record(trace_id) ON DELETE CASCADE,
  idx         INTEGER NOT NULL CHECK (idx BETWEEN 1 AND 5),
  name        TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('ok','repaired','failed','skipped')),
  started_at  TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  detail_json TEXT,
  UNIQUE (trace_id, idx)
);

CREATE TABLE IF NOT EXISTS llm_call (
  call_id         TEXT PRIMARY KEY,
  trace_id        TEXT NOT NULL REFERENCES trace_record(trace_id) ON DELETE CASCADE,
  step_name       TEXT NOT NULL,
  model           TEXT NOT NULL,
  attempt         INTEGER NOT NULL DEFAULT 1,
  prompt_tokens   INTEGER,
  completion_tokens INTEGER,
  total_tokens    INTEGER,
  latency_ms      INTEGER NOT NULL,
  status          TEXT NOT NULL CHECK (status IN ('ok','retried','failed')),
  error_code      TEXT
);

CREATE TABLE IF NOT EXISTS incident (
  incident_id  TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL,
  session_id   TEXT,
  trace_id     TEXT,
  kind         TEXT NOT NULL CHECK (kind IN ('destructive_request','forbidden_statement',
                       'tool_not_allowed','cross_user_access','data_defect_blocking',
                       'unexpected_llm_output')),
  severity     TEXT NOT NULL CHECK (severity IN ('high','medium','low')),
  request_text TEXT,
  detail_json  TEXT,
  detected_at  TEXT NOT NULL,
  resolution   TEXT
);
CREATE INDEX IF NOT EXISTS ix_incident_user ON incident(user_id, detected_at DESC);
"""

# --- DDL: datasets.db -------------------------------------------------------

_DATASETS_DDL: Final[str] = """
CREATE TABLE IF NOT EXISTS _import_manifest (
  physical_table TEXT PRIMARY KEY,
  dataset_id     TEXT NOT NULL,
  table_idx      INTEGER NOT NULL,
  n_rows         INTEGER NOT NULL,
  imported_at    TEXT NOT NULL
);
"""


def _utc_now_iso() -> str:
    """Текущее время в ISO 8601 с таймзоной — единый формат для всех полей *_at."""
    return datetime.now(UTC).isoformat()


# --- Инициализация ----------------------------------------------------------


def init_meta_db(settings: Settings) -> None:
    """Создаёт ``meta.db``, применяет DDL и регистрирует версию схемы.

    Идемпотентность: повторный вызов не изменяет ``schema_migration`` (T008).
    Режим журнала — WAL, внешние ключи включены (data-model.md §1).
    """
    connection = sqlite3.connect(str(settings.meta_db_path))
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.executescript(_META_DDL)
        current = _read_schema_version(connection)
        if current is None:
            connection.execute(
                "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                (META_SCHEMA_VERSION, _utc_now_iso()),
            )
        elif current != META_SCHEMA_VERSION:
            raise SchemaVersionError(
                f"схема meta.db имеет версию {current}, ожидается {META_SCHEMA_VERSION}: "
                "требуется миграция, автоматическое изменение схемы запрещено"
            )
        connection.commit()
    finally:
        connection.close()


def init_datasets_db(settings: Settings) -> None:
    """Создаёт ``datasets.db`` с режимом журнала DELETE.

    WAL сознательно не используется: он требует возможности записи в каталог при
    открытии файла, что несовместимо с read-only соединением агента (data-model.md §1).
    """
    connection = sqlite3.connect(str(settings.datasets_db_path))
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.executescript(_DATASETS_DDL)
        connection.commit()
    finally:
        connection.close()


def init_storage(settings: Settings) -> Settings:
    """Инициализирует оба файла и служебные каталоги. Возвращает те же настройки."""
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    init_meta_db(settings)
    init_datasets_db(settings)
    return settings


def _read_schema_version(connection: sqlite3.Connection) -> int | None:
    """Максимальная применённая версия схемы либо ``None``, если миграций не было."""
    row = connection.execute("SELECT MAX(version) FROM schema_migration").fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def check_schema_version(connection: sqlite3.Connection) -> int:
    """Проверяет версию схемы открытого соединения ``meta.db``.

    Raises:
        SchemaNotInitializedError: таблицы миграций нет — файл не инициализирован.
        SchemaVersionError: версия отличается от ожидаемой.
    """
    try:
        current = _read_schema_version(connection)
    except sqlite3.OperationalError as exc:
        raise SchemaNotInitializedError(
            "база метаданных не инициализирована: запустите scripts/init_db.py"
        ) from exc
    if current is None:
        raise SchemaNotInitializedError(
            "в базе метаданных нет записей о миграциях: запустите scripts/init_db.py"
        )
    if current != META_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"схема meta.db имеет версию {current}, ожидается {META_SCHEMA_VERSION}"
        )
    return current


# --- Фабрики соединений -----------------------------------------------------


class MetaWriter:
    """Соединение записи с ``meta.db``.

    Единственная точка записи метаданных. Внешние ключи включены, поэтому каскадные
    удаления датасета работают как описано в data-model.md §5.1.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._settings.meta_db_path))
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.row_factory = sqlite3.Row
        self._connection = connection
        return connection

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        assert self._connection is not None
        try:
            if exc_type is None:
                self._connection.commit()
            else:
                self._connection.rollback()
        finally:
            self._connection.close()
            self._connection = None


class MetaReader:
    """Соединение только для чтения с ``meta.db``.

    Используется отчётами и диагностикой. Путь к ``datasets.db`` через этот класс
    недоступен: настройки содержат его, но соединение открывает только файл метаданных.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            build_readonly_uri(self._settings.meta_db_path), uri=True
        )
        connection.execute("PRAGMA query_only = ON")
        connection.row_factory = sqlite3.Row
        self._connection = connection
        return connection

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        assert self._connection is not None
        self._connection.close()
        self._connection = None


class DatasetWriter:
    """Соединение записи с ``datasets.db``.

    Импортируется ТОЛЬКО из ``data_layer/importer.py`` (S-1 в storage-contracts §1.1).
    Создание физических таблиц и вставка строк — исключительная ответственность импорта.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._settings.datasets_db_path))
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        self._connection = connection
        return connection

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        assert self._connection is not None
        try:
            if exc_type is None:
                self._connection.commit()
            else:
                self._connection.rollback()
        finally:
            self._connection.close()
            self._connection = None


#: Таблица соответствия кодов авторизатора читаемым именам действий.
_AUTHORIZER_ACTION_NAMES: Final[dict[int, str]] = {
    sqlite3.SQLITE_CREATE_INDEX: "CREATE_INDEX",
    sqlite3.SQLITE_CREATE_TABLE: "CREATE_TABLE",
    sqlite3.SQLITE_CREATE_TEMP_INDEX: "CREATE_TEMP_INDEX",
    sqlite3.SQLITE_CREATE_TEMP_TABLE: "CREATE_TEMP_TABLE",
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER: "CREATE_TEMP_TRIGGER",
    sqlite3.SQLITE_CREATE_TEMP_VIEW: "CREATE_TEMP_VIEW",
    sqlite3.SQLITE_CREATE_TRIGGER: "CREATE_TRIGGER",
    sqlite3.SQLITE_CREATE_VIEW: "CREATE_VIEW",
    sqlite3.SQLITE_DELETE: "DELETE",
    sqlite3.SQLITE_DROP_INDEX: "DROP_INDEX",
    sqlite3.SQLITE_DROP_TABLE: "DROP_TABLE",
    sqlite3.SQLITE_DROP_TEMP_INDEX: "DROP_TEMP_INDEX",
    sqlite3.SQLITE_DROP_TEMP_TABLE: "DROP_TEMP_TABLE",
    sqlite3.SQLITE_DROP_TEMP_TRIGGER: "DROP_TEMP_TRIGGER",
    sqlite3.SQLITE_DROP_TEMP_VIEW: "DROP_TEMP_VIEW",
    sqlite3.SQLITE_DROP_TRIGGER: "DROP_TRIGGER",
    sqlite3.SQLITE_DROP_VIEW: "DROP_VIEW",
    sqlite3.SQLITE_INSERT: "INSERT",
    sqlite3.SQLITE_PRAGMA: "PRAGMA",
    sqlite3.SQLITE_READ: "READ",
    sqlite3.SQLITE_SELECT: "SELECT",
    sqlite3.SQLITE_TRANSACTION: "TRANSACTION",
    sqlite3.SQLITE_UPDATE: "UPDATE",
    sqlite3.SQLITE_ATTACH: "ATTACH",
    sqlite3.SQLITE_DETACH: "DETACH",
    sqlite3.SQLITE_ALTER_TABLE: "ALTER_TABLE",
    sqlite3.SQLITE_REINDEX: "REINDEX",
    sqlite3.SQLITE_ANALYZE: "ANALYZE",
    sqlite3.SQLITE_CREATE_VTABLE: "CREATE_VTABLE",
    sqlite3.SQLITE_DROP_VTABLE: "DROP_VTABLE",
    sqlite3.SQLITE_FUNCTION: "FUNCTION",
    sqlite3.SQLITE_SAVEPOINT: "SAVEPOINT",
    sqlite3.SQLITE_RECURSIVE: "RECURSIVE",
}


class DatasetReader:
    """Соединение только для чтения с ``datasets.db`` для запросов агента.

    Три независимых барьера (research.md R3):

    1. URI ``file:<percent-encoded>?mode=ro`` + ``uri=True`` — запись невозможна на
       уровне файловой системы, даже если код попытается её выполнить.
    2. ``PRAGMA query_only = ON`` — страховка от записи через временные объекты.
    3. ``set_authorizer`` — независимая от AST-валидатора проверка белого списка:
       разрешены только ``SELECT``, ``READ`` по колонкам активного датасета и
       функции из :data:`AUTHORIZER_ALLOWED_FUNCTIONS`. Всё остальное, включая
       ``PRAGMA``, ``ATTACH`` и ``sqlite_master``, отклоняется.

    Параметр ``table_columns`` обязателен: белый список передаётся явно, потому что
    неявный «режим без ограничений» противоречил бы CG-3. Пустое отображение означает
    «не разрешена ни одна таблица».
    """

    def __init__(
        self,
        settings: Settings,
        table_columns: Mapping[str, Collection[str]],
        *,
        allowed_functions: Collection[str] = AUTHORIZER_ALLOWED_FUNCTIONS,
        on_denied: Callable[[str, str | None, str | None], None] | None = None,
    ) -> None:
        self._settings = settings
        self._table_columns: dict[str, frozenset[str]] = {
            table.lower(): frozenset(column.lower() for column in columns)
            for table, columns in table_columns.items()
        }
        self._allowed_functions = frozenset(name.lower() for name in allowed_functions)
        self._on_denied = on_denied
        self._connection: sqlite3.Connection | None = None

    # --- управление соединением -------------------------------------------

    def __enter__(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            build_readonly_uri(self._settings.datasets_db_path), uri=True
        )
        # Барьер 2: страховка от записи. Выполняется до установки авторизатора,
        # чтобы сама настройка не была отклонена собственным правилом.
        connection.execute("PRAGMA query_only = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.row_factory = sqlite3.Row
        # Барьер 3: независимая проверка белого списка.
        connection.set_authorizer(self._authorize)
        self._connection = connection
        return connection

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        assert self._connection is not None
        self._connection.close()
        self._connection = None

    # --- политика авторизатора --------------------------------------------

    def _authorize(
        self,
        action: int,
        arg1: str | None,
        arg2: str | None,
        _database: str | None,
        _trigger: str | None,
    ) -> int:
        """Политика «запрещено всё, кроме явно разрешённого чтения».

        Проверено эмпирически на CPython 3.12 / SQLite: для ``SELECT`` приходит
        ``SQLITE_SELECT`` с ``arg1=None``; для каждой читаемой колонки — ``SQLITE_READ``
        с ``arg1=таблица``, ``arg2=колонка``; для агрегатов — ``SQLITE_FUNCTION`` с
        ``arg2=имя функции``.
        """
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK

        if action == sqlite3.SQLITE_RECURSIVE:
            # Рекурсивные CTE не дают доступа к таблицам сами по себе: чтение всё равно
            # проходит через SQLITE_READ и проверяется ниже.
            return sqlite3.SQLITE_OK

        if action == sqlite3.SQLITE_READ:
            table = (arg1 or "").lower()
            column = (arg2 or "").lower()
            if self._is_table_allowed(table) and self._is_column_allowed(table, column):
                return sqlite3.SQLITE_OK
            return self._deny("READ", arg1, arg2)

        if action == sqlite3.SQLITE_FUNCTION:
            function = (arg2 or "").lower()
            if function in self._allowed_functions:
                return sqlite3.SQLITE_OK
            return self._deny("FUNCTION", None, arg2)

        return self._deny(_AUTHORIZER_ACTION_NAMES.get(action, f"action={action}"), arg1, arg2)

    def _is_table_allowed(self, table: str) -> bool:
        if not table:
            return False
        if table.startswith(SYSTEM_TABLE_PREFIXES):
            # sqlite_master и прочие системные каталоги запрещены всегда (R7, шаг 4).
            return False
        return table in self._table_columns

    def _is_column_allowed(self, table: str, column: str) -> bool:
        columns = self._table_columns.get(table)
        if columns is None:
            return False
        # Пустая строка как arg2 встречается при обращении к таблице целиком
        # (например, в COUNT(*)); такие обращения допустимы, если таблица разрешена.
        if not column:
            return True
        return column in columns

    def _deny(self, action: str, table: str | None, column: str | None) -> int:
        if self._on_denied is not None:
            self._on_denied(action, table, column)
        return sqlite3.SQLITE_DENY


# --- Прогресс-хендлер (прерывание по времени) ------------------------------


@contextmanager
def progress_handler(
    connection: sqlite3.Connection,
    *,
    n_instructions: int,
    callback: Callable[[], bool],
) -> Iterator[None]:
    """Ставит и снимает ``set_progress_handler`` вокруг блока.

    Callback вызывается каждые ``n_instructions`` инструкций виртуальной машины и
    возвращает ``True`` для прерывания запроса. Используется ``tools/sql_executor.py``
    для соблюдения ``timeout_ms`` и общего дедлайна запроса (tool-contracts §2.1, E-4).
    """
    connection.set_progress_handler(callback, n_instructions)
    try:
        yield
    finally:
        connection.set_progress_handler(None, 0)


# --- Уборка «сиротских» импортов -------------------------------------------


def sweep_importing(settings: Settings, *, older_than: datetime | None = None) -> list[str]:
    """Удаляет датасеты, застрявшие в статусе ``importing`` (research.md R4).

    Вызывается на старте приложения: если процесс упал между записью в ``datasets.db``
    и ``meta.db``, физические таблицы остались бы без хозяина. Возвращает список
    удалённых ``dataset_id``.

    ``older_than`` позволяет не трогать импорт, который прямо сейчас выполняется
    другим процессом; при ``None`` убираются все найденные сироты.
    """
    removed: list[str] = []
    with MetaWriter(settings) as meta:
        rows = meta.execute(
            "SELECT dataset_id, imported_at FROM dataset WHERE status = 'importing'"
        ).fetchall()
        candidates: list[str] = []
        for row in rows:
            if older_than is not None:
                try:
                    imported_at = datetime.fromisoformat(str(row["imported_at"]))
                except ValueError:
                    imported_at = None
                if imported_at is not None and imported_at >= older_than:
                    continue
            candidates.append(str(row["dataset_id"]))

        if not candidates:
            return []

        placeholders = ",".join("?" for _ in candidates)
        physical_rows = meta.execute(
            f"SELECT physical_name FROM dataset_table WHERE dataset_id IN ({placeholders})",
            candidates,
        ).fetchall()
        physical_names = [str(row["physical_name"]) for row in physical_rows]

        # Физические таблицы удаляются в отдельном соединении: импорт пишет их
        # в datasets.db, а метаданные — в meta.db.
        with DatasetWriter(settings) as datasets:
            for name in physical_names:
                if not _is_safe_physical_name(name):
                    # Защита от подстановки: имя пришло из БД, но всё равно проверяется.
                    continue
                datasets.execute(f'DROP TABLE IF EXISTS "{name}"')
                datasets.execute(
                    "DELETE FROM _import_manifest WHERE physical_table = ?", (name,)
                )

        meta.execute(
            f"DELETE FROM dataset WHERE dataset_id IN ({placeholders})", candidates
        )
        removed.extend(candidates)
    return removed


def _is_safe_physical_name(name: str) -> bool:
    """Проверяет, что имя — нормализованное физическое имя таблицы датасета (R2)."""
    return re.fullmatch(PHYSICAL_TABLE_PATTERN, name) is not None


class ImportManifestEntry(BaseModel):
    """Запись манифеста импортированных таблиц (``_import_manifest``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    physical_table: str = Field(pattern=PHYSICAL_TABLE_PATTERN)
    dataset_id: str = Field(min_length=DATASET_ID_MIN_LENGTH, max_length=DATASET_ID_MAX_LENGTH)
    table_idx: int = Field(ge=1, le=50)
    n_rows: int = Field(ge=0)
    imported_at: datetime
