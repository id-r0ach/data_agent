"""Репозиторий пользовательской памяти в ``meta.db`` (``MemoryStore``).

Источники: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §3,
``specs/001-data-agent-mvp/data-model.md`` §3.4, §5.3, tasks T052.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from data_layer.db import MetaReader, MetaWriter, Settings

MemoryKind = Literal["preference", "definition"]


class MemoryItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    user_id: str
    kind: MemoryKind
    key_norm: str
    value: str
    dataset_scope: str | None = None
    created_at: datetime
    last_used_at: datetime | None = None


class MemoryStore:
    """Хранилище предпочтений и определений пользователя с изоляцией по ``user_id``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def upsert(
        self,
        user_id: str,
        kind: MemoryKind,
        key: str,
        value: str,
        dataset_scope: str | None = None,
    ) -> str:
        """Создаёт или перезаписывает запись памяти по ``(user_id, kind, key_norm, dataset_scope)``."""
        key_norm = " ".join(key.strip().lower().split())
        if not key_norm:
            raise ValueError("ключ памяти не может быть пустым")
        now_iso = datetime.now(UTC).isoformat()

        with MetaWriter(self._settings) as meta:
            if dataset_scope is None:
                existing = meta.execute(
                    "SELECT memory_id FROM memory_item "
                    "WHERE user_id = ? AND kind = ? AND key_norm = ? AND dataset_scope IS NULL",
                    (user_id, kind, key_norm),
                ).fetchone()
            else:
                existing = meta.execute(
                    "SELECT memory_id FROM memory_item "
                    "WHERE user_id = ? AND kind = ? AND key_norm = ? AND dataset_scope = ?",
                    (user_id, kind, key_norm, dataset_scope),
                ).fetchone()

            if existing is not None:
                memory_id = str(existing["memory_id"])
                meta.execute(
                    "UPDATE memory_item SET value = ?, last_used_at = ? "
                    "WHERE memory_id = ? AND user_id = ?",
                    (value, now_iso, memory_id, user_id),
                )
                return memory_id

            memory_id = f"MEM-{uuid.uuid4().hex[:16]}"
            meta.execute(
                "INSERT INTO memory_item "
                "(memory_id, user_id, kind, key_norm, value, dataset_scope, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (memory_id, user_id, kind, key_norm, value, dataset_scope, now_iso, now_iso),
            )
            return memory_id

    def recall(
        self,
        user_id: str,
        dataset_scope: str | None = None,
        limit: int = 20,
    ) -> list[MemoryItem]:
        """Возвращает элементы памяти пользователя (глобальные + для ``dataset_scope``)."""
        with MetaReader(self._settings) as meta:
            if dataset_scope is None:
                rows = meta.execute(
                    "SELECT memory_id, user_id, kind, key_norm, value, dataset_scope, "
                    "       created_at, last_used_at "
                    "FROM memory_item "
                    "WHERE user_id = ? AND dataset_scope IS NULL "
                    "ORDER BY COALESCE(last_used_at, created_at) DESC "
                    "LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            else:
                rows = meta.execute(
                    "SELECT memory_id, user_id, kind, key_norm, value, dataset_scope, "
                    "       created_at, last_used_at "
                    "FROM memory_item "
                    "WHERE user_id = ? AND (dataset_scope IS NULL OR dataset_scope = ?) "
                    "ORDER BY COALESCE(last_used_at, created_at) DESC "
                    "LIMIT ?",
                    (user_id, dataset_scope, limit),
                ).fetchall()

        return [
            MemoryItem(
                memory_id=str(row["memory_id"]),
                user_id=str(row["user_id"]),
                kind=row["kind"],
                key_norm=str(row["key_norm"]),
                value=str(row["value"]),
                dataset_scope=row["dataset_scope"],
                created_at=datetime.fromisoformat(str(row["created_at"])),
                last_used_at=(
                    datetime.fromisoformat(str(row["last_used_at"]))
                    if row["last_used_at"] is not None
                    else None
                ),
            )
            for row in rows
        ]

    def touch(self, user_id: str, memory_ids: list[str]) -> None:
        """Обновляет ``last_used_at`` для использованных элементов памяти."""
        if not memory_ids:
            return
        now_iso = datetime.now(UTC).isoformat()
        placeholders = ",".join("?" for _ in memory_ids)
        with MetaWriter(self._settings) as meta:
            meta.execute(
                f"UPDATE memory_item SET last_used_at = ? "
                f"WHERE user_id = ? AND memory_id IN ({placeholders})",
                [now_iso, user_id, *memory_ids],
            )


__all__ = ["MemoryItem", "MemoryKind", "MemoryStore"]
