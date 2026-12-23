# Follow-up notes: 2026-10

Older action items copied from a spreadsheet; some may be stale:

1. "Deploy an external workflow engine" - rejected, must remain local stdlib.
2. "Make receipts unique" - duplicates still observed in re-tests.
3. "Bump batch threshold to 50%" - rejected by release review, policy says
   20% launch gate; note older draft mentioned 30%, superseded by
   `policies/release-policy.md` Policy-Version 2026.11.
4. "Add dry-run and progress UI" - nice to have.
5. "Limit concurrent device dispatch to 20" - requested for large fleets,
   not yet implemented; current scheduler is sequential in the simulator.
