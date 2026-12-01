---
name: redmine
description: >-
  Interact with a Redmine instance via its REST API and optional redmine_extended_api
  plugin using a stdlib Python CLI where each coding agent acts as its own non-admin
  Redmine user. Use whenever the user mentions Redmine tickets, issues, bugs,
  stories, sprints/versions, issue relations, or wiki pages, or asks to read, search,
  create, update, comment on, or transition Redmine issues, look up Redmine
  users/projects, provision agent accounts, or administer Redmine catalogs via
  /extended_api.
license: MIT
compatibility: Requires Python 3.11+ and network access to a Redmine server.
---

# Redmine Skill

Use the bundled CLI [scripts/redmine.py](./scripts/redmine.py) for all Redmine operations. It uses only Python 3 stdlib (zero external dependencies) and guards against common mistakes: per-agent credentials (each agent is its own Redmine user), no issue/project/wiki/user deletion, pre-flight `allowed_statuses` validation, post-`PUT` status verification, and wiki optimistic locking. Always act as your own agent identity; never pass `--agent` or `--config` to act as another agent.

In the examples below, replace `<skill-dir>` with the directory containing this `SKILL.md` (for example `~/.gemini/config/skills/redmine`, `~/.claude/skills/redmine`, `~/.codex/skills/redmine`, or `.agents/skills/redmine`).

For endpoint paths, payload shapes, custom field rules, and `redmine_extended_api` parameters, see [references/api.md](./references/api.md).

## Strict Per-Agent Configuration (No Shared Env Vars)

Each coding agent authenticates as its **own independent non-admin Redmine user** using an isolated `0600` JSON file under `${XDG_CONFIG_HOME:-~/.config}/redmine-skill/`:

- `~/.config/redmine-skill/claude.json` — Claude Code (`claude`)
- `~/.config/redmine-skill/codex.json` — Codex (`codex`)
- `~/.config/redmine-skill/agy.json` — Antigravity (`agy`)
- `~/.config/redmine-skill/admin.json` — Administrator credentials used **only** by `admin` subcommands

Credentials are never read from environment variables.

### Agent Identity Resolution

When running daily commands, the CLI automatically resolves the active agent in this order:
1. Explicit `--agent <claude|codex|agy>` (or `--config <path>`) passed before the subcommand.
2. Session-scoped runtime markers (`ANTIGRAVITY_*` → `agy`, `CLAUDECODE` / `CLAUDE_CODE_*` → `claude`, `CODEX_THREAD_ID` / `CODEX_SANDBOX` → `codex`).
3. Skill directory path (`~/.gemini/...` → `agy`, `~/.claude/...` → `claude`, `~/.codex/...` → `codex`).

If no agent can be determined or its `<agent>.json` is missing, the CLI fails loudly. Daily commands also block `--agent admin`.

## Quick Verification

Before making changes in a new session, verify connectivity and confirm you are authenticated as your expected agent user (`api_key` is automatically redacted from output):

```bash
python3 <skill-dir>/scripts/redmine.py me
```

## Common Workflows

### 1. Discover IDs, Users & Issues

```bash
# Auto-paginated catalogs (limit=100, fetches all pages)
python3 <skill-dir>/scripts/redmine.py catalog projects
python3 <skill-dir>/scripts/redmine.py catalog statuses
python3 <skill-dir>/scripts/redmine.py catalog trackers
python3 <skill-dir>/scripts/redmine.py catalog priorities
python3 <skill-dir>/scripts/redmine.py catalog memberships my-proj

# Look up user IDs by name/email (if 403 Forbidden for non-admins, use catalog memberships)
python3 <skill-dir>/scripts/redmine.py user search "alice"

# Search issues (returns total_count & truncated; use --status '*' for closed, --all to fetch all pages)
python3 <skill-dir>/scripts/redmine.py issue search --project my-proj --status open --limit 50

# Read full issue details including journal history, relations, children, and allowed transitions
python3 <skill-dir>/scripts/redmine.py issue get 123 --include journals,relations,children,allowed_statuses
```

### 2. Transition Issue Status (Safe Verified Flow)

Always use `issue transition` when changing status. The CLI:
1. Fetches `GET /issues/<id>.json?include=allowed_statuses` to verify the transition is permitted.
2. Resolves status names (case-insensitive) or numeric IDs.
3. Executes `PUT /issues/<id>.json`.
4. Re-fetches the issue to confirm the status actually changed (catching silent Redmine `204` rejections).

```bash
# Dry-run to inspect allowed transitions
python3 <skill-dir>/scripts/redmine.py issue transition 123 --status "In Progress" --dry-run

# Execute transition with notes
python3 <skill-dir>/scripts/redmine.py issue transition 123 \
  --status "In Progress" \
  --notes "Starting implementation."
```

### 3. Create, Update Metadata, or Comment on Issues

Use `issue update` for metadata changes (assignee, sprint/version, priority, done ratio, custom fields). Status changes are intentionally blocked on `issue update`—use `issue transition` instead.

```bash
# Update metadata without changing status (multi-value custom fields accept JSON arrays)
python3 <skill-dir>/scripts/redmine.py issue update 123 \
  --assignee 7 \
  --version 4 \
  --priority-id 3 \
  --done-ratio 50 \
  --custom-field '12=["python","api"]'

# Clear an assignee or version using 'none'
python3 <skill-dir>/scripts/redmine.py issue update 123 --assignee none

# Add a comment (use --private for private escalation/debug notes)
python3 <skill-dir>/scripts/redmine.py issue comment 123 --notes "Unit tests pass."

# Create an issue
python3 <skill-dir>/scripts/redmine.py issue create \
  --project my-proj \
  --subject "Implement OAuth callback" \
  --description "Details here" \
  --tracker-id 2
```

### 4. Wiki Pages (Optimistic Locking), Versions & Relations

`wiki put` automatically fetches the existing page's `version` first and includes it in the `PUT` payload to prevent overwriting concurrent edits (pass `--force` only when intentionally bypassing optimistic locking).

```bash
python3 <skill-dir>/scripts/redmine.py wiki list my-proj
python3 <skill-dir>/scripts/redmine.py wiki get my-proj Architecture
python3 <skill-dir>/scripts/redmine.py wiki put my-proj Architecture --file docs/arch.md --comment "Sync arch"

python3 <skill-dir>/scripts/redmine.py version list my-proj
python3 <skill-dir>/scripts/redmine.py version create my-proj --name "Sprint 4" --due-date 2026-12-01
python3 <skill-dir>/scripts/redmine.py relation list 123
python3 <skill-dir>/scripts/redmine.py relation create 123 --to 124 --type blocks
python3 <skill-dir>/scripts/redmine.py relation delete 45
```

### 5. Admin, Agent Provisioning & `redmine_extended_api`

Only use `admin` commands when explicitly bootstrapping agent accounts, managing memberships, or configuring Redmine catalogs.

```bash
# One-time admin config bootstrap (reads admin API key from stdin, writes 0600 admin.json)
printf '%s' "<admin-api-key>" | python3 <skill-dir>/scripts/redmine.py admin init \
  --url https://redmine.example.com --api-key-stdin

# Idempotently provision independent non-admin Redmine users + 0600 per-agent configs
python3 <skill-dir>/scripts/redmine.py admin agent provision claude codex agy \
  --project my-proj --role "Developer"

# Inspect and live-verify all configured agent profiles (never prints API keys)
python3 <skill-dir>/scripts/redmine.py admin agent list --verify

# Non-destructively lock or unlock an agent account in Redmine
python3 <skill-dir>/scripts/redmine.py admin agent lock codex
python3 <skill-dir>/scripts/redmine.py admin agent unlock codex

# Catalog writes & migrations via redmine_extended_api (/extended_api)
python3 <skill-dir>/scripts/redmine.py admin request POST /trackers.json \
  --data '{"tracker": {"name": "Story", "default_status_id": 1}}'

python3 <skill-dir>/scripts/redmine.py admin request POST /issues.json \
  --no-notify \
  --data '{"issue": {"project_id": 1, "subject": "Imported", "author_id": 5, "created_on": "2025-01-10T09:00:00Z"}}'
```

## Safety Guardrails

1. **Strict per-agent identity isolation.** Never share an API key across agents or use `admin.json` for daily commands. Always verify identity with `me`.
2. **Never delete issues, projects, wiki pages, or users.** The CLI omits destructive delete commands, restricts `admin request` to `GET`/`POST`/`PUT`/`PATCH`, and uses `admin agent lock` instead of deleting accounts.
3. **Always use `issue transition` for status changes.** If a transition fails, inspect `relations` and `children` in the returned error for open blockers/subtasks.
4. **Verify writes:** Check exit code `0` and returned JSON (`verified: true` on transitions and provisioning, `action`/`previous_version` on wiki updates) before reporting completion.
