{{- define "easychain.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "easychain.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "easychain.labels" -}}
app.kubernetes.io/name: {{ include "easychain.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "easychain.selector" -}}
app.kubernetes.io/name: {{ include "easychain.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "easychain.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{/* The Secret this chart makes (the vault key, the database URL and password). */}}
{{- define "easychain.secretName" -}}
{{- printf "%s-secrets" (include "easychain.fullname" .) -}}
{{- end -}}

{{/* A value kept across upgrades: the one in the existing Secret, else the given one, else new. */}}
{{- define "easychain.kept" -}}
{{- $ctx := index . 0 -}}{{- $key := index . 1 -}}{{- $given := index . 2 -}}{{- $new := index . 3 -}}
{{- $existing := lookup "v1" "Secret" $ctx.Release.Namespace (include "easychain.secretName" $ctx) -}}
{{- if $given -}}
{{- $given -}}
{{- else if and $existing (hasKey $existing.data $key) -}}
{{- index $existing.data $key | b64dec -}}
{{- else -}}
{{- $new -}}
{{- end -}}
{{- end -}}

{{- define "easychain.postgresHost" -}}
{{- printf "%s-postgres" (include "easychain.fullname" .) -}}
{{- end -}}

{{/* The environment the API and the workers share. */}}
{{- define "easychain.env" -}}
- name: EASYCHAIN_HOME
  value: /data
- name: EASYCHAIN_SECRET_KEY
  valueFrom:
    secretKeyRef:
      {{- if .Values.secretKey.existingSecret }}
      name: {{ .Values.secretKey.existingSecret }}
      key: {{ .Values.secretKey.existingSecretKey }}
      {{- else }}
      name: {{ include "easychain.secretName" . }}
      key: secret-key
      {{- end }}
- name: EASYCHAIN_DATABASE_URL
  valueFrom:
    secretKeyRef:
      {{- if and (not .Values.postgres.enabled) .Values.externalDatabase.existingSecret }}
      name: {{ .Values.externalDatabase.existingSecret }}
      key: {{ .Values.externalDatabase.existingSecretKey }}
      {{- else }}
      name: {{ include "easychain.secretName" . }}
      key: database-url
      {{- end }}
- name: EASYCHAIN_AUTH
  value: {{ .Values.auth | quote }}
{{- if .Values.publicUrl }}
- name: EASYCHAIN_PUBLIC_URL
  value: {{ .Values.publicUrl | quote }}
{{- end }}
{{- $hosts := .Values.allowedHosts }}
{{- if .Values.ingress.enabled }}{{ $hosts = append $hosts .Values.ingress.host }}{{ end }}
{{- if $hosts }}
- name: EASYCHAIN_ALLOWED_HOSTS
  value: {{ join "," $hosts | quote }}
{{- end }}
{{- if .Values.egress }}
- name: EASYCHAIN_EGRESS
  value: {{ .Values.egress | quote }}
{{- end }}
{{- with .Values.env }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/* Waits for the bundled Postgres before the app starts (it would retry anyway; this keeps logs clean). */}}
{{- define "easychain.waitForPostgres" -}}
{{- if .Values.postgres.enabled }}
initContainers:
  - name: wait-for-postgres
    image: {{ .Values.postgres.image }}
    command: ["sh", "-c", "until pg_isready -h {{ include "easychain.postgresHost" . }} -U {{ .Values.postgres.user }}; do sleep 2; done"]
    securityContext:
      runAsUser: 999
{{- end }}
{{- end -}}
