{{/*
The keys of backend.env that no template reads by name, as variables of the API: those that look
like a credential (private) go to its Secret, the others to the ConfigMap. An empty one stays unset.
*/}}
{{- define "majordome.extraBackendEnv" -}}
{{- $config := include "majordome.configData" .root | fromYaml -}}
{{- $secret := include "majordome.secretData" .root | fromYaml -}}
{{- range $name, $value := .root.Values.backend.env -}}
{{- /* By its name, or by a value that is a URL with its credentials (a proxy's). */}}
{{- $private := or (regexMatch "KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|DSN|DATABASE_URL" $name) (regexMatch "://[^/\\s]+@" (toString $value)) -}}
{{- if and (eq $private $.private) (not (has (toString $value) (list "" "<nil>"))) (not (hasKey $config $name)) (not (hasKey $secret $name)) }}
{{- $text := toString $value -}}
{{- /* A large number of a values file would print as "5e+07". */}}
{{- if and (kindIs "float64" $value) (eq $value (float64 (int64 $value))) }}{{- $text = toString (int64 $value) }}{{- end }}
{{- if or (kindIs "map" $value) (kindIs "slice" $value) }}{{- $text = toJson $value }}{{- end }}
{{ $name }}: {{ $text | quote }}
{{- end -}}
{{- end -}}
{{- end }}
