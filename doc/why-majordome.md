---
title: Why Majordome
description: The problem it solves, what it does about it, and when something else is the better tool.
---

## The problem

A coding agent on your own laptop is easy to get. An agent your **team** can rely on is not. As soon as a second person wants in, the questions change: whose credentials does it use, where does it run, who sees what it did, who pays, who approves, and how do you ask it for something from Slack?

Today's answers each leave a piece for you:

| What you can pick | What it does well | What is left to you |
| :--- | :--- | :--- |
| **An agent on each person's machine** (Claude Code, Codex, OpenCode) | Speed and flow for one developer | It runs as that person, with their access. Shared sessions, one audit trail, spend limits and a consistent environment are yours to build |
| **A vendor's hosted agent** (Devin, Copilot's coding agent, the cloud modes of Claude Code and Codex) | Nothing to operate | Conversations and orchestration live with the vendor, usually with its models and its billing, even where the code can stay on your machines |
| **An open-source agent platform** | You can host it and read the code | Often one piece is missing: team features are in a paid tier, it depends on another company's cloud, or it serves a single tenant |

Majordome is the platform we wanted to find: **agents for a whole team, on your own servers, with everything in one open-source edition.** [How it compares](/compare) names the alternatives, and says when they are the better choice.

## What it is

A server you run on a Docker host or a Kubernetes cluster. People talk to agents in a web **cockpit** or in **Slack**; **missions** start agents on a schedule or an event. Every conversation gets its own **sandbox**, a disposable machine with your tools installed, where the agent reads, edits, builds, tests and runs things while you decide how closely to supervise it.

## What it does about the problem

### Agents work in a sandbox, not as you

* **Yours to define.** An image with your languages and CLIs, environment variables, encrypted secrets, and each repository prepared right after it is cloned. [Build your agents' sandbox](/administer/custom-sandboxes)
* **Sized for the work.** CPU, memory and disk per sandbox type, node pools through placement profiles, and gVisor or Kata Containers for a stronger boundary.
* **Only there when needed.** It starts with the first command, sleeps when idle, and its volume is deleted after a delay you choose.
* **Scales with your cluster.** On Kubernetes a sandbox is a pod with its own volume. Cluster Autoscaler and Karpenter are told not to evict one that is running a command, and the first call waits while a node is added. The control plane scales too.
* **Holds no GitHub credentials.** It reads through a gateway, and only the platform can publish.

### Use the agent you prefer

An agent is its own instructions, model, tools, skills, knowledge, limits and sandbox. Built-in ones cover a general engineer (Rocky, the robot in the logo), a backend developer, a reviewer, an architect and a security auditor; edit them or write your own. [Agents](/use/extend#agents-personas)

Each agent also has a **runtime**: Majordome's own loop, with any provider or a self-hosted model, or the official **Claude Code** or **Codex** program. Permissions, questions, missions and Slack work around all three. Subscriptions stay personal: one is only ever used for its owner's own requests, within the vendor's terms. [Claude Code and Codex agents](/use/external-harnesses)

![The agent editor, on the choice of runtime: Majordome, Claude Code or Codex](assets/showcase/agent-editor.png)

### Skills live where you review them

Keep skills in a Git repository, reviewed like code, and Majordome follows it: a push updates them, and an edit made in the cockpit, or proposed by an agent, becomes a pull request. Skills in the Agent Skills format and Claude plugin marketplaces work as they are. [Skills from a repository](/use/skill-sources)

### Work starts where it happens

* **Slack.** Run several bots, each with its own agent. They work in the thread or privately, ask with buttons, and read what your policy allows. Every thread is also a session in the browser. [Slack](/use/slack)
* **Microsoft Teams, Mattermost and Discord.** People link their account and work as themselves. [Teams, Mattermost and Discord](/use/teams-and-mattermost)
* **Missions.** Run an agent on a schedule, on a GitHub, GitLab, Bitbucket, Jira or Linear event, or on a signed webhook. The result arrives as a pull request, a review, a comment, a Slack message, or JSON checked against your schema. [Missions](/use/automation)
* **Your own agents.** Claude Code, Cursor or any MCP client can open the same sandboxes. [Sandbox MCP](/use/sandbox-mcp)

![A Slack thread opened in the browser: two people ask, the agent finds the bug and opens a pull request](assets/showcase/slack-thread.png)

![A mission that reviews pull requests: what starts it, who works, where the result goes](assets/showcase/mission.png)

### Pull requests you can trust, and that get finished

* **Signed commits.** Either GitHub signs them (the **Verified** badge), or they carry a member's own GPG key, which never enters a sandbox. Co-author trailers are kept.
* **The right identity.** The organization's GitHub App does the platform's work; each member's linked account is used to act as them.
* **Follow-up.** The session that opened a pull request wakes when a check fails or a teammate reviews it, reads the log or the thread, pushes a fix and replies. [Following a pull request](/administer/github#sessions-that-follow-a-pull-request)

### You decide how much to trust it

Supervision goes from *Read-only*, through *Ask first* (every edit, command and publish waits for you), to *Auto*. Questions and approvals are cards that wait as long as you need. A checkpoint is taken before a turn first changes your workspace, so you can restore its files. Organization policy can approve or deny by risk, and lock the mode. [Supervision](/use/sessions#supervision)

![A question card with three options, one recommended](assets/showcase/question.png)

### Many teams can share one installation

This is the part teams most often have to build themselves, or pay for.

* **Organizations are separate tenants.** Each has its own members, models, keys, sandboxes, Slack bots, policies and audit log, and they are isolated in the database itself with row-level security, not only in application code. A person can belong to several.
* **Teams own things.** Agents, skills, MCP servers, knowledge bases, provider keys, sandbox types and spend limits can belong to a team, whose own administrators run them without being administrators of the organization. A budget the organization sets on a team can only be tightened by it. [Teams](/administer/organization#teams)
* **Everything has an owner:** you, a team or the organization. Moving something from one to the other is a change of owner, and the form says who will be able to use it.

One platform group can run agents for a whole company, or for several clients, without one installation each.

### It can be governed

* [Single sign-on](/administer/sso), invitations, roles and capabilities, and who may use each agent.
* Spend limits per organization, person, agent or Slack workspace, and an agent can have its own provider key.
* An [audit trail](/administer/security), secret redaction, and a retention period for each kind of data: sessions, traces, memories, attachments, audit events.
* Secrets encrypted at rest and never shown to the model or the logs.
* Internal tools through [MCP](/use/extend#mcp-servers). Command-line servers run on a separate, locked-down runner, where the agent's code cannot read their credentials.

### Work that takes hours is normal

A turn survives a restart, waits for CI or a review without spending tokens, takes your messages while it works, and hands pieces to subagents in their own worktrees.

## One edition

There is no paid tier, no license key and no feature list with a "contact us" column. Majordome is GPL-3.0, and contributions come in under the same license with no agreement that would let anyone, the maintainers included, move contributors' code into a closed edition. You pay for your servers and your model provider.

## When something else is the better tool

* **You work alone on your own machine.** A terminal agent is lighter: nothing to host, and it sees your working tree directly.
* **You want help inside your editor.** Majordome is a cockpit and a Slack bot, not a plugin.
* **You do not want to operate anything.** Majordome needs a database, a container host and someone to keep them healthy.
* **You need a certified service or a support contract.** Majordome is software you run; the compliance of your deployment is yours to establish.
* **Your code is on Azure DevOps or your own Bitbucket Data Center.** They are not supported. [Where Majordome is behind](/compare#where-majordome-is-behind)

One security note belongs here, not in a footnote: the Docker sandbox driver needs the host's Docker socket, which is equivalent to root on that machine for whoever controls the backend. Use Docker Compose for a single trusted team, and Kubernetes for many users or anything exposed to the internet.

## Next

* [Quickstart](/quickstart): try it in five minutes.
* [How it compares](/compare) with the alternatives.
* [Install](/install/index): pick how to run it.
