---
title: Majordome
description: "Open-source coding agents for your whole team, each in its own sandbox, on your infrastructure."
---

Majordome runs **coding agents for your whole team**, on your own Docker host or Kubernetes cluster. Hand over a task from the browser, from Slack or from a GitHub event. An agent does the work in its own **sandbox**, a disposable machine with your tools installed, asks when a decision is yours, and comes back with a diff or a pull request with signed commits.

One installation serves many teams, each with its own agents, keys, tools and budget, and several organizations isolated from each other in the database. It is open source, in one edition: sign-in, teams, roles, spend limits and the audit trail are included.

![Majordome working on a request](assets/demo.gif)

## Your first task in three steps

<Steps>
  <Step title="Start it">
    With Docker and a model key:

    ```bash
    curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh
    ```
  </Step>
  <Step title="Sign in">
    Open `http://localhost:7070` and press **Sign in**. You are the administrator of a fresh organization.
  </Step>
  <Step title="Ask for something">
    *Clone pallets/click, run its tests, and explain how the project is organized.* Then try a repository of your own.
  </Step>
</Steps>

## Where to go next

<CardGroup cols={2}>
  <Card title="Try it" icon="bell-concierge" href="/quickstart">
    Your first finished task in about five minutes, on your own machine.
  </Card>
  <Card title="Use it" icon="message" href="/use/index">
    Ask for work, review changes, steer a long task, work from Slack.
  </Card>
  <Card title="Set it up for a team" icon="users" href="/administer/index">
    Sign-in, members and roles, models and keys, GitHub, Slack, sandboxes, spend.
  </Card>
  <Card title="Install it for real" icon="server" href="/install/index">
    One server with Docker Compose, or Kubernetes with the Helm chart.
  </Card>
  <Card title="Keep it running" icon="gauge" href="/operate/index">
    Upgrades, backups, monitoring and troubleshooting.
  </Card>
  <Card title="Build on it" icon="code" href="/api/index">
    The REST API and the live WebSocket protocol.
  </Card>
</CardGroup>

Not sure you need it? Read [why it exists](/why-majordome), and [how it compares](/compare) with other open-source platforms, Claude Code, Codex and others.

## Key ideas in one minute

| Idea | What it means for you |
| :--- | :--- |
| **Session** | One conversation with an agent, in the browser or a Slack thread. It keeps its history, its files and its sandbox, and you can share it. [Your first session](/use/index) |
| **Sandbox** | The disposable machine a session works in, built from an image your organization controls. It sleeps when idle and never holds your GitHub credentials. [Sandboxes](/administer/sandboxes) |
| **Agent** | Instructions, a model, tools, skills and limits, run by Majordome's own loop, Claude Code or Codex. Use the built-in ones or shape your own. [Agents and extensions](/use/extend) |
| **Mission** | An agent run that starts on its own: on a schedule, an event or a webhook. [Missions](/use/automation) |
| **Permission mode** | How closely you supervise: read-only *Plan*, *Ask* before every edit and command, or *Auto*. [Supervision](/use/sessions#supervision) |
| **Questions and approvals** | When the agent needs you, it shows a card with options instead of guessing, in the browser or in Slack. |

## What you get

* **A team of agents, shaped to your work.** Ship with built-in agents (a general engineer, a backend developer, a reviewer, an architect, a security auditor), edit them, or define your own: each has its own instructions, model, tools, skills, knowledge, step budget and sandbox. Agents can delegate to parallel subagents.
* **Claude Code or Codex, if you prefer.** An agent can run on the official program instead of Majordome's own loop, with the same sandboxes, approvals and Slack threads. [Claude Code and Codex agents](/use/external-harnesses).
* **Work that starts on its own.** Missions run an agent on a schedule, an event or a webhook, and deliver a pull request, a review or a message. [Missions](/use/automation).
* **A sandbox that is ready when the agent arrives.** Each conversation starts in its own isolated environment, built from an image you control, with your toolchains installed, your variables set and your repositories prepared. It sleeps when idle, scales with your cluster, and is released when the work is done. [Build your agents' sandbox](/administer/custom-sandboxes).
* **You stay in control.** Choose how closely an agent is supervised, from read-only planning to approving every edit and command. Questions and approvals appear as cards you can answer in the browser or in Slack.
* **See the work.** Changes as diffs, the workspace as files, running servers in a Preview tab, background processes with their logs, an interactive shell, and a trace of every turn.
* **Slack, for real.** Several bots, each mapped to an agent. Mention one in a thread and watch it work, answer its questions with buttons, work privately or in the open, read threads, channels and user groups, and move to the browser at any point.
* **GitHub, end to end.** Clone with your own identity or your organization's GitHub App, read pull requests, review threads and CI logs, follow a pull request through a long task, and publish **signed commits** (GitHub's Verified badge, or a member's own key that never enters the sandbox).
* **GitLab and Bitbucket too.** The same pull request, review and CI work, and the same missions. [GitLab and Bitbucket](/administer/forges).
* **Your internal tools, safely.** Connect MCP servers, remote or command-line (stdio). Command servers run on a dedicated, locked-down runner, away from the API and from the agent's sandbox, with install scripts and per-member credentials.
* **Your models, your rules.** Bring your own provider keys or a self-hosted model; organization policy controls models, tools, spend, data handling and sandboxes.

Developers extending Majordome itself should read the [developer documentation](https://github.com/Misfits09/majordome/tree/master/dev) in the repository; this site is for people who install, use and run it.
