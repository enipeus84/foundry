"""
Event Log — the ground truth layer.

An append-only JSONL file. Every fact the system will ever know enters
here first and is never modified afterwards.

Design decisions:
- JSONL, not a database. One event per line. Human-readable, greppable,
  diffable, trivially durable, trivially replaceable.
- Hash chaining. Each event records the SHA-256 of the previous event,
  so tampering (or accidental editing) is detectable. This is the
  cheapest possible integrity guarantee — not cryptographic security,
  just an honesty check.
- Events carry a `kind`. Crucially, *claim mutations are also events*
  (kind = "claim.derived", "claim.updated", "claim.superseded", ...).
  The Canon is therefore a pure projection of this log and can be
  deleted and rebuilt at any time. Nothing outside this file is
  load-bearing.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from os import SEEK_END, getpid
from pathlib import Path
from threading import local
from typing import Iterator

from . import integrity
from .integrity import GENESIS_HASH, IntegrityError, canonical_json as _canonical

log = logging.getLogger("foundry.eventlog")

_exclusive_paths = local()


def governed_write(command):
    """Guard a composed command on a service that owns an EventLog."""
    @wraps(command)
    def run(self, *args, **kwargs):
        with self.log.writing():
            return command(self, *args, **kwargs)
    return run


class EventLog:
    """Append-only log. The only write operation is `append`."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not integrity.baseline_required():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch()

    def _inspect(self, raw: bytes | None) -> integrity.IntegrityStatus:
        return integrity.inspect_snapshot(
            raw, required=integrity.baseline_required(), baseline_path=integrity.BASELINE_PATH)

    def integrity_status(self) -> integrity.IntegrityStatus:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raw = None
        except OSError:
            return integrity.IntegrityStatus("FAILED", 0, (integrity.Finding("unreadable_log"),))
        return self._inspect(raw)

    def require_writable(self) -> None:
        report = self.integrity_status()
        if not report.writes_permitted:
            raise IntegrityError(report)

    @contextmanager
    def writing(self) -> Iterator[None]:
        """Reject a governed operation before it starts applying effects."""
        with self.exclusive():
            self.require_writable()
            yield

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Serialise writes across threads and processes for this log."""
        path = self.path.resolve()
        key = (getpid(), path)
        held = getattr(_exclusive_paths, "held", None)
        if held is None:
            held = _exclusive_paths.held = set()
        if key in held:
            yield
            return
        try:
            sidecar = path.with_name(path.name + ".lock").open("a")
        except OSError:
            self.require_writable()
            raise
        with sidecar:
            fcntl.flock(sidecar.fileno(), fcntl.LOCK_EX)
            held.add(key)
            try:
                yield
            finally:
                held.remove(key)
                fcntl.flock(sidecar.fileno(), fcntl.LOCK_UN)

    # ------------------------------------------------------------------ write

    def append(self, kind: str, payload: dict, actor: str = "user") -> dict:
        """
        Append one event. Returns the stored event (with id, hash, prev_hash).

        `actor` records *who or what* produced the event — a human, or a
        named model. This matters: when a model derives a claim, the model's
        identity is part of the provenance, not an invisible substrate.
        """
        with self.exclusive():
            try:
                handle = self.path.open("r+b")
            except FileNotFoundError:
                self.require_writable()
                handle = self.path.open("x+b")
            except OSError:
                self.require_writable()
                raise
            with handle as f:
                event = self._append_locked(f, kind, payload, actor)
        log.debug("appended %s event %s", kind, event["id"])
        return event

    def _append_locked(self, f, kind, payload, actor) -> dict:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            report = self._inspect(f.read())
            if not report.writes_permitted:
                raise IntegrityError(report)
            event = {
                "id": str(uuid.uuid4()),
                "ts": time.time(),
                "kind": kind,
                "actor": actor,
                "payload": payload,
                "prev_hash": report.tail_hash,
            }
            if event["id"] in report.event_ids:
                raise IntegrityError(integrity.IntegrityStatus(
                    "FAILED", report.event_count, (integrity.Finding("duplicate_event_id"),)))
            event["hash"] = hashlib.sha256(_canonical(event).encode()).hexdigest()
            f.seek(0, SEEK_END)
            f.write((_canonical(event) + "\n").encode())
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return event

    # ------------------------------------------------------------------- read

    def events(self) -> Iterator[dict]:
        try:
            handle = self.path.open(encoding="utf-8")
        except FileNotFoundError:
            if integrity.baseline_required():
                return
            raise
        with handle as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def get(self, event_id: str) -> dict | None:
        for e in self.events():
            if e["id"] == event_id:
                return e
        return None

    def verify(self) -> bool:
        """
        Recompute the hash chain. False means the log has been altered.

        Known limitation (documented, deliberate): the chain detects
        edits and insertions but NOT truncation of trailing events —
        a shortened log is still internally consistent. Detecting
        truncation requires anchoring the head hash somewhere external
        (see docs/roadmap.md, "Integrity anchoring").
        """
        prev = GENESIS_HASH
        for e in self.events():
            if e["prev_hash"] != prev:
                return False
            body = {k: v for k, v in e.items() if k != "hash"}
            if hashlib.sha256(_canonical(body).encode()).hexdigest() != e["hash"]:
                return False
            prev = e["hash"]
        return True
