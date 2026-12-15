from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path

import pytest

from foundry import integrity
from foundry.core.entities import EntityProjection, declare_party
from foundry.eventlog import EventLog
from foundry.integrity import IntegrityError, baseline_fingerprint, canonical_json


def encode(event):
    return (canonical_json(event) + "\n").encode()


def seal(event):
    event = {key: value for key, value in event.items() if key != "hash"}
    return {**event, "hash": sha256(canonical_json(event).encode()).hexdigest()}


@pytest.fixture
def fork(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "events.jsonl")
    for _ in range(270):
        declare_party(log, "person")
    events = list(log.events())
    events[90]["prev_hash"] = events[85]["hash"]
    for i in range(90, len(events)):
        if i > 90:
            events[i]["prev_hash"] = events[i - 1]["hash"]
        events[i] = seal(events[i])
    records = [encode(e) for e in events]
    prefix = b"".join(records[:269])
    baseline = {
        "schema": 1, "prefix_bytes": len(prefix), "prefix_sha256": sha256(prefix).hexdigest(),
        "boundary": 269, "anchors": {str(n): {key: events[n - 1][key] for key in ("id", "hash")}
                                    for n in (1, 86, 90, 91, 269)},
        "exceptions": [{"event": 91, "actual_parent": 86, "expected_parent": 90}],
        "acceptance": None,
    }
    baseline["acceptance"] = {
        "ruling": "INTEGRITY-001", "baseline_fingerprint": baseline_fingerprint(baseline),
        "historical_completeness": "unestablished",
    }
    manifest = tmp_path / "baseline.json"
    manifest.write_text(json.dumps(baseline))
    log.path.write_bytes(prefix)
    monkeypatch.setattr(integrity, "BASELINE_PATH", manifest)
    monkeypatch.setenv("FOUNDRY_REQUIRE_INTEGRITY_BASELINE", "true")
    return log, events, records, baseline, manifest


@pytest.mark.parametrize("case,code", [
    ("missing_baseline", "missing_baseline"),
    ("malformed_baseline", "malformed_baseline"),
    ("missing_log", "missing_log"),
    ("empty_log", "empty_log"),
    ("different_genesis", "genesis_identity_mismatch"),
    ("valid_replacement", "genesis_identity_mismatch"),
    ("truncated_86", "baseline_truncated"),
    ("truncated_268", "baseline_truncated"),
    ("historical_bytes", "baseline_prefix_mismatch"),
    ("exception", "baseline_exception_mismatch"),
    ("new_predecessor", "predecessor_mismatch"),
    ("new_digest", "digest_mismatch"),
    ("duplicate_id", "duplicate_event_id"),
    ("parse", "parse_failure"),
    ("pending", None),
])
def test_required_baseline_refuses_each_failure(fork, case, code):
    log, events, records, manifest, path = fork
    if case == "missing_baseline":
        path.unlink()
    elif case == "malformed_baseline":
        path.write_text('{"schema": 1, "schema": 2}')
    elif case == "missing_log":
        log.path.unlink()
    elif case == "empty_log":
        log.path.write_bytes(b"")
    elif case == "different_genesis":
        events[0] = seal({**events[0], "id": "different"})
        log.path.write_bytes(encode(events[0]) + b"".join(records[1:269]))
    elif case == "valid_replacement":
        log.path.write_bytes(encode(seal({**events[0], "id": "other ledger"})))
        assert log.verify()
    elif case.startswith("truncated_"):
        log.path.write_bytes(b"".join(records[:int(case.split("_")[-1])]))
    elif case == "historical_bytes":
        log.path.write_bytes(log.path.read_bytes().replace(b'{"actor":', b'{ "actor":', 1))
    elif case in {"exception", "pending"}:
        manifest["acceptance"] = None
        if case == "exception":
            manifest["exceptions"][0]["actual_parent"] = 1
        path.write_text(json.dumps(manifest))
    else:
        tail = events[-1]
        if case == "new_predecessor":
            tail = seal({**tail, "prev_hash": events[0]["hash"]})
        elif case == "new_digest":
            tail = {**tail, "actor": "different"}
        elif case == "duplicate_id":
            tail = seal({**tail, "id": events[0]["id"]})
        log.path.write_bytes(log.path.read_bytes() + (b"{bad}\n" if case == "parse" else encode(tail)))

    before = log.path.read_bytes() if log.path.exists() else None
    with pytest.raises(IntegrityError) as blocked:
        EventLog(log.path).append("test", {})
    report = blocked.value.report
    assert report.status == ("FAILED" if code else "PENDING_ACCEPTANCE")
    if code:
        assert code in {finding.code for finding in report.findings}
    assert report == log.integrity_status()
    assert before == (log.path.read_bytes() if log.path.exists() else None)


def test_baselined_append_preserves_replay_and_provenance(fork):
    log, _, _, _, _ = fork
    before = log.path.read_bytes()
    parties = EntityProjection(log).parties
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: log.append("test", {}), range(8)))
    assert log.path.read_bytes().startswith(before)
    assert EntityProjection(log).parties == parties
    assert not log.verify()
    report = log.integrity_status()
    assert report.status == "BASELINED"
    assert report.event_count == 277
    assert "Historical completeness unestablished" in report.message


def test_render_identity_requires_baseline_even_without_flag(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "events.jsonl")
    declare_party(log, "person")
    assert log.integrity_status().status == "INTACT"
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("FOUNDRY_REQUIRE_INTEGRITY_BASELINE", "false")
    assert log.integrity_status().status == "FAILED"
    with pytest.raises(IntegrityError):
        log.append("test", {})


def test_acceptance_binds_governor_ruling_to_exact_manifest():
    manifest, error = integrity.load_baseline(integrity.BASELINE_PATH)
    assert error is None
    acceptance = manifest["acceptance"]
    if acceptance is None:
        return  # Mechanism PR deliberately keeps production pending.
    path = Path(__file__).resolve().parents[1] / "docs/reviews/INTEGRITY-001-historical-assurance-gap-ruling.md"
    record = path.read_text()
    assert acceptance["ruling"] == "INTEGRITY-001"
    assert f"Baseline manifest fingerprint: `{baseline_fingerprint(manifest)}`" in record
    assert f"Reviewed prefix SHA-256: `{manifest['prefix_sha256']}`" in record
    assert "As Governor of Project Foundry, I explicitly approve all four decisions in INTEGRITY-001, subject to CAPCOM’s mandatory production fail-closed correction. Prepare the implementation burn." in record
