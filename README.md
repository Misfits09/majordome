<p align="center">
  <img src="doc/assets/banner.svg" alt="Majordome: your engineering butler. Open-source coding agents for your whole team, each in its own sandbox, on your infrastructure." width="100%">
</p>

<p align="center">
  <a href="https://github.com/Misfits09/majordome/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-green?style=flat-square" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/self--hosted-Docker%20%7C%20Kubernetes-c2410c?style=flat-square" alt="Self-hosted on Docker or Kubernetes">
  <a href="https://artifacthub.io/packages/helm/majordome/majordome"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fartifacthub.io%2Fbadge%2Frepository%2Fmajordome&style=flat-square" alt="Artifact Hub"></a>
</p>

<h3 align="center">Open-source coding agents for your whole team, each in its own sandbox, on your infrastructure.</h3>

<p align="center">
  <a href="https://majordome.mintlify.site/"><img src="https://img.shields.io/badge/Read_the_docs-c2410c?style=for-the-badge&logo=readthedocs&logoColor=white" alt="Read the docs"></a>
  <a href="doc/quickstart.md"><img src="https://img.shields.io/badge/Quickstart-5_minutes-1f2937?style=for-the-badge&logo=docker&logoColor=white" alt="Quickstart in five minutes"></a>
  <a href="doc/install/kubernetes.md"><img src="https://img.shields.io/badge/Kubernetes-Helm_chart-326ce5?style=for-the-badge&logo=helm&logoColor=white" alt="Kubernetes with the Helm chart"></a>
  <a href="doc/compare.md"><img src="https://img.shields.io/badge/How_it_compares-6b7280?style=for-the-badge" alt="How it compares"></a>
</p>

<p align="center">
  <img src="doc/assets/demo.gif" alt="A request typed in the cockpit, the agent working in its sandbox, the result and its diff" width="860">
</p>

Hand over a task from the **browser**, from **Slack** or from a **GitHub event**. An agent does the work in its own **sandbox** on **your** servers, asks when a decision is yours, and comes back with a diff or a pull request with **signed commits**. Run it on Majordome's own agent loop, or on the official **Claude Code** or **Codex** program.

One installation serves **many teams**, and several organizations that cannot see each other. There is one edition, under GPL-3.0: single sign-on, teams, roles, spend limits and the audit trail are in it.

## Do you need another AI coding tool?

If you are one developer, happy with an agent in your terminal, probably not: keep it. Majordome is for when agents stop being personal.

| When this happens | What Majordome gives you |
| :--- | :--- |
| Everyone runs agents on their own laptop, with their own credentials, and nobody sees what they did | One place for agents, sessions you can share, keys, spend limits and an audit trail |
| You want agents to work unattended, but not as you, on your machine | A disposable sandbox per conversation, which never holds your GitHub credentials |
| Each team wants its own agents, keys, tools and budget, and you do not want to run one installation per team | **Teams that own things**, inside **organizations isolated in the database** |
| Your code may not be handed to a vendor's cloud | Everything runs on your Docker host or Kubernetes cluster; with a self-hosted model, prompts stay there too |
| Work starts in a Slack thread, an issue or an alert, not in an editor | Bots that work in your threads, and **missions** that start on a schedule, a GitHub, GitLab, Bitbucket, Jira or Linear event, or a webhook |
| The team wants Claude Code or Codex, and someone has to build the platform around it | Both run as an agent's engine, with the same sandboxes, approvals, Slack threads and pull requests |
| The open-source tool you found keeps team features for its paid tier | No paid tier |

Still deciding? [Why it exists](doc/why-majordome.md), and [how it compares](doc/compare.md) with OpenHands, Open-Inspect, Open SWE, Centaur, Coder, Claude Code, Codex and others, including where they are the better choice.

## Get started

<table>
  <tr>
    <td width="33%" valign="top">
      <h3>1. Start it</h3>
      Docker and one model key (OpenRouter, Anthropic, OpenAI, Gemini or DeepSeek).
<pre lang="bash">curl -sSLO https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/docker-compose.yml
export OPENROUTER_API_KEY=sk-or-...
docker compose up -d</pre>
    </td>
    <td width="33%" valign="top">
      <h3>2. Sign in</h3>
      Open <b>http://localhost:3000</b> and use the developer login. You are the administrator of a fresh organization.
    </td>
    <td width="33%" valign="top">
      <h3>3. Ask for something</h3>
      <i>Clone acme/billing-api, find why <code>test_refund_rounding</code> fails and fix it. Run the tests when you are done.</i><br><br>
      Watch it work, answer its questions, review the diff.
    </td>
  </tr>
</table>

This stack uses throwaway secrets, for trying Majordome on your own machine. Step by step, with what to expect: **[Quickstart](doc/quickstart.md)**. For a team: **[Install your way](#install-your-way)**.

## What you can ask it

> *Fix this failing test and open a pull request.*<br>
> *Review this PR for bugs and missing tests, and reply on the threads you are sure about.*<br>
> *Upgrade the framework in these three services and tell me what broke.*<br>
> *Every Monday, check the repos for dependency advisories and post a summary in #platform.*

## How it works

### A sandbox for every conversation

A disposable machine built from an image you control, with your toolchains and your repositories prepared. The agent clones, tests, edits, starts the app and checks it in a browser. On Kubernetes each sandbox is a pod with its own volume: it starts on demand, sleeps when idle, and its storage is released after a delay you set.

The sandbox never holds your GitHub token. Code comes in through a read-only gateway, and commits leave through a signing step on the platform.

<p align="center"><img src="doc/assets/showcase/architecture.png" alt="Browser and Slack talk to the control plane, which runs one sandbox per conversation; code comes in through a read-only gateway and leaves as signed commits" width="820"></p>

### It asks instead of guessing

When a choice is yours, the agent shows a card with its options and a recommendation, and waits, for hours if need be. Answer in the browser, in Slack, or on your phone.

<p align="center"><img src="doc/assets/showcase/question.png" alt="A question card: the build is blocked, three options, one recommended" width="820"></p>

### It works in your Slack threads

Mention a bot in a thread and it answers there, with its questions and approvals as buttons. Everyone in the thread sees the work, and the same conversation opens in the browser with each person's name on their messages. [Slack](doc/use/slack.md)

<p align="center"><img src="doc/assets/showcase/slack-thread.png" alt="A Slack thread opened in the cockpit: two people ask, the agent finds the bug and opens a pull request" width="820"></p>

### Many teams, one installation

Most self-hosted agent tools are built for one group of people who share everything. Majordome has two levels below the installation:

- **Organizations** are separate tenants: their own members, sign-in rules, models, keys, sandboxes, Slack bots, policies and audit log. PostgreSQL itself keeps them apart with row-level security, so a bug in a query does not show one organization another's data. A person can belong to several and switch between them.
- **Teams** own things inside an organization: agents, skills, MCP servers, knowledge bases, provider keys, sandbox types and spend limits. Their own administrators run them, without being administrators of everything else.

So a platform group can run one Majordome for the whole company, or for several clients, and hand each team its own corner of it. [Teams](doc/administer/organization.md#teams) · [How isolation works](doc/administer/security.md)

### It stays with its pull request

The session that opened a pull request follows it. A failed check, a review or a teammate's comment wakes the agent, which reads the job log or the thread, pushes a fix and replies. Automatic wake-ups are capped, so a flapping CI cannot keep it busy. It works on GitHub, GitLab and Bitbucket. [Following a pull request](doc/administer/github.md#sessions-that-follow-a-pull-request)

### It starts work on its own

A **mission** runs an agent on a schedule, on an event or on a signed webhook, and delivers the result as a pull request, a review, a comment, a Slack message or a JSON payload. Presets cover pull request review, CI fixes, labelled issues, dependency audits, digests and alert triage. [Missions](doc/use/automation.md)

### Agents shaped to your team

Start from the built-in engineer, backend developer, reviewer, architect or security auditor, or make your own: instructions, model, tools, skills, knowledge, sandbox and limits. Choose what runs it: Majordome's loop, [Claude Code or Codex](doc/use/external-harnesses.md). Keep skills in a Git repository and Majordome [follows it](doc/use/skill-sources.md); an edit made in the cockpit goes back as a pull request.

<p align="center"><img src="doc/assets/showcase/agent-editor.png" alt="The agent editor: identity, model and credentials, tools, sandbox, access and limits" width="820"></p>

## One edition, all of it open

Self-hosted tools often keep sign-in, roles or audit logs for a commercial version. Majordome has no commercial version: no paid tier, no license key, no feature that is switched off until you call someone. What is in this repository is what there is, and it is meant to stay that way.

The license backs this up. Majordome is GPL-3.0, so a modified version that is distributed must stay open. Contributions come in under the same license, with no agreement that would let anyone, the maintainers included, move contributors' code into a closed edition.

You pay for your servers and your model provider. Nothing goes to us.

## Know before you start

- **It is young.** Majordome is at 0.x: releases are frequent and things still change. Read the [changelog](CHANGELOG.md) before you upgrade.
- **You operate it.** It needs PostgreSQL, a container host and someone to look after them. There is no hosted version.
- **Docker Compose suits one trusted team.** It needs the host's Docker socket, which amounts to root on that machine. Use Kubernetes for many users or anything exposed to the internet.
- **GitHub and Slack are the deepest integrations.** [GitLab and Bitbucket Cloud](doc/administer/forges.md) cover pull requests, reviews, CI and missions, but commits are not signed by the forge. From [Microsoft Teams, Mattermost and Discord](doc/use/teams-and-mattermost.md) people work as themselves once they link their account, with typed approvals instead of buttons, for one organization per installation. GitLab, Bitbucket, Teams, Mattermost and Discord are tested against simulated services; tell us how they do on yours. Azure DevOps and Bitbucket Data Center are not supported.

## Install your way

- 💻 **Try it on your laptop**: the [Quickstart](doc/quickstart.md), with Docker, in about five minutes.
- 🖥️ **Run it for a team on one server**: [Docker Compose for production](doc/install/docker-compose.md).
- ☸️ **Run it for many people, with autoscaling**: [Kubernetes with Helm](doc/install/kubernetes.md) ([chart reference](doc/operate/helm-chart.md), or [try it locally with Kind](doc/install/local-kubernetes.md)).
- 🛰️ **Self-hosted model, or no internet**: [air-gapped installs](doc/install/air-gapped.md).
- 🧑‍💻 **Hack on it**: [run from source](doc/install/from-source.md).

Every setting, environment variable and Helm value is in the [configuration reference](doc/install/configuration.md).

## The details

<details>
<summary><b>The sandbox</b>: customized, powerful, ephemeral, autoscalable, contained</summary>

- **Customized.** An image with your languages and CLIs, encrypted secrets and variables, and every repository prepared right after it is cloned (`.majordome/setup.sh`, a dev container, or setups you define). [Build your agents' sandbox](doc/administer/custom-sandboxes.md).
- **Powerful.** CPU, memory and disk per sandbox type, which each agent picks; node pools and placement profiles; gVisor or Kata for a stronger boundary; a real shell, live previews of the apps it starts, and a browser to check them.
- **Ephemeral.** It starts with the first command that needs it, sleeps when idle, and releases its volume after a delay you set. Sessions, traces, attachments, memories and audit events each have their own [retention](doc/administer/organization.md#security--data).
- **Autoscalable.** On Kubernetes a sandbox is a pod with its own volume, so capacity follows your cluster autoscaler, which is told never to evict one that is mid-command. The control plane scales too.
- **Contained.** No GitHub credentials, non-root, and only the network you allow.

</details>

<details>
<summary><b>The toolset</b>: code, shell, git, GitHub, Slack, the web, delegation</summary>

- **Code**: read, search, edit and patch files; builds, tests, lint and type checks; a package manager.
- **Shell and processes**: a real shell, background servers with their logs, a live **Preview** of a running app, an interactive terminal.
- **Git**: branches, commits with co-author trailers (amend included), diffs, checkpoints and rewind, several repositories in one workspace.
- **GitHub**: pull requests, review threads and replies, CI runs and failed-job logs, issues, releases, code search, and a watch that wakes the agent when CI finishes or a review lands.
- **GitLab** (gitlab.com or your own) and **Bitbucket Cloud**: the same for pull and merge requests, discussions, reviews and CI logs, plus issues on GitLab.
- **Slack**: read threads, channels and user groups, find people, post and react under your policy, from any session.
- **The web**: fetch and search; a browser that opens the page the agent built and reports console errors and failed requests.
- **Working like an engineer**: a task checklist, durable waits for CI or a review, long-term memory, knowledge-base search, plan mode, questions as cards.
- **Delegation**: parallel subagents, each in its own git worktree.
- **Your own agents**: Claude Code, Cursor or any MCP client can [use the same sandboxes](doc/use/sandbox-mcp.md).
- **Extensions**: skills (written in the cockpit, uploaded, or followed from a Git repository), knowledge bases, **MCP servers** (remote, or command-line servers on a locked-down runner), your own agents.

</details>

<details>
<summary><b>For a team</b>: sign-in, roles, spend, supervision, any model</summary>

- **Sign-in and people**: your identity provider, roles and capabilities, invitations, who may use each agent, shared sessions.
- **Tenants**: several organizations in one installation, isolated by the database; in each, teams that own their agents, skills, MCP servers, knowledge, keys, sandboxes and budgets, run by their own administrators.
- **Supervision**: from read-only *Plan* to *Ask* (approve every edit and command) to *Auto*, with checkpoints to rewind. Approvals wait as long as you need.
- **Models and spend**: several keys per provider, members can bring theirs, an agent can be bound to its own; routing by task, fallbacks, and spend limits per organization, person, agent or Slack workspace.
- **Long work**: a turn can run for hours, waits for CI and reviews without burning tokens, and resumes after a restart.
- **Chat platforms**: several Slack bots, each mapped to an agent with its own slash command, working in the open or privately. [Microsoft Teams, Mattermost and Discord](doc/use/teams-and-mattermost.md) too, with linked accounts. [Slack](doc/use/slack.md) · [Connect Slack](doc/administer/slack.md).
- **GitHub**: an organization GitHub App for the platform's own work, each member's linked account to act as them, and commits signed by GitHub (Verified) or by the member's own key, which never enters the sandbox. [GitHub](doc/administer/github.md).

</details>

## Documentation

Organised by what you are doing, on **[the documentation site](https://majordome.mintlify.site/)**:

<p align="center">
  <a href="doc/install/index.md"><img src="https://img.shields.io/badge/Install-c2410c?style=for-the-badge" alt="Install"></a>
  <a href="doc/use/index.md"><img src="https://img.shields.io/badge/Use-c2410c?style=for-the-badge" alt="Use"></a>
  <a href="doc/administer/index.md"><img src="https://img.shields.io/badge/Administer-c2410c?style=for-the-badge" alt="Administer"></a>
  <a href="doc/operate/index.md"><img src="https://img.shields.io/badge/Operate-c2410c?style=for-the-badge" alt="Operate"></a>
  <a href="doc/api/index.md"><img src="https://img.shields.io/badge/API-c2410c?style=for-the-badge" alt="API"></a>
</p>

## Contributing and security

Contributions are welcome, and so are reports of what did not work for you: [open an issue](https://github.com/Misfits09/majordome/issues). To change the code, start with [CONTRIBUTING.md](CONTRIBUTING.md); the working rules are in [AGENTS.md](AGENTS.md). Report security issues privately to `contact@nathp.fr`, not in a public issue.

## License

Majordome is free software under the **[GNU General Public License v3.0](LICENSE)**. Modified versions you distribute must stay open under the same license, with attribution to this project.
