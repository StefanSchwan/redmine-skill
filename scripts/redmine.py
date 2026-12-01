#!/usr/bin/env python3
"""Safe-by-default Redmine REST API & redmine_extended_api CLI.

Stdlib-only Python 3.11+ CLI for multi-agent Redmine workflows (Claude, Codex,
Antigravity / agy) with strict per-agent credential isolation.

Guardrails:
- Strict per-agent config files only (~/.config/redmine-skill/<agent>.json,
  mode 0600); credentials are never read from environment variables.
- Daily commands require a non-admin agent profile (never 'admin').
- No delete commands for issues, projects, wiki pages, or users.
- `admin request` restricts HTTP methods to GET, POST, PUT, PATCH (no DELETE).
- `issue transition` checks `allowed_statuses` pre-flight and re-fetches post-PUT
  to detect silent Redmine 204 rejections.
- `issue update` blocks status mutations and redirects to `issue transition`.
- `wiki put` auto-fetches current page `version` for optimistic locking unless
  `--force` is supplied.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


EXTENDED_PREFIX = "/extended_api"
DEFAULT_TIMEOUT = 30.0
MAX_PAGE_LIMIT = 100
DEFAULT_CONFIG_DIR_NAME = "redmine-skill"
ADMIN_PROFILE_NAME = "admin"
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

KNOWN_AGENT_FIRSTNAMES: dict[str, str] = {
    "claude": "Claude",
    "codex": "Codex",
    "agy": "Antigravity",
}

# Strictly session-scoped runtime markers (never persistent user vars like CODEX_HOME).
AGENT_ENV_MARKERS: dict[str, tuple[str, ...]] = {
    "agy": (
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_TRAJECTORY_ID",
    ),
    "claude": (
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SESSION_ID",
    ),
    "codex": (
        "CODEX_THREAD_ID",
        "CODEX_SANDBOX",
        "CODEX_CI",
        "CODEX_MANAGED_BY_NPM",
    ),
}

AGENT_PATH_MARKERS: dict[str, tuple[str, ...]] = {
    "claude": (".claude",),
    "codex": (".codex",),
    "agy": (".gemini",),
}

class RedmineAPIError(Exception):
    """Structured error raised for Redmine API or CLI validation failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        details: Any = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.details = details
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.message}
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.details is not None:
            payload["details"] = self.details
        if self.hint:
            payload["hint"] = self.hint
        return payload


class RedmineClient:
    """Thin stdlib HTTP client for Redmine REST API and redmine_extended_api."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        use_extended_api: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        agent_name: str | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.use_extended_api = use_extended_api
        self.timeout = timeout
        self.agent_name = agent_name
        self.config_path = config_path

    def _build_path(self, path: str, use_extended: bool) -> str:
        norm = path if path.startswith("/") else f"/{path}"
        if use_extended and not (
            norm == EXTENDED_PREFIX or norm.startswith(f"{EXTENDED_PREFIX}/")
        ):
            return f"{EXTENDED_PREFIX}{norm}"
        return norm

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        use_extended: bool | None = None,
    ) -> Any:
        extended = self.use_extended_api if use_extended is None else use_extended
        full_path = self._build_path(path, extended)
        url = f"{self.base_url}{full_path}"

        if params:
            cleaned = {k: v for k, v in params.items() if v is not None}
            if cleaned:
                query = urllib.parse.urlencode(cleaned, doseq=True)
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}{query}"

        headers = {
            "X-Redmine-API-Key": self.api_key,
            "Accept": "application/json",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if resp.status == 204 or not raw.strip():
                    return None
                try:
                    return json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return {"raw": raw.decode("utf-8", errors="replace")}
        except urllib.error.HTTPError as exc:
            with exc:
                raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            details: Any = None
            if raw_err.strip():
                try:
                    details = json.loads(raw_err)
                except json.JSONDecodeError:
                    details = raw_err.strip()

            hint: str | None = None
            if exc.code == 404 and full_path.startswith(f"{EXTENDED_PREFIX}/"):
                hint = (
                    "Endpoint under /extended_api returned 404. Verify that the "
                    "redmine_extended_api plugin is installed on your Redmine server, "
                    "or set \"extended_api\": false in your agent config file if you "
                    "only need standard Redmine endpoints."
                )
            elif exc.code == 409:
                hint = (
                    "Conflict (409). Another edit occurred concurrently; re-read the "
                    "resource to get the latest version and retry (or pass --force for wiki put)."
                )
            elif exc.code == 401:
                cfg_ref = str(self.config_path) if self.config_path else "your config file"
                hint = f"Authentication failed (401). Check api_key in {cfg_ref}."
            elif exc.code == 422:
                hint = (
                    "Validation failed (422). Check required fields, status/tracker IDs, "
                    "and custom field value formats (multi-value fields require JSON lists "
                    "like '12=[\"A\",\"B\"]')."
                )

            raise RedmineAPIError(
                f"HTTP {exc.code} {exc.reason} on {method.upper()} {full_path}",
                status_code=exc.code,
                details=details,
                hint=hint,
            ) from exc
        except urllib.error.URLError as exc:
            raise RedmineAPIError(
                f"Connection error calling {method.upper()} {url}: {exc.reason}",
                hint="Check the 'url' field in your Redmine config file and network connectivity.",
            ) from exc

    def paginate(
        self,
        path: str,
        list_key: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int = MAX_PAGE_LIMIT,
        max_pages: int = 100,
        use_extended: bool | None = None,
    ) -> tuple[list[Any], int]:
        """Auto-paginate a Redmine list endpoint until all items are retrieved."""
        all_items: list[Any] = []
        offset = 0
        total_count: int | None = None
        base_params = dict(params or {})

        for _ in range(max_pages):
            page_params = {**base_params, "limit": min(limit, MAX_PAGE_LIMIT), "offset": offset}
            data = self.request("GET", path, params=page_params, use_extended=use_extended) or {}
            items = data.get(list_key, [])
            if total_count is None:
                total_count = data.get("total_count", len(items))
            all_items.extend(items)
            if not items or len(all_items) >= total_count:
                break
            offset += len(items)

        return all_items, (total_count if total_count is not None else len(all_items))


# ---------------------------------------------------------------------------
# Strict Per-Agent Config & Identity Resolution
# ---------------------------------------------------------------------------


def get_config_dir(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / DEFAULT_CONFIG_DIR_NAME
    return Path.home() / ".config" / DEFAULT_CONFIG_DIR_NAME


def validate_agent_name(name: str, *, allow_admin: bool = False) -> str:
    norm = name.strip().lower()
    if not norm or not AGENT_NAME_RE.match(norm):
        raise RedmineAPIError(
            f"Invalid agent name '{name}'.",
            hint="Agent names must match ^[a-z0-9][a-z0-9_-]*$ (e.g. claude, codex, agy).",
        )
    if not allow_admin and norm == ADMIN_PROFILE_NAME:
        raise RedmineAPIError(
            "Profile 'admin' cannot be used for daily commands.",
            hint="Use a dedicated non-admin agent profile (e.g. --agent claude|codex|agy) or an 'admin' subcommand.",
        )
    return norm


def detect_agent(script_path: Path | None = None) -> str | None:
    """Detect the active calling agent from runtime markers or skill install path."""
    env_matches = [
        agent
        for agent, markers in AGENT_ENV_MARKERS.items()
        if any(os.environ.get(marker, "").strip() for marker in markers)
    ]

    resolved = (script_path or Path(__file__)).resolve()
    parts = set(resolved.parts)
    path_matches = [
        agent
        for agent, markers in AGENT_PATH_MARKERS.items()
        if any(marker in parts for marker in markers)
    ]

    if len(env_matches) == 1:
        return env_matches[0]
    if len(env_matches) > 1:
        overlap = [a for a in env_matches if a in path_matches]
        if len(overlap) == 1:
            return overlap[0]
        raise RedmineAPIError(
            f"Ambiguous agent runtime environment detected ({', '.join(sorted(env_matches))}).",
            hint="Pass --agent <claude|codex|agy> explicitly to select the intended agent profile.",
        )

    if len(path_matches) == 1:
        return path_matches[0]
    return None


def _validate_url(url: str, source: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RedmineAPIError(
            f"Invalid Redmine URL '{url}' in {source}.",
            hint="Expected a full http:// or https:// URL (e.g. https://redmine.example.com).",
        )
    return cleaned


def load_profile_config(
    profile: str,
    *,
    config_path: str | Path | None = None,
    config_dir: str | Path | None = None,
    is_admin: bool = False,
) -> tuple[dict[str, Any], Path]:
    """Load and validate a strict per-agent (or admin) JSON config file."""
    path = (
        Path(config_path).expanduser()
        if config_path is not None
        else get_config_dir(config_dir) / f"{profile}.json"
    )

    if not path.is_file():
        if is_admin:
            hint = (
                f"Initialize admin config with: redmine.py admin init --url <REDMINE_URL> "
                f"--api-key-stdin (writes {path} with mode 0600)."
            )
        else:
            hint = (
                f"Provision this agent with: redmine.py admin agent provision {profile} "
                f"--project <project> --role <role> (writes {path} with mode 0600)."
            )
        raise RedmineAPIError(
            f"Missing Redmine config file for '{profile}': {path}",
            hint=hint,
        )

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise RedmineAPIError(
            f"Unable to read Redmine config file '{path}': {exc}",
            hint="Verify the file is readable and contains valid JSON.",
        ) from exc

    if not isinstance(data, dict):
        raise RedmineAPIError(f"Invalid Redmine config file '{path}': root JSON value must be an object.")

    declared_agent = data.get("agent")
    if declared_agent is not None:
        if not isinstance(declared_agent, str) or declared_agent.strip().lower() != profile:
            raise RedmineAPIError(
                f"Config file '{path}' declares agent='{declared_agent}', expected '{profile}'.",
                hint="Each agent must use its own isolated config file without sharing credentials.",
            )

    raw_url = data.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise RedmineAPIError(
            f"Config file '{path}' is missing a valid 'url' field.",
            hint='Set "url": "https://redmine.example.com" in the config file.',
        )
    url = _validate_url(raw_url, str(path))

    raw_key = data.get("api_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise RedmineAPIError(
            f"Config file '{path}' is missing a valid 'api_key' field.",
            hint=f"Provision or update '{path}' with a dedicated Redmine API key.",
        )

    extended_api = data.get("extended_api", False)
    if not isinstance(extended_api, bool):
        raise RedmineAPIError(
            f"Config file '{path}' has non-boolean 'extended_api' field.",
            hint='Set "extended_api": true or false.',
        )

    normalized = dict(data)
    normalized["agent"] = profile
    normalized["url"] = url
    normalized["api_key"] = raw_key.strip()
    normalized["extended_api"] = extended_api
    return normalized, path


def write_profile_config(path: Path, payload: dict[str, Any], *, force: bool = False) -> None:
    """Atomically write a profile JSON config with strict 0700 dir / 0600 file perms."""
    if path.exists() and not force:
        raise RedmineAPIError(
            f"Config file already exists: {path}",
            hint="Pass --force to overwrite an existing config file.",
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def make_client(args: argparse.Namespace | None = None, *, admin: bool = False) -> RedmineClient:
    """Construct a RedmineClient strictly from per-agent (or admin) config files."""
    explicit_config = getattr(args, "config", None) if args is not None else None
    config_dir = getattr(args, "config_dir", None) if args is not None else None

    if admin:
        cfg, path = load_profile_config(
            ADMIN_PROFILE_NAME,
            config_path=explicit_config,
            config_dir=config_dir,
            is_admin=True,
        )
        return RedmineClient(
            base_url=cfg["url"],
            api_key=cfg["api_key"],
            use_extended_api=bool(cfg.get("extended_api", False)),
            agent_name=ADMIN_PROFILE_NAME,
            config_path=path,
        )

    explicit_agent = getattr(args, "agent", None) if args is not None else None
    if explicit_agent:
        agent = validate_agent_name(explicit_agent, allow_admin=False)
    elif explicit_config:
        cfg_file = Path(explicit_config).expanduser()
        inferred: str | None = None
        if cfg_file.is_file():
            try:
                with open(cfg_file, "r", encoding="utf-8") as fh:
                    raw_obj = json.load(fh)
                if isinstance(raw_obj, dict) and isinstance(raw_obj.get("agent"), str):
                    inferred = raw_obj["agent"]
            except (OSError, json.JSONDecodeError):
                inferred = None
        agent = validate_agent_name(inferred or cfg_file.stem, allow_admin=False)
    else:
        detected = detect_agent()
        if not detected:
            cfg_dir = get_config_dir(config_dir)
            raise RedmineAPIError(
                "Unable to determine agent identity.",
                hint=(
                    f"Pass --agent <claude|codex|agy> or run from an agent skill directory "
                    f"(~/.claude, ~/.codex, ~/.gemini). Per-agent configs live at "
                    f"{cfg_dir}/<agent>.json."
                ),
            )
        agent = validate_agent_name(detected, allow_admin=False)

    cfg, path = load_profile_config(
        agent,
        config_path=explicit_config,
        config_dir=config_dir,
        is_admin=False,
    )
    return RedmineClient(
        base_url=cfg["url"],
        api_key=cfg["api_key"],
        use_extended_api=bool(cfg.get("extended_api", False)),
        agent_name=agent,
        config_path=path,
    )


def parse_custom_fields(raw_items: list[str] | None) -> list[dict[str, Any]]:
    """Parse repeatable ID=VALUE arguments into Redmine custom_fields payloads.

    Values starting with '[' are parsed as JSON arrays so Redmine multi-value
    custom fields receive native lists (e.g. '12=["A","B"]') instead of strings.
    """
    if not raw_items:
        return []

    parsed: list[dict[str, Any]] = []
    for item in raw_items:
        if "=" not in item:
            raise RedmineAPIError(
                f"Invalid --custom-field '{item}': expected ID=VALUE.",
                hint="Example: --custom-field 12=value or --custom-field '12=[\"A\",\"B\"]'",
            )
        raw_id, raw_val = item.split("=", 1)
        try:
            cf_id = int(raw_id.strip())
        except ValueError as exc:
            raise RedmineAPIError(
                f"Invalid custom field ID '{raw_id}': must be an integer."
            ) from exc

        value: Any = raw_val
        stripped = raw_val.strip()
        if stripped.startswith("["):
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise RedmineAPIError(
                    f"Invalid JSON list for custom field {cf_id}: {raw_val}",
                    hint="Format multi-value fields as valid JSON arrays, e.g. '12=[\"A\",\"B\"]'.",
                ) from exc
            if not isinstance(decoded, list):
                raise RedmineAPIError(
                    f"Expected a JSON list for custom field {cf_id}, got {type(decoded).__name__}."
                )
            value = decoded

        parsed.append({"id": cf_id, "value": value})
    return parsed


def parse_nullable_int(value: str | None, flag_name: str) -> int | str | None:
    """Parse an integer ID or 'none'/'null' (returns '' to clear in Redmine)."""
    if value is None:
        return None
    low = value.strip().lower()
    if low in {"none", "null", ""}:
        return ""
    try:
        return int(low)
    except ValueError as exc:
        raise RedmineAPIError(
            f"Invalid value '{value}' for {flag_name}: expected an integer ID or 'none'."
        ) from exc


def parse_key_value_params(raw_params: list[str] | None) -> dict[str, str]:
    params: dict[str, str] = {}
    for item in raw_params or []:
        if "=" not in item:
            raise RedmineAPIError(f"Invalid --param '{item}': expected KEY=VALUE.")
        key, val = item.split("=", 1)
        params[key.strip()] = val
    return params


def emit(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _redact_user(user_obj: Any) -> Any:
    if isinstance(user_obj, dict):
        cleaned = dict(user_obj)
        cleaned.pop("api_key", None)
        return cleaned
    return user_obj


# ---------------------------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------------------------


def cmd_me(args: argparse.Namespace) -> None:
    client = make_client(args)
    data = client.request("GET", "/users/current.json") or {}
    out: dict[str, Any] = {
        "agent": client.agent_name,
        "config_path": str(client.config_path) if client.config_path else None,
        "user": _redact_user(data.get("user", data)),
    }
    emit(out)


def cmd_catalog(args: argparse.Namespace) -> None:
    client = make_client(args)
    kind = args.resource

    if kind == "projects":
        items, total = client.paginate("/projects.json", "projects")
        emit({"projects": items, "total_count": total})
    elif kind == "statuses":
        emit(client.request("GET", "/issue_statuses.json"))
    elif kind == "trackers":
        emit(client.request("GET", "/trackers.json"))
    elif kind == "priorities":
        emit(client.request("GET", "/enumerations/issue_priorities.json"))
    elif kind == "roles":
        emit(client.request("GET", "/roles.json"))
    elif kind == "custom-fields":
        emit(client.request("GET", "/custom_fields.json"))
    elif kind == "categories":
        if not args.project:
            raise RedmineAPIError("catalog categories requires a project ID or identifier.")
        proj = urllib.parse.quote(str(args.project), safe="")
        emit(client.request("GET", f"/projects/{proj}/issue_categories.json"))
    elif kind == "memberships":
        if not args.project:
            raise RedmineAPIError("catalog memberships requires a project ID or identifier.")
        proj = urllib.parse.quote(str(args.project), safe="")
        items, total = client.paginate(f"/projects/{proj}/memberships.json", "memberships")
        emit({"memberships": items, "total_count": total})
    else:
        raise RedmineAPIError(f"Unsupported catalog resource: {kind}")


def cmd_user_search(args: argparse.Namespace) -> None:
    client = make_client(args)
    params: dict[str, Any] = {
        "limit": min(args.limit, MAX_PAGE_LIMIT),
        "offset": args.offset,
    }
    if args.query:
        params["name"] = args.query
    if args.status is not None:
        params["status"] = args.status
    if args.group_id is not None:
        params["group_id"] = args.group_id

    try:
        data = client.request("GET", "/users.json", params=params) or {}
    except RedmineAPIError as exc:
        if exc.status_code == 403:
            raise RedmineAPIError(
                exc.message,
                status_code=403,
                details=exc.details,
                hint=(
                    "Access to /users.json is forbidden (403) for this API key "
                    "(often restricted to admins or limited by Redmine user visibility). "
                    "Use 'catalog memberships <project>' to look up project member user IDs instead."
                ),
            ) from exc
        raise

    users = [_redact_user(u) for u in data.get("users", [])]
    total = data.get("total_count", len(users))
    offset = data.get("offset", args.offset)
    limit = data.get("limit", params["limit"])
    emit(
        {
            "users": users,
            "total_count": total,
            "offset": offset,
            "limit": limit,
            "truncated": (offset + len(users)) < total,
        }
    )


def cmd_issue_get(args: argparse.Namespace) -> None:
    client = make_client(args)
    params: dict[str, Any] = {}
    if args.include:
        params["include"] = args.include
    emit(client.request("GET", f"/issues/{args.issue_id}.json", params=params))


def cmd_issue_search(args: argparse.Namespace) -> None:
    client = make_client(args)
    params: dict[str, Any] = {
        "status_id": args.status,
    }
    if args.project:
        params["project_id"] = args.project
    if args.tracker_id is not None:
        params["tracker_id"] = args.tracker_id
    if args.assignee:
        params["assigned_to_id"] = args.assignee
    if args.parent_id is not None:
        params["parent_id"] = args.parent_id
    if args.version_id is not None:
        params["fixed_version_id"] = args.version_id
    if args.query_id is not None:
        params["query_id"] = args.query_id
    if args.sort:
        params["sort"] = args.sort
    if args.include:
        params["include"] = args.include

    if args.all:
        issues, total = client.paginate("/issues.json", "issues", params=params)
        emit(
            {
                "issues": issues,
                "total_count": total,
                "offset": 0,
                "limit": len(issues),
                "truncated": len(issues) < total,
            }
        )
        return

    limit = min(max(args.limit, 1), MAX_PAGE_LIMIT)
    params["limit"] = limit
    params["offset"] = args.offset
    data = client.request("GET", "/issues.json", params=params) or {}
    issues = data.get("issues", [])
    total = data.get("total_count", len(issues))
    offset = data.get("offset", args.offset)
    effective_limit = data.get("limit", limit)
    emit(
        {
            "issues": issues,
            "total_count": total,
            "offset": offset,
            "limit": effective_limit,
            "truncated": (offset + len(issues)) < total,
        }
    )


def cmd_issue_create(args: argparse.Namespace) -> None:
    client = make_client(args)
    issue: dict[str, Any] = {
        "project_id": args.project,
        "subject": args.subject,
    }
    if args.description is not None:
        issue["description"] = args.description
    if args.tracker_id is not None:
        issue["tracker_id"] = args.tracker_id
    if args.status_id is not None:
        issue["status_id"] = args.status_id
    if args.priority_id is not None:
        issue["priority_id"] = args.priority_id
    if args.assignee is not None:
        issue["assigned_to_id"] = args.assignee
    if args.version is not None:
        issue["fixed_version_id"] = args.version
    if args.parent is not None:
        issue["parent_issue_id"] = args.parent
    if args.category_id is not None:
        issue["category_id"] = args.category_id
    if args.start_date:
        issue["start_date"] = args.start_date
    if args.due_date:
        issue["due_date"] = args.due_date
    if args.estimated_hours is not None:
        issue["estimated_hours"] = args.estimated_hours

    custom_fields = parse_custom_fields(args.custom_field)
    if custom_fields:
        issue["custom_fields"] = custom_fields

    params = {"notify": "false"} if args.no_notify else None
    use_ext = True if args.no_notify else None
    emit(client.request("POST", "/issues.json", params=params, body={"issue": issue}, use_extended=use_ext))


def cmd_issue_update(args: argparse.Namespace) -> None:
    if args.status is not None or args.status_id is not None:
        raise RedmineAPIError(
            "Status changes are blocked in 'issue update'.",
            hint=(
                f"Use 'issue transition {args.issue_id} --status <status>' instead "
                "for pre-flight allowed_statuses validation and post-PUT verification."
            ),
        )

    client = make_client(args)
    issue: dict[str, Any] = {}
    if args.subject is not None:
        issue["subject"] = args.subject
    if args.description is not None:
        issue["description"] = args.description
    if args.assignee is not None:
        issue["assigned_to_id"] = parse_nullable_int(args.assignee, "--assignee")
    if args.version is not None:
        issue["fixed_version_id"] = parse_nullable_int(args.version, "--version")
    if args.parent is not None:
        issue["parent_issue_id"] = parse_nullable_int(args.parent, "--parent")
    if args.priority_id is not None:
        issue["priority_id"] = args.priority_id
    if args.tracker_id is not None:
        issue["tracker_id"] = args.tracker_id
    if args.category_id is not None:
        issue["category_id"] = args.category_id
    if args.done_ratio is not None:
        if not 0 <= args.done_ratio <= 100:
            raise RedmineAPIError("--done-ratio must be between 0 and 100.")
        issue["done_ratio"] = args.done_ratio
    if args.start_date is not None:
        issue["start_date"] = args.start_date
    if args.due_date is not None:
        issue["due_date"] = args.due_date
    if args.estimated_hours is not None:
        issue["estimated_hours"] = args.estimated_hours
    if args.notes is not None:
        issue["notes"] = args.notes
    if args.private:
        issue["private_notes"] = True

    custom_fields = parse_custom_fields(args.custom_field)
    if custom_fields:
        issue["custom_fields"] = custom_fields

    if not issue:
        raise RedmineAPIError(
            "No fields provided to update.",
            hint="Pass at least one option such as --assignee, --version, --priority-id, --done-ratio, or --custom-field.",
        )

    params = {"notify": "false"} if args.no_notify else None
    use_ext = True if args.no_notify else None
    client.request(
        "PUT",
        f"/issues/{args.issue_id}.json",
        params=params,
        body={"issue": issue},
        use_extended=use_ext,
    )
    emit(
        {
            "status": "ok",
            "issue_id": args.issue_id,
            "updated_fields": sorted(issue.keys()),
        }
    )


def cmd_issue_comment(args: argparse.Namespace) -> None:
    client = make_client(args)
    issue: dict[str, Any] = {"notes": args.notes}
    if args.private:
        issue["private_notes"] = True
    if args.description is not None:
        issue["description"] = args.description
    custom_fields = parse_custom_fields(args.custom_field)
    if custom_fields:
        issue["custom_fields"] = custom_fields

    params = {"notify": "false"} if args.no_notify else None
    use_ext = True if args.no_notify else None
    client.request(
        "PUT",
        f"/issues/{args.issue_id}.json",
        params=params,
        body={"issue": issue},
        use_extended=use_ext,
    )
    emit(
        {
            "status": "ok",
            "issue_id": args.issue_id,
            "private_notes": bool(args.private),
        }
    )


def _match_status(target: str, statuses: list[dict[str, Any]]) -> dict[str, Any] | None:
    trimmed = target.strip()
    if trimmed.isdigit():
        tid = int(trimmed)
        for st in statuses:
            if st.get("id") == tid:
                return st
    low = trimmed.lower()
    for st in statuses:
        if str(st.get("name", "")).strip().lower() == low:
            return st
    return None


def cmd_issue_transition(args: argparse.Namespace) -> None:
    client = make_client(args)

    # 1. Pre-flight check with allowed_statuses
    current_data = client.request(
        "GET",
        f"/issues/{args.issue_id}.json",
        params={"include": "allowed_statuses,relations,children"},
    )
    issue_obj = (current_data or {}).get("issue", {})
    current_status = issue_obj.get("status", {})
    allowed_statuses = issue_obj.get("allowed_statuses")

    allowed_checked = True
    if allowed_statuses is None:
        # Redmine < 5.0 fallback: resolve from global issue_statuses catalog
        allowed_checked = False
        catalog_data = client.request("GET", "/issue_statuses.json") or {}
        candidate_statuses = catalog_data.get("issue_statuses", [])
    else:
        candidate_statuses = allowed_statuses

    target_status = _match_status(args.status, candidate_statuses)
    if target_status is None:
        raise RedmineAPIError(
            f"Transition to '{args.status}' is not allowed for issue #{args.issue_id}.",
            details={
                "issue_id": args.issue_id,
                "current_status": current_status,
                "allowed_statuses": candidate_statuses,
            },
            hint=(
                "Check allowed_statuses above. Redmine restricts transitions based on "
                "your role workflow, open subtasks (children), or open blocking relations."
            ),
        )

    if args.dry_run:
        emit(
            {
                "dry_run": True,
                "issue_id": args.issue_id,
                "current_status": current_status,
                "target_status": target_status,
                "allowed": True,
                "allowed_statuses_checked": allowed_checked,
                "allowed_statuses": candidate_statuses,
            }
        )
        return

    # 2. Execute PUT
    payload: dict[str, Any] = {"status_id": target_status["id"]}
    if args.notes is not None:
        payload["notes"] = args.notes
    if args.private:
        payload["private_notes"] = True
    if args.assignee is not None:
        payload["assigned_to_id"] = parse_nullable_int(args.assignee, "--assignee")
    custom_fields = parse_custom_fields(args.custom_field)
    if custom_fields:
        payload["custom_fields"] = custom_fields

    params = {"notify": "false"} if args.no_notify else None
    use_ext = True if args.no_notify else None
    client.request(
        "PUT",
        f"/issues/{args.issue_id}.json",
        params=params,
        body={"issue": payload},
        use_extended=use_ext,
    )

    # 3. Post-PUT verification to catch silent Redmine 204 rejections
    after_data = client.request(
        "GET",
        f"/issues/{args.issue_id}.json",
        params={"include": "relations,children"},
    )
    after_issue = (after_data or {}).get("issue", {})
    actual_status = after_issue.get("status", {})
    if actual_status.get("id") != target_status["id"]:
        raise RedmineAPIError(
            f"Redmine silently rejected transition of issue #{args.issue_id} "
            f"to '{target_status.get('name')}' (still '{actual_status.get('name')}').",
            details={
                "issue_id": args.issue_id,
                "expected_status": target_status,
                "actual_status": actual_status,
                "relations": after_issue.get("relations", []),
                "children": after_issue.get("children", []),
            },
            hint="Resolve open blocking relations or open subtasks, then retry.",
        )

    emit(
        {
            "status": "ok",
            "verified": True,
            "issue_id": args.issue_id,
            "previous_status": current_status,
            "current_status": actual_status,
            "allowed_statuses_checked": allowed_checked,
        }
    )


def cmd_wiki_list(args: argparse.Namespace) -> None:
    client = make_client(args)
    proj = urllib.parse.quote(str(args.project), safe="")
    emit(client.request("GET", f"/projects/{proj}/wiki/index.json"))


def cmd_wiki_get(args: argparse.Namespace) -> None:
    client = make_client(args)
    proj = urllib.parse.quote(str(args.project), safe="")
    title = urllib.parse.quote(args.title, safe="")
    params = {"include": args.include} if args.include else None
    if args.version is not None:
        path = f"/projects/{proj}/wiki/{title}/{args.version}.json"
    else:
        path = f"/projects/{proj}/wiki/{title}.json"
    emit(client.request("GET", path, params=params))


def cmd_wiki_put(args: argparse.Namespace) -> None:
    if args.text is None and args.file is None:
        raise RedmineAPIError("wiki put requires either --text or --file.")
    if args.text is not None and args.file is not None:
        raise RedmineAPIError("Specify either --text or --file, not both.")

    if args.file is not None:
        try:
            with open(args.file, "r", encoding="utf-8") as fh:
                content = fh.read()
        except OSError as exc:
            raise RedmineAPIError(f"Unable to read file '{args.file}': {exc}") from exc
    else:
        content = args.text

    client = make_client(args)
    proj = urllib.parse.quote(str(args.project), safe="")
    title = urllib.parse.quote(args.title, safe="")
    path = f"/projects/{proj}/wiki/{title}.json"

    previous_version: int | None = None
    action = "updated"

    if not args.force:
        try:
            existing = client.request("GET", path) or {}
            previous_version = existing.get("wiki_page", {}).get("version")
        except RedmineAPIError as exc:
            if exc.status_code == 404:
                action = "created"
                previous_version = None
            else:
                raise

    wiki_page: dict[str, Any] = {"text": content}
    if previous_version is not None:
        wiki_page["version"] = previous_version
    if args.parent is not None:
        wiki_page["parent_title"] = args.parent
    if args.comment is not None:
        wiki_page["comments"] = args.comment

    params = {"notify": "false"} if args.no_notify else None
    use_ext = True if args.no_notify else None
    client.request("PUT", path, params=params, body={"wiki_page": wiki_page}, use_extended=use_ext)
    emit(
        {
            "status": "ok",
            "project": args.project,
            "title": args.title,
            "action": action,
            "previous_version": previous_version,
            "forced": bool(args.force),
        }
    )


def cmd_version_list(args: argparse.Namespace) -> None:
    client = make_client(args)
    proj = urllib.parse.quote(str(args.project), safe="")
    emit(client.request("GET", f"/projects/{proj}/versions.json"))


def cmd_version_get(args: argparse.Namespace) -> None:
    client = make_client(args)
    emit(client.request("GET", f"/versions/{args.version_id}.json"))


def cmd_version_create(args: argparse.Namespace) -> None:
    client = make_client(args)
    proj = urllib.parse.quote(str(args.project), safe="")
    version: dict[str, Any] = {"name": args.name}
    if args.description is not None:
        version["description"] = args.description
    if args.status:
        version["status"] = args.status
    if args.due_date:
        version["due_date"] = args.due_date
    if args.sharing:
        version["sharing"] = args.sharing
    if args.wiki:
        version["wiki_page_title"] = args.wiki
    emit(client.request("POST", f"/projects/{proj}/versions.json", body={"version": version}))


def cmd_version_update(args: argparse.Namespace) -> None:
    client = make_client(args)
    version: dict[str, Any] = {}
    if args.name is not None:
        version["name"] = args.name
    if args.description is not None:
        version["description"] = args.description
    if args.status:
        version["status"] = args.status
    if args.due_date is not None:
        version["due_date"] = args.due_date
    if args.sharing:
        version["sharing"] = args.sharing
    if args.wiki is not None:
        version["wiki_page_title"] = args.wiki
    if not version:
        raise RedmineAPIError("No version fields provided to update.")
    client.request("PUT", f"/versions/{args.version_id}.json", body={"version": version})
    emit({"status": "ok", "version_id": args.version_id, "updated_fields": sorted(version.keys())})


def cmd_relation_list(args: argparse.Namespace) -> None:
    client = make_client(args)
    emit(client.request("GET", f"/issues/{args.issue_id}/relations.json"))


def cmd_relation_create(args: argparse.Namespace) -> None:
    client = make_client(args)
    relation: dict[str, Any] = {
        "issue_to_id": args.to,
        "relation_type": args.type,
    }
    if args.delay is not None:
        relation["delay"] = args.delay
    emit(client.request("POST", f"/issues/{args.issue_id}/relations.json", body={"relation": relation}))


def cmd_relation_delete(args: argparse.Namespace) -> None:
    client = make_client(args)
    client.request("DELETE", f"/relations/{args.relation_id}.json")
    emit({"status": "ok", "deleted_relation_id": args.relation_id})


# ---------------------------------------------------------------------------
# Admin & Agent User Provisioning Handlers
# ---------------------------------------------------------------------------


def cmd_admin_init(args: argparse.Namespace) -> None:
    if not args.api_key_stdin:
        raise RedmineAPIError(
            "Pass --api-key-stdin to supply the Redmine admin API key safely on stdin.",
            hint="Example: printf '%s' \"<admin-key>\" | redmine.py admin init --url https://redmine.example.com --api-key-stdin",
        )
    api_key = sys.stdin.read().strip()
    if not api_key:
        raise RedmineAPIError("No admin API key received on stdin.")

    url = _validate_url(args.url, "--url")
    probe = RedmineClient(base_url=url, api_key=api_key, use_extended_api=False)
    me_data = probe.request("GET", "/users/current.json") or {}
    user = me_data.get("user", {})
    if not user.get("admin"):
        raise RedmineAPIError(
            f"Provided API key belongs to non-admin user '{user.get('login')}' (id={user.get('id')}).",
            hint="Supply a Redmine administrator API key for admin.json.",
        )

    target_path = (
        Path(args.config).expanduser()
        if args.config is not None
        else get_config_dir(args.config_dir) / f"{ADMIN_PROFILE_NAME}.json"
    )
    payload = {
        "agent": ADMIN_PROFILE_NAME,
        "login": user.get("login"),
        "user_id": user.get("id"),
        "url": url,
        "api_key": api_key,
        "extended_api": bool(args.extended_api),
    }
    write_profile_config(target_path, payload, force=args.force)
    emit(
        {
            "status": "ok",
            "profile": ADMIN_PROFILE_NAME,
            "login": user.get("login"),
            "user_id": user.get("id"),
            "url": url,
            "config_path": str(target_path),
            "mode": "0600",
        }
    )


def cmd_admin_request(args: argparse.Namespace) -> None:
    method = args.method.upper()
    if method == "DELETE":
        raise RedmineAPIError(
            "DELETE is not permitted via 'admin request'.",
            hint="Use Redmine's web UI for destructive deletions.",
        )

    body: dict[str, Any] | None = None
    if args.data and args.file:
        raise RedmineAPIError("Specify either --data or --file, not both.")
    if args.data:
        try:
            body = json.loads(args.data)
        except json.JSONDecodeError as exc:
            raise RedmineAPIError(f"Invalid JSON in --data: {exc}") from exc
    elif args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as fh:
                body = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise RedmineAPIError(f"Unable to load JSON from '{args.file}': {exc}") from exc

    params = parse_key_value_params(args.param)
    if args.no_notify:
        params["notify"] = "false"

    client = make_client(args, admin=True)
    result = client.request(method, args.path, params=params or None, body=body, use_extended=True)
    emit(result if result is not None else {"status": "ok", "method": method, "path": args.path})


def _resolve_roles(client: RedmineClient, requested_roles: list[str]) -> list[dict[str, Any]]:
    roles_data = client.request("GET", "/roles.json") or {}
    all_roles = roles_data.get("roles", [])
    resolved: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for raw in requested_roles:
        trimmed = raw.strip()
        matched: dict[str, Any] | None = None
        if trimmed.isdigit():
            rid = int(trimmed)
            for role in all_roles:
                if role.get("id") == rid:
                    matched = role
                    break
        if matched is None:
            low = trimmed.lower()
            for role in all_roles:
                if str(role.get("name", "")).strip().lower() == low:
                    matched = role
                    break
        if matched is None:
            raise RedmineAPIError(
                f"Role '{raw}' not found in Redmine.",
                details={"available_roles": all_roles},
                hint="Pass a valid role ID or exact role name from 'catalog roles'.",
            )
        if matched["id"] not in seen_ids:
            seen_ids.add(matched["id"])
            resolved.append(matched)
    return resolved


def _find_all_users_by_login(client: RedmineClient) -> dict[str, dict[str, Any]]:
    by_login: dict[str, dict[str, Any]] = {}
    for user_status in (1, 2, 3):
        users, _ = client.paginate("/users.json", "users", params={"status": user_status})
        for user in users:
            login = str(user.get("login", "")).strip().lower()
            if login:
                by_login[login] = user
    return by_login


def cmd_admin_agent_provision(args: argparse.Namespace) -> None:
    if bool(args.project) != bool(args.role):
        raise RedmineAPIError(
            "--project and --role must be provided together.",
            hint="Pass both --project <id-or-identifier> and --role <id-or-name>, or omit both.",
        )

    agents: list[str] = []
    seen: set[str] = set()
    for raw_agent in args.agents:
        norm = validate_agent_name(raw_agent, allow_admin=False)
        if norm in seen:
            raise RedmineAPIError(f"Duplicate agent name '{norm}' in provision request.")
        seen.add(norm)
        agents.append(norm)

    admin_client = make_client(args, admin=True)
    cfg_dir = get_config_dir(args.config_dir)

    resolved_roles: list[dict[str, Any]] = []
    if args.role:
        resolved_roles = _resolve_roles(admin_client, args.role)
    role_ids = [int(r["id"]) for r in resolved_roles]

    existing_by_login = _find_all_users_by_login(admin_client)
    project_memberships_cache: dict[str, list[dict[str, Any]]] = {}
    for proj in args.project or []:
        quoted = urllib.parse.quote(str(proj), safe="")
        memberships, _ = admin_client.paginate(f"/projects/{quoted}/memberships.json", "memberships")
        project_memberships_cache[str(proj)] = memberships

    results: list[dict[str, Any]] = []
    for agent in agents:
        login = f"{args.login_prefix}{agent}"
        firstname = KNOWN_AGENT_FIRSTNAMES.get(agent, agent.capitalize())
        lastname = args.lastname
        mail = f"{login}@{args.mail_domain}"
        target_config = cfg_dir / f"{agent}.json"

        existing = existing_by_login.get(login.lower())
        user_id: int | None = None
        api_key: str | None = None
        action: str

        if existing is not None:
            if existing.get("admin"):
                raise RedmineAPIError(
                    f"Refusing to bind admin Redmine user '{login}' (id={existing.get('id')}) to agent '{agent}'.",
                    hint="Agent configs must only bind non-admin bot accounts.",
                )
            if existing.get("status") == 3:
                raise RedmineAPIError(
                    f"Redmine user '{login}' (id={existing.get('id')}) is currently locked (status=3).",
                    hint=f"Run 'redmine.py admin agent unlock {login}' before provisioning.",
                )
            user_id = int(existing["id"])
            action = "existing"
            if not args.dry_run:
                detail = admin_client.request("GET", f"/users/{user_id}.json") or {}
                api_key = str(detail.get("user", {}).get("api_key", "")).strip() or None
                if not api_key:
                    raise RedmineAPIError(
                        f"Redmine did not return an api_key for existing user '{login}' (id={user_id}).",
                        hint="Verify REST API is enabled in Redmine Administration -> Settings -> API.",
                    )
        else:
            if args.dry_run:
                action = "would_create"
            else:
                password = f"{secrets.token_urlsafe(24)}Aa1!"
                created = admin_client.request(
                    "POST",
                    "/users.json",
                    body={
                        "user": {
                            "login": login,
                            "firstname": firstname,
                            "lastname": lastname,
                            "mail": mail,
                            "password": password,
                            "admin": False,
                            "mail_notification": "only_my_events",
                        },
                        "send_information": False,
                    },
                ) or {}
                created_user = created.get("user", {})
                user_id = int(created_user["id"])
                api_key = str(created_user.get("api_key", "")).strip() or None
                if not api_key:
                    detail = admin_client.request("GET", f"/users/{user_id}.json") or {}
                    api_key = str(detail.get("user", {}).get("api_key", "")).strip() or None
                if not api_key:
                    raise RedmineAPIError(
                        f"Created user '{login}' (id={user_id}) but Redmine did not return an api_key.",
                        hint="Verify REST API is enabled in Redmine Administration -> Settings -> API.",
                    )
                action = "created"

        membership_reports: list[dict[str, Any]] = []
        for proj in args.project or []:
            quoted = urllib.parse.quote(str(proj), safe="")
            memberships = project_memberships_cache[str(proj)]
            existing_mem = (
                next((m for m in memberships if (m.get("user") or {}).get("id") == user_id), None)
                if user_id is not None
                else None
            )
            if existing_mem is None:
                if args.dry_run:
                    membership_reports.append(
                        {"project": proj, "action": "would_add", "role_ids": role_ids}
                    )
                else:
                    admin_client.request(
                        "POST",
                        f"/projects/{quoted}/memberships.json",
                        body={"membership": {"user_id": user_id, "role_ids": role_ids}},
                    )
                    membership_reports.append(
                        {"project": proj, "action": "added", "role_ids": role_ids}
                    )
            else:
                current_role_ids = [int(r["id"]) for r in existing_mem.get("roles", [])]
                merged_role_ids = sorted(set(current_role_ids) | set(role_ids))
                if set(merged_role_ids) == set(current_role_ids):
                    membership_reports.append(
                        {"project": proj, "action": "unchanged", "role_ids": current_role_ids}
                    )
                elif args.dry_run:
                    membership_reports.append(
                        {"project": proj, "action": "would_update", "role_ids": merged_role_ids}
                    )
                else:
                    admin_client.request(
                        "PUT",
                        f"/memberships/{existing_mem['id']}.json",
                        body={"membership": {"role_ids": merged_role_ids}},
                    )
                    membership_reports.append(
                        {"project": proj, "action": "updated", "role_ids": merged_role_ids}
                    )

        config_written = False
        verified = False
        if not args.dry_run:
            assert api_key is not None and user_id is not None
            payload = {
                "agent": agent,
                "login": login,
                "user_id": user_id,
                "url": admin_client.base_url,
                "api_key": api_key,
                "extended_api": bool(args.extended_api),
            }
            write_profile_config(target_config, payload, force=args.force)
            config_written = True

            agent_probe = RedmineClient(
                base_url=admin_client.base_url,
                api_key=api_key,
                use_extended_api=bool(args.extended_api),
                agent_name=agent,
                config_path=target_config,
            )
            verify_data = agent_probe.request("GET", "/users/current.json") or {}
            verify_user = verify_data.get("user", {})
            if verify_user.get("login") != login or verify_user.get("admin"):
                raise RedmineAPIError(
                    f"Post-provision verification failed for agent '{agent}'.",
                    details={"expected_login": login, "actual_user": _redact_user(verify_user)},
                )
            verified = True

        results.append(
            {
                "agent": agent,
                "login": login,
                "user_id": user_id,
                "mail": mail,
                "action": action,
                "memberships": membership_reports,
                "config_path": str(target_config),
                "config_written": config_written,
                "verified": verified,
            }
        )

    emit(
        {
            "status": "ok",
            "dry_run": bool(args.dry_run),
            "url": admin_client.base_url,
            "roles": resolved_roles,
            "agents": results,
        }
    )


def cmd_admin_agent_list(args: argparse.Namespace) -> None:
    cfg_dir = get_config_dir(args.config_dir)
    entries: list[dict[str, Any]] = []

    if cfg_dir.is_dir():
        for path in sorted(cfg_dir.glob("*.json")):
            mode = oct(stat.S_IMODE(path.stat().st_mode))
            entry: dict[str, Any] = {
                "profile": path.stem,
                "config_path": str(path),
                "mode": mode,
                "is_admin_profile": path.stem == ADMIN_PROFILE_NAME,
            }
            try:
                is_admin = path.stem == ADMIN_PROFILE_NAME
                cfg, _ = load_profile_config(path.stem, config_path=path, is_admin=is_admin)
                entry["url"] = cfg["url"]
                entry["login"] = cfg.get("login")
                entry["user_id"] = cfg.get("user_id")
                entry["extended_api"] = cfg["extended_api"]
                entry["valid"] = True
                if args.verify:
                    probe = RedmineClient(
                        base_url=cfg["url"],
                        api_key=cfg["api_key"],
                        use_extended_api=cfg["extended_api"],
                        agent_name=path.stem,
                        config_path=path,
                    )
                    me = (probe.request("GET", "/users/current.json") or {}).get("user", {})
                    entry["verified"] = True
                    entry["actual_login"] = me.get("login")
                    entry["actual_user_id"] = me.get("id")
                    entry["actual_admin"] = bool(me.get("admin"))
            except RedmineAPIError as exc:
                entry["valid"] = False
                entry["error"] = exc.message
                if args.verify:
                    entry["verified"] = False
            entries.append(entry)

    emit(
        {
            "config_dir": str(cfg_dir),
            "profiles": entries,
            "total_count": len(entries),
        }
    )


def _set_agent_user_status(args: argparse.Namespace, *, target_status: int, action_label: str) -> None:
    admin_client = make_client(args, admin=True)
    cfg_dir = get_config_dir(args.config_dir)
    raw_target = args.target.strip()

    user_id: int | None = None
    login_lookup = raw_target

    candidate_cfg = cfg_dir / f"{raw_target.lower()}.json"
    if raw_target.lower() != ADMIN_PROFILE_NAME and candidate_cfg.is_file():
        try:
            cfg, _ = load_profile_config(raw_target.lower(), config_path=candidate_cfg, is_admin=False)
            if isinstance(cfg.get("user_id"), int):
                user_id = cfg["user_id"]
            if isinstance(cfg.get("login"), str) and cfg["login"].strip():
                login_lookup = cfg["login"].strip()
        except RedmineAPIError:
            pass

    target_user: dict[str, Any] | None = None
    if user_id is not None:
        target_user = (admin_client.request("GET", f"/users/{user_id}.json") or {}).get("user")
    else:
        by_login = _find_all_users_by_login(admin_client)
        target_user = by_login.get(login_lookup.lower())

    if not target_user:
        raise RedmineAPIError(
            f"Redmine user '{raw_target}' not found.",
            hint="Pass a configured agent name (claude, codex, agy) or an exact Redmine login.",
        )

    if target_user.get("admin"):
        raise RedmineAPIError(
            f"Refusing to {action_label} admin Redmine user '{target_user.get('login')}' (id={target_user.get('id')}).",
            hint="Manage administrator accounts through the Redmine web UI.",
        )

    uid = int(target_user["id"])
    admin_client.request("PUT", f"/users/{uid}.json", body={"user": {"status": target_status}})
    after = (admin_client.request("GET", f"/users/{uid}.json") or {}).get("user", {})
    emit(
        {
            "status": "ok",
            "action": action_label,
            "user_id": uid,
            "login": after.get("login", target_user.get("login")),
            "user_status": after.get("status"),
        }
    )


def cmd_admin_agent_lock(args: argparse.Namespace) -> None:
    _set_agent_user_status(args, target_status=3, action_label="locked")


def cmd_admin_agent_unlock(args: argparse.Namespace) -> None:
    _set_agent_user_status(args, target_status=1, action_label="unlocked")


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="redmine.py",
        description="Safe-by-default Redmine REST API & redmine_extended_api CLI (strict per-agent configs).",
    )
    parser.add_argument(
        "--agent",
        help="Explicit agent profile name (e.g. claude, codex, agy). Auto-detected if omitted.",
    )
    parser.add_argument(
        "--config",
        help="Explicit path to a per-agent (or admin) JSON config file.",
    )
    parser.add_argument(
        "--config-dir",
        help="Override config directory (default: ${XDG_CONFIG_HOME:-~/.config}/redmine-skill).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # me
    p_me = sub.add_parser("me", help="Verify auth and return current agent and user details.")
    p_me.set_defaults(func=cmd_me)

    # catalog
    p_cat = sub.add_parser("catalog", help="List Redmine catalogs (auto-paginated where applicable).")
    p_cat.add_argument(
        "resource",
        choices=[
            "projects",
            "statuses",
            "trackers",
            "priorities",
            "roles",
            "custom-fields",
            "categories",
            "memberships",
        ],
    )
    p_cat.add_argument("project", nargs="?", help="Project ID or identifier (for categories/memberships).")
    p_cat.set_defaults(func=cmd_catalog)

    # user
    p_user = sub.add_parser("user", help="User lookup commands.")
    user_sub = p_user.add_subparsers(dest="user_cmd", required=True)
    p_us = user_sub.add_parser("search", help="Search users by name/login/email.")
    p_us.add_argument("query", nargs="?", default=None, help="Filter substring for user name/login/email.")
    p_us.add_argument("--status", type=int, default=None, help="User status (1=active, 2=registered, 3=locked).")
    p_us.add_argument("--group-id", type=int, default=None, help="Filter by group ID.")
    p_us.add_argument("--limit", type=int, default=100, help="Page size (max 100).")
    p_us.add_argument("--offset", type=int, default=0, help="Pagination offset.")
    p_us.set_defaults(func=cmd_user_search)

    # issue
    p_issue = sub.add_parser("issue", help="Read, search, create, update, comment, and transition issues.")
    issue_sub = p_issue.add_subparsers(dest="issue_cmd", required=True)

    p_ig = issue_sub.add_parser("get", help="Fetch a single issue by ID.")
    p_ig.add_argument("issue_id", type=int)
    p_ig.add_argument(
        "--include",
        help="Comma-separated includes (journals,relations,children,attachments,changesets,watchers,allowed_statuses).",
    )
    p_ig.set_defaults(func=cmd_issue_get)

    p_is = issue_sub.add_parser("search", help="Search issues with pagination metadata.")
    p_is.add_argument("--project", help="Project ID or identifier.")
    p_is.add_argument("--status", default="open", help="Status filter: open, closed, '*', or numeric ID.")
    p_is.add_argument("--tracker-id", type=int)
    p_is.add_argument("--assignee", help="Assigned user ID or 'me'.")
    p_is.add_argument("--parent-id", type=int)
    p_is.add_argument("--version-id", type=int)
    p_is.add_argument("--query-id", type=int)
    p_is.add_argument("--sort", help="Sort expression (e.g. updated_on:desc).")
    p_is.add_argument("--include", help="Comma-separated includes (relations,attachments).")
    p_is.add_argument("--limit", type=int, default=25, help="Results per page (1-100, default 25).")
    p_is.add_argument("--offset", type=int, default=0, help="Pagination offset.")
    p_is.add_argument("--all", action="store_true", help="Auto-paginate and return all matching issues.")
    p_is.set_defaults(func=cmd_issue_search)

    p_ic = issue_sub.add_parser("create", help="Create a new issue.")
    p_ic.add_argument("--project", required=True, help="Project ID or identifier.")
    p_ic.add_argument("--subject", required=True)
    p_ic.add_argument("--description")
    p_ic.add_argument("--tracker-id", type=int)
    p_ic.add_argument("--status-id", type=int)
    p_ic.add_argument("--priority-id", type=int)
    p_ic.add_argument("--assignee", type=int)
    p_ic.add_argument("--version", type=int, help="Target version/sprint ID (fixed_version_id).")
    p_ic.add_argument("--parent", type=int, help="Parent issue ID.")
    p_ic.add_argument("--category-id", type=int)
    p_ic.add_argument("--start-date", help="YYYY-MM-DD")
    p_ic.add_argument("--due-date", help="YYYY-MM-DD")
    p_ic.add_argument("--estimated-hours", type=float)
    p_ic.add_argument("--custom-field", action="append", help="Repeatable ID=VALUE (use JSON array for multi-value).")
    p_ic.add_argument("--no-notify", action="store_true", help="Pass notify=false via /extended_api.")
    p_ic.set_defaults(func=cmd_issue_create)

    p_iu = issue_sub.add_parser(
        "update",
        help="Update safe issue metadata (status changes are blocked; use 'issue transition').",
    )
    p_iu.add_argument("issue_id", type=int)
    p_iu.add_argument("--subject")
    p_iu.add_argument("--description")
    p_iu.add_argument("--assignee", help="Assignee user ID or 'none' to unassign.")
    p_iu.add_argument("--version", help="Version/sprint ID or 'none' to clear.")
    p_iu.add_argument("--parent", help="Parent issue ID or 'none' to clear.")
    p_iu.add_argument("--priority-id", type=int)
    p_iu.add_argument("--tracker-id", type=int)
    p_iu.add_argument("--category-id", type=int)
    p_iu.add_argument("--done-ratio", type=int, help="Percent done (0-100).")
    p_iu.add_argument("--start-date", help="YYYY-MM-DD")
    p_iu.add_argument("--due-date", help="YYYY-MM-DD")
    p_iu.add_argument("--estimated-hours", type=float)
    p_iu.add_argument("--notes")
    p_iu.add_argument("--private", action="store_true", help="Mark notes as private.")
    p_iu.add_argument("--custom-field", action="append", help="Repeatable ID=VALUE (use JSON array for multi-value).")
    p_iu.add_argument("--no-notify", action="store_true", help="Pass notify=false via /extended_api.")
    # Hidden guard flags so accidental --status usage yields a clear redirect error
    p_iu.add_argument("--status", help=argparse.SUPPRESS)
    p_iu.add_argument("--status-id", help=argparse.SUPPRESS)
    p_iu.set_defaults(func=cmd_issue_update)

    p_icom = issue_sub.add_parser("comment", help="Add a comment/note to an issue.")
    p_icom.add_argument("issue_id", type=int)
    p_icom.add_argument("--notes", required=True)
    p_icom.add_argument("--private", action="store_true", help="Post as a private note.")
    p_icom.add_argument("--description", help="Optional updated description.")
    p_icom.add_argument("--custom-field", action="append", help="Repeatable ID=VALUE.")
    p_icom.add_argument("--no-notify", action="store_true", help="Pass notify=false via /extended_api.")
    p_icom.set_defaults(func=cmd_issue_comment)

    p_it = issue_sub.add_parser(
        "transition",
        help="Safely transition issue status with allowed_statuses check and post-PUT verification.",
    )
    p_it.add_argument("issue_id", type=int)
    p_it.add_argument("--status", required=True, help="Target status ID or case-insensitive status name.")
    p_it.add_argument("--notes")
    p_it.add_argument("--private", action="store_true", help="Mark notes as private.")
    p_it.add_argument("--assignee", help="Assignee user ID or 'none' to unassign.")
    p_it.add_argument("--custom-field", action="append", help="Repeatable ID=VALUE.")
    p_it.add_argument("--no-notify", action="store_true", help="Pass notify=false via /extended_api.")
    p_it.add_argument("--dry-run", action="store_true", help="Validate transition without mutating Redmine.")
    p_it.set_defaults(func=cmd_issue_transition)

    # wiki
    p_wiki = sub.add_parser("wiki", help="Read and update project wiki pages (with optimistic locking).")
    wiki_sub = p_wiki.add_subparsers(dest="wiki_cmd", required=True)

    p_wl = wiki_sub.add_parser("list", help="List wiki pages for a project.")
    p_wl.add_argument("project")
    p_wl.set_defaults(func=cmd_wiki_list)

    p_wg = wiki_sub.add_parser("get", help="Fetch a wiki page.")
    p_wg.add_argument("project")
    p_wg.add_argument("title")
    p_wg.add_argument("--version", type=int, help="Optional historical page version.")
    p_wg.add_argument("--include", help="Optional include (e.g. attachments).")
    p_wg.set_defaults(func=cmd_wiki_get)

    p_wp = wiki_sub.add_parser("put", help="Create or update a wiki page with optimistic version locking.")
    p_wp.add_argument("project")
    p_wp.add_argument("title")
    p_wp.add_argument("--text", help="Inline wiki page content.")
    p_wp.add_argument("--file", help="Path to file containing wiki page content.")
    p_wp.add_argument("--parent", help="Optional parent wiki page title.")
    p_wp.add_argument("--comment", help="Edit summary comment.")
    p_wp.add_argument("--force", action="store_true", help="Skip fetching current version (bypass optimistic lock).")
    p_wp.add_argument("--no-notify", action="store_true", help="Pass notify=false via /extended_api.")
    p_wp.set_defaults(func=cmd_wiki_put)

    # version
    p_ver = sub.add_parser("version", help="Manage project versions/sprints.")
    ver_sub = p_ver.add_subparsers(dest="version_cmd", required=True)

    p_vl = ver_sub.add_parser("list", help="List versions for a project.")
    p_vl.add_argument("project")
    p_vl.set_defaults(func=cmd_version_list)

    p_vg = ver_sub.add_parser("get", help="Fetch a version by ID.")
    p_vg.add_argument("version_id", type=int)
    p_vg.set_defaults(func=cmd_version_get)

    p_vc = ver_sub.add_parser("create", help="Create a new project version.")
    p_vc.add_argument("project")
    p_vc.add_argument("--name", required=True)
    p_vc.add_argument("--description")
    p_vc.add_argument("--status", choices=["open", "locked", "closed"])
    p_vc.add_argument("--due-date", help="YYYY-MM-DD")
    p_vc.add_argument("--sharing", choices=["none", "descendants", "hierarchy", "tree", "system"])
    p_vc.add_argument("--wiki", help="Linked wiki page title.")
    p_vc.set_defaults(func=cmd_version_create)

    p_vu = ver_sub.add_parser("update", help="Update an existing version.")
    p_vu.add_argument("version_id", type=int)
    p_vu.add_argument("--name")
    p_vu.add_argument("--description")
    p_vu.add_argument("--status", choices=["open", "locked", "closed"])
    p_vu.add_argument("--due-date", help="YYYY-MM-DD")
    p_vu.add_argument("--sharing", choices=["none", "descendants", "hierarchy", "tree", "system"])
    p_vu.add_argument("--wiki", help="Linked wiki page title.")
    p_vu.set_defaults(func=cmd_version_update)

    # relation
    p_rel = sub.add_parser("relation", help="List, create, and remove issue relations.")
    rel_sub = p_rel.add_subparsers(dest="relation_cmd", required=True)

    p_rl = rel_sub.add_parser("list", help="List relations for an issue.")
    p_rl.add_argument("issue_id", type=int)
    p_rl.set_defaults(func=cmd_relation_list)

    p_rc = rel_sub.add_parser("create", help="Create a relation between issues.")
    p_rc.add_argument("issue_id", type=int)
    p_rc.add_argument("--to", type=int, required=True, help="Target issue_to_id.")
    p_rc.add_argument(
        "--type",
        required=True,
        choices=[
            "relates",
            "duplicates",
            "duplicated",
            "blocks",
            "blocked",
            "precedes",
            "follows",
            "copied_to",
            "copied_from",
        ],
    )
    p_rc.add_argument("--delay", type=int, help="Delay in days (for precedes/follows).")
    p_rc.set_defaults(func=cmd_relation_create)

    p_rd = rel_sub.add_parser("delete", help="Delete an issue relation by relation ID.")
    p_rd.add_argument("relation_id", type=int)
    p_rd.set_defaults(func=cmd_relation_delete)

    # admin (config bootstrap, agent user management, and /extended_api)
    p_admin = sub.add_parser(
        "admin",
        help="Admin bootstrap, per-agent user provisioning, and /extended_api requests (no DELETE).",
    )
    admin_sub = p_admin.add_subparsers(dest="admin_cmd", required=True)

    p_ai = admin_sub.add_parser(
        "init",
        help="Initialize ~/.config/redmine-skill/admin.json (0600) from stdin and verify admin access.",
    )
    p_ai.add_argument("--url", required=True, help="Base URL of your Redmine instance.")
    p_ai.add_argument("--api-key-stdin", action="store_true", help="Read admin API key from stdin.")
    p_ai.add_argument("--extended-api", action="store_true", help="Enable extended_api in admin.json.")
    p_ai.add_argument("--force", action="store_true", help="Overwrite existing admin.json.")
    p_ai.set_defaults(func=cmd_admin_init)

    p_ar = admin_sub.add_parser(
        "request",
        help="Send a GET/POST/PUT/PATCH request to /extended_api/<path> using admin.json.",
    )
    p_ar.add_argument("method", choices=["GET", "POST", "PUT", "PATCH"])
    p_ar.add_argument("path", help="API path (e.g. /trackers.json or /custom_fields.json).")
    p_ar.add_argument("--data", help="JSON request body string.")
    p_ar.add_argument("--file", help="Path to JSON request body file.")
    p_ar.add_argument("--param", action="append", help="Repeatable query parameter KEY=VALUE.")
    p_ar.add_argument("--no-notify", action="store_true", help="Append notify=false to query params.")
    p_ar.set_defaults(func=cmd_admin_request)

    p_aa = admin_sub.add_parser("agent", help="Provision and manage independent per-agent Redmine users.")
    agent_sub = p_aa.add_subparsers(dest="admin_agent_cmd", required=True)

    p_aap = agent_sub.add_parser(
        "provision",
        help="Idempotently create/sync non-admin Redmine bot users and write 0600 per-agent configs.",
    )
    p_aap.add_argument(
        "agents",
        nargs="+",
        help="One or more agent profile names to provision (e.g. claude codex agy).",
    )
    p_aap.add_argument("--login-prefix", default="", help="Optional prefix for Redmine login names.")
    p_aap.add_argument("--lastname", default="Agent", help="Redmine lastname for newly created users.")
    p_aap.add_argument(
        "--mail-domain",
        default="invalid.example",
        help="Email domain for newly created bot users (default: invalid.example).",
    )
    p_aap.add_argument(
        "--project",
        action="append",
        help="Repeatable project ID or identifier to grant membership in (requires --role).",
    )
    p_aap.add_argument(
        "--role",
        action="append",
        help="Repeatable role ID or name to assign on --project memberships.",
    )
    p_aap.add_argument(
        "--extended-api",
        action="store_true",
        help="Set extended_api=true in written per-agent config files.",
    )
    p_aap.add_argument("--force", action="store_true", help="Overwrite existing per-agent config files.")
    p_aap.add_argument("--dry-run", action="store_true", help="Preview changes without mutating Redmine or files.")
    p_aap.set_defaults(func=cmd_admin_agent_provision)

    p_aal = agent_sub.add_parser("list", help="List configured agent profiles in config-dir.")
    p_aal.add_argument("--verify", action="store_true", help="Verify each profile live via GET /users/current.json.")
    p_aal.set_defaults(func=cmd_admin_agent_list)

    p_aalock = agent_sub.add_parser("lock", help="Lock (disable) a non-admin agent user in Redmine.")
    p_aalock.add_argument("target", help="Agent profile name (e.g. claude) or Redmine login.")
    p_aalock.set_defaults(func=cmd_admin_agent_lock)

    p_aaunlock = agent_sub.add_parser("unlock", help="Unlock (re-enable) a non-admin agent user in Redmine.")
    p_aaunlock.add_argument("target", help="Agent profile name (e.g. claude) or Redmine login.")
    p_aaunlock.set_defaults(func=cmd_admin_agent_unlock)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except RedmineAPIError as exc:
        print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
