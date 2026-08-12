# Deviations log

Orchestrator-collated. Subagents write one file each into `plan/deviations/`;
only the orchestrator edits this file, folding those files in and setting each
one's `status` to `accepted` or `rejected`.

**The plan plus the accepted deviations is the current truth.**
`manifest.json` alone is stale the moment anything below is accepted. Every task
reads this file before it starts — see `plan/PROTOCOL.md` §6.

| id | task | kind | severity | status | summary |
|---|---|---|---|---|---|

_No deviations recorded yet._
