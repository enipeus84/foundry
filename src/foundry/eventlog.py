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
from os import SEEK_END, getpid
from pathlib import Path
from threading import local
from typing import Iterator

log = logging.getLogger("foundry.eventlog")

GENESIS_HASH = "0" * 64
_exclusive_paths = local()


def _canonical(obj: dict) -> str:
    """Deterministic JSON serialisation, so hashes are stable."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class EventLog:
    """Append-only log. The only write operation is `append`."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()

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
        with path.with_name(path.name + ".lock").open("a") as sidecar:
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
        with self.exclusive(), self.path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                prev = self._scan_last_hash_locked(f)
                event = {
                    "id": str(uuid.uuid4()),
                    "ts": time.time(),
                    "kind": kind,
                    "actor": actor,
                    "payload": payload,
                    "prev_hash": prev,
                }
                event["hash"] = hashlib.sha256(
                    (_canonical({k: v for k, v in event.items() if k != "hash"})).encode()
                ).hexdigest()
                f.seek(0, SEEK_END)
                f.write(_canonical(event) + "\n")
                f.flush()
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        log.debug("appended %s event %s", kind, event["id"])
        return event

    # ------------------------------------------------------------------- read

    def events(self) -> Iterator[dict]:
        with self.path.open(encoding="utf-8") as f:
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

    # ---------------------------------------------------------------- private

    def _scan_last_hash_locked(self, handle) -> str:
        handle.seek(0)
        last = GENESIS_HASH
        for line in handle:
            line = line.strip()
            if line:
                last = json.loads(line)["hash"]
        return last
