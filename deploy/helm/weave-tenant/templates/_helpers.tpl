{{- define "weave.labels" -}}
app.kubernetes.io/name: weave
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: weave
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "weave.consoleSelector" -}}
app.kubernetes.io/name: weave
app.kubernetes.io/instance: {{ .Release.Name }}
weave.io/role: console
{{- end -}}

{{/* Fail unless the namespace enforces Pod Security "restricted": WEAVE may create pods, and that profile is what
stops it (or a compromised WEAVE) from creating privileged ones. Skipped when rendering offline (helm template). */}}
{{- define "weave.requireRestrictedNamespace" -}}
{{- $ns := lookup "v1" "Namespace" "" .Release.Namespace -}}
{{- if $ns -}}
{{- $level := index ($ns.metadata.labels | default dict) "pod-security.kubernetes.io/enforce" | default "" -}}
{{- if ne $level "restricted" -}}
{{- fail (printf "namespace %s must enforce Pod Security \"restricted\" (label pod-security.kubernetes.io/enforce=restricted); use deploy/tenant.ps1 to create tenants" .Release.Namespace) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "weave.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "weave.env" -}}
- name: WEAVE_BACKEND
  value: {{ .Values.model.backend | quote }}
- name: WEAVE_USER   # who approvals and the audit trail name; the console shows it
  value: {{ .Values.user | default (trimPrefix "weave-u-" .Release.Namespace) | quote }}
- name: WEAVE_CELLS
  value: /etc/weave/cells.toml
- name: WEAVE_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
{{- with .Values.console.allowedHosts }}
- name: WEAVE_ALLOWED_HOSTS
  value: {{ join "," . | quote }}
{{- end }}
{{- with .Values.sandbox.runtimeClassName }}
- name: WEAVE_SANDBOX_RUNTIME_CLASS
  value: {{ . | quote }}
{{- end }}
{{- end -}}

{{- define "weave.mounts" -}}
- name: data
  mountPath: /data
- name: keys
  mountPath: /keys
- name: config
  mountPath: /etc/weave
  readOnly: true
{{- end -}}
