<p align="center">
  <img src="doc/assets/banner.svg" alt="Majordome: your engineering butler. Open-source coding agents for your whole team, each in its own sandbox, on your infrastructure." width="100%">
</p>

<p align="center">
  <a href="https://majordome.mintlify.site/"><b>Documentation</b></a> ·
  <a href="https://majordome.mintlify.site/quickstart"><b>Quickstart</b></a> ·
  <a href="https://majordome.mintlify.site/why-majordome"><b>Why Majordome</b></a> ·
  <a href="https://majordome.mintlify.site/compare"><b>How it compares</b></a> ·
  <a href="CHANGELOG.md"><b>Changelog</b></a>
</p>

Give a coding task from the **browser**, your **team chat** or a **GitHub event**. An agent does it in its own **sandbox**, on **your** servers, and opens a pull request. When a reviewer comments or a check fails, it picks the work back up.

<p align="center">
  <img src="doc/assets/demo.gif" alt="A request typed in the browser; the agent fixes the bug in its sandbox and opens a pull request; a reviewer comments, and the agent pushes a change and replies" width="860">
</p>

## Try it

You need Docker and a model key (OpenRouter, Anthropic, OpenAI, Gemini or DeepSeek).

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh
```

Open **http://localhost:7070**, sign in with one click, and ask:

> *Clone pallets/click, run its tests, and explain how the project is organized.*

It writes one folder, `./majordome`, and is reachable only from your machine. Prefer to read before you run? It is [one script](deploy/install.sh) around [one Compose file](deploy/docker-compose.yml). The [Quickstart](https://majordome.mintlify.site/quickstart) goes step by step.

## Why you would want it

An agent on your laptop is enough for one person. Majordome is for when a **team** relies on agents.

- **A sandbox per conversation**, with your tools installed. It never holds your Git credentials, and goes away when idle. [Sandboxes](https://majordome.mintlify.site/administer/custom-sandboxes)
- **The agent you prefer**: Majordome's own loop with any model, or the official Claude Code or Codex. [Runtimes](https://majordome.mintlify.site/use/external-harnesses)
- **Pull requests that get finished**: signed commits, and an agent that answers reviews and failed checks. [GitHub](https://majordome.mintlify.site/administer/github)
- **Where you already work**: Slack threads, and [missions](https://majordome.mintlify.site/use/automation) that start on a schedule, an event or a webhook. [Slack](https://majordome.mintlify.site/use/slack)
- **Many teams, one installation**: each team owns its agents, keys and budget; organizations are isolated in the database. [Teams](https://majordome.mintlify.site/administer/organization#teams)
- **One edition, all of it open**: single sign-on, roles, spend limits and the audit trail are included. No paid tier, no license key.

<p align="center"><img src="doc/assets/showcase/architecture.png" alt="Browser, chat and missions reach the control plane, which runs one sandbox per conversation and publishes signed commits to GitHub, GitLab or Bitbucket" width="820"></p>

## Good to know

- **It is young** (0.x) and changes often. You operate it: there is no hosted version.
- **Docker Compose suits one trusted team**, because it needs the host's Docker socket, which amounts to root on that machine. Use Kubernetes for many users or anything on the internet.
- **GitHub and Slack are the deepest integrations.** GitLab, Bitbucket, Teams, Mattermost and Discord are newer, and tested against simulated services only. [What each supports](https://majordome.mintlify.site/compare)

Happy alone with an agent in your terminal? Keep it: you do not need this.

## Run it for your team

| | |
| :--- | :--- |
| **One server**, with HTTPS | `curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh \| sh -s -- server`<br>[Docker Compose guide](https://majordome.mintlify.site/install/docker-compose) |
| **Kubernetes**, with autoscaling | [Helm chart guide](https://majordome.mintlify.site/install/kubernetes) |
| **Self-hosted model, or no internet** | [Air-gapped guide](https://majordome.mintlify.site/install/air-gapped) |
| **From source** | [Development guide](https://majordome.mintlify.site/install/from-source) |

## Contributing

Issues and pull requests are welcome, and so are reports of what did not work for you: start with [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems privately to `contact@nathp.fr`.

Majordome is free software under the [GPL-3.0](LICENSE).
