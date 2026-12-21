"""
Minimal PostgreSQL adapter for MAS event and shared-state storage.

This is intentionally small and optional. It activates only when a PostgreSQL
URL is configured and `psycopg` is installed.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping, Optional


def is_postgres_url(db_url: str | None) -> bool:
    return bool(db_url and db_url.startswith(("postgresql://", "postgres://")))


@contextmanager
def connect(db_url: str) -> Iterator[object]:
    try:
        import psycopg  # type: ignore
    except Exception as exc:  # pragma: no cover - dependency-gated
        raise RuntimeError("psycopg is required for PostgreSQL backend support") from exc

    conn = psycopg.connect(db_url)
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_url: str) -> None:
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_events (
                    id BIGSERIAL PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    intent TEXT,
                    result_shape TEXT,
                    payload JSONB
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_events_project ON agent_events(project_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_events_agent ON agent_events(agent_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_events_action ON agent_events(action_type)")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS route_telemetry (
                    id BIGSERIAL PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    project_id TEXT,
                    agent_id TEXT,
                    route_action_id TEXT,
                    dispatch_id TEXT,
                    provider_catalog TEXT,
                    provider TEXT,
                    model TEXT,
                    provider_reported_model TEXT,
                    provider_request_id TEXT,
                    profile TEXT,
                    phase TEXT,
                    source TEXT,
                    verification_source TEXT,
                    stable_prefix_sha256 TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    escalated BOOLEAN NOT NULL DEFAULT FALSE,
                    latency_ms DOUBLE PRECISION,
                    input_tokens BIGINT,
                    output_tokens BIGINT,
                    cached_input_tokens BIGINT,
                    cache_creation_input_tokens BIGINT,
                    billable_input_tokens BIGINT,
                    cost_usd DOUBLE PRECISION,
                    quality_score DOUBLE PRECISION,
                    success BOOLEAN NOT NULL DEFAULT FALSE,
                    error_type TEXT
                )
                """
            )
            for name, sql_type in {
                "dispatch_id": "TEXT",
                "provider_reported_model": "TEXT",
                "provider_request_id": "TEXT",
                "verification_source": "TEXT",
                "stable_prefix_sha256": "TEXT",
                "cached_input_tokens": "BIGINT",
                "cache_creation_input_tokens": "BIGINT",
                "billable_input_tokens": "BIGINT",
            }.items():
                cur.execute(
                    f"ALTER TABLE route_telemetry "
                    f"ADD COLUMN IF NOT EXISTS {name} {sql_type}"
                )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_route_telemetry_catalog_profile "
                "ON route_telemetry(provider_catalog, profile)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_route_telemetry_timestamp "
                "ON route_telemetry(timestamp)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_route_telemetry_stable_prefix "
                "ON route_telemetry(stable_prefix_sha256)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_states (
                    project_id TEXT PRIMARY KEY,
                    state JSONB NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0,
                    render_hash TEXT
                )
                """
            )
            cur.execute(
                "ALTER TABLE shared_states ADD COLUMN IF NOT EXISTS "
                "version INTEGER NOT NULL DEFAULT 0"
            )
            cur.execute(
                "ALTER TABLE shared_states ADD COLUMN IF NOT EXISTS render_hash TEXT"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_graph (
                    id TEXT PRIMARY KEY,
                    type TEXT,
                    label TEXT,
                    meta JSONB
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_graph_edges (
                    id TEXT PRIMARY KEY,
                    source TEXT,
                    target TEXT,
                    relation TEXT,
                    meta JSONB
                )
                """
            )
        conn.commit()


def append_event(
    db_url: str,
    *,
    project_id: str,
    agent_id: str,
    action_type: str,
    timestamp: str,
    intent: str,
    result_shape: str,
    payload: dict,
) -> str:
    init_db(db_url)
    action_id = payload.get("id") or ""
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO agent_events(project_id, agent_id, action_type, timestamp, intent, result_shape, payload)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (project_id, agent_id, action_type, timestamp, intent, result_shape, json.dumps(payload)),
            )
        conn.commit()
    return action_id


def record_route_telemetry(db_url: str, metadata: Mapping[str, Any]) -> int:
    """Persist only the fixed route-telemetry metadata columns."""
    from core.engine.route_telemetry import (
        ROUTE_TELEMETRY_COLUMNS,
        sanitize_route_metadata,
    )

    init_db(db_url)
    values = sanitize_route_metadata(metadata)
    columns = ", ".join(ROUTE_TELEMETRY_COLUMNS)
    placeholders = ", ".join("%s" for _ in ROUTE_TELEMETRY_COLUMNS)
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO route_telemetry (timestamp, {columns}) "
                f"VALUES (%s, {placeholders}) RETURNING id",
                (
                    str(metadata.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                    *(values[name] for name in ROUTE_TELEMETRY_COLUMNS),
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return int(row[0])


def aggregate_route_telemetry(
    db_url: str,
    *,
    provider_catalog: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Aggregate the same privacy-safe route columns exposed by SQLite."""
    init_db(db_url)
    clauses: list[str] = []
    params: list[object] = []
    if provider_catalog is not None:
        clauses.append("provider_catalog = %s")
        params.append(provider_catalog)
    if profile is not None:
        clauses.append("profile = %s")
        params.append(profile)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) AS route_count,
                       COALESCE(SUM(CASE WHEN success THEN 1 ELSE 0 END), 0)
                           AS success_count,
                       AVG(CASE WHEN success THEN 1.0 ELSE 0.0 END) AS success_rate,
                       COALESCE(SUM(retry_count), 0) AS retry_count,
                       COALESCE(SUM(CASE WHEN escalated THEN 1 ELSE 0 END), 0)
                           AS escalation_count,
                       SUM(cost_usd) AS total_cost_usd,
                       COUNT(cost_usd) AS priced_route_count,
                       AVG(latency_ms) AS average_latency_ms,
                       AVG(quality_score) AS average_quality_score,
                       COUNT(quality_score) AS quality_scored_count,
                       COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                       COALESCE(SUM(
                           CASE WHEN verification_source = 'provider'
                                THEN cached_input_tokens ELSE 0 END
                       ), 0) AS cached_input_tokens,
                       COALESCE(SUM(
                           CASE WHEN verification_source = 'provider'
                                THEN cache_creation_input_tokens ELSE 0 END
                       ), 0) AS cache_creation_input_tokens,
                       COALESCE(SUM(
                           CASE WHEN verification_source = 'provider'
                                THEN billable_input_tokens ELSE 0 END
                       ), 0) AS billable_input_tokens,
                       COUNT(CASE
                           WHEN verification_source = 'provider'
                            AND cached_input_tokens IS NOT NULL THEN 1 END
                       ) AS cache_observation_count,
                       COUNT(CASE
                           WHEN verification_source = 'provider'
                            AND cached_input_tokens > 0 THEN 1 END
                       ) AS cache_hit_count,
                       COUNT(provider_request_id) AS provider_request_count
                FROM route_telemetry
                {where}
                """,
                params,
            )
            row = cur.fetchone()
            cur.execute(
                f"""
                SELECT stable_prefix_sha256, input_tokens, cached_input_tokens,
                       cache_creation_input_tokens, billable_input_tokens
                FROM route_telemetry
                {where + (' AND ' if where else 'WHERE ')}
                      verification_source = 'provider'
                  AND stable_prefix_sha256 IS NOT NULL
                """,
                params,
            )
            cache_rows = cur.fetchall()
    from core.engine.route_telemetry import aggregate_cache_economics

    cache_observations = int(row[15])
    return {
        "route_count": int(row[0]),
        "success_count": int(row[1]),
        "success_rate": float(row[2]) if row[2] is not None else None,
        "retry_count": int(row[3]),
        "escalation_count": int(row[4]),
        "total_cost_usd": float(row[5]) if row[5] is not None else None,
        "priced_route_count": int(row[6]),
        "average_latency_ms": row[7],
        "average_quality_score": row[8],
        "quality_scored_count": int(row[9]),
        "total_input_tokens": int(row[10]),
        "total_output_tokens": int(row[11]),
        "cached_input_tokens": int(row[12]),
        "cache_creation_input_tokens": int(row[13]),
        "billable_input_tokens": int(row[14]),
        "cache_observation_count": cache_observations,
        "cache_hit_count": int(row[16]),
        "cache_hit_rate": (
            int(row[16]) / cache_observations if cache_observations else None
        ),
        "provider_request_count": int(row[17]),
        "cache_by_stable_prefix": aggregate_cache_economics(
            [
                {
                    "stable_prefix_sha256": cache_row[0],
                    "input_tokens": cache_row[1],
                    "cached_input_tokens": cache_row[2],
                    "cache_creation_input_tokens": cache_row[3],
                    "billable_input_tokens": cache_row[4],
                }
                for cache_row in cache_rows
            ]
        ),
    }


def query_events(
    db_url: str,
    *,
    project_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    action_type: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    init_db(db_url)
    clauses = []
    params: list[object] = []
    if project_id:
        clauses.append("project_id = %s")
        params.append(project_id)
    if agent_id:
        clauses.append("agent_id = %s")
        params.append(agent_id)
    if action_type:
        clauses.append("action_type = %s")
        params.append(action_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT id, project_id, agent_id, action_type, timestamp, intent, result_shape, payload "
                f"FROM agent_events {where} ORDER BY id DESC LIMIT %s",
                params,
            )
            rows = cur.fetchall()
    normalized = []
    for row in rows:
        item = dict(row)
        payload = item.get("payload")
        if payload is not None and not isinstance(payload, str):
            item["payload"] = json.dumps(payload)
        normalized.append(item)
    return normalized


def query_by_action_id(db_url: str, action_id: str) -> Optional[dict]:
    init_db(db_url)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, project_id, agent_id, action_type, timestamp, intent, result_shape, payload
                FROM agent_events
                WHERE payload->>'id' = %s
                ORDER BY id DESC
                LIMIT 1
                """,
                (action_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    item = dict(row)
    if item.get("payload") is not None and not isinstance(item["payload"], str):
        item["payload"] = json.dumps(item["payload"])
    return item


def upsert_shared_state(db_url: str, project_id: str, state: dict,
                        version: int | None = None,
                        render_hash: str | None = None) -> None:
    """Mirror a state row. Version and render hash are kept unless supplied."""
    init_db(db_url)
    now = datetime.now(timezone.utc).isoformat()
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO shared_states(project_id, state, updated_at, version, render_hash)
                VALUES (%s, %s::jsonb, %s, COALESCE(%s, 0), %s)
                ON CONFLICT (project_id)
                DO UPDATE SET state = EXCLUDED.state, updated_at = EXCLUDED.updated_at,
                    version = COALESCE(%s, shared_states.version),
                    render_hash = COALESCE(%s, shared_states.render_hash)
                """,
                (project_id, json.dumps(state), now, version, render_hash,
                 version, render_hash),
            )
        conn.commit()


def get_shared_state_row(db_url: str, project_id: str) -> Optional[dict]:
    """The state with its version and render hash, or None when there is no row."""
    init_db(db_url)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT state, version, render_hash FROM shared_states WHERE project_id = %s",
                (project_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    state = row.get("state")
    if isinstance(state, str):
        state = json.loads(state)
    return {"state": state, "version": row["version"], "render_hash": row["render_hash"]}


def get_shared_state(db_url: str, project_id: str) -> Optional[dict]:
    row = get_shared_state_row(db_url, project_id)
    return row["state"] if row else None


def commit_state(db_url: str, project_id: str, state: dict,
                 event: dict | list[dict] | None = None,
                 expected_version: int | None = None, adopt: bool = False,
                 extra=None) -> int | None:
    """Same contract as the SQLite adapter: row and events in one transaction.

    ``extra(conn)`` receives the open psycopg connection before the commit.

    Returns None for an unmigrated project; failures after that raise
    StateCommitError and roll back.
    """
    from core.adapters.sqlite_shared_state import StateCommitError

    current = None if adopt else get_shared_state_row(db_url, project_id)
    if not adopt and (current is None or current["render_hash"] is None):
        return None
    try:
        with connect(db_url) as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT version FROM shared_states WHERE project_id = %s FOR UPDATE",
                        (project_id,),
                    )
                    row = cur.fetchone()
                    version = row[0] if row else 0
                    if expected_version is not None and not adopt and version != expected_version:
                        raise StateCommitError(
                            f"state version is {version}, expected {expected_version}: "
                            "another writer committed first; reload and retry"
                        )
                    cur.execute(
                        """
                        INSERT INTO shared_states(project_id, state, updated_at, version, render_hash)
                        VALUES (%s, %s::jsonb, %s, %s, '')
                        ON CONFLICT (project_id) DO UPDATE SET state = EXCLUDED.state,
                            updated_at = EXCLUDED.updated_at, version = EXCLUDED.version,
                            render_hash = COALESCE(shared_states.render_hash, '')
                        """,
                        (project_id, json.dumps(state),
                         datetime.now(timezone.utc).isoformat(), version + 1),
                    )
                    for event in ([event] if isinstance(event, dict) else event or []):
                        from core.utils.log_helpers import make_log_entry
                        entry = make_log_entry(
                            agent_id=event["agent_id"], action_type=event["action_type"],
                            intent=event["intent"], result_shape=event.get("result_shape", ""),
                        )
                        entry["params"]["inputs"] = event.get("payload") or {}
                        cur.execute(
                            """
                            INSERT INTO agent_events(project_id, agent_id, action_type, timestamp,
                                                     intent, result_shape, payload)
                            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                            """,
                            (project_id, event["agent_id"], event["action_type"],
                             datetime.now(timezone.utc).isoformat(), event["intent"],
                             event.get("result_shape", ""), json.dumps(entry)),
                        )
                if extra:
                    extra(conn)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except StateCommitError:
        raise
    except Exception as exc:
        raise StateCommitError(f"state commit failed: {exc}") from exc
    return version + 1


def record_render_hash(db_url: str, project_id: str, version: int, render_hash: str) -> None:
    """Record the hash of the files rendered from ``version``; a newer version wins."""
    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE shared_states SET render_hash = %s WHERE project_id = %s AND version = %s",
                (render_hash, project_id, version),
            )
        conn.commit()


def query_graph_node(db_url: str, node_id: str) -> Optional[dict]:
    init_db(db_url)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, type, label, meta FROM agent_graph WHERE id = %s",
                (node_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    item = dict(row)
    if item.get("meta") is not None and not isinstance(item["meta"], str):
        item["meta"] = json.dumps(item["meta"])
    return item


def query_graph_edges(db_url: str, node_id: str, limit: int = 10) -> list[dict]:
    init_db(db_url)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, source, target, relation, meta
                FROM agent_graph_edges
                WHERE source = %s OR target = %s
                LIMIT %s
                """,
                (node_id, node_id, limit),
            )
            rows = cur.fetchall()
    normalized = []
    for row in rows:
        item = dict(row)
        if item.get("meta") is not None and not isinstance(item["meta"], str):
            item["meta"] = json.dumps(item["meta"])
        normalized.append(item)
    return normalized


def semantic_search(db_url: str, query: str, project_id: str | None = None, limit: int = 5) -> list[dict]:
    init_db(db_url)
    if not query or not query.strip():
        return []
    clauses = ["(intent ILIKE %s OR CAST(payload AS TEXT) ILIKE %s)"]
    params: list[object] = [f"%{query}%", f"%{query}%"]
    if project_id:
        clauses.append("project_id = %s")
        params.append(project_id)
    params.append(limit)
    where = " AND ".join(clauses)
    with connect(db_url) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, project_id, agent_id, action_type, timestamp, intent, result_shape, payload
                FROM agent_events
                WHERE {where}
                ORDER BY id DESC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
    normalized = []
    for row in rows:
        item = dict(row)
        if item.get("payload") is not None and not isinstance(item["payload"], str):
            item["payload"] = json.dumps(item["payload"])
        normalized.append(item)
    return normalized


def dict_row(cursor):  # pragma: no cover - tiny adapter
    columns = [col.name for col in cursor.description]
    def _make(row):
        return dict(zip(columns, row))
    return _make
