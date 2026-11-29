# Handoff contract — {{DISPLAY_NAME}} (`{{PROJECT_ID}}`)

Repository: `{{REPO_PATH}}`

This file is Jarvis's per-project handoff contract. It is generated from
`templates/HANDOFF_CONTRACT.md` when the project is registered and is filled in by the owner.
Anything not filled in from an authoritative source stays **BLOCKED_PENDING_HUMAN**: Jarvis never
invents task scope, acceptance criteria, pricing, architecture or security decisions.

## 1. Canonical sources
- Build plan / roadmap: BLOCKED_PENDING_HUMAN (path inside the repository)
- Architecture / decisions (ADR index): BLOCKED_PENDING_HUMAN
- Issue log: BLOCKED_PENDING_HUMAN

## 2. Authorized work
- Tasks authorized for Jarvis: none. Each task needs its own contract and approval.
- Last accepted commit: BLOCKED_PENDING_HUMAN

## 3. Protected files
Files the Writer may never change (also listed in `config.json` → `protected_files`).

## 4. Required tests
Exact commands Jarvis runs itself for every task (they go into each task contract's
`required_test_commands`).

## 5. Repository instruction files
`CLAUDE.md`, `AGENTS.md`, `CLAUDE.local.md` and `.claude/**` are reviewed by the owner at
registration (`jarvis.py project-instructions {{PROJECT_ID}}` after any change). The Writer never
loads them itself; owner-approved, unchanged, clean guidance files are passed to it as guidance that
is subordinate to the task contract. They can never widen scope, permissions or approvals.

## 6. Writer enablement
Registration does not enable the Writer. It needs: security gate F-B1 closed by the owner,
reviewed instruction files, and `jarvis.py project-writer-enable {{PROJECT_ID}}` (high-risk approval).

## 7. Commit and release policy
Jarvis never commits, pushes or deploys without a separate approval.

## 8. Pending human decisions
- BLOCKED_PENDING_HUMAN
