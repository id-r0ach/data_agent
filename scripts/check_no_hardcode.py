"""Проверка запрета хардкода имён датасетов/колонок фикстур в ядре (CG-5, T099)."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CHECK_DIRS = ("agent", "tools", "ui", "llm")

# Идентификаторы фикстур и физические имена таблиц/колонок не должны встречаться в коде ядра.
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bench_dataset_id", re.compile(r"\bbench0[123]\b")),
    ("fixture_table_literal", re.compile(r"\bds_bench0[123]_t\d+\b")),
    ("fixture_filename", re.compile(r"credit_portfolio(?:_corrupted)?\.xlsx|cards_acquiring\.xlsx")),
    ("hardcoded_ds_sql", re.compile(r"\bFROM\s+ds_[A-Za-z0-9_]+\b", re.IGNORECASE)),
)


def scan_no_hardcode(root: Path = _PROJECT_ROOT) -> list[str]:
    """Возвращает список нарушений zero-hardcode в ``agent/``, ``tools/``, ``ui/``, ``llm/``."""
    violations: list[str] = []
    for rel_dir in _CHECK_DIRS:
        target_dir = root / rel_dir
        if not target_dir.exists():
            continue
        for py_file in sorted(target_dir.rglob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                for label, pattern in _FORBIDDEN_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{py_file.relative_to(root)}:{lineno}: [{label}] {line.strip()}")

    # Дополнительно проверяем tools/chart_builder.py на ветвления по именам колонок.
    chart_builder = root / "tools" / "chart_builder.py"
    if chart_builder.exists():
        tree = ast.parse(chart_builder.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(r"c_\d+|ds_[A-Za-z0-9_]+", node.value)
            ):
                violations.append(
                    f"tools/chart_builder.py:{node.lineno}: [chart_hardcode] {node.value!r}"
                )

    return violations


def main() -> int:
    violations = scan_no_hardcode()
    if violations:
        print("НАРУШЕНИЯ ZERO-HARDCODE:", file=sys.stderr)
        for v in violations:
            print(" ", v, file=sys.stderr)
        return 1
    print("OK: хардкод фикстур и физических имён не обнаружен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
