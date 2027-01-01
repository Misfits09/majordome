---
title: Missions, templates and automation
description: Agent runs that start on their own, where their results go, reusable starts, and outbound reports.
---

## Missions

A **mission** is an agent run the platform starts on its own. Open **Missions** in the sidebar. The editor shows a mission as a flow of four steps, **When → Agent → Task → Deliver**: each step's card says what it holds in plain words ("Every weekday at 09:00 (UTC)", "The reviewer · reviews the pull request"), and choosing a card opens that step below, with **Back** and **Next** to walk through them in order. Each card is marked done or to finish, and a list under the steps says what is still missing (each item opens its step): **Create mission** stays unavailable until the mission has a name and every step is complete. Triggers, the work or review mode and the deliveries are picked as tiles.

The editor opens in **Simple**, which shows what most missions need. **Advanced** adds the rest: a schedule's raw cron and any time zone, the repository, label, branch and topic filters of an event, the less common event sources, the permission mode, model tier, sandbox type and [sandbox network](/administer/sandboxes#network-egress), the branch, a webhook's result schema, the IP ranges calls must come from and how a live caller stays connected. A mission that already uses one of these opens in Advanced, so nothing it holds is hidden.

* **When**: one to three triggers, or **Only when run by hand** (a new mission asks for one or the other).
  * a **schedule**: picked in plain words (every weekday, every day or every Monday at a time, every month on the first, second, third or fourth weekday of your choice at a time, or every hour) in a time zone, or, in Advanced, as a five-field cron such as `15 */6 * * *` (at most every five minutes; the monthly choice is written `0 9 * * 1#1`, the first Monday);
  * a GitHub, GitLab or Bitbucket event: an issue that gets a label, a comment that addresses the agent (`@majordome`, `/agent`, `/fix`), a pull or merge request opened or updated, a review comment, a failed workflow run or pipeline; a Jira or Linear issue. Narrow each with repository patterns (`acme/*`), labels and branches, and a GitHub event with **repository topics** too (`sandbox-internal`: the repository must carry at least one of them; a GitLab, Bitbucket, Jira or Linear trigger takes no topic filter);
  * the mission's own **webhook**, or a **program that stays connected** (a [live run](#live-runs)). For both, **Who may call it** says how a caller proves itself (see below);
  * and always **Run now**, by hand, with an optional note on what this run is about.

  An event or webhook trigger can **start the run later**: right away (the default), 15 or 30 minutes, 1, 2, 6 or 24 hours after the event, or, in Advanced, any number of minutes up to 1,440. Use it when the run needs to see what followed the event, such as an hour of logs after a deploy. The event is kept as it arrived until then (a restart loses none), and the run starts within half a minute of its time. Its card reads "When its webhook is called, 1 h later", and the waiting run is listed among the mission's runs as *scheduled* with the time it starts. A run whose mission was switched off or deleted meanwhile does not start. When several triggers take the same event, the shortest wait applies. A mission keeps at most 50 runs waiting; past that, new events are ignored until some start.
* **Agent**: the agent, the MCP servers its runs use with the caller's credentials (when your organization has some), whether it **does the work** or **reviews the pull request** (and then, with **Review the whole pull request at every push**, whether every run reviews all of it), whether it follows up its pull request, and (Advanced) its permission mode, a model tier, a sandbox type and what its sandboxes reach (the organization's choice, or package registries and forges only).
* **Task**: the instructions (optional for a review), the repositories to clone (up to ten `owner/name`; an event's own repository comes first, and the agent clones the ones the task needs, a review mission included: a review can read its rules from another repository), the **pre-checks** of a mission on GitHub pull requests (see below), (Advanced) a branch for the first one, and **Allow GitHub writes**. Without it, every run only reads GitHub, whoever it runs as: pushing a branch, opening a pull request or writing through the GitHub tools is refused. It is ticked, and cannot be unticked, while the mission opens a pull request or follows one up. Missions created before this option keep their writes.
* **Deliver**: where the result goes. Every run is a session you can open, review and continue; choose **Its session only** when that is enough, or add any of:
  * **Pull request**: the agent opens a pull request with its change (work missions; needs GitHub writes). The run's delivery is marked delivered with the pull request's link, or failed when it opened none;
  * **Chat**: a message in a Slack channel, through one of your organization's bots (the channel must be one your organization lets it post in). The agent is told it writes a Slack message: short Markdown, which the platform converts to Slack's format, under the mission's name, at most 1,500 characters, written for a reader who did not see the run, optionally with up to 10 files from its workspace posted under it (a chart, a CSV). When your instructions ask for a layout (columns, cards, a folded part), the agent can also hand over [Block Kit](https://docs.slack.dev/block-kit/) blocks as JSON: put the template in the instructions, or in a skill, and they are posted as given instead of the text. Their buttons can only open links. The text is still required: it is the notification, and what is posted if Slack refuses the blocks. The pull requests the run opened are linked under the message when it does not link them itself;
  * **Caller**: the result goes back to whoever started the run, shaped by a **JSON Schema** you give. Nothing is sent: it is kept with the run and read through the API (see *Runs through the API*). It needs a webhook or live trigger;
  * **Webhook**: a signed JSON request to an https URL, shaped by a **JSON Schema** you give (the result is checked against it before it is sent);
  * **Review**: one review with inline comments on the pull or merge request the event is about, on GitHub, GitLab or Bitbucket;
  * **Comment**: a comment on the issue or pull request the event is about, on the same three;
  * **Required check**: a GitHub check run on the pull request's head commit, which a branch ruleset can require before merging (see [A required review check](#a-required-review-check)). It belongs to a team's or the organization's mission, needs a GitHub pull request trigger, is never optional, and has a **check name** (`majordome-review` unless you name it): the name the ruleset requires.

  Mark a delivery **Optional** when a run may have nothing for it: no pull request when there is nothing to change, no message when there is nothing to report. The agent may then leave it out, the delivery is shown as *skipped* and the run still succeeds.

**How a result is delivered.** The agent does not post anything itself. It ends its run by handing the result to the platform (the `deliver` tool), which checks it against what each delivery expects and refuses, with the reason, a result that does not fit, so the agent corrects it. When the run ends, the platform posts it with the mission's own rights: the organization's Slack bot, the webhook's signing secret, the organization's GitHub App. So a review mission can run read-only and still post its review. Every delivery is made only from what the agent hands to `deliver`, never from its final answer: a Slack message, a webhook, a review or a comment the agent gave nothing for is reported as not delivered, or *skipped* when it is optional. A delivery that fails is retried with growing delays, and the mission's **runs** show each run, its session and how each delivery went. A run that pauses, for CI for example, is delivered when its work is really over, not at the pause.

**Who owns a mission, and who it runs as.** A mission is owned like any object: you, one of your teams, or the organization (see [Teams](/administer/organization#teams)). A personal mission runs as you, with your permissions, keys and spend limits. A team's or the organization's runs as the mission itself, a service member that is an ordinary member of the organization (and of the team): its runs use the team's or the organization's keys and limits, never those of the person whose comment or label started them, and their sessions are shared with the team or the organization. Changing the owner moves the mission; the dialog says who will see its runs and whether its agent would still be usable. Somebody else's personal mission can only be switched off, moved or deleted by an administrator: changing it, rotating its secrets and starting its runs are its owner's. After a move, the next run on a pull request or issue works in a new session owned by whoever the mission now runs as.

**Duplicating a mission.** The copy button of a mission's card opens the editor on a copy, which you may change before saving. It belongs to the same owner when you may create missions there, and gets secrets of its own.

**Starting from a preset.** **New mission** shows the presets as tiles under **Start from**; choosing one fills the whole mission: *Pull request review* (reviews each pull request and its new commits, read-only, posts one review), *CI failure fixer*, *Issue labelled `ai-fix` → pull request* (opens a pull request and comments on the issue with what it did), *Weekly dependency audit → Slack*, *Daily engineering digest → Slack* and *Alert triage → webhook* (a structured verdict for your incident tool). Pick the repository, channel or URL and save.

**Review missions.** A mission in review mode (it needs a pull or merge request trigger) runs the reviewer unless it names another agent, and reviews only what changed since its last review when new commits arrive. With **Review the whole pull request at every push** (`full_review`), every run reviews the whole pull request against its base instead: what a review that gates the merge needs, or a problem from an earlier commit would pass on a later one. A mission with a **Required check** always reviews the whole pull request. Either way, one commit is reviewed once.

A review follows the repository's instructions as the **base branch** has them, on the platform's own agent, Claude Code and Codex alike: `AGENTS.md`, `CLAUDE.md`, a folder's own, and the skills and subagent roles the repository brings. When the pull request changes one of these files, the reviewer is told which and reviews the change like any other, so a pull request cannot write the rules it is judged by. When the event does not name the base branch (a comment on GitHub), the repository's default branch is used.

### A required review check

A **Required check** delivery turns a review mission into a merge gate. When a run starts on a pull request, the platform reports the check as *in progress* on its head commit, with a link to the run's session (**Details**, when the deployment's public address is set). The agent ends the run with a verdict (`conclusion`: `success` or `failure`, a one-line `title` and a Markdown `summary` of each problem, where it is and how to fix it), and the platform completes the check with it. The check **fails closed**: a run that fails, is cancelled or ends without a verdict completes it as *failure*, saying the review did not complete. To run it again, push a new commit, or close and reopen the pull request (**Run now** starts a run about no pull request, so it reports no check). A newer push gets a check of its own on its new head commit, and replaces a review still working: that review's verdict is refused. Pointing the pull request at another base branch reviews it again against the new one. GitHub's *Require branches to be up to date* does not do that: it asks for the target's latest commits, and keeps a check given against another base.

The agent of these runs cannot write check runs or commit statuses itself (it is told to use `deliver`); every other session keeps that access. The check also runs on pull requests that a bot such as Dependabot opens from a branch of the repository, unless the mission may write to GitHub. A pull request from a fork by someone outside the repository starts no run, so its check never reports and it stays blocked.

**Pre-checks** are commands of the mission's own (at most five, each with a name), never taken from the pull request. Before the agent's first step, the platform checks the pull request out at its head in a sandbox made for the pre-checks of this run and deleted after them, and runs each one there, with `BASE_SHA` (the commit the pull request branched off) and `HEAD_SHA` in its environment and a ten-minute limit. It may clone the repositories the mission lists, private ones included. The agent reads each one's exit code and output (its first and last lines, at most 2,000 characters each) at the start of its request, and does not run them again. A pre-check that exits non-zero, runs out of time or could not run **fails the check whatever the agent concludes**: the failing pre-checks lead the check's summary. This is decided by the platform from what it ran, not from what the agent says. Use them for the rules a command can decide (forbidden paths, a linter, a secret scan) and leave judgment to the agent. One that runs the repository's own code (`make lint`, its tests) runs what the pull request wrote. Nothing it leaves behind reaches the agent or another run, but the pre-checks of one run share their sandbox, in order: put those that run the repository's code last.

The worked example: every pull request of the repositories tagged `sandbox-internal` or `sandbox-external` must follow the rules in `acme/sandbox-guidelines`, and nothing merges without that review.

1. **When**: *A pull request is opened or updated*; in Advanced, **Repository topics** `sandbox-internal, sandbox-external`.
2. **Agent**: **Review the pull request**, and **Review the whole pull request at every push**.
3. **Task**: instructions such as "Read `GUIDELINES.md` in `acme/sandbox-guidelines` and check the pull request against every rule; say which rule each problem breaks"; repository `acme/sandbox-guidelines`; a pre-check `paths` with `paths=$(git diff --no-renames --name-only "$BASE_SHA" "$HEAD_SHA") || exit 1; ! echo "$paths" | grep -E '^(infra|\.github)/'` to refuse changes to paths no app may touch (`--no-renames` also catches a file moved out of them).
4. **Deliver**: **Required check**, named `sandbox-review`.

Then, in GitHub, add a branch ruleset on those repositories that requires the status check `sandbox-review` and pin its source to the organization's GitHub App, so only the App can report it (see [Required checks](/administer/github#required-checks)). The same mission over the API:

```json
{
  "name": "Sandbox review",
  "mode": "review",
  "full_review": true,
  "instructions": "Read GUIDELINES.md in acme/sandbox-guidelines and check the pull request against every rule.",
  "triggers": [{"source": "github_pr", "filter": {"topics": ["sandbox-internal", "sandbox-external"]}}],
  "git_repos": ["acme/sandbox-guidelines"],
  "pre_checks": [{"name": "paths", "command": "paths=$(git diff --no-renames --name-only \"$BASE_SHA\" \"$HEAD_SHA\") || exit 1; ! echo \"$paths\" | grep -E '^(infra|\\.github)/'"}],
  "deliveries": [{"kind": "github_check", "check_name": "sandbox-review"}]
}
```

**Fixing CI and reviews after the pull request.** With *fix failed checks and clear review comments*, the session that opened a pull request wakes when a check fails or a reviewer comments: it fixes what is clear, pushes, replies to the threads it addressed, and asks in the thread when a comment is ambiguous. The number of automatic rounds stays within the session's continuation limits.

**The mission's webhook.** A mission with a *webhook* trigger has its own URL, shown on its card, and a secret shown once when it is made (rotate it from the card). Sign each call like the outbound webhooks below: `X-Majordome-Timestamp: <unix seconds>` and `X-Majordome-Signature: sha256=<hex>`, the HMAC-SHA256 of `<timestamp>.<body>` with the secret; a call more than five minutes old is refused. The JSON body (up to 64 KB) is what the run is about. When the webhook trigger waits, the call answers `{"status": "scheduled", "starts_at": <unix seconds>}` instead of the started run's session.

```bash
body='{"alert":"p95 latency over 2s","service":"checkout"}'
ts=$(date +%s)
sig=$(printf '%s.%s' "$ts" "$body" | openssl dgst -sha256 -hmac "$SECRET" | cut -d' ' -f2)
curl -X POST "https://majordome.example.com/v1/webhooks/missions/<org>/<mission>" \
  -H "X-Majordome-Timestamp: $ts" -H "X-Majordome-Signature: sha256=$sig" -d "$body"
```

A call that was already taken (the same signature, or the same `Idempotency-Key` header, within a day) answers `{"status": "duplicate", "run_id": ...}`, with the run the first call started, and starts nothing, so a sender may safely retry. Send an `Idempotency-Key` when a retry signs the call again. A call that failed before its run started (an answer of 500, or none) was not taken: the same call, sent again, starts the run.

**Who may call the webhook.** The trigger's `access` says how a caller proves itself:

| `mode` | The caller | Use it when |
| :--- | :--- | :--- |
| `signature` (default) | signs each call with the mission's secret, as above | the sender can compute a signature |
| `url_secret` | calls the webhook's URL followed by `/<secret>` | the sender only takes a URL |
| `member` | sends its own [API token](/api/index#personal-api-tokens) as `Authorization: Bearer <token>` | people or scripts of the organization start the run |

An address that holds its secret gives it to everything that logs addresses: Majordome masks it in its own logs, but your proxy and the sender may not. Prefer `signature` where you can, and rotate the secret from the mission's card if it leaks.

With `member`, `users` and `teams` list who may call; with neither, any member who is not a viewer may. The list is read at each call, so someone who leaves the team can no longer call. A browser session or a guest token is never accepted. Whoever calls, the run keeps the mission's own rights.

In any mode, `ip_ranges` (addresses or CIDR ranges) refuses calls from anywhere else. Behind a reverse proxy, your operator must first list it in [`MAJORDOME_TRUSTED_PROXIES`](/install/configuration), or every call seems to come from the proxy. `GET /v1/missions/caller-address` answers the address your own call is seen at.

**Credentials from the caller.** A run can use MCP servers with credentials that whoever starts it supplies, so the platform keeps none:

1. On the MCP server, mark the header (or the command server's variable) *Provided by the caller*; see [Extend the agent](/use/extend). No value is stored, and no ordinary session is offered the server.
2. In the mission, list the server under `caller_servers`: `[{"server_id": "mcp-1a2b3c4d", "required": true}]`. Without `required`, a run whose caller gives nothing works without the server. Only a mission started by its webhook, a live call or *Run now* can list one: nobody supplies credentials when a schedule or an event starts a run. The mission's agent must be allowed the server's tools.
3. Each call then carries both what the run is about and the values, by server (id or name). For a header, give all of it, scheme included:

```json
{
  "input": {"deal": 7},
  "credentials": {"CRM": {"Authorization": "Bearer eyJ..."}}
}
```

Only `input` reaches the agent. A missing or unknown value is refused with `422` before anything starts. *Run now* and *Run again* ask for the same values: in the cockpit, a dialog lists what each server needs.

The values are encrypted as they arrive, used by that run alone, removed from anything the server answers and deleted when the run ends. A value is only sent to the address the server had when it was given. If the server refuses them, the agent is told which one did.

The session of such a run is visible to those who manage the mission (a team's administrators for a team's mission), to administrators and to the member who started it; it cannot be shared. Until the run ends nobody can write in it, since they would act with the caller's credentials, but it can be cancelled.

### Live runs

With a **live** trigger, the program that starts a run stays connected to it over a WebSocket: it gives the agent tools of its own (ask its user something, show a message, run a command where it runs), follows the work, and gets the result. When it disconnects, the work stops, and it can come back to it.

**1. Open the run.** `POST /v1/live/missions/<org>/<mission>` with a JSON body. The caller proves itself exactly as for the mission's webhook (same `access`, same secrets).

```json
{
  "input": {"ticket": "OPS-12"},
  "tools": [{
    "name": "ask_operator",
    "description": "Ask the operator on duty. Use it before any change to production.",
    "input_schema": {
      "type": "object",
      "properties": {"question": {"type": "string"}},
      "required": ["question"]
    }
  }],
  "credentials": {"CRM": {"Authorization": "Bearer eyJ..."}}
}
```

It answers `{"run_id", "ticket", "connect_path", "expires_in"}`. Nothing runs yet. Sending the call again answers `409`.

**2. Connect** a WebSocket to `connect_path` within `expires_in` seconds and send `{"type": "start", "ticket": "..."}`. The run starts. A minimal caller:

```python
import asyncio, json, httpx, websockets

async def main():
    call = {"input": {"ticket": "OPS-12"}, "tools": [...]}
    opened = httpx.post(f"https://{HOST}/v1/live/missions/{ORG}/{MISSION}", json=call,
                        headers={"Authorization": f"Bearer {TOKEN}"}).raise_for_status().json()
    async with websockets.connect(f"wss://{HOST}{opened['connect_path']}") as ws:
        await ws.send(json.dumps({"type": "start", "ticket": opened["ticket"]}))
        async for raw in ws:
            message = json.loads(raw)
            if message["type"] == "ping":
                await ws.send(json.dumps({"type": "pong", "id": message["id"]}))
            elif message["type"] == "tool.call":
                answer = input(message["arguments"]["question"] + " ")
                await ws.send(json.dumps({"type": "tool.result",
                                          "call_id": message["call_id"], "output": answer}))
            elif message["type"] == "run.completed":
                print(message["status"], message["result"])

asyncio.run(main())
```

(`input()` blocks the program, pings included: a real caller asks from another thread.)

**What you receive**

| `type` | Meaning |
| :--- | :--- |
| `started`, `resumed` | The connection is in charge of the run. Keep `resume_token`: it is the only way back. |
| `ping` | Answer `{"type": "pong", "id": ...}` with the same `id`. |
| `tool.call` | Run `name` with `arguments` and answer `tool.result`. `redelivered: true`: it was sent before on another connection, and you may already have run it. |
| `tool.cancel` | The call's result is not waited for any more. |
| `credentials.rejected` | The MCP server `server` refused your credentials. Send `credentials.update` within two minutes, or the agent works without it. |
| `event` | What the agent is doing (`kind: "status"`, for example the tool it uses) and, when the trigger's `events` is `messages`, the text it writes (`kind: "text"`). |
| `run.completed` | The run's `status` and, with a *caller* delivery, its `result`. The connection then closes. |
| `error` | A message of yours was not taken. The connection stays. |

**What you may send**

| `type` | Fields |
| :--- | :--- |
| `tool.result` | `call_id`, `output` (text or any JSON), `is_error` |
| `message` | `text`: something to tell the agent, which reads it at its next step |
| `credentials.update` | `credentials`, as in the opening call, for the servers whose values change |
| `cancel` | Ends the run |

**The tools you declare.** The agent sees them as `mcp__caller__<name>` and may always use them, whatever its tool list and permission mode: you run them, so you decide what they may do. In plan mode only those marked `read_only` may run. `timeout_seconds` bounds the wait for an answer; without it the agent waits as long as you are connected. At most 20 tools and 16,000 characters together. Nobody watches a live run, so the agent's own `ask_question` is switched off: declare a tool if it should be able to ask you.

**When the connection is lost.** The trigger's `live` options decide:

| Option | Default | Meaning |
| :--- | :--- | :--- |
| `ping_seconds` | 20 | Time between two pings |
| `allowed_misses` | 2 | Unanswered pings in a row before you are taken for gone |
| `grace_seconds` | 15 | How long the work goes on without you |
| `resume_minutes` | 60 | How long a paused run waits for you; 0 ends it instead |

Reconnect and send `{"type": "resume", "resume_token": "..."}`. Within the grace period nothing was stopped, and calls you had not answered are sent again. After it, the run is *paused*: its work was stopped, a call that was running has no result, and the agent is told so before it continues. Each connection gives a new `resume_token`; the previous one stops working once you answer the first ping. A run you never come back to fails, and its credentials are deleted. Resuming a run that ended while you were away gives you its `run.completed`. A caller that reads so slowly that events would be lost is closed with code 1013: resume in the same way.

The session of a live run is restricted like one with caller credentials: nobody can write in it while it runs, since they would be using your tools.

**Jira and Linear events.** A trigger starts when an issue is created with a label it wants, or when such a label is added to one. Editing its assignee, description or priority, or commenting on it, starts nothing. A Linear delivery sent more than seven hours ago is refused.

**The same delivery, once.** Each mission takes a forge or tracker delivery once, recognised for a day by its delivery id and by its signed body, so a copy sent under another id starts nothing. A forge or tracker webhook body over 25 MB, or a mission webhook or live call over 64 KB, is refused while it is still arriving.

**Personal missions and their owner.** A personal mission runs while its owner may still change things in the organization. When a run is due and the owner is now a viewer, or no longer a member, the run does not start and the mission is switched off, shown as *blocked: owner is read-only*; a session of theirs that follows a pull request is shown its events without being woken.

**The platform's own comments.** Every comment and review the platform posts on GitHub, GitLab or Bitbucket, whether a mission delivers it or an agent writes it with its tools, ends with a line that the forge does not show (`[//]: # (majordome-agent)`). A comment that has it starts no mission, so a mission cannot start itself again with what it just said, even when it posts with a member's own token. It still shows in the sessions that follow the pull request. Agents post comments through the pull request tools or the REST API, not through GraphQL mutations.

**Which run works when.** The runs about one item (an issue, a pull request, a ticket) share a session and work one at a time: a comment that arrives while the agent works waits, listed as *queued*, and starts when the run before it ends. Each run delivers its own result. A new commit on a pull request with a required check is the exception: its review replaces the one in progress. A mission also has at most five runs at work at once (*Mission concurrent runs* in **Settings → Organization → Governance**; 0 sets no limit); further events and calls are queued, up to 500 per mission, and lose nothing. Live runs are not counted: a program is waiting for them.

**What a run is told from outside.** Titles, descriptions, comments, CI job names, a ticket's text, a webhook's or live caller's input, the output of pre-checks and the pull request activity a session follows are quoted to the agent in a marked block, after the mission's own instructions, as material to work on that cannot change them. A review is told that text asking for a verdict is itself a finding. This lowers the risk that such text steers the agent; it does not remove it, so keep a mission's permissions to what it needs. A block holds at most 8,000 characters and says how much it left out. A longer input of a run is also written whole to a file in the run's workspace, outside the repositories, and the request names it.

**Follow-ups and the branch.** Before a follow-up in a running sandbox, the platform fetches and fast-forwards the checked-out branch to what was pushed to that same branch. It never rebases or merges it with the default branch, and leaves a diverged branch as it is for the agent to see.

A **schedule** does not queue: when the previous scheduled run still works, this firing is listed as *skipped* and the next one runs as usual. When the clocks change, a schedule that runs every hour follows real time, and one with fixed hours fires once: an hour later on the day its time does not exist, and the first time round on the day it happens twice.

**Runs through the API.** Every call that starts a run answers its `run_id`, even when the run waits for its delay. With an [API token](/api/index#personal-api-tokens):

| Request | What it does |
| :--- | :--- |
| `GET /v1/missions/{id}/runs` | The runs, newest first, 50 at a time: `?before=<run id>` gives the ones before that run, `?status=failed` (repeatable) only those in a status |
| `GET /v1/missions/{id}/runs/{run_id}` | Where the run stands, how each delivery went and, with a *caller* delivery, its `result` |
| `POST /v1/missions/{id}/runs/{run_id}/cancel` | Stops the agent, or withdraws a waiting run. Nothing is delivered; a required check reports *failure* |
| `POST /v1/missions/{id}/runs/{run_id}/rerun` | Starts a new run of the same event, with the mission as it is now |
| `PATCH /v1/missions/{id}` | Changes only the fields you send (a list is replaced whole) |
| `POST /v1/missions/validate` | Everything that would make saving the mission fail, field by field, without saving it |

Whoever sees a mission reads its runs; whoever manages it cancels and repeats them. The member who started a run (Run now, or a webhook members call) reads and cancels that one, even when the mission is not shared with them.

A webhook delivery is signed the same way, with its own secret (shown once), and carries `X-Majordome-Event: mission.result`, an `X-Majordome-Delivery` id that stays the same on every attempt, and a JSON body:

| Key | Holds |
| :--- | :--- |
| `mission` | `id`, `name` |
| `run` | `id`, `session_id` |
| `item` | what the run is about: `source`, `repository`, `number`, `key`, `url`, `head_sha`, `actor` (empty or `0` when it has none) |
| `output` | the result |

A delivery that does not get through is retried with growing delays. The run shows what it came to: *delivered*, or *delivery failed* once the last attempt is spent, and the mission's owner is then told in Slack, once until a result gets through again.

**Supervision and access.** A mission has nobody watching, so a run that needs an approval waits in its session: use a permission mode that fits unattended work. If the agent a mission runs with stops being usable by its runs (access withdrawn), the mission is turned off with the status *blocked: agent access revoked*; pick another agent and turn it back on.

**When a run fails.** The mission's run list shows why under the failed run (with a link to the setting that fixes it, when one does), and the mission's owner (whoever created a team's or the organization's mission) gets a Slack direct message from the organization's bot when their account is linked to Slack. They hear of it once per cause: on the first failed run after one that worked, and once per Claude subscription the provider refused, however many missions it pays for. A run that a harness usage limit kept from starting is **postponed** instead: the same event starts a new run when the plan's window resets (or ten minutes later for the limit on a member's concurrent harness turns), up to three times, without an alert. A scheduled, delayed, queued or forge-event run that the platform itself could not start (a database restart, for instance) is postponed the same way and tried again within minutes; after the last attempt it is listed as *failed* and the owner is told.

**A newer commit wins.** A review that was waiting or postponed, or one run again, is skipped once a later event named another commit for the same pull request.

**How long runs are kept.** Finished runs, with what they received and delivered, are deleted after 90 days, or with the sessions when those are kept for less. An administrator changes this with *Mission run retention days* in **Settings → Organization → Governance**; 0 keeps runs as long as sessions. Deleting a mission first stops its runs and withdraws the ones that wait.

**Missions on Claude Code or Codex agents** run in the session's sandbox, never on a member's runner: an agent set to *the requester's runner* cannot be chosen (one set to *their runner when it is online, else the sandbox* runs in the sandbox). A subscription pays only for its owner's personal missions, and a Codex subscription never runs in a sandbox: a team's or the organization's mission, or a Codex mission, needs an agent that pays with an API key.

**Built-in mission.** An organization keeps the deployment's built-in one for a forge until a team or organization mission on that forge's events is switched on (a member's own mission, or one switched off, takes nothing over): the label `ai-fix` (set by the operator) on an issue, and comments that address the agent, start a session run as the comment's author, which may open a pull request. It appears among the organization's missions, marked *built in*, the first time an event uses it, with its runs. An administrator can change it (its triggers then decide which events start it) or switch it off, after which such events start nothing; it cannot be deleted. *Run now* runs it as the person who starts it. A member's own mission on the same label starts beside it: give such a mission to a team or the organization to make it the only answer again, or switch the built-in one off once it appears among the missions.

**Jira and Linear.** A run started from a ticket comments its outcome on the ticket when the operator gave the platform an API token for the tracker. The comment ends with the session's address (from `MAJORDOME_PUBLIC_URL`), where a long answer it cut can be read whole.

Limits: three triggers, one delivery of each kind, ten repositories and five pre-checks per mission; 20 personal missions per member and 200 missions per organization.

## Templates

A template is a reusable way to start a session: a name, an opening prompt, optionally an agent, a repository and a permission mode. Like other objects it belongs to you, a team or the organization. Templates appear on the empty conversation; starting one is exactly the same as typing the prompt yourself, so every permission check applies. A repository on a template is added to the prompt ("Repository for this task: ... Clone it first").

## Outbound webhooks

**Settings → Automation** (administrators) adds URLs that receive a signed JSON report whenever a turn ends or waits for a person, a pull request is opened, or a spend limit blocks a turn, whatever started it. Choose the events of each URL:

| Event | Sent when |
| :--- | :--- |
| `turn.completed` | A turn reached an answer, or paused to wait for something. |
| `turn.failed` | A turn failed, or reached its cost limit before it had an answer. |
| `turn.cancelled` | A person stopped a turn. |
| `turn.needs_input` | A turn waits for a person: `kind` is `approval` or `question`, `summary` says what is asked and `url` opens the conversation. |
| `pr.opened` | The agent opened a pull request. |
| `budget.blocked` | A spend limit refused a turn. |

The report of a turn has an `outcome` (`completed`, `step_limit`, `cost_limit`, `waiting`, `cancelled` or `failed`). A stopped turn used to be reported as `turn.completed`: a URL added before this event existed must choose it to hear of stopped turns.

Each request carries `X-Majordome-Event`, `X-Majordome-Delivery`, `X-Majordome-Timestamp` and `X-Majordome-Signature: sha256=<hex>`, the HMAC-SHA256 of `<timestamp>.<body>` with the webhook's secret (shown once, when it is created). Reject a request whose timestamp is more than a few minutes old. A failed delivery is retried with growing delays for about three hours. Reports carry a summary (a session id, title, cost, the answer cut to 2,000 characters), never the transcript. To send one mission's result somewhere, use that mission's **webhook delivery** instead.

**Looking after a webhook.** Each webhook's row has:

* **Deliveries**: its latest reports, *pending*, *delivered* or *failed*, with the number of attempts and the last error. Finished reports are kept for a week. **Resend** posts a delivered or failed one again, under the same `X-Majordome-Delivery` id;
* **Send test**: posts a `webhook.test` report now and says whether it arrived;
* **Edit**: changes the address or the events;
* **New secret**: replaces the signing secret, shown once. Everything sent from then on is signed with it, reports still waiting included;
* **Switch off**: keeps the webhook but sends nothing to it. Reports that were waiting are sent when it is switched on again.

The same operations are routes under `/v1/admin/webhooks` (see the [REST API](/api/rest)).

## GitLab and Bitbucket

Repositories on GitLab (gitlab.com or your organization's own) and Bitbucket Cloud work with the same tools as GitHub ones. [GitLab and Bitbucket](/administer/forges) says how to connect them, what differs, and how to send their webhooks.

Name a repository of theirs by its `https` address, in a request or in a mission's repositories: `owner/name` alone means GitHub. A mission's review or comment is posted on the forge its event came from.
