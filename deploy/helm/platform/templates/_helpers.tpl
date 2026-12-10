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
