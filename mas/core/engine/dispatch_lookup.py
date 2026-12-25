"""Does this dispatch id exist for this project and agent? (prop-020)

A dispatch is the `execution_route_selection` decision event written by
`ExecutionProfileRouter.record_route_selection`; the question is answered by
`readers.dispatches`, the one read path for dispatches. A reissued prompt records a
`dispatch_superseded` decision event for the dispatch it replaces (prop-017 item 2).
"""

from __future__ import annotations


def normalize_agent_name(name: str | None) -> str:
    """Hyphen and underscore forms of an agent name compare equal."""
    return str(name or "").strip().lower().replace("-", "_")


def find_dispatch(project_id: str, dispatch_id: str, agent_id: str) -> dict | None:
    """Return the route selection for `dispatch_id` served to `agent_id`, else None.

    A dispatch that a reissue replaced is not found, so no launch runs under it.
    Missing event storage counts as "no dispatch", never as proof of one.
    """
    from core.engine.readers import dispatches

    wanted = str(dispatch_id or "").strip().lower()
    if not wanted:
        return None
    try:
        found = dispatches(project_id, agent=agent_id)
        replaced = _superseded_ids(project_id)
    except Exception:
        return None
    for record in found:
        if record["dispatch_id"].lower() == wanted and record["dispatch_id"] not in replaced:
            return record["selection"]
    return None


SUPERSEDED = "dispatch_superseded"  # decision_type of the event, beside the route selections


def _superseded_ids(project_id: str) -> set:
    """Ids of the dispatches a reissue replaced."""
    from core.engine.readers import events

    replaced = set()
    for record in events(project_id, action_type="decision_recorded", limit=10_000_000):
        inputs = record["payload"].get("params", {}).get("inputs", {})
        if inputs.get("decision_type") == SUPERSEDED:
            replaced.add(inputs.get("dispatch_id"))
    return replaced


def open_dispatches(
    project_id: str, agent_id: str, phase: str, served_handoff_id: str | None
) -> list[str]:
    """Ids, oldest first, of the dispatches still waiting for this agent, phase and handoff.

    Open means no receipt consumed it, no handoff records it and no reissue replaced it.
    A selection stored as `enforced` is never open: only the autonomous loop (`mas run`)
    stores one, because it makes the model call itself and no receipt ever follows.
    Missing event storage counts as "none open", as in `find_dispatch`.
    """
    from core.engine.readers import dispatches

    try:
        found = dispatches(project_id, agent=agent_id)
        replaced = _superseded_ids(project_id)
    except Exception:
        return []
    return [
        d["dispatch_id"] for d in found
        if str(d["phase"] or "") == str(phase or "")
        and (d["served_handoff_id"] or None) == (served_handoff_id or None)
        and not d["receipt"] and not d["handoff_id"]
        and not d["selection"].get("enforced")
        and d["dispatch_id"] not in replaced
    ]


def open_dispatch_refusal(agent_id: str, open_ids: list[str]) -> str:
    return (
        f"dispatch {', '.join(open_ids)} for {agent_id} is still open in this phase: "
        "run the agent under it and ingest with that dispatch id, or replace it with --reissue"
    )


def supersede_dispatches(
    project_id: str, agent_id: str, phase: str, old_ids: list[str], new_id: str
) -> None:
    """Record that `new_id` replaces `old_ids`; a later receipt naming one of them is refused."""
    from core.engine.event_recorder import EventRecorder

    for old in old_ids:
        EventRecorder().record_simple(
            project_id=project_id, actor=agent_id, action_type="decision_recorded",
            intent=f"Dispatch {old} superseded by {new_id}", phase=phase or None,
            payload={"decision_type": SUPERSEDED, "dispatch_id": old, "superseded_by": new_id},
        )
