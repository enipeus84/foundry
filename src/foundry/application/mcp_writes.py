"""One governed MCP command; it remains on the proposal side of confirmation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from hashlib import sha256
import json
import re
from typing import Any
from unicodedata import category

from foundry.application.capture import (
    CaptureAudit, CaptureService, ProposalReceipt, capture_date_text, parse_capture_date,
)
from foundry.capture_contracts import CaptureValidationError
from foundry.core.acquisition import AcquisitionError
from foundry.core.capture_targets import CaptureTargetRegistry
from foundry.application.resources import (
    FinancialResourceCommandService, FinancialResourceQuery, ResourceCommandDenied, ResourceNotFound,
    financial_resource_update_command_digest,
)
from foundry.core.principal_authority import PrincipalHouseholdAuthority
from foundry.eventlog import EventLog
from foundry.integrity import IntegrityError
from foundry.finance.capture_targets import FinanceCaptureTargetResolver
from foundry.finance.entities import FinanceEntityProjection
from foundry.finance.pension_projection import (
    EVENT_KIND as PROVIDER_PROJECTION_EVENT,
    validate_pension_provider_projection,
)
from foundry.finance.mortgage_evidence import record_mortgage_evidence
from foundry.finance.runtime_bootstrap import bootstrap_finance_capture_targets


class McpWriteDenied(PermissionError):
    """MCP writes fail closed when authority or an eligible command is absent."""


class McpClientSafeDenied(McpWriteDenied):
    """An explicitly reviewed, bounded refusal that MCP may disclose."""


@dataclass(frozen=True)
class ResourceProposalReceipt:
    proposal_id: str
    operation: str


@dataclass(frozen=True)
class FinancialObservationProposalReceipt:
    """The MCP-facing receipt for an inert, reviewable capture proposal."""

    proposal_id: str
    envelope_id: str
    contract_id: str
    contract_version: str
    resource_id: str
    review_summary: str
    command_id: str


@dataclass(frozen=True)
class PensionProviderProjectionProposalReceipt:
    proposal_id: str
    envelope_id: str
    resource_id: str
    summary: str


@dataclass(frozen=True)
class MortgageEvidenceProposalReceipt:
    proposal_id: str
    obligation_id: str
    field: str


@dataclass(frozen=True)
class McpPensionProviderProjectionCapture:
    """The sole MCP path for provider-issued pension forecast evidence."""

    log: EventLog
    principal: str
    household_id: str
    client: str
    witness_model: str

    def _stream_id(self, resource_id: str) -> str | None:
        targets = CaptureTargetRegistry(self.log, FinanceCaptureTargetResolver(FinanceEntityProjection(self.log)))
        return next((target.id for target in targets.for_household(self.household_id)
                     if target.subject_id == resource_id and target.property == "pension_provider_projection"
                     and target.stream.confirmation_policy == "review_each"), None)

    def propose(self, *, resource_id: str, values: dict[str, Any], command_id: str,
                evidence_reference: str | None = None,
                evidence: dict[str, Any] | None = None) -> PensionProviderProjectionProposalReceipt:
        if not isinstance(command_id, str) or not command_id.strip():
            raise McpClientSafeDenied("command_id is required for idempotent capture")
        with self.log.writing():
            if not PrincipalHouseholdAuthority(self.log).permits_write(self.principal, self.household_id):
                raise McpClientSafeDenied("principal is not authorised to mutate this household")
            try:
                resource = FinancialResourceQuery(self.log, self.household_id).get_financial_resource(resource_id)
            except ResourceNotFound as exc:
                raise McpClientSafeDenied("pension resource is unavailable") from exc
            if resource["resource_type"] != "pension" or resource["status"] != "active":
                raise McpClientSafeDenied("resource is not an active pension")

            financial_fields = {key for key, value in values.items()
                                if value is not None and key not in {"source", "lineage"}}
            details = _capture_evidence(evidence, evidence_reference, financial_fields,
                                        client=self.client, model=self.witness_model)
            try:
                record, precision = _projection_capture_values(resource_id, values)
            except KeyError as exc:
                raise McpClientSafeDenied("provider illustration is incomplete") from exc
            except (TypeError, ValueError) as exc:
                raise McpClientSafeDenied(str(exc)) from exc
            if record.currency != resource["currency"]:
                raise McpClientSafeDenied("provider projection currency must match pension currency")

            request = {"operation": "propose_pension_provider_projection", "household_id": self.household_id,
                       "principal": self.principal, "resource_id": resource_id, "values": values,
                       "evidence_reference": evidence_reference}
            if details is not None:
                request["evidence"] = {key: value for key, value in details.items()
                                       if key not in {"client", "witness_model"}}
            digest = _proposal_digest(request)
            replay = _capture_replay(self.log, self.household_id, command_id, digest)
            if replay is not None:
                return PensionProviderProjectionProposalReceipt(
                    replay["proposal_id"], replay["envelope_id"], resource_id, replay["review_summary"])

            actor = f"mcp:{self.principal}"
            stream_id = self._stream_id(resource_id)
            if stream_id is None:
                bootstrap_finance_capture_targets(self.log, self.household_id, actor=actor)
                stream_id = self._stream_id(resource_id)
            if stream_id is None:
                raise McpClientSafeDenied("provider illustration capture target is unavailable")

            canonical = asdict(record)
            del canonical["event_id"]
            del canonical["observation"]
            fact = {
                "kind": "pension_provider_projection", "subject_id": resource_id,
                "valid_at": record.observed_at, "value": record.fund_medium, "unit": record.currency,
                "canonical_event": {"kind": PROVIDER_PROJECTION_EVENT, "payload": canonical},
                **precision,
            }
            if evidence_reference and evidence_reference.strip():
                fact["evidence_reference"] = evidence_reference.strip()
            if details is not None:
                fact["evidence"] = details
            retirement = (f"age {record.retirement_age:g}" if record.retirement_age is not None
                          else precision.get("retirement_on") or "stated retirement date")
            summary = (f"{record.provider} illustration · {record.currency} {record.fund_medium:,.2f} medium fund · "
                       f"{capture_date_text(record.observed_at, precision)} · retirement {retirement}")
            audit = {"origin": "mcp", "principal": self.principal, "request_id": command_id,
                     "client": self.client, "witness_model": self.witness_model}
            try:
                receipt = CaptureService(self.log, household_id=self.household_id).propose_fact(
                    self.household_id, stream_id, fact, actor=actor, channel="manual", external_ref=command_id,
                    payload={"review_summary": summary, "capture_audit": audit})
            except IntegrityError:
                raise
            except Exception as exc:
                raise McpWriteDenied("provider illustration proposal refused") from exc
            self.log.append("application.mcp_capture.proposed", {
                "operation": "propose_pension_provider_projection", "household_id": self.household_id,
                "command_id": command_id, "request_digest": digest, "resource_id": resource_id,
                "proposal_id": receipt.proposal_id, "envelope_id": receipt.envelope_id,
                "review_summary": summary, "principal": self.principal, "client": self.client,
                "witness_model": self.witness_model,
            }, actor=actor)
            return PensionProviderProjectionProposalReceipt(receipt.proposal_id, receipt.envelope_id, resource_id, summary)


def _projection_capture_values(resource_id: str, values: dict[str, Any]):
    values = dict(values)
    if "currency" not in values:
        raise KeyError("currency")
    values["observed_at"], precision = parse_capture_date(values["observed_at"], "observed_at")
    if values.get("retirement_at") is not None:
        values["retirement_at"], retirement = parse_capture_date(values["retirement_at"], "retirement_at")
        precision["retirement_at_precision"] = retirement["valid_at_precision"]
        if "valid_on" in retirement:
            precision["retirement_on"] = retirement["valid_on"]
    return validate_pension_provider_projection(resource_id, **values), precision


@dataclass(frozen=True)
class McpMortgageEvidenceCapture:
    """Governed MCP exposure of Finance's existing mortgage evidence event."""

    log: EventLog
    principal: str
    household_id: str
    client: str
    witness_model: str

    def _request(self, *, obligation_id: str, field: str, value: str | float,
                 effective_at: float, confidence: float, source: str, lineage: str,
                 unit_or_currency: str | None = None) -> dict[str, Any]:
        if not PrincipalHouseholdAuthority(self.log).permits_write(self.principal, self.household_id):
            raise McpClientSafeDenied("principal is not authorised to mutate this household")
        try:
            resource = FinancialResourceQuery(self.log, self.household_id).get_financial_resource(obligation_id)
        except ResourceNotFound as exc:
            raise McpClientSafeDenied("mortgage obligation is unavailable") from exc
        if (resource["resource_kind"] != "obligation" or resource["resource_type"] != "mortgage"
                or resource["status"] != "active"):
            raise McpClientSafeDenied("resource is not an active mortgage obligation")
        return {"obligation_id": obligation_id, "field": field, "value": value,
                "effective_at": effective_at, "confidence": confidence, "source": source,
                "lineage": lineage, "unit_or_currency": unit_or_currency}

    def propose(self, **values: Any) -> MortgageEvidenceProposalReceipt:
        request = self._request(**values)
        digest = _proposal_digest(request)
        proposal_id = f"mortgage-evidence-{digest[:24]}"
        for event in self.log.events():
            if (event["kind"] == "application.mcp_mortgage_evidence.proposed"
                    and event["payload"].get("proposal_id") == proposal_id):
                return MortgageEvidenceProposalReceipt(proposal_id, request["obligation_id"], request["field"])
        self.log.append("application.mcp_mortgage_evidence.proposed", {
            "proposal_id": proposal_id, "request_digest": digest,
            "household_id": self.household_id, "request": request,
            "principal": self.principal, "client": self.client, "witness_model": self.witness_model,
        }, actor=f"mcp:{self.principal}")
        return MortgageEvidenceProposalReceipt(proposal_id, request["obligation_id"], request["field"])

    #: Evidence fields whose canonical value can change capture eligibility.
    #: ``property_role`` is the only one the bootstrap's primary-residence
    #: proof reads; recording anything else cannot alter which targets exist.
    _CAPTURE_ELIGIBILITY_FIELDS = frozenset({"property_role"})

    def _refresh_capture_targets(self, field: str) -> None:
        """Re-run the existing idempotent bootstrap at the mutation boundary.

        Capture availability is derived from canonical state, so it must be
        recomputed when the state it depends on changes -- not only at web
        startup or resource creation. The bootstrap declares nothing it has
        already declared, and a refresh failure must never invalidate the
        canonical evidence that was just recorded.
        """
        if field not in self._CAPTURE_ELIGIBILITY_FIELDS:
            return
        try:
            bootstrap_finance_capture_targets(
                self.log, self.household_id, actor=f"mcp:{self.principal}")
        except (AcquisitionError, KeyError, TypeError, ValueError):
            return

    def execute(self, *, proposal_id: str, command_id: str, **values: Any) -> dict[str, Any]:
        if not isinstance(command_id, str) or not command_id.strip():
            raise McpClientSafeDenied("command_id is required for idempotent execution")
        request = self._request(**values)
        digest = _proposal_digest(request)
        for event in self.log.events():
            if event["kind"] == "application.mcp_mortgage_evidence.executed":
                payload = event["payload"]
                if payload.get("household_id") == self.household_id and payload.get("command_id") == command_id:
                    if payload.get("request_digest") != digest:
                        raise McpClientSafeDenied("command id was already used for different mortgage evidence")
                    return dict(payload["result"])
        proposal = next((event["payload"] for event in self.log.events()
                         if event["kind"] == "application.mcp_mortgage_evidence.proposed"
                         and event["payload"].get("proposal_id") == proposal_id), None)
        if proposal is None or proposal.get("household_id") != self.household_id \
                or proposal.get("request_digest") != digest:
            raise McpClientSafeDenied("proposal does not match the mortgage evidence")
        try:
            record = record_mortgage_evidence(self.log, actor=f"mcp:{self.principal}", **request)
        except (TypeError, ValueError) as exc:
            raise McpClientSafeDenied(str(exc)) from exc
        self._refresh_capture_targets(record.field)
        result = {"obligation_id": record.obligation_id, "field": record.field,
                  "value": record.value, "effective_at": record.effective_at,
                  "confidence": record.confidence, "source": record.source,
                  "lineage": record.lineage, "unit_or_currency": record.unit_or_currency,
                  "event_id": record.event_id}
        self.log.append("application.mcp_mortgage_evidence.executed", {
            "proposal_id": proposal_id, "command_id": command_id, "request_digest": digest,
            "household_id": self.household_id, "result": result, "principal": self.principal,
            "client": self.client, "witness_model": self.witness_model,
        }, actor=f"mcp:{self.principal}")
        return result


def _proposal_digest(values: dict[str, Any]) -> str:
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _capture_replay(log: EventLog, household_id: str, command_id: str, digest: str) -> dict | None:
    for event in log.events():
        if event["kind"] != "application.mcp_capture.proposed":
            continue
        payload = event["payload"]
        if payload.get("household_id") == household_id and payload.get("command_id") == command_id:
            if payload.get("request_digest") != digest:
                raise McpClientSafeDenied("command id was already used for a different capture")
            return payload
    return None


def _evidence_text(value: Any, field: str) -> str:
    if (not isinstance(value, str) or len(value) > 256
            or any(category(character) in {"Cc", "Cf"} for character in value)):
        raise McpClientSafeDenied(f"{field} must be text of at most 256 characters without control characters")
    return value


def _capture_evidence(evidence: dict[str, Any] | None, reference: str | None,
                      fields: set[str], *, client: str, model: str) -> dict[str, Any] | None:
    if reference is not None:
        _evidence_text(reference, "evidence_reference")
    if evidence is None:
        return None
    if not reference or not reference.strip():
        raise McpClientSafeDenied("evidence_reference is required when evidence details are supplied")
    required = {"kind", "retention", "observed_fields", "declared_fields"}
    if (not isinstance(evidence, dict) or not required <= set(evidence)
            or set(evidence) - (required | {"captured_at", "identity_shown"})):
        raise McpClientSafeDenied("evidence has missing or unsupported keys")
    kind = _evidence_text(evidence["kind"], "evidence kind")
    retention = _evidence_text(evidence["retention"], "evidence retention")
    if kind not in {"screenshot", "pdf", "statement", "operator_declaration"}:
        raise McpClientSafeDenied("evidence kind is unsupported")
    if retention not in {"operator_held", "not_retained"}:
        raise McpClientSafeDenied("evidence retention is unsupported")
    captured_at = evidence.get("captured_at")
    if captured_at is not None:
        _evidence_text(captured_at, "evidence captured_at")
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", captured_at):
                date.fromisoformat(captured_at)
            elif "T" in captured_at or " " in captured_at:
                datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            else:
                raise ValueError
        except ValueError as exc:
            raise McpClientSafeDenied("evidence captured_at must be an ISO date or timestamp") from exc
    identity = evidence.get("identity_shown")
    if identity is not None:
        _evidence_text(identity, "evidence identity_shown")
        if re.search(r"\d(?:[^\w]*\d){4}", identity):
            raise McpClientSafeDenied("account numbers in evidence identity_shown must be masked to the last four digits")
    observed, declared = evidence["observed_fields"], evidence["declared_fields"]
    if not isinstance(observed, list) or not isinstance(declared, list):
        raise McpClientSafeDenied("evidence observed_fields and declared_fields must be lists")
    supplied = [_evidence_text(field, "evidence field") for field in observed + declared]
    if set(supplied) != fields or len(supplied) != len(fields):
        raise McpClientSafeDenied("evidence field lists must cover every supplied financial field exactly once")
    return {"kind": kind, "retention": retention, "captured_at": captured_at,
            "identity_shown": identity, "observed_fields": sorted(observed),
            "declared_fields": sorted(declared), "client": _evidence_text(client, "client"),
            "witness_model": _evidence_text(model, "model")}


@dataclass(frozen=True)
class McpFinancialResourceWrites:
    log: EventLog
    principal: str
    household_id: str
    client: str
    witness_model: str

    def _propose(self, operation: str, values: dict[str, Any]) -> ResourceProposalReceipt:
        digest = _proposal_digest(values)
        proposal_id = f"resource-proposal-{digest[:24]}"
        for event in self.log.events():
            if (event["kind"] == "application.mcp_resource.proposed"
                    and event["payload"].get("proposal_id") == proposal_id):
                return ResourceProposalReceipt(proposal_id, operation)
        self.log.append("application.mcp_resource.proposed", {
            "proposal_id": proposal_id, "operation": operation,
            "request_digest": digest, "household_id": self.household_id,
            "request": values,
        }, actor=f"mcp:{self.principal}")
        return ResourceProposalReceipt(proposal_id, operation)

    def _proposal(self, proposal_id: str, operation: str, values: dict[str, Any]) -> None:
        if not proposal_id:
            raise McpWriteDenied("a valid prior proposal is required")
        digest = _proposal_digest(values)
        for event in self.log.events():
            payload = event["payload"]
            if (event["kind"] == "application.mcp_resource.proposed"
                    and payload.get("proposal_id") == proposal_id):
                if (payload.get("household_id") != self.household_id
                        or payload.get("operation") != operation
                        or payload.get("request_digest") != digest):
                    raise McpWriteDenied("proposal does not match the requested operation")
                return
        raise McpWriteDenied("a valid prior proposal is required")

    def propose_create(self, *, resource_type: str, currency: str, name: str | None = None,
                       provider: str | None = None, owner: str | None = None,
                       owners: list[str] | None = None,
                       liquidity_classification: str | None = None,
                       projection_authority: str | None = None,
                       secured_property_id: str | None = None) -> ResourceProposalReceipt:
        return self._propose("create_financial_resource", {
            "household_id": self.household_id, "resource_type": resource_type,
            "currency": currency, "name": name, "provider": provider,
            "owner": owner, "owners": owners,
            "liquidity_classification": liquidity_classification,
            "projection_authority": projection_authority,
            "secured_property_id": secured_property_id,
        })

    def create(self, *, resource_type: str, currency: str, name: str | None = None,
               provider: str | None = None, owner: str | None = None,
               owners: list[str] | None = None, liquidity_classification: str | None = None,
               projection_authority: str | None = None,
               secured_property_id: str | None = None,
               command_id: str, proposal_id: str | None = None) -> dict[str, Any]:
        if not command_id.strip():
            raise McpWriteDenied("command_id is required for idempotent execution")
        values = {"household_id": self.household_id, "resource_type": resource_type,
                  "currency": currency, "name": name, "provider": provider,
                  "owner": owner, "owners": owners,
                  "liquidity_classification": liquidity_classification,
                  "projection_authority": projection_authority,
                  "secured_property_id": secured_property_id}
        self._proposal(proposal_id or "", "create_financial_resource", values)
        try:
            return FinancialResourceCommandService(self.log).create_financial_resource(
                household_id=self.household_id, resource_type=resource_type, currency=currency,
                name=name, provider=provider, owner=owner, owners=owners,
                liquidity_classification=liquidity_classification,
                projection_authority=projection_authority,
                secured_property_id=secured_property_id,
                actor=f"mcp:{self.principal}", principal=self.principal, command_id=command_id,
                client=self.client, witness_model=self.witness_model)
        except ResourceCommandDenied as exc:
            raise McpWriteDenied(str(exc)) from exc

    def propose_pension_projection_authority(
            self, *, resource_id: str, projection_authority: str,
            reason: str, provider_name: str | None = None) -> ResourceProposalReceipt:
        return self._propose("declare_pension_projection_authority", {
            "household_id": self.household_id, "resource_id": resource_id,
            "projection_authority": projection_authority,
            "provider_name": provider_name, "reason": reason,
        })

    def declare_pension_projection_authority(
            self, *, resource_id: str, projection_authority: str, reason: str,
            command_id: str, provider_name: str | None = None,
            proposal_id: str | None = None) -> dict[str, Any]:
        """Execute a previously proposed projection-authority declaration.

        Reclassification passes through the same propose/confirm gate
        as every other resource mutation: it changes which authority may
        forecast the household's retirement, so it is never a bare
        MCP-side write."""
        if not command_id.strip():
            raise McpWriteDenied("command_id is required for idempotent execution")
        self._proposal(proposal_id or "", "declare_pension_projection_authority", {
            "household_id": self.household_id, "resource_id": resource_id,
            "projection_authority": projection_authority,
            "provider_name": provider_name, "reason": reason,
        })
        try:
            return FinancialResourceCommandService(self.log).declare_pension_projection_authority(
                household_id=self.household_id, resource_id=resource_id,
                projection_authority=projection_authority, reason=reason,
                provider_name=provider_name, actor=f"mcp:{self.principal}",
                principal=self.principal, command_id=command_id,
                client=self.client, witness_model=self.witness_model)
        except (ResourceCommandDenied, ResourceNotFound) as exc:
            raise McpWriteDenied(str(exc)) from exc

    def _update_request(self, *, resource_id: str, name: str | None,
                        liquidity_classification: str | None,
                        reason: str) -> dict[str, Any]:
        """Read and validate the fresh resource state for both gates."""
        return FinancialResourceCommandService(self.log).prepare_financial_resource_update(
            household_id=self.household_id, resource_id=resource_id, name=name,
            liquidity_classification=liquidity_classification, reason=reason,
            principal=self.principal)

    def propose_update(self, *, resource_id: str, name: str | None = None,
                       liquidity_classification: str | None = None,
                       reason: str = "metadata update") -> ResourceProposalReceipt:
        try:
            return self._propose("update_financial_resource", self._update_request(
                resource_id=resource_id, name=name,
                liquidity_classification=liquidity_classification, reason=reason))
        except (ResourceCommandDenied, ResourceNotFound) as exc:
            raise McpWriteDenied(str(exc)) from exc

    def update(self, *, resource_id: str, command_id: str, name: str | None = None,
               liquidity_classification: str | None = None,
               reason: str = "metadata update", proposal_id: str | None = None) -> dict[str, Any]:
        if not isinstance(command_id, str) or not command_id.strip():
            raise McpWriteDenied("command_id is required for idempotent execution")
        try:
            service = FinancialResourceCommandService(self.log)
            service._authorise(self.principal, self.household_id, True)
            replay = service._audit_replay(
                command_id,
                financial_resource_update_command_digest(
                    self.household_id, resource_id, name, liquidity_classification,
                    reason, self.principal),
                self.household_id)
            if replay is not None:
                return replay
            request = self._update_request(
                resource_id=resource_id, name=name,
                liquidity_classification=liquidity_classification, reason=reason)
            self._proposal(proposal_id or "", "update_financial_resource", request)
            return service.update_financial_resource(
                household_id=self.household_id, resource_id=resource_id, name=name,
                liquidity_classification=liquidity_classification,
                reason=reason, actor=f"mcp:{self.principal}", principal=self.principal,
                command_id=command_id, client=self.client, witness_model=self.witness_model,
                expected_state_digest=request["state_digest"])
        except (ResourceCommandDenied, ResourceNotFound) as exc:
            raise McpWriteDenied(str(exc)) from exc

    def propose_close(self, *, resource_id: str, reason: str = "closed") -> ResourceProposalReceipt:
        return self._propose("close_financial_resource", {
            "household_id": self.household_id, "resource_id": resource_id,
            "reason": reason,
        })

    def close(self, *, resource_id: str, command_id: str, reason: str = "closed",
              proposal_id: str | None = None) -> dict[str, Any]:
        self._proposal(proposal_id or "", "close_financial_resource", {
            "household_id": self.household_id, "resource_id": resource_id,
            "reason": reason,
        })
        try:
            return FinancialResourceCommandService(self.log).close_financial_resource(
                household_id=self.household_id, resource_id=resource_id, reason=reason,
                actor=f"mcp:{self.principal}", principal=self.principal,
                command_id=command_id, client=self.client, witness_model=self.witness_model)
        except (ResourceCommandDenied, ResourceNotFound) as exc:
            raise McpWriteDenied(str(exc)) from exc


@dataclass(frozen=True)
class McpBalanceCapture:
    log: EventLog
    principal: str
    household_id: str
    client: str
    witness_model: str

    def propose_financial_observation(
            self, *, resource_id: str, capture_contract_id: str, amount: float,
            currency: str, as_at: str, command_id: str,
            evidence_reference: str | None = None,
            valuation_basis: str | None = None, source: str | None = None,
            evidence: dict[str, Any] | None = None,
    ) -> FinancialObservationProposalReceipt:
        """Validate and stage one existing contract for human confirmation.

        This is deliberately the only MCP financial-observation write path.
        Confirmation remains with the canonical acquisition confirmation gate.
        """
        if not isinstance(command_id, str) or not command_id.strip():
            raise McpClientSafeDenied("command_id is required for idempotent capture")
        with self.log.writing():
            if not PrincipalHouseholdAuthority(self.log).permits_write(self.principal, self.household_id):
                raise McpClientSafeDenied("principal is not authorised to mutate this household")

            query = FinancialResourceQuery(self.log, self.household_id)
            try:
                resource = query.get_financial_resource(resource_id)
                availability = query.capture_availability(resource_id)
            except ResourceNotFound as exc:
                raise McpClientSafeDenied("financial resource is unavailable") from exc
            if (isinstance(currency, str) and re.fullmatch(r"[A-Za-z]{3}", currency)
                    and currency.upper() != resource["currency"]):
                raise McpClientSafeDenied("valuation currency must match resource currency")
            operation = next((item for item in availability["supported_capture_operations"]
                              if item["contract_id"] == capture_contract_id), None)
            if operation is None:
                raise McpClientSafeDenied("capture contract is not available for this resource")

            values: dict[str, Any] = {
                "amount": str(amount), "currency": currency, "valid_at": as_at,
            }
            for name, value in (("evidence_reference", evidence_reference),
                                ("valuation_basis", valuation_basis), ("source", source)):
                if value is not None:
                    values[name] = value
            financial_fields = {"amount", "currency", "as_at"}
            if valuation_basis is not None:
                financial_fields.add("valuation_basis")
            evidence_details = _capture_evidence(evidence, evidence_reference, financial_fields,
                                                 client=self.client, model=self.witness_model)
            request = {
                "operation": "propose_financial_observation",
                "household_id": self.household_id,
                "resource_id": resource_id,
                "capture_contract_id": capture_contract_id,
                "values": values,
                "principal": self.principal,
            }
            if evidence_details is not None:
                request["evidence"] = {key: value for key, value in evidence_details.items()
                                       if key not in {"client", "witness_model"}}
            digest = _proposal_digest(request)
            replay = _capture_replay(self.log, self.household_id, command_id, digest)
            if replay is not None:
                return FinancialObservationProposalReceipt(
                    replay["proposal_id"], replay["envelope_id"], replay["contract_id"],
                    replay["contract_version"], resource_id, replay["review_summary"], command_id)

            capture_service = CaptureService(self.log, household_id=self.household_id)
            try:
                contract, normalised, precision = capture_service.normalise(capture_contract_id, values)
                effective = capture_date_text(normalised["valid_at"], precision)
                review_summary = f"{normalised['currency']} {normalised['amount']:,.2f} as of {effective}"
                receipt = capture_service.propose(
                    capture_contract_id, operation["target_id"], values,
                    actor=f"mcp:{self.principal}", channel="manual", idempotency_key=command_id,
                    audit=CaptureAudit("mcp", self.principal, command_id,
                                       self.client, self.witness_model), evidence=evidence_details)
            except LookupError as exc:
                # A target identifier is household-scoped; never reflect it through MCP.
                raise McpClientSafeDenied("capture target is unavailable") from exc
            except CaptureValidationError as exc:
                # This is the deliberately bounded capture-contract validation
                # vocabulary.  It is a ValueError subclass, so it must be handled
                # before generic parser or implementation failures.
                raise McpClientSafeDenied(str(exc)) from exc
            except (AcquisitionError, ValueError, TypeError) as exc:
                raise McpWriteDenied("financial observation proposal refused") from exc
            except IntegrityError:
                raise
            except Exception as exc:
                # Keep unexpected implementation failures observable in server-side
                # exception chaining, but never reflect their text through MCP.
                raise McpWriteDenied("financial observation proposal refused") from exc

            self.log.append("application.mcp_capture.proposed", {
                "operation": "propose_financial_observation", "command_id": command_id,
                "request_digest": digest, "household_id": self.household_id,
                "resource_id": resource_id, "contract_id": contract.identifier,
                "contract_version": contract.version, "proposal_id": receipt.proposal_id,
                "envelope_id": receipt.envelope_id, "review_summary": review_summary,
                "principal": self.principal, "client": self.client,
                "witness_model": self.witness_model,
            }, actor=f"mcp:{self.principal}")
            return FinancialObservationProposalReceipt(
                receipt.proposal_id, receipt.envelope_id, contract.identifier,
                contract.version, resource_id, review_summary, command_id)

    def record_account_balance(self, resource_id: str, amount: float, currency: str, as_at: str,
                               request_id: str, evidence_reference: str | None = None) -> ProposalReceipt:
        if not PrincipalHouseholdAuthority(self.log).permits_write(self.principal, self.household_id):
            raise McpWriteDenied("principal is not authorised to mutate this household")
        query = FinancialResourceQuery(self.log, self.household_id)
        try:
            resource = query.get_financial_resource(resource_id)
            availability = query.capture_availability(resource_id)
        except ResourceNotFound as exc:
            raise McpWriteDenied("account is unavailable") from exc
        if resource["resource_kind"] != "account":
            raise McpWriteDenied("resource does not support account balance capture")
        operation = next((item for item in availability["supported_capture_operations"]
                          if item["contract_id"] in {"cash-balance-update", "pension-balance-update"}), None)
        if operation is None:
            raise McpWriteDenied("account does not support governed balance capture")
        receipt = self.propose_financial_observation(
            resource_id=resource_id, capture_contract_id=operation["contract_id"],
            amount=amount, currency=currency, as_at=as_at, command_id=request_id,
            evidence_reference=evidence_reference)
        return ProposalReceipt(receipt.envelope_id, receipt.proposal_id)
