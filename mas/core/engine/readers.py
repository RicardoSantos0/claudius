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
import re
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from core.utils.log_helpers import connect_readonly, payload_dispatch_id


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
    except sqlite3.OperationalError:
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


_NOT_A_RULING = re.compile(r"\b(?:would|could|should|may|might)\b", re.I)
_PROPOSED = re.compile(r"\bpropos(?:al|ed)\s+to\s*$", re.I)
_TURNED_DOWN = re.compile(r"\b(?:rejected|declined|withdrawn)\b", re.I)


def _superseded_in(text: str) -> list[str]:
    """Decision ids that `text` supersedes.

    A verb is negated when a negation word stands earlier in its own clause ("does not in any
    way supersede", "no longer supersedes", "nothing here supersedes", "neither supersedes nor
    changes"); a clause ends at . ; : , ! ? or a line break. A supersession that is only asked,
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
        if (_NEGATION.search(clause) or _NOT_A_RULING.search(clause) or _PROPOSED.search(before)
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
    own = str(log[index].get("decision_id") or "")
    if not own:
        return None
    by_field = log[index].get("superseded_by")
    if by_field:
        return str(by_field if isinstance(by_field, str) else by_field[-1])
    for later in reversed(log[index + 1:]):
        named = later.get("supersedes")
        named = [named] if isinstance(named, str) else list(named or [])
        for text in (later.get("value"), later.get("rationale")):
            if isinstance(text, str):
                named += _superseded_in(text)
        if own.lower() in {str(n).lower() for n in named}:
            return str(later.get("decision_id") or "") or None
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
            "decision_id": record.get("decision_id") or record.get("id") or "?",
            "date": str(record.get("recorded_at") or record.get("timestamp") or "")[:10],
            "source": record.get("source") or "-",
            "value": str(record.get("value") or record.get("rationale") or ""),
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
        if agent and record["to_agent"] != agent:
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
