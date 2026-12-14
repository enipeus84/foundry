"""Read the decision an acquisition approval would make."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import Any
from zoneinfo import ZoneInfo

from foundry.application.capture import capture_date_text
from foundry.application.resources import FinancialResourceQuery, ResourceNotFound
from foundry.core.acquisition import EnvelopeProjection, Proposal, ProposalInbox, TelemetryStreamRegistry
from foundry.core.entities import EntityProjection
from foundry.eventlog import EventLog
from foundry.finance.pension_projection import (
    EVENT_KIND as PROVIDER_PROJECTION_EVENT,
    PensionProviderProjectionProjection,
)

_LONDON = ZoneInfo("Europe/London")
_VALUATION_EVENT = "finance.valuation.declared"
_PROJECTION_FIELDS = (
    "provider", "currency", "fund_low", "fund_medium", "fund_high",
    "income_low", "income_medium", "income_high",
    "growth_low_percent", "growth_medium_percent", "growth_high_percent",
    "income_basis", "source", "lineage", "retirement_age",
)
_LEGACY_VALUE_FIELDS = ("supplied_total", "quantity", "unit_price", "amount", "value")


def review_state(review: dict[str, Any]) -> str:
    canonical = json.dumps(review, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


def _date_fields(timestamp: float | None, observation: dict) -> dict:
    precision = observation.get("valid_at_precision", "not_recorded")
    if timestamp is None:
        as_of = label = None
    elif precision == "date":
        as_of = observation["valid_on"]
        label = capture_date_text(timestamp, observation)
    else:
        try:
            date = datetime.fromtimestamp(timestamp, _LONDON)
            as_of = date.isoformat()
            label = (capture_date_text(timestamp, observation) if precision == "instant" else
                     date.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
        except (ValueError, TypeError, OSError, OverflowError):
            as_of = label = None
    return {"as_of": as_of, "as_of_precision": precision, "as_of_label": label}


def _display_day(timestamp: float, observation: dict) -> str:
    if observation.get("valid_at_precision") == "date":
        return observation["valid_on"]
    return datetime.fromtimestamp(timestamp, _LONDON).date().isoformat()


def _valuation(payload: dict, observation: dict) -> dict:
    return {"value": payload.get("amount"), "currency": payload.get("currency"),
            "valuation_basis": payload.get("valuation_basis"), "source": payload.get("source"),
            **_date_fields(payload.get("as_of"), observation)}


def _illustration(payload: dict, observation: dict) -> dict:
    retirement = _date_fields(payload.get("retirement_at"), {
        "valid_at_precision": observation.get("retirement_at_precision", "not_recorded"),
        "valid_on": observation.get("retirement_on"),
    })
    return {**{field: payload.get(field) for field in _PROJECTION_FIELDS},
            "value": payload.get("fund_medium"),
            "retirement_at": retirement["as_of"], "retirement_at_precision": retirement["as_of_precision"],
            "retirement_at_label": retirement["as_of_label"],
            **_date_fields(payload.get("observed_at"), observation)}


def _observation(payload: dict) -> dict:
    data = payload.get("observation")
    return data if isinstance(data, dict) else {}


def _type(proposal: Proposal) -> str | None:
    return proposal.draft_events[0]["kind"] if proposal.draft_events else None


def _subject(proposal: Proposal) -> str | None:
    return proposal.observations[0].get("subject_id") if proposal.observations else None


class ObservationReview:
    """Build the same household-scoped decision for the website and MCP."""

    def __init__(self, log: EventLog, household_id: str):
        self.household_id = household_id
        self.inbox = ProposalInbox(log)
        self.streams = TelemetryStreamRegistry(log)
        self.envelopes = EnvelopeProjection(log).envelopes
        self.query = FinancialResourceQuery(log, household_id)
        self.parties = EntityProjection(log).parties
        self.events = {event["id"]: event for event in log.events()}
        self.pension_projections = PensionProviderProjectionProjection(log)
        self.proposal_times = {}
        self.canonical_events: dict[str, list[dict]] = {}
        for event in self.events.values():
            payload = event["payload"]
            if not isinstance(payload, dict):
                continue
            if event["kind"] == "core.observation_proposal.declared":
                self.proposal_times.setdefault(payload.get("id"), event["ts"])
            provenance = payload.get("provenance")
            if (isinstance(provenance, dict) and isinstance(provenance.get("proposal_id"), str)
                    and event["kind"] != "core.identity_alias.declared"):
                self.canonical_events.setdefault(provenance["proposal_id"], []).append(event)

    def pending(self) -> list[dict]:
        return [self._build(proposal) for proposal in self.inbox.proposals.values()
                if proposal.household_id == self.household_id and proposal.state == "pending"]

    def get(self, proposal_id: str) -> dict | None:
        proposal = self.inbox.proposals.get(proposal_id)
        if proposal is None or proposal.household_id != self.household_id:
            return None
        return self._build(proposal)

    def _resource(self, subject_id: str | None) -> tuple[dict | None, list[dict]]:
        if subject_id is None:
            return None, []
        try:
            resource = self.query.get_financial_resource(subject_id)
        except ResourceNotFound:
            return None, []
        owners = []
        for link in resource["ownership"]:
            party = self.parties.get(link["subject_id"])
            if party is not None and self.household_id in party.memberships:
                owners.append({"name": self.query._party_name(party), **link})
        return resource, owners

    def _valuation_history(self, subject_id: str) -> list[tuple[dict, dict]]:
        try:
            history = self.query.get_financial_resource_valuation(subject_id)["valuation_history"]
        except ResourceNotFound:
            return []
        result = []
        for record in history:
            event_id = record["canonical_valuation"]["event"]["canonical_id"]
            event = self.events.get(event_id)
            if event is not None:
                result.append((event, {**_valuation(event["payload"], _observation(event["payload"])),
                                      "event_id": event_id}))
        return result

    def _illustration_history(self, subject_id: str) -> list[tuple[dict, dict]]:
        records = self.pension_projections.for_account(subject_id, float("inf"))
        ordered = sorted(enumerate(records), key=lambda item: (item[1].observed_at, item[0]), reverse=True)
        result = []
        for _, record in ordered:
            event = self.events.get(record.event_id)
            if event is not None:
                result.append((event, {**_illustration(event["payload"], record.observation),
                                      "event_id": record.event_id}))
        return result

    def _build(self, proposal: Proposal) -> dict:
        observation = proposal.observations[0] if proposal.observations else {}
        kind, subject_id = _type(proposal), _subject(proposal)
        payload = proposal.draft_events[0]["payload"] if proposal.draft_events else {}
        resource, owners = self._resource(subject_id)
        stream = self.streams.streams.get(proposal.stream_id)
        active = bool(stream and stream.household_id == self.household_id and self.streams.is_active(stream.id)
                      and (resource is None or resource["status"] == "active"))
        history = []
        timestamp = observation.get("valid_at")
        if kind == _VALUATION_EVENT:
            label, time_key = "Valuation", "as_of"
            timestamp = payload.get(time_key)
            proposed = _valuation(payload, observation)
            if resource is not None:
                history = self._valuation_history(subject_id)
        elif kind == PROVIDER_PROJECTION_EVENT:
            label, time_key = "Pension illustration", "observed_at"
            timestamp = payload.get(time_key)
            proposed = _illustration(payload, observation)
            if resource is not None:
                history = self._illustration_history(subject_id)
        else:
            label = {"units": "Investment activity", "price": "Investment value update",
                     "balance": "Balance update"}.get(observation.get("kind"), "Captured information")
            time_key = None
            proposed = {"value": next((payload[key] for key in _LEGACY_VALUE_FIELDS if key in payload), None),
                        "currency": payload.get("currency") or observation.get("unit"),
                        **_date_fields(timestamp, observation)}

        related = sorted(item.id for item in self.inbox.proposals.values()
                         if item.id != proposal.id and item.state == "pending"
                         and item.household_id == self.household_id
                         and _subject(item) == subject_id and _type(item) == kind)
        canonical = self.canonical_events.get(proposal.id, [])
        current_event, current = history[0] if history else (None, None)
        incomplete = time_key is not None and (proposed["as_of"] is None
                     or not isinstance(proposed["value"], (int, float))
                     or not isinstance(proposed["currency"], str))
        if incomplete:
            time_key = None
        current_at = current_event["payload"][time_key] if current_event and time_key else None
        becomes_current = None
        if time_key is not None:
            becomes_current = (any(event["id"] == current["event_id"] for event in canonical)
                               if canonical and current else current_at is None or timestamp >= current_at)
        warnings = []
        if incomplete:
            warnings.append("The canonical draft is incomplete.")
        if not active and proposal.state == "pending":
            warnings.append("This capture target is retired or unavailable.")
        if time_key is not None:
            if becomes_current is False:
                warnings.append("The proposed observation is older than the current one."
                                if current_at is not None and timestamp < current_at else
                                "This observation will not replace the current one.")
            canonical_ids = {event["id"] for event in canonical}
            prior = [(event, record) for event, record in history if event["id"] not in canonical_ids]
            if any(_display_day(event["payload"][time_key], _observation(event["payload"]))
                   == _display_day(timestamp, observation) for event, _ in prior):
                warnings.append("An observation for the same date is already recorded.")
            comparison_fields = (("value", "currency") if kind == _VALUATION_EVENT else
                                 tuple(field for field in _PROJECTION_FIELDS if field not in {"source", "lineage"})
                                 + ("retirement_at",))
            if any(all(record[key] == proposed[key] for key in comparison_fields) for _, record in prior):
                warnings.append("Identical figures are already recorded.")
            staged_at = self.proposal_times.get(proposal.id)
            if staged_at is not None:
                future = (observation["valid_on"] > _display_day(staged_at, {})
                          if proposed["as_of_precision"] == "date" else timestamp > staged_at)
                if future:
                    warnings.append("The effective date was in the future when this proposal was staged.")
        if related:
            warnings.append("Another proposal for this resource and observation type is pending.")
        if resource and proposed["currency"] and proposed["currency"] != resource["currency"]:
            warnings.append("The proposed currency differs from the resource currency.")
        provider = resource.get("provider_name") if resource else None
        if provider and proposed.get("provider") and provider.casefold() != proposed["provider"].casefold():
            warnings.append("The illustration provider differs from the provider recorded for the pension.")
        labels = {"valuation_basis": "The property valuation basis was defaulted.",
                  "source": "The property valuation source was defaulted."}
        warnings.extend(labels[key] for key in observation.get("defaulted_fields", []) if key in labels)
        details = observation.get("evidence")
        if not details:
            warnings.append("Evidence details were not recorded.")
        elif details.get("retention") == "not_retained":
            warnings.append("The original evidence was not retained.")
        if details and details.get("declared_fields"):
            names = ", ".join(field.replace("_", " ") for field in details["declared_fields"])
            warnings.append(f"Fields stated by the operator include {names}.")
        if any(item.get("outcome") in {"ambiguous", "unresolved"} for item in proposal.resolutions):
            warnings.append("Identity requires explicit human review.")
        if any(item.get("duplicate_of") for item in proposal.resolutions):
            warnings.append("Semantic duplicate: reject or reconcile.")

        ordering = None
        if current_at is not None and current_event not in canonical:
            if timestamp == current_at:
                ordering = "The effective timestamps are equal. The later log entry takes precedence."
            elif (kind == _VALUATION_EVENT and {current["as_of_precision"], proposed["as_of_precision"]} == {"date", "instant"}
                  and _display_day(timestamp, observation)
                  == _display_day(current_at, _observation(current_event["payload"]))):
                ordering = "The dates match. The effective timestamps determine which valuation is current."

        effect = ("The proposal needs a complete draft before confirmation." if incomplete and proposal.state == "pending"
                  else self._effect(proposal, label, kind, proposed, becomes_current))
        envelope = self.envelopes.get(proposal.envelope_id)
        return {
            "proposal_id": proposal.id, "state": proposal.state, "resolution_reason": proposal.resolution_reason,
            "observation_kind": observation.get("kind"), "label": label, "subject_id": subject_id,
            "resource": resource, "owners": owners, "current": current, "proposed": proposed,
            "as_of": proposed["as_of"], "as_of_precision": proposed["as_of_precision"],
            "evidence": details, "evidence_grade": proposal.evidence_grade,
            "evidence_reference": observation.get("evidence_reference") or observation.get("external_document_ref"),
            "stream_active": active, "other_pending_proposal_ids": related, "warnings": warnings,
            "summary": effect, "becomes_current": becomes_current, "ordering": ordering,
            "canonical_event_id": canonical[0]["id"] if canonical and proposal.state == "confirmed" else None,
            "draft_event_kinds": [draft["kind"] for draft in proposal.draft_events],
            "audit": {"evidence_id": proposal.evidence_id, "envelope_id": proposal.envelope_id,
                      "source_identity": envelope.source_identity if envelope else None,
                      "identity_outcomes": [item.get("outcome", "unknown") for item in proposal.resolutions],
                      "observed_at_label": _date_fields(observation.get("observed_at"), observation)["as_of_label"],
                      "received_at": envelope.received_at if envelope else None,
                      "recorded_at": self.proposal_times.get(proposal.id),
                      "interpreter": f"{proposal.interpreter_id} {proposal.interpreter_version}"},
        }

    def _effect(self, proposal: Proposal, label: str, kind: str | None, proposed: dict,
                becomes_current: bool | None) -> str:
        if proposal.state != "pending":
            return f"{label} {proposal.state}."
        if kind == _VALUATION_EVENT:
            amount = self.query._money(proposed["value"], proposed["currency"])
            change = "It becomes the current value." if becomes_current else "The current value stays in place."
            return (f"Adds a {amount} valuation dated {proposed['as_of_label']}. {change} "
                    "Provider illustrations are unchanged.")
        if kind == PROVIDER_PROJECTION_EVENT:
            change = ("It becomes the latest recorded illustration." if becomes_current
                      else "The latest recorded illustration stays in place.")
            amount = self.query._money(proposed["fund_medium"], proposed["currency"])
            retirement = (f"age {proposed['retirement_age']:g}" if proposed["retirement_age"] is not None
                          else proposed["retirement_at_label"])
            return (f"Records the {proposed['provider']} illustration dated {proposed['as_of_label']} "
                    f"with a medium fund of {amount} at retirement ({retirement}). {change} "
                    "Pension balance and Net Worth are unchanged.")
        return f"Records the reviewed {label.lower()}."
