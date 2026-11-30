"""Репозиторий диалоговых сессий и сообщений в ``meta.db`` (``ChatStore``).

Источники: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §3,
``specs/001-data-agent-mvp/data-model.md`` §3.4, tasks T051.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from data_layer.db import MetaReader, MetaWriter, Settings


class ChatSessionSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    user_id: str
    dataset_id: str
    title: str | None = None
    status: Literal["open", "closed"]
    created_at: datetime
    updated_at: datetime


class ChatMessageRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str
    session_id: str
    user_id: str
    seq: int
    role: Literal["user", "assistant", "system"]
    content: str
    response_kind: str | None = None
    trace_id: str | None = None
    payload_json: str | None = None
    created_at: datetime


class ChatStore:
    """Хранилище сессий и сообщений чата со строгой изоляцией по ``user_id``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def open_session(
        self,
        user_id: str,
        dataset_id: str,
        title: str | None = None,
    ) -> str:
        """Открывает новую сессию чата для датасета пользователя."""
        self._check_dataset_owner(user_id, dataset_id)
        session_id = f"CS-{uuid.uuid4().hex[:16]}"
        now_iso = datetime.now(UTC).isoformat()
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO chat_session "
                "(session_id, user_id, dataset_id, title, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'open', ?, ?)",
                (session_id, user_id, dataset_id, title, now_iso, now_iso),
            )
        return session_id

    def append_message(
        self,
        user_id: str,
        session_id: str,
        role: Literal["user", "assistant", "system"],
        content: str,
        *,
        response_kind: str | None = None,
        trace_id: str | None = None,
        payload_json: str | None = None,
    ) -> str:
        """Добавляет сообщение с атомарным вычислением ``seq = MAX(seq) + 1``."""
        self._check_session_owner(user_id, session_id)
        message_id = f"CM-{uuid.uuid4().hex[:16]}"
        now_iso = datetime.now(UTC).isoformat()

        for attempt in range(2):
            try:
                with MetaWriter(self._settings) as meta:
                    meta.execute("BEGIN IMMEDIATE")
                    row = meta.execute(
                        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                        "FROM chat_message WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    next_seq = int(row["next_seq"]) if row is not None else 1
                    meta.execute(
                        "INSERT INTO chat_message "
                        "(message_id, session_id, user_id, seq, role, content, "
                        " response_kind, trace_id, payload_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            message_id,
                            session_id,
                            user_id,
                            next_seq,
                            role,
                            content,
                            response_kind,
                            trace_id,
                            payload_json,
                            now_iso,
                        ),
                    )
                    meta.execute(
                        "UPDATE chat_session SET updated_at = ? "
                        "WHERE session_id = ? AND user_id = ?",
                        (now_iso, session_id, user_id),
                    )
                return message_id
            except sqlite3.IntegrityError as exc:
                if attempt == 0:
                    continue
                raise RuntimeError(
                    f"конфликт последовательности сообщений в сессии {session_id!r}"
                ) from exc
        raise RuntimeError("не удалось сохранить сообщение в сессию")

    def history(
        self,
        user_id: str,
        session_id: str,
        limit: int = 50,
    ) -> list[ChatMessageRecord]:
        """Возвращает сообщения сессии в порядке ``seq``."""
        self._check_session_owner(user_id, session_id)
        with MetaReader(self._settings) as meta:
            rows = meta.execute(
                "SELECT m.message_id, m.session_id, m.user_id, m.seq, m.role, "
                "       m.content, m.response_kind, m.trace_id, m.payload_json, m.created_at "
                "FROM chat_message m "
                "JOIN chat_session s ON s.session_id = m.session_id "
                "WHERE m.session_id = ? AND s.user_id = ? "
                "ORDER BY m.seq ASC "
                "LIMIT ?",
                (session_id, user_id, limit),
            ).fetchall()
        return [
            ChatMessageRecord(
                message_id=str(row["message_id"]),
                session_id=str(row["session_id"]),
                user_id=str(row["user_id"]),
                seq=int(row["seq"]),
                role=row["role"],
                content=str(row["content"]),
                response_kind=row["response_kind"],
                trace_id=row["trace_id"],
                payload_json=row["payload_json"],
                created_at=datetime.fromisoformat(str(row["created_at"])),
            )
            for row in rows
        ]

    def sessions(self, user_id: str, limit: int = 20) -> list[ChatSessionSummary]:
        """Возвращает список сессий пользователя от новых к старым."""
        with MetaReader(self._settings) as meta:
            rows = meta.execute(
                "SELECT session_id, user_id, dataset_id, title, status, created_at, updated_at "
                "FROM chat_session "
                "WHERE user_id = ? "
                "ORDER BY updated_at DESC "
                "LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [
            ChatSessionSummary(
                session_id=str(row["session_id"]),
                user_id=str(row["user_id"]),
                dataset_id=str(row["dataset_id"]),
                title=row["title"],
                status=row["status"],
                created_at=datetime.fromisoformat(str(row["created_at"])),
                updated_at=datetime.fromisoformat(str(row["updated_at"])),
            )
            for row in rows
        ]

    def close_session(self, user_id: str, session_id: str) -> None:
        """Закрывает сессию чата."""
        self._check_session_owner(user_id, session_id)
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "UPDATE chat_session SET status = 'closed', updated_at = ? "
                "WHERE session_id = ? AND user_id = ?",
                (datetime.now(UTC).isoformat(), session_id, user_id),
            )

    def _check_dataset_owner(self, user_id: str, dataset_id: str) -> None:
        with MetaReader(self._settings) as meta:
            row = meta.execute(
                "SELECT user_id FROM dataset WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"датасет {dataset_id!r} не найден")
        owner = str(row["user_id"])
        if owner != user_id:
            self._record_cross_user_incident(user_id=user_id, target=f"dataset:{dataset_id}", owner=owner)
            raise PermissionError(f"доступ к датасету {dataset_id!r} запрещён")

    def _check_session_owner(self, user_id: str, session_id: str) -> None:
        with MetaReader(self._settings) as meta:
            row = meta.execute(
                "SELECT user_id FROM chat_session WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"сессия {session_id!r} не найдена")
        owner = str(row["user_id"])
        if owner != user_id:
            self._record_cross_user_incident(user_id=user_id, target=f"session:{session_id}", owner=owner)
            raise PermissionError(f"доступ к сессии {session_id!r} запрещён")

    def _record_cross_user_incident(self, *, user_id: str, target: str, owner: str) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO incident "
                "(incident_id, user_id, session_id, trace_id, kind, severity, "
                " request_text, detail_json, detected_at, resolution) "
                "VALUES (?, ?, NULL, NULL, 'cross_user_access', 'high', ?, ?, ?, NULL)",
                (
                    f"INC-{uuid.uuid4().hex[:16]}",
                    user_id,
                    target,
                    json.dumps(
                        {"target": target, "owner_user_id": owner, "actor_user_id": user_id},
                        ensure_ascii=False,
                    ),
                    datetime.now(UTC).isoformat(),
                ),
            )


__all__ = ["ChatMessageRecord", "ChatSessionSummary", "ChatStore"]
