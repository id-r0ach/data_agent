"""Экспорт результата аналитики в CSV (UTF-8 с BOM, разделитель ``;``).

Источники: ``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §4,
``specs/001-data-agent-mvp/tasks.md`` T075.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from pathlib import Path

from tools.schemas import ExportArtifact, ExportPayload, ExportRequest, ExportResult

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def sanitize_filename(raw: str) -> str:
    """Санитизирует имя файла до ``[A-Za-z0-9_.-]`` (инвариант X-2)."""
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("._")
    return cleaned or "report"


def build_export_filename(payload: ExportPayload, ext: str) -> str:
    """Формирует имя файла: ``<scenario>_<dataset>_<YYYYMMDD-HHMMSS>_<hash8>.<ext>``."""
    params = payload.parameters
    ts = params.generated_at.strftime("%Y%m%d-%H%M%S")
    digest8 = hashlib.sha256(
        f"{params.dataset_id}:{params.scenario}:{ts}:{params.card_version}".encode()
    ).hexdigest()[:8]
    ds_part = sanitize_filename(params.dataset_display_name)[:40]
    return f"{params.scenario}_{ds_part}_{ts}_{digest8}.{ext}"


def export_csv(request: ExportRequest) -> ExportResult:
    """Выгружает ``ExportPayload`` в CSV с шапкой параметров и единицами в ``[ ]``."""
    if request.format != "csv":
        return ExportResult(
            ok=False,
            error="RENDER_FAILED",
            message=f"ожидался формат csv, получен {request.format}",
        )

    payload = request.payload
    if not payload.table.columns:
        return ExportResult(
            ok=False,
            error="EMPTY_PAYLOAD",
            message="таблица результата не содержит колонок",
        )

    request.output_dir.mkdir(parents=True, exist_ok=True)
    out_path: Path = request.output_dir / build_export_filename(payload, "csv")

    params = payload.parameters
    filters_str = (
        "; ".join(f"{f.field} {f.operator} {f.value}" for f in params.filters)
        if params.filters
        else "без фильтров"
    )
    units_str = ", ".join(params.units) if params.units else payload.chart.units_label

    buf = io.StringIO(newline="")
    buf.write(f"# Датасет: {params.dataset_display_name}; Период: {params.period or payload.chart.period_label}\n")
    buf.write(f"# Фильтры: {filters_str}\n")
    buf.write(f"# Единицы: {units_str}; Версия карточки: {params.card_version}\n")

    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    headers = [
        f"{col.name} [{col.unit}]" if col.unit else col.name
        for col in payload.table.columns
    ]
    writer.writerow(headers)

    for row in payload.table.rows:
        out_row: list[str] = []
        for val in row:
            if val is None:
                out_row.append("")
            elif isinstance(val, bool):
                out_row.append("1" if val else "0")
            elif isinstance(val, (int, float)):
                out_row.append(str(val))
            else:
                out_row.append(str(val))
        writer.writerow(out_row)

    encoded = buf.getvalue().encode("utf-8-sig")
    out_path.write_bytes(encoded)
    sha256 = hashlib.sha256(encoded).hexdigest()

    return ExportResult(
        ok=True,
        artifact=ExportArtifact(
            format="csv",
            path=out_path,
            bytes_size=len(encoded),
            media_type="text/csv; charset=utf-8",
            degraded=False,
            notes=[],
            sha256=sha256,
        ),
    )


__all__ = ["build_export_filename", "export_csv", "sanitize_filename"]
