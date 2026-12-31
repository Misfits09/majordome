---
title: Operate
description: "Run Majordome in production: deploy, upgrade, monitor, back up, recover."
---

Majordome ships as container images and a Helm chart. For one team on one server, Docker Compose is enough; for more, use Kubernetes. `deploy/docker-compose.yml` is the trial: its passwords are public, so never put it on a server.

| Environment | Packaging | Storage |
| :--- | :--- | :--- |
| One server | [Docker Compose](/install/docker-compose) `deploy/docker-compose.prod.yml` | Docker volumes |
| Kubernetes 1.28+ | [Helm chart](/operate/helm-chart) `oci://ghcr.io/misfits09/charts/majordome` | Cloud CSI classes (`gp3`, `managed-csi`, `pd-balanced`) |

## Runbooks

| Runbook | Covers |
| :--- | :--- |
| [Helm chart](/operate/helm-chart) | Production values, secrets, probes, autoscaling, public URL |
| [Production hardening](/operate/hardening) | Managed PostgreSQL, migrations, replicas, draining, metrics, alerts and dashboard |
| [Disaster recovery](/operate/disaster-recovery) | Backup and restore, the drill, going back a release, failure playbooks |
| [Cloud storage](/operate/cloud-storage) | Storage classes for sandbox volumes on AWS, Azure, GCP |
| [Troubleshooting](/operate/troubleshooting) | Common deployment and runtime failures |
| [Security](/administer/security) | Tenant isolation, sandbox hardening, secret rotation |

## Artifacts

Each release publishes the backend and frontend images (multi-arch), the sandbox images (the development image and its browser variant), the Helm chart and a software bill of materials. Pin versions in production; `:latest` and `:dev` move. The backend image carries its release number in `MAJORDOME_VERSION`, which the settings console shows; a `:dev` image reports the date and time (UTC) it was built, such as `dev-21102026-1036`, and a run from source reports `dev`.

## Day-two checklist

* `/v1/ready` (readiness, checks the database) and `/v1/health` (liveness) back your probes; `/metrics` is the Prometheus endpoint, with an alert set and a Grafana dashboard in this folder.
* Migrations run as an init step with a database lock, so several replicas can start together. The release before runs on the new schema when the new one only added to it: see [Rolling back](/operate/disaster-recovery#7-rolling-back-a-release).
* Back up PostgreSQL (sessions, traces, settings, audit) and the uploaded files; on Compose, the install command does the first with `backup`. Sandbox volumes hold working copies that can be recreated; back them up only if sessions hold unpushed work you cannot lose.
* Watch spend and rate limits (Token Usage page, `/metrics`), certificate and token expiry for GitHub and Slack, and the number of running sandboxes.
