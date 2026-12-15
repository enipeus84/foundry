"""Privileged MCP adapter for Foundry's governed financial-resource surface."""

from __future__ import annotations

from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from foundry import webauth
from foundry.application.mcp_context import (
    McpPrincipal, authenticated_principal_from_environment, query_for_mcp_principal,
)
from foundry.application.mcp_writes import (
    McpBalanceCapture, McpClientSafeDenied, McpFinancialResourceWrites,
    McpMortgageEvidenceCapture, McpPensionProviderProjectionCapture, McpWriteDenied,
)
from foundry.application.household_commitments import (
    EssentialOutflowQueryService, HouseholdCommitmentDenied,
    HouseholdCommitmentService,
)
from foundry.application.mission_assumptions import MissionAssumptionError, MissionAssumptionService
from foundry.application.mission_destination import (
    MissionDestinationDenied, MissionDestinationService,
)
from foundry.application.mortgage_mission import (
    MortgageMissionQueryError, MortgageMissionQueryService,
)
from foundry.application.observation_review import ObservationReview
from foundry.application.pension_mission import PensionMissionQueryError, PensionMissionQueryService
from foundry.application.pension_timing import PensionTimingError, PensionTimingService
from foundry.application.resources import FinancialResourceQuery, ResourceNotFound
from foundry.integrity import IntegrityError


_GENERIC_OBSERVATION_REFUSAL = "financial observation proposal refused"


class FoundryMCP(FastMCP):
    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            refusal = exc.__cause__
            if not isinstance(refusal, IntegrityError):
                raise
            return CallToolResult(
                isError=True, content=[TextContent(type="text", text=str(refusal))],
                structuredContent=refusal.as_dict())


def _observation_refusal_message(exc: McpWriteDenied) -> str:
    """Return only reviewed capture-contract denial text to MCP clients."""
    if isinstance(exc, McpClientSafeDenied):
        return str(exc)
    return _GENERIC_OBSERVATION_REFUSAL


def create_mcp_server(query: FinancialResourceQuery | None = None,
                      principal: McpPrincipal | None = None,
                      streamable_http_path: str = "/mcp", *, host: str = "127.0.0.1",
                      transport_security=None, auth=None, auth_server_provider=None) -> FastMCP:
    """Build the governed MCP surface; no transport code knows event shapes."""
    active_principal = principal or authenticated_principal_from_environment()
    query = query or query_for_mcp_principal(active_principal)
    balance_capture = McpBalanceCapture(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    resource_writes = McpFinancialResourceWrites(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    pension_projection_capture = McpPensionProviderProjectionCapture(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    mortgage_evidence_capture = McpMortgageEvidenceCapture(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    commitments = HouseholdCommitmentService(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    essential_outflow = EssentialOutflowQueryService(
        query.log, active_principal.household_id)
    mission_assumptions = MissionAssumptionService(query.log)
    mission_destination = MissionDestinationService(
        query.log, active_principal.email, active_principal.household_id,
        active_principal.client, active_principal.witness_model)
    pension_mission = PensionMissionQueryService(query.log, active_principal.household_id)
    pension_timing = PensionTimingService(query.log, active_principal.household_id)
    mortgage_mission = MortgageMissionQueryService(
        query.log, active_principal.household_id)
    server = FoundryMCP("Foundry", instructions="Governed household finance and Mission access.",
                     streamable_http_path=streamable_http_path, host=host,
                     transport_security=transport_security, auth=auth,
                     auth_server_provider=auth_server_provider)

    @server.tool()
    def get_integrity_status() -> dict:
        """Read current log integrity and governed write availability."""
        return query.log.integrity_status().as_dict()

    def observation_review() -> ObservationReview:
        return ObservationReview(query.log, active_principal.household_id)

    def approval_links(proposal_id: str) -> dict:
        base_url = webauth.load_config().app_base_url
        return {
            "approval_url": f"{base_url}/acquisition/proposals/{quote(proposal_id, safe='')}" if base_url else None,
            "inbox_url": f"{base_url}/acquisition/inbox" if base_url else None,
        }

    def proposal_status(proposal_id: str) -> dict:
        review = observation_review().get(proposal_id)
        if review is None:
            raise ValueError("observation proposal not found")
        return {**review, **approval_links(proposal_id)}

    def proposal_receipt(proposal_id: str) -> dict:
        review = proposal_status(proposal_id)
        return {key: review[key] for key in ("state", "summary", "current", "warnings",
                                             "approval_url", "inbox_url")}

    @server.tool()
    def inspect_pension_independence(mission_id: str | None = None,
                                    as_of: str | None = None) -> dict:
        """Inspect the authorised Pension Independence Mission and its exact blockers."""
        try:
            return pension_mission.inspect(mission_id, as_of)
        except PensionMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def inspect_mortgage_freedom(mission_id: str | None = None,
                                 as_of: str | None = None) -> dict:
        """Inspect the authorised Mortgage Freedom Mission and its exact blockers.

        This read never declares, repairs or bootstraps canonical state. An
        absent Mission, Mission Target or Assumption Set is reported as that
        exact dependency rather than manufactured."""
        try:
            return mortgage_mission.inspect(mission_id, as_of)
        except MortgageMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def get_mortgage_evidence_history(obligation_id: str | None = None,
                                      as_of: str | None = None,
                                      field: str | None = None) -> dict:
        """Return canonical mortgage evidence history and its assessor resolution.

        Read-only. Every observation recorded against the household's mortgage
        obligation is returned with its field, value, effective date,
        confidence, source, lineage and originating event ID, alongside which
        observation is currently resolved for each field and whether the
        canonical assessor resolves every required field. Absent, malformed or
        low-confidence evidence is reported as exactly that and never
        repaired."""
        try:
            return mortgage_mission.evidence_history(obligation_id, as_of, field)
        except MortgageMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def inspect_essential_outflow_basis(as_of: float) -> dict:
        """Read the governed runway denominator, its evidence basis and gaps.

        This is a Finance read, not a Financial Resilience inspection. It
        names the exact essential categories that still need evidence.
        """
        try:
            return essential_outflow.inspect(as_of)
        except LookupError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def get_mission_target_history(mission_id: str | None = None,
                                   as_of: str | None = None) -> dict:
        """Return every Mission Target declared for a Mission, with provenance.

        Read-only. Current and historical Target declarations are returned with
        target value, metric, horizon, in-force/superseded/withdrawn state,
        declaring actor and declaration event IDs, so a horizon can be traced
        to the declaration that set it. This never declares, supersedes or
        withdraws a Mission Target."""
        try:
            return mortgage_mission.target_history(mission_id, as_of)
        except MortgageMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def explain_pension_independence_planning_point(
            mission_id: str | None = None, as_of: str | None = None) -> dict:
        """Explain this Mission's canonical planning point and provider-date compatibility."""
        try:
            return pension_mission.explain_planning_point(mission_id, as_of)
        except PensionMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def get_current_pension_value(mission_id: str | None = None,
                                  as_of: str | None = None) -> dict:
        """Return canonical aggregated pension wealth; clients need not replay history."""
        try:
            return pension_mission.current_value(mission_id, as_of)
        except PensionMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def evaluate_pension_independence(mission_id: str | None = None,
                                      as_of: str | None = None) -> dict:
        """Evaluate Pension Independence through Foundry's canonical Mission assessor."""
        try:
            return pension_mission.evaluate(mission_id, as_of)
        except PensionMissionQueryError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def propose_person_date_of_birth(person_id: str, date_of_birth: str) -> dict:
        """Propose one authorised Person DOB declaration; this never writes identity state."""
        try:
            return {"state": "proposed", "requires_execution": True,
                    **pension_timing.propose_person_date_of_birth(
                        person_id=person_id, date_of_birth=date_of_birth,
                        principal=active_principal.email)}
        except PensionTimingError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def declare_person_date_of_birth(person_id: str, date_of_birth: str,
                                     proposal_id: str, command_id: str) -> dict:
        """Execute only the exact authorised DOB proposal, idempotently."""
        try:
            return pension_timing.declare_person_date_of_birth(
                person_id=person_id, date_of_birth=date_of_birth, proposal_id=proposal_id,
                command_id=command_id, principal=active_principal.email)
        except PensionTimingError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def propose_state_pension_age(person_id: str, state_pension_age: float,
                                  effective_at: str, source: str, lineage: str,
                                  confidence: float) -> dict:
        """Propose one authorised person-scoped State Pension age declaration."""
        try:
            return {"state": "proposed", "requires_execution": True,
                    **pension_timing.propose_state_pension_age(
                        person_id=person_id, state_pension_age=state_pension_age,
                        effective_at=effective_at, source=source, lineage=lineage,
                        confidence=confidence, principal=active_principal.email)}
        except PensionTimingError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def declare_state_pension_age(person_id: str, state_pension_age: float,
                                  effective_at: str, source: str, lineage: str,
                                  confidence: float, proposal_id: str,
                                  command_id: str) -> dict:
        """Execute only the exact authorised State Pension age proposal, idempotently."""
        try:
            return pension_timing.declare_state_pension_age(
                person_id=person_id, state_pension_age=state_pension_age,
                effective_at=effective_at, source=source, lineage=lineage,
                confidence=confidence, proposal_id=proposal_id, command_id=command_id,
                principal=active_principal.email)
        except PensionTimingError as exc:
            raise ValueError(str(exc)) from exc

    @server.tool()
    def get_mission_assumption_readiness(mission_id: str) -> dict:
        """Explain the authorised mission's Assumption Set readiness."""
        try:
            return mission_assumptions.readiness(mission_id, active_principal.household_id).as_dict()
        except MissionAssumptionError as exc:
            raise ValueError("mission assumption readiness unavailable") from exc

    @server.tool()
    def propose_mission_assumption_set(mission_id: str, assumptions: dict) -> dict:
        """Propose an exact typed Assumption Set payload; this never activates it."""
        try:
            result = mission_assumptions.propose(
                mission_id=mission_id, household_id=active_principal.household_id,
                assumptions=assumptions, principal=active_principal.email)
            return {"operation": "declare_mission_assumption_set", "state": "proposed",
                    **result, "requires_execution": True}
        except MissionAssumptionError as exc:
            raise ValueError("mission assumption proposal refused") from exc

    @server.tool()
    def execute_mission_assumption_set(mission_id: str, assumptions: dict,
                                       proposal_id: str, command_id: str) -> dict:
        """Execute only the matching prior typed proposal, idempotently."""
        try:
            return mission_assumptions.execute(
                proposal_id=proposal_id, mission_id=mission_id,
                household_id=active_principal.household_id, assumptions=assumptions,
                principal=active_principal.email, command_id=command_id)
        except MissionAssumptionError as exc:
            raise ValueError("mission assumption execution refused") from exc

    @server.tool()
    def propose_mission_target_metric(mission_id: str, target_metric: str, reason: str) -> dict:
        """Propose one household-authorised Mission target-metric amendment."""
        try:
            result = mission_destination.propose_mission_target_metric(
                mission_id=mission_id, target_metric=target_metric, reason=reason)
            return {"operation": "amend_mission_target_metric", "requires_execution": True,
                    **result}
        except MissionDestinationDenied as exc:
            raise ValueError("mission target metric proposal refused") from exc

    @server.tool()
    def execute_mission_target_metric(mission_id: str, target_metric: str, reason: str,
                                      proposal_id: str, command_id: str) -> dict:
        """Execute only an exact, current Mission target-metric proposal."""
        try:
            return mission_destination.execute_mission_target_metric(
                mission_id=mission_id, target_metric=target_metric, reason=reason,
                proposal_id=proposal_id, command_id=command_id)
        except MissionDestinationDenied as exc:
            raise ValueError("mission target metric execution refused") from exc

    @server.tool()
    def list_financial_resources() -> dict:
        """List registered financial resources visible to the authenticated household."""
        resources = query.list_financial_resources()
        for resource in resources:
            resource["capture_availability"] = query.capture_availability(resource["id"])
        return {"resources": resources}

    @server.tool()
    def get_financial_resource(resource_id: str) -> dict:
        """Return one registered financial resource and its canonical provenance references."""
        try:
            result = query.get_financial_resource(resource_id)
            result["capture_availability"] = query.capture_availability(resource_id)
            return result
        except ResourceNotFound as exc:
            raise ValueError("unknown financial resource") from exc

    @server.tool()
    def get_financial_resource_valuation(resource: str) -> dict:
        """Show a resource's current canonical valuation and valuation history.

        Accepts its exact displayed name (for example, ``Cash ISA — Vida
        Savings``) or its canonical id. Results lead with readable resource,
        evidence and event descriptions; canonical ids remain available for
        audit and cross-reference.
        """
        try:
            return query.get_financial_resource_valuation(resource)
        except ResourceNotFound as exc:
            raise ValueError("unknown financial resource") from exc

    @server.tool()
    def create_financial_resource(resource_type: str, currency: str, owner: str | None = None,
                                  name: str | None = None, provider: str | None = None,
                                  owners: list[str] | None = None,
                                  liquidity_classification: str | None = None,
                                  projection_authority: str | None = None,
                                  secured_property_id: str | None = None) -> dict:
        """Propose creation; this tool never mutates canonical financial state.

        `projection_authority` ("provider_managed" or "foundry_modelled")
        is pension-only and must come from the household's explicit
        statement — never from the provider name or any other string."""
        receipt = resource_writes.propose_create(
            resource_type=resource_type, currency=currency, owner=owner, owners=owners,
            name=name, provider=provider, liquidity_classification=liquidity_classification,
            projection_authority=projection_authority, secured_property_id=secured_property_id)
        return {"operation": "create_financial_resource", "state": "proposed",
                "proposal_id": receipt.proposal_id, "requires_execution": True,
                "resource_type": resource_type, "currency": currency,
                "owner": owner, "owners": owners, "name": name, "provider": provider,
                "liquidity_classification": liquidity_classification,
                "projection_authority": projection_authority,
                "secured_property_id": secured_property_id}

    @server.tool()
    def execute_create_financial_resource(resource_type: str, currency: str, command_id: str,
                                          proposal_id: str, owner: str | None = None,
                                          name: str | None = None, provider: str | None = None,
                                          owners: list[str] | None = None,
                                          liquidity_classification: str | None = None,
                                          projection_authority: str | None = None,
                                          secured_property_id: str | None = None) -> dict:
        """Execute a previously proposed creation by its proposal receipt."""
        try:
            return resource_writes.create(resource_type=resource_type, currency=currency,
                                          owner=owner, owners=owners, command_id=command_id,
                                          proposal_id=proposal_id,
                                          name=name, provider=provider,
                                          liquidity_classification=liquidity_classification,
                                          projection_authority=projection_authority,
                                          secured_property_id=secured_property_id)
        except McpWriteDenied as exc:
            raise ValueError("financial resource creation refused") from exc

    @server.tool()
    def propose_mortgage_evidence(obligation_id: str, field: str, value: str | float,
                                  effective_at: float, confidence: float, source: str,
                                  lineage: str, unit_or_currency: str | None = None) -> dict:
        """Propose one attributed canonical mortgage-evidence observation."""
        try:
            receipt = mortgage_evidence_capture.propose(
                obligation_id=obligation_id, field=field, value=value, effective_at=effective_at,
                confidence=confidence, source=source, lineage=lineage,
                unit_or_currency=unit_or_currency)
            return {"operation": "record_mortgage_evidence", "state": "proposed",
                    "proposal_id": receipt.proposal_id, "requires_execution": True,
                    "obligation_id": receipt.obligation_id, "field": receipt.field}
        except McpWriteDenied as exc:
            raise ValueError("mortgage evidence proposal refused") from exc

    @server.tool()
    def execute_mortgage_evidence(obligation_id: str, field: str, value: str | float,
                                  effective_at: float, confidence: float, source: str,
                                  lineage: str, proposal_id: str, command_id: str,
                                  unit_or_currency: str | None = None) -> dict:
        """Execute only the exact previously proposed mortgage evidence."""
        try:
            return mortgage_evidence_capture.execute(
                proposal_id=proposal_id, command_id=command_id, obligation_id=obligation_id,
                field=field, value=value, effective_at=effective_at, confidence=confidence,
                source=source, lineage=lineage, unit_or_currency=unit_or_currency)
        except McpWriteDenied as exc:
            raise ValueError("mortgage evidence execution refused") from exc

    @server.tool()
    def propose_household_commitment(
            recurring_commitment_type: str, amount: float, currency: str,
            cadence: str, direction: str, essential_category: str, basis: str,
            effective_from: float, source_reference: str,
            description: str | None = None,
            derivation_reference: str | None = None,
            funding_account_id: str | None = None,
            settled_obligation_id: str | None = None) -> dict:
        """Propose a canonical recurring commitment or labelled estimate."""
        try:
            receipt = commitments.propose(
                recurring_commitment_type=recurring_commitment_type, amount=amount,
                currency=currency, cadence=cadence, direction=direction,
                essential_category=essential_category, basis=basis,
                effective_from=effective_from, source_reference=source_reference,
                description=description, derivation_reference=derivation_reference,
                funding_account_id=funding_account_id,
                settled_obligation_id=settled_obligation_id)
            return {"operation": "declare_household_commitment",
                    "requires_execution": True, **receipt}
        except HouseholdCommitmentDenied as exc:
            raise ValueError("household commitment proposal refused") from exc

    @server.tool()
    def execute_household_commitment(
            proposal_id: str, command_id: str, recurring_commitment_type: str,
            amount: float, currency: str, cadence: str, direction: str,
            essential_category: str, basis: str, effective_from: float,
            source_reference: str, description: str | None = None,
            derivation_reference: str | None = None,
            funding_account_id: str | None = None,
            settled_obligation_id: str | None = None) -> dict:
        """Execute exactly one previously proposed recurring commitment."""
        try:
            return commitments.execute(
                proposal_id=proposal_id, command_id=command_id,
                recurring_commitment_type=recurring_commitment_type, amount=amount,
                currency=currency, cadence=cadence, direction=direction,
                essential_category=essential_category, basis=basis,
                effective_from=effective_from, source_reference=source_reference,
                description=description, derivation_reference=derivation_reference,
                funding_account_id=funding_account_id,
                settled_obligation_id=settled_obligation_id)
        except HouseholdCommitmentDenied as exc:
            raise ValueError("household commitment execution refused") from exc

    @server.tool()
    def propose_mortgage_payment_promotion(obligation_id: str, as_of: float) -> dict:
        """Propose promotion of authoritative Mortgage Freedom payment evidence."""
        try:
            receipt = commitments.propose_mortgage_promotion(obligation_id, as_of)
            return {"operation": "promote_mortgage_payment",
                    "requires_execution": True, **receipt}
        except HouseholdCommitmentDenied as exc:
            raise ValueError("mortgage payment promotion refused") from exc

    @server.tool()
    def execute_mortgage_payment_promotion(obligation_id: str, as_of: float,
                                           proposal_id: str, command_id: str) -> dict:
        """Execute a promotion only while its mortgage evidence is current."""
        try:
            return commitments.execute_mortgage_promotion(
                obligation_id=obligation_id, as_of=as_of,
                proposal_id=proposal_id, command_id=command_id)
        except HouseholdCommitmentDenied as exc:
            raise ValueError("mortgage payment promotion refused") from exc

    @server.tool()
    def declare_pension_projection_authority(resource_id: str, projection_authority: str,
                                             reason: str,
                                             provider_name: str | None = None) -> dict:
        """Propose which authority may forecast an existing pension.

        "provider_managed" means the provider's own illustration is the
        only admissible Expected Outcome: while none is current, the
        Mission reports no Expected Outcome rather than substituting
        Foundry's internal forecast. Declare it only on the household's
        explicit instruction."""
        receipt = resource_writes.propose_pension_projection_authority(
            resource_id=resource_id, projection_authority=projection_authority,
            reason=reason, provider_name=provider_name)
        return {"operation": "declare_pension_projection_authority", "state": "proposed",
                "proposal_id": receipt.proposal_id, "requires_execution": True,
                "resource_id": resource_id, "projection_authority": projection_authority,
                "provider_name": provider_name, "reason": reason}

    @server.tool()
    def execute_declare_pension_projection_authority(
            resource_id: str, projection_authority: str, reason: str, command_id: str,
            proposal_id: str, provider_name: str | None = None) -> dict:
        """Execute a previously proposed projection-authority declaration."""
        try:
            return resource_writes.declare_pension_projection_authority(
                resource_id=resource_id, projection_authority=projection_authority,
                reason=reason, provider_name=provider_name,
                command_id=command_id, proposal_id=proposal_id)
        except McpWriteDenied as exc:
            raise ValueError("pension projection authority declaration refused") from exc

    @server.tool()
    def update_financial_resource(resource_id: str, name: str | None = None,
                                  liquidity_classification: str | None = None,
                                  reason: str = "metadata update") -> dict:
        """Propose a governed resource metadata or liquidity amendment.

        ``liquidity_classification`` must be an explicit Finance controlled
        value. It is never inferred from account type, tax wrapper, name or
        valuation, and execution requires the resource to remain in the exact
        canonical state reviewed at proposal time.
        """
        receipt = resource_writes.propose_update(
            resource_id=resource_id, name=name,
            liquidity_classification=liquidity_classification, reason=reason)
        return {"operation": "update_financial_resource", "state": "proposed",
                "proposal_id": receipt.proposal_id, "resource_id": resource_id,
                "name": name, "liquidity_classification": liquidity_classification,
                "reason": reason, "requires_execution": True}

    @server.tool()
    def execute_update_financial_resource(resource_id: str, command_id: str,
                                          proposal_id: str, name: str | None = None,
                                          liquidity_classification: str | None = None,
                                  reason: str = "metadata update") -> dict:
        """Execute a previously proposed resource metadata or liquidity amendment."""
        try:
            return resource_writes.update(resource_id=resource_id, name=name,
                                          liquidity_classification=liquidity_classification,
                                          command_id=command_id, reason=reason, proposal_id=proposal_id)
        except McpWriteDenied as exc:
            raise ValueError("financial resource update refused") from exc

    @server.tool()
    def close_financial_resource(resource_id: str, reason: str = "closed") -> dict:
        """Propose closure without changing the canonical resource."""
        receipt = resource_writes.propose_close(resource_id=resource_id, reason=reason)
        return {"operation": "close_financial_resource", "state": "proposed",
                "proposal_id": receipt.proposal_id, "resource_id": resource_id,
                "reason": reason, "requires_execution": True}

    @server.tool()
    def execute_close_financial_resource(resource_id: str, command_id: str,
                                         proposal_id: str, reason: str = "closed") -> dict:
        """Execute a previously proposed resource closure."""
        try:
            return resource_writes.close(resource_id=resource_id, command_id=command_id,
                                         reason=reason, proposal_id=proposal_id)
        except McpWriteDenied as exc:
            raise ValueError("financial resource closure refused") from exc

    @server.tool()
    def explain_capture_availability(resource_id: str) -> dict:
        """Describe existing governed capture operations supported by one resource."""
        try:
            return query.capture_availability(resource_id)
        except ResourceNotFound as exc:
            raise ValueError("unknown financial resource") from exc

    @server.tool()
    def get_observation_proposals(proposal_id: str | None = None) -> dict:
        """Read one proposal in any state, or list pending proposals for this household.

        For a confirmed proposal, use canonical_event_id to verify what was recorded.
        """
        if proposal_id is not None:
            return proposal_status(proposal_id)
        return {"proposals": [{**review, **approval_links(review["proposal_id"])}
                              for review in observation_review().pending()]}

    @server.tool()
    def record_account_balance(resource_id: str, amount: float, currency: str, as_at: str,
                               request_id: str, evidence_reference: str | None = None) -> dict:
        """Stage a balance for human approval. Give the approval URL to the operator to open.

        Ask for missing account, effective date or provider figures. Never supply them yourself.
        """
        try:
            receipt = balance_capture.record_account_balance(
                resource_id, amount, currency, as_at, request_id, evidence_reference)
        except (McpWriteDenied, ValueError) as exc:
            raise ValueError("account balance capture refused") from exc
        return {"proposal_id": receipt.proposal_id, "envelope_id": receipt.envelope_id,
                **proposal_receipt(receipt.proposal_id)}

    @server.tool()
    def propose_financial_observation(resource_id: str, capture_contract_id: str,
                                      amount: float, currency: str, as_at: str,
                                      command_id: str, evidence_reference: str | None = None,
                                      valuation_basis: str | None = None,
                                      source: str | None = None,
                                      evidence: dict | None = None) -> dict:
        """Stage one valuation. Give the approval URL to the operator to open in Foundry.

        Ask for missing accounts, effective dates and provider figures. Never infer them.
        Pass a date without a time if that is all the evidence supplies. A screenshot is
        reference-only. Supply evidence_reference and evidence with kind, retention, captured_at,
        identity_shown, observed_fields and declared_fields. Mask all but the last four account digits.
        Classify each supplied financial field once, including an explicitly supplied valuation_basis.
        """
        try:
            receipt = balance_capture.propose_financial_observation(
                resource_id=resource_id, capture_contract_id=capture_contract_id,
                amount=amount, currency=currency, as_at=as_at, command_id=command_id,
                evidence_reference=evidence_reference, valuation_basis=valuation_basis,
                source=source, evidence=evidence)
        except McpWriteDenied as exc:
            raise ValueError(_observation_refusal_message(exc)) from exc
        review = proposal_receipt(receipt.proposal_id)
        return {
            "operation": "propose_financial_observation",
            "proposal_id": receipt.proposal_id, "envelope_id": receipt.envelope_id,
            "resource_id": receipt.resource_id, "capture_contract_id": receipt.contract_id,
            "capture_contract_version": receipt.contract_version,
            "command_id": receipt.command_id, **review,
            "requires_confirmation": review["state"] == "pending",
            "confirmation_surface": "Foundry acquisition review",
        }

    @server.tool()
    def propose_pension_provider_projection(
            resource_id: str, provider: str, observed_at: str | float, currency: str,
            fund_low: float, fund_medium: float, fund_high: float,
            income_low: float, income_medium: float, income_high: float,
            growth_low_percent: float, growth_medium_percent: float, growth_high_percent: float,
            income_basis: str, source: str, lineage: str, command_id: str,
            retirement_age: float | None = None, retirement_at: str | float | None = None,
            evidence_reference: str | None = None, evidence: dict | None = None) -> dict:
        """Stage one complete pension illustration. Give the approval URL to the operator to open.

        Ask for a missing pension account, dates or provider figures. Never infer them.
        Keep date-only values as dates. Submit any current pension balance as a separate valuation.
        Screenshot evidence is reference-only. Supply evidence_reference and evidence with kind,
        retention, captured_at, identity_shown, observed_fields and declared_fields. Mask all but the
        last four account digits. Classify every supplied illustration field except source and lineage.
        """
        values = {
            "provider": provider, "observed_at": observed_at, "currency": currency,
            "retirement_age": retirement_age, "retirement_at": retirement_at,
            "fund_low": fund_low, "fund_medium": fund_medium, "fund_high": fund_high,
            "income_low": income_low, "income_medium": income_medium, "income_high": income_high,
            "growth_low_percent": growth_low_percent, "growth_medium_percent": growth_medium_percent,
            "growth_high_percent": growth_high_percent, "income_basis": income_basis,
            "source": source, "lineage": lineage,
        }
        try:
            receipt = pension_projection_capture.propose(
                resource_id=resource_id, values=values, command_id=command_id,
                evidence_reference=evidence_reference, evidence=evidence)
        except McpClientSafeDenied as exc:
            raise ValueError(str(exc)) from exc
        except McpWriteDenied as exc:
            raise ValueError("provider projection proposal refused") from exc
        review = proposal_receipt(receipt.proposal_id)
        return {"operation": "propose_pension_provider_projection",
                "proposal_id": receipt.proposal_id, "envelope_id": receipt.envelope_id,
                "resource_id": receipt.resource_id, "command_id": command_id,
                **review, "requires_confirmation": review["state"] == "pending",
                "confirmation_surface": "Foundry acquisition review"}

    return server


def main() -> None:
    create_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
