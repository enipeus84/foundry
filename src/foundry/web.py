"""
The web application — Mission Control's composition root. A deployment
shell over the substrate, not part of it: `foundry/__init__.py` does
not import this module, so the core keeps its zero-runtime-dependency
invariant. FastAPI is an optional extra:

    pip install -e ".[web]"
    uvicorn foundry.web:app --host 0.0.0.0 --port 8000

Endpoints:
    GET /health           JSON operational status (public, for Render)
    GET /                 Mission Control home (requires session)
    GET /metrics/{id}     KPI drill-down (requires session)
    GET /finance|/decisions|/missions|/settings   placeholders
    GET /login            "Continue with Google" page
    GET /auth/google      starts Supabase Google OAuth (PKCE)
    GET /auth/callback    completes OAuth, sets session, redirects to /
    GET|POST /logout      clears the session

**This module is the one place Finance meets Core** (RFC-003's rule:
Mission Control never imports a domain's calculation code — so the
composition root does the wiring instead, exactly as
examples/finance_demo.py does for the CLI). `_build_console()` reads
the event log named by FOUNDRY_DATA_PATH, folds the projections, and
registers the Finance provider with a fresh Metric Registry. Mission
Control receives the finished `Console` and composes; it cannot reach
Finance any other way.

Configuration:
    FOUNDRY_DATA_PATH    path to the events.jsonl to serve
                         (default: foundry_data/events.jsonl —
                         seed one with examples/seed_mission_control.py)
    FOUNDRY_DEMO_DATA    exactly the string "true" (lowercase, no
                         padding) to auto-seed FOUNDRY_DATA_PATH with
                         the synthetic Morgan household (RFC-003.3) if,
                         and only if, it is missing or zero-byte —
                         never touches a file with existing content.
                         Absent or any other value ("TRUE", "1", "yes",
                         ...) preserves current behaviour exactly: no
                         seeding, no file touched at startup. A
                         temporary demo-evaluation capability, not
                         real-data onboarding — see `foundry.demo_data`.
    + the auth variables documented in webauth.py
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from foundry import __version__
from foundry import webauth
from foundry.acquisition_web import router as acquisition_router
from foundry.canon import Canon
from foundry.core.acquisition import AssetRegistration, AssetRegistry
from foundry.core.entities import EntityProjection
from foundry.core.evidence import EvidenceIndex
from foundry.core.metrics import MetricRegistry
from foundry.core.mission_assessment import MissionAssessmentRegistry
from foundry.core.mission_targets import MissionTargetProjection
from foundry.core.subject_authority import CanonicalSubjectAuthority
from foundry.core.value_provenance import ExplanationDescriptor, ProvenanceResolver
from foundry.demo_data import ensure_demo_data
from foundry.eventlog import EventLog
from foundry.finance.entities import FinanceEntityProjection
from foundry.finance.runtime_bootstrap import bootstrap_finance_capture_targets
from foundry.integrity import IntegrityError, baseline_required
from foundry.finance.metrics import FinanceMetricProvider
from foundry.finance.mission_assessment import FinancialIndependenceAssessor
from foundry.finance.mission_targets import FinanceTargetMetricResolver
from foundry.finance.mortgage_assessment import MortgageFreedomAssessor
from foundry.finance.mortgage_evidence import MortgageEvidenceProjection
from foundry.finance.missions import register_finance_mission_definitions
from foundry.finance.pension_assessment import PensionIndependenceAssessor
from foundry.finance.pension_assessment import (
    POLICY_ID as PENSION_POLICY_ID,
    TARGET_METRIC as PENSION_TARGET_METRIC,
)
from foundry.finance.pension_evidence import PensionEvidenceProjection
from foundry.finance.pension_projection import PensionProviderProjectionProjection
from foundry.finance.pension_metrics import FinancePensionMetricProvider
from foundry.finance.pension_provenance import FinancePensionExplainer
from foundry.finance import vocab as finance_vocab
from foundry.finance.resilience_assessment import FinancialResilienceAssessor
from foundry.finance.resilience_evidence import (
    ResilienceEvidenceProjection,
)
from foundry.finance.resilience_metrics import (
    FinanceResilienceMetricProvider,
)
from foundry.mission_control import Console, router as mission_control_router, session_email
from foundry.mission_targets_web import router as mission_targets_router
from foundry.mission_assumptions_web import router as mission_assumptions_router
from foundry.mcp_remote import (
    McpCanonicalPath,
    oauth_authorization_server_metadata,
    remote_mcp_app,
)
from foundry.operations_web import router as operations_router

logger = logging.getLogger("foundry.web")

@asynccontextmanager
async def _lifespan(_app):
    async with remote_mcp_app.lifespan():
        yield


app = FastAPI(title="Foundry", version=__version__, docs_url=None, redoc_url=None, lifespan=_lifespan)


@app.exception_handler(IntegrityError)
async def integrity_refusal(request: Request, exc: IntegrityError):
    return JSONResponse(exc.as_dict(), status_code=503)


@app.get("/integrity")
def integrity_status(request: Request):
    if session_email(request) is None:
        return RedirectResponse("/login", status_code=303)
    log = EventLog(os.environ.get("FOUNDRY_DATA_PATH", DEFAULT_DATA_PATH))
    return JSONResponse(log.integrity_status().as_dict())

app.add_middleware(McpCanonicalPath)
app.mount("/static", StaticFiles(directory=Path(__file__).with_name("static")), name="static")
app.mount("/mcp", remote_mcp_app, name="mcp")


@app.get("/.well-known/oauth-protected-resource/mcp")
def mcp_protected_resource_metadata():
    """RFC 9728 discovery is above the mounted MCP ASGI application."""
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    if not base:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"resource": f"{base}/mcp", "authorization_servers": [f"{base}/mcp"],
                         "bearer_methods_supported": ["header"]})


@app.get("/.well-known/oauth-authorization-server/mcp")
def mcp_authorization_server_metadata():
    """RFC 8414 discovery for Foundry's path-based OAuth issuer."""
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    if not base:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(oauth_authorization_server_metadata(base),
                        headers={"Cache-Control": "public, max-age=3600"})

DEFAULT_DATA_PATH = "foundry_data/events.jsonl"


def _bind_pension_account_authority(
    assets: AssetRegistry,
    core: EntityProjection,
    finance: FinanceEntityProjection,
) -> None:
    """Add read-only composition bindings for canonically owned pensions.

    These are not AssetRegistry declarations: composition must not append a
    new Core event merely to serve a provenance read.  A binding is admitted
    only where an active pension account's Finance value-ownership link leads
    to active Core person(s) in exactly one active household.  Ambiguity and
    absent ownership deliberately leave the Subject unregistered, preserving
    CanonicalSubjectAuthority's refusal behaviour.
    """
    active_households = {
        party_id for party_id, party in core.parties.items()
        if party.party_type == "household" and party.status == "active"
    }
    person_households = {}
    for party_id, party in core.parties.items():
        memberships = set(party.memberships) & active_households
        if (party.party_type == "person" and party.status == "active"
                and len(memberships) == 1):
            person_households[party_id] = next(iter(memberships))
    for account in finance.accounts.values():
        if account.status != "active" or account.account_type != "pension":
            continue
        households = {
            person_households[link.target]
            for link in account.ownership
            if (link.relation in finance_vocab.VALUE_OWNERSHIP_RELATIONS
                and link.target in person_households)
        }
        if len(households) == 1:
            assets.registrations.setdefault(
                account.id,
                AssetRegistration(account.id, "finance", next(iter(households))),
            )


def _pension_provenance_assumption_set_id(core: EntityProjection) -> str | None:
    """Return the sole active Pension Independence mission's declared set."""
    assumption_sets = {
        mission.assumption_set_id
        for mission in core.missions.values()
        if (mission.status == "active"
            and mission.assessment_policy_id == PENSION_POLICY_ID
            and mission.target_metric == PENSION_TARGET_METRIC
            and mission.assumption_set_id)
    }
    return next(iter(assumption_sets)) if len(assumption_sets) == 1 else None


def _maybe_seed_demo_data() -> None:
    """RFC-003.3: an env-gated, idempotent startup hook — not an HTTP
    route, so nothing on the public surface can trigger seeding.
    Reads `FOUNDRY_DEMO_DATA`/`FOUNDRY_DATA_PATH` fresh on every call
    (rather than caching at import time) so tests can exercise it
    directly under `monkeypatch` without reloading this module.

    Deliberately does not catch what `ensure_demo_data` raises: a
    misconfigured or unwritable `FOUNDRY_DATA_PATH` should fail the
    process loudly at startup — fail closed — rather than come up
    silently without the demo data it was asked for.

    Runs at module import rather than in a FastAPI lifespan hook,
    deliberately: uvicorn imports this module once per worker process
    *before* serving anything, a lifespan hook would run once per
    worker anyway (no concurrency benefit), and `ensure_demo_data`'s
    own lock + atomic-rename discipline is what actually makes
    simultaneous multi-worker starts safe — not the choice of hook."""
    if os.environ.get("FOUNDRY_DEMO_DATA") != "true":
        # Exactly "true", nothing else: "TRUE", "1", "yes", "enabled",
        # or a padded value must never switch a deployment into demo
        # mode by accident. Anything but the literal opt-in preserves
        # pre-RFC-003.3 behaviour bit-for-bit (no file even created).
        return

    # Under plain `uvicorn foundry.web:app` (the Render start command),
    # only uvicorn's own loggers have handlers — an app logger's INFO
    # records reach a handler-less root and vanish (the last-resort
    # handler shows WARNING+ only). The seeded/skipped audit line must
    # be visible in deployment logs, so if nobody has configured
    # logging, give the demo-data logger one stderr handler of its
    # own. Never touches global logging config, and defers to any real
    # configuration the deployment already made.
    if baseline_required():
        logger.error("demo seeding refused because this deployment requires an integrity baseline")
        return
    demo_logger = logging.getLogger("foundry.demo_data")
    if not logging.getLogger().handlers and not demo_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        demo_logger.addHandler(handler)
        demo_logger.setLevel(logging.INFO)

    path = os.environ.get("FOUNDRY_DATA_PATH", DEFAULT_DATA_PATH)
    try:
        ensure_demo_data(path)  # logs "seeded" vs "skipped" itself
    except OSError:
        logger.critical("demo data: FOUNDRY_DEMO_DATA=true but %s could not be "
                         "read or created — refusing to start", path)
        raise


_maybe_seed_demo_data()


def _bootstrap_capture_targets() -> None:
    """Attempt startup bootstrap without making ordinary data an availability fault."""
    app.state.capture_target_bootstrap_diagnostic = None
    app.state.capture_target_bootstrap_result = None
    try:
        log = EventLog(os.environ.get("FOUNDRY_DATA_PATH", DEFAULT_DATA_PATH))
        report = log.integrity_status()
        app.state.integrity_status = report.as_dict()
        if not report.writes_permitted:
            raise IntegrityError(report)
        if report.status == "BASELINED":
            logger.warning("startup integrity: %s", report.message)
        households = [party for party in EntityProjection(log).parties.values()
                      if party.party_type == "household" and party.status == "active"]
        if len(households) != 1:
            return
        result = bootstrap_finance_capture_targets(log, households[0].id)
        app.state.capture_target_bootstrap_result = result
        if result.diagnostics:
            app.state.capture_target_bootstrap_diagnostic = result.diagnostics[0]
            logger.warning("capture target bootstrap diagnostics: count=%s", len(result.diagnostics))
    except IntegrityError as exc:
        app.state.integrity_status = exc.report.as_dict()
        app.state.capture_target_bootstrap_diagnostic = exc.as_dict()
        logger.error("capture target bootstrap refused: %s", exc)
    except Exception as exc:  # Canonical state must never be an availability dependency.
        diagnostic = {"household_id": "", "entity": "startup", "validation": "discovery",
                      "reason": exc.__class__.__name__}
        try:
            if not any(event["kind"] == "core.capture_target_bootstrap.diagnostic"
                       and event["payload"] == diagnostic for event in log.events()):
                log.append("core.capture_target_bootstrap.diagnostic", diagnostic,
                           actor="runtime_bootstrap")
        except IntegrityError as refusal:
            app.state.integrity_status = refusal.report.as_dict()
            app.state.capture_target_bootstrap_diagnostic = refusal.as_dict()
            logger.error("capture target bootstrap diagnostic write refused: %s", refusal)
        except Exception:
            pass  # Logging the failure remains best-effort; availability wins.
        logger.warning("capture target bootstrap discovery failed: %s", exc.__class__.__name__)


_bootstrap_capture_targets()


def _build_console() -> Console:
    """Fresh projections over the configured log, with the Finance
    provider registered — rebuilt per request so the page always
    reflects the log as it is now. Replay of these logs is milliseconds;
    incremental maintenance is an optimisation for a later RFC."""
    log = EventLog(os.environ.get("FOUNDRY_DATA_PATH", DEFAULT_DATA_PATH))
    core_entities = EntityProjection(log)
    finance_entities = FinanceEntityProjection(log)
    resilience_evidence = ResilienceEvidenceProjection(log)
    pension_evidence = PensionEvidenceProjection(log)
    pension_projections = PensionProviderProjectionProjection(log)
    registry = MetricRegistry()
    registry.register(FinanceMetricProvider(finance_entities, core_entities))
    registry.register(FinanceResilienceMetricProvider(
        finance_entities, core_entities, resilience_evidence))
    registry.register(FinancePensionMetricProvider(
        finance_entities, core_entities, pension_evidence))
    assets = AssetRegistry(
        log, entity_exists=lambda subject_id: subject_id in finance_entities.accounts)
    _bind_pension_account_authority(assets, core_entities, finance_entities)
    authority = CanonicalSubjectAuthority.from_canonical_state(
        asset_registrations=assets.registrations, parties=core_entities.parties)
    provenance = ProvenanceResolver((
        ExplanationDescriptor("finance.pension_wealth", "GBP", tolerance=1e-6),
    ), authority=authority)
    provenance.register(FinancePensionExplainer(
        log,
        assumption_set_id=_pension_provenance_assumption_set_id(core_entities),
        allow_implicit_assumption_set=False,
    ))
    assessments = MissionAssessmentRegistry()
    register_finance_mission_definitions(assessments)
    mission_targets = MissionTargetProjection(
        log, core_entities, assessments, FinanceTargetMetricResolver())
    assessments.register(FinancialResilienceAssessor(
        registry, finance_entities, core_entities, resilience_evidence,
        mission_targets))
    assessments.register(FinancialIndependenceAssessor(
        finance_entities, core_entities, registry))
    assessments.register(PensionIndependenceAssessor(
        registry, finance_entities, core_entities, pension_evidence,
        provider_projections=pension_projections))
    assessments.register(MortgageFreedomAssessor(
        finance_entities, core_entities, registry,
        MortgageEvidenceProjection(log), mission_targets))
    return Console(log=log, registry=registry, entities=core_entities,
                   assessments=assessments,
                   evidence=EvidenceIndex(log), canon=Canon(log),
                   provenance=provenance, mission_targets=mission_targets)


app.state.console_factory = _build_console
app.include_router(mission_control_router)
app.include_router(mission_targets_router)
app.include_router(mission_assumptions_router)
app.include_router(acquisition_router)
app.include_router(operations_router)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Public-internet hardening for a zero-JS, inline-styled surface:
    the CSP permits exactly what the pages use and nothing else.
    /health stays cacheable for the platform's health checker; every
    authenticated page is no-store."""
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
        "script-src 'self'; "
        "base-uri 'none'; form-action 'self'")
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.url.path != "/health":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "foundry", "version": __version__}


# --- authentication ----------------------------------------------------------

_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Foundry — sign in</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #0b0e12; color: #e6edf3; max-width: 24rem; margin: 6rem auto;
         padding: 0 1.5rem; text-align: center; }}
  .mark {{ font-size: 1.6rem; }}
  h1 {{ font-size: .8rem; letter-spacing: .24em; color: #7d8894; font-weight: 600;
        margin-top: .8rem; }}
  a.button {{ display: inline-block; margin-top: 2rem; padding: 0.7rem 1.4rem;
              border: 1px solid #2b3440; border-radius: 6px; text-decoration: none;
              color: #e6edf3; background: #10141a; }}
  a.button:hover {{ border-color: #4d5661; }}
  p.note {{ color: #4d5661; font-size: 0.85rem; margin-top: 2rem; }}
</style></head>
<body>
<div class="mark">◈</div>
<h1>FOUNDRY · MISSION CONTROL</h1>
<a class="button" href="{auth_url}">Continue with Google</a>
<p class="note">{note}</p>
</body></html>
"""


def _cookie(resp: Response, name: str, value: str, max_age: int,
            secure: bool) -> None:
    resp.set_cookie(name, value, max_age=max_age, httponly=True,
                    samesite="lax", secure=secure, path="/")


@app.get("/login", response_class=HTMLResponse)
def login(request: Request):
    cfg = webauth.load_config()
    return_to = request.query_params.get("return_to")
    if return_to is not None and webauth.local_return_path(return_to) is None:
        return HTMLResponse("Invalid return path.", status_code=400)
    note = ("Access restricted to the authorised account."
            if cfg.configured else
            "Authentication is not configured on this deployment.")
    auth_url = "/auth/google"
    if return_to:
        auth_url += "?" + urlencode({"return_to": return_to})
    return HTMLResponse(_LOGIN_PAGE.format(note=note, auth_url=escape(auth_url, quote=True)))


@app.get("/auth/google")
def auth_google(request: Request):
    cfg = webauth.load_config()
    if not cfg.configured:
        return RedirectResponse("/login", status_code=303)
    return_to = request.query_params.get("return_to")
    if return_to is not None and webauth.local_return_path(return_to) is None:
        return HTMLResponse("Invalid return path.", status_code=400)
    verifier, challenge = webauth.pkce_pair()
    resp = RedirectResponse(webauth.authorize_url(cfg, challenge),
                            status_code=303)
    # Verifier travels signed so it can't be tampered with in transit.
    payload = {"v": verifier, "exp": int(time.time()) + webauth.VERIFIER_TTL}
    if return_to:
        payload["return_to"] = return_to
    _cookie(resp, webauth.VERIFIER_COOKIE,
            webauth.sign(webauth.TYP_PKCE, payload, cfg.session_secret),
            webauth.VERIFIER_TTL, cfg.secure_cookies)
    return resp


@app.get("/auth/callback")
def auth_callback(request: Request, code: str | None = None):
    cfg = webauth.load_config()
    if not cfg.configured or code is None:
        return RedirectResponse("/login", status_code=303)
    packed = webauth.verify(
        webauth.TYP_PKCE, request.cookies.get(webauth.VERIFIER_COOKIE, ""),
        cfg.session_secret)
    if not packed or not isinstance(packed.get("v"), str):
        return RedirectResponse("/login", status_code=303)
    email = webauth.exchange_code(cfg, code, packed["v"])
    resp: Response
    if email is None or email != cfg.allowed_email:
        # Authenticated with Google, but not the permitted account.
        resp = HTMLResponse(_LOGIN_PAGE.format(
            note="This Google account is not authorised for this Foundry.", auth_url="/auth/google"),
            status_code=403)
    else:
        return_to = webauth.local_return_path(packed.get("return_to")) or "/"
        resp = RedirectResponse(return_to, status_code=303)
        _cookie(resp, webauth.SESSION_COOKIE,
                webauth.session_token(email, cfg),
                webauth.SESSION_TTL, cfg.secure_cookies)
    resp.delete_cookie(webauth.VERIFIER_COOKIE, path="/")
    return resp


@app.get("/logout")
@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(webauth.SESSION_COOKIE, path="/")
    return resp
