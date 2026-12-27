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

By default each session runs in a local container (Docker or Podman) from the same sandbox image as in the cloud, with the session's files under `~/.majordome-runner/sessions/`. `--native` runs jobs directly on your machine with your permissions, only where your organization allows it.

Codex on a runner uses your own `codex login` when the agent does not pay with an API key. In a container, your login file (`~/.codex/auth.json`, or under `CODEX_HOME`) is mounted into that session's container so Codex can renew it: what the agent runs there can read and change it, as it could natively. Use an API key where that is not acceptable.

A session's container runs with no new privileges, at most 1024 processes and 8 GB of memory, and is stopped after 30 minutes without use (the next turn starts it again). Change these on your machine before `connect`: `MAJORDOME_RUNNER_MEMORY` (`16g`, `0` for no limit), `MAJORDOME_RUNNER_CPUS`, `MAJORDOME_RUNNER_PIDS`, `MAJORDOME_RUNNER_IDLE_MINUTES` (`0`: never stop), and `MAJORDOME_RUNNER_NEW_PRIVILEGES=1` for an image whose commands need `sudo`. Deleting a session removes its container and folder from your machine within a few minutes of the runner being connected.

**Only your own messages run on your runner.** In a session you share, others can read the work, but what they write is never given to it: a message sent while your turn runs waits for a turn of its own, on their runner, and the composer says why. Only you can answer the questions it asks and approve what it wants to run; others can deny. The transcript your runner receives leaves out what they wrote and the answers to it, and so does the context of a Slack thread.

**Keep it up to date.** Upgrading Majordome does not update a runner that is already installed. When yours lacks a security fix, its row says **Update this runner** and shows the command: stop the runner, run it, and start the runner again. A session's container is made again when the deployment's images or your limits change; the session's files are kept.

A turn needs your runner online when it starts; the runner's row shows **online** while it is connected. A connection that drops during a turn does not end it: the program keeps running, and the runner has two minutes to reconnect. A wrong or removed token stops the runner with a message.

On a runner the work happens on your machine, so the session's **Changes** and **Git** tabs (which read a cloud sandbox) stay empty, and the agent publishes with git on your machine instead of Majordome's `git_push` and `git_open_pr` (in a container, only what you mount or configure there can push). With several API replicas, a turn finds your runner only on the replica it is connected to; a turn on another one runs in the sandbox when the agent allows it, and is otherwise refused.

## What is different from Majordome's own loop

The vendor's program runs the turn, so it brings its own tools (shell, edits, search, web), its own compaction and its own subagents. The agent's tool list and the Slack channel's apply to them: without `bash_exec` there is no shell, without `file_edit` no edits (Codex can still run its own read-only commands, such as `ls` and `cat`). Through Majordome it also gets:

* the organization's **MCP servers** of the agent, your **memories** (`remember`, `recall`, `forget`), **knowledge bases**, **skills** (those that run Python included), `ask_question` and `request_approval`, artifacts, change proposals, mission deliveries and Slack's tools in a Slack thread;
* **repositories**: `clone_repository` clones into the sandbox, runs the organization's repository setup and makes the repository the one `git_push` publishes (`set_active_repository` switches between clones);
* **publishing**: `git_push` and `git_open_pr` with your identity and the organization's signing (the sandbox holds no forge credential, so the program cannot push by itself);
* **durable waits**: `wait_for` (CI, a review, a background process, a delay) ends the turn as *waiting*, and the session wakes with the result; `github_watch` follows a pull request. The program's own schedulers and background tasks are off;
* the **browser** tools, your **other sessions** (list and read), the session's title and its **checklist**.

### What works with each program

| | Claude Code | Codex |
| --- | --- | --- |
| Images and files attached to a message | Yes | Yes |
| A message sent while it works | Yes | Yes |
| Stop, rewind, *Edit and resend*, *Regenerate* | Yes | Yes |
| Permission modes, approvals, dangerous-command gates | Yes | Yes; its own read-only commands are never asked about |
| Organization hooks on its own tools | Every mode, Bypass included | Every mode but Plan; not on its read-only commands or web searches |
| Approving a plan to leave Plan mode | Yes | No: change the session's permission mode |
| Reasoning effort, turn cost limit, spend limits | Yes | Yes |
| **Changes** entry for files written by shell commands | No | No |
| Majordome's subagent roles | No, it runs its own | No, it runs its own |
| Variables set with `env_set` | No | No |
| The agent's **Model** settings (model, temperature) | No: the Runtime section chooses | No: the Runtime section chooses |
| Checklist reminders | No | No |

The agent editor says the same under **Runtime**, and warns when the agent's tool list names a tool the program will not have. A failing `post_tool` hook on one of the program's own tools is shown on the step and sent to the program as a message.

With permission modes: in Ask and Auto-edit modes its commands and edits wait for your approval like any other; Plan mode refuses changes; dangerous commands are gated in every mode but Bypass. Codex runs its own list of read-only commands (`ls`, `cat`, `grep`, `git status` and the like) without asking, so neither an approval nor a hook sees those, nor its web searches (leave `web_search` out of the agent's tools to turn them off). To be asked for nothing again, choose *No approvals* (Bypass), where your organization allows it; hooks still run.

### While a turn runs, and after

* A message sent during a turn reaches the program at its next step. One that arrives as it finishes is answered right after, in the same turn; one it refuses runs as the next turn.
* **Stop** interrupts the program and ends the tool calls it was making. A program that does not end is closed, with what it was running.
* Attached PNG, JPEG, GIF and WebP images go to the program as images (up to 5 MB each and 20 MB per message), text files with the message (long ones cut, within one budget for all of them), and the rest, larger images included, are named at their place in the sandbox. A runner cannot open those.
* If the program's own record of the conversation is gone (a released workspace, another machine), or you rewind the session, it starts a new one from the conversation kept here.

GitHub activity on a pull request the session follows still starts a new turn. On a runner, the sandbox's tools (`clone_repository`, `git_push`, background processes, the browser) are not offered: clone and publish with git on your machine.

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
