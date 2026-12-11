# Human–agent workflow

The coordinator scopes work, owns task lifecycle and assigns isolated worktrees.
Workers implement and run tests. The coordinator independently reviews the full
candidate, verifies acceptance criteria and prepares a staging-targeted PR.
Humans own final architecture/code review, local Kubernetes/integration validation,
approval and merge. Agent tests do not replace the human gate.

Record actual commands/results and remaining unknowns in HANDOFF.md. Do not
create duplicate tasks, mutate lifecycle, publish, merge or deploy without explicit
authorization. Keep this handoff public-safe and avoid private operational history.
