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

An allowed address, and a match of an --allow pattern, excuses only what it covers:
every other match on the same line is reported.

Exit codes:
    0 — no findings
    1 — one or more findings
    2 — usage / IO error, a missing path, no text file to read there, or a file that
        could not be read as text or a folder that could not be listed (each is named;
        files of the types in OFTEN_BINARY, .DS_Store and coverage data are read, and
        skipped only when they are not text)
"""

from __future__ import annotations

import argparse
import codecs
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

# One `category: regex` per line, matched without regard to case; `#` starts a comment line.
PRIVATE_FILE = Path(__file__).resolve().with_name("privacy_private.txt")

# A home folder in the spellings a published file can hold: separators that are doubled,
# mixed or percent-encoded, and the dashed folder name Claude Code gives a project.
_SEP = r"(?:[\\/]|%5[Cc]|%2[Ff])+"
_NAME = r"""(?:(?!%5[Cc]|%2[Ff])[^\\/\s"'])+"""
_HOME_PATH = "|".join((
    # A drive or an admin share. Two letters before it make it a URL scheme.
    rf"(?<![A-Za-z]{{2}})[A-Za-z](?::|%3[Aa]|\$){_SEP}(?i:users){_SEP}{_NAME}",
    r"""/(?:Users|home)/[^/\s"']+""",
    rf"(?:/|%2[Ff])(?:mnt{_SEP}[a-z]{_SEP}(?i:users)|Users|home){_SEP}{_NAME}",
    rf"(?<!\\)\\+(?:Users|home)\\+{_NAME}",  # below a server or a WSL share
    r"[A-Za-z]--Users-\w+",
))
# An at sign as URLs, JSON and HTML may write it.
_AT = r"(?:@|%40|\\+u0040|&#0*64;|&#[xX]0*40;)"
_EMAIL = rf"[A-Za-z0-9._%+\-]+{_AT}(?:[A-Za-z0-9.\-]|\\+\.)+\\*\.[A-Za-z]{{2,}}"

def _at_run_start(address: str) -> re.Pattern[str]:
    # Tried only where a run of name characters begins: from every character of a long
    # run the time grows with the square of its length.
    return re.compile(rf"(?<![A-Za-z0-9._%+\-]){address}")

PATTERNS: dict[str, re.Pattern[str]] = {
    "home_path": re.compile(_HOME_PATH),
    "email": _at_run_start(_EMAIL),
    "api_key": re.compile(
        r"sk-ant-[A-Za-z0-9_\-]{8,}"          # Anthropic keys
        r"|sk-[A-Za-z0-9]{20,}"               # generic OpenAI-style
        r"|AKIA[0-9A-Z]{16}"                  # AWS access key id
        r"|ANTHROPIC_API_KEY\s*[=:]\s*['\"]?sk-"  # assigned anthropic key value
    ),
    "project_id": re.compile(r"proj\\*-\d{8}\\*-\d{3}[a-z0-9\-]*"),
    "private_ref": re.compile(r"\b(OneDrive|Zotero|PhD|Notion)\b", re.IGNORECASE),
}

# The 0.6.0 patterns of the two categories widened since. They run beside the wider ones,
# which add only what these do not overlap, so that nothing 0.6.0 found is lost.
_EMAIL_060 = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
NARROW = {
    "home_path": re.compile(
        r"""[A-Za-z]:[\\/]Users[\\/][^\\/\s"']+|/(?:Users|home)/[^/\s"']+"""),
    "email": _at_run_start(_EMAIL_060),
}
# An address glued to the end of the one before it, as in a@b.io_c@d.org, has no run start.
_GLUED = {PATTERNS["email"]: re.compile(_EMAIL), NARROW["email"]: re.compile(_EMAIL_060)}

# What a line must hold for either pattern of a category to match: asked first, to save time.
# Plain substrings, because searching for _AT itself is slow on a long run of backslashes.
GATES = {
    "home_path": lambda line: "home" in line or "users" in line.lower(),
    "email": lambda line: any(at in line for at in ("@", "%40", "u0040", "&#")),
}

# Whole addresses that are legitimate placeholders, not leaks.
EMAIL_ALLOW = re.compile(
    r"(noreply|you|user)@.*|.*@(example\.(com|org|net)|([^@]*\.)?(test|localhost))")

# Directories never scanned (runtime/build/vendored/private state).
IGNORE_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    "dist", "build", ".stfolder", ".mypy_cache", ".ruff_cache",
}
# Path fragments (posix-style) whose subtree is skipped.
IGNORE_SUBTREES = (
    "mas/data", "mas/projects", "mas/logs", "mas/working_state",
)
# Extensions that are read, and skipped only when the content is not text.
OFTEN_BINARY = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".tar",
    ".gz", ".whl", ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo",
    ".woff", ".woff2", ".ttf", ".mp4", ".mov",
    ".otf", ".eot", ".mp3", ".bmp", ".tiff", ".avif", ".exe", ".dll", ".pyd", ".so",
}
# A larger file of those types is read in full only when this much of it is text.
HEAD_BYTES = 65536


def _plain_address(hit: str) -> str:
    """The address with its escapes undone, to hold it against EMAIL_ALLOW."""
    if "@" not in hit:
        hit = re.sub(_AT, "@", hit, count=1)
    return re.sub(r"\\+\.", ".", hit)


def _walk(pattern: re.Pattern[str], line: str) -> Iterator[re.Match[str]]:
    glued = _GLUED.get(pattern)
    if glued is None:
        yield from pattern.finditer(line)
        return
    end = 0
    while match := (end and glued.match(line, end)) or pattern.search(line, end):
        yield match
        end = match.end()


def _matches(category: str, pattern: re.Pattern[str], line: str) -> list[re.Match[str]]:
    """The matches of the pattern and of its NARROW one, in line order."""
    if category in GATES and not GATES[category](line):
        return []
    narrow = list(_walk(NARROW[category], line)) if category in NARROW else []
    if category == "email":  # an allowed address hides nothing that the wider pattern sees
        narrow = [m for m in narrow if not EMAIL_ALLOW.fullmatch(m[0])]
    added, i = [], 0
    for match in _walk(pattern, line):
        while i < len(narrow) and narrow[i].end() <= match.start():
            i += 1
        if i == len(narrow) or match.end() <= narrow[i].start():
            added.append(match)
    return sorted(narrow + added, key=lambda match: match.start())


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


def _should_skip(rel: str, path: Path) -> bool:
    """True for an ignored folder and what is in it; a file of the same name is read."""
    posix = rel.replace("\\", "/")
    parts = posix.split("/")
    # .git is a file in a worktree or submodule, and is never published either way.
    if parts[-1] == ".git" or IGNORE_DIRS.intersection(parts[:-1]):
        return True
    if any(posix.startswith(s + "/") for s in IGNORE_SUBTREES):
        return True
    # Asked only for a matching name: a look at every file would double the scan.
    return (parts[-1] in IGNORE_DIRS or posix in IGNORE_SUBTREES) and path.is_dir()


def _dotted(path: Path) -> bool:
    """Whether Windows would drop the end of this name."""
    return path.name != ".." and path.name.endswith((".", " "))


def _verbatim(path: Path) -> Path:
    """On Windows, a path that keeps a name ending in a dot or a space as it is."""
    if os.name != "nt":
        return path
    if _dotted(path):
        full = os.path.join(os.path.abspath(path.parent), path.name)
    else:
        full = os.path.abspath(path)
    if full.startswith("\\\\?\\"):
        return Path(full)
    if full.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + full[2:])
    return Path("\\\\?\\" + full)


def _often_binary(path: Path) -> bool:
    return (path.suffix.lower() in OFTEN_BINARY or path.name in {".DS_Store", ".coverage"}
            or path.name.startswith(".coverage."))


def text_files(root: Path, self_path: Path, unreadable: list[str] | None = None,
               skipped: list[str] | None = None) -> Iterator[tuple[str, str]]:
    """Yield (relpath, text) for the file `root`, or for each file to scan under it.

    A file that cannot be read as UTF-8 text is not yielded, nor is one that holds a NUL
    (UTF-16 without a mark) unless its name is often binary. Its relpath goes to
    `unreadable`, less those of often binary names that were opened and are not text,
    which go to `skipped`. A folder that cannot be listed, and an entry that is neither
    file nor folder (a device, a broken link), go to `unreadable` too.
    """
    if _dotted(root):
        root = _verbatim(root)
    if not root.exists():
        raise FileNotFoundError(f"path not found: {root}")
    single = not root.is_dir()
    try:
        paths = [root] if single else sorted(root.rglob("*"))
    except FileNotFoundError:  # Python 3.11 stops at a folder that cannot be entered
        if os.name != "nt":
            raise
        paths = None
    # Such a folder is listed by its parent but cannot be entered under its plain path.
    if os.name == "nt" and not single and (paths is None or any(map(_dotted, paths))):
        root = _verbatim(root)
        paths = sorted(root.rglob("*"))
    for path in paths:
        rel = path.name if single else str(path.relative_to(root))
        if not single and _should_skip(rel, path):
            continue
        if path.is_dir():
            try:
                os.scandir(path).close()
            except OSError:  # rglob passes over it in silence
                if unreadable is not None:
                    unreadable.append(rel)
            continue
        if not path.is_file():
            if unreadable is not None:
                unreadable.append(rel)
            continue
        # Never flag the scanner on its own pattern literals.
        if path.name == self_path.name and self_path.exists() and path.samefile(self_path):
            continue
        expected = _often_binary(path)
        try:
            if expected and path.stat().st_size > HEAD_BYTES:
                with path.open("rb") as head:  # fails here without reading the rest
                    codecs.getincrementaldecoder("utf-8")().decode(head.read(HEAD_BYTES))
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = None
        except OSError:  # nobody knows what it holds
            text, expected = None, False
        if text is None or ("\0" in text and not expected):
            names = skipped if expected else unreadable
            if names is not None:
                names.append(rel)
            continue
        yield rel, text


def scan_tree(root: Path, allow: list[re.Pattern[str]], self_path: Path,
              unreadable: list[str] | None = None,
              skipped: list[str] | None = None) -> list[tuple]:
    """Return findings as (relpath, lineno, category, snippet)."""
    findings: list[tuple] = []
    patterns = load_patterns()
    for rel, text in text_files(root, self_path, unreadable, skipped):
        for lineno, line in enumerate(text.splitlines(), 1):
            allowed = [m.span() for a in allow for m in a.finditer(line)]
            for category, pat in patterns.items():
                for m in _matches(category, pat, line):
                    hit = m.group(0)
                    if category == "email" and EMAIL_ALLOW.fullmatch(_plain_address(hit)):
                        continue
                    if any(start <= m.start() and m.end() <= end for start, end in allowed):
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
    skipped: list[str] = []
    try:
        findings = scan_tree(root, _load_allow(args.allow), self_path, unreadable, skipped)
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
    print(f"OK: no private data found in {root} ({private} the private patterns; "
          f"{len(skipped)} file(s) skipped as not text).")
    sys.exit(0)


if __name__ == "__main__":
    main()
