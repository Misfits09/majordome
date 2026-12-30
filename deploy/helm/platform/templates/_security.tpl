{{/*
Non-empty when a volume of uploads made by a release up to 0.20.0 (which ran as root) still has to
be handed to the API's user. fsGroup does that on most storage, not on hostPath or NFS ones.
"auto": the claim exists and was not made for a non-root API.
*/}}
{{- define "majordome.volumeHandover" -}}
{{- $given := toString ((.Values.backend.volumePermissions | default dict).enabled) -}}
{{- $user := toString ((.Values.backend.podSecurityContext | default dict).runAsUser | default 10001) -}}
{{- if and (include "majordome.attachmentsVolume" .) (ne $user "0") -}}
{{- if eq $given "true" -}}true
{{- else if ne $given "false" -}}
{{- $persistence := (include "majordome.attachments" . | fromYaml).persistence -}}
{{- $name := $persistence.existingClaim | default (printf "%s-attachments" (include "majordome.fullname" .)) -}}
{{- with lookup "v1" "PersistentVolumeClaim" .Release.Namespace $name -}}
{{- if not (hasKey (.metadata.annotations | default dict) "majordome.io/non-root") -}}true{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}
