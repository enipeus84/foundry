"""Classify a byte snapshot of the event log without changing its history."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys


GENESIS_HASH = "0" * 64
BASELINE_PATH = Path(__file__).with_name("integrity_baseline.json")


def canonical_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def baseline_required() -> bool:
    # Deployment identity comes from infrastructure, never from the log.
    return (bool(os.environ.get("RENDER_SERVICE_ID"))
            or os.environ.get("RENDER") == "true"
            or os.environ.get("FOUNDRY_REQUIRE_INTEGRITY_BASELINE") == "true")


@dataclass(frozen=True)
class Finding:
    code: str
    line: int | None = None


@dataclass(frozen=True)
class IntegrityStatus:
    status: str
    event_count: int
    findings: tuple[Finding, ...] = ()
    baseline_boundary: int | None = None
    historical_exceptions: int = 0
    tail_hash: str = GENESIS_HASH
    event_ids: frozenset[str] = frozenset()

    @property
    def writes_permitted(self) -> bool:
        return self.status in {"INTACT", "BASELINED"}

    @property
    def message(self) -> str:
        if self.status == "BASELINED":
            return (
                f"BASELINED · Chain verified from boundary {self.baseline_boundary} · "
                f"Accepted historical exceptions: {self.historical_exceptions} · "
                "Historical completeness unestablished · Governed writes permitted"
            )
        if self.status == "PENDING_ACCEPTANCE":
            return "PENDING_ACCEPTANCE · Governor acceptance pending · Writes refused"
        if self.status == "FAILED":
            codes = ", ".join(dict.fromkeys(item.code for item in self.findings))
            return f"FAILED · {codes} · Writes refused"
        return f"INTACT · {self.event_count} events · Chain verified · Writes permitted"

    def as_dict(self) -> dict:
        return {
            "status": self.status, "event_count": self.event_count,
            "findings": [asdict(item) for item in self.findings],
            "baseline_boundary": self.baseline_boundary,
            "historical_exceptions": self.historical_exceptions,
            "historical_completeness": "unestablished",
            "writes_permitted": self.writes_permitted,
            "message": self.message,
        }


class IntegrityError(RuntimeError):
    def __init__(self, report: IntegrityStatus):
        self.report = report
        super().__init__(report.message)

    def as_dict(self) -> dict:
        return {"code": "integrity_write_refused", **self.report.as_dict(),
                "action": "Inspect integrity status and refer the findings to CAPCOM."}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def baseline_fingerprint(manifest: dict) -> str:
    return sha256(canonical_json({
        k: v for k, v in manifest.items() if k != "acceptance"
    }).encode()).hexdigest()


def _valid_baseline(manifest) -> bool:
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema", "prefix_bytes", "prefix_sha256", "boundary", "anchors",
        "exceptions", "acceptance",
    }:
        return False
    size, boundary = manifest["prefix_bytes"], manifest["boundary"]
    if (type(manifest["schema"]) is not int or manifest["schema"] != 1
            or any(type(n) is not int or n <= 0 for n in (size, boundary))
            or not _hash(manifest["prefix_sha256"])):
        return False
    anchors = manifest["anchors"]
    if not isinstance(anchors, dict) or not {"1", str(boundary)} <= anchors.keys():
        return False
    for number, anchor in anchors.items():
        if (not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", number)
                or int(number) > boundary
                or not isinstance(anchor, dict) or set(anchor) != {"id", "hash"}
                or not isinstance(anchor["id"], str) or not anchor["id"]
                or not _hash(anchor["hash"])):
            return False
    exceptions = manifest["exceptions"]
    if not isinstance(exceptions, list):
        return False
    seen = set()
    for exc in exceptions:
        if (not isinstance(exc, dict)
                or set(exc) != {"event", "actual_parent", "expected_parent"}
                or any(type(n) is not int for n in exc.values())):
            return False
        event = exc["event"]
        if (event in seen or not 1 <= exc["actual_parent"] < event <= boundary
                or exc["expected_parent"] != event - 1
                or exc["actual_parent"] == exc["expected_parent"]
                or any(str(n) not in anchors for n in exc.values())):
            return False
        seen.add(event)
    acceptance = manifest["acceptance"]
    return acceptance is None or (
        isinstance(acceptance, dict)
        and set(acceptance) == {"ruling", "baseline_fingerprint", "historical_completeness"}
        and isinstance(acceptance["ruling"], str)
        and re.fullmatch(r"INTEGRITY-[0-9]{3}", acceptance["ruling"]) is not None
        and acceptance["baseline_fingerprint"] == baseline_fingerprint(manifest)
        and acceptance["historical_completeness"] == "unestablished"
    )


def load_baseline(path: Path) -> tuple[dict | None, str | None]:
    try:
        manifest = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
        if _valid_baseline(manifest):
            return manifest, None
    except FileNotFoundError:
        return None, "missing_baseline"
    except (ValueError, OSError, RecursionError):
        pass
    return None, "malformed_baseline"


def inspect_snapshot(raw: bytes | None, *, required: bool, baseline_path: Path) -> IntegrityStatus:
    """Check record bytes and return only diagnostic metadata."""
    findings = []
    baseline = None
    if required:
        baseline, error = load_baseline(baseline_path)
        if error:
            findings.append(Finding(error))
    if raw is None and required:
        findings.append(Finding("missing_log"))
    raw = raw or b""
    if not raw.strip() and required:
        findings.append(Finding("empty_log"))
    if raw and not raw.endswith(b"\n"):
        findings.append(Finding("unterminated_record"))

    records = []
    predecessor_failures = {}
    seen = set()
    prev = GENESIS_HASH
    for line, encoded in enumerate(raw.split(b"\n"), 1):
        if not encoded.strip():
            continue
        try:
            event = json.loads(encoded.decode("utf-8"), object_pairs_hook=unique_object)
            if (not isinstance(event, dict) or not isinstance(event.get("id"), str)
                    or not event["id"] or not _hash(event.get("hash"))
                    or not _hash(event.get("prev_hash"))):
                raise ValueError("invalid event fields")
            event_hash = sha256(canonical_json({
                k: v for k, v in event.items() if k != "hash"
            }).encode()).hexdigest()
        except (ValueError, RecursionError):
            findings.append(Finding("parse_failure", line))
            continue
        if event_hash != event["hash"]:
            findings.append(Finding("digest_mismatch", line))
        if event["id"] in seen:
            findings.append(Finding("duplicate_event_id", line))
        seen.add(event["id"])
        records.append({"id": event["id"], "hash": event["hash"]})
        if event["prev_hash"] != prev:
            predecessor_failures[len(records)] = (line, event["prev_hash"], prev)
        prev = event["hash"]

    declared = {}
    boundary = None
    if baseline:
        size, boundary = baseline["prefix_bytes"], baseline["boundary"]
        prefix = raw[:size]
        if len(raw) < size:
            findings.append(Finding("baseline_truncated"))
        elif (not prefix.endswith(b"\n") or sha256(prefix).hexdigest() != baseline["prefix_sha256"]
              or sum(bool(line.strip()) for line in prefix.split(b"\n")) != boundary):
            findings.append(Finding("baseline_prefix_mismatch"))
        for number, expected in baseline["anchors"].items():
            ordinal = int(number)
            if ordinal <= len(records) and records[ordinal - 1] != expected:
                findings.append(Finding(
                    "genesis_identity_mismatch" if ordinal == 1 else "baseline_anchor_mismatch"))
        for exc in baseline["exceptions"]:
            declared[exc["event"]] = tuple(
                baseline["anchors"][str(exc[key])]["hash"]
                for key in ("actual_parent", "expected_parent")
            )
    for number, (line, actual, expected) in predecessor_failures.items():
        if declared.get(number) != (actual, expected):
            findings.append(Finding("predecessor_mismatch", line))
    for number, parents in declared.items():
        if predecessor_failures.get(number, (None, None, None))[1:] != parents:
            findings.append(Finding("baseline_exception_mismatch"))
    if findings:
        status = "FAILED"
    elif baseline is None:
        status = "INTACT"
    else:
        status = "BASELINED" if baseline["acceptance"] else "PENDING_ACCEPTANCE"
    return IntegrityStatus(status, len(records), tuple(findings), boundary, len(declared),
                           prev, frozenset(seen))


def measure_snapshot(raw: bytes, prefix_bytes: int, anchor_ordinals: set[int]) -> dict:
    """Collect metadata for an independently reviewed boundary without accepting it."""
    from io import BytesIO

    prefix = raw[:prefix_bytes]
    details = {"snapshot_sha256": sha256(raw).hexdigest(),
               "snapshot_bytes": len(raw), "prefix_sha256": sha256(prefix).hexdigest(),
               "prefix_bytes": len(prefix), "boundary_newline": prefix.endswith(b"\n"),
               "prefix_events": sum(bool(line.strip()) for line in BytesIO(prefix))}
    anchors = {}
    ordinal = 0
    for line in BytesIO(raw):
        if not line.strip():
            continue
        ordinal += 1
        if ordinal in anchor_ordinals:
            try:
                event = json.loads(line)
                anchors[str(ordinal)] = {
                    "id": event["id"] if re.fullmatch(
                        r"[a-f0-9-]{36}", event["id"]) else None,
                    **{key: event[key] if _hash(event[key]) else None
                       for key in ("hash", "prev_hash")},
                }
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
    return {**details, "anchors": anchors}


def read_stable_snapshot(path: Path) -> bytes:
    def stamp(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    with path.open("rb") as handle:
        before = stamp(os.fstat(handle.fileno()))
        raw = handle.read()
        handle.seek(0)
        repeated = handle.read()
        after = stamp(os.fstat(handle.fileno()))
    if raw != repeated or before != after or after != stamp(path.stat()) or len(raw) != before[2]:
        raise OSError("log changed during measurement")
    return raw


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    args = parser.parse_args()
    try:
        raw = read_stable_snapshot(args.log)
    except FileNotFoundError:
        raw = None
    except OSError:
        print(json.dumps({"status": "FAILED", "findings": [{"code": "unstable_or_unreadable_log"}]}))
        return 1
    status = inspect_snapshot(raw, required=True, baseline_path=args.baseline)
    baseline, _ = load_baseline(args.baseline)
    report = status.as_dict()
    if baseline and raw is not None:
        report["measurement"] = measure_snapshot(
            raw, baseline["prefix_bytes"], {int(n) for n in baseline["anchors"]})
    print(json.dumps(report, indent=2))
    return 0 if status.writes_permitted else 1


if __name__ == "__main__":
    sys.exit(_main())
