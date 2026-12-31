{{/*
Expand the name of the chart.
*/}}
{{- define "majordome.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "majordome.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "majordome.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "majordome.labels" -}}
helm.sh/chart: {{ include "majordome.chart" . }}
app.kubernetes.io/name: {{ include "majordome.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Backend selector labels
*/}}
{{- define "majordome.backendSelectorLabels" -}}
app.kubernetes.io/name: {{ include "majordome.name" . }}-backend
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Frontend selector labels
*/}}
{{- define "majordome.frontendSelectorLabels" -}}
app.kubernetes.io/name: {{ include "majordome.name" . }}-frontend
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Service Account Name
*/}}
{{- define "majordome.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (printf "%s-backend" (include "majordome.fullname" .)) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Non-empty when the identity providers of auth are offered: auth.enabled, or, when it says nothing,
a provider that is named.
*/}}
{{- define "majordome.authEnabled" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $enabled := toString (get $auth "enabled") -}}
{{- if eq $enabled "true" -}}true
{{- else if ne $enabled "false" -}}
{{- if or ($auth.oidc).issuer ($auth.google).clientId ($auth.github).clientId -}}true{{- end -}}
{{- end -}}
{{- end }}

{{/*
DATABASE_URL / ADMIN_DATABASE_URL from the operator-managed secret (empty when the chart creates it).
*/}}
{{- define "majordome.databaseEnv" -}}
{{- if .Values.backend.database.existingSecret }}
- name: DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.backend.database.existingSecret }}
      key: {{ .Values.backend.database.existingSecretKey | default "DATABASE_URL" }}
- name: ADMIN_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.backend.database.existingSecret }}
      key: {{ .Values.backend.database.existingSecretAdminKey | default .Values.backend.database.existingSecretKey | default "DATABASE_URL" }}
{{- end }}
{{- if and (include "majordome.ownsDatabaseUrls" .) .Values.postgresql.existingSecret }}
- name: PGPASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.postgresql.existingSecret }}
      key: {{ .Values.postgresql.existingSecretPasswordKey | default "POSTGRES_PASSWORD" }}
{{- end }}
{{- end }}

{{/*
MCP runner selector labels
*/}}
{{- define "majordome.mcpRunnerSelectorLabels" -}}
app.kubernetes.io/name: {{ include "majordome.name" . }}-mcp-runner
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
The Secret that holds the token the backend presents to the MCP runner.
*/}}
{{- define "majordome.mcpRunnerSecretName" -}}
{{- .Values.mcpRunner.existingSecret | default (printf "%s-mcp-runner" (include "majordome.fullname" .)) -}}
{{- end }}

{{/*
The runner token: the configured one, else the one already in the cluster (so an upgrade does not
rotate it and restart both pods), else a new random one.
*/}}
{{- define "majordome.mcpRunnerToken" -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "majordome.mcpRunnerSecretName" .) -}}
{{- if .Values.mcpRunner.token -}}
{{- .Values.mcpRunner.token -}}
{{- else if and $existing $existing.data (index $existing.data "MCP_RUNNER_TOKEN") -}}
{{- index $existing.data "MCP_RUNNER_TOKEN" | b64dec -}}
{{- else -}}
{{- randAlphaNum 48 -}}
{{- end -}}
{{- end }}

{{/* Ranges no sandbox or MCP server reaches: the list of sandbox_driver/network_rules.py. */}}
{{- define "majordome.blockedCidrs" -}}
- 0.0.0.0/8
- 10.0.0.0/8
- 100.64.0.0/10
- 127.0.0.0/8
- 169.254.0.0/16
- 172.16.0.0/12
- 192.0.0.0/24
- 192.0.2.0/24
- 192.168.0.0/16
- 198.18.0.0/15
- 198.51.100.0/24
- 203.0.113.0/24
- 224.0.0.0/4
- 240.0.0.0/4
- 168.63.129.16/32
{{- end }}

{{/* Cloud metadata addresses, blocked even where private networks are not. */}}
{{- define "majordome.metadataCidrs" -}}
- 169.254.0.0/16
- 100.100.100.200/32
- 192.0.0.192/32
- 168.63.129.16/32
{{- end }}

{{/* What the operator opened to sandboxes, for the policies the API builds per sandbox. */}}
{{- define "majordome.allowedInternalCidrs" -}}
{{- $policy := .Values.sandbox.networkPolicy -}}
{{- $opened := $policy.allowedInternalCidrs | default list -}}
{{- if not $policy.blockInternalSubnets -}}
{{- $opened = concat $opened (list "10.0.0.0/8" "100.64.0.0/10" "172.16.0.0/12" "192.168.0.0/16" "fc00::/7") -}}
{{- if not $policy.blockCloudMetadata -}}
{{- $opened = append $opened "169.254.169.254/32" -}}
{{- end -}}
{{- end -}}
{{- join "," $opened -}}
{{- end }}

{{/* Where port 53 is open: the list of sandbox_driver/egress.py unless the operator names one.
Kept here, not in values.yaml: `helm upgrade --reuse-values` from a release that predates
clusterDns has no such value, and a rule with an empty `to` allows every address. */}}
{{- define "majordome.dnsPeers" -}}
{{- if .Values.clusterDns -}}
{{- toYaml .Values.clusterDns -}}
{{- else -}}
- namespaceSelector:
    matchLabels:
      kubernetes.io/metadata.name: kube-system
  podSelector:
    matchLabels:
      k8s-app: kube-dns
- ipBlock:
    cidr: 169.254.20.10/32
- ipBlock:
    cidr: 169.254.169.254/32
{{- end -}}
{{- end }}

{{/*
The MCP runners to render: the default one, then one per organization in mcpRunner.organizations
(an id, or a map with the id and its token or Secret). A runner of its own has its own name label,
so the default Service and policy never select it. `token` is set when the chart writes the Secret.
Kept in .Values once computed: a generated token must be the same in every template of a render.
*/}}
{{- define "majordome.mcpRunnerInstances" -}}
{{- if not (hasKey .Values.mcpRunner "renderedInstances") -}}
{{- $default := dict "suffix" "" "org" (.Values.mcpRunner.organizationId | default "") -}}
{{- $_ := set $default "secretName" (include "majordome.mcpRunnerSecretName" .) -}}
{{- $_ := set $default "secretKey" (.Values.mcpRunner.existingSecretKey | default "MCP_RUNNER_TOKEN") -}}
{{- $instances := list $default -}}
{{- range .Values.mcpRunner.organizations -}}
{{- $entry := ternary (dict "id" .) . (kindIs "string" .) -}}
{{- $org := required "mcpRunner.organizations: every entry needs an id" $entry.id -}}
{{- $suffix := printf "-%s" ($org | sha256sum | trunc 8) -}}
{{- $name := printf "%s-mcp-runner%s" (include "majordome.fullname" $) $suffix -}}
{{- $instance := dict "suffix" $suffix "org" $org "secretName" $name "secretKey" "MCP_RUNNER_TOKEN" -}}
{{- if $entry.existingSecret -}}
{{- $_ := set $instance "secretName" $entry.existingSecret -}}
{{- $_ := set $instance "secretKey" ($entry.existingSecretKey | default "MCP_RUNNER_TOKEN") -}}
{{- else -}}
{{- $existing := lookup "v1" "Secret" $.Release.Namespace $name | default dict -}}
{{- $kept := get ($existing.data | default dict) "MCP_RUNNER_TOKEN" | b64dec -}}
{{- $_ := set $instance "token" ($entry.token | default $kept | default (randAlphaNum 48)) -}}
{{- end -}}
{{- $instances = append $instances $instance -}}
{{- end -}}
{{- $_ := set .Values.mcpRunner "renderedInstances" (toJson $instances) -}}
{{- end -}}
{{- .Values.mcpRunner.renderedInstances -}}
{{- end }}

{{/*
Name of the backend's variable that holds the token of an organization's runner.
*/}}
{{- define "majordome.mcpRunnerTokenVariable" -}}
MCP_RUNNER_TOKEN{{ .suffix | replace "-" "_" | upper }}
{{- end }}

{{/*
backend.attachments with its missing parts filled in: "helm upgrade --reuse-values" from a
release that had no such key renders without the chart's defaults.
*/}}
{{- define "majordome.attachments" -}}
{{- $given := .Values.backend.attachments | default dict }}
{{- $persistence := deepCopy ($given.persistence | default dict) }}
{{- if not (hasKey $persistence "enabled") }}
{{- $_ := set $persistence "enabled" true }}
{{- end }}
{{- toYaml (dict "s3" ($given.s3 | default dict) "persistence" $persistence) }}
{{- end }}

{{/*
The S3 bucket of uploaded files, from backend.attachments or from backend.env.
*/}}
{{- define "majordome.attachmentsBucket" -}}
{{- $s3 := (include "majordome.attachments" . | fromYaml).s3 }}
{{- $s3.bucket | default .Values.backend.env.MAJORDOME_ATTACHMENTS_S3_BUCKET | default "" -}}
{{- end }}

{{/*
Non-empty when the backend autoscales. It used to by default: values that only say how far must
not come down to one replica without a word.
*/}}
{{- define "majordome.backendAutoscaling" -}}
{{- $given := .Values.backend.autoscaling | default dict }}
{{- $enabled := toString $given.enabled }}
{{- if eq $enabled "true" }}on
{{- else if ne $enabled "false" }}
{{- if or $given.minReplicas $given.maxReplicas $given.targetCPUUtilizationPercentage }}on{{ end }}
{{- end }}
{{- end }}

{{/*
Non-empty when uploaded files live on a volume of the backend. Refuses several replicas
without a bucket: each would hold, and lose, its own files.
*/}}
{{- define "majordome.attachmentsVolume" -}}
{{- if not (include "majordome.attachmentsBucket" .) }}
{{- $most := int (.Values.backend.replicas | default 1) }}
{{- if include "majordome.backendAutoscaling" . }}
{{- $most = int (.Values.backend.autoscaling.maxReplicas | default 4) }}
{{- end }}
{{- if gt $most 1 }}
{{- fail "More than one backend replica needs S3 for uploaded files: set backend.attachments.s3.bucket, or keep one replica (backend.replicas: 1 and backend.autoscaling.enabled: false)." }}
{{- end }}
{{- if (include "majordome.attachments" . | fromYaml).persistence.enabled }}volume{{ end }}
{{- end }}
{{- end }}
