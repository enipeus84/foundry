"""Screenshot-first capture through website approval and canonical reads."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import html
import multiprocessing
import re
from threading import Barrier, Event
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from foundry import webauth
from foundry.application.capture import CaptureService
from foundry.application.mcp_context import McpPrincipal
from foundry.application.resources import FinancialResourceCommandService, FinancialResourceQuery
from foundry.core import grammar
from foundry.core.acquisition import (
    AcquisitionError, AssetRegistration, ConfirmationGate, EnvelopeProjection, EvidenceVault, ExternalRef,
    IdentityIndex, ManualAcquisitionProvider, ProposalInbox, ResolutionService, TelemetryStream,
    TelemetryStreamRegistry,
)
from foundry.core.entities import close_party, declare_party, join_household
from foundry.core.metrics import MetricRequest
from foundry.core.mission_targets import TargetQuantity
from foundry.core.principal_authority import grant_principal_household_authority, revoke_principal_household_authority
from foundry.core.scope import Subject
from foundry.demo_data import build
from foundry.eventlog import EventLog
from foundry.finance import entities as finance
from foundry.finance.acquisition import FINANCE_MANUAL_DRAFT_CONTRACT, FinanceManualInterpreter
from foundry.finance.capture_targets import finance_asset_registry
from foundry.finance.runtime_bootstrap import bootstrap_finance_capture_targets
from foundry.mcp_server import create_mcp_server
from foundry.web import _build_console, app


EMAIL = "operator@example.test"
NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc).timestamp()
VALUATION = "finance.valuation.declared"
ILLUSTRATION = "finance.pension_provider_projection.recorded"
RESOLUTION = "core.observation_proposal.updated"


@dataclass
class World:
    log: EventLog
    household: str
    member: str
    cash: str

    def tool(self, name, household=None):
        household = household or self.household
        principal = McpPrincipal(EMAIL, household, "claude-test", "test-model")
        server = create_mcp_server(FinancialResourceQuery(self.log, household), principal)
        return server._tool_manager.get_tool(name).fn

    def valuation(self, command, amount=52_400, day="2026-12-10", **fields):
        args = {"resource_id": self.cash, "capture_contract_id": "cash-balance-update",
                "amount": amount, "currency": "GBP", "as_at": day, "command_id": command, **fields}
        return self.tool("propose_financial_observation")(**args)

    def pension(self):
        return FinancialResourceCommandService(self.log).create_financial_resource(
            household_id=self.household, resource_type="pension", currency="GBP", provider="Aviva",
            owner=self.member, actor=EMAIL, require_authority=False)["id"]


@pytest.fixture
def world(monkeypatch, tmp_path):
    log = EventLog(tmp_path / "events.jsonl")
    for key, value in {
        "FOUNDRY_DATA_PATH": str(log.path), "FOUNDRY_EVIDENCE_VAULT_PATH": str(tmp_path / "vault"),
        "FOUNDRY_ALLOWED_EMAIL": EMAIL, "SESSION_SECRET": "unit-test-secret-approval",
        "APP_BASE_URL": "http://testserver", "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_PUBLISHABLE_KEY": "synthetic-key",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(webauth.time, "time", lambda: NOW)
    monkeypatch.setitem(app.state._state, "console_factory", _build_console)
    household, person = declare_party(log, "household"), declare_party(log, "person")
    join_household(log, person.id, household.id)
    grant_principal_household_authority(log, EMAIL, household.id)
    cash = FinancialResourceCommandService(log).create_financial_resource(
        household_id=household.id, resource_type="checking", currency="GBP", name="Day-to-day cash",
        owner=person.id, actor=EMAIL, require_authority=False)
    return World(log, household.id, person.id, cash["id"])


def _client(*, signed_in=True):
    client = TestClient(app, follow_redirects=False)
    if signed_in:
        client.cookies.set(webauth.SESSION_COOKIE, webauth.session_token(EMAIL, webauth.load_config()))
    return client


def _value(html_text, name):
    return html.unescape(re.search(rf'name="{name}" value="([^"]+)"', html_text)[1])


def _form(page):
    assert page.status_code in {200, 409}, page.text
    return {key: _value(page.text, key) for key in ("csrf", "review_state")}


def _url(receipt):
    return urlsplit(receipt["approval_url"]).path


def _confirm(client, receipt, page=None):
    url = _url(receipt)
    return client.post(url + "/confirm", data=_form(page if page is not None else client.get(url)))


def _events(log, kind):
    return [event for event in log.events() if event["kind"] == kind]


def _screenshot(fields=("amount", "as_at", "currency"), **changes):
    return {"kind": "screenshot", "retention": "operator_held", "captured_at": "2026-12-10T17:42:07+00:00",
            "identity_shown": "Account •••• 1234", "observed_fields": list(fields),
            "declared_fields": [], **changes}


def _illustration():
    return dict(provider="Aviva", observed_at="2026-07-10", currency="GBP", retirement_at="2040-07-10",
                fund_low=380_000, fund_medium=604_000, fund_high=1_100_000,
                income_low=22_500, income_medium=43_800, income_high=96_600,
                growth_low_percent=-.8, growth_medium_percent=2.2, growth_high_percent=5.1,
                income_basis="Annuity", source="Provider app", lineage="Operator-supplied reference")


def _sign_in_to_proposal(client, receipt, monkeypatch):
    destination = _url(receipt)
    redirect = client.get(receipt["approval_url"])
    assert redirect.status_code == 303
    assert parse_qs(urlsplit(redirect.headers["location"]).query) == {"return_to": [destination]}
    login = client.get(redirect.headers["location"])
    start = html.unescape(re.search(r'href="(/auth/google[^"]*)"', login.text)[1])
    assert client.get(start).status_code == 303
    monkeypatch.setattr(webauth, "exchange_code", lambda config, code, verifier: EMAIL)
    callback = client.get("/auth/callback?code=synthetic")
    assert callback.headers["location"] == destination
    return client.get(destination)


@pytest.mark.parametrize("day", ["2026-07-10", "2026-12-10"])
def test_screenshot_valuation_login_link_and_canonical_read(world, monkeypatch, day):
    evidence = _screenshot(["amount", "as_at"], declared_fields=["currency"],
                           identity_shown="Account <b>•••• 1234</b>")
    receipt = world.valuation("request-1", day=day, evidence_reference="<b>statement reference</b>", evidence=evidence)
    assert receipt["state"] == "pending" and receipt["approval_url"].startswith("http://testserver/acquisition/")
    assert receipt["inbox_url"] == "http://testserver/acquisition/inbox"
    assert "time not stated" in receipt["summary"]
    before = list(world.log.events())
    client = _client(signed_in=False)
    page = _sign_in_to_proposal(client, receipt, monkeypatch)
    assert list(world.log.events()) == before
    assert day in page.text and "time not stated" in page.text
    assert not re.search(rf"{day}[ T](?:00:00|01:00)", page.text)
    assert "&lt;b&gt;statement reference&lt;/b&gt;" in page.text
    assert "&lt;b&gt;•••• 1234&lt;/b&gt;" in page.text
    assert "Fields stated by the operator include currency" in page.text
    status = world.tool("get_observation_proposals")
    pending = status(receipt["proposal_id"])
    assert pending["as_of"] == day and pending["as_of_precision"] == "date"
    assert pending["canonical_event_id"] is None and pending["evidence"]["witness_model"] == "test-model"
    assert _confirm(client, receipt, page).status_code == 303
    event, = _events(world.log, VALUATION)
    observation = event["payload"]["observation"]
    assert observation["valid_on"] == day and observation["valid_at_precision"] == "date"
    assert datetime.fromtimestamp(observation["valid_at"], timezone.utc).isoformat() == day + "T00:00:00+00:00"
    assert observation["evidence"]["captured_at"] == evidence["captured_at"]
    assert observation["evidence_grade"] == "declared"
    assert observation["external_document_ref"] == "request-1"
    canonical = world.tool("get_financial_resource_valuation")(world.cash)["current_valuation"]
    assert canonical["as_of"] == day and canonical["as_of_precision"] == "date"
    assert canonical["evidence"]["description"] == "<b>statement reference</b>"
    assert "time not stated" in canonical["summary"]
    assert status(receipt["proposal_id"])["canonical_event_id"] == event["id"]
    assert status()["proposals"] == []


def test_illustration_login_link_updates_mission_without_changing_balance_or_net_worth(world, monkeypatch, tmp_path):
    log = EventLog(tmp_path / "demo-events.jsonl")
    monkeypatch.setenv("FOUNDRY_DATA_PATH", str(log.path))
    demo = build(log, as_of=NOW)
    grant_principal_household_authority(log, EMAIL, demo.household_id)
    bootstrap_finance_capture_targets(log, demo.household_id)
    finance.declare_pension_projection_authority(
        log, demo.alex_pension_id, projection_authority="provider_managed", provider_name="Aviva", reason="fixture")
    console = _build_console()
    mission = next(mission for mission in console.entities.missions.values()
                   if mission.assessment_policy_id == "finance.pension_independence.v1")
    targets = console.mission_targets
    descriptor = targets.metric_resolver.describe(mission.target_metric)
    targets.declare(household_id=demo.household_id, subject_id=demo.household_id, mission_id=mission.id,
                    metric_id=mission.target_metric,
                    destination=TargetQuantity(735_000, descriptor.unit_or_currency, descriptor.dimension),
                    destination_direction=descriptor.destination_direction,
                    horizon_kind="derived", horizon_at=None, effective_from=NOW)
    demo_world = World(log, demo.household_id, demo.alex_id, demo.joint_checking_id)
    values = _illustration()
    values["observed_at"] = "2026-12-10"
    evidence = _screenshot(sorted(set(values) - {"source", "lineage"}))
    query = demo_world.tool("get_financial_resource_valuation")
    before_valuation = query(demo.alex_pension_id)
    assessment_time = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    pension_value = demo_world.tool("get_current_pension_value")
    before_pension_value = pension_value(as_of=assessment_time)["current_pension_value"]
    net_worth = MetricRequest("finance.net_worth", Subject("party", demo.household_id), NOW)
    before_net_worth = _build_console().registry.dispatch(net_worth)
    receipt = demo_world.tool("propose_pension_provider_projection")(
        resource_id=demo.alex_pension_id, command_id="illustration-1", evidence_reference="Aviva screenshot",
        evidence=evidence, **values)
    assert _events(log, ILLUSTRATION) == []
    client = _client(signed_in=False)
    page = _sign_in_to_proposal(client, receipt, monkeypatch)
    for figure in ("380,000", "604,000", "1,100,000", "22,500", "43,800", "96,600", "-0.8%", "2.2%", "5.1%", "Annuity"):
        assert figure in page.text
    assert "2040-07-10 (time not stated)" in page.text and "Latest recorded illustration" in page.text
    assert _confirm(client, receipt, page).status_code == 303
    event, = _events(log, ILLUSTRATION)
    observation = event["payload"]["observation"]
    assert observation["retirement_on"] == "2040-07-10" and observation["valid_on"] == "2026-12-10"
    assert observation["stream_id"] != next(stream.id for stream in TelemetryStreamRegistry(log).streams.values()
        if stream.subject_id == demo.alex_pension_id and stream.property == "pension_balance")
    assert client.get("/missions/pension-independence").status_code == 200
    planning = demo_world.tool("explain_pension_independence_planning_point")(as_of=assessment_time)
    latest = next(item["latest_provider_projection"] for item in planning["provider_projections"]
                  if item["latest_provider_projection"] is not None)
    assert latest["evidence_reference"] == event["id"]
    assert latest["observed_at"] == "2026-12-10" and latest["retirement_at"] == "2040-07-10"
    assert query(demo.alex_pension_id) == before_valuation
    assert pension_value(as_of=assessment_time)["current_pension_value"] == before_pension_value
    after_net_worth = _build_console().registry.dispatch(net_worth)
    assert replace(after_net_worth, generated_at=before_net_worth.generated_at) == before_net_worth


def test_same_screenshot_creates_separate_confirmed_and_rejected_proposals(world):
    reference = "Aviva screenshot"
    resource = world.pension()
    valuation = world.valuation("balance", resource_id=resource, capture_contract_id="pension-balance-update",
                                evidence_reference=reference)
    illustration = world.tool("propose_pension_provider_projection")(
        resource_id=resource, command_id="illustration", evidence_reference=reference, **_illustration())
    assert valuation["proposal_id"] != illustration["proposal_id"]
    client = _client()
    assert _confirm(client, valuation).headers["location"] == "/acquisition/inbox"
    url = _url(illustration)
    assert client.post(url + "/reject", data={"csrf": _value(client.get(url).text, "csrf")}).status_code == 303
    rejected = client.get(url)
    assert "Pension illustration rejected" in rejected.text and 'name="review_state"' not in rejected.text
    assert len(_events(world.log, VALUATION)) == 1 and not _events(world.log, ILLUSTRATION)
    assert world.tool("get_observation_proposals")(illustration["proposal_id"])["state"] == "rejected"


def test_legacy_pension_bootstraps_a_dedicated_stream_and_historic_commands_are_inert(world):
    account = finance.declare_account(world.log, "pension", "GBP", provider_name="Aviva")
    finance.link_ownership(world.log, "account", account.id, "owner", world.member)
    finance_asset_registry(world.log).register(AssetRegistration(account.id, "finance", world.household))
    world.log.append("application.mcp_pension_provider_projection.proposed", {"proposal_id": "historic"})
    world.log.append("application.mcp_pension_provider_projection.executed", {"command_id": "historic"})
    tool = world.tool("propose_pension_provider_projection")
    before = list(world.log.events())
    with pytest.raises(ValueError, match="provide exactly one retirement"):
        tool(resource_id=account.id, command_id="incomplete", **{**_illustration(), "retirement_at": None})
    assert list(world.log.events()) == before
    values = {**_illustration(), "provider": "Other provider"}
    receipt = tool(resource_id=account.id, command_id="historic", **values)
    assert receipt["state"] == "pending" and receipt["proposal_id"] != "historic"
    assert any("provider differs" in warning for warning in receipt["warnings"])
    assert tool(resource_id=account.id, command_id="historic", **values) == receipt
    assert [stream.property for stream in TelemetryStreamRegistry(world.log).streams.values()
            if stream.subject_id == account.id] == ["pension_balance", "pension_provider_projection"]
    assert not _events(world.log, ILLUSTRATION)


def test_review_warns_when_property_basis_and_source_default_and_evidence_was_not_retained(world):
    property_ = finance.declare_asset(world.log, "property", "GBP", name="Home")
    finance_asset_registry(world.log).register(AssetRegistration(property_.id, "finance", world.household))
    TelemetryStreamRegistry(world.log).declare(TelemetryStream(
        "property-valuation", property_.id, "property_valuation", "manual", "annual", "review_each",
        "user:test", "GBP", "numeric", world.household, "annual"))
    receipt = world.valuation("property", resource_id=property_.id, capture_contract_id="property-valuation-update",
                              evidence_reference="valuation estimate", evidence=_screenshot(retention="not_retained"))
    assert receipt["warnings"] == ["The property valuation basis was defaulted.",
                                   "The property valuation source was defaulted.",
                                   "The original evidence was not retained."]
    assert "owner estimate" in _client().get(_url(receipt)).text


def test_stale_review_reports_the_new_current_value_and_can_be_reconfirmed(world):
    first = world.valuation("first", amount=100)
    second = world.valuation("second", amount=999)
    client = _client()
    old = client.get(_url(first))
    assert _confirm(client, second).status_code == 303
    before = list(world.log.events())
    stale = _confirm(client, first, old)
    assert stale.status_code == 409 and "Foundry changed since you opened this page" in stale.text
    assert "GBP 999.00" in stale.text and "later log entry" in stale.text
    assert list(world.log.events()) == before
    assert _confirm(client, first, stale).status_code == 303
    original_retry = _confirm(client, first, stale)
    assert original_retry.status_code == 409 and "Valuation confirmed." in original_retry.text
    assert 'name="review_state"' not in original_retry.text and len(_events(world.log, VALUATION)) == 2


@pytest.mark.parametrize("change", ["resource", "warning", "missing", "altered"])
def test_review_state_covers_resource_warnings_and_presence(world, change):
    staged = world.valuation("first")
    client = _client()
    url = _url(staged)
    fields = _form(client.get(url))
    if change == "resource":
        grammar.update(world.log, "finance", "account", world.cash, {"name": "Renamed account"}, "renamed")
    elif change == "warning":
        world.valuation("another")
    elif change == "missing":
        del fields["review_state"]
    else:
        fields["review_state"] = "0" * 64
    before = list(world.log.events())
    response = client.post(url + "/confirm", data=fields)
    assert response.status_code == 409 and "Foundry changed since you opened this page" in response.text
    if change == "resource":
        assert "Renamed account" in response.text
    if change == "warning":
        assert "Another proposal" in response.text
    assert list(world.log.events()) == before


def test_review_snapshot_is_stable_as_time_passes(world, monkeypatch):
    receipt = world.valuation("future", day="2026-12-14T12:00:15Z")
    client = _client()
    page = client.get(_url(receipt))
    assert "in the future when this proposal was staged" in page.text
    monkeypatch.setattr(webauth.time, "time", lambda: NOW + 30)
    assert _form(client.get(_url(receipt)))["review_state"] == _form(page)["review_state"]
    assert _confirm(client, receipt, page).status_code == 303


@pytest.mark.parametrize(("first", "second", "second_wins"), [
    ("2026-07-10", "2026-07-10T00:30", False),
    ("2026-07-10T00:30", "2026-07-10", True),
    ("2026-07-10", "2026-07-10T10:30", True),
    ("2026-07-10T10:30", "2026-07-10", False),
    ("2026-12-10", "2026-12-10T00:00Z", True),
    ("2026-12-10T00:00Z", "2026-12-10", True),
])
def test_review_matches_canonical_order_at_same_day_and_equal_timestamps(world, first, second, second_wins):
    client = _client()
    assert _confirm(client, world.valuation("first", amount=100, day=first)).status_code == 303
    receipt = world.valuation("second", amount=200, day=second)
    page = client.get(_url(receipt))
    assert ("It becomes the current value." in page.text) is second_wins
    assert ("The current value stays in place." in page.text) is (not second_wins)
    if "12-10" in first:
        assert "The effective timestamps are equal." in page.text
    else:
        assert "The effective timestamps determine which valuation is current." in page.text
    assert _confirm(client, receipt, page).status_code == 303
    current = world.tool("get_financial_resource_valuation")(world.cash)["current_valuation"]
    assert current["amount"] == (200 if second_wins else 100)


@pytest.mark.parametrize(("effective", "utc"), [
    ("2026-07-10T10:30", "2026-07-10T09:30:00+00:00"),
    ("2026-07-10T10:30-04:00", "2026-07-10T14:30:00+00:00"),
    ("2026-12-10T10:30", "2026-12-10T10:30:00+00:00"),
    ("2026-12-10T10:30+02:00", "2026-12-10T08:30:00+00:00"),
])
def test_timed_capture_preserves_offsets_and_uses_london_for_naive_values(world, effective, utc):
    receipt = world.valuation("timed", day=effective)
    assert _confirm(_client(), receipt).status_code == 303
    event, = _events(world.log, VALUATION)
    observation = event["payload"]["observation"]
    assert observation["valid_at_precision"] == "instant"
    assert datetime.fromtimestamp(observation["valid_at"], timezone.utc).isoformat() == utc


@pytest.mark.parametrize("evidence", [
    _screenshot(["currency", "amount"]),
    _screenshot(declared_fields=["currency"]),
    _screenshot(["amount", "as_at", "unknown"]),
    _screenshot(unknown="unsupported"),
    _screenshot(identity_shown="unmasked 1234 5678"),
    _screenshot(identity_shown="x" * 257),
    _screenshot(identity_shown="account\t1234"),
    _screenshot(captured_at="2026-13-10"),
])
def test_evidence_must_be_bounded_classified_and_redacted_at_source(world, evidence):
    before = list(world.log.events())
    with pytest.raises(ValueError, match="evidence|account numbers"):
        world.valuation("bad", evidence_reference="screenshot", evidence=evidence)
    assert list(world.log.events()) == before


def test_missing_date_reference_wrong_currency_and_legacy_balance_tool(world, monkeypatch):
    with pytest.raises(ValueError, match="evidence_reference is required"):
        world.valuation("bad", evidence=_screenshot())
    with pytest.raises(ValueError, match="as_at"):
        world.valuation("missing", day="")
    with pytest.raises(ValueError, match="currency must match"):
        world.valuation("wrong", currency="USD")
    tool = world.tool("record_account_balance")
    with pytest.raises(ValueError, match="balance capture refused"):
        tool(world.cash, 1000, "USD", "2026-12-10", "wrong-balance")
    receipt = tool(world.cash, 1000, "GBP", "2026-12-10", "balance-alt", "bank app")
    assert _confirm(_client(), receipt).status_code == 303
    current = world.tool("get_financial_resource_valuation")(world.cash)["current_valuation"]
    assert current["evidence"]["description"] == "bank app" and current["as_of"] == "2026-12-10"
    monkeypatch.delenv("APP_BASE_URL")
    result = world.tool("get_observation_proposals")(receipt["proposal_id"])
    assert result["approval_url"] is None and result["inbox_url"] is None


def test_revocation_refuses_confirm_and_reject_until_authority_returns(world):
    receipt = world.valuation("authority")
    client = _client()
    url = _url(receipt)
    fields = _form(client.get(url))
    revoke_principal_household_authority(world.log, EMAIL, world.household)
    before = list(world.log.events())
    for action, data in (("confirm", fields), ("reject", {"csrf": fields["csrf"]})):
        denied = client.post(f"{url}/{action}", data=data)
        assert denied.status_code == 403
        assert denied.text == "You no longer have authority to change this household. Nothing was recorded."
    assert list(world.log.events()) == before
    grant_principal_household_authority(world.log, EMAIL, world.household)
    assert client.post(url + "/confirm", data=fields).status_code == 303


def test_retirement_and_household_change_refuse_an_open_approval(world):
    client = _client()
    retired = world.valuation("retiring")
    page = client.get(_url(retired))
    stream_id = ProposalInbox(world.log).proposals[retired["proposal_id"]].stream_id
    world.log.append("core.telemetry_stream.retired", {"stream_id": stream_id, "reason": "retired", "retired_at": NOW})
    assert _confirm(client, retired, page).status_code == 409
    assert 'name="review_state"' not in client.get(_url(retired)).text

    pension = world.pension()
    moved = world.valuation("moving", resource_id=pension, capture_contract_id="pension-balance-update")
    moving_page = client.get(_url(moved))
    new_household = declare_party(world.log, "household")
    join_household(world.log, world.member, new_household.id)
    assert _confirm(client, moved, moving_page).status_code == 404
    assert client.get(_url(moved)).status_code == 404
    with pytest.raises(ValueError, match="not found"):
        world.tool("get_observation_proposals", household=new_household.id)(moved["proposal_id"])
    assert world.tool("get_observation_proposals", household=new_household.id)()["proposals"] == []
    assert not _events(world.log, VALUATION) and not _events(world.log, RESOLUTION)


def test_subject_moved_outside_household_is_refused_by_confirm_and_reject(world):
    log = world.log
    household = declare_party(log, "household")
    owner = declare_party(log, "person")
    join_household(log, owner.id, household.id)
    grant_principal_household_authority(log, EMAIL, household.id)
    resource = FinancialResourceCommandService(log).create_financial_resource(
        household_id=household.id, resource_type="checking", currency="GBP", name="Transferring cash",
        owner=owner.id, actor=EMAIL, require_authority=False)
    moved = World(log, household.id, owner.id, resource["id"])
    receipt = moved.valuation("transfer")
    client = _client()
    url = _url(receipt)
    page = client.get(url)
    fields = _form(page)
    finance.link_ownership(log, "account", resource["id"], "owner", world.member)
    close_party(log, owner.id, "transfer")
    assert client.post(url + "/confirm", data=fields).status_code == 404
    assert client.post(url + "/reject", data={"csrf": fields["csrf"]}).status_code == 404
    assert not _events(log, VALUATION) and not _events(log, RESOLUTION)


def test_website_illustration_authority_refusal_leaves_review_token_usable_once(world):
    pension = world.pension()
    values = _illustration()
    values.update(observed_at="2026-12-10T12:30", account_id=pension)
    del values["currency"]
    values["csrf"] = webauth.csrf_token(EMAIL, webauth.load_config(), "pension-projection-capture")
    review = _client().post("/operations/pension-projection/review", data=values)
    assert review.status_code == 200
    fields = {key: _value(review.text, key) for key in ("csrf", "review_token")}
    url = "/operations/pension-projection/confirm"
    revoke_principal_household_authority(world.log, EMAIL, world.household)
    before = list(world.log.events())
    denied = _client().post(url, data=fields)
    assert denied.status_code == 403 and "You no longer have authority" in denied.text
    assert list(world.log.events()) == before
    grant_principal_household_authority(world.log, EMAIL, world.household)
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=10)
        return _client().post(url, data=fields).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
        assert sorted(result.result(timeout=10) for result in results) == [200, 403]
    assert len(_events(world.log, ILLUSTRATION)) == 1
    assert len(_events(world.log, "operations.pension_projection_review.consumed")) == 1


def test_racing_reviews_for_same_resource_use_the_post_lock_current_value(world):
    receipts = [world.valuation("one", 100), world.valuation("two", 200)]
    pages = [_client().get(_url(receipt)) for receipt in receipts]
    barrier = Barrier(2)

    def submit(receipt, page):
        barrier.wait(timeout=10)
        return _confirm(_client(), receipt, page)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit, receipt, page) for receipt, page in zip(receipts, pages)]
        responses = [result.result(timeout=10) for result in results]
    assert sorted(response.status_code for response in responses) == [303, 409]
    refused = next(response for response in responses if response.status_code == 409)
    valuation, = _events(world.log, VALUATION)
    assert f"GBP {valuation['payload']['amount']:.2f}" in refused.text
    assert "Foundry changed since you opened this page" in refused.text


def _gate(log) -> ConfirmationGate:
    return ConfirmationGate(log, ProposalInbox(log), TelemetryStreamRegistry(log), IdentityIndex(log),
                            finance_asset_registry(log), FINANCE_MANUAL_DRAFT_CONTRACT)


def _resolution_job(path, proposal_id, operation, barrier, results):
    gate = _gate(EventLog(path))
    barrier.wait(timeout=15)
    try:
        if operation == "reject":
            gate.reject(proposal_id, actor=EMAIL, reason="test rejection")
        elif operation == "confirm_batch":
            gate.confirm_batch([proposal_id], actor=EMAIL)
        else:
            getattr(gate, operation)(proposal_id, actor=EMAIL)
    except AcquisitionError:
        results.put("refused")
    else:
        results.put(operation)


def _test_fact(world, value, *, external_ref=None):
    fact = {"kind": "cash_balance", "subject_id": world.cash, "valid_at": NOW - 1,
            "value": value, "unit": "GBP", "canonical_event": {"kind": VALUATION, "payload": {
                "entity_id": f"test-draft-{value}", "subject_id": world.cash,
                "as_of": NOW - 1, "amount": value, "currency": "GBP"}}}
    if external_ref is not None:
        fact["external_ref"] = external_ref.as_dict()
    return fact


def test_incomplete_legacy_draft_leaves_other_inbox_reviews_available(world):
    fact = _test_fact(world, 50)
    del fact["canonical_event"]["payload"]["as_of"]
    stream = next(item for item in TelemetryStreamRegistry(world.log).streams.values()
                  if item.subject_id == world.cash)
    proposal = CaptureService(world.log).propose_fact(
        world.household, stream.id, fact, actor=EMAIL, channel="manual")
    other = world.valuation("complete")
    client = _client()
    review = client.get("/acquisition/inbox")
    assert review.status_code == 200 and "The canonical draft is incomplete." in review.text
    assert other["proposal_id"] in review.text and proposal.proposal_id in review.text
    url = f"/acquisition/proposals/{proposal.proposal_id}"
    assert client.post(url + "/confirm", data=_form(client.get(url))).status_code == 409
    assert _confirm(client, other).status_code == 303


@pytest.mark.parametrize(("policy", "method"), [
    ("review_each", "confirm"), ("review_batch", "confirm_batch"), ("auto_commit", "apply_confirmation_policy"),
])
def test_confirmation_policies_race_with_rejection_without_split_outcomes(world, policy, method):
    from queue import Queue

    stream = TelemetryStream("race", world.cash, "cash_balance", "manual", "annual", policy,
                             "user:test", "GBP", "numeric", world.household, "annual")
    TelemetryStreamRegistry(world.log).declare(stream)
    proposal_id = CaptureService(world.log).propose_fact(
        world.household, stream.id, _test_fact(world, 50), actor=EMAIL, channel="manual").proposal_id
    barrier, results = Barrier(2), Queue()
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(_resolution_job, world.log.path, proposal_id, operation, barrier, results)
                 for operation in (method, "reject")]
        for call in calls:
            call.result(timeout=15)
    assert sum(results.get_nowait() == "refused" for _ in range(2)) == 1
    resolution, = _events(world.log, RESOLUTION)
    assert len(_events(world.log, VALUATION)) == (resolution["payload"]["resolution"] == "confirmed")


@pytest.mark.parametrize("workers", ["threads", "processes"])
def test_concurrent_confirmation_appends_once(world, workers):
    proposal_id = world.valuation("parallel")["proposal_id"]
    if workers == "threads":
        from queue import Queue

        barrier, results = Barrier(2), Queue()
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(_resolution_job, world.log.path, proposal_id, "confirm", barrier, results)
                     for _ in range(2)]
            for call in calls:
                call.result(timeout=15)
    else:
        context = multiprocessing.get_context("spawn")
        barrier, results = context.Barrier(2), context.Queue()
        processes = [context.Process(target=_resolution_job,
                     args=(world.log.path, proposal_id, "confirm", barrier, results)) for _ in range(2)]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join(timeout=20)
                assert process.exitcode == 0
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
    assert sorted(results.get(timeout=3) for _ in range(2)) == ["confirm", "refused"]
    assert len(_events(world.log, VALUATION)) == len(_events(world.log, RESOLUTION)) == 1
    assert world.log.verify()


@pytest.mark.parametrize("revocation_first", [True, False])
def test_revoke_and_confirm_serialize_in_log_order(world, monkeypatch, revocation_first):
    from foundry.core.principal_authority import PrincipalHouseholdAuthority

    staged = world.valuation("revoke-racing")
    fields = _form(_client().get(_url(staged)))
    start, release = Event(), Event()
    original = PrincipalHouseholdAuthority.permits_write

    def permits(authority, principal, household):
        if not revocation_first:
            start.set()
            assert release.wait(10)
        return original(authority, principal, household)

    monkeypatch.setattr(PrincipalHouseholdAuthority, "permits_write", permits)

    def revoke():
        log = EventLog(world.log.path)
        with log.exclusive():
            if revocation_first:
                start.set()
                assert release.wait(10)
            return revoke_principal_household_authority(log, EMAIL, world.household)

    def confirm():
        return _client().post(_url(staged) + "/confirm", data=fields)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (revoke, confirm) if revocation_first else (confirm, revoke)
        one = pool.submit(first)
        assert start.wait(10)
        two = pool.submit(second)
        release.set()
        first_result, second_result = one.result(timeout=15), two.result(timeout=15)
    if revocation_first:
        assert second_result.status_code == 403 and not _events(world.log, VALUATION)
    else:
        assert first_result.status_code == 303
        ids = [event["id"] for event in world.log.events()]
        assert ids.index(_events(world.log, RESOLUTION)[0]["id"]) < ids.index(second_result["id"])


def test_event_lock_nests_by_resolved_path_and_releases_on_exception(world, tmp_path):
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(world.log.path)
    other = EventLog(alias)
    with pytest.raises(RuntimeError, match="interrupted"):
        with world.log.exclusive():
            with other.exclusive():
                other.append("test.nested", {})
                raise RuntimeError("interrupted")
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(other.append, "test.after", {}).result(timeout=5)["kind"] == "test.after"
    assert world.log.verify()


@pytest.mark.parametrize("stop_after", [1, 2, 3, 4])
def test_interrupted_confirmation_resumes_each_append_without_duplicates(world, tmp_path, monkeypatch, stop_after):
    log = world.log
    streams = TelemetryStreamRegistry(log)
    stream = next(item for item in streams.streams.values() if item.subject_id == world.cash)
    identities = IdentityIndex(log)
    reference = ExternalRef("provider", "1234")
    identities.declare(world.household, reference, world.cash, "prior", EMAIL)
    identities.rebuild()
    vault = EvidenceVault(tmp_path / "vault", authorized=lambda actor: actor == EMAIL)
    provider = ManualAcquisitionProvider(log, streams, vault, [stream.id])
    envelope = provider.capture(stream.id, {
        "observations": [_test_fact(world, 100, external_ref=reference), _test_fact(world, 200)],
    }, received_at=NOW, actor=EMAIL, source_identity=stream.source_identity, external_ref="interrupted")
    interpreter = FinanceManualInterpreter(
        vault, EnvelopeProjection(log), streams, ResolutionService(identities, finance_asset_registry(log), ProposalInbox(log)))
    proposal = interpreter.interpret(envelope.id, EMAIL)
    append = log.append
    attempts = 0

    def interrupt(kind, payload, actor="user"):
        nonlocal attempts
        event = append(kind, payload, actor)
        attempts += 1
        if attempts == stop_after:
            raise RuntimeError("interrupted after append")
        return event

    with monkeypatch.context() as patch:
        patch.setattr(log, "append", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            _gate(log).confirm(proposal.id, actor=EMAIL)
    before = list(log.events())
    with pytest.raises(AcquisitionError, match="canonical events|not pending"):
        _gate(EventLog(log.path)).reject(proposal.id, actor=EMAIL, reason="too late")
    assert list(log.events()) == before
    if stop_after < 4:
        assert len(_gate(EventLog(log.path)).confirm(proposal.id, actor=EMAIL)) == 2
    else:
        with pytest.raises(AcquisitionError, match="not pending"):
            _gate(EventLog(log.path)).confirm(proposal.id, actor=EMAIL)
    assert len(_events(log, VALUATION)) == 2
    assert len(_events(log, "core.identity_alias.declared")) == 2  # Includes the prior identity.
    assert len(_events(log, RESOLUTION)) == 1 and log.verify()


def test_all_canonical_events_allow_website_to_finish_an_interrupted_approval(world, monkeypatch):
    receipt = world.valuation("interrupted")
    client = _client()
    fields = _form(client.get(_url(receipt)))
    append = EventLog.append

    def interrupt(log, kind, payload, actor="user"):
        if kind == RESOLUTION:
            raise RuntimeError("interrupted before resolution")
        return append(log, kind, payload, actor)

    with monkeypatch.context() as patch:
        patch.setattr(EventLog, "append", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            client.post(_url(receipt) + "/confirm", data=fields)
    assert len(_events(world.log, VALUATION)) == 1 and not _events(world.log, RESOLUTION)
    revoke_principal_household_authority(world.log, EMAIL, world.household)
    assert client.post(_url(receipt) + "/confirm", data={"csrf": fields["csrf"]}).status_code == 403
    grant_principal_household_authority(world.log, EMAIL, world.household)
    assert client.post(_url(receipt) + "/confirm", data={"csrf": fields["csrf"]}).status_code == 303
    assert len(_events(world.log, VALUATION)) == len(_events(world.log, RESOLUTION)) == 1


def test_recovery_refuses_an_existing_event_that_differs_from_its_draft(world):
    receipt = world.valuation("mismatch")
    staged = ProposalInbox(world.log).proposals[receipt["proposal_id"]]
    world.log.append(VALUATION, {**staged.draft_events[0]["payload"], "amount": 1,
        "observation": {**staged.observations[0], "evidence_grade": staged.evidence_grade},
        "provenance": {"proposal_id": staged.id, "evidence_id": staged.evidence_id,
                       "interpreter_id": staged.interpreter_id, "interpreter_version": staged.interpreter_version,
                       "confirmed_by": EMAIL}}, actor=EMAIL)
    before = list(world.log.events())
    with pytest.raises(AcquisitionError, match="does not match its draft"):
        _gate(world.log).confirm(staged.id, actor=EMAIL)
    assert list(world.log.events()) == before
