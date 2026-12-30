---
title: WebSocket protocol
description: "Follow a session live: connection, events and reconnection."
---

For real-time telemetry, low-latency log streaming, and immediate decision gate interaction, Majordome provides a bidirectional WebSocket protocol.

---

## 1. Connection Handshake

Connect to the session's WebSocket channel:

```text
ws://<host>:8000/v1/sessions/{session_id}/ws?session_id={session_id}[&token=<jwt-auth-token>]
```

Upon connection the server rehydrates the session and emits a state sync frame:

```json
{
  "type": "sync",
  "session_id": "sess-9a8b7c6d",
  "session": {
    "session_id": "sess-9a8b7c6d",
    "title": "Mission Alpha",
    "status": "idle"
  },
  "running_turn": null,
  "goal": null,
  "last_seq": 411,
  "catch_up": null
}
```

`goal` is the long task that may still continue by itself, with the fields of `goal_updated` (§ events), or `null`.

`catch_up` is `null` for an idle session. When a turn is still running (or ended while the
session record was being read) it is `{"from_seq": 398, "record_seq": 410, "events": [...]}`: the events the
record cannot hold yet, to apply on top of `session`. `session` was read after the event `record_seq`: a `plan_decided` up to it carries a `permission_mode` the record already has, or that the person has changed since, so do not apply it. `running_turn` provides the in-flight turn metadata, `current_reasoning` and `current_text` (what it has streamed since its last step: the thought in progress, and a preface or the answer so far), `seq` (the sequence those two cover through: every `token`/`reasoning_token` up to it is in them, none after it), and its completed steps (`steps` list with `id`, `name`, `arguments`, `result`, `status`, `duration_ms`, `redacted`, `seq`, and `reasoning`: what the model thought before the call, on the first call of each step) so a client connecting or refreshing mid-turn renders the full flight log without waiting for the turn to complete. Events are idempotent by `seq`, and
tokens of an answer that is already stored are ignored, so overlap with the record is safe. `catch_up` starts where the running turn began, so it also holds the events of the steps `running_turn` already lists: a client showing them skips the catch-up's `tool_started` for a listed call, and every `token`/`reasoning_token` up to `running_turn.seq` (or, without it, up to the highest step `seq`, the sequence just after that step's `tool_completed`), in the catch-up and among the live events that follow alike. On a replica that is not running the turn, `running_turn` holds the stored steps and the live part reported by the replica that is, and there may be no `catch_up`. A client that applies a `sync` with a `catch_up` must rewind its resume cursor to `from_seq` first: the snapshot replaced the transcript, so anything it had applied beyond that point has to be applied again.

A turn is over when a `status_changed` event with `"final": true` arrives. Its `status` is `completed`, `waiting`, `cancelled` or `error`, and its `outcome` says how the turn ended: `completed`, `step_limit` (it answered with what it had at the step limit), `cost_limit` (it reached its cost limit; its last message says what was left undone), `waiting`, `cancelled` (a person stopped it) or `failed`. The orchestrator also reports `completed` earlier, before the answer is stored, which is why that one does not carry the flag. A failed turn's closing status, and its `error` event, carry `error_kind`: `provider` (keys, quota or an outage at the provider), `budget` (a spend limit), `model` (the model is unknown or not allowed), `sandbox` (the workspace), `access` (the sender may not use the session's agent) or `internal`, so a client can offer the right way out without reading the message. A turn of an agent that runs an external harness (Claude Code, Codex) may also end with `harness_auth` (no sign-in or key it may use), `harness_unavailable` (the program or the member's runner could not run), `harness_limit` (a subscription's usage limit, with `resets_at`) or `model_not_allowed` (the program used a model the organization does not allow).

`pending_approvals` and `pending_decisions` list the `approval_required` and `decision_required`
payloads the turn still waits on, oldest first; they replace what the client showed before.
`pending_approval` and `pending_decision` hold the newest of each, or `null`.

`read_only` is `null` for someone who may write in the session, else the reason to show them.
`running_turn.status` is `running`, or `interrupted` when the server that ran the turn stopped and
the platform is about to carry it on: its `steps` are what was done so far.

The cockpit consumes this frame to repopulate its store after a reconnect, and stores
`last_seq` so it can ask for exactly the events it missed (see §3 F). The server closes
with code `1008` when the caller is not signed in, the session does not exist or the caller fails
the session ACL. The connection is accepted first, so that a browser sees the code and the close
`reason`, which starts with `Unauthorized`, `Session not found` or `Forbidden`: do not try again.
It also closes later, when the caller may no longer read the session: it stopped being shared with
them, their role changed, they left the team it is shared with, the API token they connected with
was revoked, or their sign-in ended. A changed password ends it too, and gives the browser a new
cookie: the cockpit connects once more when a socket that was open closes with `Unauthorized`. Every frame that changes something is
checked again when it arrives, by the same rule as the matching REST route: a refused one is
answered with `{"type": "error", "detail": "Forbidden: ..."}` and does nothing.

A client that reads too slowly is disconnected with code `1013` once it falls 500 events behind,
rather than silently missing some: it reconnects and resumes (§3 F). The session list socket (§4)
does the same, and the client reads the list again when it reconnects.

---

## 2. Server-to-Client Telemetry Events

Every telemetry event is pushed with a single envelope:

```json
{
  "event_type": "reasoning_token",
  "session_id": "sess-9a8b7c6d",
  "payload": { "...": "event-specific fields" },
  "timestamp_ms": 1735689600000,
  "seq": 412
}
```

`event_type` mirrors the `EventType` enum in `specifications/interfaces/events.py`
and is the discriminant the cockpit switches on. `seq` is a **monotonic per-session
sequence number** assigned by the event bus; clients store the last one they applied and
send it back on reconnect (see §3 F) so nothing published while they were away is lost.
Only control frames (`sync` in §1, `replay` and the `pong` reply) carry a `type` field.

### A. Internal Thinking Stream (`reasoning_token`)
Streams the model's Chain-of-Thought reasoning tokens in real time:
```json
{
  "event_type": "reasoning_token",
  "payload": { "delta": "Checking file tree to locate test configuration..." }
}
```

### B. Tool Invocation (`tool_started` / `tool_completed`)
Announces a tool about to run, then reports its result:
```json
{
  "event_type": "tool_started",
  "payload": {
    "id": "call_7d1a",
    "name": "file_edit",
    "arguments": { "target_file": "/workspace/src/auth.py", "start_line": 45 }
  }
}
```
```json
{
  "event_type": "tool_completed",
  "payload": {
    "id": "call_7d1a",
    "name": "file_edit",
    "status": "success",
    "result": "Updated /workspace/src/auth.py",
    "duration_ms": 412
  }
}
```
A **subagent's own step** carries `subagent_id` and `parent_tool_call_id` (the parent's `delegate_subagent` call) on both events: clients nest it under that subagent's card and never count it as one of the turn's steps.

A command (`bash_exec`) also reports **where it ran** in `tool_completed`'s `cwd` (for example `/workspace/api`). The call's `arguments` may name no folder (the session's shell folder, normally the active repository, is used) or start the command with `cd`; `cwd` is the folder the server actually used. The stored step keeps it, so it is also in the session's history and in `running_turn.steps`. Other tools leave it out.

### C. Live Terminal Logs (`log_chunk`)
Streams ANSI-colored stdout and stderr chunks for the `@xterm/xterm` log viewer. A command's output arrives **while it runs**, a few times a second and whole lines at a time, already redacted; `tool_call_id` names the tool call it belongs to (the same id as in `tool_started` and `tool_completed`), so a client can show it under that step. It is absent for text that belongs to no call. A call that streamed its output does not repeat it in a final chunk; its `tool_completed` carries the complete (clamped) result. Streaming for one call stops after about 200,000 characters.
```json
{
  "event_type": "log_chunk",
  "payload": {
    "text": "\u001b[32mPASSED\u001b[0m tests/unit/test_auth.py::test_token\n",
    "tool_call_id": "call_3"
  }
}
```

### D. File Diffs (`file_diff`)
Reports one edit the agent made to a file, with its unified diff. It is also the cue to read the session's changes again (`GET /v1/sessions/{session_id}/changes`), which compares each file with where the work started and stays correct after a reload:
```json
{
  "event_type": "file_diff",
  "payload": {
    "path": "src/auth.py",
    "diff_content": "@@ -1,2 +1,2 @@",
    "additions": 1,
    "deletions": 1,
    "is_new_file": false
  }
}
```

### E. Status, Plans, Subagents, Synthesis, and Errors
The remaining catalogue uses the same envelope: `token`, `status_changed` (payload: `status`, `message`, `context_tokens`, `context_limit`, `context_model_limit`, `context_target_tokens`, `context_source`, `context_tier2_tokens`, `context_tier3_tokens`, `step` (the model call a running turn is on, from 1), `outcome` (on the closing status: how the turn ended), `error_kind` (on a failed turn's closing status), `turn_start`, `turn_id` and `message_id` (on the first `running` status of a turn: where it begins, which one it is, and the id of the message that started it when the sender gave one); `cost_usd` (on the closing status of a turn that did not fail: what its model calls cost); `background_subagents` (on the status a Stop publishes: the `subagent_id` and `role` of those it left running); `runtime` (`claude_code` or `codex` while an external harness runs the turn); `resets_at` (on a `harness_limit` failure: when the limit resets, epoch seconds); while a step runs tools, `status: "running"` carries a short action such as `Reading files...` or `Running a command...`, never the model's own text, which arrives as `token` events; `context_tokens` and `context_limit` provide live context window gauge metrics with pruning and compaction thresholds),
`plan_updated`, `post_failure_synthesis`, `subagent_started` (payload: `subagent_id`, `role`, `name`, `task`, `parent_tool_call_id`, `model`, `isolation`, `background`),
`subagent_progress` (payload: `subagent_id`, `delta`, `is_reasoning`; merged, at most one event per 250 ms or 200 characters), `subagent_completed` (payload: `subagent_id`, `role`, `task`, `summary`, `status`: `completed`, `partial`, `blocked`, `failed` or `cancelled`, `duration_ms`, `turns_taken`, `tool_calls_count`, `tokens`, `cost`, `changed_files`, `artefacts`, `parent_tool_call_id`, `model`, `branch` holding its changes, and `report`: the whole structured report with `status`, `summary`, `findings` (`file`, `line`, `severity`, `evidence`), `changes` (`branch`, `diff_stat`, `files`), `open_questions`, `next_steps`, `data`), `followup_suggestion`,
`session_updated`, `sandbox_state` (payload: `state`, `message`; `state: "failed"` means the sandbox could not start and `message` says why, for example an image that cannot be pulled), `decision_submitted`, `user_message` (payload: `message_id`, `role`, `content`, `author_user_id`, and `turn_index`: which of the person's messages it is, counted from 1 in the conversation), `message_pending` (payload: `message_id`, `delivery`, `content`, `author_user_id`, and `reason` when a message meant for the running turn waits for one of its own), `message_cancelled` (payload: `message_id`), `process_started`,
`process_exited` (payload: `process_id`, `name`, `command`, `state`, `port`, `exit_code`), `github_event` (activity on a pull request the session follows; payload: `kind`, `repo`, `pr_number`, `summary`, `outcome`, `url`, `actor`, `at`, `woke`, `forge`, and `line`: the event in one line as the conversation shows it, stored there too when it woke the agent), `context_compacted` (payload: `tokens_before`, `tokens_after`, `compacted_messages_count`, `summary`, `summary_status`, and `by` / `trigger` when an external harness compacted its own context, with `summary_status: "harness"`), `harness_status` (what an external harness reported during the turn; payload: `kind`, and `quota` (`plan`, `windows` by name with `utilization` in percent, `resets_at` and `status`, `overage`, `expires_at`, `as_of`) or `context` (`total_tokens`, `max_tokens`, `percentage`, `categories`)), `goal_updated` (a long task that continues by itself was started, resumed, stopped or finished; payload: `goal_id`, `description`, `status` (`active`, `completed`, `failed` when a budget is used up, `cancelled`, `paused` when nothing will carry it on by itself), `consumed_tokens`, `consumed_cost_usd`, `continuation_count`, `max_continuations`, `max_total_tokens` and `max_wall_time_seconds` (`null`: no cap), `started_at`, `warning` (what is 80% used or more, else `null`), `stop_condition`), `continuation_scheduled` (payload: `continuation_index`, `max_continuations`, `reason`, `goal_id`), `wait_started` (payload: `wait_id`, `wait_type`, `target`, `timeout_seconds`, `sha` for a CI wait on a named commit), `wait_completed` (payload: `wait_id`, `wait_type`, `target`, `status`, `payload`), `artifact_created` (payload: `artifact_id`, `title`, `kind`, `path`), `artifact_updated` (payload: `artifact_id`, `title`, `kind`, `path`), `task_started` (payload: `task_id`, `command`, `state`), `task_completed` (payload: `task_id`, `exit_code`, `status`), `budget_warning` (a spend limit that applies to the turn is nearly used; payload: `limit_id`, `subject`, `subject_id`, `period`, `mode`, `label`, `spent`, `amount`, `resets_at`), `instructions_cut` (a repository's instructions file was too long to give the agent whole; payload: `path`, `bytes`, `limit`), `checkpoint_failed` (a repository's state could not be saved before the agent changed it, so there is no undo point; payload: `path`, `reason`), `budget_blocked` (a block limit refused the turn's next model call before anything was bought; payload: `limit_id`, `subject`, `period`, `spent`, `amount`, `resets_at`, `message`), `agent_access_denied` (the person who sent the message may not use the session's agent, never granted or revoked; payload: `agent_id`, `agent_name`, `message`), and `error` (payload: `error`, `error_kind`: `provider`, `budget`, `model`, `sandbox`, `access`, `internal`, `harness_auth`, `harness_unavailable`, `harness_limit` or `model_not_allowed`; `resets_at` with `harness_limit`). `budget_blocked` and `agent_access_denied` come just before the turn's `error`.

### E2. Replay After a Reconnect (`replay`)
Sent in answer to a client `resume` frame (§3 F). It carries every retained event
published after the client's cursor, so a socket that dropped mid-turn loses nothing:
```json
{
  "type": "replay",
  "session_id": "sess-9a8b7c6d",
  "continuous": true,
  "last_seq": 417,
  "events": [
    {
      "event_type": "token",
      "payload": { "delta": "The retry policy is..." },
      "seq": 412
    }
  ]
}
```
`continuous: false` means the server does not hold every event after the client's cursor (the
cursor predates the retained replay window or is ahead of the server, e.g. after a restart, or
the replica it reconnected to started serving the session later), so the client must refetch
`GET /v1/sessions/{id}` instead of trusting an incomplete transcript. The replay window is
bounded (2,000 events per session, less on a busy server) and dropped ten minutes after the last
event of a session nobody follows; it is a reconnect buffer, not an audit log.

### F. In-Stream Decision Gates (`decision_required`)
Prompts the human engineer for clarification. Emitted by the orchestrator's
`interactive_question` event:
```json
{
  "event_type": "decision_required",
  "payload": {
    "question_id": "q-101",
    "question_text": "Which signing mechanism should be used for this commit?",
    "options": [
      "(Recommended) GitHub App Verified Badge",
      "GPG Key Injection"
    ],
    "is_multi_select": false,
    "default_recommended_option": "(Recommended) GitHub App Verified Badge"
  }
}
```
The cockpit renders `DecisionCard` (radios, or checkboxes when `is_multi_select`, and an "Other" answer); Slack renders Block Kit option buttons. A question a subagent asks (only a role allowed to ask) adds `subagent_id` and `subagent_role`. `answerer_user_id` names the one member who may answer, when the turn runs on their own runner or subscription; anyone else's answer is refused with an `error` frame, or `403` over REST.

### G. Human Approval Gates (`approval_required`)
Emitted when the agent pauses for explicit human approval — entering/exiting plan
mode, or any sensitive action routed through the `request_approval` tool:
```json
{
  "event_type": "approval_required",
  "payload": {
    "action_id": "ap_3f9c21ab",
    "action_type": "git_revert_hard",
    "command_or_path": "Discard uncommitted work",
    "risk_level": "critical"
  }
}
```
The payload also carries the structured call when there is one: `tool`, `arguments` (each value
cut at 2,000 characters), `diff` for an edit (cut at 20,000), `repository` (`owner/name`),
`remember_options` (`session`, `repository`: how a "yes" may be remembered, empty when none
applies), `approver_user_id` when only one person's "yes" is accepted (the call publishes in their name, or
the turn runs on their own runner or subscription; anyone else's is refused with an `error`
frame, or `403` over REST), and `subagent_id` /
`subagent_role` when a subagent needs the approval.
The session enters `paused_for_input` and the turn stays suspended until a
decision arrives. Several gates can be open at once (subagents working side by side): each is
answered by its own id. The cockpit renders `ApprovalCard` (Approve / Reject); Slack
renders `approve_action` / `reject_action` Block Kit buttons. Approving resumes
the turn; rejecting returns an explicit denial to the model so it can choose a
safe alternative.

However and wherever it was answered (another tab, Slack, the API), every participant then
receives `approval_decided`; `approved` is absent when nobody answered (the turn was stopped):
```json
{
  "event_type": "approval_decided",
  "payload": { "action_id": "ap_3f9c21ab", "approved": true }
}
```

A gate whose `action_type` is `execute_plan` comes from `exit_plan_mode`: the cockpit shows it
as a plan card (the proposed checklist, Approve / Edit / Reject and the permission mode the work
continues in) and answers it with `POST /v1/sessions/{id}/plan/decision`, not the `approval`
frame. When the organization turned on `general.plan_critic`, `command_or_path` ends with the
`reviewer` subagent's notes on the plan. Every participant then receives `plan_decided`:
```json
{
  "event_type": "plan_decided",
  "payload": {
    "action_id": "ap_3f9c21ab",
    "approved": true,
    "permission_mode": "auto_edit",
    "edited": false,
    "decided_by": "user_42"
  }
}
```
`permission_mode` is empty for a rejected plan; otherwise it is the session's mode from then on
(the running turn switches to it too).

### G3. Remembered Approvals (`approval_rules_changed`)
A person saved or revoked a remembered approval for the session (payload: `change`: `added` or
`revoked`, `rule_id`, `scope`: `session` or `repository`). Clients read the session's rules again
(`GET /v1/sessions/{id}/approval-rules`); the rules themselves are never sent on the socket.

### G2. Publishing From the Cockpit (`git_published`)
A person committed, pushed or opened a pull request from the Git tab (`POST
/v1/sessions/{id}/git/commit`, `/git/push`, `/git/pull-request`). Clients refresh their Git view
and show the line in the conversation; `summary` is what the publishing path answered (bounded),
`url` is set for a pull request:
```json
{
  "event_type": "git_published",
  "payload": {
    "action": "pull_request",
    "repository": "/workspace/api",
    "summary": "Pull request opened: https://github.com/acme/api/pull/42",
    "url": "https://github.com/acme/api/pull/42",
    "decided_by": "user_42"
  }
}
```

### H. Graceful Drain (`draining`)
When the pod is draining for a rollout, a newly accepted socket is told immediately,
and with several replicas an open one is told too, then closed with code `1001` so the client reconnects to a healthy pod instead of hanging on a
connection that is about to die:
```json
{
  "type": "draining"
}
```

---

### I. Acknowledgements and Refusals (`ack`, `error`)
A `turn` frame that names a `message_id` is acknowledged once the server has taken it:
```json
{
  "type": "ack",
  "message_id": "msg-6f1c",
  "known": false
}
```
Until then a client that lost its connection cannot know whether the message arrived. It may send
the same frame again: a `message_id` the session has already accepted does nothing but be
acknowledged, with `known: true`: what became of it since is in the snapshot of a new connection.

A connection can also be dead without either side knowing. Send `{"type": "ping"}` when nothing was
received for a while: the server answers `{"type": "pong"}`, and no answer means reconnect.

A frame the server does not act on is answered with an `error` control frame, never dropped in
silence:
```json
{
  "type": "error",
  "code": "approval_unanswered",
  "action_id": "ap_3f9c21ab",
  "retry": false,
  "detail": "This request is no longer waiting for a decision (it was already decided, or its turn has ended), so yours was not used. Send a message such as “continue” if the agent has stopped."
}
```

| `code` | Sent when | Other fields |
| :--- | :--- | :--- |
| `not_handled` | The sender may not do it (read-only access), or the server failed to handle the frame; the socket stays open | `frame`, `message_id` of a turn |
| `empty_message` | A `turn` frame had neither text nor files | `frame`, `message_id` |
| `rate_limited` | The turn is past the sender's rate limit or their organization's: it was not taken and is not acknowledged; send it again shortly | `frame`, `message_id` |
| `approval_unanswered` | No turn took the decision | `action_id`, `retry`: whether the request may still be open |
| `question_unanswered` | No turn took the answer; `detail` says why | `question_id` |

An answer or approval given on a replica that does not run the turn is passed to the one that
does. When that one does not take it within two seconds it is withdrawn, so a decision reported
as not taken is never acted on later.

---

## 3. Client-to-Server Messages

### A. Submitting a Turn
```json
{
  "type": "turn",
  "content": "Run the integration tests and fix any failing assertions.",
  "model": "openrouter/deepseek/deepseek-v4.1-flash",
  "attachment_ids": ["att_1a2b3c4d5e6f7788"],
  "message_id": "msg-6f1c"
}
```
`content` may be empty when files are attached: the message then says "See the attached files."
`attachment_ids` is optional and names files already uploaded through
`POST /v1/sessions/{session_id}/attachments`. They are attached to the **current turn
only**: the model receives image blocks or inlined text on this dispatch,
and the bytes are never re-sent on later turns, which keeps the provider's cached prefix
stable.

**While a turn is running**, a `turn` frame does not wait for it to end:
the running turn reads the message at its next step, as part of the conversation, and the
server broadcasts it as `user_message` (with the frame's `message_id`) at that moment. The
session history then reads in the order the agent saw it: the work before the message, the
message, the work after it. A message that arrives as the turn finishes, or one with
attachments, starts the next turn instead (after the running one): until then it is announced as
`message_pending`, listed after a reconnection, and can be withdrawn. A frame whose `message_id`
the session already has is ignored, so a client may send one again after a lost connection.

### B. Answering a Decision Gate
Handled by the `answer_question` frame; the payload fields mirror the pending
`decision_required` event:
```json
{
  "type": "answer_question",
  "question_id": "q-101",
  "selected_options": ["(Recommended) GitHub App Verified Badge"],
  "custom_text": null
}
```

### C. Interrupting / Canceling an Active Turn
Halts model reasoning and background tool execution immediately:
```json
{
  "type": "cancel"
}
```
The server aborts active tool tasks, keeps what the agent had written, emits `status_changed` with status `"cancelled"`, then the turn's closing one (`"final": true`, `"outcome": "cancelled"`), and stands by for the next message (a message sent during the turn that it had not read yet starts the next turn). The Stop is stored first: a turn that is still waiting to start does not start, on any replica, and no restart takes the work up again.

### D. Submitting an Approval Decision
Resolves a pending `approval_required` gate:
```json
{
  "type": "approval",
  "action_id": "ap_3f9c21ab",
  "approved": true,
  "remember": "session"
}
```
`remember` (optional, with `approved: true`) is one of the gate's `remember_options`: the same
call is then answered in your own turns for the rest of the session (`session`) or, for the same command in the
same repository, in every session of yours (`repository`).
The equivalent REST endpoint is `POST /v1/sessions/{session_id}/approvals/{action_id}`.

### E. Keepalive
The cockpit sends a ping and expects the `{"type": "pong"}` control frame in
reply, which it uses to detect half-open connections:
```json
{
  "type": "ping"
}
```
`turn`/`action` (the value of `type`), `cancel`/`interrupt`/`abort`, `cancel_message` and `terminal_input`
are the other accepted client messages. `share` is deprecated and will be removed after one release: use
`PUT /v1/sessions/{session_id}/sharing`.

A `turn` frame sent while a turn of the session runs (on any replica) is kept until a turn takes
it, and announced with a `message_pending` event (`message_id`, `delivery`, `content`,
`author_user_id`). Its `delivery` says what happens to it:

* `"steer"` (the default): the running turn takes it at its next step as a new user message (a
  `user_message` event is broadcast), so the agent can change course without the turn being
  cancelled;
* `"queue"`: it runs after the turn, as a turn of its own.

A `"steer"` message becomes `"queue"`, with a `reason`, when the running turn is not its sender's to
steer: it may do more than they may, publishes in someone else's name, or runs on someone else's
own runner or subscription.

A message the turn did not take, and every queued one, runs as the next turns, one each, in the
order they were sent. They are stored, so a restart or another replica loses none. A
`cancel_message` frame (`{"type": "cancel_message", "message_id": "..."}`, or
`DELETE /v1/sessions/{id}/queued-messages/{message_id}`) withdraws one no turn has taken yet; a
`message_cancelled` event (`message_id`) says so. A frame sent when no turn runs starts a turn.

### F. Resuming After a Reconnect
A client that reconnects sends the last `seq` it applied to receive exactly the events it
missed, instead of losing everything published in the gap:
```json
{
  "type": "resume",
  "last_seq": 411
}
```
The server answers with a control frame containing the missed suffix (see `replay` in §2),
after which live delivery continues on the same socket.

## 4. The Session List Socket (`/v1/sidebar/ws`)

`ws://<host>/v1/sidebar/ws?token=<token>` follows where every session the caller may see stands,
for a list of conversations. It authenticates like the session socket and closes with `1008`
without credentials. Once it is listening it sends `{"type": "ready"}`; read the list
(`GET /v1/sessions`) then, since nothing from before is replayed. It then sends each
`session_updated` event of the caller's organization whose session the caller may open (the
same rule as the session socket, checked against the session as stored when the event is
relayed, so a session unshared since the socket opened is no longer reported):

```json
{
  "event_type": "session_updated",
  "session_id": "session_8f2a",
  "payload": { "session_id": "session_8f2a", "is_processing": false, "last_turn_status": "waiting" },
  "timestamp_ms": 1793191830000
}
```

The payload is the one documented in §2 E. It accepts `{"type": "ping"}` (answered with
`{"type": "pong"}`) and no other message.

## `plan_updated`

Emitted when the agent updates its task checklist. Payload: `{"session_id": "...", "tasks": [{"id": "1", "title": "...", "status": "in_progress"}]}`. The UI renders it as a collapsible "Tasks" panel pinned at the top of the conversation.

## `post_failure_synthesis`

Emitted when autonomous execution reaches its maximum turn budget or encounters an error after gathering findings. Payload: `{"reason": "...", "max_turns": 30, "turns_taken": 30}`. The UI renders an in-stream amber pill notification in the flight stream while the agent synthesizes its concluding answer with tools disabled.

## `context_compacted`

Emitted when context window compaction runs to prune verbose tool results or summarize intermediate turns. Payload: `{"tokens_before": 145000, "tokens_after": 52000, "compacted_messages_count": 28, "summary": "..."}`. The UI renders a compaction milestone badge in the flight log.

## `wait_started`

Emitted when a turn suspends execution to wait for an asynchronous condition (e.g. timer, process exit, CI run, or PR review). Payload: `{"wait_id": "wait-...", "wait_type": "time", "target": "60", "deadline": 1735689900, "status": "waiting"}`. The UI renders an active wait indicator and tracks completion.

## `wait_completed`

Emitted when an asynchronous wait resolves, expires, or is cancelled. Payload: `{"wait_id": "wait-...", "wait_type": "time", "target": "60", "status": "completed", "summary": "..."}`. Triggers resumption of autonomous execution.

## `artifact_created` / `artifact_updated`

Emitted when an agent creates or updates a deliverable artifact. Payload: `{"id": "art_...", "filename": "...", "title": "...", "artifact_type": "markdown", "version": 1, "content": "<first 500 characters>"}`; read the whole artifact, or an earlier version, with `GET /v1/sessions/{session_id}/artifacts/{id}` (`?version=N`; `GET …/versions` lists them). Pushed to the Cockpit Artifacts drawer and connected Slack channels.
