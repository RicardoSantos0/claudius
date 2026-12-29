"""The core read layer (prop-020): every governed read lives here, once.

`mas state`, `mas pending`, `mas decisions`, `mas dispatches`, `mas events`,
`mas explain` and their MCP tools call these functions, so a read reachable in
one surface is reachable in the other. Each function opens the SQL store
read-only (a read never creates, migrates or locks the store), closes the
connection, and returns plain dicts and lists.

A migrated project answers from its SQL row, so a read works with
`shared_state.yaml` deleted. An unmigrated project falls back to the file.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from itertools import islice, zip_longest
from pathlib import Path
from typing import Any

import yaml

from core.engine.agent_ids import normalize_agent_id
from core.utils.log_helpers import connect_readonly, payload_dispatch_id

logger = logging.getLogger(__name__)


def _sqlite_path() -> Path | None:
    """The SQLite store path, or None when the backend is PostgreSQL."""
    from core.adapters import postgres_store
    from core.db import _resolved_db_url, _resolved_sqlite_path

    if postgres_store.is_postgres_url(_resolved_db_url(None)):
        return None
    return _resolved_sqlite_path(None)


def _state_row(project_id: str) -> dict | None:
    path = _sqlite_path()
    if path is None:
        from core.db import get_shared_state_row

        return get_shared_state_row(project_id)
    try:
        with connect_readonly(path) as conn:
            row = conn.execute(
                "SELECT state, render_hash FROM shared_states WHERE project_id = ?",
                (project_id,),
            ).fetchone()
    except sqlite3.DatabaseError as exc:
        logger.warning("shared state in %s cannot be read: %s", path, exc)
        return None
    if row is None:
        return None
    return {"state": json.loads(row["state"]), "render_hash": row["render_hash"]}


def _load_state(project_id: str) -> dict:
    row = _state_row(project_id)
    if row and row["render_hash"] is not None:
        return row["state"]
    from core.engine.shared_state_manager import SharedStateManager

    state_path = SharedStateManager(project_id).state_path
    if state_path.is_file():
        with open(state_path, encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    if row:
        return row["state"]
    raise LookupError(f"no shared state for project {project_id}")


def state(
    project_id: str, paths: list[str] | None = None, agent_id: str | None = None
) -> dict:
    """The shared state, or `{path: value}` for each dot path given (None when unset).

    With `agent_id` the state is first projected to the fields that agent may read.
    """
    data = _load_state(project_id)
    if agent_id:
        from core.engine.prompt_assembler import _project_state

        data = _project_state(data, agent_id)
    if not paths:
        return data
    found: dict[str, Any] = {}
    for path in paths:
        node: Any = data
        for part in path.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        found[path] = node
    return found


def decisions(project_id: str, filter: str | None = None) -> list[dict]:
    """The decision log; `filter` keeps records containing that text (case-insensitive)."""
    log = _load_state(project_id).get("decisions", {}).get("decision_log", []) or []
    if not filter:
        return list(log)
    needle = filter.lower()
    return [d for d in log if needle in json.dumps(d, default=str).lower()]


_SUPERSEDES = re.compile(
    r"supersede[sd]?\s+(?:the\s+|decisions?\s+)?(d-\d+(?:\s*(?:,|and)\s*d-\d+)*)", re.I
)


def _leaf_text(node: Any) -> str:
    """Every string value of a record, joined; keys are not searched."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return " ".join(_leaf_text(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return " ".join(_leaf_text(v) for v in node)
    return ""


_NEGATION = re.compile(r"\b(?:not|never|no|nothing|neither|nor|cannot)\b|n't\b", re.I)


# A finite "supersedes" joined by "and" or "but" to what precedes it has left the negation's
# reach; "supersede" and "superseded" may still share the negated auxiliary.
_NEW_PREDICATE = re.compile(
    r"\b(?:and|but)\s+(?:(?:also|instead|now|so|thus|therefore|it|this|that|which|\w+ly)\s+)*$", re.I)
_SHORT_KEYS = {"decision_id": "id", "value": "v", "rationale": "rat"}


def _decision_field(record: dict, key: str) -> Any:
    """The record's `key`, else its wire short form (`id`, `v`, `rat`)."""
    return record.get(key) or record.get(_SHORT_KEYS[key])


def _negated(clause: str, verb: str) -> bool:
    """Whether a negation in `clause` (the text before `verb`) governs the verb.

    A negation governs unless it sits in a hyphenated word that stops short of the verb ("the
    no-table rule"), or the verb opens a new predicate ("no longer keeps two tables and
    supersedes"). With "that" between the negation and the "and" or "but", the new predicate
    is still inside what is negated ("does not say that it replaces and supersedes"). A
    negated subject ("nothing here", "no part of this") governs every verb that follows it.
    """
    for word in _NEGATION.finditer(clause):
        compound = next(t for t in re.finditer(r"\S+", clause) if t.end() > word.start())
        if (re.search(r"\w-\w", compound.group()) and compound.end() < len(clause)
                and not compound.group().lower().startswith("no-one")):
            continue
        token, rest = word.group().lower(), clause[word.end():]
        subject = token in ("nothing", "neither", "nor") or (
            token == "no" and not re.match(r"\s+longer\b", rest, re.I))
        opened = _NEW_PREDICATE.search(rest)
        if (not subject and verb.lower().startswith("supersedes") and opened
                and not re.search(r"\bthat\b", rest[:opened.start()], re.I)):
            continue
        return True
    return False


_NOT_A_RULING = re.compile(r"\b(?:would|could|should|may|might)\b", re.I)
_PROPOSED = re.compile(r"\bpropos(?:al|ed)\s+to\s*$", re.I)
_TURNED_DOWN = re.compile(r"\b(?:rejected|declined|withdrawn)\b", re.I)


def _superseded_in(text: str) -> list[str]:
    """Decision ids that `text` supersedes.

    A verb is negated when a negation word earlier in its own clause governs it (see _negated:
    "does not in any way supersede", "no longer supersedes", "nothing here supersedes"); a
    clause ends at . ; : , ! ? or a line break. A supersession that is only asked,
    proposed, turned down or hypothetical marks nothing: a question mark ends its clause; it
    follows "proposal to" or "proposed to"; "would", "could", "should", "may" or "might" stands
    earlier in its clause; or "rejected", "declined" or "withdrawn" stands anywhere in its
    sentence (a sentence ends at . ! ? or a line break). A doubtful case is missed rather than
    a standing ruling hidden.
    """
    ids: list[str] = []
    for match in _SUPERSEDES.finditer(text):
        before, after = text[:match.start()], text[match.end():]
        clause = re.split(r"[.;:,!?\n]", before)[-1]
        sentence = re.split(r"[.!?\n]", before)[-1] + match.group(0) + re.split(r"[.!?\n]", after)[0]
        asked = re.search(r"[.;:,!?\n]", after)
        if (_negated(clause, match.group(0)) or _NOT_A_RULING.search(clause) or _PROPOSED.search(before)
                or (asked and asked.group() == "?") or _TURNED_DOWN.search(sentence)):
            continue
        ids += re.findall(r"d-\d+", match.group(1), re.I)
    return ids


def _term_pattern(term: str) -> re.Pattern:
    """The term as a whole token, ignoring case: `u1` does not match `u1x`."""
    body = r"\s+".join(re.escape(part) for part in term.split())
    return re.compile(rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])", re.I)


def _superseding_id(log: list[dict], index: int) -> str | None:
    """The latest later decision that names log[index] as superseded, if any."""
    own = str(_decision_field(log[index], "decision_id") or "")
    if not own:
        return None
    by_field = log[index].get("superseded_by")
    if by_field:
        return str(by_field if isinstance(by_field, str) else by_field[-1])
    for later in reversed(log[index + 1:]):
        named = later.get("supersedes")
        named = [named] if isinstance(named, str) else list(named or [])
        for text in (_decision_field(later, "value"), _decision_field(later, "rationale")):
            if isinstance(text, str):
                named += _superseded_in(text)
        if own.lower() in {str(n).lower() for n in named}:
            return str(_decision_field(later, "decision_id") or "") or None
    return None


def _rulings_naming(log: list[dict], terms: list[str]) -> list[dict]:
    """Decisions whose text holds any term as a whole token, newest first (prop-001).

    Each row: decision_id, date, source, value (full text), superseded_by (id or None).
    The log is append-only, so newest first is the log reversed.
    """
    patterns = [_term_pattern(t) for t in terms if t and t.strip()]
    rows = []
    for index, record in enumerate(log):
        if not isinstance(record, dict):
            continue
        text = _leaf_text(record)
        if not any(p.search(text) for p in patterns):
            continue
        rows.append({
            "decision_id": _decision_field(record, "decision_id") or "?",
            "date": str(record.get("recorded_at") or record.get("timestamp") or "")[:10],
            "source": record.get("source") or "-",
            "value": str(_decision_field(record, "value") or _decision_field(record, "rationale") or ""),
            "superseded_by": _superseding_id(log, index),
        })
    return rows[::-1]


def _handoff_status(handoff: dict) -> str:
    acceptance = handoff.get("acceptance")
    if isinstance(acceptance, dict) and acceptance.get("status"):
        return str(acceptance["status"])
    return str(handoff.get("acc") or "")


def handoffs(
    project_id: str, status: str | None = None, agent: str | None = None
) -> list[dict]:
    """Handoffs in history order, as flat records; `agent` matches the recipient."""
    history = _load_state(project_id).get("workflow", {}).get("handoff_history", []) or []
    records = []
    for h in history:
        record = {
            "handoff_id": h.get("handoff_id") or h.get("id"),
            "from_agent": h.get("from_agent") or h.get("from"),
            "to_agent": h.get("to_agent") or h.get("to"),
            "phase": h.get("phase"),
            "status": _handoff_status(h),
            "task_description": h.get("task_description") or h.get("task"),
            "created_at": h.get("created_at") or h.get("timestamp"),
            "answers_handoff": h.get("answers_handoff"),
            "dispatch_id": ((h.get("payload") or {}).get("dispatch_verification") or {}).get(
                "dispatch_id"
            ),
            "token_usage": h.get("token_usage"),
        }
        if status and record["status"] != status:
            continue
        if agent and normalize_agent_id(record["to_agent"]) != normalize_agent_id(agent):
            continue
        records.append(record)
    return records


def _payload(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return raw


def _event_record(row: dict) -> dict:
    payload = _payload(row.get("payload"))
    inputs = payload.get("params", {}).get("inputs", {}) if isinstance(payload, dict) else {}
    return {
        **row,
        "payload": payload,
        "action_id": payload.get("id") if isinstance(payload, dict) else None,
        "dispatch_id": row.get("dispatch_id") or payload_dispatch_id(inputs),
    }


def _event_rows(
    project_id: str,
    *,
    action_type: str | None = None,
    like: str | None = None,
    event_id: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Event rows newest first; `like` is a substring prefilter on the payload text."""
    path = _sqlite_path()
    clauses, params = ["project_id = ?"], [project_id]
    if action_type:
        clauses.append("action_type = ?")
        params.append(action_type)
    if like:
        clauses.append("payload LIKE ?")
        params.append(f"%{like}%")
    if event_id:
        if str(event_id).isdigit():
            clauses.append("id = ?")
            params.append(int(event_id))
        else:
            clauses.append("json_extract(payload, '$.id') = ?")
            params.append(event_id)
    if path is None:
        from core.db import query_events

        rows = query_events(project_id=project_id, action_type=action_type, limit=limit or 100000)
        if like:
            rows = [r for r in rows if like in str(r.get("payload"))]
        if event_id:
            rows = [r for r in rows if str(r.get("id")) == str(event_id)
                    or _event_record(r)["action_id"] == event_id]
        return rows
    sql = f"SELECT * FROM agent_events WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    try:
        with connect_readonly(path) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []


def events(
    project_id: str,
    action_type: str | None = None,
    limit: int = 20,
    event_id: str | None = None,
) -> list[dict]:
    """The latest `limit` events, oldest first, each with its numeric `id`, payload
    `action_id` (UUID) and `dispatch_id`. `event_id` is either the numeric id or the UUID.
    """
    rows = _event_rows(project_id, action_type=action_type, event_id=event_id, limit=limit)
    return [_event_record(r) for r in reversed(rows)]


def dispatches(
    project_id: str, agent: str | None = None, since: str | None = None
) -> list[dict]:
    """Dispatches, oldest first: id, agent, phase, time, route, receipt, paired handoffs.

    A dispatch is an `execution_route_selection` decision event. `receipt` is the
    `dispatch_receipt` event that consumed it (None if none), `served_handoff_id`
    the pending handoff it served, `handoff_id` the handoff its ingest recorded,
    and `telemetry` the route-telemetry row (None if none).
    """
    from core.engine.dispatch_lookup import normalize_agent_name
    from core.engine.route_telemetry import query_routes

    receipts: dict[str, dict] = {}
    for row in _event_rows(project_id, action_type="dispatch_receipt"):
        inputs = _payload(row.get("payload")).get("params", {}).get("inputs", {})
        if inputs.get("dispatch_id"):
            receipts.setdefault(str(inputs["dispatch_id"]), {
                "event_id": row["id"], "status": inputs.get("status"),
                "reported_provider": inputs.get("reported_provider"),
                "reported_model": inputs.get("reported_model"),
                "evidence": inputs.get("evidence"),
            })
    try:
        answered = {h["dispatch_id"]: h["handoff_id"] for h in handoffs(project_id)
                    if h["dispatch_id"]}
    except LookupError:
        answered = {}
    path = _sqlite_path()
    telemetry = {
        r["dispatch_id"]: r
        for r in (query_routes(path, project_id=project_id) if path else [])
        if r.get("dispatch_id")
    }

    found: list[dict] = []
    for row in reversed(_event_rows(
        project_id, action_type="decision_recorded", like="execution_route_selection"
    )):
        if since and str(row["timestamp"]) < since:
            continue
        record = _event_record(row)
        inputs = record["payload"].get("params", {}).get("inputs", {}) if isinstance(
            record["payload"], dict) else {}
        selection = inputs.get("route_selection")
        if inputs.get("decision_type") != "execution_route_selection" or not isinstance(
            selection, dict
        ):
            continue
        served = selection.get("agent_id") or row["agent_id"]
        if agent and normalize_agent_name(served) != normalize_agent_name(agent):
            continue
        dispatch_id = str(selection.get("dispatch_id") or "")
        found.append({
            "dispatch_id": dispatch_id,
            "agent_id": served,
            "phase": selection.get("phase"),
            "timestamp": row["timestamp"],
            "route": {k: selection.get(k) for k in (
                "provider", "model", "profile", "provider_catalog", "source")},
            "receipt": receipts.get(dispatch_id),
            "served_handoff_id": selection.get("served_handoff_id"),
            "handoff_id": answered.get(dispatch_id),
            "telemetry": telemetry.get(dispatch_id),
            "event_id": row["id"],
            "selection": selection,
        })
    return found


# ---------------------------------------------------------------------------
# query (prop-029): project, filter and page any read before it reaches a context
# ---------------------------------------------------------------------------

SOURCES = ("state", "decisions", "handoffs", "dispatches", "events", "memory")
DEFAULT_LIMIT, MAX_LIMIT, CHAR_CAP, SCAN_LIMIT = 50, 500, 8000, 5000


def _field(record: Any, path: str) -> Any:
    for part in path.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record


def _compare(op: str, actual: Any, wanted: Any) -> bool:
    try:
        if op == "eq":
            return actual == wanted
        if op == "ne":
            return actual != wanted
        if op == "in":
            return actual in wanted
        if op == "contains":
            if isinstance(actual, (list, tuple)):
                return wanted in actual
            return actual is not None and str(wanted).lower() in str(actual).lower()
        if op == "gte":
            return actual is not None and actual >= wanted
        return actual is not None and actual <= wanted  # lte
    except TypeError:
        return False


def _conditions(where: list | None) -> list[tuple[str, str, Any]]:
    """Validate `where`: a list of `{field, op, value}` (data, never code)."""
    parsed = []
    for cond in where or []:
        if not isinstance(cond, dict) or not {"field", "op", "value"} <= set(cond):
            raise ValueError(f"where condition needs field, op and value: {cond!r}")
        if cond["op"] not in ("eq", "ne", "in", "contains", "gte", "lte"):
            raise ValueError(f"unknown operator {cond['op']!r}; use eq, ne, in, contains, gte, lte")
        if cond["op"] == "in" and not isinstance(cond["value"], (list, tuple)):
            raise ValueError("operator 'in' needs a list value")
        parsed.append((cond["field"], cond["op"], cond["value"]))
    return parsed


def _quoted_words(text: str) -> str:
    """Quote the words FTS5 cannot read bare, such as `d-462` or `d-462/name`. Text that
    already quotes is left as written."""
    if '"' in text:
        return text
    return " ".join(f'"{w}"' if re.search(r"[^\w*]", w) else w for w in text.split())


def _memory_rows(project_id: str, text: str) -> list[dict]:
    """FTS5 matches (best first) over the indexed event payloads of one project: the
    decisions, rule records and close summaries recorded as events. Read-only."""
    path = _sqlite_path()
    if path is None:
        from core.db import semantic_search

        return [_event_record(r) for r in semantic_search(text, project_id, limit=SCAN_LIMIT)]
    sql = (
        "SELECT ae.* FROM agent_events_fts JOIN agent_events ae "
        "ON agent_events_fts.rowid = ae.id WHERE agent_events_fts MATCH ? "
        "AND ae.project_id = ? ORDER BY rank LIMIT ?"
    )
    try:
        with connect_readonly(path) as conn:
            rows = [dict(r) for r in conn.execute(sql, (text, project_id, SCAN_LIMIT))]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "unable to open" in str(exc):
            return []
        quoted = _quoted_words(text)
        if quoted != text:
            return _memory_rows(project_id, quoted)
        raise ValueError(f"cannot search memory for {text!r}: {exc}") from exc
    return [_event_record(r) for r in rows]


def query(
    project_id: str,
    source: str,
    fields: list[str] | None = None,
    where: list[dict] | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    count_only: bool = False,
    agent_id: str | None = None,
    search: str | None = None,
) -> dict:
    """Project, filter and page one read; the answer is compact and at most 8,000 characters.

    `source` is one of state, decisions, handoffs, dispatches, events or memory (an
    FTS5 search for `search` over the store's indexed events, best match first).
    `where` is a list of `{field, op, value}` conditions, all of which must hold; ops
    are eq, ne, in, contains, gte, lte, and fields are dot paths. `fields` keeps only
    those paths (each row becomes `{path: value}`). `limit` defaults to 50, at most
    500. `count_only` returns just the total. `agent_id` applies that agent's state
    projection to the `state` source. State is one row; events and memory scan at
    most 5,000 rows (`scan_limited` says so). Over the cap, trailing rows are
    dropped and `truncated` says how many.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}; use one of {', '.join(SOURCES)}")
    conditions = _conditions(where)
    limit, offset = max(1, min(int(limit), MAX_LIMIT)), max(0, int(offset))
    if source == "state":
        rows = [state(project_id, agent_id=agent_id)]
    elif source == "decisions":
        rows = decisions(project_id)
    elif source == "handoffs":
        rows = handoffs(project_id)
    elif source == "dispatches":
        rows = dispatches(project_id)
    elif source == "events":
        pushed = next((v for f, o, v in conditions if f == "action_type" and o == "eq"), None)
        rows = [_event_record(r) for r in reversed(
            _event_rows(project_id, action_type=pushed, limit=SCAN_LIMIT))]
    else:
        if not search or not search.strip():
            raise ValueError("source 'memory' needs search text")
        rows = _memory_rows(project_id, search)
    scan_limited = source in ("events", "memory") and len(rows) >= SCAN_LIMIT
    rows = [r for r in rows if all(_compare(o, _field(r, f), v) for f, o, v in conditions)]
    answer: dict[str, Any] = {"source": source, "total": len(rows)}
    if scan_limited:
        answer["scan_limited"] = SCAN_LIMIT
    if count_only:
        return answer
    page = rows[offset:offset + limit]
    if fields:
        page = [{f: _field(r, f) for f in fields} for r in page]
    answer.update(offset=offset, rows=page)

    def size() -> int:
        return len(json.dumps(answer, default=str, separators=(",", ":")))

    dropped = 0
    while answer["rows"] and size() > CHAR_CAP - 200:  # room for the notice
        answer["rows"] = answer["rows"][:-1]
        dropped += 1
    if dropped:
        answer["truncated"] = (
            f"{dropped} of {len(page)} rows dropped to stay under {CHAR_CAP} characters; "
            "name fewer fields, add a where condition, or page with offset"
        )
    return answer


# ---------------------------------------------------------------------------
# task memory (prop-033): what one dispatch needs, ranked and bounded
# ---------------------------------------------------------------------------

MEMORY_TOKENS = 1200
# A log of at most this many standing decisions is not ranked: named first, then the newest.
UNRANKED_LOG_DECISIONS = 25
# Running ceilings of the three tiers: decisions, close summaries and lessons, handoffs.
# A tier that does not fill its share leaves the rest to the next one.
_TIER_CEILINGS = (900, 1050, MEMORY_TOKENS)
_LINE_CHARS = 160
_WORD = re.compile(r"[A-Za-z0-9_-]{3,}")
_COMMON_WORDS = frozenset(
    "and the for with from into that this not are was its has have all any but per one two "
    "each them then than only also must should when which will can may".split())
_PHASE = ("(?:intake|specification|planning|capability_discovery|execution|review"
          "|evaluation|improvement|closed)")
# Task texts the engine writes when a reply names no work: the delegation record (now with a
# colon, before with brackets), the ingest record and the autonomous loop's parallel dispatch.
# The whole text has to match: a real task may begin with "Delegated to".
_PLACEHOLDER_TASK = re.compile(
    rf"\s*(?:Delegated to \S+(?::\s*requested by \S+ during {_PHASE}"
    rf"|\s*\(requested by \S+ during {_PHASE}\))"
    rf"|{_PHASE} phase output \(manual ingest\)"
    rf"|Execute {_PHASE} tasks)\s*")


def _words(text: str) -> list[str]:
    return [w for w in dict.fromkeys(_WORD.findall(text.lower())) if w not in _COMMON_WORDS]


def _short(text: Any) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= _LINE_CHARS else text[:_LINE_CHARS].rstrip() + "..."


def _decision_lines(log: list, task: str, unit_terms: list[str], rule_ids: list[str],
                    query: list[str], shown: str, recent: bool = False):
    """One line per standing decision the dispatch calls for, most wanted first: those the
    task names, then in turn the next of those naming the unit, those matching the task, the
    newest when `recent`, and those that set a rule in scope. In a log of at most
    UNRANKED_LOG_DECISIONS standing decisions, the named ones are followed by the newest
    instead. A superseded one, or one `shown` already lists, is left out."""
    from core.engine.standing_rules import best_matches

    records = [r for r in log if isinstance(r, dict) and _decision_field(r, "decision_id")]
    ids = [str(_decision_field(r, "decision_id")) for r in records]
    texts = [_leaf_text(r) for r in records]
    newest = range(len(records) - 1, -1, -1)

    named = [i for i in newest
             if re.search(rf"(?<![\w:-]){re.escape(ids[i])}(?![\w-])", task)]
    patterns = [_term_pattern(t) for t in unit_terms]
    of_unit = [i for i in newest if any(p.search(texts[i]) for p in patterns)]
    # "other-project:d-001/name" is another log's decision, so only a bare prefix counts.
    setting = {m.group(1) for r in rule_ids if (m := re.match(r"(d-[\w-]+)(?=/|$)", r))}
    of_rules = [i for i in newest if ids[i] in setting]
    turns = zip_longest(of_unit, best_matches(texts, query), newest if recent else [], of_rules)
    standing = (i for i in newest if not _superseding_id(records, i))
    short = len(list(islice(standing, UNRANKED_LOG_DECISIONS + 1))) <= UNRANKED_LOG_DECISIONS
    rest = newest if short else (i for turn in turns for i in turn)

    for index in dict.fromkeys([*named, *rest]):
        if index is None or f"- {ids[index]} (" in shown or _superseding_id(records, index):
            continue
        record = records[index]
        date = str(record.get("recorded_at") or record.get("timestamp") or "")[:10]
        value = _decision_field(record, "value") or _decision_field(record, "rationale") or ""
        yield f"- {ids[index]} ({date or 'undated'}): {_short(value)}"


def _family_lines(project_id: str, target_area: str, query: list[str], pending: list | tuple = ()):
    """Close-summary lines, routed lessons and other projects' rules of the lineage family
    (`mas init` files a project by the same function), best match first. `pending` holds
    event rows not yet in the store, newest first, read as if they were."""
    from core.db import query_events
    from core.engine.cross_project import _parse, family_for
    from core.engine.standing_rules import LESSON_EVENT, RULES_EVENT, best_matches

    areas = {row["project_id"]: _event_record(row)["payload"]["params"]["inputs"].get(
        "target_area") for row in query_events(action_type="project_initialized", limit=100000)}
    family = family_for(_parse(project_id)["slug"], target_area or areas.get(project_id))
    lines: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for action in ("project_closed", LESSON_EVENT, RULES_EVENT):
        rows = [r for r in pending if r["action_type"] == action]
        for row in [*rows, *query_events(action_type=action, limit=100000)]:  # newest first
            other = row["project_id"]
            if family_for(_parse(other)["slug"], areas.get(other)) != family:
                continue
            inputs = _event_record(row)["payload"]["params"]["inputs"]
            key = (action, other, str(inputs.get("key", "")))
            if key in seen:
                continue
            seen.add(key)
            if action == "project_closed":
                for line in str(inputs.get("project_summary") or "").splitlines():
                    text = line.strip().lstrip("-* ")
                    if text and not line.startswith("#"):
                        lines.append(f"- {other} at close: {_short(text)}")
            elif action == LESSON_EVENT:
                entry = inputs["entry"]
                lines.append(f"- {other} lesson ({entry.get('ref')}): {_short(entry['lesson'])}")
            elif other != project_id:  # this project's rules are in the Standing Rules block
                lines += [f"- {other} rule {r['id']}: {_short(r['text'])}"
                          for r in inputs["rules"] if r["status"] == "active"]
    lines = list(dict.fromkeys(lines))
    return [lines[i] for i in best_matches(lines, query)]


def _handoff_lines(history: list, serving_id: str, query: list[str]):
    """Earlier handoffs of the project: those matching the task, then the newest."""
    from core.engine.standing_rules import best_matches

    rows = []
    for h in history:
        handoff_id = str(h.get("handoff_id") or h.get("id") or "")
        task = h.get("task_description") or h.get("task")
        if handoff_id and task and handoff_id != serving_id:
            rows.append(f"- {handoff_id} to {h.get('to_agent') or h.get('to')} "
                        f"({_handoff_status(h) or 'open'}): {_short(task)}")
    order = [*best_matches(rows, query), *range(len(rows) - 1, -1, -1)]
    return [rows[i] for i in dict.fromkeys(order)]


def _task_memory(state: dict, agent_id: str, serving: dict, unit_terms: list[str],
                 rule_ids: list[str], shown: str = "", pending: list | tuple = ()) -> str:
    """The memory section of one dispatch, at most MEMORY_TOKENS; "" when nothing fits.

    The query is the agent's role, the serving handoff's task, the unit's names and the ids
    of the rules in scope. A blank or placeholder task text counts as no task: the project's
    goal and target area take its place, and the newest decisions take turns with the rest.
    `shown` is text the envelope already carries; `pending`, see _family_lines.
    """
    from core.utils.token_counter import TokenCounter

    project_id = str((state.get("core_identity") or {}).get("project_id") or "")
    definition = state.get("project_definition") or {}
    task = str(serving.get("task_description") or serving.get("task") or "")
    no_task = not task.strip() or bool(_PLACEHOLDER_TASK.fullmatch(task))
    if no_task:
        task = ""
    subject = task or f"{definition.get('project_goal') or ''} {definition.get('target_area') or ''}"
    query = list(dict.fromkeys(
        [*_words(subject), agent_id, *(t.lower() for t in unit_terms), *rule_ids]))
    log = (state.get("decisions") or {}).get("decision_log") or []
    history = (state.get("workflow") or {}).get("handoff_history") or []
    tiers = (
        ("Decisions (full text: mas decisions):",
         lambda: _decision_lines(log, task, unit_terms, rule_ids, query, shown, no_task)),
        ("From close summaries and routed lessons:",
         lambda: _family_lines(project_id, definition.get("target_area"), query, pending)),
        ("Earlier handoffs:",
         lambda: _handoff_lines(
             history, str(serving.get("handoff_id") or serving.get("id") or ""), query)),
    )
    counter = TokenCounter()
    out: list[str] = []
    used = 0
    for (title, lines), ceiling in zip(tiers, _TIER_CEILINGS):
        head = title
        for line in lines():
            cost = counter.count(f"{head}\n{line}\n" if head else f"{line}\n")
            if used + cost > ceiling:
                break
            out += [head, line] if head else [line]
            head, used = "", used + cost
    return "\n".join(out)
