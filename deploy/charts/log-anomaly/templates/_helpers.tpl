{{- define "log-anomaly.image" -}}
{{ .root.Values.imageRegistry }}{{ .image }}:{{ required "imageTag is required" .root.Values.imageTag }}
{{- end }}

{{- /* Object store credentials: keys from a Secret (kind), or none (EKS Pod Identity) */ -}}
{{- define "log-anomaly.objectstoreEnv" -}}
{{- with .Values.objectstoreSecretName }}
- name: AWS_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef: {name: {{ . }}, key: AWS_ACCESS_KEY_ID}
- name: AWS_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef: {name: {{ . }}, key: AWS_SECRET_ACCESS_KEY}
{{- end }}
- name: AWS_DEFAULT_REGION
  value: {{ .Values.region | quote }}
- name: AWS_REGION
  value: {{ .Values.region | quote }}
{{- end }}

{{- /* A service account per workload: EKS Pod Identity maps it to the platform role */ -}}
{{- define "log-anomaly.serviceAccount" -}}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: {{ .name }}
  labels: {app.kubernetes.io/name: {{ .name }}, app.kubernetes.io/part-of: log-anomaly}
automountServiceAccountToken: false  # no Kubernetes API access; Pod Identity mounts its own token
{{- end }}
