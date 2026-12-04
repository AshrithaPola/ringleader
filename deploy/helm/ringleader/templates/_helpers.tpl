{{/* Names: <release>-<component>, e.g. ringleader-tool-gateway. */}}
{{- define "rl.name" -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}

{{- define "rl.labels" -}}
app.kubernetes.io/part-of: ringleader
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version | replace "+" "_" }}
{{- end -}}

{{/* Selector labels for one component: (dict "ctx" $ "component" "tool-gateway") */}}
{{- define "rl.selector" -}}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* An image reference: (dict "ctx" $ "repo" .Values.images.toolGateway) */}}
{{- define "rl.image" -}}
{{- $v := .ctx.Values.images -}}
{{- $tag := $v.tag | default .ctx.Chart.AppVersion -}}
{{- if $v.registry -}}
{{ printf "%s/%s:%s" (trimSuffix "/" $v.registry) .repo $tag }}
{{- else -}}
{{ printf "%s:%s" .repo $tag }}
{{- end -}}
{{- end -}}

{{- define "rl.gatewayUrl" -}}
http://{{ include "rl.name" . }}-tool-gateway:{{ .Values.gateway.port }}
{{- end -}}

{{/* TOOL_GATEWAY_TOKEN_<ID>, as the gateway names it (config.ts tokenSetting). */}}
{{- define "rl.tokenSetting" -}}
TOOL_GATEWAY_TOKEN_{{ . | upper | replace "-" "_" }}
{{- end -}}

{{- define "rl.customerSecret" -}}
{{- .customer.secret | default (printf "ringleader-customer-%s" .id) -}}
{{- end -}}

{{/* Fail early on a customer missing what the runtime needs. */}}
{{- define "rl.checkCustomer" -}}
{{- if not .customer.deploymentYaml -}}
{{- fail (printf "customers.%s.deploymentYaml is empty: pass -f deploy/helm/values/%s.yaml (make helm-values)" .id .id) -}}
{{- end -}}
{{- if not .smoke -}}
{{- if not .customer.publicBaseUrl -}}
{{- fail (printf "customers.%s.publicBaseUrl is required: the https address Twilio reaches this runtime at" .id) -}}
{{- end -}}
{{- if not .customer.twilioPhoneNumber -}}
{{- fail (printf "customers.%s.twilioPhoneNumber is required: the caller ID for warm transfers" .id) -}}
{{- end -}}
{{- if not (kindIs "string" .customer.twilioPhoneNumber) -}}
{{- fail (printf "customers.%s.twilioPhoneNumber must be a quoted E.164 string, e.g. \"+12025550100\"" .id) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "rl.anyLocalWarehouse" -}}
{{- range $id, $c := .Values.customers -}}{{- if eq ($c.warehouseSink | default "local") "local" -}}yes{{- end -}}{{- end -}}
{{- end -}}

{{- define "rl.anySnowflake" -}}
{{- range $id, $c := .Values.customers -}}{{- if eq ($c.warehouseSink | default "local") "snowflake" -}}yes{{- end -}}{{- end -}}
{{- end -}}

{{/* Settings every Python service shares: environment, Temporal and its payload key. */}}
{{- define "rl.commonEnv" -}}
- name: RINGLEADER_ENV
  value: {{ .Values.environment | quote }}
- name: LOG_LEVEL
  value: {{ .Values.observability.logLevel | quote }}
{{- with .Values.observability.otlpEndpoint }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ . | quote }}
{{- end }}
{{- with .Values.observability.lokiUrl }}
- name: LOKI_URL
  value: {{ . | quote }}
{{- end }}
{{- end -}}

{{- define "rl.temporalEnv" -}}
- name: TEMPORAL_ADDRESS
  value: {{ required "temporal.address is required (host:port of your Temporal frontend)" .Values.temporal.address | quote }}
- name: TEMPORAL_NAMESPACE
  value: {{ .Values.temporal.namespace | quote }}
- name: TEMPORAL_PAYLOAD_KEY_ID
  value: {{ .Values.temporal.payloadKeyId | quote }}
- name: TEMPORAL_PAYLOAD_KEY
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.temporalCodec }}, key: TEMPORAL_PAYLOAD_KEY } }
- name: TEMPORAL_PAYLOAD_OLD_KEYS
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.temporalCodec }}, key: TEMPORAL_PAYLOAD_OLD_KEYS, optional: true } }
{{- end -}}

{{- define "rl.databaseEnv" -}}
- name: DATABASE_URL
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.database }}, key: DATABASE_URL } }
{{- end -}}

{{- define "rl.podSecurity" -}}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
automountServiceAccountToken: false
{{- with .Values.images.pullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* Every customer's deployment.yaml, as items of the deployments ConfigMap. */}}
{{- define "rl.deploymentItems" -}}
{{- range $id, $c := .Values.customers }}
- key: {{ $id }}.yaml
  path: {{ $id }}/deployment.yaml
{{- end }}
{{- end -}}

{{/* Each customer's deployment.yaml over the image's copy, one file at a time: the loader
     checks the knowledge docs beside it, so the directory itself must stay the image's. */}}
{{- define "rl.deploymentMounts" -}}
{{- range $id, $c := .Values.customers }}
- { name: deployments, mountPath: /app/deployments/{{ $id }}/deployment.yaml, subPath: {{ $id }}.yaml, readOnly: true }
{{- end }}
{{- end -}}
