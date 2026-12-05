{{- define "wenshu.fullname" -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "wenshu.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion }}
{{- end -}}

{{- define "wenshu.env" -}}
- name: STORAGE_MODE
  value: "mongo"
- name: VECTOR_BACKEND
  value: {{ .Values.model.vectorBackend | quote }}
- name: EMBEDDING_DIM
  value: {{ .Values.model.embeddingDim | quote }}
{{- if eq .Values.model.vectorBackend "milvus" }}
- name: MILVUS_URI
  value: {{ required "model.milvusUri must point to a shared Milvus server" .Values.model.milvusUri | quote }}
- name: MILVUS_COLLECTION
  value: {{ .Values.model.milvusCollection | quote }}
- name: MILVUS_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: MILVUS_TOKEN
      optional: true
{{- end }}
- name: EMBEDDING_PROVIDER
  value: {{ .Values.model.embeddingProvider | quote }}
- name: EMBEDDING_MODEL
  value: {{ .Values.model.embeddingModel | quote }}
- name: DEEPSEEK_MODEL
  value: {{ .Values.model.deepseekModel | quote }}
- name: DEEPSEEK_BASE_URL
  value: {{ .Values.model.deepseekBaseUrl | quote }}
- name: RELAY_BASE_URL
  value: {{ .Values.model.relayBaseUrl | quote }}
- name: DEEPSEEK_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: DEEPSEEK_API_KEY
      optional: true
- name: RELAY_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: RELAY_API_KEY
      optional: true
- name: MONGODB_URI
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: MONGODB_URI
- name: REDIS_ADDR
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: REDIS_ADDR
- name: AUTH_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: AUTH_SECRET
- name: INTERNAL_API_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "wenshu.secretName" . }}
      key: INTERNAL_API_TOKEN
- name: SEED_DEMO_USERS
  value: "false"
- name: PI_AGENT_ENABLED
  value: {{ .Values.piAgent.enabled | quote }}
- name: PI_AGENT_URL
  value: "http://{{ include "wenshu.fullname" . }}-pi:8100"
{{- end -}}

{{- define "wenshu.secretName" -}}
{{- default (printf "%s-secret" (include "wenshu.fullname" .)) .Values.existingSecret -}}
{{- end -}}
