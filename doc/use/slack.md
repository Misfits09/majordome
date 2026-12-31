---
title: Slack
description: "Work with Majordome from Slack: mentions, direct messages, slash commands and streamed replies."
---

If your administrator has [connected Slack](/administer/slack), you can use the same agent from Slack. Every Slack thread is also a [session](/use/sessions) in the web app, so work can move between the two.

## What you see

**Response modes: Thread vs Private session.** Your administrator can configure bots and routes to respond in one of two modes:
- **Thread mode (public):** while Slack's status line shows the bot is working, a progress message in the thread shows the step it is on and the agent's checklist (each item with its status). When the turn ends, that message is removed and the answer is posted as a new reply, so you get Slack's usual notification. It closes with a small line: Done, Waiting or Failed · time · what changed · cost · pull request · **Open in Majordome**. A turn that only answers posts the answer directly. To stop a turn you asked for, click Slack's stop button under the thread, reply `stop` in the thread (`@<bot> stop`, `arrête`, `annule` and `cancel` work too), or use the bot's command: `/<command> stop`. A stop is never queued as a request: it stops the turn, drops the messages waiting behind it and cancels what the turn was waiting for. Only the person who asked can stop it. In the web app, a session that came from Slack shows the Slack icon in the sidebar, a banner above the conversation saying it is bound to a Slack thread, and **Open in Slack** links to the thread.

**Who can open a thread's session.** Anyone in your organization who has the **Open in Majordome** link can read the session of a thread in a public channel, without it filling everyone's sidebar. A thread in a private channel or a group direct message is open only to the people who took part in it with a linked account, and to those it is then shared with. It appears in your own list, and you can write in it from the web app, once you take part in the thread with a linked account. Direct messages and private requests stay with the person who asked. Majordome asks Slack what the channel is at each request, and when it cannot tell, treats it as private. A thread from before this rule becomes readable by link again at its next message in a public channel (operators: [`MAJORDOME_CHAT_LINK_ACCESS`](/install/configuration)). A direct message to a bot that has no agent of its own runs with your [default agent](/use/personal-settings).
- **Private mode:** When invoked, the bot marks your message with an acknowledgement reaction (default :white_check_mark:), and that is all the channel sees. The work happens in a thread of your **direct messages** with the bot, which starts with a link to your request and its first words. That thread works like any other: the step it is on, Slack's status and stop button, questions and approvals, and the answer with **Open in Majordome** and **Share in thread** (which posts the answer in the channel thread when you choose). Reply in the DM thread to continue, or `stop` to stop the work. A later mention of the bot in the channel thread continues the same private session in the same DM thread. If the bot cannot message you (its Messages tab is turned off), it tells you so and does not run the request.

**Follow-ups and mentions.** By default the bot answers in a thread only when it is mentioned: replies between people are theirs. Your administrator can let it take replies without a mention, either those that read like a request, or those a classifier model judges to be addressed to the bot (reading the thread, it tells "fix this too" from a summary of the bot's answer). In the channel thread, a private session continues only with a mention; in its DM thread, every reply continues it. Editing your latest request while the agent works on it tells the agent what changed, and it keeps the work that is still valid; once the turn has ended, the edit runs the request again with the new text. Deleting the request while the turn runs stops the turn.

**Pull requests get a card.** When the agent opens a pull request, a card shows its link, branch, the files changed and the CI state, and is updated in place when CI passes or fails and when the pull request is merged or closed.

**Waits are said.** A turn that waits ("Waiting for CI on acme/api#123; I'll post here.") says so in its summary, and the result is posted in the thread when it arrives.

**A failed turn offers Retry.** In a shared thread the bot says that something went wrong without the raw error (open the session for the details); in your direct messages it says what failed. **Retry** runs your request again; only you can click it. A turn stopped from the web app says so.

**Every turn reaches the thread.** Work that continues without a new Slack message (a CI result or a review the agent was waiting for, a long task's next step, a restart, a message someone sent from the web app on this session) is posted in the same thread, as its own answer.

**A message sent while the agent works steers it.** The agent takes it into account at its next step and answers once, in the reply it is already writing; the bot only shows "Got your message, taking it into account..." in the thread's status. Several messages sent in a row reach the same answer. If the server restarted and the agent is about to continue its work, your message is taken by the continued work. When someone else's work is running that you may not steer (a member continuing the thread from the web app while your account is not linked, for example), the bot says so and your message gets a turn of its own. A message with files starts its own turn, and a message sent after the last answer starts a new turn.

Stopping a turn leaves its background subagents running: the answer to your stop names them, and they are stopped from the session in Majordome.

**Questions and approvals are buttons in the thread.** When the agent needs a decision, or wants to run something your organization requires [approval](/administer/security#b-per-org-approval-policy) for, it posts buttons named after the action ("Approve git push"). An approval names the repository and branch a call acts in and shows what it would send (a comment, a description); a plan, command, text or diff too long for the message is attached in the thread (with [long output as files](/administer/slack) off, the message links the session instead). A question with several possible answers has checkboxes and **Submit**, and every question has **Other…** for an answer of your own. Long options are listed in full above the buttons. Once answered, the message shows the decision and its buttons go away. In thread mode they are posted to the thread; in private mode, to your DM thread. Only the person the work is for can answer, whether they asked in Slack or carried on in the web app with their linked account; when they have no linked Slack account, the thread shows a link instead of buttons. This keeps working after a restart: a question that was waiting when the server restarted is picked up again from the stored question, and the work continues in the same thread.

**Long output is attached, not split.** An answer longer than a few thousand characters is summarised in the thread and attached in full as `answer.md`. A large change is listed in the thread and attached as `changes.diff`. Screenshots the agent takes are uploaded as images.

**Files you attach are read.** Logs, screenshots and CSVs attached to a message that mentions Majordome are downloaded into the sandbox and shown to the model.

## What the agent can do in Slack

Besides your workspace tools, the agent has Slack's own:

| Tool | What it does |
| :--- | :--- |
| `slack_read_thread`, `slack_read_channel_history` | Read the thread or channel it was asked in, or another one the session may read (below). |
| `slack_list_conversations`, `slack_list_channel_members` | Find channels, and who is in one. |
| `slack_resolve_user`, `slack_get_user` | Find someone by name, handle or e-mail; see their title, timezone, status and user groups. Their e-mail is never shown. |
| `slack_list_user_groups`, `slack_get_user_group_members` | List user groups (`@backend`, `@oncall`…) and their members, and how to mention a group (`<!subteam^ID>`). |
| `slack_get_permalink` | Link to a message. |
| `slack_search` | Search Slack as you, in a session only you see, once you connected your account. |
| `slack_read_file` | Save a file someone shared (its id is listed under the message in what the agent reads) into the agent's workspace, from a conversation the session may read. Files you send with your message are saved for it already. |
| `slack_send_message`, `slack_send_dm`, `slack_add_reaction` | Post (with files from the agent's workspace attached, for example a chart under its answer, or laid out with [Block Kit](https://docs.slack.dev/block-kit/) blocks when you give it the JSON or ask for a layout; their buttons only open links), message someone, react. These follow your organization's Slack policy and permission mode. |

Reading never needs approval, even in *Plan* mode. A private channel or another person's direct messages are only readable from inside that conversation; in a thread, the agent lists public channels and that conversation alone. A channel the organization names in `outbound_channels` can be read and listed from any thread; `*` names none.

**Reading outside Slack follows who can see the session.** In a session only you see (your own conversation, or your personal mission's run), the agent reads and searches Slack **as you**, once you [connected your account](#connect-your-account): exactly what you can read, nothing more. In a session others can see (shared, a team's or the organization's mission), it reads public channels and the channels the mission is bound to, never as one person. Answers and posts always come from the bot.

**Binding a mission to channels.** In a channel, run `/<command> bind <mission id>`; the id is on the mission's card. You need a connected account that may change the mission, and the bot must be in the channel, so invite it first. The mission's runs then read that channel. A mission can be bound to several channels (up to 10, through the same bot), for example two private channels it reads and a third where it reports. **When one of them is private, everything the runs post goes only to the mission's bound channels**, so nothing read in a private channel ends up anywhere nobody bound; bind the channel it reports in too. A Slack thread in a private channel posts only in that channel. `/<command> unbind <mission id>` in a channel, or **Unbind** beside the channel on the mission's card, removes it.

## Ways to start

Your organization may connect multiple bots (e.g. `@MajordomeDev`, `@MajordomeOps`, `@MajordomeTriage`), each mapped to its own agent or to a router that picks one. Mentioning a bot routes your request directly to it.

| You do | What happens |
| :--- | :--- |
| `@<bot> <task>` in a channel | Answers in that message's thread (or privately, if configured). Mention it again in the thread to continue the same conversation. |
| Message the bot directly | A private conversation under your own Majordome account (once linked). A new message within an hour of the last continues the same session (your administrator sets the window). |
| `/<command> new <task>` | Posts "you asked *the bot*: …" (by its name) and works in a new thread. Each bot has its own command, named after it (`/triage` for `@triage`); `help` lists them. |
| `/<command> status` | Lists your recent Slack threads and which are running (only you see it). |
| `/<command> stop` | Stops what you have running with that bot in this channel. |
| `/<command> bind <mission id>` | That mission's runs read this channel too (only you see the reply); `unbind` removes it. |
| `/<command> connect` | Where to connect your Slack account. |
| `stop` in a thread | Stops your turn in that thread, or the wait it is paused on (also `@<bot> stop`, `arrête`, `annule`, `cancel`). |
| **Ask Majordome** in a message's ⋮ menu | Works on that message, in its thread. |
| Open the app's **Home** tab | Who you are linked as, your recent threads and these tips. |

**Shortcuts** in a message are taken out of it and applied to that request: `!fast` (less reasoning) and `!deep` (more), `!agent <name>` (answer with that agent, if you may use it), `!repo <owner/name>` or `!repo <owner/name>@<branch>` (work on that repository). They go through the same rules as the web app, so a locked setting stays locked. A message that starts with `(aside)` is not for the bot.

**Channel repositories.** A channel can be given a repository and branch in the bot's routing table; the agent is told to clone it before it starts, so you don't have to name it each time.

---

## Connect your account

**Viewers.** A linked member whose role is *viewer* publishes nothing from Slack, in direct messages too, as in the web app.

**Publishing from a shared channel.** In a channel thread, the agent cannot push, open pull requests, revert or change anything on GitHub, GitLab or Bitbucket for an unlinked person: it reads them only, in their direct messages too. For a linked member of the organization, it can, under that member's own GitHub identity, after the member approves each publication and each change on the forge (a comment or a review included) with the button the agent posts (unless the administrator turned on *restrict linked members*).

Without a connection, your direct messages belong to a **guest** member made for your Slack account (it cannot sign in, has no credentials of its own, and an administrator can see its sessions), and a channel conversation belongs to the workspace's guest (no one's personal credentials are ever used in a shared thread). Connecting links you to your own Majordome account for direct messages (your GitHub access, your model keys, your spend limits and the agents you may use), and lets the sessions only you see read and search Slack as you. When you connect, the sessions your guest started become yours.

Open **Settings → Slack** (see [your settings](/use/personal-settings#slack)) and choose **Connect Slack**. Slack asks you to approve reading the channels you are in and searching; it never grants posting as you or reading your direct messages. **Disconnect** on the same page revokes the token at once. The button appears once an administrator added the app's OAuth client to a bot.

**Opening a conversation you started before connecting.** A direct message you had with the bot before connecting belongs to your guest, so a colleague, or you when you are not connected yet, cannot open it in Majordome. Open its address anyway: Majordome says the conversation was started in Slack by that Slack user and offers **Connect Slack**. Slack proves who you are; if you are that Slack user, the conversation becomes yours and opens. Nobody else can read it: nothing is shared. Your account must not already be linked to another Slack user, and administrators can always open any conversation.

Administrators can also turn on **auto link by verified e-mail** (see [Administrator settings](/administer/slack#3-administrator-settings-settings-slack)), which matches the Slack profile e-mail against members of the workspace's own organization.

An administrator binds the connected workspace to the organization under **Settings → Slack → Workspace**. Unbound workspaces use `SLACK_DEFAULT_ORG_ID` (see the [configuration reference](/install/configuration)).

## When you left the page

When a turn you started in Majordome, or your mission, waits for your approval or your answer, and you have had no page of Majordome open for a minute, the request comes to you as a direct message with its buttons. Answer there and the work goes on in its own conversation. Answer anywhere else, or stop the turn, and the message says so and loses its buttons a few seconds later. Each request is sent once, and only to a [connected account](#connect-your-account) that may still write in the conversation. A conversation that is already in Slack, Teams, Mattermost or Discord shows its requests there instead.

**Slack message while away**, in **Settings → Preferences**, switches it off.

## Missions

A [mission](/use/automation#missions) can deliver each run's result to a Slack channel through one of your bots, with a link to the session.

---
