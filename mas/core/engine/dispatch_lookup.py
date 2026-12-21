"""Does this dispatch id exist for this project and agent? (prop-020)

A dispatch is the `execution_route_selection` decision event written by
`ExecutionProfileRouter.record_route_selection`; the question is answered by
`readers.dispatches`, the one read path for dispatches.
"""

from __future__ import annotations


def normalize_agent_name(name: str | None) -> str:
    """Hyphen and underscore forms of an agent name compare equal."""
    return str(name or "").strip().lower().replace("-", "_")


def find_dispatch(project_id: str, dispatch_id: str, agent_id: str) -> dict | None:
    """Return the route selection for `dispatch_id` served to `agent_id`, else None.

    Missing event storage counts as "no dispatch", never as proof of one.
    """
    from core.engine.readers import dispatches

    wanted = str(dispatch_id or "").strip().lower()
    if not wanted:
        return None
    try:
        found = dispatches(project_id, agent=agent_id)
    except Exception:
        return None
    for record in found:
        if record["dispatch_id"].lower() == wanted:
            return record["selection"]
    return None
