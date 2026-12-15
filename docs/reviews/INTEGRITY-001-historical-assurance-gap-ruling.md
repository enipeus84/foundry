# INTEGRITY-001 historical assurance gap ruling

Governor authority as recorded in CAPCOM's implementation brief:

> As Governor of Project Foundry, I explicitly approve all four decisions in INTEGRITY-001, subject to CAPCOM’s mandatory production fail-closed correction. Prepare the implementation burn.

The four decisions accept the historical completeness assurance gap through
the baseline boundary, authorise fail-closed write protection including while
acceptance is pending, authorise repeatable read-only measurement, and record
acceptance in Git. The ruling authorises implementation. Production release
requires a separate CAPCOM approval after verification and SAFE review.

Reviewed prefix SHA-256: `104b009cadfc857775ed06fd2351f461e2653b201d22da826a170cd1bc678a10`

Baseline manifest fingerprint: `7fc31413f154c615c2a3b65d3e4513bacb404407feb6a32a4a6949549eb6ca85`

The read-only production measurement on 15 December 2026 at commit
`3a3b9b027095769cf345c198e472547732e115f1` confirmed 221,259 bytes,
the newline ending event 269, and the genesis and boundary anchors in
the [manifest](../../src/foundry/integrity_baseline.json). All stored body
digests validated, with zero duplicate event IDs and one predecessor failure.
The accepted exception is event 91 claiming event 86 instead of its
file-order predecessor, event 90.

[Burn 24](https://github.com/enipeus84/foundry/pull/71) records the earlier
Burn 23 diagnosis and corrected stale-writer parent selection. Boundary
reconciliation checked the valuation evidence, proposal drafts, confirmation
records, and the adjacent resource proposal, authority, ownership,
registration and execution receipt. It identified no specific economic
discrepancy in those workflows. There is no independently established
historical completeness guarantee. The Governor accepts that gap.

The baseline preserves file-order replay, original evidence bytes and all
event references. It accepts precisely the recorded link exception and
requires strict checks on subsequent history. It cannot detect all
post-boundary tail truncation or privileged rewrites of an unsigned suffix.
Future changes to the accepted baseline require a separate Governor ruling
and SAFE review. Follow the [coordinated release plan](INTEGRITY-001-release-candidate.md).
