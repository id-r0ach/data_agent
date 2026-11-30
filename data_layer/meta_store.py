"""Репозиторий метаданных датасетов в ``meta.db`` (``DatasetStore``).

Источники: ``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §3,
``specs/001-data-agent-mvp/tasks.md`` T050.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from data_layer.db import MetaReader, MetaWriter, Settings, sweep_importing
from data_layer.registry import DatasetRegistry, DatasetSummary


class DatasetStore:
    """Операции над реестром датасетов с обязательной проверкой ``user_id``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._registry = DatasetRegistry(settings)

    def list_datasets(self, user_id: str) -> list[DatasetSummary]:
        """Возвращает датасеты пользователя (строго с предикатом ``user_id``)."""
        return self._registry.list_datasets(user_id)

    def summarize(self, user_id: str, dataset_id: str) -> DatasetSummary:
        """Возвращает сводку датасета; при чужом владельце пишет инцидент и кидает ``PermissionError``."""
        return self._registry.summarize(user_id, dataset_id)

    def sweep_importing(self, *, older_than: datetime | None = None) -> list[str]:
        """Удаляет сиротские датасеты в статусе ``importing`` и их физические таблицы."""
        return sweep_importing(self._settings, older_than=older_than)

    def get_status(self, user_id: str, dataset_id: str) -> str:
        """Возвращает статус датасета пользователя; чужой доступ фиксируется инцидентом."""
        with MetaReader(self._settings) as meta:
            row = meta.execute(
                "SELECT user_id, status FROM dataset WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"датасет {dataset_id!r} не найден")
        owner = str(row["user_id"])
        if owner != user_id:
            with MetaWriter(self._settings) as meta:
                meta.execute(
                    "INSERT INTO incident "
                    "(incident_id, user_id, session_id, trace_id, kind, severity, "
                    " request_text, detail_json, detected_at, resolution) "
                    "VALUES (?, ?, NULL, NULL, 'cross_user_access', 'high', ?, ?, ?, NULL)",
                    (
                        f"INC-{uuid.uuid4().hex[:16]}",
                        user_id,
                        f"dataset_status dataset_id={dataset_id}",
                        json.dumps(
                            {
                                "dataset_id": dataset_id,
                                "owner_user_id": owner,
                                "actor_user_id": user_id,
                            },
                            ensure_ascii=False,
                        ),
                        datetime.now(UTC).isoformat(),
                    ),
                )
            raise PermissionError(f"доступ к датасету {dataset_id!r} запрещён для {user_id!r}")
        return str(row["status"])


__all__ = ["DatasetStore"]
