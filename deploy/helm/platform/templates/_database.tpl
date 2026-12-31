{{/*
Non-empty when the renderer reads the cluster: it then answers this list, with no item in it if
need be. Argo CD and "helm template" get nothing from any lookup.
*/}}
{{- define "majordome.readsCluster" -}}
{{- if lookup "v1" "Secret" .Release.Namespace "" -}}true{{- end -}}
{{- end }}

{{/*
Whether the operator gives the variable "name" beside the values the chart reads: "true" when
backend.extraEnv, backend.env or a Secret of backend.extraSecretRefs holds it, "unknown" when one
of those Secrets cannot be read, else nothing.
*/}}
{{- define "majordome.givenByHand" -}}
{{- $name := .name -}}
{{- $namespace := .root.Release.Namespace -}}
{{- $found := "" -}}
{{- range .root.Values.backend.extraSecretRefs -}}
{{- $secret := lookup "v1" "Secret" $namespace . -}}
{{- if not $secret -}}
{{- $found = $found | default "unknown" -}}
{{- else if hasKey ($secret.data | default dict) $name -}}
{{- $found = "true" -}}
{{- end -}}
{{- end -}}
{{- range .root.Values.backend.extraEnv -}}
{{- if eq .name $name -}}{{- $found = "true" -}}{{- end -}}
{{- end -}}
{{- if get (.root.Values.backend.env | default dict) $name -}}{{- $found = "true" -}}{{- end -}}
{{- $found -}}
{{- end }}

{{/*
Non-empty when the chart writes the URLs of its own database, and so knows its roles' passwords:
not when the operator brings the URLs.
*/}}
{{- define "majordome.ownsDatabaseUrls" -}}
{{- $url := include "majordome.givenByHand" (dict "root" . "name" "DATABASE_URL") -}}
{{- $admin := include "majordome.givenByHand" (dict "root" . "name" "ADMIN_DATABASE_URL") -}}
{{- $given := or (eq $url "true") (eq $admin "true") -}}
{{- if and .Values.postgresql.enabled (not .Values.backend.database.existingSecret) (not $given) -}}true{{- end -}}
{{- end }}

{{/* The Secret holding the bundled database's passwords, and the keys of each role's. */}}
{{- define "majordome.postgresPasswordSecret" -}}
{{- $given := .Values.postgresql.existingSecret -}}
{{- $key := .Values.postgresql.existingSecretPasswordKey | default "POSTGRES_PASSWORD" -}}
{{- $own := printf "%s-postgres-passwords" (include "majordome.fullname" .) -}}
{{- $admin := dict "name" ($given | default $own) "key" (ternary $key "POSTGRES_PASSWORD" (ne ($given | default "") "")) -}}
{{- $app := dict "name" $own "key" "MAJORDOME_APP_DB_PASSWORD" -}}
{{- /* One password from the operator's Secret serves both roles, unless the values name the
application's: appPassword, or password beside URLs the operator wrote. */ -}}
{{- $named := .Values.postgresql.appPassword -}}
{{- if and (not $named) .Values.backend.database.existingSecret -}}
{{- $named = .Values.postgresql.password -}}
{{- end -}}
{{- if and $given (not $named) -}}{{- $app = $admin -}}{{- end -}}
{{- dict "admin" $admin "app" $app | toJson -}}
{{- end }}

{{/*
The bundled database's passwords: the ones given, else the ones this release already uses, else
new ones. Computed once per render and kept in .Values, so that every template sees the same.
*/}}
{{- define "majordome.postgresPasswords" -}}
{{- if not (hasKey .Values.postgresql "rendered") -}}
{{- $name := printf "%s-postgres" (include "majordome.fullname" .) -}}
{{- $secret := lookup "v1" "Secret" .Release.Namespace (printf "%s-passwords" $name) | default dict -}}
{{- $kept := $secret.data | default dict -}}
{{- /* Up to 0.20.0 the one password of both roles was written in the StatefulSet. */ -}}
{{- $before := "" -}}
{{- with lookup "apps/v1" "StatefulSet" .Release.Namespace $name -}}
{{- range (index .spec.template.spec.containers 0).env -}}
{{- if and (eq .name "POSTGRES_PASSWORD") .value -}}{{- $before = .value -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $admin := .Values.postgresql.password | default (get $kept "POSTGRES_PASSWORD" | b64dec) | default $before -}}
{{- $app := .Values.postgresql.appPassword | default .Values.postgresql.password | default (get $kept "MAJORDOME_APP_DB_PASSWORD" | b64dec) | default $before -}}
{{- /* A renderer that cannot read the cluster would otherwise change them every time: derive
them from a secret the values hold (the master key, else the session secret). With none, or where
the server keeps its passwords, only 0.20.0's default still opens a database that exists. */ -}}
{{- $reads := include "majordome.readsCluster" . -}}
{{- $seed := ternary "" (.Values.backend.encryption.masterKey | toString) (ne (.Values.backend.encryption.existingSecret | default "") "") -}}
{{- if not $reads -}}
{{- if not $seed -}}
{{- $seed = ternary "" (.Values.auth.sessionSecret | default .Values.auth.nextauthSecret | default "") (ne (.Values.auth.existingSecret | default "") "") -}}
{{- end -}}
{{- if eq (toString (get .Values.postgresql "syncPasswords")) "false" -}}{{- $seed = "" -}}{{- end -}}
{{- end -}}
{{- $release := printf "%s/%s" .Release.Namespace .Release.Name -}}
{{- $unknown := ternary "" "postgres_prod_password" (ne $reads "") -}}
{{- if not $admin -}}
{{- if $seed -}}
{{- $admin = printf "majordome/postgres/owner/%s/%s" $release $seed | sha256sum | trunc 40 -}}
{{- else -}}
{{- $admin = $unknown | default (randAlphaNum 40) -}}
{{- end -}}
{{- end -}}
{{- if not $app -}}
{{- if $seed -}}
{{- $app = printf "majordome/postgres/app/%s/%s" $release $seed | sha256sum | trunc 40 -}}
{{- else -}}
{{- $app = $unknown | default (randAlphaNum 40) -}}
{{- end -}}
{{- end -}}
{{- $_ := set .Values.postgresql "rendered" (dict "admin" $admin "app" $app) -}}
{{- end -}}
{{- toJson .Values.postgresql.rendered -}}
{{- end }}

{{/* DATABASE_URL and ADMIN_DATABASE_URL, for the chart's Secret. */}}
{{- define "majordome.databaseUrls" -}}
{{- if .Values.postgresql.enabled -}}
{{- $host := printf "%s-postgres:5432/%s" (include "majordome.fullname" .) (.Values.postgresql.database | default "majordome") -}}
{{- $appUser := .Values.postgresql.appUsername | default "majordome_app" -}}
{{- $owner := .Values.postgresql.username | default "postgres" -}}
{{- if not .Values.postgresql.existingSecret }}
{{- $passwords := include "majordome.postgresPasswords" . | fromJson }}
DATABASE_URL: {{ printf "postgresql+asyncpg://%s:%s@%s" $appUser $passwords.app $host | quote }}
ADMIN_DATABASE_URL: {{ printf "postgresql+asyncpg://%s:%s@%s" $owner $passwords.admin $host | quote }}
{{- else if include "majordome.ownsDatabaseUrls" . }}
{{- /* The password may hold any character, and is not read here: it reaches the driver as
PGPASSWORD. */}}
{{- $app := $appUser }}
{{- with .Values.postgresql.appPassword }}{{- $app = printf "%s:%s" $appUser . }}{{- end }}
DATABASE_URL: {{ printf "postgresql+asyncpg://%s@%s" $app $host | quote }}
ADMIN_DATABASE_URL: {{ printf "postgresql+asyncpg://%s@%s" $owner $host | quote }}
{{- end }}
{{- else }}
{{- $url := .Values.backend.database.url }}
{{- $admin := .Values.backend.database.adminUrl }}
{{- $byHand := include "majordome.givenByHand" (dict "root" . "name" "DATABASE_URL") }}
{{- if not (or $url $byHand (eq (toString .Values.backend.env.MAJORDOME_ALLOW_IN_MEMORY_STORE) "true")) }}
{{- fail "backend.database.url is required when postgresql.enabled is false (or give DATABASE_URL by backend.extraEnv or backend.extraSecretRefs)" }}
{{- end }}
{{- if and $url (not $admin) }}
{{- if not (include "majordome.readsCluster" .) }}
{{- /* Argo CD: whether this release already runs cannot be seen, so as 0.20.0 did. */}}
{{- $admin = $url }}
{{- else if not (include "majordome.givenByHand" (dict "root" . "name" "ADMIN_DATABASE_URL")) }}
{{- /* A release that already runs with one role for both keeps running. */}}
{{- $current := (lookup "v1" "Secret" .Release.Namespace (printf "%s-secrets" (include "majordome.fullname" .)) | default dict).data | default dict }}
{{- if eq (get $current "ADMIN_DATABASE_URL" | b64dec) $url }}
{{- $admin = $url }}
{{- else }}
{{- fail "backend.database.adminUrl is required when postgresql.enabled is false: the URL of the schema owner, which runs the migrations (the same as url if one role does both)" }}
{{- end }}
{{- end }}
{{- end }}
{{- with $url }}
DATABASE_URL: {{ . | quote }}
{{- end }}
{{- with $admin }}
ADMIN_DATABASE_URL: {{ . | quote }}
{{- end }}
{{- end }}
{{- end }}
