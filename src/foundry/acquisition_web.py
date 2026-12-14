"""The deliberately small authenticated RFC-011 confirmation surface.

This is separate from Mission Control: acquisition proposals are staging
evidence, never mission telemetry, and are only exposed to the authorised
household through an explicit inbox route.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from foundry import webauth
from foundry.application.observation_review import ObservationReview, review_state
from foundry.core.acquisition import (
    AcquisitionError, AssetRegistry, ConfirmationGate, EnvelopeProjection, EvidenceUnavailable,
    EvidenceVault, IdentityIndex, ProposalInbox, ProvenanceService, TelemetryStreamRegistry,
    redact_credentials,
)
from foundry.core.principal_authority import PrincipalHouseholdAuthority
from foundry.finance.acquisition import FINANCE_MANUAL_DRAFT_CONTRACT
from foundry.finance.capture_targets import finance_asset_registry
from foundry.finance.entities import FinanceEntityProjection
from foundry.finance.vocab import VALUE_OWNERSHIP_RELATIONS
from foundry.mission_control import _as_of, _footer, _render


router = APIRouter()
_PURPOSE = "rfc011-confirmation"
_AUTHORITY_LOST = "You no longer have authority to change this household. Nothing was recorded."
_REVIEW_CHANGED = "Foundry changed since you opened this page. Nothing was recorded. Please review again."


def _email(request: Request) -> str | None:
    cfg = webauth.load_config()
    email = webauth.session_email(request.cookies.get(webauth.SESSION_COOKIE), cfg)
    return email if email and email == cfg.allowed_email else None


def _console(request: Request):
    return request.app.state.console_factory()


def _login(request: Request) -> RedirectResponse:
    path = webauth.local_return_path(request.url.path)
    query = "?" + urlencode({"return_to": path}) if path else ""
    return RedirectResponse("/login" + query, status_code=303)


def _household_id(console) -> str | None:
    households = [party for party in console.entities.parties.values()
                  if party.party_type == "household" and party.status == "active"]
    return households[-1].id if households else None


def _vault_root() -> Path:
    configured = os.environ.get("FOUNDRY_EVIDENCE_VAULT_PATH")
    if configured:
        return Path(configured)
    return Path(os.environ.get("FOUNDRY_DATA_PATH", "foundry_data/events.jsonl")).with_suffix(".vault")


def _vault(email: str) -> EvidenceVault:
    return EvidenceVault(_vault_root(), authorized=lambda actor: actor == email)


def _asset_registry(console) -> AssetRegistry:
    """Use the RFC-015 Finance resolver; never admit a made-up subject."""
    return finance_asset_registry(console.log)


def _confirmed_return_path(console, proposal) -> str:
    """Choose the operator's existing Mission destination after confirmation.

    This remains a deliberately small presentation mapping.  The proposal's
    declared telemetry stream already identifies the property-valuation
    capture target; it is the current update surfaced by Mortgage Freedom.
    All other confirmed captures retain the established provenance destination.
    """
    stream = TelemetryStreamRegistry(console.log).streams.get(proposal.stream_id)
    if stream is not None and stream.property == "property_valuation":
        return "/missions/mortgage-freedom"
    return f"/acquisition/proposals/{quote(proposal.id, safe='')}/provenance"


def _scoped_proposal(request: Request, proposal_id: str):
    email = _email(request)
    if email is None:
        return None, None, None, _login(request)
    console = _console(request)
    proposal = ProposalInbox(console.log).proposals.get(proposal_id)
    if proposal is None or proposal.household_id != _household_id(console):
        return None, None, None, HTMLResponse("Not found", status_code=404)
    envelope = EnvelopeProjection(console.log).envelopes.get(proposal.envelope_id)
    if envelope is None:
        return None, None, None, HTMLResponse("Not found", status_code=404)
    return email, console, (proposal, envelope), None


def _timestamp(value: float | None) -> str:
    if value is None:
        return "—"
    import time
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(value))
    except (OverflowError, OSError, TypeError, ValueError):
        return "Invalid timestamp"


def _page(console, items: list[str], *, status_code: int = 200) -> HTMLResponse:
    """The confirmation gate is part of Operations, not a developer page."""
    body = "".join(items) or "<p>No pending acquisition proposals.</p>"
    operations_body = f"""<style>
  .acq-hero {{ padding: 126px 0 44px; border-bottom: 1px solid var(--line); margin-bottom: 42px; }}
  .acq-hero h1 {{ font-size: clamp(38px,5vw,58px); font-weight: 540; letter-spacing: -.04em; margin: 10px 0; }}
  .acq-hero p {{ color: var(--muted); font-size: 15px; }}
  .acq-eyebrow, .acq-panel h2 {{ font-size: 9px; font-weight: 650; letter-spacing: .22em; color: var(--faint); }}
  .acq-panel {{ border-top: 1px solid var(--line); padding: 26px 0; }}
  .acq-panel > article {{ padding: 24px 0; border-bottom: 1px solid var(--line); }}
  .acq-panel article h2 {{ color: var(--text); font-size: 17px; letter-spacing: normal; margin-bottom: 18px; }}
  .acq-panel dl {{ display:grid; grid-template-columns:minmax(150px, .42fr) 1fr; gap:9px 20px; color:var(--text); font-size:13px; }}
  .acq-panel dt {{ color: var(--faint); }} .acq-panel dd {{ min-width: 0; overflow-wrap:anywhere; }}
  .acq-panel table {{ text-align:left; width:100%; border-collapse:collapse; margin:16px 0; font-size:13px; }}
  .acq-panel th, .acq-panel td {{ padding:7px 10px; border-bottom:1px solid var(--line); overflow-wrap:anywhere; }}
  .acq-panel .actions {{ display:flex; flex-wrap:wrap; }}
  .acq-panel code {{ overflow-wrap:anywhere; color:var(--muted); }} .acq-panel pre {{ margin-top: 20px; }}
  .acq-panel button {{ margin:20px 10px 0 0; padding:10px 13px; border:1px solid var(--line-strong); background:transparent; color:var(--text); cursor:pointer; font-size:10px; font-weight:650; letter-spacing:.14em; }}
  .acq-panel .warn {{ color: var(--amber); font-size: 13px; margin-top: 14px; }}
  .acq-panel a {{ color: var(--blue); text-decoration: underline; text-underline-offset: 3px; }}
  .acq-panel details {{ margin-top:20px; border-top:1px solid var(--line); }}
  .acq-panel summary {{ cursor:pointer; padding-top:16px; color:var(--muted); font-size:10px; font-weight:650; letter-spacing:.14em; }}
  .acq-panel summary::after {{ content:"+"; float:right; font-size:16px; }}
  .acq-panel details[open] summary::after {{ content:"−"; }}
  @media (max-width:620px) {{ .acq-hero {{ padding-top:94px; }} .acq-panel dl {{ grid-template-columns:1fr; gap:4px; }} .acq-panel dd {{ margin-bottom:10px; }} }}
</style><section class="acq-hero"><div class="acq-eyebrow">OPERATIONS · REVIEW</div><h1>Review captured information.</h1><p>Nothing changes in your plan until you confirm it here.</p></section>
<section class="acq-panel"><h2>ACQUISITION QUEUE <span class="sr-only">ACQUISITION INBOX</span></h2>{body}</section>"""
    response = _render("Review captures", operations_body + _footer(console), _as_of(console), "/operations")
    response.status_code = status_code
    return response


def _text(value) -> str:
    return html.escape(str(value)) if value is not None else "—"


def _detail(label: str, value) -> str:
    return f"<dt>{html.escape(label)}</dt><dd>{_text(value)}</dd>"


def _value(value: dict) -> str | None:
    amount = value.get("value")
    if not isinstance(amount, (int, float)):
        return None
    currency = value.get("currency")
    return f"{currency} {amount:,.2f}" if currency else f"{amount:g}"


def _illustration_table(proposed: dict, current: dict | None) -> str:
    rows = []
    for name, key in (
        ("Provider", "provider"), ("Illustration date", "as_of_label"), ("Currency", "currency"),
        ("Retirement point", "retirement"),
        ("Low projected fund", "fund_low"), ("Medium projected fund", "fund_medium"),
        ("High projected fund", "fund_high"), ("Low annual income", "income_low"),
        ("Medium annual income", "income_medium"), ("High annual income", "income_high"),
        ("Low growth", "growth_low_percent"), ("Medium growth", "growth_medium_percent"),
        ("High growth", "growth_high_percent"), ("Income basis", "income_basis"),
        ("Source", "source"), ("Lineage", "lineage"),
    ):
        columns = []
        for record in (proposed, current or {}):
            value = record.get(key)
            if key == "retirement":
                age = record.get("retirement_age")
                value = f"Age {age:g}" if age is not None else record.get("retirement_at_label")
            elif value is not None and key.endswith("_percent"):
                value = f"{value:g}%"
            elif value is not None and key.startswith(("fund_", "income_")) and key != "income_basis":
                value = f"{value:,.2f}"
            columns.append(f"<td>{_text(value)}</td>")
        cells = "".join(columns)
        rows.append(f'<tr><th scope="row">{name}</th>{cells}</tr>')
    return ("<table><thead><tr><th>Figure</th><th>Proposed illustration</th>"
            "<th>Latest recorded illustration</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def _card(review: dict, token: str, *, link: bool = False) -> str:
    proposal_id = quote(review["proposal_id"], safe="")
    path = f"/acquisition/proposals/{proposal_id}"
    title = _text(review["label"])
    heading = f'<a href="{path}">{title}</a>' if link else title
    resource = review["resource"] or {}
    owners = ", ".join(owner["name"] for owner in review["owners"])
    proposed, current = review["proposed"], review["current"] or {}
    details = (
        _detail("Resource", resource.get("name") or review["subject_id"])
        + _detail("Owner", owners or None)
        + _detail("State", review["state"].capitalize())
    )
    if review["observation_kind"] == "pension_provider_projection":
        comparison = _illustration_table(proposed, current)
    else:
        details += _detail("Proposed value", _value(proposed))
        details += _detail("Effective date", proposed.get("as_of_label"))
        if review["label"] == "Valuation":
            details += _detail("Current value", _value(current))
            details += _detail("Current effective date", current.get("as_of_label"))
            if proposed.get("valuation_basis"):
                details += _detail("Valuation basis", proposed["valuation_basis"].replace("_", " "))
            if proposed.get("source"):
                details += _detail("Source", proposed["source"])
        comparison = ""
    evidence = review["evidence"] or {}
    details += _detail("Evidence reference", review["evidence_reference"])
    if evidence:
        retention = {"operator_held": "Original held by the operator", "not_retained": "Original not retained"}
        details += _detail("Evidence type", evidence["kind"].replace("_", " ").capitalize())
        details += _detail("Retention", retention[evidence["retention"]])
        details += _detail("Captured at", evidence.get("captured_at"))
        details += _detail("Identity shown", evidence.get("identity_shown"))
        details += _detail("Observed fields", ", ".join(evidence["observed_fields"]) or None)
        details += _detail("Operator-stated fields", ", ".join(evidence["declared_fields"]) or None)
        details += _detail("Extraction client and model", f"{evidence['client']} · {evidence['witness_model']}")
    if current.get("event_id"):
        details += _detail("Current record event", current["event_id"])
    if review["canonical_event_id"]:
        details += _detail("Confirmed event", review["canonical_event_id"])
    if review["resolution_reason"]:
        details += _detail("Resolution", review["resolution_reason"])
    warnings = "".join(f'<p class="warn">{_text(warning)}</p>' for warning in review["warnings"])
    ordering = f"<p>{_text(review['ordering'])}</p>" if review["ordering"] else ""
    actions = ""
    if review["state"] == "pending" and review["stream_active"]:
        csrf = html.escape(token, quote=True)
        actions = f"""<div class="actions">
<form method="post" action="{path}/confirm"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="review_state" value="{review_state(review)}"><button type="submit">Confirm</button></form>
<form method="post" action="{path}/reject"><input type="hidden" name="csrf" value="{csrf}"><button type="submit">Reject</button></form>
</div>"""
    audit = review["audit"]
    technical = (
        _detail("Capture identifier", review["proposal_id"])
        + _detail("Evidence identifier", audit["evidence_id"])
        + _detail("Source identity", audit["source_identity"])
        + _detail("Identity outcomes", ", ".join(audit["identity_outcomes"]) or None)
        + _detail("Observed at", audit["observed_at_label"])
        + _detail("Received at", _timestamp(audit["received_at"]))
        + _detail("Recorded at", _timestamp(audit["recorded_at"]))
        + _detail("Evidence grade", review["evidence_grade"])
        + _detail("Interpreter", audit["interpreter"])
        + _detail("Canonical event types", ", ".join(review["draft_event_kinds"]))
    )
    provenance = (f' · <a href="{path}/provenance">Confirmation provenance</a>'
                  if review["canonical_event_id"] else "")
    return f"""<article><h2>{heading}</h2><p>{_text(review["summary"])}</p>
<dl>{details}</dl>{comparison}{ordering}{warnings}{actions}
<details><summary>TECHNICAL DETAILS</summary><dl>{technical}</dl>
<p><a href="{path}/evidence">Review captured evidence details</a>{provenance}</p></details></article>"""


@router.get("/acquisition/inbox", response_class=HTMLResponse)
def inbox(request: Request):
    email = _email(request)
    if email is None:
        return _login(request)
    console = _console(request)
    household_id = _household_id(console)
    if household_id is None:
        return _page(console, [])
    token = webauth.csrf_token(email, webauth.load_config(), _PURPOSE)
    reviews = ObservationReview(console.log, household_id).pending()
    return _page(console, [_card(review, token, link=True) for review in reviews if review["stream_active"]])


@router.get("/acquisition/proposals/{proposal_id}", response_class=HTMLResponse)
def proposal_review(request: Request, proposal_id: str):
    email, console, scoped, error = _scoped_proposal(request, proposal_id)
    if error is not None:
        return error
    proposal, _ = scoped
    review = ObservationReview(console.log, proposal.household_id).get(proposal.id)
    if review is None:
        return HTMLResponse("Not found", status_code=404)
    token = webauth.csrf_token(email, webauth.load_config(), _PURPOSE)
    return _page(console, [_card(review, token), '<p><a href="/acquisition/inbox">Back to inbox</a></p>'])


@router.get("/acquisition/proposals/{proposal_id}/evidence", response_class=HTMLResponse)
def evidence_preview(request: Request, proposal_id: str):
    email, console, scoped, error = _scoped_proposal(request, proposal_id)
    if error is not None:
        return error
    proposal, envelope = scoped
    try:
        raw = _vault(email).get(envelope.payload_hash, email)
        if envelope.payload_media_type == "application/json":
            preview = json.dumps(_display_evidence(redact_credentials(json.loads(raw.decode("utf-8")))),
                                 sort_keys=True, indent=2, ensure_ascii=False)
        elif envelope.payload_media_type == "text/plain":
            preview = str(redact_credentials(raw.decode("utf-8")))
        else:
            raise EvidenceUnavailable("evidence preview media type is unavailable")
    except (EvidenceUnavailable, UnicodeDecodeError, json.JSONDecodeError):
        return HTMLResponse("Evidence unavailable", status_code=404)
    return _page(console, [f"<article><h2>Evidence review</h2><dl><dt>Evidence identifier</dt><dd><code>{html.escape(envelope.payload_hash)}</code></dd>"
                  f"<dt>Source</dt><dd>{html.escape(envelope.source_identity)}</dd></dl>"
                  f"<pre>{html.escape(preview)}</pre><p><a href=\"/acquisition/inbox\">Back to inbox</a></p></article>"])


def _display_evidence(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("observations"), list):
        return payload
    for fact in payload["observations"]:
        if not isinstance(fact, dict) or not isinstance(fact.get("canonical_event"), dict):
            continue
        canonical = fact["canonical_event"].get("payload")
        if not isinstance(canonical, dict):
            continue
        if fact.get("valid_at_precision") == "date" and fact.get("valid_on"):
            date = f"{fact['valid_on']} (time not stated)"
            for values, fields in ((fact, ("valid_at", "observed_at")),
                                   (canonical, ("as_of", "observed_at"))):
                for field in fields:
                    if field in values:
                        values[field] = date
        if fact.get("retirement_at_precision") == "date" and fact.get("retirement_on"):
            canonical["retirement_at"] = f"{fact['retirement_on']} (time not stated)"
    return payload


@router.get("/acquisition/proposals/{proposal_id}/provenance", response_class=HTMLResponse)
def provenance(request: Request, proposal_id: str):
    _, console, scoped, error = _scoped_proposal(request, proposal_id)
    if error is not None:
        return error
    proposal, _ = scoped
    canonical = next((event for event in console.log.events()
                      if isinstance(event["payload"], dict)
                      and isinstance(event["payload"].get("provenance"), dict)
                      and event["payload"]["provenance"].get("proposal_id") == proposal.id), None)
    if canonical is None:
        return HTMLResponse("Provenance unavailable", status_code=404)
    try:
        chain = ProvenanceService(console.log).explain(canonical["id"])
    except AcquisitionError:
        return HTMLResponse("Provenance unavailable", status_code=404)
    rendered = html.escape(json.dumps(chain, sort_keys=True, indent=2))
    return _page(console, [f"<article><h2>Confirmation provenance</h2><pre>{rendered}</pre>"
                  f"<p><a href=\"/acquisition/inbox\">Back to inbox</a></p></article>"])


def _gate(console, proposal_id: str):
    proposals = ProposalInbox(console.log)
    proposal = proposals.proposals.get(proposal_id)
    if proposal is None or proposal.household_id != _household_id(console):
        return None, HTMLResponse("Not found", status_code=404)
    registry = _asset_registry(console)
    return ConfirmationGate(console.log, proposals, TelemetryStreamRegistry(console.log),
                            IdentityIndex(console.log), registry,
                            FINANCE_MANUAL_DRAFT_CONTRACT), None


def _require_write_authority(console, proposal, email: str) -> None:
    if not PrincipalHouseholdAuthority(console.log).permits_write(email, proposal.household_id):
        raise PermissionError(_AUTHORITY_LOST)
    registry = _asset_registry(console)
    finance = FinanceEntityProjection(console.log)
    parties = console.entities.parties
    active_households = {party.id for party in parties.values()
                         if party.party_type == "household" and party.status == "active"}
    for observation in proposal.observations:
        subject_id = observation.get("subject_id")
        if not isinstance(subject_id, str):
            raise LookupError(subject_id)
        registration = registry.registrations.get(subject_id)
        if (not registry.entity_exists(subject_id)
                or registration is None or registration.household_id != proposal.household_id
                or registration.domain != "finance"):
            raise LookupError(subject_id)
        subject = (finance.accounts.get(subject_id) or finance.assets.get(subject_id)
                   or finance.obligations.get(subject_id))
        if subject is not None and subject.status != "active":
            raise AcquisitionError("proposal target is retired")
        if subject is not None:
            owners = (parties.get(link.target) for link in subject.ownership
                      if link.relation in VALUE_OWNERSHIP_RELATIONS)
            owner_households = {household for owner in owners if owner is not None and owner.status == "active"
                                for household in owner.memberships} & active_households
            if owner_households and proposal.household_id not in owner_households:
                raise LookupError(subject_id)


async def _review_form(request: Request, *, confirming: bool) -> dict[str, str] | None:
    """Take credentials only from the form body, with one value per field."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type != "application/x-www-form-urlencoded":
        return None
    try:
        fields = parse_qs((await request.body()).decode("utf-8"), strict_parsing=True,
                          keep_blank_values=True)
    except (UnicodeDecodeError, ValueError):
        return None
    allowed = {"csrf", "review_state"} if confirming else {"csrf"}
    if "csrf" not in fields or set(fields) - allowed or any(len(values) != 1 for values in fields.values()):
        return None
    return {key: values[0] for key, values in fields.items()}


@router.post("/acquisition/proposals/{proposal_id}/confirm")
async def confirm(request: Request, proposal_id: str):
    fields = await _review_form(request, confirming=True)
    return _resolve(request, proposal_id, fields, confirming=True)


@router.post("/acquisition/proposals/{proposal_id}/reject")
async def reject(request: Request, proposal_id: str):
    fields = await _review_form(request, confirming=False)
    return _resolve(request, proposal_id, fields, confirming=False)


def _resolve(request: Request, proposal_id: str, fields: dict | None, *, confirming: bool):
    email = _email(request)
    if email is None:
        return RedirectResponse("/login", status_code=303)
    cfg = webauth.load_config()
    if fields is None or not webauth.verify_csrf(fields.get("csrf"), email, cfg, _PURPOSE):
        return HTMLResponse("Forbidden", status_code=403)
    with _console(request).log.exclusive():
        console = _console(request)
        gate, error = _gate(console, proposal_id)
        if error is not None:
            return error
        proposal = gate.inbox.proposals[proposal_id]
        fresh_review = None

        def precondition(pending):
            nonlocal fresh_review
            _require_write_authority(console, pending, email)
            if not confirming:
                return
            existing = gate.canonical_events(pending.id)
            if existing and len(existing) == len(pending.draft_events):
                return  # The gate will match every draft before completing the follow-up records.
            fresh_review = ObservationReview(console.log, pending.household_id).get(pending.id)
            if fresh_review is None or fields.get("review_state") != review_state(fresh_review):
                raise AcquisitionError(_REVIEW_CHANGED)

        try:
            if confirming:
                gate.confirm(proposal_id, actor=email, precondition=precondition)
                other_pending = any(item.household_id == proposal.household_id and item.state == "pending"
                                    for item in gate.inbox.proposals.values())
                destination = "/acquisition/inbox" if other_pending else _confirmed_return_path(console, proposal)
            else:
                gate.reject(proposal_id, actor=email, reason="rejected from authenticated inbox",
                            precondition=precondition)
                destination = "/acquisition/inbox"
        except PermissionError as exc:
            return HTMLResponse(html.escape(str(exc)), status_code=403)
        except LookupError:
            return HTMLResponse("Not found", status_code=404)
        except AcquisitionError as exc:
            review = fresh_review or ObservationReview(console.log, proposal.household_id).get(proposal.id)
            token = webauth.csrf_token(email, cfg, _PURPOSE)
            cards = [f'<p class="warn">{html.escape(str(exc))}</p>']
            if review is not None:
                cards.append(_card(review, token))
            return _page(console, cards, status_code=409)
    return RedirectResponse(destination, status_code=303)
