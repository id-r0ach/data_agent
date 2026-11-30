"""Проверка отсутствия секретов и ключей в отслеживаемых файлах (NFR-010, T100)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("generic_api_key_assign", re.compile(r"""LLM_API_KEY\s*=\s*['"]?[A-Za-z0-9_-]{12,}['"]?""")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9_.-]{24,}")),
)

_SKIP_PREFIXES = (".git/", ".venv/", "storage/", "tests/")


def scan_no_secrets(root: Path = _PROJECT_ROOT) -> list[str]:
    """Проверяет исходники и отслеживаемые файлы на утечку ключей."""
    violations: list[str] = []

    try:
        tracked = subprocess.check_output(
            ["git", "ls-files"],
            cwd=str(root),
            text=True,
            stderr=subprocess.DEVNULL,
        ).splitlines()
    except Exception:
        tracked = [str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*.py")]

    for rel_path in tracked:
        norm = rel_path.replace("\\", "/")
        if norm == ".env":
            violations.append(".env отслеживается git — добавьте в .gitignore")
            continue
        if norm == ".env.example" or norm.startswith(_SKIP_PREFIXES):
            continue
        full = root / rel_path
        if not full.is_file() or full.suffix not in {".py", ".md", ".json", ".toml", ".txt", ".env"}:
            continue
        try:
            content = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(content.splitlines(), start=1):
            for label, pattern in _SECRET_PATTERNS:
                if pattern.search(line):
                    violations.append(f"{norm}:{lineno}: [{label}]")

    return violations


def main() -> int:
    violations = scan_no_secrets()
    if violations:
        print("ОБНАРУЖЕНЫ СЕКРЕТЫ:", file=sys.stderr)
        for v in violations:
            print(" ", v, file=sys.stderr)
        return 1
    print("OK: утечек секретов не обнаружено.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
