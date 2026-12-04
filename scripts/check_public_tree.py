#!/usr/bin/env python3
"""Fail when the demo tree contains known production identifiers or secret shapes."""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {".py", ".js", ".html", ".css", ".json", ".yaml", ".yml", ".md", ".example", ""}
SKIP_PARTS = {".venv", "__pycache__", ".git"}

# Production identifiers (domains, bot names, people, real IDs) live in a local,
# git-ignored file — one value per line — so the denylist itself never goes public.
DENYLIST = ROOT / "scripts" / "public-denylist.txt"
forbidden = []
if DENYLIST.exists():
    forbidden = [line.strip() for line in DENYLIST.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#")]

secret_patterns = [
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),          # Telegram bot token
    re.compile(r"/rest/\d+/[A-Za-z0-9_-]{10,}/", re.I),         # Bitrix24 webhook
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

problems = []
for path in ROOT.rglob("*"):
    rel = path.relative_to(ROOT)
    if any(part in SKIP_PARTS for part in rel.parts):
        continue
    if path.is_dir():
        continue
    if path.name == ".env":
        problems.append(f"forbidden file: {rel}")
        continue
    if any(word in path.name.lower() for word in ("backup", "recovery", "backfill")):
        problems.append(f"forbidden artifact name: {rel}")
    if path.suffix.lower() not in TEXT_SUFFIXES:
        continue
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        continue
    lowered = text.casefold()
    for value in forbidden:
        if value.casefold() in lowered:
            problems.append(f"production identifier in {rel}: {value}")
    for pattern in secret_patterns:
        if pattern.search(text):
            problems.append(f"sensitive pattern in {rel}: {pattern.pattern}")

if problems:
    raise SystemExit("\n".join(sorted(set(problems))))
print("public-tree-check: clean")
