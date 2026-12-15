# INTEGRITY-001 release candidate

The mechanism candidate intentionally ships the measured manifest with
`acceptance: null`. The separate acceptance candidate carries the Governor
ruling and the acceptance record. Until both are approved for release,
production remains on its existing deployment.

## Verification

The baseline binds the original 221,259 bytes through the newline ending
event 269, beginning with the measured genesis event. Event 91's recorded
parent is event 86 and its file-order predecessor is event 90. The manifest
pins all five event identities and hashes, plus the exact prefix fingerprint.
The measurement on 15 December 2026 found no subsequent events, no extra
failures, and no duplicate event IDs.

Run the same checker against the configured path on an authorised production
shell without writing a snapshot file or printing event bodies:

```sh
python -m foundry.integrity "$FOUNDRY_DATA_PATH"
```

Before deployment, run the candidate checker against a stable read of the
production log with its candidate manifest. `PENDING_ACCEPTANCE` exits 1.
The accepted candidate must report `BASELINED`. New events may follow the
boundary if the complete subsequent chain verifies. Any mismatch is a
stop-and-report condition. Compare the manifest anchors, boundary newline,
prefix fingerprint, event count and findings. No test writes in production.

Render service identity and the explicit
`FOUNDRY_REQUIRE_INTEGRITY_BASELINE=true` setting require the baseline.
Genesis and prefix checks validate identity after that requirement is
established. A new, empty, shortened or replacement log cannot fall back
to unbaselined verification on Render.

## Coordinated deployment

Obtain SAFE review and green CI on both candidates. CAPCOM must approve
release before either merge. Confirm Render automatic deploy is disabled for
the release window before merging the mechanism PR, or use the project's
verified skip-deploy workflow for that merge. Merge the acceptance-only
candidate after the mechanism and run CI on the final main commit. Deploy
only that final revision. On startup, confirm the production status reports
`BASELINED`, boundary 269, one accepted historical exception, and the
historical completeness limitation. Verify through authenticated web and MCP
reads. A rollback to pre-gate code would remove the write protection and
requires CAPCOM direction.

Future changes to the accepted boundary, prefix or exception list require
a separate recorded Governor ruling and SAFE review. The manifest and its
ruling are reviewed through the repository's existing merge controls. CI
checks the relationship between the acceptance record and the exact manifest.
A valid chain cannot prove completeness before the accepted boundary, prevent
a privileged rewrite of an unsigned suffix, or detect truncation of an
otherwise valid suffix after the accepted boundary.
