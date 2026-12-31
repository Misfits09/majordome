# Majordome Platform Helm Chart

[![Artifact Hub](https://img.shields.io/endpoint?url=https%3A%2F%2Fartifacthub.io%2Fbadge%2Frepository%2Fmajordome&style=flat-square)](https://artifacthub.io/packages/helm/majordome/majordome)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-green?style=flat-square)](https://github.com/Misfits09/majordome/blob/master/LICENSE)

The Helm chart for **Majordome**: open-source coding agents for your whole team, each in its own sandbox, on your infrastructure.

It installs the control plane and the web app, and gives the control plane what it needs to run each conversation's sandbox as a pod with its own volume, in a separate namespace.

## Prerequisites

- Kubernetes 1.28+
- Helm 3.12+
- Dynamic Persistent Volume Provisioner supporting one of:
  - AWS EKS: `gp3`
  - Azure AKS: `managed-csi`
  - GCP GKE: `pd-balanced`
  - Local / Kind: `standard` or `local-path`

## Install

The chart needs three secrets of your own (`openssl rand -hex 32` makes one). Save as `values.yaml`:

```yaml
global:
  domain: agents.example.com
auth:
  sessionSecret: "<first secret>"
  initialAdminEmail: you@example.com
  local:
    enabled: true                  # password sign-in; add your identity provider later
    initialAdminPassword: "<a password for your first sign-in>"
backend:
  encryption:
    masterKey: "<second secret>"   # keep a copy: stored keys cannot be read without it
models:
  openrouter:                      # or anthropic, openai, gemini, deepseek
    apiKey: "sk-or-..."
postgresql:
  password: "<third secret>"
```

```bash
helm install majordome oci://ghcr.io/misfits09/charts/majordome \
  --namespace majordome --create-namespace \
  --values values.yaml
```

HTTPS, storage classes and what to expect: the [Kubernetes guide](https://majordome.mintlify.site/install/kubernetes). Every value: the [chart reference](https://majordome.mintlify.site/operate/helm-chart), or

```bash
helm show values oci://ghcr.io/misfits09/charts/majordome
```

To upgrade, read the [changelog](https://github.com/Misfits09/majordome/blob/master/CHANGELOG.md), then:

```bash
helm upgrade majordome oci://ghcr.io/misfits09/charts/majordome --namespace majordome --values values.yaml
```

## Key Architectural Notes

1. **Slack Socket Mode:** No public ingress or webhook URL is required for Slack. The backend connects outbound to Slack using WebSocket Socket Mode.
2. **Dedicated Sandbox Namespace:** Agent execution sandboxes are completely isolated in the `agent-sandboxes` namespace with ResourceQuotas and NetworkPolicies (preventing cloud metadata access).
3. **Unprivileged pods:** every pod meets the Kubernetes `restricted` Pod Security Standard. `helm uninstall` keeps the sandbox namespace and its workspace volumes.
4. **Storage Configuration:** Sandboxes use persistent volume claims backed by `sandbox.storageClass`.
