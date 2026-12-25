#!/usr/bin/env python3
"""Release verification: freeze, compare, code-unchanged, same-bytes, manifest.

Every command prints one JSON object to stdout. A check exits 0 when it passes and 1
when it fails; a usage error exits 2. Only the standard library is used, so the script
runs in any project environment.

  freeze          record code digests and printed numbers of each file before integration
  compare         re-read the frozen files and compare their numbers within stated tolerances
  code-unchanged  prove each code cell or module has the same syntax tree as when frozen
  same-bytes      assert a released file or folder is byte-identical to the approved one
  manifest        write the sha256 of each published file
  check-manifest  re-hash the files a manifest lists
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import re
import sys
from pathlib import Path

# A number that is not part of an identifier or of a longer dotted token.
_NUMBER = re.compile(r"(?<![\w.])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?(?!\w)")
# An IPython magic or shell line, which is not Python but is still code.
_MAGIC = re.compile(r"^(\s*)([%!].*)$")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        raise ValueError(f"{path} is outside the root {root}") from None


def _files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for path in paths:
        if path.is_dir():
            out.extend(sorted(p for p in path.rglob("*") if p.is_file()))
        elif path.is_file():
            out.append(path)
        else:
            raise ValueError(f"{path} does not exist")
    return out


def _text(value) -> str:
    return "".join(value) if isinstance(value, list) else (value or "")


def _notebook_cells(path: Path) -> list[dict]:
    """The code cells of a notebook, in order."""
    cells = json.loads(path.read_text(encoding="utf-8")).get("cells", [])
    return [c for c in cells if c.get("cell_type") == "code"]


def ast_digest(source: str) -> str:
    """sha256 of the syntax tree: comments, blank lines, spacing and line endings drop out.

    A magic or shell line becomes a string literal of its text, so changing it still
    changes the digest. Source that does not parse is digested as normalised text.
    """
    lines = [_MAGIC.sub(lambda m: m.group(1) + repr(m.group(2).rstrip()), line)
             for line in source.replace("\r\n", "\n").split("\n")]
    try:
        dumped = ast.dump(ast.parse("\n".join(lines)))
    except SyntaxError:
        dumped = "unparsed:" + "\n".join(line.rstrip() for line in lines).strip()
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def code_units(path: Path) -> list[tuple[str, str]]:
    """(label, source) for each code cell of a notebook, or the whole of a .py module."""
    if path.suffix == ".ipynb":
        return [(f"code cell {i}", _text(c.get("source"))) for i, c in enumerate(_notebook_cells(path))]
    if path.suffix == ".py":
        return [("module", path.read_text(encoding="utf-8"))]
    return []


def numbers_in_text(text: str, label: str, ignore: re.Pattern | None = None) -> list[tuple[str, float]]:
    return [(label, float(m.group()))
            for line in text.splitlines() if not (ignore and ignore.search(line))
            for m in _NUMBER.finditer(line)]


def numbers(path: Path, ignore: re.Pattern | None = None) -> list[tuple[str, float]]:
    """Numbers a file prints: notebook outputs, or the text of any non-code file."""
    if path.suffix == ".ipynb":
        found: list[tuple[str, float]] = []
        for i, cell in enumerate(_notebook_cells(path)):
            for output in cell.get("outputs", []):
                text = output.get("text") or (output.get("data") or {}).get("text/plain")
                found += numbers_in_text(_text(text), f"code cell {i}", ignore)
        return found
    if path.suffix == ".py":
        return []
    try:
        return numbers_in_text(path.read_bytes().decode("utf-8"), "file", ignore)
    except UnicodeDecodeError:
        return []


def freeze(paths: list[Path], root: Path, ignore_lines: str | None = None) -> dict:
    ignore = re.compile(ignore_lines) if ignore_lines else None
    files = {}
    for path in _files(paths):
        files[_rel(path, root)] = {
            "sha256": _sha256(path),
            "code": [[label, ast_digest(src)] for label, src in code_units(path)],
            "numbers": [[label, value] for label, value in numbers(path, ignore)],
        }
    return {"ignore_lines": ignore_lines, "files": files}


def compare_numbers(frozen: dict, root: Path, abs_tol: float, rel_tol: float) -> dict:
    ignore = re.compile(frozen["ignore_lines"]) if frozen.get("ignore_lines") else None
    mismatches, compared = [], 0
    for rel, record in frozen["files"].items():
        path = root / rel
        if not path.is_file():
            mismatches.append({"file": rel, "reason": "missing"})
            continue
        before, after = record["numbers"], numbers(path, ignore)
        if len(before) != len(after):
            mismatches.append({"file": rel, "reason": f"{len(before)} numbers before, {len(after)} after"})
            continue
        for (label, old), (_, new) in zip(before, after):
            compared += 1
            if not math.isclose(old, new, rel_tol=rel_tol, abs_tol=abs_tol):
                mismatches.append({"file": rel, "unit": label, "before": old, "after": new})
    return {"ok": not mismatches, "compared": compared, "abs_tol": abs_tol, "rel_tol": rel_tol,
            "mismatches": mismatches}


def code_unchanged(frozen: dict, root: Path) -> dict:
    changed, checked = [], 0
    for rel, record in frozen["files"].items():
        path = root / rel
        if not path.is_file():
            changed.append({"file": rel, "reason": "missing"})
            continue
        before = record["code"]
        after = [[label, ast_digest(src)] for label, src in code_units(path)]
        if len(before) != len(after):
            noun = "code cells" if path.suffix == ".ipynb" else "code units"
            changed.append({"file": rel, "reason": f"{noun} {len(before)} before, {len(after)} after"})
            continue
        for (label, old), (_, new) in zip(before, after):
            checked += 1
            if old != new:
                changed.append({"file": rel, "unit": label, "reason": "syntax tree differs"})
    return {"ok": not changed, "checked": checked, "changed": changed}


def _first_difference(a: bytes, b: bytes) -> int | None:
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return None if len(a) == len(b) else min(len(a), len(b))


def same_bytes(approved: Path, released: Path) -> dict:
    if approved.is_file() and released.is_file():
        pairs = {released.name: (approved, released)}
        differences = []
    elif approved.is_dir() and released.is_dir():
        a = {p.relative_to(approved).as_posix(): p for p in _files([approved])}
        r = {p.relative_to(released).as_posix(): p for p in _files([released])}
        differences = ([{"file": f, "reason": "only in approved"} for f in sorted(a.keys() - r.keys())]
                       + [{"file": f, "reason": "only in released"} for f in sorted(r.keys() - a.keys())])
        pairs = {f: (a[f], r[f]) for f in sorted(a.keys() & r.keys())}
    else:
        raise ValueError("compare two files or two folders")
    for name, (a_path, r_path) in pairs.items():
        offset = _first_difference(a_path.read_bytes(), r_path.read_bytes())
        if offset is not None:
            differences.append({"file": name, "reason": f"first difference at byte {offset}"})
    return {"ok": not differences, "files": len(pairs), "differences": differences}


def write_manifest(paths: list[Path], root: Path) -> dict:
    files = {_rel(p, root): _sha256(p) for p in _files(paths)}
    return {"algorithm": "sha256", "files": dict(sorted(files.items()))}


def check_manifest(manifest: dict, root: Path) -> dict:
    problems = []
    for rel, digest in manifest["files"].items():
        path = root / rel
        if not path.is_file():
            problems.append({"file": rel, "reason": "missing"})
        elif _sha256(path) != digest:
            problems.append({"file": rel, "reason": "sha256 differs"})
    return {"ok": not problems, "checked": len(manifest["files"]), "problems": problems}


def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write(path: str, record: dict) -> None:
    Path(path).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("freeze")
    p.add_argument("paths", nargs="+")
    p.add_argument("--root", default=".")
    p.add_argument("--out", required=True)
    p.add_argument("--ignore-lines", default=None, help="regex; output lines it matches hold no numbers")
    p = sub.add_parser("compare")
    p.add_argument("frozen")
    p.add_argument("--root", default=".")
    p.add_argument("--abs-tol", type=float, required=True)
    p.add_argument("--rel-tol", type=float, required=True)
    p = sub.add_parser("code-unchanged")
    p.add_argument("frozen")
    p.add_argument("--root", default=".")
    p = sub.add_parser("same-bytes")
    p.add_argument("approved")
    p.add_argument("released")
    p = sub.add_parser("manifest")
    p.add_argument("paths", nargs="+")
    p.add_argument("--root", default=".")
    p.add_argument("--out", required=True)
    p = sub.add_parser("check-manifest")
    p.add_argument("manifest")
    p.add_argument("--root", default=".")
    args = parser.parse_args(argv)

    try:
        root = Path(getattr(args, "root", "."))
        if args.command == "freeze":
            record = freeze([Path(p) for p in args.paths], root, args.ignore_lines)
            _write(args.out, record)
            result = {"ok": True, "files": len(record["files"]), "out": args.out}
        elif args.command == "compare":
            result = compare_numbers(_load(args.frozen), root, args.abs_tol, args.rel_tol)
        elif args.command == "code-unchanged":
            result = code_unchanged(_load(args.frozen), root)
        elif args.command == "same-bytes":
            result = same_bytes(Path(args.approved), Path(args.released))
        elif args.command == "manifest":
            record = write_manifest([Path(p) for p in args.paths], root)
            _write(args.out, record)
            result = {"ok": True, "files": len(record["files"]), "out": args.out}
        else:
            result = check_manifest(_load(args.manifest), root)
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
