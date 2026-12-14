"""RFC-013 capture-contract discovery and acquisition-boundary tests."""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import count
import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from foundry import webauth  # noqa: E402
from foundry.application.capture import CaptureService  # noqa: E402
from foundry.application.resources import FinancialResourceQuery  # noqa: E402
from foundry.acquisition_web import _timestamp  # noqa: E402
from foundry.capture_contracts import (  # noqa: E402
    CanonicalMapper, CaptureContract, CaptureContractRegistry, CaptureField,
    CaptureValidation, EvidencePolicy, capture_contract_registry,
)
from foundry.core.acquisition import (  # noqa: E402
    AcquisitionError, AssetRegistration, AssetRegistry, ProposalInbox, TelemetryStream,
    TelemetryStreamRegistry,
)
from foundry.core.capture_targets import CaptureTargetRegistry  # noqa: E402
from foundry.core.entities import declare_party  # noqa: E402
from foundry.core.entities import EntityProjection, join_household, update_party  # noqa: E402
from foundry.core.metrics import MetricRegistry, MetricRequest  # noqa: E402
from foundry.core.principal_authority import grant_principal_household_authority  # noqa: E402
from foundry.core.scope import Subject  # noqa: E402
from foundry.eventlog import EventLog  # noqa: E402
from foundry.finance import entities as finance  # noqa: E402
from foundry.finance.entities import FinanceEntityProjection  # noqa: E402
from foundry.finance.capture_targets import FinanceCaptureTargetResolver  # noqa: E402
from foundry.finance.metrics import FinanceMetricProvider  # noqa: E402
from foundry.finance.runtime_bootstrap import bootstrap_finance_capture_targets  # noqa: E402
from foundry.web import app  # noqa: E402
from foundry.operations_web import _london_datetime_input, _london_timestamp  # noqa: E402


ALLOWED = "cparkerbrads@gmail.com"


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    clock = count(2_000.0)
    monkeypatch.setattr("foundry.eventlog.time.time", clock.__next__)
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "test-key")
    monkeypatch.setenv("FOUNDRY_ALLOWED_EMAIL", ALLOWED)
    monkeypatch.setenv("SESSION_SECRET", "unit-test-secret-0123456789abcdef")
    monkeypatch.setenv("APP_BASE_URL", "http://testserver")
    monkeypatch.setenv("FOUNDRY_DATA_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FOUNDRY_EVIDENCE_VAULT_PATH", str(tmp_path / "vault"))
    return tmp_path


def _client() -> TestClient:
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(webauth.SESSION_COOKIE, webauth.session_token(ALLOWED, webauth.load_config()))
    return client


def test_three_production_contracts_are_discovered_with_complete_metadata():
    contracts = capture_contract_registry().discover()
    assert [contract.identifier for contract in contracts] == [
        "cash-balance-update", "pension-balance-update", "property-valuation-update",
    ]
    for contract in contracts:
        assert contract.version and contract.display_name and contract.description
        assert contract.capabilities and contract.schema and contract.validation
        assert contract.review_template and contract.evidence_policy and contract.canonical_mapper


def test_fourth_contract_is_a_registry_change_not_an_operations_change():
    fourth = CaptureContract(
        identifier="test-fourth-capture", version="1", display_name="Fourth Capture",
        description="A test extension.", capabilities=("manual_capture",),
        schema=(CaptureField("amount", "Amount", "number"),
                CaptureField("currency", "Currency", "text"),
                CaptureField("valid_at", "As at", "number")),
        validation=CaptureValidation(), review_template="Review {subject_id}",
        evidence_policy=EvidencePolicy.NONE,
        canonical_mapper=CanonicalMapper("finance.account.reconciliation_observed", "test_value", {
            "entity_id": "$subject_id", "supplied_total": "$amount", "valid_at": "$valid_at",
        }), stream_properties=("test_value",),
    )
    registry = CaptureContractRegistry(capture_contract_registry().discover())
    registry.register(fourth)
    assert registry.get("test-fourth-capture") is fourth
    assert [item.identifier for item in registry.discover()][-1] == "test-fourth-capture"


def test_contract_without_a_stream_property_fails_closed():
    with pytest.raises(ValueError, match="stream property"):
        CaptureContract(
            identifier="unsafe-capture", version="1", display_name="Unsafe",
            description="Must not accept all streams.", capabilities=("manual_capture",),
            schema=(CaptureField("amount", "Amount", "number"),
                    CaptureField("currency", "Currency", "text"),
                    CaptureField("valid_at", "As at", "number")),
            validation=CaptureValidation(), review_template="Review {subject_id}",
            evidence_policy=EvidencePolicy.NONE,
            canonical_mapper=CanonicalMapper("finance.account.reconciliation_observed", "test_value", {
                "entity_id": "$subject_id", "supplied_total": "$amount", "valid_at": "$valid_at",
            }),
        )


def test_required_evidence_and_canonical_mapping_are_contract_owned():
    contract = capture_contract_registry().get("property-valuation-update")
    assert contract is not None
    with pytest.raises(ValueError):
        contract.draft({"amount": "450000", "currency": "GBP", "valid_at": "100"},
                       subject_id="property-1", capture_id="capture-1")
    with pytest.raises(AcquisitionError, match="requires an evidence reference"):
        contract.draft({"amount": "450000", "currency": "GBP", "valid_at": "100",
                        "evidence_reference": ""}, subject_id="property-1", capture_id="capture-1")
    fact = contract.draft({"amount": "450000", "currency": "gbp", "valid_at": "100",
                           "evidence_reference": "valuation-2026"},
                          subject_id="property-1", capture_id="capture-1")
    assert fact["canonical_event"] == {"kind": "finance.valuation.declared", "payload": {
        "entity_id": "capture-1", "subject_id": "property-1", "amount": 450000.0,
        "currency": "GBP", "as_of": 100.0, "valuation_basis": "owner_estimate",
        "source": "Household estimate",
    }}
    cash = capture_contract_registry().get("cash-balance-update")
    assert cash is not None
    assert cash.draft({"amount": "1200", "currency": "GBP", "valid_at": "100"},
                      subject_id="cash-1", capture_id="capture-2")["canonical_event"] == {
        "kind": "finance.valuation.declared", "payload": {
            "entity_id": "capture-2", "subject_id": "cash-1", "amount": 1200.0,
            "currency": "GBP", "as_of": 100.0, "valuation_basis": "account_balance",
        }}
    for timestamp in ("-1", "253402300800", "1e300"):
        with pytest.raises(AcquisitionError, match="timestamp"):
            cash.draft({"amount": "1200", "currency": "GBP", "valid_at": timestamp},
                       subject_id="cash-1", capture_id="capture-2")


def test_inbox_timestamp_rendering_rejects_unrenderable_stored_values():
    assert _timestamp(1e300) == "Invalid timestamp"


def _capture_streams(path):
    log = EventLog(path / "events.jsonl")
    household = declare_party(log, "household")
    grant_principal_household_authority(log, ALLOWED, household.id)
    pension = finance.declare_account(log, "pension", "GBP", name="Pension")
    cash = finance.declare_account(log, "checking", "GBP", name="Cash")
    property_ = finance.declare_asset(log, "property", "GBP", name="Home")
    assets = AssetRegistry(log, entity_exists=lambda subject_id: subject_id in {
        pension.id, cash.id, property_.id,
    })
    for subject_id in (pension.id, cash.id, property_.id):
        assets.register(AssetRegistration(subject_id, "finance", household.id))
    streams = TelemetryStreamRegistry(log)
    for identifier, subject_id, property_name in (
        ("pension-value", pension.id, "pension_balance"),
        ("cash-value", cash.id, "cash_balance"),
        ("property-value", property_.id, "property_valuation"),
    ):
        streams.declare(TelemetryStream(
            id=identifier, subject_id=subject_id, property=property_name,
            channel="manual", refresh_policy="annual", confirmation_policy="review_each",
            source_identity="user:reviewer", unit_or_currency="GBP", validation_contract="numeric",
            household_id=household.id, expected_cadence="annual"))
    return log


def _confirm_capture(client, proposal_id):
    url = f"/acquisition/proposals/{proposal_id}"
    page = client.get(url)
    return client.post(f"{url}/confirm", data={
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "rfc011-confirmation"),
        "review_state": re.search(r'name="review_state" value="([^"]+)"', page.text).group(1),
    })


def _submit_capture(client, contract_id, stream_id, *, amount="450000", currency="GBP",
                    valid_at="2023-11-14T22:13",
                    evidence_reference=None):
    data = {
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "rfc013-capture"),
        "contract_id": contract_id, "stream_id": stream_id,
        "amount": amount, "currency": currency, "valid_at": valid_at,
    }
    if evidence_reference is not None:
        data["evidence_reference"] = evidence_reference
    return client.post("/operations/capture", data=data)


@pytest.mark.parametrize(("contract_id", "stream_id", "evidence_reference"), [
    ("pension-balance-update", "pension-value", "pension-statement-2026"),
    ("cash-balance-update", "cash-value", "cash-statement-2026"),
    ("property-valuation-update", "property-value", "valuer-report-2026"),
])
def test_identical_contract_submissions_reuse_the_existing_envelope_and_proposal(
        environment, contract_id, stream_id, evidence_reference):
    log = _capture_streams(environment)
    finance_events_before = sum(event["kind"].startswith("finance.") for event in log.events())
    client = _client()
    first = _submit_capture(client, contract_id, stream_id, evidence_reference=evidence_reference)
    second = _submit_capture(client, contract_id, stream_id, evidence_reference=evidence_reference)
    assert first.status_code == second.status_code == 303
    assert len(ProposalInbox(log).proposals) == 1
    assert sum(event["kind"] == "core.telemetry_envelope.declared" for event in log.events()) == 1
    assert sum(event["kind"].startswith("finance.") for event in log.events()) == finance_events_before


def test_changed_capture_values_dates_and_evidence_references_create_distinct_proposals(environment):
    log = _capture_streams(environment)
    finance_events_before = sum(event["kind"].startswith("finance.") for event in log.events())
    client = _client()
    base = {"contract_id": "property-valuation-update", "stream_id": "property-value",
            "evidence_reference": "valuer-report-2026"}
    assert _submit_capture(client, **base).status_code == 303
    assert _submit_capture(client, **base, amount="451000").status_code == 303
    assert _submit_capture(client, **base, valid_at="2023-11-14T22:14").status_code == 303
    assert _submit_capture(client, **{**base, "evidence_reference": "valuer-report-reissue"}).status_code == 303
    assert len(ProposalInbox(log).proposals) == 4


def test_operations_discovers_contracts_and_creates_an_inert_property_draft(environment):
    log = _capture_streams(environment)
    finance_events_before = sum(event["kind"].startswith("finance.") for event in log.events())
    client = _client()
    chooser = client.get("/operations/capture")
    assert chooser.status_code == 200
    assert "WHAT DO YOU WANT TO RECORD?" in chooser.text
    assert "Pension Balance Update" in chooser.text
    assert "evidence reference is recommended" in chooser.text.lower()
    assert "evidence reference is optional" in chooser.text.lower()
    form = client.get("/operations/capture?contract=property-valuation-update")
    assert form.status_code == 200 and "Canonical event" not in form.text
    created = _submit_capture(client, "property-valuation-update", "property-value",
                              evidence_reference="valuer-report-2026")
    assert created.status_code == 303 and created.headers["location"] == "/acquisition/inbox"
    assert sum(event["kind"].startswith("finance.") for event in log.events()) == finance_events_before
    proposal = next(iter(ProposalInbox(log).proposals.values()))
    assert proposal.draft_events[0]["kind"] == "finance.valuation.declared"
    assert proposal.state == "pending"
    # The production log contains a legacy list payload. Provenance lookup
    # must skip it rather than crashing after a valid valuation is confirmed.
    log.append("legacy.provenance.txt", [])
    confirmed = _confirm_capture(client, proposal.id)
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == "/missions/mortgage-freedom"
    assert client.get(confirmed.headers["location"]).status_code == 200
    provenance = client.get(f"/acquisition/proposals/{proposal.id}/provenance")
    assert provenance.status_code == 200
    assert "Confirmation provenance" in provenance.text
    assert any(event["kind"] == "finance.valuation.declared" for event in log.events())
    duplicate = _submit_capture(client, "property-valuation-update", "property-value",
                                evidence_reference="valuer-report-2026")
    assert duplicate.status_code == 303
    assert len(ProposalInbox(log).proposals) == 1
    assert sum(event["kind"] == "finance.valuation.declared" for event in log.events()) == 1


def test_contract_capture_defaults_currency_and_uses_editable_london_datetime(
        environment, monkeypatch):
    _capture_streams(environment)
    monkeypatch.setattr("foundry.operations_web._london_datetime_input",
                        lambda: "2026-08-12T21:30")
    form = _client().get("/operations/capture?contract=pension-balance-update")
    assert form.status_code == 200
    assert 'name="currency" type="text" value="GBP"' in form.text
    assert 'name="valid_at" type="datetime-local" value="2026-08-12T21:30"' in form.text
    assert "As at (Unix timestamp)" not in form.text
    assert _submit_capture(_client(), "pension-balance-update", "pension-value",
                           amount="12345", valid_at="2026-07-31T23:59",
                           evidence_reference="pension-statement-2026").status_code == 303
    proposal = next(iter(ProposalInbox(EventLog(environment / "events.jsonl")).proposals.values()))
    assert proposal.observations[0]["unit"] == "GBP"
    assert proposal.observations[0]["valid_at"] == 1_785_538_740.0


def test_contract_capture_preserves_an_overwritten_valid_currency_and_rejects_invalid_currency(
        environment):
    log = _capture_streams(environment)
    client = _client()
    assert _submit_capture(client, "pension-balance-update", "pension-value",
                           amount="12345", currency="USD",
                           evidence_reference="pension-statement-usd").status_code == 303
    proposal = next(iter(ProposalInbox(log).proposals.values()))
    assert proposal.observations[0]["unit"] == "USD"
    invalid = _submit_capture(client, "pension-balance-update", "pension-value",
                              currency="US", evidence_reference="invalid-currency")
    assert invalid.status_code == 400
    assert "currency must be a three-letter ISO code" in invalid.text


def test_london_datetime_conversion_respects_gmt_and_bst():
    assert _london_datetime_input(
        datetime(2026, 1, 12, 21, 30, tzinfo=timezone.utc)) == "2026-01-12T21:30"
    assert _london_datetime_input(
        datetime(2026, 8, 12, 20, 30, tzinfo=timezone.utc)) == "2026-08-12T21:30"
    assert _london_timestamp("2026-01-12T21:30") == 1_768_253_400.0
    assert _london_timestamp("2026-08-12T21:30") == 1_786_566_600.0


def test_operations_reports_capture_as_unconfigured_only_without_contracts_or_guided_workflows(
        environment, monkeypatch):
    monkeypatch.setattr("foundry.operations_web.capture_contract_registry",
                        lambda: CaptureContractRegistry())
    declare_party(EventLog(environment / "events.jsonl"), "household")
    response = _client().get("/operations/capture")
    assert response.status_code == 200
    assert "Capture is not configured" in response.text


def test_operations_reports_contracts_without_compatible_targets_truthfully(environment):
    declare_party(EventLog(environment / "events.jsonl"), "household")
    response = _client().get("/operations/capture")
    assert response.status_code == 200
    assert "Capture Contracts are available" in response.text
    assert "no compatible Capture Targets are currently registered" in response.text
    assert "Capture is not configured" not in response.text


def test_operations_with_compatible_targets_shows_no_empty_state(environment):
    _capture_streams(environment)
    response = _client().get("/operations/capture")
    assert response.status_code == 200
    assert "WHAT DO YOU WANT TO RECORD?" in response.text
    assert "Capture is not configured" not in response.text
    assert "no compatible Capture Targets are currently registered" not in response.text


def _active_household(log):
    household = declare_party(log, "household")
    person = declare_party(log, "person")
    update_party(log, person.id, {"name": "Chris"}, "test identity")
    join_household(log, person.id, household.id)
    return household, person


def test_contract_empty_states_describe_missing_economic_resources(environment):
    log = EventLog(environment / "events.jsonl")
    _active_household(log)
    client = _client()
    pension = client.get("/operations/capture?contract=pension-balance-update")
    cash = client.get("/operations/capture?contract=cash-balance-update")
    property_ = client.get("/operations/capture?contract=property-valuation-update")
    assert "No pension accounts are currently registered for balance updates." in pension.text
    assert "REGISTER PENSION ACCOUNT" in pension.text
    assert "No cash accounts are currently registered for cash balance updates." in cash.text
    assert "No properties are currently registered for property valuation updates." in property_.text
    assert "Capture Targets" not in pension.text


def test_resource_registration_links_active_owner_and_bootstraps_pension_capture(environment):
    log = EventLog(environment / "events.jsonl")
    household, person = _active_household(log)
    client = _client()
    form = client.get("/operations/resources/new?kind=pension")
    assert form.status_code == 200 and "Chris" in form.text
    registered = client.post("/operations/resources", data={
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "finance-resource-registration"),
        "kind": "pension", "name": "Aviva", "resource_type": "pension", "currency": "GBP",
        "owner_id": person.id,
    })
    assert registered.status_code == 303
    assert registered.headers["location"] == "/operations/capture?contract=pension-balance-update"
    projection = FinanceEntityProjection(log)
    account = next(iter(projection.accounts.values()))
    assert account.name == "Aviva"
    assert [(link.relation, link.target) for link in account.ownership] == [("owner", person.id)]
    targets = CaptureTargetRegistry(log, FinanceCaptureTargetResolver(projection)).for_household(household.id)
    assert {(target.subject_id, target.property) for target in targets} == {
        (account.id, "pension_balance"), (account.id, "pension_provider_projection"),
    }
    assert "Capture an update" in client.get(registered.headers["location"]).text


def test_web_isa_registration_uses_the_same_canonical_balance_capture(environment):
    log = EventLog(environment / "events.jsonl")
    household, person = _active_household(log)
    response = _client().post("/operations/resources", data={
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "finance-resource-registration"),
        "kind": "isa", "name": "AJ Bell", "resource_type": "isa", "currency": "GBP",
        "owner_id": person.id,
    })
    assert response.status_code == 303
    assert response.headers["location"] == "/operations/capture?contract=cash-balance-update"
    account = next(iter(FinanceEntityProjection(log).accounts.values()))
    assert account.account_type == "brokerage" and account.tax_wrapper == "isa"
    targets = CaptureTargetRegistry(log, FinanceCaptureTargetResolver(FinanceEntityProjection(log))).for_household(household.id)
    assert [(target.subject_id, target.property) for target in targets] == [(account.id, "cash_balance")]


def test_resource_registration_links_property_through_web_path(environment):
    log = EventLog(environment / "events.jsonl")
    household, person = _active_household(log)
    response = _client().post("/operations/resources", data={
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "finance-resource-registration"),
        "kind": "property", "name": "Family home", "resource_type": "property", "currency": "GBP",
        "owner_id": person.id,
    })
    assert response.status_code == 303
    asset = next(iter(FinanceEntityProjection(log).assets.values()))
    assert asset.name == "Family home"
    assert asset.asset_category == "property"


def test_registered_resource_without_owner_is_not_misdiagnosed_as_absent(environment):
    log = EventLog(environment / "events.jsonl")
    _active_household(log)
    finance.declare_account(log, "pension", "GBP", name="Aviva")
    response = _client().get("/operations/capture?contract=pension-balance-update")
    assert "is registered, but it is not linked to an active household member" in response.text
    assert "No pension accounts" not in response.text


def test_capture_service_proposes_the_same_inert_contract_capture_without_http(environment):
    log = _capture_streams(environment)
    receipt = CaptureService(log).propose(
        "property-valuation-update", "property-value", {
            "amount": "450000", "currency": "GBP", "valid_at": "2023-11-14T22:13",
            "evidence_reference": "valuer-report-2026",
        }, actor=ALLOWED, channel="manual")
    proposal = ProposalInbox(log).proposals[receipt.proposal_id]
    assert proposal.state == "pending"
    assert proposal.draft_events[0]["kind"] == "finance.valuation.declared"
    assert not any(event["kind"] == "finance.valuation.declared" for event in log.events())


def test_capture_service_availability_is_structured_without_http(environment):
    log = EventLog(environment / "events.jsonl")
    household, _ = _active_household(log)
    service = CaptureService(log)
    absent = service.availability(household.id, "pension-balance-update")
    assert absent is not None
    assert absent.state == "no_resource_registered"
    assert absent.message == "No pension accounts are currently registered for balance updates."
    finance.declare_account(log, "pension", "GBP", name="Aviva")
    unlinked = service.availability(household.id, "pension-balance-update")
    assert unlinked is not None
    assert unlinked.state == "no_active_owner_link"


def test_resource_registration_refuses_owner_outside_active_household(environment):
    log = EventLog(environment / "events.jsonl")
    _active_household(log)
    outsider = declare_party(log, "person")
    response = _client().post("/operations/resources", data={
        "csrf": webauth.csrf_token(ALLOWED, webauth.load_config(), "finance-resource-registration"),
        "kind": "pension", "name": "Aviva", "resource_type": "pension", "currency": "GBP",
        "owner_id": outsider.id,
    })
    assert response.status_code == 403
    assert not FinanceEntityProjection(log).accounts


def test_bootstrap_failure_is_not_misdiagnosed_as_missing_resource(environment):
    log = EventLog(environment / "events.jsonl")
    household, person = _active_household(log)
    account = finance.declare_account(log, "pension", "GBP", name="Aviva")
    finance.link_ownership(log, "account", account.id, "owner", person.id)
    AssetRegistry(log, entity_exists=lambda subject: subject == account.id).register(
        AssetRegistration(account.id, "finance", "another-household"))
    app.state.capture_target_bootstrap_result = bootstrap_finance_capture_targets(log, household.id)
    response = _client().get("/operations/capture?contract=pension-balance-update")
    assert "could not prepare this capture from registered economic facts" in response.text
    assert "Register pension account" not in response.text


def test_confirmed_cash_capture_establishes_the_canonical_account_valuation(environment):
    log = EventLog(environment / "events.jsonl")
    household = declare_party(log, "household")
    grant_principal_household_authority(log, ALLOWED, household.id)
    person = declare_party(log, "person")
    join_household(log, person.id, household.id)
    account = finance.declare_account(log, "checking", "GBP", liquidity_classification="liquid")
    finance.link_ownership(log, "account", account.id, "owner", person.id)
    finance.declare_transaction(log, account.id, 1_000.0, "GBP", "income", 1_000.0)
    streams = TelemetryStreamRegistry(log)
    AssetRegistry(log, entity_exists=lambda subject_id: subject_id == account.id).register(
        AssetRegistration(account.id, "finance", household.id))
    streams.declare(TelemetryStream(
        id="cash-value", subject_id=account.id, property="cash_balance", channel="manual",
        refresh_policy="annual", confirmation_policy="review_each", source_identity="user:reviewer",
        unit_or_currency="GBP", validation_contract="numeric", household_id=household.id,
        expected_cadence="annual"))

    def cash_available(as_of=1_700_000_000.0):
        registry = MetricRegistry()
        registry.register(FinanceMetricProvider(FinanceEntityProjection(log), EntityProjection(log)))
        return registry.dispatch(MetricRequest("finance.cash_available", Subject("party", household.id),
                                               as_of=as_of))

    assert cash_available().value == 1_000.0
    client = _client()
    assert _submit_capture(client, "cash-balance-update", "cash-value", amount="1500",
                           evidence_reference="cash-statement-2026").status_code == 303
    proposal = next(iter(ProposalInbox(log).proposals.values()))
    assert _confirm_capture(client, proposal.id).status_code == 303
    valuation = next(event for event in log.events() if event["kind"] == "finance.valuation.declared")
    assert valuation["payload"]["subject_id"] == account.id
    assert valuation["payload"]["amount"] == 1500.0
    assert valuation["payload"]["currency"] == "GBP"
    assert valuation["payload"]["valuation_basis"] == "account_balance"
    assert valuation["payload"]["observation"]["external_document_ref"] == "cash-statement-2026"
    assert valuation["actor"] == ALLOWED
    projection = FinanceEntityProjection(log)
    assert projection.valuations_of(account.id)[0].provenance == [valuation["id"]]
    assert cash_available().value == 1_500.0
    valuation_read = FinancialResourceQuery(log, household.id).get_financial_resource_valuation(account.id)
    assert valuation_read["current_valuation"]["amount"] == 1_500.0
    assert valuation_read["current_valuation"]["canonical_valuation"]["event"]["canonical_id"] == valuation["id"]
    assert valuation_read["current_valuation"]["evidence"] == {
        "description": "cash-statement-2026", "kind": "external evidence reference"}

    # Effective date, not confirmation order, establishes the current value.
    for amount, valid_at in (("2000", "2023-11-15T22:13"), ("900", "2023-11-10T22:13")):
        assert _submit_capture(client, "cash-balance-update", "cash-value", amount=amount,
                               valid_at=valid_at).status_code == 303
        proposal = next(item for item in ProposalInbox(log).proposals.values() if item.state == "pending")
        assert _confirm_capture(client, proposal.id).status_code == 303
    assert cash_available(1_800_000_000.0).value == 2_000.0
    replayed = FinanceEntityProjection(EventLog(log.path))
    assert max(replayed.valuations_of(account.id), key=lambda item: item.as_of).amount == 2_000.0
