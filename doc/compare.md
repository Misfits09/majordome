---
title: How it compares
description: Majordome next to other open-source agent platforms (OpenHands, Open-Inspect, Robin, Centaur, Cyrus, Coder) and to Claude Code, Codex, Grok Build, Copilot and Devin.
---

There are many coding agents, and several are very good. This page is here to help you choose, so it says where each one is the better pick, Majordome included.

> **Read this first.** These products change monthly. The open-source platforms, Claude Code, Grok Build (formerly Cursor) and Coder were checked against their own pages in **December 2026**; the other entries date from **October 2026**, and cells marked † rest on a third-party summary. *Not stated* means we did not find it on the pages listed under [Sources](#sources), not that it does not exist. [Tell us](https://github.com/Misfits09/majordome/issues) what is wrong or out of date.

## Choose by what matters most

| If you mostly want... | Look first at |
| :--- | :--- |
| An agent **in your editor or terminal**, for yourself | Claude Code, Codex, OpenCode, Grok Build, GitHub Copilot |
| A **managed** agent, with nothing to operate | Devin, Claude Code on the web, Codex cloud, GitHub Copilot's coding agent |
| Background agents on **Cloudflare and a hosted sandbox provider**, with no cluster to run | Open-Inspect |
| An agent built on **LangChain's stack**, to fork and make your own | Robin (formerly Open SWE) |
| A **Slack-first** agent on Kubernetes, with any command-line harness | Centaur |
| An agent you **assign Linear issues to** | Cyrus |
| **Development environments for people** as well as agents, with a vendor behind them | Coder |
| One self-hosted platform **for many teams, or several organizations**, where sign-in, teams, roles, spend limits, audit, Slack, missions and Claude Code or Codex all come in **one open-source edition**, on Docker or your own Kubernetes | **Majordome** |

## Open-source platforms you can host

These are the closest to Majordome.

| | License, and what is paid | Where agents run | What can run a turn | Team administration |
| :--- | :--- | :--- | :--- | :--- |
| **Majordome** | GPL-3.0. Nothing is paid | A container per conversation on your Docker host, or a pod on your Kubernetes cluster | Its own loop, Claude Code, Codex | SSO, roles, teams, spend limits, audit log ([tenancy](#one-installation-many-teams)) |
| **OpenHands** | Open-source local and VM editions; Cloud and Enterprise are commercial | Your machine, a container or a VM, shared by conversations; a sandbox for each in Cloud and Enterprise | Its own agent, Claude Code, Codex, Gemini CLI, Pi, OpenCode, or any ACP agent | Roles and multi-user organizations in Cloud and Enterprise; SAML, budgets and central audit logs in Enterprise |
| **Open-Inspect** | MIT. No paid tier stated | Control plane on Cloudflare; sandboxes on Modal, Daytona, E2B and others | OpenCode, Claude Agent SDK | Workspace roles. Designed for a single tenant |
| **Robin** (formerly Open SWE) | MIT for its own code. As it is, it needs LangChain's Managed Deep Agents | LangSmith sandboxes by default; other providers can be configured | Its own agent, on Deep Agents | Not stated |
| **Centaur** | MIT. No paid tier stated | A Kubernetes sandbox per conversation | Amp, Codex, Claude Code, or your own command-line harness | Not stated |
| **Cyrus** | Apache-2.0, self-hosted for free; Pro and Team plans | A Git worktree per issue, on the machine you deploy it to | Claude Code, Codex, Cursor, Gemini, OpenCode | Not stated |
| **Coder Agents** | AGPL-3.0 core; Premium and AI Premium plans. Up to 5 active agents without AI Premium | Coder workspaces on your infrastructure | Its own agent; others not stated | SSO and basic roles are free; audit log, groups and custom roles are Premium |

| | Chat | Code hosting | Starts on its own |
| :--- | :--- | :--- | :--- |
| **Majordome** | Slack; Microsoft Teams, Mattermost, Discord | GitHub; GitLab, including your own; Bitbucket Cloud | Schedules, GitHub, GitLab, Bitbucket, Jira and Linear events, signed webhooks |
| **OpenHands** | Slack | GitHub, GitLab; self-hosted GitLab and Bitbucket Data Center in Enterprise | Schedules and polling; events except in the local edition |
| **Open-Inspect** | Slack, Linear | GitHub, GitLab | Schedules, Sentry alerts, GitHub workflow runs, webhooks |
| **Robin** | Slack, Linear | GitHub | Schedules; opted-in pull requests |
| **Centaur** | Slack; optional Microsoft Teams | Not stated | Schedules and durable workflows |
| **Cyrus** | Linear, Slack, Zulip | GitHub, GitLab | Issues assigned to it |
| **Coder Agents** | Not stated | GitHub; others not stated | Through its API |

### One installation, many teams

This is where the open-source platforms differ most, and where Majordome puts the most work.

| | Several organizations, isolated, in one installation | Teams with things of their own |
| :--- | :--- | :--- |
| **Majordome** | Yes: separate members, keys, models, sandboxes, policies and audit log, kept apart by PostgreSQL row-level security | Yes: agents, skills, MCP servers, knowledge bases, provider keys, sandbox types and spend limits, run by the team's own administrators |
| **OpenHands** | Multi-user organizations in Cloud and Enterprise | Not stated |
| **Open-Inspect** | No: "designed for single-tenant deployment only" | Teams add access controls inside that tenant |
| **Coder** | Multi-organization access control is Premium | Groups are Premium |
| **Robin, Centaur, Cyrus** | Not stated | Not stated |

If one small team shares everything, you will not need this. It matters when a platform group runs agents for a whole company or for several clients, and does not want one installation each. Two limits: [Teams, Mattermost and Discord](/use/teams-and-mattermost) serve one organization per installation, and organizations share the cluster their sandboxes run on, so give tenants who do not trust each other a [stronger sandbox boundary](/administer/sandboxes#runtime-of-a-sandbox-type).

### One by one

**OpenHands.** An established project, with a hosted edition and commercial support next to the open-source one. Its open-source edition runs the widest choice of agents on this page, and suits one person or a group sharing one server. Choose it for that, or if you want a vendor you can call, SAML, or your own Bitbucket Data Center. Majordome differs by including multi-user organizations, roles, budgets, an audit log and a sandbox per conversation in its only edition.

**Open-Inspect.** Widely used, with a web client, automations and a choice of sandbox providers. Choose it if you are happy on Cloudflare and would rather not run a cluster. Majordome differs by depending on no cloud service (it needs PostgreSQL and a container host) and by isolating several organizations in one installation.

**Robin.** LangChain's agent, called Open SWE until recently: it reviews pull requests, watches their CI and answers feedback. Choose it if you already use LangSmith, or want a codebase to fork. Its README warns of breaking changes and says outside contributions are not accepted for now.

**Centaur.** The closest in shape: conversations in Slack, sandboxes on Kubernetes, and the harness of your choice. Choose it if Slack is the only interface you need, or if you use Amp. Majordome differs by adding a web cockpit, Docker as a lighter way to run, and team administration.

**Cyrus.** Takes an issue assigned to it in Linear and works through it with the harness you prefer. Choose it if Linear is where your work lives. Majordome differs by giving each conversation an isolated sandbox instead of a worktree.

**Coder.** Self-hosted development environments, with agents added to them. Choose it if people need those environments too, and you want a company behind it.

## Vendors' agents

| | Where your code runs | License | Slack | Models | Team administration |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Majordome** | Your Docker host or Kubernetes cluster | GPL-3.0 | Yes | Any provider with your keys, or self-hosted | Included |
| **Claude Code** | Your machine; Anthropic's cloud; or your own runners (public beta, Team and Enterprise plans) | Proprietary | Yes, with Claude Code on the web | Claude | Paid team plans |
| **Codex** | Your machine; cloud tasks on OpenAI | Open-source CLI (Apache-2.0) †; proprietary cloud | Yes, on a paid plan with GitHub connected | OpenAI | Depends on the plan |
| **OpenCode** | Your machine, or a headless server you attach to | MIT | Not stated | 75+ providers | No built-in audit log † |
| **Grok Build** (formerly Cursor) | Your machine; cloud agents, which can use machines in your network | Proprietary | Yes | Several vendors | Team plans |
| **GitHub Copilot coding agent** | GitHub Actions | Proprietary | Not stated | Copilot's models | Through your GitHub organization |
| **Devin** | Cognition's cloud; your VPC on Enterprise † | Proprietary | Yes † | Managed by Cognition | Enterprise † |

**Claude Code, Codex and OpenCode.** The best choice for one person working close to their code. You do not have to pick between Claude Code or Codex and Majordome: an agent here can [run on either](/use/external-harnesses), and Claude Code or any MCP client can [borrow its sandboxes](/use/sandbox-mcp).

**Self-hosted execution.** Claude Code and Grok Build can now run tools and keep checkouts on your machines. The rest stays with the vendor: for Claude Code, Anthropic runs the orchestration and stores the transcript; for Grok Build, inference and planning happen in its cloud. If keeping code on your network is enough, that is far less to operate than Majordome. If the conversations, the orchestration and the choice of model must be yours too, it is not enough.

**GitHub Copilot's coding agent.** Nothing to install if all your work is on GitHub: assign it an issue, and comment on its pull request to have it continue.

**Devin.** A managed product with a support contract, for teams that want to operate nothing.

## Where Majordome is behind

* **It is young.** It is at 0.x, with a smaller community than most projects on this page.
* **You operate it.** There is no hosted edition and no support contract.
* **GitLab and Bitbucket are younger than GitHub.** They cover pull requests, reviews, CI and missions, but commits are not signed by the forge, and code search, releases and skill sources are GitHub only ([what works where](/administer/forges#what-works-where)). Each was tried against the real service, and simulated ones guard them on every change, but few teams use them yet.
* **Azure DevOps, Bitbucket Data Center, Gitea and Forgejo are not supported.**
* **Microsoft Teams, Mattermost and Discord are simpler than Slack.** Approvals are typed, files are not read, and they serve one organization per installation. Google Chat is not supported.
* **Single sign-on is OpenID Connect.** SAML is not supported: put an identity provider that speaks both in between.
* **No editor plugin and no code completion.** Majordome is not trying to be either. Many teams will use a personal agent for flow and Majordome for the work they hand over.

## Sources

Read in December 2026:

* OpenHands: [Enterprise vs open source](https://docs.openhands.dev/enterprise/enterprise-vs-oss), [Enterprise](https://docs.openhands.dev/enterprise), [agents it can run](https://docs.openhands.dev/openhands/usage/agent-canvas/acp-agents)
* Open-Inspect: [repository](https://github.com/ColeMurray/background-agents)
* Robin: [repository](https://github.com/langchain-ai/open-swe)
* Centaur: [repository](https://github.com/paradigmxyz/centaur), [site](https://centaur.run/)
* Cyrus: [repository](https://github.com/cyrusagents/cyrus)
* Coder: [repository](https://github.com/coder/coder), [Coder Agents](https://coder.com/docs/ai-coder/agents), [pricing](https://coder.com/pricing)
* Claude Code: [on the web](https://code.claude.com/docs/en/claude-code-on-the-web), [self-hosted environments](https://code.claude.com/docs/en/self-hosted-environments)
* Grok Build: [Cursor is now Grok Build](https://grok.com/news/cursor-is-now-grok-build), [self-hosted cloud agents](https://cursor.com/blog/self-hosted-cloud-agents), [self-hosted machines](https://cursor.com/blog/self-hosted-machines)

Read in October 2026:

* Claude Code and Slack: [eWeek](https://www.eweek.com/de/news/anthropic-claude-code-slack-integration/); license: [Morph](https://www.morphllm.com/open-source-claude-code)
* Codex: [Use Codex in Slack](https://developers.openai.com/codex/integrations/slack), [Codex is now generally available](https://openai.com/index/codex-now-generally-available)
* OpenCode: [Morph, license](https://www.morphllm.com/anomalyco-opencode-license), [Analytics Vidhya](https://www.analyticsvidhya.com/blog/2026/09/opencode-ai-explained/)
* GitHub Copilot: [Meet the new coding agent](https://github.blog/news-insights/product-news/github-copilot-meet-the-new-coding-agent/)
* Devin: [Fast.io, pricing](https://fast.io/resources/devin-ai-pricing.md) (third party)
