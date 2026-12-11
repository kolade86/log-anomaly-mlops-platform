{{- define "log-anomaly.image" -}}
{{ .image }}:{{ required "imageTag is required" .tag }}
{{- end }}

{{- define "log-anomaly.objectstoreEnv" -}}
- name: AWS_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef: {name: {{ .Values.objectstoreSecretName }}, key: AWS_ACCESS_KEY_ID}
- name: AWS_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef: {name: {{ .Values.objectstoreSecretName }}, key: AWS_SECRET_ACCESS_KEY}
- name: AWS_DEFAULT_REGION
  value: us-east-1  # required by boto3; on kind nothing talks to AWS
{{- end }}
