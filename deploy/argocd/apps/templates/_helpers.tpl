{{- /* An Application for a chart in this repo. */ -}}
{{- define "app.local" -}}
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: {{ .name }}
  namespace: argocd
  annotations:
    argocd.argoproj.io/sync-wave: {{ .wave | quote }}
  finalizers: [resources-finalizer.argocd.argoproj.io]
spec:
  project: default
  source:
    repoURL: {{ .root.Values.repoURL }}
    targetRevision: {{ .root.Values.targetRevision }}
    path: {{ .path }}
    helm:
      releaseName: {{ .name }}
      {{- with .valueFiles }}
      valueFiles: {{- toYaml . | nindent 8 }}
      {{- end }}
  destination:
    server: https://kubernetes.default.svc
    namespace: {{ .namespace }}
  syncPolicy:
    {{- toYaml .root.Values.syncPolicy | nindent 4 }}
    syncOptions:
      - CreateNamespace=true
      {{- range .syncOptions }}
      - {{ . }}
      {{- end }}
{{- end }}

{{- /* An Application for a pinned third-party chart, with values from this repo. */ -}}
{{- define "app.chart" -}}
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: {{ .name }}
  namespace: argocd
  annotations:
    argocd.argoproj.io/sync-wave: {{ .wave | quote }}
  finalizers: [resources-finalizer.argocd.argoproj.io]
spec:
  project: default
  sources:
    - repoURL: {{ .chart.repoURL }}
      chart: {{ .chart.chart }}
      targetRevision: {{ .chart.version }}
      helm:
        releaseName: {{ .name }}
        valueFiles:
          - $values/deploy/values/{{ .name }}/{{ .root.Values.env }}.yaml
    - repoURL: {{ .root.Values.repoURL }}
      targetRevision: {{ .root.Values.targetRevision }}
      ref: values
  destination:
    server: https://kubernetes.default.svc
    namespace: {{ .namespace }}
  syncPolicy:
    {{- toYaml .root.Values.syncPolicy | nindent 4 }}
    syncOptions:
      - CreateNamespace=true
      {{- range .syncOptions }}
      - {{ . }}
      {{- end }}
{{- end }}
