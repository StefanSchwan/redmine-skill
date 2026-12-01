# Redmine REST API & `redmine_extended_api` Reference

This document summarizes the Redmine REST API endpoints, payload conventions, edge cases, and `redmine_extended_api` extensions used by [scripts/redmine.py](../scripts/redmine.py).

## 1. Standard Redmine REST API

Official wiki: https://www.redmine.org/projects/redmine/wiki/Rest_api

### Core Endpoints

| Resource | Endpoint | Methods | Notes |
|---|---|---|---|
| Current User | `/users/current.json` | `GET` | Auth health check (`redmine.py me` redacts `api_key`) |
| Users | `/users.json`, `/users/:id.json` | `GET`, `POST`, `PUT` | Admin-only for write/full listing; filter by `?status=1` (active), `2` (registered), or `3` (locked); `GET /users/:id.json` returns `api_key` to admins; `PUT` `status: 3` locks user |
| Projects | `/projects.json`, `/projects/:id.json` | `GET`, `POST`, `PUT` | Paginated (`limit` max 100, `offset`, `total_count`) |
| Project Memberships | `/projects/:id/memberships.json`, `/memberships/:id.json` | `GET`, `POST`, `PUT` | Non-admin fallback to look up project member user IDs; admin `POST`/`PUT` assigns role IDs |
| Issue Categories | `/projects/:id/issue_categories.json` | `GET`, `POST` | Per-project categories |
| Issues | `/issues.json`, `/issues/:id.json` | `GET`, `POST`, `PUT` | `GET /issues.json` defaults to `status_id=open`; use `status_id=*` for all |
| Wiki Pages | `/projects/:id/wiki/index.json`, `/projects/:id/wiki/:title.json` | `GET`, `PUT` | `PUT` creates or updates; include `version` for optimistic locking |
| Versions | `/projects/:id/versions.json`, `/versions/:id.json` | `GET`, `POST`, `PUT` | Statuses: `open`, `locked`, `closed` |
| Relations | `/issues/:id/relations.json`, `/relations/:id.json` | `GET`, `POST`, `DELETE` | Types: `relates`, `duplicates`, `blocks`, `precedes`, `follows`, etc. |
| Read-Only Catalogs | `/issue_statuses.json`, `/trackers.json`, `/enumerations/issue_priorities.json`, `/roles.json`, `/custom_fields.json` | `GET` | Write operations require `redmine_extended_api` |

### Useful `GET /issues/:id.json` `include` Values
- `journals` — Comment and field change history
- `relations` — Blocking / related issues
- `children` — Subtasks
- `attachments` — Uploaded files
- `allowed_statuses` *(Redmine 5.0+)* — Exact statuses permitted for the caller's role, accounting for workflow rules, open subtasks, open blockers, and closed parents

### JSON Payload Shapes

**Issue Create / Update (`POST /issues.json`, `PUT /issues/:id.json`):**
```json
{
  "issue": {
    "project_id": "my-proj",
    "subject": "Fix OAuth redirect",
    "tracker_id": 1,
    "status_id": 2,
    "priority_id": 2,
    "assigned_to_id": 7,
    "fixed_version_id": 4,
    "parent_issue_id": 100,
    "done_ratio": 50,
    "notes": "Updated implementation.",
    "private_notes": false,
    "custom_fields": [
      {"id": 5, "value": "scalar string"},
      {"id": 12, "value": ["optionA", "optionB"]}
    ]
  }
}
```
> Clearing nullable IDs (`assigned_to_id`, `fixed_version_id`, `parent_issue_id`): send `""` (empty string). The CLI maps `--assignee none`, `--version none`, and `--parent none` to `""`.

**Multi-value Custom Fields:**
- Redmine requires a **JSON array** (`["A", "B"]`) for multi-value list/user custom fields. Passing a plain string or double-encoded string often triggers `422 Unprocessable Entity`.
- In `redmine.py`, pass `--custom-field '12=["A","B"]'`—values starting with `[` are decoded into native JSON arrays automatically.

**User Provisioning & Memberships (`POST /users.json`, `POST /projects/:id/memberships.json`):**
```json
{
  "user": {
    "login": "agy",
    "firstname": "Antigravity",
    "lastname": "Agent",
    "mail": "agy@invalid.example",
    "password": "<random-generated-password>",
    "admin": false,
    "mail_notification": "only_my_events"
  },
  "send_information": false
}
```
```json
{
  "membership": {
    "user_id": 34,
    "role_ids": [13]
  }
}
```
> User statuses in Redmine: `1` = Active, `2` = Registered, `3` = Locked. Use `PUT /users/:id.json` with `{"user": {"status": 3}}` (via `admin agent lock`) instead of deleting accounts so issue journal authorship remains intact.

**Wiki Update (`PUT /projects/:id/wiki/:title.json`):**
```json
{
  "wiki_page": {
    "text": "# Architecture\n...",
    "version": 4,
    "parent_title": "Home",
    "comments": "Update diagram"
  }
}
```
> Always pass the current `version` when updating an existing page to prevent silently overwriting concurrent edits (Redmine returns `409 Conflict` if the page changed since you read it). `redmine.py wiki put` handles this automatically unless `--force` is passed.

---

## 2. `redmine_extended_api` Plugin

Repository: https://github.com/jcatrysse/redmine_extended_api

When installed on the Redmine server, `/extended_api` acts as a drop-in proxy for core REST endpoints plus unlocks administrative writes and migration helpers.

### Admin Catalog Endpoints (`/extended_api/*`)

| Resource | Endpoints | Methods (in `admin request`) |
|---|---|---|
| Roles | `/extended_api/roles.json`, `/extended_api/roles/:id.json` | `GET`, `POST`, `PUT`, `PATCH` |
| Trackers | `/extended_api/trackers.json`, `/extended_api/trackers/:id.json` | `GET`, `POST`, `PUT`, `PATCH` |
| Issue Statuses | `/extended_api/issue_statuses.json`, `/extended_api/issue_statuses/:id.json` | `GET`, `POST`, `PUT`, `PATCH` |
| Enumerations | `/extended_api/enumerations/:type.json`, `/extended_api/enumerations/:type/:id.json` | `GET`, `POST`, `PUT`, `PATCH` |
| Custom Fields | `/extended_api/custom_fields.json`, `/extended_api/custom_fields/:id.json` | `GET`, `POST`, `PUT`, `PATCH` |

### Migration & Notification Parameters
- **Suppress notifications:** Pass `?notify=false` (or `send_notification=0`). In `redmine.py`, pass `--no-notify`.
- **Preserve historical metadata (admin only):** When importing issues/journals, payloads may include `author_id`, `created_on`, `updated_on`, and `closed_on`.

---

## 3. Common Redmine Gotchas

1. **`204 No Content` on `PUT`:** Successful updates return an empty body.
2. **Silent transition rejections:** Redmine may return `204` even when an open subtask, open blocking relation, or workflow rule prevented a status change. Always use `issue transition`, which checks `allowed_statuses` beforehand and re-reads the issue afterward.
3. **Pagination cap (`limit`):** Redmine defaults to `limit=25` and caps requests at `100`. Check `truncated` in `issue search` output or pass `--all`.
4. **404 on `/extended_api/*`:** Means the `redmine_extended_api` plugin is not installed on that Redmine instance (or not loaded). Set `"extended_api": false` in the agent's config file if you only need standard endpoints.

## 4. Native Redmine Hardening Checklist (Multi-Agent Bots)

1. Provision one dedicated non-admin Redmine user per coding agent (`claude`, `codex`, `agy`) via `admin agent provision` so every issue update, comment, and wiki edit is attributed cleanly.
2. Assign a custom Role with destructive permissions disabled (`Delete issues`, `Delete wiki pages`, `Delete projects`, `Manage versions`).
3. Configure **Administration → Workflow** for that role so Redmine enforces allowed status transitions server-side.
4. Keep each agent's credentials isolated in `~/.config/redmine-skill/<agent>.json` (`0600` in a `0700` directory) and reserve `admin.json` exclusively for explicit `admin` operations.
