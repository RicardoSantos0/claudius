#!/usr/bin/env python3
"""privacy_scan.py — scan a source tree's file CONTENTS for personal/private data.

Companion to ``check_archive_clean.py`` (which checks archive *path names*). This
tool scans the *contents* of text files for material that must not reach the
public ``claudius`` repo. It is the content-level gate for the M4 cut-over and is
also runnable against any candidate tree.

Detected categories:
    home_path     user-home paths (C:\\Users\\<user>, /Users/<user>, /home/<user>)
    email         email addresses (placeholders are allow-listed)
    api_key       Anthropic / AWS / generic secret-looking key material
    project_id    MAS private project IDs (proj-YYYYMMDD-NNN-...)
    private_ref   private-context keywords (PhD, OneDrive, Notion, Zotero)

The owner's own patterns (names, institution, course, local paths) are read from
``privacy_private.txt`` beside this script when it is there. That file lives only in
the private repository: ``check_archive_clean.py`` and ``sync_public_engine.py``
refuse it, and the scan runs without it.

Note: run this against the *curated public tree*, not the raw private repo — the
private repo legitimately contains excluded material (mas/projects, research-*
skills, changelogs) that is removed during curation.

Usage:
    python scripts/privacy_scan.py [FILE_OR_FOLDER] [--allow FILE] [--quiet]

Exit codes:
    0 — no findings
    1 — one or more findings
    2 — usage / IO error, a missing path, no text file to read there, or a file that
        could not be read as text or a folder that could not be listed (each is named;
        binary types in BINARY_EXT are skipped; those in OFTEN_BINARY, .DS_Store and
        coverage data are skipped only when they are not text)
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

# One `category: regex` per line, matched without regard to case; `#` starts a comment line.
PRIVATE_FILE = Path(__file__).resolve().with_name("privacy_private.txt")

PATTERNS: dict[str, re.Pattern[str]] = {
    "home_path": re.compile(r"""[A-Za-z]:[\\/]Users[\\/][^\\/\s"']+|/(?:Users|home)/[^/\s"']+"""),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    "api_key": re.compile(
        r"sk-ant-[A-Za-z0-9_\-]{8,}"          # Anthropic keys
        r"|sk-[A-Za-z0-9]{20,}"               # generic OpenAI-style
        r"|AKIA[0-9A-Z]{16}"                  # AWS access key id
        r"|ANTHROPIC_API_KEY\s*[=:]\s*['\"]?sk-"  # assigned anthropic key value
    ),
    "project_id": re.compile(r"proj-\d{8}-\d{3}[a-z0-9\-]*"),
    "private_ref": re.compile(r"\b(OneDrive|Zotero|PhD|Notion)\b", re.IGNORECASE),
}

# Email/value substrings that are legitimate placeholders, not leaks.
EMAIL_ALLOW = re.compile(r"@(example\.(com|org|net)|test|localhost)|noreply@|you@|user@")

# Directories never scanned (runtime/build/vendored/private state).
IGNORE_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    "dist", "build", ".stfolder", ".mypy_cache", ".ruff_cache",
}
# Path fragments (posix-style) whose subtree is skipped.
IGNORE_SUBTREES = (
    "mas/data", "mas/projects", "mas/logs", "mas/working_state",
)
# Binary / non-text extensions skipped.
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".tar",
    ".gz", ".whl", ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".lock",
    ".woff", ".woff2", ".ttf", ".mp4", ".mov",
}
# Extensions that are read, and skipped only when the content is not text.
OFTEN_BINARY = {
    ".otf", ".eot", ".mp3", ".bmp", ".tiff", ".avif", ".exe", ".dll", ".pyd", ".so",
}


def load_patterns() -> dict[str, re.Pattern[str]]:
    """PATTERNS plus those of PRIVATE_FILE, when this copy has one.

    A line that would be lost (malformed, or a category named twice) is an error.
    """
    patterns = dict(PATTERNS)
    if not PRIVATE_FILE.exists():
        return patterns
    for lineno, line in enumerate(PRIVATE_FILE.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        category, _, regex = (part.strip() for part in line.partition(":"))
        if not regex or category in patterns:
            raise ValueError(f"{PRIVATE_FILE.name}:{lineno}: expected a new `category: regex`")
        try:
            patterns[category] = re.compile(regex, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"{PRIVATE_FILE.name}:{lineno}: {exc}") from exc
    if len(patterns) == len(PATTERNS):
        raise ValueError(f"{PRIVATE_FILE.name}: holds no pattern")
    return patterns


def _load_allow(path: str | None) -> list[re.Pattern[str]]:
    if not path:
        return []
    pats = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pats.append(re.compile(line))
    return pats


def _should_skip(rel: str) -> bool:
    posix = rel.replace("\\", "/")
    parts = set(posix.split("/"))
    if parts & IGNORE_DIRS:
        return True
    if any(posix == s or posix.startswith(s + "/") for s in IGNORE_SUBTREES):
        return True
    return False


def _often_binary(path: Path) -> bool:
    return (path.suffix.lower() in OFTEN_BINARY or path.name in {".DS_Store", ".coverage"}
            or path.name.startswith(".coverage."))


def text_files(root: Path, self_path: Path,
               unreadable: list[str] | None = None) -> Iterator[tuple[str, str]]:
    """Yield (relpath, text) for the file `root`, or for each file to scan under it.

    A file that cannot be read as UTF-8 text is not yielded, nor is one that holds a NUL
    (UTF-16 without a mark) unless its name is often binary. Its relpath goes to
    `unreadable`, less those of often binary names that were opened and are not text;
    so does that of a folder that cannot be listed.
    """
    if not root.exists():
        raise FileNotFoundError(f"path not found: {root}")
    single = root.is_file()
    for path in [root] if single else sorted(root.rglob("*")):
        rel = path.name if single else str(path.relative_to(root))
        if not single and _should_skip(rel):
            continue
        if path.is_dir():
            try:
                os.scandir(path).close()
            except OSError:  # rglob passes over it in silence
                if unreadable is not None:
                    unreadable.append(rel)
        if not path.is_file():
            continue
        if path.suffix.lower() in BINARY_EXT:
            continue
        # Never flag the scanner or its allowlist on their own pattern literals.
        if path.resolve() == self_path:
            continue
        expected = _often_binary(path)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = None
        except OSError:  # nobody knows what it holds
            text, expected = None, False
        if text is None or ("\0" in text and not expected):
            if unreadable is not None and not expected:
                unreadable.append(rel)
            continue
        yield rel, text


def scan_tree(root: Path, allow: list[re.Pattern[str]], self_path: Path,
              unreadable: list[str] | None = None) -> list[tuple]:
    """Return findings as (relpath, lineno, category, snippet)."""
    findings: list[tuple] = []
    patterns = load_patterns()
    for rel, text in text_files(root, self_path, unreadable):
        for lineno, line in enumerate(text.splitlines(), 1):
            for category, pat in patterns.items():
                m = pat.search(line)
                if not m:
                    continue
                hit = m.group(0)
                if category == "email" and EMAIL_ALLOW.search(line):
                    continue
                if any(a.search(line) for a in allow):
                    continue
                findings.append((rel, lineno, category, hit))
    return findings


def main() -> None:
    ap = argparse.ArgumentParser(description="Scan file contents for private data.")
    ap.add_argument("path", nargs="?", default=".", help="file or folder to scan (default: .)")
    ap.add_argument("--allow", default=None, help="file of regexes to allow-list")
    ap.add_argument("--quiet", action="store_true", help="only print the summary")
    args = ap.parse_args()

    root = Path(args.path)
    self_path = Path(__file__).resolve()
    unreadable: list[str] = []
    try:
        findings = scan_tree(root, _load_allow(args.allow), self_path, unreadable)
        for rel in unreadable:
            print(f"ERROR: not read: {rel}", file=sys.stderr)
        if next(text_files(root, self_path), None) is None:
            raise ValueError(f"no text file to scan in {root}")
    except (OSError, ValueError, re.error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)

    if findings:
        if not args.quiet:
            print("PRIVACY SCAN: findings (must be resolved before public release):")
            for rel, lineno, category, hit in findings:
                print(f"  [{category}] {rel}:{lineno}: {hit}")
        print(f"FAIL: {len(findings)} finding(s) across the scanned tree.")
        sys.exit(1)
    if unreadable:
        print(f"ERROR: {len(unreadable)} file(s) or folder(s) not scanned.", file=sys.stderr)
        sys.exit(2)
    private = "with" if PRIVATE_FILE.exists() else "without"
    print(f"OK: no private data found in {root} ({private} the private patterns).")
    sys.exit(0)


if __name__ == "__main__":
    main()
