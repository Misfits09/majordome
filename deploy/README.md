# Majordome Deployment & Packaging

This directory contains the production and local deployment assets for the **Majordome** platform.

## Directory Structure

```text
deploy/
├── install.sh                    # One-command install: a trial, or "server" for a team
├── docker-compose.yml            # Trial stack (public passwords, one-click sign-in, this machine only)
├── docker-compose.prod.yml       # One server for a team (required secrets, HTTPS)
├── .env.example                  # The server stack's settings
├── docker-compose.dev.yml        # PostgreSQL for development
├── docker/                       # Images: backend, frontend, MCP runner, sandboxes
└── helm/platform/                # Helm chart
```

Both Compose files stand alone: the gateway's and the database's configuration are inside them.

---

## 1. Docker Compose

Try it on your machine, then open http://localhost:7070:

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh
```

Run it for a team, on a server:

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- server
```

From a checkout, build the images instead of downloading them:

```bash
docker compose -f deploy/docker-compose.yml up -d --build --wait
```

`scripts/ci/smoke_quickstart.sh` checks the trial stack end to end. Guides: [trial](https://majordome.mintlify.site/quickstart), [server](https://majordome.mintlify.site/install/docker-compose).

---

## 2. Kubernetes (Helm)

The chart is published as an OCI package. It needs a few secrets of your own: the [Kubernetes guide](https://majordome.mintlify.site/install/kubernetes) has a values file to start from. Then:

```bash
helm install majordome oci://ghcr.io/misfits09/charts/majordome --namespace majordome --create-namespace --values values.yaml
```

To check a change to the chart itself, from a checkout:

```bash
helm lint deploy/helm/platform --set auth.sessionSecret=x --set backend.encryption.masterKey=y
```
