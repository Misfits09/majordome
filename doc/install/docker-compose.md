---
title: Docker Compose for production
description: Run Majordome for one team, on one server, with HTTPS.
---

One server, one command, HTTPS included. For many people, or anything open to the internet at large, prefer [Kubernetes](/install/kubernetes).

> **Security.** Sandboxes are created through the host's Docker socket, which is equivalent to root on the server for whoever controls the API. Use this for a single trusted team, on a machine that does nothing else.

## Before you start

* A Linux server with **Docker** and Compose 2.24 or later. 4 CPUs and 8 GB of memory are a reasonable start; each active conversation adds a container.
* A **host name** that points to the server, such as `agents.example.com`.
* Ports **80 and 443** open. The certificate is obtained and renewed for you.
* Port **7071** closed to the outside. Only sandboxes use it, to clone code.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- server
```

It asks for the host name, your e-mail and a model key, generates every secret, starts the stack, and prints the first administrator's password. Change it once signed in.

> **Back up `majordome/.env`.** Without its `ENCRYPTION_MASTER_KEY`, the provider keys and tokens stored in the database cannot be read again.

<Accordion title="Install by hand instead">
  ```bash
  mkdir majordome && cd majordome
  curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/docker-compose.prod.yml -o docker-compose.yml
  curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/.env.example -o .env
  chmod 600 .env
  ```

  Fill in the required values of `.env` (`openssl rand -hex 32` makes a secret), then:

  ```bash
  docker compose up -d --wait
  ```

  The stack refuses to start while a required secret is missing.

  The file sends the containers' logs to Docker's `json-file` driver, at most 100 MB each. If your
  Docker uses another one (`docker info --format '{{.LoggingDriver}}'`), delete the
  `logging: *logging` lines; the install command does it for you.
</Accordion>

## Settings

Write any variable of the [configuration reference](/install/configuration) in `majordome/.env` and run `docker compose up -d` there. Do not edit `docker-compose.yml`: an update replaces it. Put changes of your own in a `docker-compose.override.yml` beside it, which Compose reads as well and updates leave alone. For example, a container of yours that uses the database joins its network:

```yaml
services:
  reports:
    image: example/reports
    networks: [database]
```

## Behind your own reverse proxy

Set these in `.env`, and send your proxy's traffic, WebSockets included, to `HTTP_PORT`:

```bash
MAJORDOME_DOMAIN=agents.example.com
MAJORDOME_SITE_ADDRESS=:80
HTTP_PORT=8080
HTTPS_PORT=8443
```

Your proxy then holds the certificate, and Majordome serves plain HTTP behind it.

## Update

Run the install command again in the same place: it fetches the latest release and keeps your settings and data. It first saves the database in `majordome/backups` and stops there if it cannot (`MAJORDOME_SKIP_BACKUP=true` updates without). The schema is migrated on start. Read the [changelog](https://github.com/Misfits09/majordome/blob/master/CHANGELOG.md) before.

To stay on one release, set `MAJORDOME_VERSION` in `.env`: the command then fetches that release's file.

## Back up and restore

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- backup
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- restore backups/<file>.dump
```

See [Disaster recovery](/operate/disaster-recovery) for what a backup must hold, and for going back a release.

## What runs

| Service | What it does | Reachable from |
| :--- | :--- | :--- |
| `gateway` | Caddy: HTTPS, and the routing to the two below | Everyone, on 80 and 443; sandboxes, on 7071 |
| `frontend` | The web app | The gateway |
| `backend` | The API and the agents. It starts the sandboxes as containers beside it | The gateway |
| `mcp-runner` | Command-line (stdio) [MCP servers](/use/extend#mcp-servers), away from the API's secrets | The API |
| `postgres` | The database. The API connects as an unprivileged role, so row-level security applies to it | The API, on a network of their own |

`sandbox-image` also appears in the list: it downloads the image sandboxes start from, then exits.

Data lives in the Docker volumes `postgres_data`, `caddy_data` (certificates), `attachments_data` (uploaded files) and `mcp_runner_data`.

The API runs as an unprivileged user (10001). Its container starts as root only to take over the files earlier releases wrote as root, and to read the group of the Docker socket, which it keeps. If your setup needs the API to stay root (a kubeconfig or secret files you mount that only root can read), set `MAJORDOME_RUN_AS_ROOT=true` in `.env`.

## Several installations on one host

Sandboxes, their workspaces and their egress proxies carry the name of the installation that made them (`majordome.installation`, see [`MAJORDOME_INSTALLATION_ID`](/install/configuration)), and an installation only pauses and cleans up its own. What an earlier version made has no name: it is taken up when its session exists in this installation's database, and otherwise left alone, because it may be another installation's. To look for such leftovers and remove one you know to be unused (a workspace holds a session's files):

```bash
docker ps -a --filter label=majordome.managed=true --format '{{.Names}} {{.Label "majordome.session.id"}} {{.Label "majordome.installation"}}'
docker volume ls --filter label=majordome.managed=true
docker rm -f sandbox_ctr_<session> sandbox_net_<session> && docker volume rm sandbox_vol_<session>
```

## Next

* [Sign-in with your identity provider](/administer/sso)
* [Connect GitHub](/administer/github) and [Slack](/administer/slack)
* [Every environment variable](/install/configuration)
* [Backups, monitoring and troubleshooting](/operate/index)
