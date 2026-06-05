{{/*
Chart name.
*/}}
{{- define "rhpds-pullsecret-auth.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Chart name and version.
*/}}
{{- define "rhpds-pullsecret-auth.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to all resources.
*/}}
{{- define "rhpds-pullsecret-auth.labels" -}}
helm.sh/chart: {{ include "rhpds-pullsecret-auth.chart" . }}
{{ include "rhpds-pullsecret-auth.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels applied to all resources.
*/}}
{{- define "rhpds-pullsecret-auth.selectorLabels" -}}
app.kubernetes.io/name: rhpds-pullsecret-auth-merge
app.kubernetes.io/component: {{ include "rhpds-pullsecret-auth.name" . }}
{{- end }}
