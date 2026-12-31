---
title: REST API
description: Every endpoint the Majordome API serves, generated from its OpenAPI schema.
---

Every endpoint below is generated from the API's own OpenAPI schema, so it is always the
current surface. The machine-readable schema is [`openapi.json`](/api/openapi.json); a running
API also serves interactive documentation at `/docs` and `/redoc`.

**Authentication.** Browsers use the session cookie set at sign-in; programmatic clients send
`Authorization: Bearer <token>` with a personal API token (`POST /v1/user/api-tokens`), or a guest token for a client without an account (`POST /v1/admin/api-tokens`). Every endpoint is scoped to the caller's organization.
Endpoints under `/v1/admin` need an administrator; a *read-only* member can read but not change
sessions. Errors are JSON `{"detail": ...}` with the usual HTTP status codes (`401` not signed
in, `403` not allowed, `404` not found or not yours, `422` invalid input).

For live updates use the [WebSocket protocol](/api/websocket).

## Admin · Users

### `GET /v1/admin/former-members`

The people removed from the organization, the latest first (admin/owner only).

**Responses:** `200`

### `GET /v1/admin/former-members/{user_id}`

What a removed person left, with their agents' instructions (admin/owner only). Any of the
sessions opens like another one.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/former-members/{user_id}/transfer`

Give a removed person's sessions and objects to a member (admin/owner only). Their missions
stay paused, their keys were deleted and their personal memories go to nobody.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| to_user_id | string | yes | The member who gets everything |

**Responses:** `200`

### `GET /v1/admin/identity-provider`

What the identity provider's groups give here, and how it provisions people (admin/owner
only).

**Responses:** `200`

### `PUT /v1/admin/identity-provider/group-mappings`

Say what a group gives: a role in the organization, or a place in one team (admin/owner
only; an owner, for the owner role).

It replaces what the group gave there, and applies at once to the people who follow their
groups. People whose role was set by hand keep it.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| group | string | yes | The group, exactly as the provider names it |
| role | `owner` / `admin` / `member` / `viewer` | no |  |
| team_id | string | no |  |
| team_role | `admin` / `member` | no |  |

**Responses:** `200`

### `DELETE /v1/admin/identity-provider/group-mappings/{mapping_id}`

Take back what a group gives (admin/owner only; an owner, for the owner role).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mapping_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/identity-provider/scim-tokens`

Make a token for the identity provider to provision this organization's people with. Only
an owner may, since it can remove anyone. It does not expire: revoke it to replace it.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes | Such as the provider's name |

**Responses:** `201`

### `DELETE /v1/admin/identity-provider/scim-tokens/{token_id}`

Revoke a token: the provider is refused at once. The people it provisioned stay as they
are (admin/owner only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| token_id | path | yes | string |

**Responses:** `200`

### `GET /v1/admin/users`

List the organization's members (admin/owner only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| q | query | no | string |
| role | query | no | string |
| limit | query | no | integer |

**Responses:** `200`

### `POST /v1/admin/users`

Create a password-login member with a one-time temporary password (admin/owner only).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| email | string | yes |  |
| name | string | yes |  |
| role | string | no |  |

**Responses:** `200`

### `PATCH /v1/admin/users/{user_id}`

Change a member's role, or let their identity provider groups decide it and their teams
(admin/owner only). Applies to their open sessions within 15 seconds.

A role set here is set by hand: groups change neither it nor their teams any more.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| role | string | no | One of owner \| admin \| member \| viewer; set by hand, groups change it no more |
| follows_groups | boolean | no | Let their groups at the identity provider decide from now on |

**Responses:** `200`

### `DELETE /v1/admin/users/{user_id}`

Remove a member from the organization (admin/owner only; an owner, by an owner).

Their sign-ins, API tokens, keys, connected accounts and runners stop working at once, their
personal missions are paused and their work is stopped. Their sessions, agents and other
objects are kept: see ``/v1/admin/former-members``. They come back only by an invitation.
Refused (409) for yourself and for the last owner or administrator.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/users/{user_id}/reset-password`

Issue a new one-time password for a member and unlock their account (admin/owner only).

Refused (409) for a person who also belongs to another organization: one password opens them all.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `200`

## Administration

### `GET /v1/admin/setup-health`

A provider key and a default model it can call, embeddings, web search, the GitHub App,
and the sandbox images (administrators).

**Responses:** `200`

## Agents

### `GET /v1/agents`

The agents the caller may use: built-in, the organization's (per their access grants)
and the caller's own. Administrators also see disabled organization agents.

**Responses:** `200`

### `POST /v1/agents`

Create or update a custom agent owned by the caller, one of their teams or the
organization; changing the owner moves it (the caller manages both sides).

A non-administrator who does not name a scope gets a personal persona. The returned
persona carries the stored id, which can differ from the proposed one.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | yes | Unique persona identifier |
| name | string | yes | Display name of persona |
| role_title | string | yes | Role title |
| description | string | no | Detailed persona description |
| system_prompt | string | yes | Agent system prompt / instructions |
| model | string | no | Model ID; empty inherits the user/org default |
| whitelisted_tools | list of string | no | List of allowed tool names |
| skill_ids | list of string | no | Attached custom skill IDs |
| knowledge_base_ids | list of string | no | Attached knowledge base IDs |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| user_id | string | no | Owner user ID for personal agents |
| team_id | string | no | Owning team for team objects |
| built_in | boolean | no | Shipped with the platform; an administrator can edit it for the organization |
| customized | boolean | no | A built-in agent whose organization edit is in effect (it can be reset) |
| enabled | boolean | no | Whether this agent persona is enabled and selectable in the cockpit/sessions |
| icon | string | no | Avatar/icon key |
| sandbox_id | string | no | Sandbox type the agent's sessions start in when their creator picks none; empty uses the organization's default |
| temperature | number | no | Sampling temperature override |
| reasoning_effort | string | no | Reasoning effort override: none (off), minimal, low, medium, high, xhigh or max. An OpenRouter model that does not take the level gets the nearest one it does |
| max_turns | integer | no | Maximum reasoning steps per turn for this agent (0: no limit); empty inherits the organization's limit, and a value above it is refused |
| active_tools | list of string | no | MCP tools sent with every step, by name or pattern (mcp__signoz*__*search*); every other allowed MCP tool is listed by name and loaded when the agent needs it. The platform's own tools are always sent |
| default_permission_mode | string | no | Default permission mode ('plan', 'ask', 'auto_edit', 'auto', 'bypass'); empty inherits |
| credential_bindings | list of CredentialBindingModel | no | The agent's own provider credentials: a call on a bound provider uses the bound credential; administrators bind organization agents, owners their personal ones |
| strict_binding | boolean | no | Refuse calls on any provider the agent has no binding for |
| sandbox_enabled | boolean | no | Run with a sandbox. Off: no shell, git or workspace tools, and no sandbox is ever started; file_read, file_write, file_edit and list_dir work on files kept with the session |
| reads_agent_sessions | boolean | no | Let the agent list and read the other sessions of the organization it answered in (never direct messages or private threads); every read is audited |
| proposes_changes | boolean | no | Let the agent propose changes to its own instructions and skills; a person who administers the agent or skill approves, edits or rejects each proposal |
| harness | HarnessSpecModel | no | Run the agent's turns through an external harness (the Claude Code or Codex CLI) instead of the platform's loop; empty: the platform's loop |

**Responses:** `200`

### `GET /v1/agents/limits`

The ceilings an agent's own settings must stay under (today: steps per turn).

**Responses:** `200`

### `POST /v1/agents/lint`

Warnings about an agent's prompt: over 4,000 characters, a tool that does not exist, or
an argument a tool does not take. For the agent editor; nothing is stored.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| system_prompt | string | yes | The prompt to check |

**Responses:** `200`

### `DELETE /v1/agents/{persona_id}`

Delete a custom agent persona, or reset/disable a built-in persona.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| persona_id | path | yes | string |
| disable | query | no | boolean |

**Responses:** `200`

### `GET /v1/agents/{persona_id}/access`

Who may use an organization agent (administrators) or a team's agent beyond its team
(the team's administrators too).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| persona_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/agents/{persona_id}/access`

Replace who may use an organization agent (administrators), or who besides its team may
use a team's agent (the team's administrators too; no grants keeps it the team's). Turns
already running finish; the next turn of someone who lost access fails with
``agent_access_denied``, and scheduled missions of people who lost it are paused.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| persona_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| grants | list of AgentGrantModel | no |  |

**Responses:** `200`

### `GET /v1/me/default-agent`

The agent the caller's new sessions start with when none is chosen, and which level
chose it: their own, their team's (when they belong to exactly one team), the
organization's, else none (the platform's). A level whose agent they may not use is
skipped.

**Responses:** `200`

### `GET /v1/proposals`

The change proposals the caller may decide, newest first.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| status | query | no | `pending` / `approved` / `rejected` / `all` |

**Responses:** `200`

### `GET /v1/proposals/{proposal_id}`

One proposal with its edits and both texts.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| proposal_id | path | yes | string |

**Responses:** `200`

### `POST /v1/proposals/{proposal_id}/approve`

Save the proposed text (or the caller's edit of it) to the agent or skill. A skill that
follows an external source is not saved: a pull request is opened on its repository with
the caller's linked GitHub account (``change_request_url``).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| proposal_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| content | string | no | The text to save instead of the proposed one (an edited approval) |
| note | string | no | A note for the agent |
| base_version | string | no | The ``current_version`` the edited ``content`` was written against; without it, the target must not have changed since the proposal |

**Responses:** `200`

### `POST /v1/proposals/{proposal_id}/reject`

Refuse the proposal; the agent sees the note with ``list_my_proposals``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| proposal_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| note | string | no | Why, for the agent |

**Responses:** `200`

### `GET /v1/subagents`

List the organization's subagent roles (built-in defaults plus its overrides).

**Responses:** `200`

### `PUT /v1/subagents/{subagent_id}`

Override a subagent role for this organization (admin only; other orgs are unaffected).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| subagent_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | yes |  |
| name | string | yes |  |
| role_title | string | yes |  |
| description | string | yes |  |
| system_prompt | string | yes |  |
| model | string | no |  |
| max_turns | integer | no | Steps the subagent may take before it must report (0: until it finishes). |
| whitelisted_tools | list of string | no |  |
| disallowed_tools | list of string | no | Tools the role never gets, even under `*`. |
| temperature | number | no |  |
| enabled | boolean | no |  |
| tier | `fast` / `default` / `frontier` | no | Model tier when `model` is empty: fast, default or frontier. |
| reasoning_effort | string | no | Reasoning level for the role. |
| max_cost_usd | number | no | Spend cap per run (0: none). |
| max_wall_seconds | integer | no | Wall-clock cap per run in seconds (0: none). |
| isolation | `none` / `worktree` / `sandbox` | no | Where its changes land: the shared tree, a worktree, a sandbox. |
| can_ask_user | boolean | no | Whether its approvals and questions reach the person. |
| inherit | list of `agents_md` / `memory` / `checklist` / `skills` | no | What it starts with besides its prompt. |
| output_schema | object | no | JSON Schema of the `data` its report must carry. |
| source | `builtin` / `org` / `repository` | no |  |
| built_in | boolean | no | Shipped with the platform default fleet |
| customized | boolean | no | A built-in role customized by the organization |

**Responses:** `200`

### `DELETE /v1/subagents/{subagent_id}`

Delete a custom subagent role or reset/disable an overridden built-in role.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| subagent_id | path | yes | string |
| disable | query | no | boolean |

**Responses:** `200`

## API tokens

### `GET /v1/admin/api-tokens`

Every member's API tokens in the organization (administrators).

**Responses:** `200`

### `POST /v1/admin/api-tokens`

Create a guest token (administrators), for a client without a Majordome account, as a Slack
user who never linked theirs. It acts as its own guest member, which owns the sessions it
starts, and can only hold conversations. The token is in this response only.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes | What the token is for, to recognise it |
| expires_in_days | integer | no | Days until the token stops working |

**Responses:** `201`

### `DELETE /v1/admin/api-tokens/{token_id}`

Revoke any member's API token in the organization (administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| token_id | path | yes | string |

**Responses:** `200`

### `GET /v1/user/api-tokens`

The signed-in member's API tokens (never their secrets).

**Responses:** `200`

### `POST /v1/user/api-tokens`

Create an API token acting as the signed-in member, with the role they hold when it is
used. The token is in this response only. An API token cannot create another one.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes | What the token is for, to recognise it |
| expires_in_days | integer | no | Days until the token stops working |

**Responses:** `201`

### `DELETE /v1/user/api-tokens/{token_id}`

Revoke one of the signed-in member's API tokens; it stops working at once.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| token_id | path | yes | string |

**Responses:** `200`

## Approvals

### `GET /v1/approval-rules`

Your "always for this command in this repository" rules, in every session.

**Responses:** `200`

### `DELETE /v1/approval-rules/{rule_id}`

Revoke one of your repository rules; it stops applying at the next gate of any turn.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| rule_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/approval-rules`

What this session no longer asks about ("Allow for this session"), and the scopes the
organization allows.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}/approval-rules/{rule_id}`

Ask again: the session's next call of the tool raises the approval it used to.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| rule_id | path | yes | string |

**Responses:** `200`

## Artifacts

### `GET /v1/sessions/{session_id}/artifacts`

Retrieve all artifacts created in this session.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/artifacts/{artifact_id}`

Retrieve a single artifact including its complete content (or one of its versions).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| artifact_id | path | yes | string |
| version | query | no | integer |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/artifacts/{artifact_id}/raw`

Download the raw content with its Content-Type; a browser never opens it as a page.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| artifact_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/artifacts/{artifact_id}/versions`

Every version the artifact has had, oldest first.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| artifact_id | path | yes | string |

**Responses:** `200`

## Attachments

### `GET /v1/sessions/{session_id}/attachments`

List the attachments already stored for a session, each with a fresh retrieval token
(how a reloaded conversation opens the files its messages name).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/attachments`

Validate and store one uploaded file for the current turn.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/attachments/{attachment_id}`

Signed retrieval of an attachment's bytes for a preview or download.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| attachment_id | path | yes | string |
| token | query | yes | string |

**Responses:** `200`

## Authentication

### `POST /api/auth/invitations/accept`

Accept an invitation by choosing a name and a password for its address, and sign in. Needs
`LOCAL_AUTH_ENABLED`; refused (409) when the address has an account already, which its own
sign-in opens.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| token | string | yes |  |
| name | string | yes |  |
| password | string | yes |  |

**Responses:** `200`

### `POST /api/auth/invitations/lookup`

What the invitation of a link is for; needs no sign-in. 410 when it was used, withdrawn or
has expired.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| token | string | yes |  |

**Responses:** `200`

## authentication

### `GET /api/auth/configured-providers`

Return available SSO providers configured in environment.

**Responses:** `200`

### `POST /api/auth/dev-login`

Offline development login setting session cookie directly.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| username | string | no |  |
| org_id | string | no |  |
| roles | list of string | no |  |

**Responses:** `200`

### `POST /api/auth/local/login`

Sign in with an e-mail and password (self-hosted installs without an identity provider).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| email | string | yes |  |
| password | string | yes |  |
| invitation | string | no | An invitation's token, accepted when the person belongs to no organization |

**Responses:** `200`

### `POST /api/auth/local/password`

Change the signed-in member's password (also clears an administrator-issued one). Every
other sign-in of theirs ends; this browser stays signed in. Wrong guesses of the current
password count, and lock the account, as at sign-in.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| current_password | string | yes |  |
| new_password | string | yes |  |

**Responses:** `200`

### `POST /api/auth/logout`

Terminate current user session by clearing the cookie.

**Responses:** `200`

### `POST /api/auth/logout-everywhere`

End every sign-in of the caller, on every device, this one included. Other browsers and
open pages are refused within 15 seconds; API tokens and runners are not sign-ins and stay.

**Responses:** `200`

### `GET /api/auth/me`

Return identity and tenancy claims of currently authenticated session.

**Responses:** `200`

### `GET /api/auth/providers`

Return available SSO providers configured in environment.

**Responses:** `200`

### `GET /api/auth/{provider}/callback`

Handle OAuth 2.0 authorization callback, exchange token, provision user, and set session.

A GitHub App that asks for user authorization during installation sends the administrator
here instead of to its Setup URL: that redirect carries our signed install state and the
installation id, and is handed to the installation mapping.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| provider | path | yes | string |
| code | query | no | string |
| state | query | no | string |
| error | query | no | string |
| installation_id | query | no | integer |

**Responses:** `200`

### `GET /api/auth/{provider}/login`

Initiate OAuth 2.0 / OIDC authorization code flow.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| provider | path | yes | string |
| redirect_uri | query | no | string |
| link_only | query | no | boolean |

**Responses:** `200`

## Automation

### `GET /v1/admin/webhooks`

The organization's outbound webhooks.

**Responses:** `200`

### `POST /v1/admin/webhooks`

Add an outbound webhook; its signing secret is returned once.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| url | string | yes |  |
| events | list of string | yes |  |
| description | string | no |  |

**Responses:** `201`

### `PATCH /v1/admin/webhooks/{webhook_id}`

Change an outbound webhook's address, events or description, or switch it on or off.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| url | string | no |  |
| events | list of string | no |  |
| description | string | no |  |
| enabled | boolean | no |  |

**Responses:** `200`

### `DELETE /v1/admin/webhooks/{webhook_id}`

Delete an outbound webhook (its queued reports go with it).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |

**Responses:** `204`

### `GET /v1/admin/webhooks/{webhook_id}/deliveries`

The webhook's latest reports and what became of them, newest first (kept for a week).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/webhooks/{webhook_id}/deliveries/{delivery_id}/resend`

Send a delivered or failed report again, under the same delivery id.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |
| delivery_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/webhooks/{webhook_id}/secret`

Replace the signing secret; the new one is returned once and signs everything from now.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/webhooks/{webhook_id}/test`

Send a ``webhook.test`` report now; the answer says whether it arrived.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| webhook_id | path | yes | string |

**Responses:** `200`

## Changes

### `GET /v1/sessions/{session_id}/changes`

Files the session changed in each repository, against where the work started.

``scope=session`` compares with the point the work branched from the default branch;
``scope=turn`` with the snapshot taken before the latest turn first changed the workspace.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| scope | query | no | `session` / `turn` |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/changes/file`

A changed file at the base and as it is now, whole, for a side-by-side view.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| repository | query | yes | string |
| path | query | yes | string |
| scope | query | no | `session` / `turn` |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/changes/hunks`

The changed regions of one file, to undo them one at a time.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| repository | query | yes | string |
| path | query | yes | string |
| scope | query | no | `session` / `turn` |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/changes/revert`

Put one file back as it was at the base (or delete it when it did not exist then).
Refused (409) while a turn runs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| repository | string | yes |  |
| path | string | yes |  |
| scope | `session` / `turn` | no |  |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/changes/revert-hunk`

Undo one changed region of a file; the rest of the file is kept. Refused (409) while a
turn runs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| repository | string | yes |  |
| path | string | yes |  |
| scope | `session` / `turn` | no |  |
| index | integer | yes | Which hunk of the file, from the hunk listing |

**Responses:** `200`

## Chat platforms

### `GET /v1/chat/accounts`

Who the signed-in member is on each chat platform the deployment connected.

**Responses:** `200`

### `DELETE /v1/chat/accounts/{platform}`

Forget who the signed-in member is on ``platform``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| platform | path | yes | string |

**Responses:** `200`

### `POST /v1/chat/link-codes`

A one-time code (ten minutes) that links whoever sends it to the bot to the caller.

**Responses:** `200`

### `POST /v1/chat/teams/messages`

A Bot Framework activity: its token is checked, then it is answered in the background
(Teams expects a reply within seconds; the answer arrives as messages in the thread).

**Responses:** `202`

## Checkpoints

### `GET /v1/sessions/{session_id}/checkpoints`

Checkpoints of the session's workspace, newest first.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/checkpoints`

Snapshot the workspace now (including uncommitted work).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| label | string | no |  |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/checkpoints/rewind`

Restore the workspace to a checkpoint the platform created. The current state is saved as
a checkpoint first; when it cannot be, nothing changes. Refused (409) while a turn runs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| reference | string | yes |  |
| mode | string | no | 'files' restores the checkpoint's files and keeps the ones created since; 'hard' also removes those and moves the branch back to the commit it was on |

**Responses:** `200`

## Credentials

### `GET /v1/credentials/oauth/providers`

The providers that offer signing in instead of pasting a key.

**Responses:** `200`

### `GET /v1/credentials/oauth/{provider}/callback`

The provider sends the browser back here: the code becomes a stored credential of the
person who started the sign-in (checked against who is signed in now).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| provider | path | yes | string |
| state | query | yes | string |
| code | query | no | string |

**Responses:** `200`

### `POST /v1/credentials/oauth/{provider}/start`

Begin signing in: the provider's approval page, and an HttpOnly cookie for the return.
An organization credential needs an administrator; one's own needs ``bring_own_keys``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| provider | path | yes | string |
| owner | query | no | `member` / `org` |

**Responses:** `200`

## External harnesses

### `GET /v1/harness`

The external harnesses, their models, and what this organization allows.

**Responses:** `200`

### `GET /v1/harness/quota`

The signed-in member's plan usage as their CLIs last reported it, newest first: from
their connected subscriptions and their runners. Nothing is known before a first turn.

**Responses:** `200`

### `GET /v1/harness/runners`

The signed-in member's runners.

**Responses:** `200`

### `POST /v1/harness/runners`

A new runner for the signed-in member, with its token (shown once) and commands.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |

**Responses:** `200`

### `DELETE /v1/harness/runners/{runner_id}`

Revoke one of the member's runners; a connected one is disconnected.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| runner_id | path | yes | string |

**Responses:** `204`

### `GET /v1/harness/subscriptions`

The signed-in member's own subscriptions (fingerprints and quota, never the token).

**Responses:** `200`

### `POST /v1/harness/subscriptions`

Connect the member's own subscription; the notice must be accepted.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| provider | string | no | Claude (the token from `claude setup-token`) |
| token | string | yes | The long-lived token |
| label | string | no |  |
| accept_terms | boolean | no | The member accepts the responsibility notice |

**Responses:** `200`

### `DELETE /v1/harness/subscriptions/{item_id}`

Remove the member's subscription; nothing uses it from now on.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| item_id | path | yes | string |

**Responses:** `204`

### `POST /v1/harness/subscriptions/{item_id}/accept-terms`

Accept the current responsibility notice for the member's subscription.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| item_id | path | yes | string |

**Responses:** `200`

## External sources

### `GET /v1/external-sources`

The repositories connected as sources that the caller may see and import from.

**Responses:** `200`

### `POST /v1/external-sources`

Connect a repository as a source and read it at once; a repository that cannot be read
is still connected, with the reason in ``last_error``.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no | Display name; the repository when empty |
| repository | string | yes | GitHub repository: owner/name or its URL |
| ref | string | no | A branch, kept up to date, or a full commit SHA, which pins the source |
| auth | string | no | 'app' (the organization's GitHub App) or 'member' (your linked GitHub account; personal sources only) |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team sources |

**Responses:** `200`

### `PUT /v1/external-sources/{source_id}`

Rename a source or change the branch it follows.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| source_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no | New display name |
| ref | string | no | New branch to follow or commit to pin |

**Responses:** `200`

### `DELETE /v1/external-sources/{source_id}`

Disconnect a source. Its skills stay, no longer linked: they can then be edited here.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| source_id | path | yes | string |

**Responses:** `200`

### `GET /v1/external-sources/{source_id}/catalogue`

What the source offers as of its last read: plugins (when it has a manifest), every
skill, and where the caller can see each one already imported.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| source_id | path | yes | string |

**Responses:** `200`

### `POST /v1/external-sources/{source_id}/import`

Import skills of the source for one owner. A skill of that owner with the same name is
reported as a conflict and nothing is imported, unless its folder is in ``merge``: the
existing skill then takes the source's content and follows it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| source_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| paths | list of string | yes | The folders of the skills to import |
| scope | string | no | Owner of the skills: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team skills |
| merge | list of string | no | Folders whose skill may replace a skill of the same name (the source wins) |

**Responses:** `200`

### `POST /v1/external-sources/{source_id}/sync`

Read the source again now and bring its imported skills in step with it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| source_id | path | yes | string |

**Responses:** `200`

## Feedback

### `GET /v1/admin/feedback`

Every rating of the organization since ``since`` (epoch seconds), newest first, with
the prompt and answer excerpts (administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| since | query | no | integer |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/feedback`

The caller's own ratings of the answers the conversation still holds.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/sessions/{session_id}/feedback`

Rate one answer of a session the caller can see (again to change the rating).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| turn_number | integer | yes | The answered turn, counted from 1 |
| rating | `up` / `down` | yes |  |
| comment | string | no |  |

**Responses:** `200`

## Git forges

### `GET /v1/user/credentials/bitbucket`

Whether the caller added a Bitbucket token, and as whom.

**Responses:** `200`

### `PUT /v1/user/credentials/bitbucket`

Check an access token with Bitbucket, then keep it sealed.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| token | string | yes |  |
| email | string | no | Bitbucket only: the Atlassian account's e-mail, which its API tokens need. |

**Responses:** `200`

### `DELETE /v1/user/credentials/bitbucket`

Forget the caller's Bitbucket token.

**Responses:** `204`

### `GET /v1/user/credentials/gitlab`

Whether the caller added a GitLab token, and as whom.

**Responses:** `200`

### `PUT /v1/user/credentials/gitlab`

Check an access token with GitLab, then keep it sealed.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| token | string | yes |  |
| email | string | no | Bitbucket only: the Atlassian account's e-mail, which its API tokens need. |

**Responses:** `200`

### `DELETE /v1/user/credentials/gitlab`

Forget the caller's GitLab token.

**Responses:** `204`

## GitHub App

### `GET /v1/admin/github/install`

Send the administrator to GitHub to install the App, with a fresh signed state.

**Responses:** `200`

### `GET /v1/admin/github/installations`

List Installations

**Responses:** `200`

### `DELETE /v1/admin/github/installations/{installation_id}`

Remove Installation

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| installation_id | path | yes | integer |

**Responses:** `200`

### `GET /v1/github/setup`

GitHub's post-install redirect: map the installation to the organization in ``state``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| installation_id | query | yes | integer |
| state | query | no | string |
| setup_action | query | no | string |

**Responses:** `200`

## GitHub Webhooks

### `GET /api/v1/admin/webhook-secret`

**Deprecated**: kept for one release, then removed.

Whether the organization has its own webhook secret, and the addresses that use it.

**Responses:** `200`

### `POST /api/v1/admin/webhook-secret`

**Deprecated**: kept for one release, then removed.

Make the organization's webhook secret, or replace it. It is returned once. From then on
the deployment's shared secrets no longer open this organization.

**Responses:** `200`

### `DELETE /api/v1/admin/webhook-secret`

**Deprecated**: kept for one release, then removed.

Remove the organization's webhook secret: its own addresses stop answering.

**Responses:** `200`

### `POST /api/v1/webhooks/bitbucket`

**Deprecated**: kept for one release, then removed.

Bitbucket Cloud webhooks signed with ``BITBUCKET_WEBHOOK_SECRET``. With several
organizations, use ``/webhooks/bitbucket/{org_id}``.

**Responses:** `200`

### `POST /api/v1/webhooks/github`

**Deprecated**: kept for one release, then removed.

GitHub webhooks signed with ``GITHUB_WEBHOOK_SECRET`` (the GitHub App's): reports for
the sessions that follow a pull request, and events for the organization's missions
(issues, comments, pull requests, review comments, failed workflow runs). The organization
is the one the installation is mapped to, else the default. Each delivery starts each
mission's run once, whatever the number of replicas.

**Responses:** `200`

### `POST /api/v1/webhooks/gitlab`

**Deprecated**: kept for one release, then removed.

GitLab webhooks with the deployment's token (``X-Gitlab-Token`` =
``GITLAB_WEBHOOK_SECRET``). With several organizations, use
``/webhooks/gitlab/{org_id}``.

**Responses:** `200`

### `POST /api/v1/webhooks/jira`

**Deprecated**: kept for one release, then removed.

Jira issue webhooks signed with ``JIRA_WEBHOOK_SECRET``. With several organizations,
use ``/webhooks/jira/{org_id}``.

**Responses:** `200`

### `POST /api/v1/webhooks/linear`

**Deprecated**: kept for one release, then removed.

Linear issue webhooks signed with ``LINEAR_WEBHOOK_SECRET``. With several
organizations, use ``/webhooks/linear/{org_id}``.

**Responses:** `200`

### `POST /api/v1/webhooks/{kind}/{org_id}`

**Deprecated**: kept for one release, then removed.

An organization's own webhook address: signed with its webhook secret
(``/admin/webhook-secret``), a delivery acts in that organization and no other. GitHub and Jira
sign the body into ``X-Hub-Signature-256`` / ``X-Hub-Signature``, Bitbucket into
``X-Hub-Signature``, Linear into ``Linear-Signature``; GitLab sends the secret as
``X-Gitlab-Token``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kind | path | yes | `github` / `gitlab` / `bitbucket` / `jira` / `linear` |
| org_id | path | yes | string |

**Responses:** `200`

### `GET /v1/admin/webhook-secret`

Whether the organization has its own webhook secret, and the addresses that use it.

**Responses:** `200`

### `POST /v1/admin/webhook-secret`

Make the organization's webhook secret, or replace it. It is returned once. From then on
the deployment's shared secrets no longer open this organization.

**Responses:** `200`

### `DELETE /v1/admin/webhook-secret`

Remove the organization's webhook secret: its own addresses stop answering.

**Responses:** `200`

### `POST /v1/webhooks/bitbucket`

Bitbucket Cloud webhooks signed with ``BITBUCKET_WEBHOOK_SECRET``. With several
organizations, use ``/webhooks/bitbucket/{org_id}``.

**Responses:** `200`

### `POST /v1/webhooks/github`

GitHub webhooks signed with ``GITHUB_WEBHOOK_SECRET`` (the GitHub App's): reports for
the sessions that follow a pull request, and events for the organization's missions
(issues, comments, pull requests, review comments, failed workflow runs). The organization
is the one the installation is mapped to, else the default. Each delivery starts each
mission's run once, whatever the number of replicas.

**Responses:** `200`

### `POST /v1/webhooks/gitlab`

GitLab webhooks with the deployment's token (``X-Gitlab-Token`` =
``GITLAB_WEBHOOK_SECRET``). With several organizations, use
``/webhooks/gitlab/{org_id}``.

**Responses:** `200`

### `POST /v1/webhooks/jira`

Jira issue webhooks signed with ``JIRA_WEBHOOK_SECRET``. With several organizations,
use ``/webhooks/jira/{org_id}``.

**Responses:** `200`

### `POST /v1/webhooks/linear`

Linear issue webhooks signed with ``LINEAR_WEBHOOK_SECRET``. With several
organizations, use ``/webhooks/linear/{org_id}``.

**Responses:** `200`

### `POST /v1/webhooks/{kind}/{org_id}`

An organization's own webhook address: signed with its webhook secret
(``/admin/webhook-secret``), a delivery acts in that organization and no other. GitHub and Jira
sign the body into ``X-Hub-Signature-256`` / ``X-Hub-Signature``, Bitbucket into
``X-Hub-Signature``, Linear into ``Linear-Signature``; GitLab sends the secret as
``X-Gitlab-Token``.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kind | path | yes | `github` / `gitlab` / `bitbucket` / `jira` / `linear` |
| org_id | path | yes | string |

**Responses:** `200`

## Goals & Waits

### `POST /v1/sessions/{session_id}/compact`

Manually compact a session's history into a durable summary checkpoint. Skipped while a
turn runs, which compacts its own context as it fills up.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/compactions`

**Deprecated**: kept for one release, then removed.

List historical compaction checkpoints for a session.

Each compaction is also an event of the session's history (`GET /v1/sessions/{session_id}`).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/goals`

Retrieve the current autonomous goal and budget caps for a session.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/goals/cancel`

Stop a long task from continuing by itself. A turn that is running finishes (Stop ends
it); no further one is started until someone sends a message.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/waits`

List active asynchronous waits (time, process, CI, or review) for a session.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/waits/{wait_id}/cancel`

Cancel a pending wait and release any associated timers or watches.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| wait_id | path | yes | string |

**Responses:** `200`

## Governance & Audit

### `GET /v1/admin/audit`

List the caller organisation's audit trail, newest first (admin only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| limit | query | no | integer |
| cursor | query | no | string |
| event_type | query | no | string |
| actor | query | no | string |
| session_id | query | no | string |
| since | query | no | integer |
| until | query | no | integer |

**Responses:** `200`

## MCP

### `GET /v1/mcp/oauth/callback`

Exchange the PKCE code for tokens, store them encrypted and list the server's tools.

The state was minted for one authenticated member of one organization; the callback
must come from that same member, or a forwarded link could bind the attacker's account
to the victim's server (or the reverse). A sign-in whose tools cannot be listed lands on
``status=no_tools`` with the reason, rather than a success with no tools.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| state | query | no | string |
| code | query | no | string |
| error | query | no | string |
| error_description | query | no | string |
| iss | query | no | string |

**Responses:** `200`

### `GET /v1/mcp/oauth/client-metadata.json`

Majordome's OAuth client metadata, for authorization servers that accept a URL as the
client ID (no registration on the provider's side). Public: it holds no secret.

**Responses:** `200`

### `GET /v1/mcp/runner`

Whether command (stdio) MCP servers can run on this installation (the MCP runner pod).

**Responses:** `200`

### `GET /v1/mcp/servers`

The MCP servers the caller may use: the organization's, their teams' and their own.

**Responses:** `200`

### `POST /v1/mcp/servers`

Register or update an MCP server, securely encrypting secrets with AES-256-GCM.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | no |  |
| name | string | yes |  |
| description | string | no |  |
| transport | string | no |  |
| endpoint_or_command | string | yes |  |
| guidance | string | no | Usage guidance for the agent, in markdown. The first line says when to use the server and is always in the agent's instructions; the rest is given once the agent uses the server. Empty costs nothing. |
| scope | string | no |  |
| team_id | string | no |  |
| auth | McpAuthInput | no |  |
| tools | list of McpToolItem | no |  |
| keep_account | boolean | no | Keep the server's signed-in account when this save shares it with more people; it is disconnected otherwise. |

**Responses:** `200`

### `POST /v1/mcp/servers/validate`

Validate MCP connection and probe tools prior to saving.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | no | A registered server being edited: secrets left out of `auth` are kept. |
| transport | string | no |  |
| endpoint_or_command | string | yes |  |
| scope | string | no |  |
| auth | McpAuthInput | no |  |

**Responses:** `200`

### `DELETE /v1/mcp/servers/{server_id}`

Delete a registered MCP server (whoever may manage its owner).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Responses:** `200`

### `GET /v1/mcp/servers/{server_id}/env`

The variables of an organization command server that the caller may set for themselves.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/mcp/servers/{server_id}/env`

Set (or, with an empty value, clear) the caller's own values; they are stored encrypted.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| values | object | no | Variable name to the member's value; an empty value removes the override |

**Responses:** `200`

### `GET /v1/mcp/servers/{server_id}/oauth/authorize`

Browser-friendly GET that redirects the user to the provider's consent screen.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Responses:** `200`

### `POST /v1/mcp/servers/{server_id}/oauth/authorize`

Generate RFC 9728 / PKCE authorization redirect URL for an MCP server.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Responses:** `200`

### `POST /v1/mcp/servers/{server_id}/probe`

Probe an MCP server and refresh its discovered tools.

Only for a server the caller sees, and a caller who may write: probing connects with the
server's stored credentials, and starts a command server. A server where every member signs
in is probed with the caller's own account.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Responses:** `200`

### `POST /v1/mcp/servers/{server_id}/tools/accept`

Accept what changed tools say now, as seen (whoever may manage the server).

A tool that changed again since is left to be looked at again. The tools added and removed
are acknowledged.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| server_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| changed | object | no | Tool name to the fingerprint seen, for each changed tool to accept |

**Responses:** `200`

## Memory

### `GET /v1/memories`

List the caller's visible long-term memories for the cockpit inspector.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| scope | query | no | string |
| limit | query | no | integer |

**Responses:** `200`

### `DELETE /v1/memories/{memory_id}`

Delete one memory the caller can see (the inspector's "forget" action), or reject a
pending one. A pending or an organization memory is its author's or an administrator's to
remove.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| memory_id | path | yes | string |

**Responses:** `200`

### `POST /v1/memories/{memory_id}/approve`

Approve a proposed organization memory (administrators): everyone's agents may then
recall it. It takes the place of the memory it replaces, whose text it keeps.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| memory_id | path | yes | string |

**Responses:** `200`

## Missions

### `POST /v1/live/missions/{org_id}/{mission_id}`

Open a live run of a mission with a ``live`` trigger. The caller proves itself as for the
mission's webhook. The JSON body holds ``input`` (what the run is about), ``tools`` (what the
caller runs for the agent) and ``credentials``. The run starts when the caller connects the
WebSocket ``connect_path`` and sends ``{"type": "start", "ticket": ...}``. A call already taken
is refused with ``409``, unless its run has not started: the same ``Idempotency-Key`` then gets a
new ticket for it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| org_id | path | yes | string |
| mission_id | path | yes | string |
| url_secret | query | no | string |
| X-Majordome-Timestamp | header | no | string |
| X-Majordome-Signature | header | no | string |
| Idempotency-Key | header | no | string |

**Responses:** `201`

### `POST /v1/live/missions/{org_id}/{mission_id}/{url_secret}`

Open a live run of a mission with a ``live`` trigger. The caller proves itself as for the
mission's webhook. The JSON body holds ``input`` (what the run is about), ``tools`` (what the
caller runs for the agent) and ``credentials``. The run starts when the caller connects the
WebSocket ``connect_path`` and sends ``{"type": "start", "ticket": ...}``. A call already taken
is refused with ``409``, unless its run has not started: the same ``Idempotency-Key`` then gets a
new ticket for it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| org_id | path | yes | string |
| mission_id | path | yes | string |
| url_secret | path | yes | string |
| X-Majordome-Timestamp | header | no | string |
| X-Majordome-Signature | header | no | string |
| Idempotency-Key | header | no | string |

**Responses:** `201`

### `GET /v1/missions`

The missions the caller may see: theirs, their teams' and the organization's.

**Responses:** `200`

### `POST /v1/missions`

Create a mission for the caller, one of their teams or the organization.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| instructions | string | no |  |
| scope | string | no | Owner: 'user', 'team' or 'org' |
| team_id | string | no |  |
| triggers | list of TriggerBody | no |  |
| deliveries | list of DeliveryBody | no |  |
| agent_id | string | no |  |
| permission_mode | string | no |  |
| model_tier | string | no |  |
| sandbox_type | string | no |  |
| network_access | string | no | What the runs' sandboxes reach: empty takes the organization's network access, 'trusted' narrows it to package registries and forges |
| mode | string | no |  |
| auto_fix | boolean | no |  |
| git_repos | list of string | no | Repositories the runs work in (owner/name); an event's own comes first |
| git_branch | string | no | Branch of the first one |
| github_write | boolean | no | Runs may change GitHub (push, open pull requests); needed by a pull_request delivery and auto_fix |
| full_review | boolean | no | Review missions: every run reviews the whole pull request, not only the commits since the last review |
| pre_checks | list of PreCheckBody | no | Commands the platform runs on the pull request's head before the agent starts; one that fails fails the github_check delivery |
| caller_servers | list of CallerServerBody | no | MCP servers whose credentials each run's caller provides; only a mission started by a webhook, a live call or Run now has some, and its sessions are visible to those who manage it and to the member who called |
| enabled | boolean | no |  |

**Responses:** `200`

### `GET /v1/missions/caller-address`

The address the platform sees the caller at: what an IP range is checked against. A
proxy's own address here means ``MAJORDOME_TRUSTED_PROXIES`` does not list that proxy.

**Responses:** `200`

### `GET /v1/missions/chat-bots`

The organization's enabled Slack bots a chat delivery may name (ids and names only).

**Responses:** `200`

### `GET /v1/missions/presets`

Starting points for usual missions (pull request review, CI fixes, digests, triage).

**Responses:** `200`

### `POST /v1/missions/validate`

Check a mission without saving it: everything that would make saving it fail, by field.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| instructions | string | no |  |
| scope | string | no | Owner: 'user', 'team' or 'org' |
| team_id | string | no |  |
| triggers | list of TriggerBody | no |  |
| deliveries | list of DeliveryBody | no |  |
| agent_id | string | no |  |
| permission_mode | string | no |  |
| model_tier | string | no |  |
| sandbox_type | string | no |  |
| network_access | string | no | What the runs' sandboxes reach: empty takes the organization's network access, 'trusted' narrows it to package registries and forges |
| mode | string | no |  |
| auto_fix | boolean | no |  |
| git_repos | list of string | no | Repositories the runs work in (owner/name); an event's own comes first |
| git_branch | string | no | Branch of the first one |
| github_write | boolean | no | Runs may change GitHub (push, open pull requests); needed by a pull_request delivery and auto_fix |
| full_review | boolean | no | Review missions: every run reviews the whole pull request, not only the commits since the last review |
| pre_checks | list of PreCheckBody | no | Commands the platform runs on the pull request's head before the agent starts; one that fails fails the github_check delivery |
| caller_servers | list of CallerServerBody | no | MCP servers whose credentials each run's caller provides; only a mission started by a webhook, a live call or Run now has some, and its sessions are visible to those who manage it and to the member who called |
| enabled | boolean | no |  |

**Responses:** `200`

### `GET /v1/missions/{mission_id}`

Get Mission

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/missions/{mission_id}`

Replace a mission; naming another owner moves it (managing both sides). Left out,
``enabled`` stays as it is.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| instructions | string | no |  |
| scope | string | no | Owner: 'user', 'team' or 'org' |
| team_id | string | no |  |
| triggers | list of TriggerBody | no |  |
| deliveries | list of DeliveryBody | no |  |
| agent_id | string | no |  |
| permission_mode | string | no |  |
| model_tier | string | no |  |
| sandbox_type | string | no |  |
| network_access | string | no | What the runs' sandboxes reach: empty takes the organization's network access, 'trusted' narrows it to package registries and forges |
| mode | string | no |  |
| auto_fix | boolean | no |  |
| git_repos | list of string | no | Repositories the runs work in (owner/name); an event's own comes first |
| git_branch | string | no | Branch of the first one |
| github_write | boolean | no | Runs may change GitHub (push, open pull requests); needed by a pull_request delivery and auto_fix |
| full_review | boolean | no | Review missions: every run reviews the whole pull request, not only the commits since the last review |
| pre_checks | list of PreCheckBody | no | Commands the platform runs on the pull request's head before the agent starts; one that fails fails the github_check delivery |
| caller_servers | list of CallerServerBody | no | MCP servers whose credentials each run's caller provides; only a mission started by a webhook, a live call or Run now has some, and its sessions are visible to those who manage it and to the member who called |
| enabled | boolean | no |  |

**Responses:** `200`

### `PATCH /v1/missions/{mission_id}`

Change some fields of a mission (`{"enabled": false}` switches it off). A list
(`triggers`, `deliveries`) is replaced whole.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| instructions | string | no |  |
| scope | string | no | Owner: 'user', 'team' or 'org' |
| team_id | string | no |  |
| triggers | list of TriggerBody | no |  |
| deliveries | list of DeliveryBody | no |  |
| agent_id | string | no |  |
| permission_mode | string | no |  |
| model_tier | string | no |  |
| sandbox_type | string | no |  |
| network_access | string | no | What the runs' sandboxes reach: empty takes the organization's network access, 'trusted' narrows it to package registries and forges |
| mode | string | no |  |
| auto_fix | boolean | no |  |
| git_repos | list of string | no | Repositories the runs work in (owner/name); an event's own comes first |
| git_branch | string | no | Branch of the first one |
| github_write | boolean | no | Runs may change GitHub (push, open pull requests); needed by a pull_request delivery and auto_fix |
| full_review | boolean | no | Review missions: every run reviews the whole pull request, not only the commits since the last review |
| pre_checks | list of PreCheckBody | no | Commands the platform runs on the pull request's head before the agent starts; one that fails fails the github_check delivery |
| caller_servers | list of CallerServerBody | no | MCP servers whose credentials each run's caller provides; only a mission started by a webhook, a live call or Run now has some, and its sessions are visible to those who manage it and to the member who called |
| enabled | boolean | no |  |

**Responses:** `200`

### `DELETE /v1/missions/{mission_id}`

Delete a mission. Its waiting runs are withdrawn and its running ones stopped first (a
required check reports `failure`).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |

**Responses:** `200`

### `POST /v1/missions/{mission_id}/run`

Start a run now, without moving the schedule (``text``: what this run is about).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| credentials | object | no | What the mission's `caller_servers` need, by MCP server (id or name) then header or variable. Sealed, used by this run alone and deleted as it ends |
| text | string | no | What this run is about |

**Responses:** `200`

### `GET /v1/missions/{mission_id}/runs`

The mission's runs, newest first, 50 at a time, with how each delivery went. The first page
starts with those still waiting: ``scheduled`` with the time they start, or ``queued`` until
another run ends.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| before | query | no | string |
| status | query | no | list of `scheduled` / `queued` / `running` / `paused` / `completed` / `failed` / `cancelled` / `postponed` / `delivered` / `delivery_failed` / `skipped` |

**Responses:** `200`

### `GET /v1/missions/{mission_id}/runs/{run_id}`

One run: where it stands, how each delivery went and the result of a `caller` delivery.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| run_id | path | yes | string |

**Responses:** `200`

### `POST /v1/missions/{mission_id}/runs/{run_id}/cancel`

Stop a run that waits or runs, for those who manage the mission and whoever asked for the
run. Its session stays; nothing is delivered (a required check reports `failure`).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| run_id | path | yes | string |

**Responses:** `200`

### `POST /v1/missions/{mission_id}/runs/{run_id}/rerun`

Start a new run of what a finished run was about, with the mission as it is now. The
credentials a caller gave are not kept: a mission that needs some is given them again.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| run_id | path | yes | string |

**Responses:** `200`

### `POST /v1/missions/{mission_id}/secrets/{which}`

Replace the inbound webhook's signing secret (``inbound``) or the one its address ends with
(``inbound_url``), or the webhook delivery's signing secret (``webhook``); the new one is
shown once and the old one stops working at once.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| which | path | yes | string |

**Responses:** `200`

### `DELETE /v1/missions/{mission_id}/slack-bindings/{channel}`

Stop the mission reading one of its bound Slack channels. Binding is done from the
channel itself (`bind <mission id>`), which proves the person is in it; saving a mission
never changes it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| mission_id | path | yes | string |
| channel | path | yes | string |

**Responses:** `200`

### `POST /v1/webhooks/missions/{org_id}/{mission_id}`

A mission's own webhook. Its trigger's access says how the caller proves itself: signed
(``X-Majordome-Signature: sha256=<hex HMAC of "<timestamp>.<body>">`` with the mission's
secret, and ``X-Majordome-Timestamp`` within five minutes), by the secret the address ends
with, or by a member's API token (``Authorization: Bearer``). The JSON body is what the run is
about (capped); a mission with ``caller_servers`` takes an object with ``input``
and ``credentials`` (by server, then header or variable) instead, and only ``input`` reaches the agent. A call already taken (the same signature or ``Idempotency-Key``, for a day)
answers ``duplicate``, with the run it started, and starts nothing; one whose run could not start is not taken, and can be sent again. A trigger with ``delay_minutes`` answers
``scheduled`` and starts the run once the delay is over; ``queued`` says that the run waits for
another one of the mission to end.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| org_id | path | yes | string |
| mission_id | path | yes | string |
| url_secret | query | no | string |
| X-Majordome-Timestamp | header | no | string |
| X-Majordome-Signature | header | no | string |
| Idempotency-Key | header | no | string |

**Responses:** `200`

### `POST /v1/webhooks/missions/{org_id}/{mission_id}/{url_secret}`

A mission's own webhook. Its trigger's access says how the caller proves itself: signed
(``X-Majordome-Signature: sha256=<hex HMAC of "<timestamp>.<body>">`` with the mission's
secret, and ``X-Majordome-Timestamp`` within five minutes), by the secret the address ends
with, or by a member's API token (``Authorization: Bearer``). The JSON body is what the run is
about (capped); a mission with ``caller_servers`` takes an object with ``input``
and ``credentials`` (by server, then header or variable) instead, and only ``input`` reaches the agent. A call already taken (the same signature or ``Idempotency-Key``, for a day)
answers ``duplicate``, with the run it started, and starts nothing; one whose run could not start is not taken, and can be sent again. A trigger with ``delay_minutes`` answers
``scheduled`` and starts the run once the delay is over; ``queued`` says that the run waits for
another one of the mission to end.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| org_id | path | yes | string |
| mission_id | path | yes | string |
| url_secret | path | yes | string |
| X-Majordome-Timestamp | header | no | string |
| X-Majordome-Signature | header | no | string |
| Idempotency-Key | header | no | string |

**Responses:** `200`

## Model credentials

### `GET /v1/admin/credentials`

The organization's credentials, and members' credentials shared with its agents.

**Responses:** `200`

### `POST /v1/admin/credentials`

Add an organization credential; a restricted one serves only the agents bound to it.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| provider | string | yes |  |
| api_key | string | yes | The provider API key |
| label | string | no |  |
| api_base | string | no | Endpoint for self-hosted or proxied providers (Ollama, vLLM, ...) |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no | Skip it in the default chain: only the agents bound to it use it (admins) |

**Responses:** `200`

### `GET /v1/admin/credentials/platform`

Providers whose key the deployment itself holds in the environment (administrators).

Members use these when neither they nor the organization stored a key; an organization key
for the same provider replaces the deployment's for this organization only.

**Responses:** `200`

### `PATCH /v1/admin/credentials/{credential_id}`

Update Org Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| label | string | no |  |
| api_base | string | no |  |
| clear_api_base | boolean | no |  |
| api_key | string | no | The key again: required to change or clear the endpoint |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no |  |
| shared_with_org_agents | list of string | no | Organization agents that may use this member credential |

**Responses:** `200`

### `DELETE /v1/admin/credentials/{credential_id}`

Remove an organization credential; agents bound to it fail with "credential withdrawn".

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/credentials/{credential_id}/rotate`

Rotate Org Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| api_key | string | yes |  |

**Responses:** `200`

### `GET /v1/agents/{agent_id}/bindable-credentials`

The keys the caller may bind on this agent (fingerprints only), by the agent's owner:

* personal agent: its owner's own keys;
* team agent: the team's keys, members' keys shared with this agent, and, for an
  organization administrator, the organization's;
* organization agent: the organization's keys and members' keys shared with this agent
  (administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| agent_id | path | yes | string |

**Responses:** `200`

### `GET /v1/teams/{team_id}/credentials`

The team's provider keys (fingerprints only; its administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Responses:** `200`

### `POST /v1/teams/{team_id}/credentials`

Add a team key: the team's agents use it before the organization's.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| provider | string | yes |  |
| api_key | string | yes | The provider API key |
| label | string | no |  |
| api_base | string | no | Endpoint for self-hosted or proxied providers (Ollama, vLLM, ...) |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no | Skip it in the default chain: only the agents bound to it use it (admins) |

**Responses:** `200`

### `PATCH /v1/teams/{team_id}/credentials/{credential_id}`

Update Team Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| label | string | no |  |
| api_base | string | no |  |
| clear_api_base | boolean | no |  |
| api_key | string | no | The key again: required to change or clear the endpoint |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no |  |
| shared_with_org_agents | list of string | no | Organization agents that may use this member credential |

**Responses:** `200`

### `DELETE /v1/teams/{team_id}/credentials/{credential_id}`

Remove a team key; agents bound to it fail with "credential withdrawn".

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| credential_id | path | yes | string |

**Responses:** `200`

### `POST /v1/teams/{team_id}/credentials/{credential_id}/rotate`

Rotate Team Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| api_key | string | yes |  |

**Responses:** `200`

### `GET /v1/user/credentials`

The signed-in member's own provider credentials (fingerprints only).

**Responses:** `200`

### `POST /v1/user/credentials`

Store a provider key of the member's own (needs the ``bring_own_keys`` capability).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| provider | string | yes |  |
| api_key | string | yes | The provider API key |
| label | string | no |  |
| api_base | string | no | Endpoint for self-hosted or proxied providers (Ollama, vLLM, ...) |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no | Skip it in the default chain: only the agents bound to it use it (admins) |

**Responses:** `200`

### `PATCH /v1/user/credentials/{credential_id}`

Rename, re-point, make default, or share with organization agents (the owner only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| label | string | no |  |
| api_base | string | no |  |
| clear_api_base | boolean | no |  |
| api_key | string | no | The key again: required to change or clear the endpoint |
| default_for_provider | boolean | no |  |
| restricted_to_agents | boolean | no |  |
| shared_with_org_agents | list of string | no | Organization agents that may use this member credential |

**Responses:** `200`

### `DELETE /v1/user/credentials/{credential_id}`

Delete My Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Responses:** `200`

### `POST /v1/user/credentials/{credential_id}/rotate`

Rotate My Credential

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| api_key | string | yes |  |

**Responses:** `200`

## Operations

### `GET /metrics`

Prometheus text exposition of the API's counters, gauges and histograms.

**Responses:** `200`

### `POST /v1/drain`

Marks this replica as draining: new work is refused with 503 while running turns finish. Called by the pod's preStop hook: accepted from the pod itself only, or with the operator's `MAJORDOME_DRAIN_TOKEN` as a bearer token.

**Responses:** `200`

### `GET /v1/ready`

Deep readiness: pings the database and reports code-index stats. A pod that is draining answers 503 so the load balancer stops sending it traffic.

**Responses:** `200`

## Organizations

### `GET /v1/admin/invites`

The organization's invitations, newest first (admin/owner only).

**Responses:** `200`

### `POST /v1/admin/invites`

Invite a person by e-mail; the link expires and works once (admin/owner only).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| email | string | yes |  |
| role | string | no | One of owner \| admin \| member \| viewer |
| lifetime_days | integer | no |  |

**Responses:** `200`

### `DELETE /v1/admin/invites/{invite_id}`

Withdraw an invitation (admin/owner only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| invite_id | path | yes | string |

**Responses:** `200`

### `POST /v1/auth/switch-org`

Make another organization the active one: allowed only for one the caller belongs to.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| org_id | string | yes |  |

**Responses:** `200`

### `POST /v1/invites/accept`

Join the invitation's organization; switch to it with ``POST /v1/auth/switch-org``.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| token | string | yes |  |

**Responses:** `200`

### `GET /v1/me/access`

The caller's role and capabilities in the active organization (for the cockpit: what
to show; the API enforces each of them again).

**Responses:** `200`

### `GET /v1/me/model-access`

Whether a message of the caller can reach a model at all (the cockpit says so before
the first one is sent).

**Responses:** `200`

### `GET /v1/me/organizations`

Every organization the caller belongs to, the active one marked.

**Responses:** `200`

### `GET /v1/organization`

The caller's active organization, by name.

**Responses:** `200`

### `PATCH /v1/organization`

Rename the active organization (admin/owner only). Its id, and so every link and
setting, stays the same.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |

**Responses:** `200`

## Other

### `GET /health`

Static **liveness** signal: healthy while the process runs, no dependency is checked.

Use `/v1/ready` for the database check; conflating the two would restart pods for a
database outage they cannot fix.

**Responses:** `200`

### `GET /v1/health`

Static **liveness** signal: healthy while the process runs, no dependency is checked.

Use `/v1/ready` for the database check; conflating the two would restart pods for a
database outage they cannot fix.

**Responses:** `200`

## Ownership

### `POST /v1/credentials/{credential_id}/move`

Give a provider key to another owner (managing both sides); refused (409, with what
would break) while an agent bound to it would lose it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| credential_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| scope | string | yes | The new owner: 'user', 'team' or 'org' |
| team_id | string | no |  |

**Responses:** `200`

### `POST /v1/ownership/preview`

What moving an object to another owner would do (nothing is moved).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| scope | string | yes | The new owner: 'user', 'team' or 'org' |
| team_id | string | no |  |
| kind | string | yes | agent \| skill \| mcp_server \| knowledge_base \| credential \| sandbox \| mission \| template |
| id | string | yes |  |

**Responses:** `200`

### `POST /v1/sandboxes/{sandbox_id}/move`

Give a sandbox type to a team or the organization (managing both sides); refused (409,
with what would break) while an agent or mission outside the team starts in it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| sandbox_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| scope | string | yes | The new owner: 'user', 'team' or 'org' |
| team_id | string | no |  |

**Responses:** `200`

## Plans

### `POST /v1/sessions/{session_id}/plan/decision`

Approve (in a chosen permission mode, optionally with an edited plan) or reject the plan.

Approving changes the session's permission mode, so it takes the session's owner or an
administrator, and the mode must pass the organization's lock and, for ``bypass``, the
``use_bypass_mode`` capability. Any member who may write to the session can reject.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| action_id | string | yes | The plan's gate |
| approved | boolean | yes |  |
| permission_mode | `ask` / `auto_edit` / `auto` / `bypass` | no | The mode the work continues in; required to approve |
| checklist | list of PlanTaskInput | no | The plan as edited on the card; omit when it was not edited |
| feedback | string | no |  |

**Responses:** `200`

## Preview

### `POST /v1/sessions/{session_id}/preview`

A link to what the session's sandbox serves on a port. It takes write access to the
session: the link sends requests of any method into the sandbox.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| port | integer | yes | A port the app listens on |

**Responses:** `200`

## Processes

### `GET /v1/sessions/{session_id}/processes`

List Session Processes

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/processes/{process_id}/output`

Read Process Output

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| process_id | path | yes | string |
| lines | query | no | integer |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/processes/{process_id}/stop`

Stop Session Process

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| process_id | path | yes | string |

**Responses:** `200`

## repository-setups

### `GET /v1/repository-setups`

The organization's repository setups, by repository and folder.

**Responses:** `200`

### `POST /v1/repository-setups`

Create a repository setup, or update one (with its ``id``).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | no | Identifier; empty to create |
| repository | string | yes | owner/name (with a GitLab group's subgroups), or a pattern such as acme/* |
| folder | string | no | Folder inside the repository, or a pattern such as * for each top-level folder; empty for the repository's root |
| command | string | yes | Bash commands, run in that folder |
| timeout_seconds | integer | no |  |
| enabled | boolean | no |  |
| blocks_on_failure | boolean | no | Refuse the agent's commands in the folder when this setup fails; otherwise they run with a warning |
| updated_at | integer | no | Last change, epoch seconds |

**Responses:** `200`

### `DELETE /v1/repository-setups/{setup_id}`

Delete a repository setup; workspaces it already prepared stay as they are.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| setup_id | path | yes | string |

**Responses:** `200`

## Sandboxes

### `POST /v1/admin/sandboxes`

Create Sandbox

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| image | string | yes |  |
| description | string | no |  |
| capabilities | list of string | no |  |
| is_default | boolean | no |  |
| profile | string | no |  |
| cpu_limit | string | no |  |
| memory_limit | string | no |  |
| disk_size | string | no |  |
| release_after_days | integer | no |  |
| env | list of SandboxEnvVar | no |  |

**Responses:** `200`

### `GET /v1/admin/sandboxes/profiles`

The placement profiles this deployment's operator defined, to choose per sandbox type.

**Responses:** `200`

### `PATCH /v1/admin/sandboxes/{sandbox_id}`

Update Sandbox

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| sandbox_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| image | string | no |  |
| description | string | no |  |
| capabilities | list of string | no |  |
| is_default | boolean | no |  |
| profile | string | no |  |
| cpu_limit | string | no |  |
| memory_limit | string | no |  |
| disk_size | string | no |  |
| release_after_days | integer | no |  |
| env | list of SandboxEnvVar | no |  |

**Responses:** `200`

### `DELETE /v1/admin/sandboxes/{sandbox_id}`

Delete Sandbox

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| sandbox_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sandboxes`

The types the caller may pick: the organization's and their teams' (every team's for an
administrator); the variables only of the types they manage.

**Responses:** `200`

### `POST /v1/teams/{team_id}/sandboxes`

Offer a sandbox type to the team (its administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| image | string | yes |  |
| description | string | no |  |
| capabilities | list of string | no |  |
| is_default | boolean | no |  |
| profile | string | no |  |
| cpu_limit | string | no |  |
| memory_limit | string | no |  |
| disk_size | string | no |  |
| release_after_days | integer | no |  |
| env | list of SandboxEnvVar | no |  |

**Responses:** `200`

### `PATCH /v1/teams/{team_id}/sandboxes/{sandbox_id}`

Update Team Sandbox

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| sandbox_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| image | string | no |  |
| description | string | no |  |
| capabilities | list of string | no |  |
| is_default | boolean | no |  |
| profile | string | no |  |
| cpu_limit | string | no |  |
| memory_limit | string | no |  |
| disk_size | string | no |  |
| release_after_days | integer | no |  |
| env | list of SandboxEnvVar | no |  |

**Responses:** `200`

### `DELETE /v1/teams/{team_id}/sandboxes/{sandbox_id}`

Delete Team Sandbox

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| sandbox_id | path | yes | string |

**Responses:** `200`

## SCIM

### `GET /v1/scim/v2/Groups`

The groups the provider pushed. Filters: `displayName`, `externalId`, `id`, `members`.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| filter | query | no | string |
| startIndex | query | no | integer |
| count | query | no | integer |
| attributes | query | no | string |
| excludedAttributes | query | no | string |

**Responses:** `200`

### `POST /v1/scim/v2/Groups`

Push a group. It gives a role or teams only as an administrator said under
`/v1/admin/identity-provider`. Refused (409) when the name is taken.

**Responses:** `201`

### `GET /v1/scim/v2/Groups/{group_id}`

One group, with its members unless `excludedAttributes=members`.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| group_id | path | yes | string |
| attributes | query | no | string |
| excludedAttributes | query | no | string |

**Responses:** `200`

### `PUT /v1/scim/v2/Groups/{group_id}`

Replace a group: its name and everybody in it.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| group_id | path | yes | string |

**Responses:** `200`

### `PATCH /v1/scim/v2/Groups/{group_id}`

Rename a group, or add, remove or replace people in it; what the group gives them follows
at once.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| group_id | path | yes | string |

**Responses:** `200`

### `DELETE /v1/scim/v2/Groups/{group_id}`

Delete a group: what it gave its people is taken back.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| group_id | path | yes | string |

**Responses:** `204`

### `GET /v1/scim/v2/ResourceTypes`

The two kinds of resource: users and groups.

**Responses:** `200`

### `GET /v1/scim/v2/ServiceProviderConfig`

What this SCIM service supports.

**Responses:** `200`

### `GET /v1/scim/v2/Users`

The people the provider provisioned. Filters: `userName`, `externalId`, `id`,
`displayName`, `emails.value`, `active`.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| filter | query | no | string |
| startIndex | query | no | integer |
| count | query | no | integer |
| attributes | query | no | string |
| excludedAttributes | query | no | string |

**Responses:** `200`

### `POST /v1/scim/v2/Users`

Provision a person. They enter the organization at their first sign-in with the address,
or keep the membership they have. Refused (409) when the `userName` is taken, and for
somebody an administrator removed, whom only an invitation lets back.

**Responses:** `201`

### `GET /v1/scim/v2/Users/{user_id}`

One provisioned person.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |
| attributes | query | no | string |
| excludedAttributes | query | no | string |

**Responses:** `200`

### `PUT /v1/scim/v2/Users/{user_id}`

Replace what is known of a person; `active` changes their access as `PATCH` does, and
leaves it alone when it is not sent.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `200`

### `PATCH /v1/scim/v2/Users/{user_id}`

Change a person. `active: false` ends their access as removing a member does: sign-ins,
API tokens, keys and runners stop, personal missions are paused, within 15 seconds.
`active: true` gives the access back, not what was revoked. Refused (409) for the last owner
or administrator, and to activate somebody an administrator removed.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `200`

### `DELETE /v1/scim/v2/Users/{user_id}`

End a person's access, as `active: false` does, and forget what was provisioned.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| user_id | path | yes | string |

**Responses:** `204`

## Sessions

### `GET /v1/sessions`

List one keyset page of sessions, newest ``(updated_at, session_id)`` first.

The list is always the authenticated identity's organization. Administrators see their
own sessions like everyone else unless they ask for the whole organization.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| scope | query | no | `mine` / `organization` |
| view | query | no | `all` / `personal` / `team` / `shared` |
| limit | query | no | integer |
| cursor | query | no | string |
| archived | query | no | boolean |
| q | query | no | string |

**Responses:** `200`

### `PATCH /v1/sessions/{session_id}/flags`

Pin or archive one session and broadcast the change to other tabs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| is_pinned | boolean | no | New pinned state |
| is_archived | boolean | no | New archived state |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/fork`

Branch a session into a new one with its own history and workspace.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| up_to_turn | integer | no | Copy history through the Nth user turn, inclusive of its assistant response. Omit to copy the entire conversation. |
| title | string | no | Optional title for the fork |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/participants`

The authors of the session's messages with their names (a guest's name is its platform's
placeholder: the web app shows the name the platform gave with each message instead).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/rewind`

Remove every turn after ``target_turn`` from the conversation. Files, branches and
artifacts stay as they are, unless ``restore_files`` asks for the files too.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| target_turn | integer | yes | The turn index (1-indexed user turn) to rewind back to. |
| expected_turns | integer | no | How many turns the conversation had when the person decided. When it has another number by now (someone else went on, or back), nothing is changed. |
| restore_files | boolean | no | Also put each repository's files back as they were after that turn. Their current state is saved as a checkpoint first, and branches never move. Needs a running sandbox. |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/search`

Find the messages of a session's whole history that contain ``q`` (case-insensitive).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| q | query | yes | string |
| limit | query | no | integer |

**Responses:** `200`

## Sessions & Telemetry

### `GET /v1/admin/results`

The pull requests the agent opened (administrators): how many were merged, and what they
cost, by mission, agent and team.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| days | query | no | integer |

**Responses:** `200`

### `GET /v1/admin/results/pull-requests.csv`

The same pull requests as a CSV file, one line each (administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| days | query | no | integer |

**Responses:** `200`

### `GET /v1/admin/settings/{domain}`

The organization's values, locks and where each value comes from (admin only).

``provenance`` says, per key, whether the value is the platform default, the operator's
(``instance``: an environment variable, read-only here) or the organization's own.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |

**Responses:** `200`

### `PUT /v1/admin/settings/{domain}`

Save the organization's defaults and locked keys for a domain (admin only).

Without ``base_config`` the body replaces what is stored. With it (the values the caller was
shown for the keys it changes), only those keys change: a key in ``base_config`` and not in
``config`` is removed and follows the default again.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| config | object | yes | Organization default settings |
| locked_keys | list of string | no | Keys that users are prohibited from overriding |
| base_config | object | no | The values the form showed. With it, only what differs from them is saved, so two people saving at once keep both changes; without it the domain is replaced |
| base_locked_keys | list of string | no | The locks the form showed |

**Responses:** `200`

### `GET /v1/knowledge/bases`

The knowledge bases the caller may use: the organization's, their teams' and their own.

**Responses:** `200`

### `POST /v1/knowledge/bases`

Create a pgvector knowledge base owned by the caller, one of their teams or the
organization.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes | Collection name |
| description | string | no | Collection description |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team objects |
| embedding_model | string | no | Embedding model identifier |
| hybrid_search | boolean | no | Enable hybrid BM25/vector search |

**Responses:** `200`

### `PATCH /v1/knowledge/bases/{kb_id}`

Rename a knowledge base or move it to another owner (whoever manages it, and for a move
the destination too).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kb_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| description | string | no |  |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team objects |

**Responses:** `200`

### `DELETE /v1/knowledge/bases/{kb_id}`

Delete a Knowledge Base collection and cascade delete documents and chunks.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kb_id | path | yes | string |

**Responses:** `200`

### `POST /v1/knowledge/bases/{kb_id}/documents`

Ingest, chunk, and embed a document into the Knowledge Base (whoever manages it).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kb_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| title | string | yes | Document title |
| content | string | yes | Raw text or markdown content |
| source_type | string | no | Document source type (text, file, url) |
| metadata | object | no | Metadata dictionary |

**Responses:** `200`

### `POST /v1/knowledge/bases/{kb_id}/import`

Import documents from a web page, a documentation site, a PDF or a repository's docs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kb_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| kind | `url` / `site` / `pdf` / `repository` | yes |  |
| url | string | no |  |
| repository | string | no |  |
| path | string | no |  |
| title | string | no |  |
| content_base64 | string | no |  |
| max_pages | integer | no |  |

**Responses:** `200`

### `POST /v1/knowledge/bases/{kb_id}/query`

Execute cosine similarity search against pgvector chunks.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| kb_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| query | string | yes | Natural language search query |
| limit | integer | no | Max result chunks |

**Responses:** `200`

### `GET /v1/models`

Return available LLM models and sandbox execution driver status.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| scope | query | no | `session` / `agents` |

**Responses:** `200`

### `POST /v1/remote-images`

Fetch an image from another site for the reader who asked for it.

PNG, JPEG, GIF, WebP, BMP and ICO only: an SVG is a document that can run script.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| url | string | yes | The image's http or https address |
| automatic | boolean | no | Nobody clicked: every host on the way, redirects included, must be trusted |

**Responses:** `200`

### `GET /v1/remote-images/hosts`

The hosts whose images show without a click (the organization's `general.image_hosts`).

**Responses:** `200`

### `POST /v1/sessions`

Create a new agent session with optional sandbox provisioning.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| title | string | no | Session title or task name |
| tenant_org_id | string | no | Organization ID |
| tenant_user_id | string | no | User ID |
| agent_id | string | no | The session's agent; omitted, the caller's default agent (their own, their team's, the organization's) when one is set and usable |
| model | string | no | Optional model override |
| mode | `agent` / `direct` | no | 'direct' runs the first turn without an agent, on `model` with every tool |
| initial_prompt | string | no | Initial prompt to ignite the first turn on creation |
| message_id | string | no | Your own id for the first message. Creating again with it returns the session it made and starts nothing twice, so a request whose answer was lost can be repeated |
| sandbox_id | string | no | A sandbox from the organization's catalogue (GET /v1/sandboxes); empty uses the catalogue's default |
| container_image | string | no | An image from the catalogue; prefer sandbox_id |
| is_shared | boolean | no | Whether session is shared with organization |
| collaborators | list of string | no | List of user IDs with shared access |
| permission_mode | string | no | Supervision level: plan, ask, auto_edit, auto or bypass (default follows settings) |
| metadata | object | no | Client-settable session metadata (inference_mode, selected_model, agent_id) |

**Responses:** `200`

### `POST /v1/sessions/cleanup`

Delete the organization's sessions that nobody has used for `idle_days` days, with their
workspaces, snapshots and files (administrators only).

One that is working or waiting for something is kept however old it is, and a shared one
unless `include_shared` says otherwise. A call deletes at most 200: call again until
`cleaned_sessions` is 0.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| idle_days | integer | yes | Unused for at least this many days |
| include_shared | boolean | no | Shared sessions too: those opened to others, and the threads of chats |

**Responses:** `200`

### `POST /v1/sessions/reset`

Delete every session the caller owns and seat them in a fresh blank session.

Only the caller's own sessions go, administrators included: sessions shared with them
and other members' sessions are kept.

**Responses:** `200`

### `GET /v1/sessions/{session_id}`

Retrieve session record and metadata.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| tail | query | no | integer |

**Responses:** `200`

### `PATCH /v1/sessions/{session_id}`

Update an existing session's bound agent persona, title, sharing status, or metadata.

The answer leaves the conversation out; read it with `GET /v1/sessions/{session_id}`.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| title | string | no | Updated session title |
| agent_id | string | no | Updated bound agent persona ID |
| is_shared | boolean | no | Updated session sharing status |
| collaborators | list of string | no | Updated collaborator IDs |
| checklist | list of object | no | Updated task checklist |
| conversation_history | list of object | no | Updated conversation messages |
| metadata | object | no | Metadata updates |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}`

Delete a session record and tear down any associated sandbox workspace.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/approvals/{action_id}`

Approve or deny an agent confirmation gate.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| action_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| approved | boolean | yes | True if approved, False if denied |
| remember | `session` / `repository` | no | With approved: also allow later calls without asking: 'session' (this tool in this session) or 'repository' (this command in this repository, in all your sessions). Only a scope the approval offered (remember_options) is saved. |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/git`

The active repository's branch against its base, its commits, and its pull request.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/git/commit`

Commit every change in the active repository, under the organization's authorship and
signing policy (as the agent's ``git_commit``).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| message | string | yes |  |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/git/pull-request`

Publish the branch and open a pull request (as the agent's ``git_open_pr``).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| title | string | yes |  |
| body | string | no |  |
| base | string | no |  |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/git/push`

Publish the branch through the platform's publish path (as the agent's ``git_push``).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/messages`

Fetch a page of earlier messages from a session's conversation history.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| before_index | query | no | integer |
| limit | query | no | integer |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/questions/{question_id}`

Submit choice or write-in to an in-stream Interactive Decision Card.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| question_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| selected_options | list of string | yes | Selected options from choices |
| custom_text | string | no | Optional custom user clarification text |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/queued-messages`

Messages sent during a turn that no turn has taken yet, oldest first.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}/queued-messages/{message_id}`

Withdraw a message sent during a turn (steering it or queued after it) that no turn has
taken yet.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| message_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/share`

**Deprecated**: kept for one release, then removed.

Share session across organization members or configure specific collaborators.

Use `PUT /v1/sessions/{session_id}/sharing`.

The answer leaves the conversation out; read it with `GET /v1/sessions/{session_id}`.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| is_shared | boolean | yes | Whether session is shared across organization members |
| collaborators | list of string | no | List of authorized user IDs |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/turns`

Dispatch user prompt to the ReAct engine in the background.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| prompt | string | no | Instruction or steer message for the agent; may be empty when files are attached |
| delivery | `steer` / `queue` | no | While a turn of the session runs: 'steer' joins it at its next step, 'queue' runs after it as a turn of its own. Ignored when no turn runs |
| message_id | string | no | Your own id for this message. Posting it again to the same session does nothing, so a request whose answer was lost can safely be repeated |
| model | string | no | Override LLM model name |
| agent_id | string | no | The agent for this turn; empty keeps the session's |
| mode | `agent` / `direct` | no | 'direct' runs this turn without an agent, on `model` with every tool; empty keeps the session's mode |
| attachment_ids | list of string | no | Attachment ids to attach to this turn only (never re-sent on later turns) |
| reasoning_effort | `none` / `minimal` / `low` / `medium` / `high` | no | Override reasoning effort for this turn ('none', 'minimal', 'low', 'medium', 'high') |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}/turns`

Halt current autonomous execution immediately.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/usage`

Tokens and cost of one session: in total, per turn and per model.

From the usage ledger, which records each model call as it happens, so a turn that is still
running is included. Per-turn figures need the PostgreSQL store (they come from the turns'
start times); without it only the totals are returned.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/settings-schema`

Every settings domain's fields (type, policy, default, constraints) for form rendering.

The cockpit builds its organization and member settings forms from this, so a field
exists in the UI if and only if it is declared in the registry.

**Responses:** `200`

### `GET /v1/settings/org/usage`

This month's token and dollar spend for the organization, from the persisted ledger,
in total and grouped by agent; administrators also get it grouped by credential and member.

**Responses:** `200`

### `GET /v1/settings/user/usage`

This month's personal token and cost usage, from the persisted ledger.

**Responses:** `200`

### `GET /v1/settings/{domain}`

Retrieve cascading settings for the current user and organization.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |

**Responses:** `200`

### `PUT /v1/settings/{domain}`

Save member overrides for a domain; org-managed or locked keys are rejected.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| overrides | object | yes | Map of key-value user overrides |

**Responses:** `200`

### `DELETE /v1/settings/{domain}`

Reset member overrides for a domain back to organization defaults.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |

**Responses:** `200`

### `DELETE /v1/settings/{domain}/{key}`

Remove one personal override: the setting follows the organization's value again,
including its later changes.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| domain | path | yes | string |
| key | path | yes | string |

**Responses:** `200`

### `GET /v1/skills`

The custom skills the caller may use: the organization's, their teams' and their own,
each with the external source it is synchronised with, if any.

**Responses:** `200`

### `POST /v1/skills`

Create or update a custom prompt skill owned by the caller, one of their teams or the
organization (moving it needs the right to manage it on both sides). An owner has one skill
per name: saving a name they use updates it, and renaming onto one is refused (409).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| id | string | no | Existing skill ID when updating |
| name | string | no | Skill name; the title is used when omitted (one of the two) |
| title | string | no | Display title; the name when omitted |
| description | string | no | Skill purpose summary |
| body | string | no | Prompt instructions and guidelines |
| code | string | no | Legacy code fallback |
| signature | string | no | Function signature |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team objects |
| is_active | boolean | no | Whether skill is active |
| files | list of SkillFileRequest | no | The files the skill carries: absent or null keeps the current ones, [] removes them, a list replaces them. |

**Responses:** `200`

### `POST /v1/skills/import`

**Deprecated**: kept for one release, then removed.

Create or update a prompt skill from a ``SKILL.md`` document (front matter + body).

Use `POST /v1/skills/parse`, then `POST /v1/skills`.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| markdown | string | yes | Contents of a SKILL.md file |
| scope | string | no | Owner: 'org', 'team' or 'user' |
| team_id | string | no | Owning team for team objects |

**Responses:** `200`

### `POST /v1/skills/parse`

Read an uploaded skill (its ``SKILL.md`` alone, or its folder zipped as Claude and Codex
package one) into a draft for the editor. Nothing is saved; text files up to the skill
bounds are carried, the other entries are listed with the reason they were left out.

**Responses:** `200`

### `GET /v1/skills/starter`

The shipped instruction skills and whether the organization offers each
(``general.starter_skills``; administrators switch them on and off).

**Responses:** `200`

### `DELETE /v1/skills/{skill_id}`

Delete a custom skill (whoever may manage its owner).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| skill_id | path | yes | string |

**Responses:** `200`

### `POST /v1/skills/{skill_id}/change-request`

Propose a change to a skill that follows an external source: a pull request on its
repository, opened with the caller's linked GitHub account. Nothing changes here until it
is merged and the source is synchronised.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| skill_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| description | string | no | New description |
| body | string | yes | New instructions |
| title | string | no | New name; unchanged when omitted |
| summary | string | no | One line for the pull request's title |

**Responses:** `200`

### `GET /v1/skills/{skill_id}/files`

The files a skill carries, contents included. Only the editor asks for them: the list of
skills names their paths, never their text.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| skill_id | path | yes | string |

**Responses:** `200`

### `GET /v1/skills/{skill_id}/versions`

The last versions kept of a skill, latest first: what it held before each change.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| skill_id | path | yes | string |

**Responses:** `200`

### `POST /v1/skills/{skill_id}/versions/{version_id}/restore`

Put a kept version back, instructions and files (whoever may manage the skill). A skill
of a source stays linked and takes the repository's content again at the next change.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| skill_id | path | yes | string |
| version_id | path | yes | string |

**Responses:** `200`

### `GET /v1/slack/status`

The state of each of the organization's Slack bots, the same whichever server answers.

**Responses:** `200`

### `POST /v1/slack/test`

Ask Slack whether it accepts the token of each of the organization's running bots.

**Responses:** `200`

### `GET /v1/user/credentials/github`

Return status of currently linked GitHub account or fallback.

**Responses:** `200`

### `DELETE /v1/user/credentials/github`

Unlink and delete stored GitHub credentials for the current user.

**Responses:** `200`

### `POST /v1/user/credentials/github/link`

**Deprecated**: kept for one release, then removed.

Link a GitHub account by storing its access token encrypted.

Use `POST /v1/user/credentials/github/pat`, or connect through GitHub in the web app.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| access_token | string | yes |  |
| username | string | no |  |
| avatar_url | string | no |  |
| scopes | list of string | no |  |
| auth_type | string | no |  |

**Responses:** `200`

### `POST /v1/user/credentials/github/pat`

Validate and store a Personal Access Token (PAT) for the current user.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| pat | string | yes |  |

**Responses:** `200`

### `POST /v1/user/credentials/github/test`

**Deprecated**: kept for one release, then removed.

Test a provided token or current stored token against GitHub API.

Saving a token with `POST /v1/user/credentials/github/pat` checks it.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| pat | string | no |  |

**Responses:** `200`

### `GET /v1/user/git-signing`

The member's imported GPG signing key (never the private key) and whether it is in use.

**Responses:** `200`

### `PUT /v1/user/git-signing`

Import a GPG private key: it is validated by GnuPG, then stored encrypted.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| private_key | string | yes | Armored GPG private key (gpg --armor --export-secret-keys KEY_ID) |
| passphrase | string | no | The key's passphrase, if it has one |
| commit_email | string | no | The e-mail commits carry; must be an identity of the key. Optional when the key has exactly one. |

**Responses:** `200`

### `DELETE /v1/user/git-signing`

Remove the member's imported signing key.

**Responses:** `200`

## Sharing

### `GET /v1/sessions/{session_id}/sharing`

Get Sharing

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/sessions/{session_id}/sharing`

Share with the whole organization and/or exactly the members with these emails and the
members of these teams.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| org_wide | boolean | no |  |
| emails | list of string | no |  |
| team_ids | list of string | no | Teams of the organization to share with |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/sharing/link`

Create (or replace) the read-only public link; the previous link stops working.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| expires_in_days | integer | no |  |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}/sharing/link`

Revoke Public Link

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/shared/{token}`

The conversation behind a public link: no sign-in, read-only, never cached.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| token | path | yes | string |

**Responses:** `200`

## Slack

### `GET /v1/admin/slack/bots`

List all configured Slack bots for the caller's organization.

**Responses:** `200`

### `POST /v1/admin/slack/bots`

Register a new Slack bot with its encrypted tokens and identity.

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| bot_token | string | yes | Slack bot token starting with xoxb- |
| app_token | string | yes | Slack app-level token starting with xapp- |
| slash_command | string | no | Empty: named after the bot's handle |
| agent_id | string | no |  |
| response_mode | string | no |  |
| respond_in_dms | boolean | no |  |
| listen_channels | list of string | no |  |
| private_reaction | string | no |  |
| router | object | no |  |
| policy | object | no |  |
| enabled | boolean | no |  |

**Responses:** `201`

### `GET /v1/admin/slack/bots/{bot_id}`

Get details of a single Slack bot (tokens omitted).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/admin/slack/bots/{bot_id}`

Update a Slack bot's configuration or rotate its tokens.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| bot_token | string | no |  |
| app_token | string | no |  |
| slash_command | string | no |  |
| agent_id | string | no |  |
| response_mode | string | no |  |
| respond_in_dms | boolean | no |  |
| listen_channels | list of string | no |  |
| private_reaction | string | no |  |
| router | object | no |  |
| policy | object | no |  |
| enabled | boolean | no |  |
| oauth_client_id | string | no | The Slack app's client ID (Basic Information > App Credentials), with `oauth_client_secret`; both empty remove the client |
| oauth_client_secret | string | no | The Slack app's client secret |

**Responses:** `200`

### `DELETE /v1/admin/slack/bots/{bot_id}`

Remove a Slack bot and stop its background connection.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Responses:** `200`

### `GET /v1/admin/slack/bots/{bot_id}/decisions`

List recent routing decisions recorded for this bot.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |
| limit | query | no | integer |

**Responses:** `200`

### `GET /v1/admin/slack/bots/{bot_id}/manifest`

Generate the Slack app manifest JSON for this bot based on its configuration.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Responses:** `200`

### `POST /v1/admin/slack/bots/{bot_id}/router/try`

Classify a sample message with the bot's router without storing a decision.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| text | string | yes |  |
| thread_excerpt | string | no |  |

**Responses:** `200`

### `POST /v1/admin/slack/bots/{bot_id}/test`

Validate a bot's stored tokens with Slack, and refresh what Slack says about the bot
(its display name changes when the app's manifest does).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| bot_id | path | yes | string |

**Responses:** `200`

### `GET /v1/admin/slack/workspace`

Get Workspace Binding

**Responses:** `200`

### `PUT /v1/admin/slack/workspace`

Bind the currently connected Slack workspace to the administrator's organization.

**Responses:** `200`

### `DELETE /v1/admin/slack/workspace`

Unbind Connected Workspace

**Responses:** `200`

### `GET /v1/slack/connect/callback`

Slack sends the browser back here: the code becomes the connection of the member who
started it (checked against who is signed in now).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| state | query | no | string |
| code | query | no | string |
| error | query | no | string |

**Responses:** `200`

### `POST /v1/slack/connect/start`

Slack's approval page for the member, and an HttpOnly cookie for the way back.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| return_to | query | no | string |

**Responses:** `200`

### `GET /v1/slack/connection`

Whether the signed-in member's Slack account is connected, and with which scopes.

**Responses:** `200`

### `DELETE /v1/slack/connection`

Revoke the member's Slack token and unlink their Slack user.

**Responses:** `200`

### `GET /v1/slack/session-owner`

Whether the signed-in member can open ``session_id`` by connecting its Slack owner.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | query | yes | string |

**Responses:** `200`

## Spend limits

### `GET /v1/admin/spend-limits`

The organization's spend limits, with what each has used in its current window.

**Responses:** `200`

### `POST /v1/admin/spend-limits`

Add a spend limit (needs ``manage_spend_limits``).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| subject_kind | `org` / `team` / `member` / `agent` / `agent_member` / `slack_workspace` | yes |  |
| subject_id | string | no |  |
| member_id | string | no |  |
| period | `day` / `week` / `month` / `rolling_24h` / `rolling_7d` / `session` / `turn` | yes |  |
| amount_usd | number | yes |  |
| mode | `warn` / `block` | no |  |
| warn_at_percent | integer | no |  |
| is_ceiling | boolean | no |  |

**Responses:** `200`

### `PATCH /v1/admin/spend-limits/{limit_id}`

Update Spend Limit

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| limit_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| amount_usd | number | no |  |
| mode | `warn` / `block` | no |  |
| warn_at_percent | integer | no |  |
| is_ceiling | boolean | no |  |

**Responses:** `200`

### `DELETE /v1/admin/spend-limits/{limit_id}`

Delete Spend Limit

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| limit_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/spend`

What the caller has left under the limits of this session (the header chip).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| agent_id | query | no | string |

**Responses:** `200`

### `GET /v1/teams/{team_id}/spend-limits`

The limits that count the team's spend (the organization's and its own), with what
each has used (the team's administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Responses:** `200`

### `POST /v1/teams/{team_id}/spend-limits`

Add a limit the team owns, on the team or one of its agents.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| subject_kind | `org` / `team` / `member` / `agent` / `agent_member` / `slack_workspace` | yes |  |
| subject_id | string | no |  |
| member_id | string | no |  |
| period | `day` / `week` / `month` / `rolling_24h` / `rolling_7d` / `session` / `turn` | yes |  |
| amount_usd | number | yes |  |
| mode | `warn` / `block` | no |  |
| warn_at_percent | integer | no |  |
| is_ceiling | boolean | no |  |

**Responses:** `200`

### `PATCH /v1/teams/{team_id}/spend-limits/{limit_id}`

Update Team Spend Limit

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| limit_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| amount_usd | number | no |  |
| mode | `warn` / `block` | no |  |
| warn_at_percent | integer | no |  |
| is_ceiling | boolean | no |  |

**Responses:** `200`

### `DELETE /v1/teams/{team_id}/spend-limits/{limit_id}`

Delete Team Spend Limit

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| limit_id | path | yes | string |

**Responses:** `200`

## Subagents

### `GET /v1/sessions/{session_id}/background-subagents`

The background subagents of the session that have not ended. Stopping a turn leaves them
running.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `DELETE /v1/sessions/{session_id}/background-subagents`

Stop every background subagent of the session ("Cancel all"), keeping what each had found
in its transcript. The turn, if one runs, goes on.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/subagents`

List delegated subagent executions for a session

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/subagents/{subagent_id}`

Get detailed transcript and messages for a delegated subagent

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| subagent_id | path | yes | string |

**Responses:** `200`

## System

### `GET /v1/version`

The running release, or `dev` for a build that is not a tagged release.

**Responses:** `200`

## Teams

### `GET /v1/teams`

The organization's teams, with the caller's role in each.

**Responses:** `200`

### `POST /v1/teams`

Create a team (organization administrators only).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| description | string | no |  |

**Responses:** `201`

### `PATCH /v1/teams/{team_id}`

Rename a team or change its description (its administrators, or the organization's).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | no |  |
| description | string | no |  |

**Responses:** `200`

### `DELETE /v1/teams/{team_id}`

Delete a team that owns nothing (organization administrators only).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Responses:** `204`

### `GET /v1/teams/{team_id}/candidates`

Members of the organization a team administrator can add (not already in the team).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| q | query | no | string |

**Responses:** `200`

### `GET /v1/teams/{team_id}/members`

Who is in the team, and what it owns (its members and administrators).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |

**Responses:** `200`

### `PUT /v1/teams/{team_id}/members/{user_id}`

Add a member of the organization to the team, or change their team role.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| user_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| role | string | no | admin \| member |

**Responses:** `200`

### `DELETE /v1/teams/{team_id}/members/{user_id}`

Remove someone from the team (its administrators), or leave it (oneself).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| user_id | path | yes | string |

**Responses:** `204`

### `GET /v1/teams/{team_id}/settings/{domain}`

The team's defaults for a domain, used in the turns of the team's agents (its
administrators). A member's own choice still wins; the organization's locks still hold.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| domain | path | yes | string |

**Responses:** `200`

### `PUT /v1/teams/{team_id}/settings/{domain}`

Replace the team's defaults for a domain (organization defaults only, not a key the
organization locked).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| team_id | path | yes | string |
| domain | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| config | object | no | The team's defaults; only organization defaults |
| base_config | object | no | The values the form showed. With it, only what differs from them is saved, so two people saving at once keep both changes; without it the defaults are replaced |

**Responses:** `200`

## Templates

### `GET /v1/templates`

The organization's templates, the caller's teams' and their own; ``blocked`` marks those
naming an agent the caller may no longer use.

**Responses:** `200`

### `POST /v1/templates`

Create Template

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| description | string | no |  |
| prompt | string | yes |  |
| scope | string | no |  |
| team_id | string | no |  |
| agent_id | string | no |  |
| git_repo | string | no |  |
| git_branch | string | no |  |
| permission_mode | string | no |  |

**Responses:** `200`

### `PUT /v1/templates/{template_id}`

Replace a template; naming another owner moves it (managing both sides).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| template_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| name | string | yes |  |
| description | string | no |  |
| prompt | string | yes |  |
| scope | string | no |  |
| team_id | string | no |  |
| agent_id | string | no |  |
| git_repo | string | no |  |
| git_branch | string | no |  |
| permission_mode | string | no |  |

**Responses:** `200`

### `DELETE /v1/templates/{template_id}`

Delete Template

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| template_id | path | yes | string |

**Responses:** `200`

### `POST /v1/templates/{template_id}/start`

Start a session from the template (the opening prompt runs immediately); refused (403)
while the template is blocked.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| template_id | path | yes | string |

**Responses:** `200`

## Tools

### `GET /v1/tools`

The full tool catalog: each tool's name, description, group (its built-in domain or
toolset), the approval it needs and whether it is a core tool.

**Responses:** `200`

### `POST /v1/tools/loading-preview`

Which of an agent's tools are sent with every step and which wait to be loaded (the same
rule a turn applies).

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| active_tools | list of string | no | MCP tools kept active (sent with every step), or patterns |
| tool_names | list of string | no | The tools the agent may use |

**Responses:** `200`

## Turn Traces

### `GET /v1/sessions/{session_id}/turns`

List the persisted turn traces of one session for the cockpit turn inspector.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| limit | query | no | integer |
| offset | query | no | integer |

**Responses:** `200`

## Workspace

### `GET /v1/sessions/{session_id}/workspace/file`

Read Workspace File

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| path | query | yes | string |

**Responses:** `200`

### `PUT /v1/sessions/{session_id}/workspace/file`

Write Workspace File

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| path | string | yes |  |
| content | string | yes |  |
| base_version | string | no | The version that was read: the save is refused if the file changed since |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/workspace/raw`

An image from the workspace (screenshots, assets) for the browser's preview.

Images only, served with a ``sandbox`` content-security-policy: an SVG is a document that
can carry script, and this is content the agent (or the repository) produced.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| path | query | yes | string |

**Responses:** `200`

### `GET /v1/sessions/{session_id}/workspace/tree`

List Directory

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| path | query | no | string |

**Responses:** `200`

## Workspace snapshots

### `GET /v1/sessions/{session_id}/snapshots`

The session's workspace snapshots, oldest first.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Responses:** `200`

### `POST /v1/sessions/{session_id}/snapshots`

Save the whole workspace now (the oldest snapshot past the organization's limit goes).

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |

**Request body**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| label | string | no |  |

**Responses:** `201`

### `DELETE /v1/sessions/{session_id}/snapshots/{snapshot_id}`

Delete a snapshot and its storage.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| snapshot_id | path | yes | string |

**Responses:** `204`

### `POST /v1/sessions/{session_id}/snapshots/{snapshot_id}/restore`

Replace the workspace with a snapshot; the sandbox restarts on it at the next command.
Refused while a turn runs.

**Parameters**

| Name | In | Required | Type |
| :--- | :--- | :--- | :--- |
| session_id | path | yes | string |
| snapshot_id | path | yes | string |

**Responses:** `200`
