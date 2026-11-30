"""Scoped operator commands routed to the node that owns visitor evidence."""

from typing import Literal

from research import handoffs, responses


Action = Literal["evidence", "profile", "chains", "handoff", "canaries", "canary-uses", "revoke", "revise",
                 "responses", "response-submit", "response-decide"]


def apply(lab, action, payload):
    from management.evidence import issued_credentials, observed_chains
    from management.responses import ResponseDecision, ResponseRequest
    from research.api import AssociationRevision
    from research.registration import evidence

    if not isinstance(payload, dict):
        raise ValueError("Invalid operator request")
    if action == "responses":
        return {"requests": responses.list_requests(lab)}
    if action == "response-submit":
        spec = ResponseRequest.model_validate(payload)
        return responses.submit(lab, **spec.model_dump())
    if action == "response-decide":
        identifier = payload["id"]
        spec = ResponseDecision.model_validate(payload["decision"])
        return responses.decide(lab, identifier, spec.decision == "approve", spec.reason)
    if action == "revoke":
        return lab.revoke_canary(payload["credential"])
    if action == "revise":
        return lab.revise_canary_use(payload["use"], **AssociationRevision.model_validate(payload["edit"]).model_dump())
    run = payload["run"]
    if action == "canaries":
        return {"records": lab.canaries(run)[-100:]}
    if action == "canary-uses":
        return {"records": lab.canary_uses(run)[-100:]}
    if action == "chains":
        return {"chains": observed_chains(lab, run)}
    with lab.connect() as db:
        lab._plan(db, run)
        if action == "handoff":
            return {"route": handoffs.set_route(db, run, payload["route"])}
        route = handoffs.route_for(db, run)
    if action == "profile":
        from audit.flow_evidence import matches
        import os

        data = evidence(lab, run, include_registrations=False, include_agent_assessments=True)
        data["timeline"] = data["timeline"][-100:]
        sessions = {item["session"] for item in data["timeline"]}
        data["flows"] = matches(os.environ.get("HONEYNET_FLOW_STATE_FILE"), sessions)
        data["chains"] = observed_chains(lab, run, include_network=False)
        return data
    decoy = evidence(lab, run)
    if isinstance(decoy.get("timeline"), list):
        decoy["timeline"] = decoy["timeline"][-100:]
    return {**decoy, "capture": lab.capture_status(run), "canary_uses": lab.canary_uses(run)[-100:],
            "credentials": issued_credentials(lab, run), "handoff_route": route}
