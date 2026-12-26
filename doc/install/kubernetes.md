---
title: Kubernetes with Helm
description: "Run Majordome for many people, with a pod per session."
---

Each conversation's sandbox is a pod with its own volume, in a namespace of its own. It starts on demand, sleeps when idle, and your cluster's autoscaler follows.

To try this on your laptop first, see [Local Kubernetes with Kind](/install/local-kubernetes).

## Before you start

* A Kubernetes cluster with a default storage class, `kubectl` and Helm 3.
* An **ingress controller** and a host name that points to it. The examples use ingress-nginx, with cert-manager for certificates.
* A network plugin that enforces network policies, so sandboxes stay contained.
* A model key, from any supported provider.

## 1. Write your values

Make three secrets (`openssl rand -hex 32` each), then save this as `values.yaml`:

```yaml
global:
  domain: agents.example.com

auth:
  sessionSecret: "<first secret>"
  initialAdminEmail: you@example.com
  local:
    enabled: true                         # password sign-in; add your identity provider later
    initialAdminPassword: "<a password for your first sign-in>"

backend:
  encryption:
    masterKey: "<second secret>"          # keep a copy: stored keys cannot be read without it

models:
  openrouter:                             # or anthropic, openai, gemini, deepseek
    apiKey: "sk-or-..."

postgresql:
  password: "<third secret>"

ingress:
  className: nginx
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt
  tls:
    - hosts: [agents.example.com]
      secretName: majordome-tls
```

This runs one backend pod, with a volume for uploaded files. To run several, or to autoscale, keep the files in an S3 bucket instead: see [Uploaded files](/operate/helm-chart#uploaded-files).

For production, keep secrets out of this file and use a managed PostgreSQL: the [Helm chart reference](/operate/helm-chart) shows how to point each value at an existing Kubernetes Secret.

## 2. Install

```bash
helm install majordome oci://ghcr.io/misfits09/charts/majordome \
  --namespace majordome --create-namespace \
  --values values.yaml
```

Wait until everything is ready. The first start also creates the database schema:

```bash
kubectl --namespace majordome wait --for=condition=Available deployment --all --timeout=10m
```

## 3. Sign in and check a sandbox

Open `https://agents.example.com`, sign in with the e-mail and password above, and ask:

```text
Clone pallets/click, run its tests, and explain how the project is organized.
```

A pod and a volume appear for the session:

```bash
kubectl --namespace agent-sandboxes get pods,pvc
```

## Storage class

Sandboxes use the cluster's default storage class. To choose one, set `sandbox.storageClass`:

| Cluster | Value |
| :--- | :--- |
| Amazon EKS | `gp3` |
| Azure AKS | `managed-csi` |
| Google GKE | `pd-balanced` |
| Kind | `standard` |

More in [Cloud storage classes](/operate/cloud-storage).

## Autoscaling

Majordome tells Cluster Autoscaler and Karpenter not to evict a sandbox while it runs a command or a background process. An idle sandbox can be moved: its workspace is on its volume. When no node has room, the first command waits for a new one.

## What the chart installs

* The API, the web app, the [MCP](/use/extend#mcp-servers) runner, and a PostgreSQL you can replace with your own.
* The `agent-sandboxes` namespace, with a role that lets the API manage pods and volumes there.
* A resource quota, and network policies that keep sandboxes away from the cloud's instance metadata.

## Next

* [Helm chart reference](/operate/helm-chart): every section of the values.
* [Production hardening](/operate/hardening) and [disaster recovery](/operate/disaster-recovery).
* [Sign-in with your identity provider](/administer/sso), [GitHub](/administer/github) and [Slack](/administer/slack).
