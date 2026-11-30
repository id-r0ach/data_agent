"""Репозиторий сохранённых отчётов в ``meta.db`` (``ReportsStore``).

Источники: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §3,
``specs/001-data-agent-mvp/data-model.md`` §3.4, tasks T053.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from data_layer.db import MetaReader, MetaWriter, Settings
from data_layer.schemas import Scenario


class DuplicateReportNameError(ValueError):
    """Отчёт с таким именем для данного датасета и пользователя уже существует."""


class ReportSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    report_id: str
    user_id: str
    dataset_id: str
    message_id: str | None = None
    name: str
    scenario: Scenario
    card_version: int
    is_demo: bool
    created_at: datetime


class SavedReportRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    report_id: str
    user_id: str
    dataset_id: str
    message_id: str | None = None
    name: str
    scenario: Scenario
    card_version: int
    is_demo: bool
    snapshot_json: str
    created_at: datetime


class ReportsStore:
    """Хранилище неизменяемых снимков отчётов (без пересчёта SQL при открытии)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def save(
        self,
        user_id: str,
        *,
        dataset_id: str,
        name: str,
        scenario: Scenario,
        card_version: int,
        snapshot_json: str,
        message_id: str | None = None,
        is_demo: bool = False,
    ) -> str:
        """Сохраняет снимок отчёта. Дубликат имени поднимает ``DuplicateReportNameError``."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("название отчёта не может быть пустым")
        report_id = f"RPT-{uuid.uuid4().hex[:16]}"
        now_iso = datetime.now(UTC).isoformat()

        try:
            with MetaWriter(self._settings) as meta:
                meta.execute(
                    "INSERT INTO saved_report "
                    "(report_id, user_id, dataset_id, message_id, name, scenario, "
                    " card_version, is_demo, snapshot_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        report_id,
                        user_id,
                        dataset_id,
                        message_id,
                        clean_name,
                        scenario,
                        card_version,
                        1 if is_demo else 0,
                        snapshot_json,
                        now_iso,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateReportNameError(
                f"отчёт с именем {clean_name!r} для датасета {dataset_id!r} уже существует"
            ) from exc
        return report_id

    def list_reports(self, user_id: str) -> list[ReportSummary]:
        """Возвращает сохранённые отчёты пользователя от новых к старым."""
        with MetaReader(self._settings) as meta:
            rows = meta.execute(
                "SELECT report_id, user_id, dataset_id, message_id, name, scenario, "
                "       card_version, is_demo, created_at "
                "FROM saved_report "
                "WHERE user_id = ? "
                "ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
        return [
            ReportSummary(
                report_id=str(row["report_id"]),
                user_id=str(row["user_id"]),
                dataset_id=str(row["dataset_id"]),
                message_id=row["message_id"],
                name=str(row["name"]),
                scenario=row["scenario"],
                card_version=int(row["card_version"]),
                is_demo=bool(row["is_demo"]),
                created_at=datetime.fromisoformat(str(row["created_at"])),
            )
            for row in rows
        ]

    def load(self, user_id: str, report_id: str) -> SavedReportRecord:
        """Загружает снимок отчёта без выполнения SQL; при чужом доступе пишет инцидент."""
        with MetaReader(self._settings) as meta:
            row = meta.execute(
                "SELECT report_id, user_id, dataset_id, message_id, name, scenario, "
                "       card_version, is_demo, snapshot_json, created_at "
                "FROM saved_report "
                "WHERE report_id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"отчёт {report_id!r} не найден")
        owner = str(row["user_id"])
        if owner != user_id:
            self._record_cross_user_incident(user_id=user_id, report_id=report_id, owner=owner)
            raise PermissionError(f"доступ к отчёту {report_id!r} запрещён")
        return SavedReportRecord(
            report_id=str(row["report_id"]),
            user_id=owner,
            dataset_id=str(row["dataset_id"]),
            message_id=row["message_id"],
            name=str(row["name"]),
            scenario=row["scenario"],
            card_version=int(row["card_version"]),
            is_demo=bool(row["is_demo"]),
            snapshot_json=str(row["snapshot_json"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )

    def delete(self, user_id: str, report_id: str) -> None:
        """Удаляет отчёт пользователя с проверкой владельца."""
        self.load(user_id, report_id)
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "DELETE FROM saved_report WHERE report_id = ? AND user_id = ?",
                (report_id, user_id),
            )

    def _record_cross_user_incident(self, *, user_id: str, report_id: str, owner: str) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO incident "
                "(incident_id, user_id, session_id, trace_id, kind, severity, "
                " request_text, detail_json, detected_at, resolution) "
                "VALUES (?, ?, NULL, NULL, 'cross_user_access', 'high', ?, ?, ?, NULL)",
                (
                    f"INC-{uuid.uuid4().hex[:16]}",
                    user_id,
                    f"report_id={report_id}",
                    json.dumps(
                        {"report_id": report_id, "owner_user_id": owner, "actor_user_id": user_id},
                        ensure_ascii=False,
                    ),
                    datetime.now(UTC).isoformat(),
                ),
            )


__all__ = [
    "DuplicateReportNameError",
    "ReportSummary",
    "ReportsStore",
    "SavedReportRecord",
]
