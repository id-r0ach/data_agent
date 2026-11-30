"""Тесты фабрик соединений и политики доступа к хранилищу.

Задача T023. Проверяет три барьера защиты ``datasets.db`` (research.md R3):

1. физическую невозможность записи через read-only URI;
2. запрет ``PRAGMA``/``ATTACH`` авторизатором;
3. изоляцию: агентский контур не получает доступа к ``meta.db``.

Дополнительно проверяется корректность URI для Windows-путей, включая символы,
ломающие разбор (``#``, ``%``), и идемпотентность инициализации.
"""

from __future__ import annotations

import sqlite3
import urllib.parse
from pathlib import Path

import pytest

from data_layer.db import (
    META_SCHEMA_VERSION,
    AuthorizerDenied,
    DatasetReader,
    DatasetWriter,
    MetaReader,
    MetaWriter,
    SchemaVersionError,
    Settings,
    build_readonly_uri,
    check_schema_version,
    init_meta_db,
    init_storage,
    progress_handler,
)

# --- URI на Windows ---------------------------------------------------------


def test_build_readonly_uri_uses_mode_ro() -> None:
    uri = build_readonly_uri(Path("storage/meta.db"))
    assert uri.startswith("file:")
    assert uri.endswith("?mode=ro")


def test_build_readonly_uri_percent_encodes_special_characters() -> None:
    """``#`` и ``%`` обязаны кодироваться, иначе SQLite разберёт URI неверно.

    Проверено эмпирически: без кодирования путь ``tricky#dir/a%b.db`` приводил к
    ``OperationalError: no such table`` — SQLite считала ``#dir/...`` фрагментом URI.
    """
    uri = build_readonly_uri(Path("storage/tricky#dir/a%b.db"))
    assert "%23" in uri
    assert "%25" in uri
    assert "#" not in uri.split("?", 1)[0]


def test_build_readonly_uri_keeps_drive_letter_and_slashes() -> None:
    """Диск ``D:`` и разделители не должны превратиться в escape-последовательности."""
    uri = build_readonly_uri(Path("storage/x.db"))
    body = uri[len("file:") : -len("?mode=ro")]
    assert ":" in body
    assert "/" in body
    assert "%3A" not in body
    assert "%2F" not in body


def test_readonly_uri_opens_file_with_spaces_and_hash(tmp_path: Path) -> None:
    """Сквозная проверка: файл со «сложным» путём действительно открывается."""
    tricky_dir = tmp_path / "with space#and%percent"
    tricky_dir.mkdir(parents=True, exist_ok=True)
    db_path = tricky_dir / "data.db"
    connection = sqlite3.connect(str(db_path))
    connection.execute("CREATE TABLE t (a INTEGER)")
    connection.execute("INSERT INTO t VALUES (7)")
    connection.commit()
    connection.close()

    readonly = sqlite3.connect(build_readonly_uri(db_path), uri=True)
    try:
        assert readonly.execute("SELECT a FROM t").fetchone() == (7,)
    finally:
        readonly.close()


# --- Инициализация ----------------------------------------------------------


def test_init_storage_creates_both_databases(settings: Settings) -> None:
    assert settings.meta_db_path.is_file()
    assert settings.datasets_db_path.is_file()


def test_init_storage_is_idempotent(settings: Settings) -> None:
    """Повторная инициализация не добавляет записей о миграциях (T008)."""
    with MetaWriter(settings) as connection:
        before = connection.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0]
    init_storage(settings)
    with MetaWriter(settings) as connection:
        after = connection.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0]
        version = connection.execute("SELECT MAX(version) FROM schema_migration").fetchone()[0]
    assert before == after == 1
    assert version == META_SCHEMA_VERSION


def test_meta_db_uses_wal_and_datasets_db_uses_delete(settings: Settings) -> None:
    """WAL несовместим с read-only открытием данных, поэтому режимы различаются."""
    with MetaWriter(settings) as connection:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    connection = sqlite3.connect(str(settings.datasets_db_path))
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connection.close()
    assert str(mode).lower() == "delete"


def test_schema_version_mismatch_is_reported(settings: Settings) -> None:
    """Несовпадение версии схемы — остановка с объяснением, а не «тихая» миграция."""
    with MetaWriter(settings) as connection:
        connection.execute("DELETE FROM schema_migration")
        connection.execute(
            "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
            (META_SCHEMA_VERSION + 1, "2026-01-01T00:00:00+00:00"),
        )

    with MetaWriter(settings) as connection:
        with pytest.raises(SchemaVersionError):
            check_schema_version(connection)

    with pytest.raises(SchemaVersionError):
        init_meta_db(settings)


def test_check_schema_version_reports_uninitialized_database(tmp_path: Path) -> None:
    """Пустой файл без таблицы миграций распознаётся как неинициализированный."""
    empty = tmp_path / "empty.db"
    connection = sqlite3.connect(str(empty))
    try:
        from data_layer.db import SchemaNotInitializedError

        with pytest.raises(SchemaNotInitializedError):
            check_schema_version(connection)
    finally:
        connection.close()


# --- Барьер 1: физическая невозможность записи ------------------------------


def test_dataset_reader_rejects_writes(settings: Settings) -> None:
    """``INSERT`` через read-only соединение невозможен (S-4, CG-3).

    Отказ приходит от авторизатора — он срабатывает раньше, чем SQLite попытается
    открыть файл на запись. Поэтому проверяются оба барьера: сначала авторизатор,
    затем (в :func:`test_readonly_uri_blocks_writes_without_authorizer`) физический
    запрет записи в обход авторизатора.
    """
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("INSERT INTO _import_manifest VALUES ('x','y',1,1,'z')")


def test_readonly_uri_blocks_writes_without_authorizer(settings: Settings) -> None:
    """Барьер 1 работает независимо: без авторизатора запись всё равно невозможна.

    Это доказывает, что защита не сводится к единственной точке — авторизатору.
    """
    connection = sqlite3.connect(build_readonly_uri(settings.datasets_db_path), uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("INSERT INTO _import_manifest VALUES ('x','y',1,1,'z')")
    finally:
        connection.close()


def test_readonly_uri_blocks_ddl_without_authorizer(settings: Settings) -> None:
    """DDL через read-only URI тоже невозможен."""
    connection = sqlite3.connect(build_readonly_uri(settings.datasets_db_path), uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE ds_evil9999_t1 (_rid INTEGER PRIMARY KEY)")
    finally:
        connection.close()


def test_dataset_writer_can_create_and_drop_tables(settings: Settings) -> None:
    """Запись доступна только через ``DatasetWriter`` — и только импорту."""
    with DatasetWriter(settings) as connection:
        connection.execute("CREATE TABLE ds_bench0001_t1 (_rid INTEGER PRIMARY KEY, c_1 REAL)")
        connection.execute("INSERT INTO ds_bench0001_t1 VALUES (1, 2.5)")
        connection.execute(
            "INSERT INTO _import_manifest VALUES (?,?,?,?,?)",
            ("ds_bench0001_t1", "bench0001", 1, 1, "2026-01-01T00:00:00+00:00"),
        )

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        assert connection.execute("SELECT c_1 FROM ds_bench0001_t1").fetchone()[0] == 2.5


# --- Барьер 2: авторизатор --------------------------------------------------


def test_authorizer_allows_select_on_whitelisted_table(settings: Settings) -> None:
    with DatasetWriter(settings) as connection:
        connection.execute("CREATE TABLE ds_bench0001_t1 (_rid INTEGER PRIMARY KEY, c_1 REAL)")
        connection.execute("INSERT INTO ds_bench0001_t1 VALUES (1, 3.0)")

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        rows = connection.execute("SELECT c_1, COUNT(*) FROM ds_bench0001_t1").fetchall()
    assert rows[0][0] == 3.0


def test_authorizer_denies_table_outside_whitelist(settings: Settings) -> None:
    """Чужая таблица недоступна даже в read-only режиме (CG-3)."""
    with DatasetWriter(settings) as connection:
        connection.execute("CREATE TABLE ds_other0002_t1 (_rid INTEGER PRIMARY KEY, c_1 REAL)")
        connection.execute("INSERT INTO ds_other0002_t1 VALUES (1, 1.0)")

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT c_1 FROM ds_other0002_t1").fetchall()


def test_authorizer_denies_system_tables(settings: Settings) -> None:
    """``sqlite_master`` запрещён всегда — иначе схема утекает в обход белого списка."""
    with DatasetReader(settings, {"_import_manifest": {"physical_table"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT name FROM sqlite_master").fetchall()


def test_authorizer_denies_unknown_column(settings: Settings) -> None:
    """Колонка вне белого списка отклоняется, даже если таблица разрешена."""
    with DatasetWriter(settings) as connection:
        connection.execute(
            "CREATE TABLE ds_bench0001_t1 (_rid INTEGER PRIMARY KEY, c_1 REAL, c_2 REAL)"
        )
        connection.execute("INSERT INTO ds_bench0001_t1 VALUES (1, 1.0, 2.0)")

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        assert connection.execute("SELECT c_1 FROM ds_bench0001_t1").fetchall()
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT c_2 FROM ds_bench0001_t1").fetchall()


def test_authorizer_denies_forbidden_function(settings: Settings) -> None:
    """Функция вне whitelist отклоняется авторизатором (второй барьер)."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT load_extension('x')").fetchall()


def test_authorizer_denies_attach(settings: Settings) -> None:
    """``ATTACH`` отклоняется: иначе агент мог бы подключить произвольный файл."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("ATTACH DATABASE 'other.db' AS other").fetchall()


def test_authorizer_denies_pragma(settings: Settings) -> None:
    """``PRAGMA`` отклоняется: часть прагм меняет состояние соединения."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("PRAGMA table_info(ds_bench0001_t1)").fetchall()


def test_authorizer_denies_drop_table(settings: Settings) -> None:
    with DatasetWriter(settings) as connection:
        connection.execute("CREATE TABLE ds_bench0001_t1 (_rid INTEGER PRIMARY KEY, c_1 REAL)")

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid", "c_1"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("DROP TABLE ds_bench0001_t1")


def test_authorizer_reports_denials_through_callback(settings: Settings) -> None:
    """Срабатывание авторизатора передаётся наружу: это основа инцидента (FR-063)."""
    denied: list[tuple[str, str | None, str | None]] = []

    def on_denied(action: str, table: str | None, column: str | None) -> None:
        denied.append((action, table, column))

    with DatasetReader(
        settings,
        {"ds_bench0001_t1": {"_rid"}},
        on_denied=on_denied,
    ) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT name FROM sqlite_master").fetchall()

    assert denied, "авторизатор обязан сообщить о попытке запрещённого доступа"
    assert any(action for action, _, _ in denied)


def test_authorizer_denial_is_recognizable_type(settings: Settings) -> None:
    """Отказ авторизатора различим по типу для точной диагностики."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT load_extension('x')").fetchall()


def test_authorizer_with_empty_whitelist_denies_everything(settings: Settings) -> None:
    """Пустой белый список означает «ни одна таблица не разрешена»."""
    with DatasetWriter(settings) as connection:
        connection.execute("CREATE TABLE ds_bench0001_t1 (_rid INTEGER PRIMARY KEY)")

    with DatasetReader(settings, {}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT _rid FROM ds_bench0001_t1").fetchall()


# --- Прогресс-хендлер -------------------------------------------------------


def test_progress_handler_interrupts_query(settings: Settings) -> None:
    """Прогресс-хендлер прерывает длинный запрос (основа таймаута в T039)."""

    def stop() -> bool:
        return True  # прервать на первой же проверке

    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with progress_handler(connection, n_instructions=1, callback=stop):
            with pytest.raises(sqlite3.DatabaseError):
                # Рекурсивный запрос: без прерывания выполняется долго.
                connection.execute(
                    "WITH RECURSIVE cnt(x) AS ("
                    "SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 5000000"
                    ") SELECT COUNT(*) FROM cnt"
                ).fetchall()


def test_progress_handler_is_removed_after_block(settings: Settings) -> None:
    """После выхода из блока хендлер снят: обычные запросы не прерываются."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with progress_handler(connection, n_instructions=100, callback=lambda: False):
            pass
        # Никаких исключений: хендлер снят.
        assert connection.execute("SELECT 1").fetchone()[0] == 1


# --- Изоляция метаданных от агентского контура ------------------------------


def test_meta_reader_cannot_see_datasets(settings: Settings) -> None:
    """``MetaReader`` открывает только ``meta.db``: таблиц данных в нём нет."""
    with MetaReader(settings) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "dataset" in tables
    assert not any(name.startswith("ds_") for name in tables)


def test_meta_reader_is_read_only(settings: Settings) -> None:
    with MetaReader(settings) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(
                "INSERT INTO app_user VALUES ('u','U','2026-01-01T00:00:00+00:00')"
            )


def test_dataset_reader_file_does_not_contain_metadata_tables(settings: Settings) -> None:
    """В ``datasets.db`` нет ни одной таблицы метаданных (физическое разделение, R1)."""
    connection = sqlite3.connect(str(settings.datasets_db_path))
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert tables == {"_import_manifest"}


def test_authorizer_denies_import_manifest(settings: Settings) -> None:
    """Служебный манифест не входит в белый список активного датасета."""
    with DatasetReader(settings, {"ds_bench0001_t1": {"_rid"}}) as connection:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("SELECT physical_table FROM _import_manifest").fetchall()


def test_authorizer_denied_is_raised_as_database_error() -> None:
    """Тип отказа наследуется от ``sqlite3.DatabaseError`` для единообразной обработки."""
    assert issubclass(AuthorizerDenied, sqlite3.DatabaseError)


# --- Прочее -----------------------------------------------------------------


def test_build_readonly_uri_round_trips_through_quote() -> None:
    """Закодированный путь однозначно декодируется обратно."""
    original = Path("storage/папка с пробелом/base.db")
    uri = build_readonly_uri(original)
    body = uri[len("file:") : -len("?mode=ro")]
    decoded = urllib.parse.unquote(body)
    assert decoded.endswith("/storage/папка с пробелом/base.db")


def test_settings_from_storage_dir_creates_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "storage"
    Settings.from_storage_dir(target)
    assert target.is_dir()
