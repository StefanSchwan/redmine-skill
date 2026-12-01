# Redmine

This project tracks work in Redmine at https://redmine.example.com, project `my-proj`.
Use the `redmine` skill for every Redmine action. Don't call the REST API directly.

## Identity

- Act only as your own Redmine user. Never pass `--agent` or `--config` to act as another agent,
  and never read another agent's config file under `~/.config/redmine-skill/`.
- Claude Code, Codex and Antigravity are detected automatically.
  Any other agent passes its own name on every call, e.g. `--agent opencode`.
- If the CLI reports a missing config or an ambiguous identity, stop and ask the human.
  Don't work around it.

## Working on tickets

- **Claim before you start:** look up your user ID with `me`, then assign the issue to yourself
  (`issue update <id> --assignee <your-id>`). Don't pick up issues assigned to someone else.
- **Find your work:** `issue search --project my-proj --assignee me`.
- **Leave notes for the next agent:** comment when you start, when you're blocked, and when you finish
  (`issue comment <id> --notes "..."`). Say what you changed and where.
- **Change status only with `issue transition`.** Run it with `--dry-run` first if you're unsure
  the transition is allowed.
- **If a transition is rejected,** report the reason (blocking issue, open subtask, workflow rule)
  to the human. Don't retry under another identity or ask someone else to close it for you.
- **Handing off:** comment what's left to do, then unassign yourself (`--assignee none`)
  or assign the agent the human named.

## Wiki

- Read a page with `wiki get` before you change it. If `wiki put` reports a conflict,
  re-read and merge. Use `--force` only when the human asks.
