# redmine-skill

An agent skill that lets several coding agents work in the same Redmine, each as its own non-admin user. It's built to catch common mistakes, but it is **not** a security boundary.

- **Works with any agent:** Claude Code, Codex and Antigravity (`agy`) are detected automatically. Opencode, Grok or anything else works by passing `--agent <name>`.
- **No dependencies:** a single Python 3.11+ script using only the standard library.
- **Standard Redmine:** uses the REST API, plus the optional [`redmine_extended_api`](https://github.com/jcatrysse/redmine_extended_api) plugin for admin tasks.

> **Humans:** read [For humans](#for-humans) at the bottom first.

## Installation

Clone directly into each agent's skills directory:

```bash
# Antigravity (global)
git clone https://github.com/StefanSchwan/redmine-skill.git ~/.gemini/config/skills/redmine

# Claude Code (global)
git clone https://github.com/StefanSchwan/redmine-skill.git ~/.claude/skills/redmine

# Codex (global)
git clone https://github.com/StefanSchwan/redmine-skill.git ~/.codex/skills/redmine

# Workspace-local (shared repo install — runtime markers auto-select claude/codex/agy)
git clone https://github.com/StefanSchwan/redmine-skill.git .agents/skills/redmine
```

The target folder must be named `redmine`, the skill's name. A plain `git clone` without a target creates `redmine-skill/`, which some agents won't load.

## Configuration (Strict Per-Agent Files)

Credentials are never read from environment variables. Each agent uses its own `0600` JSON config file under `${XDG_CONFIG_HOME:-~/.config}/redmine-skill/`:

```text
~/.config/redmine-skill/        (0700)
├── admin.json                  (0600 — used only by `admin` subcommands)
├── claude.json                 (0600 — Claude Code non-admin user)
├── codex.json                  (0600 — Codex non-admin user)
└── agy.json                    (0600 — Antigravity non-admin user)
```

### Quickstart: Provision Independent Users

Replace `<skill-dir>` with the directory you cloned into (e.g. `~/.claude/skills/redmine`).

1. **Bootstrap `admin.json`** (reads the admin API key from stdin and verifies `admin: true`):

```bash
printf '%s' "<redmine-admin-api-key>" | python3 <skill-dir>/scripts/redmine.py \
  admin init --url "https://redmine.example.com" --api-key-stdin
```

2. **Provision `claude`, `codex`, and `agy` users + configs** (idempotent):

```bash
python3 <skill-dir>/scripts/redmine.py admin agent provision \
  claude codex agy \
  --project my-proj \
  --role "Developer"
```

3. **Verify all agent identities**:

```bash
python3 <skill-dir>/scripts/redmine.py admin agent list --verify
```

### Manual Config File Format

If you prefer creating per-agent config files manually (`chmod 600 ~/.config/redmine-skill/<agent>.json`):

```json
{
  "agent": "agy",
  "url": "https://redmine.example.com",
  "api_key": "<dedicated-non-admin-api-key>",
  "extended_api": false
}
```

## How the Agent Is Identified

Every command needs to know which agent is calling, so it can load the right `<agent>.json`. The CLI checks, in order:

1. **`--agent <name>`**: used as given. Any lowercase name works (`--agent opencode` loads `opencode.json`); only `admin` is refused for everyday commands.
2. **`--config <path>`**: the name comes from the file's `"agent"` field, or its filename.
3. **Session environment variables** set by the agent tool in the shell it runs commands in:

   | Agent | Variables |
   |---|---|
   | Claude Code | `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_SESSION_ID` |
   | Codex | `CODEX_THREAD_ID`, `CODEX_SANDBOX`, `CODEX_CI`, `CODEX_MANAGED_BY_NPM` |
   | Antigravity | `ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_TRAJECTORY_ID` |

   Persistent settings from your shell profile (such as `CODEX_HOME`) are deliberately ignored, so an ordinary terminal isn't mistaken for an agent.
4. **Install path**: a skill under `~/.claude`, `~/.codex` or `~/.gemini` selects that agent.

If variables from more than one agent are present (for example, Codex started from a Claude Code terminal), the install path decides. If that doesn't settle it, the CLI stops with an "ambiguous" error. If nothing matches, it stops with "Unable to determine agent identity". It never falls back to a default user.

**Other agents** (Opencode, Grok, ...) aren't detected automatically: tell them to pass `--agent <name>` in your project's agent instructions (see [Sample `AGENTS.md`](#sample-agentsmd)). Detection can be extended by adding the tool's session variables to `AGENT_ENV_MARKERS` and its skills folder to `AGENT_PATH_MARKERS` in [scripts/redmine.py](scripts/redmine.py).

> **Detection is a convenience, not access control.** It only picks the default identity. Any agent can pass `--agent <other>` and act as another agent, because all config files are readable by your user account. See [For humans](#for-humans).

## Sample `AGENTS.md`

[examples/AGENTS.md](examples/AGENTS.md) is a starting point for your project's agent instructions. Copy it into your repo's `AGENTS.md` (or `CLAUDE.md`, `GEMINI.md`, whatever your agents read) and adjust the URL and project. It tells agents to:

- stay in their own identity and stop instead of working around a missing or ambiguous one,
- claim an issue before working on it, and leave notes for the next agent,
- change status only through `issue transition`, and report rejections instead of retrying as someone else.

These rules make identity switching less likely, but they don't prevent it. That's still up to you watching the session.

## Features & Safety Guardrails

- **Independent agent identities (`claude`, `codex`, `agy`):** auto-detected from session runtime markers or skill install path, overridable with `--agent <name>`. Fails loudly if an agent config is missing and blocks `admin` on daily commands.
- **Built-in agent user provisioning (`admin agent provision|list|lock|unlock`):** idempotently creates non-admin bot accounts, assigns project roles, writes `0600` config files, and verifies live auth without printing API keys.
- **No destructive delete commands** for issues, projects, wiki pages, or users (`admin request` only permits `GET`, `POST`, `PUT`, `PATCH`).
- **Verified status transitions (`issue transition`):** checks `include=allowed_statuses` before writing, supports `--dry-run`, and re-fetches after `PUT` to detect Redmine's silent `204` rejections.
- **Safe metadata updates (`issue update`):** blocks `--status` changes and supports nullable IDs (`--assignee none`) plus multi-value JSON array custom fields (`--custom-field '12=["A","B"]'`).
- **Wiki optimistic locking (`wiki put`):** auto-fetches the current page `version` before `PUT` (with `--force` override and `409 Conflict` hints).
- **Pagination & user lookup:** auto-paginated `catalog projects` / `catalog memberships`, explicit `truncated` flag on `issue search`, and `user search` with graceful `403` fallback guidance.

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## For humans

There are plenty of Redmine MCP servers and API wrappers. This one is built for a specific setup: several **interactive** agents working side by side. From a single IDE, you have one agent file a task, another pick it up. They leave each other notes on the ticket, and afterwards Redmine's history shows who did what.

**It is not a security boundary.** Each agent has its own Redmine user, but all the API keys sit in config files under your home directory, readable by every agent you run. The separation holds only because the agents cooperate. That's fine while you're watching.

It is **not** fine for autonomous pipelines. If you want agents with different roles and permissions to grind through a backlog without supervision, don't use this. As soon as a ticket gets tricky, an agent will simply switch to another identity to close it.

Using the admin part is handy to create Projects, integrate new agents and similar. Needless to say: This can go wrong. Very wrong.

## License

[MIT](LICENSE)
