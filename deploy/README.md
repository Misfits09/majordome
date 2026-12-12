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

`scripts/ci/smoke_quickstart.sh` checks the trial stack end to end. Guides: [trial](../doc/quickstart.md), [server](../doc/install/docker-compose.md).

---

## 2. Cloud Kubernetes Deployment (Helm)

Install the chart directly into your Kubernetes cluster:

```bash
# Lint the chart
helm lint deploy/helm/platform

# Dry-run template rendering
helm template test-release deploy/helm/platform

# Install onto cluster
helm install majordome deploy/helm/platform \
  --namespace majordome \
  --create-namespace \
  --set sandbox.storageClass="gp3"
```
