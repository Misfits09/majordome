"""Every change a person makes to what the organization holds leaves an audit record.

One list, one writer: a state-changing route is either in :data:`AUDITED`, and a successful call
is recorded here unless the route already recorded one of that type with more to say, or in
:data:`NOT_AUDITED` with the reason. A test fails for a route in neither. A record names who,
which route, the ids involved and the fields sent: never a value, so no token, secret or text.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.auth.access import _get_request_identity
from api.services.audit import AuditService, recording_events

logger = logging.getLogger(__name__)

_MAX_FIELDS = 40
_MAX_ID_CHARS = 200
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,59}")


@dataclass(frozen=True)
class Action:
    event_type: str
    summary: str
    # Recorded only when the request names one of these fields.
    only_fields: frozenset[str] = frozenset()


def _rows(event_type: str, *routes: tuple[str, str]) -> dict[tuple[str, str], Action]:
    """``routes`` as ``("POST /path", "what happened")``, all of one event type."""
    rows: dict[tuple[str, str], Action] = {}
    for route, summary in routes:
        method, path = route.split(" ", 1)
        rows[(method, path)] = Action(event_type, summary)
    return rows


_SHARING = frozenset({"is_shared", "collaborators"})
_SESSION = "/v1/sessions/{session_id}"

AUDITED: dict[tuple[str, str], Action] = {
    # Sessions: what ends one, and who else gets to see it.
    ("PATCH", _SESSION): Action("session.shared", "session sharing changed", _SHARING),
    **_rows(
        "session.shared",
        (f"POST {_SESSION}/share", "session sharing changed"),
    ),
    **_rows(
        "settings_change",
        (f"PUT {_SESSION}/sharing", "session sharing changed"),
        (f"POST {_SESSION}/sharing/link", "public link created"),
        (f"DELETE {_SESSION}/sharing/link", "public link revoked"),
    ),
    **_rows(
        "session.deleted",
        (f"DELETE {_SESSION}", "session deleted"),
        ("POST /v1/sessions/cleanup", "old sessions cleaned up"),
        ("POST /v1/sessions/reset", "all sessions deleted"),
    ),
    **_rows(
        "approval_rule.revoked",
        (f"DELETE {_SESSION}/approval-rules/{{rule_id}}", "remembered approval revoked"),
        ("DELETE /v1/approval-rules/{rule_id}", "remembered approval revoked"),
    ),
    # Agents, roles, skills, knowledge, templates and repository setups.
    **_rows(
        "agent.saved",
        ("POST /v1/agents", "agent saved"),
    ),
    **_rows("agent.deleted", ("DELETE /v1/agents/{persona_id}", "agent deleted")),
    **_rows("settings_change", ("PUT /v1/agents/{persona_id}/access", "agent access changed")),
    **_rows("subagent_role.saved", ("PUT /v1/subagents/{subagent_id}", "subagent role saved")),
    **_rows(
        "subagent_role.deleted",
        ("DELETE /v1/subagents/{subagent_id}", "subagent role deleted"),
    ),
    **_rows(
        "skill.created",
        ("POST /v1/skills", "skill saved"),
        ("POST /v1/skills/import", "skill imported"),
    ),
    **_rows("skill.deleted", ("DELETE /v1/skills/{skill_id}", "skill deleted")),
    **_rows(
        "skill.restored",
        ("POST /v1/skills/{skill_id}/versions/{version_id}/restore", "skill version restored"),
    ),
    **_rows(
        "external_source.change_proposed",
        ("POST /v1/skills/{skill_id}/change-request", "skill change proposed"),
    ),
    **_rows(
        "knowledge.changed",
        ("POST /v1/knowledge/bases", "knowledge base created"),
        ("PATCH /v1/knowledge/bases/{kb_id}", "knowledge base updated"),
        ("DELETE /v1/knowledge/bases/{kb_id}", "knowledge base deleted"),
        ("POST /v1/knowledge/bases/{kb_id}/documents", "document added to a knowledge base"),
        ("POST /v1/knowledge/bases/{kb_id}/import", "documents imported into a knowledge base"),
    ),
    **_rows(
        "template.changed",
        ("POST /v1/templates", "session template created"),
        ("PUT /v1/templates/{template_id}", "session template updated"),
        ("DELETE /v1/templates/{template_id}", "session template deleted"),
    ),
    **_rows(
        "repository_setup.changed",
        ("POST /v1/repository-setups", "repository setup saved"),
        ("DELETE /v1/repository-setups/{setup_id}", "repository setup deleted"),
    ),
    **_rows("external_source.created", ("POST /v1/external-sources", "source added")),
    **_rows("external_source.updated", ("PUT /v1/external-sources/{source_id}", "source changed")),
    **_rows(
        "external_source.deleted",
        ("DELETE /v1/external-sources/{source_id}", "source removed"),
    ),
    **_rows(
        "external_source.synced",
        ("POST /v1/external-sources/{source_id}/sync", "source synced"),
    ),
    **_rows(
        "external_source.imported",
        ("POST /v1/external-sources/{source_id}/import", "source entries imported"),
    ),
    **_rows("proposal.approved", ("POST /v1/proposals/{proposal_id}/approve", "approved")),
    **_rows("proposal.rejected", ("POST /v1/proposals/{proposal_id}/reject", "rejected")),
    **_rows("approval_decision", ("POST /v1/memories/{memory_id}/approve", "memory approved")),
    # MCP servers.
    **_rows("mcp_server.added", ("POST /v1/mcp/servers", "MCP server saved")),
    **_rows("mcp_server.removed", ("DELETE /v1/mcp/servers/{server_id}", "MCP server removed")),
    **_rows(
        "settings_change",
        ("POST /v1/mcp/servers/{server_id}/tools/accept", "MCP tool changes accepted"),
    ),
    # Missions and their runs.
    **_rows("mission.created", ("POST /v1/missions", "mission created")),
    **_rows(
        "mission.updated",
        ("PUT /v1/missions/{mission_id}", "mission changed"),
        ("PATCH /v1/missions/{mission_id}", "mission changed"),
    ),
    **_rows("mission.deleted", ("DELETE /v1/missions/{mission_id}", "mission deleted")),
    **_rows(
        "mission.secret_rotated",
        ("POST /v1/missions/{mission_id}/secrets/{which}", "mission secret rotated"),
    ),
    **_rows(
        "mission.run_started",
        ("POST /v1/missions/{mission_id}/run", "mission run by hand"),
        ("POST /v1/missions/{mission_id}/runs/{run_id}/rerun", "mission run again"),
    ),
    **_rows(
        "mission.run_cancelled",
        ("POST /v1/missions/{mission_id}/runs/{run_id}/cancel", "mission run cancelled"),
    ),
    # Slack.
    **_rows("slack_bot.created", ("POST /v1/admin/slack/bots", "Slack bot added")),
    **_rows("slack_bot.updated", ("PUT /v1/admin/slack/bots/{bot_id}", "Slack bot changed")),
    **_rows("slack_bot.deleted", ("DELETE /v1/admin/slack/bots/{bot_id}", "Slack bot deleted")),
    **_rows("slack_workspace.bound", ("PUT /v1/admin/slack/workspace", "Slack workspace bound")),
    **_rows(
        "slack_workspace.unbound",
        ("DELETE /v1/admin/slack/workspace", "Slack workspace unbound"),
    ),
    **_rows(
        "settings_change",
        ("DELETE /v1/missions/{mission_id}/slack-bindings/{channel}", "channel unbound"),
    ),
    # Teams, webhooks and the rest of administration.
    **_rows("team.created", ("POST /v1/teams", "team created")),
    **_rows(
        "team.updated",
        ("PATCH /v1/teams/{team_id}", "team changed"),
        ("PUT /v1/teams/{team_id}/settings/{domain}", "team settings changed"),
    ),
    **_rows("team.deleted", ("DELETE /v1/teams/{team_id}", "team deleted")),
    **_rows(
        "team.member_changed",
        ("PUT /v1/teams/{team_id}/members/{user_id}", "team member added or changed"),
        ("DELETE /v1/teams/{team_id}/members/{user_id}", "team member removed"),
    ),
    **_rows("webhook.created", ("POST /v1/admin/webhooks", "webhook added")),
    **_rows("webhook.updated", ("PATCH /v1/admin/webhooks/{webhook_id}", "webhook changed")),
    **_rows("webhook.deleted", ("DELETE /v1/admin/webhooks/{webhook_id}", "webhook deleted")),
    **_rows(
        "webhook.secret_rotated",
        ("POST /v1/admin/webhooks/{webhook_id}/secret", "webhook secret rotated"),
    ),
    **_rows("webhook.tested", ("POST /v1/admin/webhooks/{webhook_id}/test", "webhook tested")),
    **_rows(
        "webhook.delivery_resent",
        (
            "POST /v1/admin/webhooks/{webhook_id}/deliveries/{delivery_id}/resend",
            "webhook delivery sent again",
        ),
    ),
    **_rows(
        "settings_change",
        ("PATCH /v1/organization", "organization renamed"),
        ("POST /v1/admin/invites", "invitation created"),
        ("DELETE /v1/admin/invites/{invite_id}", "invitation withdrawn"),
        ("POST /v1/invites/accept", "invitation accepted"),
        ("PATCH /v1/admin/users/{user_id}", "member changed"),
        ("DELETE /v1/admin/users/{user_id}", "member removed"),
        ("PUT /v1/admin/identity-provider/group-mappings", "identity provider group mapped"),
        (
            "DELETE /v1/admin/identity-provider/group-mappings/{mapping_id}",
            "identity provider group mapping deleted",
        ),
        ("PUT /v1/settings/{domain}", "personal settings changed"),
        ("DELETE /v1/settings/{domain}", "personal settings reset"),
        ("DELETE /v1/settings/{domain}/{key}", "personal setting reset"),
        ("PUT /v1/admin/settings/{domain}", "organization settings changed"),
        ("POST /v1/admin/sandboxes", "sandbox type added"),
        ("PATCH /v1/admin/sandboxes/{sandbox_id}", "sandbox type changed"),
        ("DELETE /v1/admin/sandboxes/{sandbox_id}", "sandbox type deleted"),
        ("POST /v1/teams/{team_id}/sandboxes", "team sandbox type added"),
        ("PATCH /v1/teams/{team_id}/sandboxes/{sandbox_id}", "team sandbox type changed"),
        ("DELETE /v1/teams/{team_id}/sandboxes/{sandbox_id}", "team sandbox type deleted"),
        ("POST /v1/admin/spend-limits", "spend limit added"),
        ("PATCH /v1/admin/spend-limits/{limit_id}", "spend limit changed"),
        ("DELETE /v1/admin/spend-limits/{limit_id}", "spend limit deleted"),
        ("POST /v1/teams/{team_id}/spend-limits", "team spend limit added"),
        ("PATCH /v1/teams/{team_id}/spend-limits/{limit_id}", "team spend limit changed"),
        ("DELETE /v1/teams/{team_id}/spend-limits/{limit_id}", "team spend limit deleted"),
    ),
    **_rows(
        "ownership.moved",
        ("POST /v1/credentials/{credential_id}/move", "credential moved"),
        ("POST /v1/sandboxes/{sandbox_id}/move", "sandbox type moved"),
        ("POST /v1/admin/former-members/{user_id}/transfer", "former member's work handed over"),
    ),
    # Credentials, accounts and runners.
    **_rows(
        "credential_change",
        ("POST /v1/admin/users", "local account created"),
        ("POST /v1/admin/users/{user_id}/reset-password", "password reset"),
        ("POST /api/auth/local/password", "password changed"),
        ("POST /api/auth/logout-everywhere", "signed out everywhere"),
        ("POST /v1/user/api-tokens", "API token created"),
        ("POST /v1/admin/identity-provider/scim-tokens", "SCIM token created"),
        ("DELETE /v1/admin/identity-provider/scim-tokens/{token_id}", "SCIM token revoked"),
        ("DELETE /v1/user/api-tokens/{token_id}", "API token revoked"),
        ("POST /v1/admin/api-tokens", "API token created"),
        ("DELETE /v1/admin/api-tokens/{token_id}", "API token revoked"),
        ("POST /v1/user/credentials", "model key added"),
        ("PATCH /v1/user/credentials/{credential_id}", "model key changed"),
        ("POST /v1/user/credentials/{credential_id}/rotate", "model key rotated"),
        ("DELETE /v1/user/credentials/{credential_id}", "model key deleted"),
        ("POST /v1/admin/credentials", "model key added"),
        ("PATCH /v1/admin/credentials/{credential_id}", "model key changed"),
        ("POST /v1/admin/credentials/{credential_id}/rotate", "model key rotated"),
        ("DELETE /v1/admin/credentials/{credential_id}", "model key deleted"),
        ("POST /v1/teams/{team_id}/credentials", "team model key added"),
        ("PATCH /v1/teams/{team_id}/credentials/{credential_id}", "team model key changed"),
        ("POST /v1/teams/{team_id}/credentials/{credential_id}/rotate", "team model key rotated"),
        ("DELETE /v1/teams/{team_id}/credentials/{credential_id}", "team model key deleted"),
        ("PUT /v1/user/credentials/gitlab", "GitLab token saved"),
        ("DELETE /v1/user/credentials/gitlab", "GitLab token removed"),
        ("PUT /v1/user/credentials/bitbucket", "Bitbucket token saved"),
        ("DELETE /v1/user/credentials/bitbucket", "Bitbucket token removed"),
        ("POST /v1/user/credentials/github/link", "GitHub account linked"),
        ("POST /v1/user/credentials/github/pat", "GitHub token saved"),
        ("DELETE /v1/user/credentials/github", "GitHub account unlinked"),
        ("PUT /v1/user/git-signing", "signing key imported"),
        ("DELETE /v1/user/git-signing", "signing key removed"),
        ("DELETE /v1/admin/github/installations/{installation_id}", "GitHub App removed"),
        ("PUT /v1/mcp/servers/{server_id}/env", "own MCP server values saved"),
        ("DELETE /v1/chat/accounts/{platform}", "chat account unlinked"),
        ("DELETE /v1/slack/connection", "Slack account disconnected"),
        ("POST /admin/webhook-secret", "inbound webhook secret set"),
        ("DELETE /admin/webhook-secret", "inbound webhook secret removed"),
    ),
    **_rows(
        "harness.change",
        ("POST /v1/harness/subscriptions", "subscription added"),
        ("POST /v1/harness/subscriptions/{item_id}/accept-terms", "subscription terms accepted"),
        ("DELETE /v1/harness/subscriptions/{item_id}", "subscription removed"),
        ("POST /v1/harness/runners", "runner added"),
        ("DELETE /v1/harness/runners/{runner_id}", "runner removed"),
    ),
}

_WORK = "work inside a session, kept in its transcript"
_READS = "changes nothing that is kept"
_OUTSIDE = "a delivery from another system, not a person's change"
_SIGN_IN = "sign-in events are recorded by sign-in itself"

NOT_AUDITED: dict[tuple[str, str], str] = {
    # No member calls these, so there is no caller to name here.
    **{
        (method, f"/v1/scim/v2/{path}"): "recorded by the service, as the identity provider"
        for method, paths in {
            "POST": ("Users", "Groups"),
            **dict.fromkeys(("PUT", "PATCH", "DELETE"), ("Users/{user_id}", "Groups/{group_id}")),
        }.items()
        for path in paths
    },
    **{
        ("POST", f"{_SESSION}/{path}"): _WORK
        for path in (
            "attachments",
            "changes/revert",
            "changes/revert-hunk",
            "checkpoints",
            "checkpoints/rewind",
            "fork",
            "goals/cancel",
            "waits/{wait_id}/cancel",
            "compact",
            "plan/decision",
            "preview",
            "processes/{process_id}/stop",
            "rewind",
            "git/commit",
            "git/push",
            "git/pull-request",
            "turns",
            "questions/{question_id}",
            "approvals/{action_id}",
            "snapshots",
            "snapshots/{snapshot_id}/restore",
        )
    },
    ("DELETE", f"{_SESSION}/snapshots/{{snapshot_id}}"): _WORK,
    ("DELETE", f"{_SESSION}/turns"): _WORK,
    ("DELETE", f"{_SESSION}/queued-messages/{{message_id}}"): _WORK,
    ("DELETE", f"{_SESSION}/background-subagents"): _WORK,
    ("PUT", f"{_SESSION}/feedback"): _WORK,
    ("PUT", f"{_SESSION}/workspace/file"): _WORK,
    ("PATCH", f"{_SESSION}/flags"): "a member's own pins and archive",
    ("POST", "/v1/sessions"): "starting a session changes nothing anyone else holds; one "
    "started already shared records itself",
    ("POST", "/v1/templates/{template_id}/start"): "starts a session",
    **{
        (method, "/v1/preview/{token}/{path:path}"): "requests to the previewed program"
        for method in ("POST", "PUT", "PATCH", "DELETE")
    },
    **{
        ("POST", path): _READS
        for path in (
            "/v1/agents/lint",
            "/v1/skills/parse",
            "/v1/missions/validate",
            "/v1/mcp/servers/validate",
            "/v1/mcp/servers/{server_id}/probe",
            "/v1/knowledge/bases/{kb_id}/query",
            "/v1/ownership/preview",
            "/v1/tools/loading-preview",
            "/v1/remote-images",
            "/v1/user/credentials/github/test",
            "/v1/slack/test",
            "/v1/admin/slack/bots/{bot_id}/test",
            "/v1/admin/slack/bots/{bot_id}/router/try",
        )
    },
    **{
        ("POST", path): "starts a sign-in with a provider; what it connects is recorded"
        for path in (
            "/v1/mcp/servers/{server_id}/oauth/authorize",
            "/v1/credentials/oauth/{provider}/start",
            "/v1/slack/connect/start",
            "/v1/chat/link-codes",
        )
    },
    **{
        ("POST", f"/v1/git/{path}"): "the git gateway records each repository it serves"
        for path in (
            "{repository_path:path}/git-upload-pack",
            "{repository_path:path}/git-receive-pack",
            "gitlab/{repository_path:path}/git-upload-pack",
            "gitlab/{repository_path:path}/git-receive-pack",
            "bitbucket/{repository_path:path}/git-upload-pack",
            "bitbucket/{repository_path:path}/git-receive-pack",
        )
    },
    **{
        ("POST", path): _OUTSIDE
        for path in (
            "/webhooks/github",
            "/webhooks/gitlab",
            "/webhooks/bitbucket",
            "/webhooks/jira",
            "/webhooks/linear",
            "/webhooks/{kind}/{org_id}",
            "/v1/webhooks/missions/{org_id}/{mission_id}",
            "/v1/webhooks/missions/{org_id}/{mission_id}/{url_secret}",
            "/v1/live/missions/{org_id}/{mission_id}",
            "/v1/live/missions/{org_id}/{mission_id}/{url_secret}",
            "/v1/chat/teams/messages",
        )
    },
    ("POST", "/api/auth/local/login"): _SIGN_IN,
    ("POST", "/api/auth/logout"): _SIGN_IN,
    ("POST", "/api/auth/invitations/accept"): _SIGN_IN,
    ("POST", "/api/auth/invitations/lookup"): _READS,
    ("POST", "/api/auth/dev-login"): _SIGN_IN,
    ("POST", "/v1/auth/switch-org"): _SIGN_IN,
    ("DELETE", "/v1/memories/{memory_id}"): "an organization memory's removal records itself; "
    "a personal one is its member's own",
    ("POST", "/v1/drain"): "the platform's own shutdown signal",
    ("POST", "/v1/dev/sessions/{session_id}/transcript"): "test support, off in production",
    ("POST", "/v1/dev/agents/{agent_id}/proposals"): "test support, off in production",
}


def _action(scope: Scope) -> Action | None:
    """What a call of the route matched for this request is recorded as, if it is."""
    return AUDITED.get((scope["method"], getattr(scope.get("route"), "path", "")))


def _sent_fields(route: Any, raw: bytes) -> list[str]:
    """The names of the fields a JSON body sent: those its model declares, or, for a free
    object, those that look like names."""
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        return []
    if not isinstance(body, Mapping):
        return []
    body_field = getattr(route, "body_field", None)
    model = getattr(getattr(body_field, "field_info", None), "annotation", None)
    if isinstance(model, type) and issubclass(model, BaseModel) and model.model_fields:
        declared = {*model.model_fields, *(f.alias for f in model.model_fields.values() if f.alias)}
        names = [name for name in body if name in declared]
    else:
        names = [name for name in body if _FIELD_NAME.fullmatch(name)]
    return sorted(names)[:_MAX_FIELDS]


def _ids(raw: bytes) -> dict[str, str]:
    """The ids a JSON answer names, so a record of a creation says what was created."""
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        return {}
    if not isinstance(body, Mapping):
        return {}
    return {
        key: value[:_MAX_ID_CHARS]
        for key, value in body.items()
        if isinstance(value, str) and value and (key == "id" or key.endswith("_id"))
    }


async def _record(scope: Scope, action: Action, fields: list[str], answer: bytes) -> None:
    request = Request(scope)
    try:
        org_id, user_id, _roles = _get_request_identity(request)
    except Exception:  # an unauthenticated route has nobody to name
        logger.warning("No identity to audit %s %s", scope["method"], scope["path"])
        return
    params = {k: str(v)[:_MAX_ID_CHARS] for k, v in scope.get("path_params", {}).items()}
    app = scope.get("app")
    await AuditService(getattr(getattr(app, "state", None), "db_manager", None)).record(
        action.event_type,
        org_id=org_id,
        actor_user_id=user_id,
        session_id=params.get("session_id"),
        result_summary=action.summary,
        metadata={**_ids(answer), **params, **({"fields": fields} if fields else {})},
    )


class AuditTrail:
    """Record each successful call of an :data:`AUDITED` route, before its answer leaves."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        sent: list[bytes] = []
        held: list[Message] = []
        action: Action | None = None

        async def keep_body() -> Message:
            message = await receive()
            # An audited route's body is kept whole (the application holds it anyway): a part
            # would not parse, and a request padded past it would name no field and go
            # unrecorded. The route is matched before it reads its body.
            if message["type"] == "http.request" and _action(scope):
                sent.append(message.get("body", b""))
            return message

        async def record_then_send(message: Message) -> None:
            nonlocal action
            if message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                action = _action(scope)
            if action is None:
                await send(message)
                return
            held.append(message)
            if message["type"] != "http.response.body":
                return
            if message.get("more_body", False):
                return
            fields = _sent_fields(scope.get("route"), b"".join(sent))
            wanted = not action.only_fields or action.only_fields.intersection(fields)
            if wanted and action.event_type not in recorded:
                answer = b"".join(waiting.get("body", b"") for waiting in held)
                await _record(scope, action, fields, answer)
            for waiting in held:
                await send(waiting)

        with recording_events() as recorded:
            await self.app(scope, keep_body, record_then_send)
