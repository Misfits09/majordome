---
title: Claude Code and Codex agents
description: Agents that run their turns through the official Claude Code or Codex program, on your own subscription or an API key, in a sandbox or on your own machine.
---

An agent's **runtime** decides what runs each of its turns. Most agents use Majordome's own loop. An agent whose runtime is **Claude Code** or **Codex** runs the vendor's official program instead, with the agent's prompt, skills, memories and MCP servers, and everything around the turn stays the same: the conversation streams in the cockpit and in Slack, steps and diffs appear as usual, approvals and questions come to you, and you can send a message while it works.

You recognise it by its mark (Claude Code's coral spark, Codex's prompt): on the session in the sidebar, in a banner above the conversation, in the header's agent pill, and next to the agent in the agent picker and the agent list. Hover the mark for which program runs it, where, and who pays. The header's agent pill also shows, on hover, how much of your plan's current windows is used.

### Your plan's usage

Claude Code and Codex report what your plan has left while they work, so Majordome shows it as of your latest turn, never live:

* the **session header**: the agent's pill names the harness; hover it for each window, when it resets and how old the report is (live while a turn runs). Once a window passes 80%, the pill shows it (`5 hours 85%`);
* the session's **usage** panel, under **Plan usage**;
* **Settings → Subscriptions & runners**: on your Claude subscription, and on each runner for the turns it ran with your own sign-in (Codex included).

Each one says when it was last reported. Anything you used elsewhere since (the Claude app, another computer) is not counted until your next turn here. Before your first turn on a plan, nothing is known yet. Only you see your plan's usage.

When you choose Claude Code or Codex in an agent's **Runtime**, the editor lists what you still have to set up for it to run for you: a runner to add or start, a subscription to connect, or a deployment rule that sends subscriptions to runners. Its links open the setup page in a new tab, and the list updates when you come back. Everyone who talks to the agent needs the same setup on their own account.

## Who pays

The agent's **Runtime** settings choose one of:

* **Your own subscription.** Claude Pro, Max, Team or Enterprise for Claude Code. It is always the plan of the person who sent the message: a subscription is never shared, never another member's, and never used for anyone else's request.
* **An API key.** Your own key (Settings → My keys), or the organization's when an administrator lets organization keys pay for harness turns.
* **Your subscription, then your own API key** once a usage limit of the plan is reached, if you switched that on (Settings → Subscriptions & runners).

### Your responsibility

Connecting a subscription asks you to accept this notice:

> Your subscription, your responsibility. Majordome runs the official Claude Code (or Codex) program with your own sign-in, only for requests you send yourself. You must make sure your use follows your plan's terms: consumer plans (Pro, Max, Plus) are for your own use, and work for a company may require a Team or Enterprise plan or an API key. Never share this connection. Anthropic or OpenAI may limit or suspend accounts that break their terms; Majordome cannot prevent or undo that. In a sandbox, Majordome hands the token to the program so that the commands it runs cannot read it, but the program still spends your plan on your behalf.

You are asked again whenever the notice changes.

## Connect your Claude subscription

1. On your computer, run `claude setup-token` and sign in with your Claude account. It prints a long-lived token.
2. In Majordome, open **Settings → Subscriptions & runners**, paste the token, tick the notice and **Connect**.

Only a fingerprint of the token is ever shown again. Disconnect it there at any time; connecting a new token replaces the old one. The card shows what your plan has left (the 5-hour and 7-day windows) and when that was last reported.

A subscription runs in a sandbox only where your deployment allows it, and only in a session nobody else uses: a session you share, a session with collaborators and a shared Slack thread refuse it (a private request or a direct message is fine). Use an agent that pays with an API key there, or a runner.

## Run on your own machine: runners

A **runner** runs your Claude Code and Codex turns on your own computer or VM, with your own sign-in. It connects out to Majordome; nothing reaches into your machine.

1. **Settings → Subscriptions & runners → Add a runner.** Copy the three commands shown (the token appears only once).
2. On your machine:

   ```bash
   uv tool install https://<your-majordome>/v1/runners/package/majordome_runner-<version>-py3-none-any.whl
   majordome-runner login claude        # paste the token from `claude setup-token`; kept on this machine only
   majordome-runner connect --url https://<your-majordome> --token rcrun_...
   ```

3. In an agent's **Runtime**, choose **The requester's runner** (or *their runner when it is online, else the sandbox*).

By default each session runs in a local container (Docker or Podman) from the same sandbox image as in the cloud, with the session's files under `~/.majordome-runner/sessions/`. `--native` runs jobs directly on your machine with your permissions, only where your organization allows it. Codex on a runner uses your own `codex login`.

**Only your own messages run on your runner.** In a session you share, others can read the work, but what they write is never given to it: a message sent while your turn runs waits for a turn of its own, on their runner, and the composer says why. Only you can answer the questions it asks and approve what it wants to run; others can deny. The transcript your runner receives leaves out what they wrote and the answers to it, and so does the context of a Slack thread.

**Keep it up to date.** Upgrading Majordome does not update a runner that is already installed. When yours lacks a security fix, its row says **Update this runner** and shows the command: stop the runner, run it, and start the runner again. A session's container made before the update keeps its old tools: remove it (`docker ps -a --filter name=majordome-runner-`, then `docker rm -f <name>`) and the next turn makes a new one; the session's files are kept.

A turn needs your runner online when it starts; the runner's row shows **online** while it is connected.

On a runner the work happens on your machine, so the session's **Changes** and **Git** tabs (which read a cloud sandbox) stay empty, and the agent publishes with git on your machine instead of Majordome's `git_push` and `git_open_pr` (in a container, only what you mount or configure there can push). With several API replicas, a turn finds your runner only on the replica it is connected to.

## What is different from Majordome's own loop

The vendor's program runs the turn, so it brings its own tools (shell, edits, search, web), its own compaction and its own subagents. The agent's tool list and the Slack channel's apply to them: without `bash_exec` there is no shell, without `file_edit` no edits (Codex can still run its own read-only commands, such as `ls` and `cat`). Through Majordome it also gets:

* the organization's **MCP servers** of the agent, your **memories** (`remember`, `recall`), **knowledge bases**, `ask_question` and `request_approval`, artifacts, change proposals and mission deliveries;
* **repositories**: `clone_repository` clones into the sandbox, runs the organization's repository setup and makes the repository the one `git_push` publishes (`set_active_repository` switches between clones);
* **publishing**: `git_push` and `git_open_pr` with your identity and the organization's signing (the sandbox holds no forge credential, so the program cannot push by itself);
* **durable waits**: `wait_for` (CI, a review, a background process, a delay) ends the turn as *waiting*, and the session wakes with the result; `github_watch` follows a pull request;
* your **permission mode**: in Ask and Auto-edit modes its commands and edits wait for your approval like any other; Plan mode refuses changes; dangerous commands are gated in every mode but Bypass. Your organization's hooks run before the commands and edits it asks about, in every mode but Plan. Codex runs its own list of read-only commands (`ls`, `cat`, `grep`, `git status` and the like) without asking, so neither an approval nor a hook sees those. To be asked for nothing again, choose *No approvals* (Bypass), where your organization allows it.

Not available in a harness turn: Majordome's own subagent roles and the checklist reminders. GitHub activity on a pull request the session follows still starts a new turn. On a runner, the sandbox's tools (`clone_repository`, `git_push`, background processes) are not offered: clone and publish with git on your machine.

### In missions

A mission's runs use the sandbox, never a runner, and a subscription pays only for its owner's personal missions (see [Missions](/use/automation#missions)). When Anthropic refuses your subscription's token, **Settings → Subscriptions & runners** marks it *refused* with the provider's answer, every turn and mission run it pays for fails until you connect a new token, and you get one Slack message about it. An agent that pays with *your subscription, then your own API key* switches to the key while the token is refused.

## When a turn cannot run

The error card says what to fix:

| Card | What happened |
| --- | --- |
| *The agent's harness has no sign-in or key it may use* | No subscription connected or accepted, a token the provider refused, a shared session on a subscription, or no API key the agent may use. |
| *A usage limit of the subscription was reached* | Your plan's window is spent; the card says when it resets. |
| *The agent's harness could not run* | Your runner is offline (your messages run on your own runner only, never on a colleague's), or the program could not start in the sandbox. |
| *The harness used a model this organization does not allow* | The turn was stopped; choose an allowed model in the agent's Runtime. |

An agent may also be set to run Majordome's own loop instead when its harness cannot run.
