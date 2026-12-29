---
title: Connect Slack
description: "Create the Slack app, invite the bot, and choose what it may read and post."
---

Majordome works inside Slack: mention a bot in a channel, message it directly, or start work with its slash command. This page connects it and sets the policy; what people see and do is described in [Slack for users](/use/slack).

The connection is **Socket Mode**: Majordome opens an outbound WebSocket to Slack. You need no public URL, no inbound firewall rule and no request signing secret.

---

## 1. Create the Slack app (two minutes, from a manifest)

1. Open [api.slack.com/apps](https://api.slack.com/apps) and choose **Create New App → From an app manifest**, then pick your workspace.
2. Paste this manifest (YAML) and create the app:

```yaml
display_information:
  name: Majordome
  description: A coding agent with its own sandbox, in your Slack
features:
  app_home:
    home_tab_enabled: true
    messages_tab_enabled: true
    messages_tab_read_only_enabled: false
  bot_user:
    display_name: Majordome
    always_online: true
  shortcuts:
    - name: Ask Majordome
      type: message
      callback_id: ask_majordome
      description: Work on this message with Majordome
  slash_commands:
    - command: /majordome # the generated manifest names it after the bot's handle, e.g. /triage
      description: Start, list or stop work, bind a mission, or connect
      usage_hint: "new <task> | status | stop | bind <mission> | connect"
      should_escape: false
oauth_config:
  scopes:
    bot:
      - app_mentions:read
      - assistant:write
      - channels:history
      - channels:read
      - chat:write
      - commands
      - files:read
      - files:write
      - groups:history
      - groups:read
      - im:history
      - im:read
      - im:write
      - mpim:history
      - mpim:read
      - reactions:write
      - usergroups:read
      - users:read
      - users:read.email
    user: # read by members who connect their own account; never posts as them
      - channels:history
      - channels:read
      - files:read
      - groups:history
      - groups:read
      - search:read
      - users:read
  redirect_urls: # in the generated manifest when the public URL is set
    - https://majordome.example.com/v1/slack/connect/callback
settings:
  event_subscriptions:
    bot_events:
      - agent_session_stopped # Slack's stop button under a working thread
      - app_home_opened
      - app_mention
      - assistant_thread_started
      - message.channels
      - message.groups
      - message.im
      - message.mpim
  interactivity:
    is_enabled: true
  org_deploy_enabled: false
  socket_mode_enabled: true
  token_rotation_enabled: false
```

3. **Basic Information → App-Level Tokens → Generate Token and Scopes**: name it `majordome-socket`, add the `connections:write` scope and copy the `xapp-…` token. This is `SLACK_APP_TOKEN`.
4. **Install App → Install to Workspace**, then copy the **Bot User OAuth Token** (`xoxb-…`). This is `SLACK_BOT_TOKEN`.

### What each permission is for

| Permission | Why Majordome needs it |
| :--- | :--- |
| `app_mentions:read`, `message.*` events, `*:history` | Answer when mentioned, in direct messages, and read the thread it was asked in (full context, not just the triggering message). |
| `chat:write` | Post answers (streamed with their steps) and approval buttons. |
| `assistant:write` | Show the "working on…" status and suggested prompts in Slack's assistant panel. |
| `commands` | The bot's slash command (`new`, `status`, `stop`, `bind`, `connect`). |
| `files:read` / `files:write` | Read files you attach (logs, screenshots); attach long answers, large diffs and screenshots. |
| `users:read`, `users:read.email` | Know **who** is speaking; link Slack accounts to Majordome accounts; let the agent look people up (name, title, timezone, status; never their e-mail). |
| `usergroups:read` | Let the agent list user groups (`@backend`, `@oncall`), their members, and mention them. |
| `channels:read`, `groups:read`, `im:read`, `mpim:read`, `im:write` | List conversations and their members, and open DMs, for the agent's Slack tools (limited by your policy, below). |
| `reactions:write` | Let the agent react to a message when asked to. |
| `app_home_opened` | Draw the **Home** tab. |
| User scopes: `channels:history`, `channels:read`, `files:read`, `groups:history`, `groups:read`, `search:read`, `users:read` | Only for members who connect their own account: the sessions only they see read the channels they are in, their files, and search Slack **as them**. No direct-message, posting or write scope is asked; answers are always posted by the bot. |

> If you add scopes later, reinstall the app so Slack issues a new token.
> An app created from an earlier generated manifest lacks `mpim:read`, `usergroups:read` and the
> `message.mpim` event (group DMs and user groups): copy the manifest again and reinstall.

---

## 2. Configure bots in Majordome (Settings → Slack)

Bots are configured in the cockpit under **Settings → Slack**, by administrators (members see the page's personal settings only):

1. Click **New bot**.
2. Enter a display name, paste the **Bot User OAuth Token** (`xoxb-…`) and **App-Level Token** (`xapp-…`). Tokens enter write-only and are sealed with `CredentialCipher` in the database.
3. Click **Test connection** to verify the credentials and read the bot's name and workspace from Slack. Run it again after renaming the app in its manifest: the bot follows its new display name.
4. To let members connect their own Slack accounts, add the app's **Client ID** and **Client Secret** (Slack: *Basic Information → App Credentials*) on the bot's **Connection** tab, and add `https://<your Majordome URL>/v1/slack/connect/callback` under *OAuth & Permissions → Redirect URLs* (the generated manifest has it when the public URL is set). The secret is sealed like the tokens and leaves only as a fingerprint. The oldest enabled bot with a client is the one members connect through.
5. Download or copy the generated **Slack app manifest** from the Connection tab if you want Majordome to compute scopes and events automatically based on your triggers.

> **Upgrading from 0.3.0:** the `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` deployment variables are ignored (start-up logs a warning while they are set). Add the same Slack app as a bot here: paste its two tokens, and its existing threads start new sessions under the bot. The first bot binds its Slack workspace to your organization; a workspace bound to another organization is refused.

### Multiple bots in one workspace

An organization can run several bots in the same Slack workspace (e.g. `@MajordomeDev`, `@MajordomeSecurity`). Each bot is an independent Slack app with its own tokens and connection. Two bots mentioned in the same thread maintain separate sessions and contexts.

**The organization's global bot is its oldest enabled bot.** Slack tool calls made outside a Slack thread (from the cockpit, a mission or a trigger) run on the bot of the mission's bound channels (one bot reads them all), and otherwise on the global bot. A Slack thread always answers on the bot that started it. Deleting or disabling the global bot passes the role to the next oldest enabled bot. No bot running: the tools answer that Slack is not connected.

**What a session outside Slack may read follows who can see it.**

| Session | Reads |
| :--- | :--- |
| Only its owner sees it (a personal session, or a personal mission's run), and the owner connected Slack | Whatever the owner can read in Slack, **as the owner**, and `slack_search`. Their token is fetched at each call, so disconnecting stops it at once. |
| Anyone else can see it (shared, a team's or the organization's mission, a collaborator, a public link) | Public channels the bot is in, and the channels the mission is bound to, with the bot's token. Never one person's account. |
| A Slack thread | The thread's own rules, unchanged. |

**Binding a mission to a channel.** In the channel, run `/majordome bind <mission id>` (`/majordome` is the bot's own command, e.g. `/triage`; the id is on the mission's card). It needs a connected account that may change the mission (its owner, the team's administrators, an organization administrator), and the bot must be in the channel. Running it there is the proof the person is in the channel; saving a mission from the cockpit never binds or unbinds one. A mission holds up to 10 bound channels, all through one bot; its runs get the read tools. **A private channel keeps what it holds:** when one bound channel is private, everything the runs post goes only to the mission's bound channels (so a mission reads two private channels and reports in a third that is bound too); a chat delivery elsewhere and direct messages are refused. A Slack thread in a private channel posts only in that channel. Unbind with `/majordome unbind <mission id>` in the channel, or **Unbind** beside it on the mission's card.

**Files.** The agent reads a file shared in a conversation it may read (`slack_read_file`, with the session's token: the member's own or the bot's, up to 10 MB) into its workspace, and attaches workspace files to `slack_send_message` and to a mission's chat delivery. A mission's files are stored when the agent hands its result over, so they are posted even after its sandbox stopped.

### Response modes per bot

* **Thread mode:** The bot responds publicly in the Slack thread, streaming each step into its reply, then the answer, where everyone in the channel can see them.
* **Private session mode:** The bot marks the request with a reaction (default `white_check_mark`) and posts nothing else in the channel. The turn runs in the requester's own session and is shown in a thread of their **direct messages** with the bot, headed by a link to the request and its first words: live progress, Slack's status and stop button, questions, approvals and the answer, with a **Share in thread** button that posts the answer in the channel thread. Replies in the DM thread continue the session (`stop` stops it); a later mention in the channel thread continues it in the same DM thread. The app needs `im:write` and the `message.im` event (both in the manifest above). A requester the bot cannot message (Messages tab turned off) gets a one-line ephemeral notice and the request does not run.

### Brain: One Agent or Router

Both are set on the bot's **Routing** tab.

* **One Agent:** All messages to this bot run with the selected agent. The agent must allow guests (its **Access** tab), since Slack users who have not paired use it as guests. A team's agent works too once its team allows guests: its turns use the team's skills and MCP servers, so a team can run its own bot.
* **Router:** An AI classifier evaluates each incoming request against configured routes (each with its own description, examples, target agent persona, and response mode). Out-of-scope messages can be dismissed without creating a session. Follow-ups in a thread remain sticky to the chosen route. Classification decisions are logged under the **Activity** tab and kept 30 days.
  * **Classifier model:** the router's own model, else its classifier agent's model, else the organization's default; it must be allowed by the organization's model policy. Any model that returns structured output works; a small, fast one is enough. Classifications are billed to the organization like any model call, use the credentials bound to the classifier agent, and count against its spend limits.
  * **OpenRouter System One models** (`typesafe/…`, `inception/mercury-decide`) are called through OpenRouter's decision endpoint and return a probability per route; if that call fails the router falls back to structured output with the same model.

---

## 3. Administrator settings (Settings → Slack)

These are the organization's Slack policy. Each bot can choose its own DM policy, outbound channels and how it takes thread replies without a mention (its **Behaviour** tab) and channel profiles (its **Routing** tab), except for a setting the organization locked, which keeps the organization's value for every bot. The agent a bot runs is chosen per bot (**Routing** tab), not here.

| Setting | What it does |
| :--- | :--- |
| `allowed_channel_types` | Where Majordome answers: public channels, private channels, direct messages, group DMs. |
| `dm_policy` | Who the agent may direct-message: nobody, linked members only, or everyone. |
| `outbound_channels` | Channels the agent may post in or react in. Empty limits it to the conversation it was invoked from. `*` allows every channel the bot has been invited to (never direct messages): invite it with `/invite @<bot>` and remove it to take that away, no channel ids to list. Missions may only deliver to these. |
| `allowed_tools` | Which tools the Slack path may use. `*` means every tool, including the tools of the MCP servers the agent can reach, except the deployment's blocked list (`SLACK_BLOCKED_TOOLS`). A list names the tools exactly, so MCP tools must be listed by name (`mcp__<server>__<tool>`). |
| `restrict_linked_members` | Off by default: a member who linked their Slack account uses their own access in DMs and private requests, as in the web app. On: the deployment's blocked tools (`SLACK_BLOCKED_TOOLS`) apply to them too, and while that list holds `git_push` or `git_open_pr` they change nothing on a forge by another tool either. In shared channel threads they are then treated like unlinked users, who never publish, whatever the list says. |
| `external_people` | Whether Slack guest accounts and people of other organizations (Slack Connect) may use the bots. `refuse`: they are told they cannot, and nothing runs. `allow`: they work as guests, on this organization's budget. `default` follows the deployment (`SLACK_EXTERNAL_PEOPLE`, `refuse` unless set). A bot can choose for itself in its **Behaviour** tab. A member who connected their Slack account can always use the bots. |
| `auto_link_by_verified_email` | Link Slack users to members by their verified e-mail: only full members of the bot's own workspace whose address Slack has confirmed. |
| `web_base_url` | The public address of Majordome, for "Open in Majordome" links (falls back to `MAJORDOME_PUBLIC_URL`). |
| `live_progress` | Show the step the turn is on in a progress message (one card, updated in place); when the turn ends the progress message is removed and the answer is posted as a new reply, so Slack notifies the thread. Switched off, only Slack's status line shows progress and the answer is posted when the turn ends. Either way, the person who asked can stop a turn with Slack's stop button under the thread (the app must subscribe to `agent_session_stopped`), the bot's command (`/<command> stop`), or a message that only says `stop` (`arrête`, `annule`, `cancel`, `!stop`). A stop also withdraws the messages queued behind the turn and closes its waits, so nothing restarts the work. |
| `long_output_to_file`, `long_output_chars` | Attach long answers and large diffs as files, and the length that counts as long. |
| `broadcast_mentions` | Off by default: `@channel`, `@here` and `@everyone` in the agent's messages stay text, so quoting a file or an issue that says one notifies nobody. On: they notify the channel, as before. User group mentions (`<!subteam^ID>`) always notify. |
| `thread_follow_ups` | What the bot does with a reply that does not mention it, in a channel thread where it already works. `mention` (default): nothing, only a mention starts a turn. `auto`: it answers a reply that reads like a request (keywords, small talk ignored). `classifier`: a classifier model reads the thread's recent messages and the reply and decides whether the reply asks the bot for something or is meant for the other people (a summary of its answer, a discussion); an undecided or failed classification answers nothing. Its decisions are logged under the bot's **Activity** tab as `respond` or `ignore`, and billed like the router's. In every mode, a private session is never continued from the public thread without a mention. |
| `follow_up_classifier_model` | The model of the `classifier` mode (for example `openrouter/typesafe/jev-latest`, a System One model, or any model with structured output). Empty: the bot's router classifier model, else the organization's default. It must be allowed by the organization's model policy. |
| `channel_profiles` | Per-channel behaviour (below). |

### Per-channel profiles

A channel can have its own persona, house rules, tool scope and sandbox image. In a bot's editor (**Settings → Slack → the bot → Routing**, under the channel profiles) add one profile per channel: persona, response mode, sandbox image, allowed tools and house rules. The organization-wide default is the `channel_profiles` setting, a JSON object keyed by channel id:

```json
{
  "C0123ABCD": {
    "agent_persona": "persona-security",
    "instructions": "Answer in French. Never run commands against production.",
    "allowed_tools": ["file_read", "grep_search", "web_search"],
    "sandbox_image": "registry.example.com/team/security-box:2"
  }
}
```

`allowed_tools` can only narrow what the organization allows. `sandbox_image` must be an image the organization permits (**Settings → Sandboxes**). Direct messages never use a channel profile.

### Who owns Slack sessions

A direct message from a linked Slack user belongs to that member. Everything else belongs to a **guest member** the Slack bridge creates on first contact, in the workspace's organization:

* `slack:<team>:<user>` for an unlinked Slack user's direct messages;
* `slack:<team>` for shared channel threads.

Guests have the `viewer` role, no password and no linked accounts, so they cannot sign in. They appear in **Settings → Members & teams**. They can use only the agents whose **Access** allows guests. When a Slack user links their account, their guest's sessions move to them. Sessions are never created for a user that does not exist: a turn whose session is missing fails instead.

### Safety limits (deployment-wide)

Environment variables bound what an unlinked Slack user can cost or break: `SLACK_USER_TURNS_PER_MINUTE`, `SLACK_CHANNEL_TURNS_PER_MINUTE`, `SLACK_MAX_ATTACHMENTS_PER_TURN`, `SLACK_MAX_CONSECUTIVE_FAILURES` / `SLACK_FAILURE_COOLDOWN_SECONDS` (after three requests of one person that Majordome failed in a row, theirs are paused for five minutes; colleagues are not), `SLACK_ALLOWED_TOOLS` / `SLACK_BLOCKED_TOOLS` (by default `git_revert`, `git_open_pr` and `git_push` are blocked on the unauthenticated path: shared channel threads and Slack users who have not linked their account. Your own list adds to what those people may not do: they never push, open pull requests, revert or change a forge. A linked member's DM or private request runs with their own account and the same tools as the web app, unless the organization turns on `restrict_linked_members`), and `SLACK_HEALTH_CHECK_SECONDS` (below). The settings reference lists every key.

What a Slack workspace's guests may spend (unlinked Slack users and shared channel threads) is a **spend limit** on the subject *Slack workspace* (**Settings → Spend & usage**), like any other limit; a linked member's requests count against that member's limits instead. When it is used up, the bot answers "Workspace budget reached" before any turn starts, so the refused request costs nothing.

---

## 4. Missions that deliver to Slack

A mission (**Missions**) can deliver its result to a **Slack channel** through one of the organization's bots (the first running one when it names none). When a run finishes, Majordome posts the result there with a link to the session. If the organization restricts `outbound_channels`, the channel must be one of them.

---

## 5. Reliability

* **Redelivered events are dropped.** Slack resends an event whose acknowledgement came late; Majordome remembers recent event ids and handles each once.
* **A silent socket is repaired.** A watchdog checks the connection every `SLACK_HEALTH_CHECK_SECONDS` (30) and reconnects after two failed checks in a row.
* **What fails is said.** A request that fails before its work starts, a command run where the bot is not invited, and each attached file that could not be read bring a private notice to the person who asked; the agent is told which files it does not have.
* **Rules that cannot be read start nothing.** When the organization's Slack settings cannot be read, the last ones read apply for up to 15 minutes; without them, the person is told to try again and no turn starts.
* **A restart or a deployment loses nothing and repeats nothing.** The server that takes the connection over shows the questions the running work waits for, and posts the answers of the last hour that the one before did not.
* **A bot that cannot connect is tried again.** A revoked token, or Slack out of reach, is reported on the bot's card in **Settings → Slack** with the reason, and the connection is tried again after 5 seconds, then later and later, up to every 5 minutes. Saving the bot tries at once. One bot in trouble (its stored tokens can no longer be decrypted, say) does not stop the others.
* **Observability.** Each bot's card shows whether it is connected. `GET /v1/slack/status` gives the same for every bot of the organization, whichever server answers: `connected`, `connecting`, `error`, `offline` (no server has reported it for two minutes) or `disabled`; for administrators, also the last error, rate-limit and quota counters, reconnects, dropped redeliveries and the age of the last event.

## 6. Troubleshooting

| Symptom | Likely cause |
| :--- | :--- |
| No reply at all | The bot is not in the channel (`/invite @Majordome`), or `message.channels` / `message.groups` events are missing. Check **Settings → Slack → Test socket**. |
| Replies only to the mention, ignores thread context | `channels:history` / `groups:history` scopes are missing. |
| No steps in the reply, only a spinner | `chat:write` is missing, **live progress** is switched off, or the turn used no tool. |
| Long answers arrive as many messages | `files:write` is missing. |
| "Only the person who asked can answer" | Buttons are answered by the requester only; ask them, or repeat the request yourself. |
| The slash command does nothing | Each bot has its own command, named after its Slack display name (`/triage`) unless you choose one under **Connection → Slash command**; copy the bot's generated manifest into its Slack app and reinstall it. Slack gives a command two apps share to the most recently installed one. |
