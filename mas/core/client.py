"""Typed read-only client over the core read layer (prop-020 item 5, prop-029).

A shell-capable client on any surface asks the same questions as the MCP tools,
and filters locally instead of streaming large payloads into its context. The
module imports `core.engine.readers` and nothing else from the core: no
SharedStateManager, no handoff engine, no `init_db`. Every store connection in
`readers` opens `mode=ro`. Writes stay in the CLI and MCP tools.
"""

from __future__ import annotations

from typing import Any

from core.engine import readers


class MasReader:
    """Read-only access to one project's governed state."""

    def __init__(self, project_id: str, agent_id: str | None = None) -> None:
        self.project_id = project_id
        self.agent_id = agent_id

    def state(self, paths: list[str] | None = None) -> dict[str, Any]:
        return readers.state(self.project_id, paths, agent_id=self.agent_id)

    def decisions(self, filter: str | None = None) -> list[dict[str, Any]]:
        return readers.decisions(self.project_id, filter)

    def handoffs(
        self, status: str | None = None, agent: str | None = None
    ) -> list[dict[str, Any]]:
        return readers.handoffs(self.project_id, status, agent)

    def dispatches(
        self, agent: str | None = None, since: str | None = None
    ) -> list[dict[str, Any]]:
        return readers.dispatches(self.project_id, agent, since)

    def events(
        self, action_type: str | None = None, limit: int = 20, event_id: str | None = None
    ) -> list[dict[str, Any]]:
        return readers.events(self.project_id, action_type, limit, event_id)

    def query(
        self,
        source: str,
        fields: list[str] | None = None,
        where: list[dict[str, Any]] | None = None,
        limit: int = readers.DEFAULT_LIMIT,
        offset: int = 0,
        count_only: bool = False,
        search: str | None = None,
    ) -> dict[str, Any]:
        """The same call as the MCP tool `mas_query`; see `readers.query`."""
        return readers.query(
            self.project_id, source, fields, where, limit, offset, count_only,
            agent_id=self.agent_id, search=search,
        )
