---
title: Quickstart
description: From nothing to your first finished task in about five minutes.
---

You will start Majordome on your own machine, give it a model, and ask it to do real work. It takes about five minutes, most of it waiting for images to download.

![Majordome working on a request](assets/demo.gif)

## Before you start

* **Docker**, running, with Compose 2.24 or later (Docker Desktop on macOS or Windows, Docker Engine on Linux). Each conversation's sandbox is a container on this Docker host.
* **A model key** from OpenRouter, Anthropic, OpenAI, Gemini or DeepSeek. OpenRouter is the easiest way to try several models with one key.
* About 3 GB to download, and a few gigabytes of free memory.

## 1. Start it

<Tabs>
  <Tab title="One command">
    ```bash
    curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh
    ```

    It checks Docker, asks for your model key, writes a `majordome` folder with the Compose file and your settings, and returns when everything is ready. On Windows, run it in WSL. Run it again later to update.
  </Tab>
  <Tab title="Compose file only">
    ```bash
    curl -fsSLO https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/docker-compose.yml
    export OPENROUTER_API_KEY=sk-or-...     # or ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY, DEEPSEEK_API_KEY
    docker compose up -d --wait
    ```

    This one file is all you need.
  </Tab>
</Tabs>

> **This is a trial.** Its passwords are public and anyone who opens the page signs in as an administrator, so it listens on your machine only. For a server, see [Docker Compose for production](/install/docker-compose) or [Kubernetes](/install/kubernetes).

## 2. Sign in

Open **http://localhost:7070** and press **Sign in**. You are the administrator of a fresh organization.

## 3. Ask for something

On the empty conversation, choose **Try it on a public repository**, or type:

```text
Clone pallets/click, run its tests, and explain how the project is organized.
```

Press **Enter**. The agent starts in a blank sandbox, clones what it needs, and shows each step as it goes: its reasoning, each command with its output, each edit as a diff. Open the right-hand panel for the **Changes**, the **Files** and the **Processes** it started.

> **Go, Rust or Java?** Choose the **Polyglot** sandbox under the composer before your first message. The default one has Python and Node.

> **Your own repositories.** To work on private repositories, link your GitHub account in **Settings → Git identity**, or have an administrator connect a GitHub App ([GitHub](/administer/github)).

## 4. Stay in control

Under the composer, **Permission mode** sets how closely the agent is supervised:

| Mode | What waits for you |
| :--- | :--- |
| **Read-only** | Everything: the agent only investigates and proposes a plan. |
| **Ask first** | Every edit, command and publish (commit, branch, pull request). |
| **Auto-edit** | Commands and publishing. Edits run freely. |
| **Auto** | Only irreversible actions: merging a pull request, deleting on GitHub, a hard revert. |

Reading files, searching and cloning never need approval. Questions and approvals arrive as cards and wait as long as you need. **Stop** ends a turn; typing a new instruction steers it.

## 5. What to do next

| I want to | Go to |
| :--- | :--- |
| **Use my own repositories**: clone, push branches, open pull requests | [GitHub](/administer/github) |
| **Bring it to Slack**: mention the bot in a thread and watch it work | [Connect Slack](/administer/slack) and [Slack](/use/slack) |
| **Add my team**: invitations, sign-in with the identity provider, roles, spend limits | [SSO](/administer/sso) and [Organization settings](/administer/organization) |
| **Run it for real**: one server, or many people | [Install](/install/index) |
| **Understand what I can do with it** | [Your first session](/use/index) and [How sessions work](/use/sessions) |

## If something does not work

| Symptom | Check |
| :--- | :--- |
| It does not start | `docker compose logs backend`, in the `majordome` folder, says why. |
| Port 7070 or 7071 is taken | Set `MAJORDOME_PORT` or `MAJORDOME_GIT_PORT` in `.env` (any free port but 3000) and run `docker compose up -d --wait`. |
| The agent answers with a model error | The key is missing or refused. Set it in `.env` and run `docker compose up -d --wait`, or add it in **Settings → Models & keys**. |
| The agent cannot start its sandbox | Check that Docker is running and, on Linux, that `/var/run/docker.sock` exists. |

More in [Troubleshooting](/operate/troubleshooting).

## Stop it

In the `majordome` folder:

```bash
docker compose down        # keep your conversations
```

```bash
docker compose down -v     # and delete them
```
