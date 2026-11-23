{{/*
Secrets are taken by reference only.

"text2sql.assertNoLiteralSecrets" fails the render if a literal secret value was passed,
whatever path it came in on. The point is that a password cannot reach a rendered
manifest, a Helm release Secret or a values file in git by accident:

  * any key under `secrets` other than `existingSecret` and `keys`
  * any non-empty value under `secrets.keys` that is not a plain key name
    (a Fernet key, a URL with a password, or anything holding ":" "/" "@" or "=")
  * a connection URL with credentials in `settings.*`
  * an `extraEnv` entry whose name looks like a secret and that carries a literal `value`
    instead of a `valueFrom`
*/}}
{{- define "text2sql.assertNoLiteralSecrets" -}}
{{- $s := .Values.secrets | default dict -}}
{{- range $k, $v := $s -}}
{{- if and (ne $k "existingSecret") (ne $k "keys") -}}
{{- fail (printf "secrets.%s is not a chart value. This chart never takes a literal secret: create a Kubernetes Secret and set secrets.existingSecret to its name, then map the key names under secrets.keys. See deploy/helm/text2sql/README.md." $k) -}}
{{- end -}}
{{- end -}}
{{- range $k, $v := ($s.keys | default dict) -}}
{{- $str := printf "%v" $v -}}
{{- if $str -}}
{{- if not (regexMatch "^[A-Za-z_][A-Za-z0-9_.-]*$" $str) -}}
{{- fail (printf "secrets.keys.%s must be the NAME of a key inside the Secret named by secrets.existingSecret, not a value. Got something that looks like a literal secret. Create the Secret yourself and pass only key names here." $k) -}}
{{- end -}}
{{- if gt (len $str) 253 -}}
{{- fail (printf "secrets.keys.%s is too long to be a Secret key name (%d characters)." $k (len $str)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $k, $v := (.Values.settings | default dict) -}}
{{- $str := printf "%v" $v -}}
{{- if regexMatch "^[a-zA-Z0-9+.-]+://[^/@ ]*:[^/@ ]+@" $str -}}
{{- fail (printf "settings.%s contains a URL with an embedded password. Put that URL in the Kubernetes Secret named by secrets.existingSecret instead; settings.* goes into a ConfigMap, which is not a secret store." $k) -}}
{{- end -}}
{{- end -}}
{{- range $i, $e := (.Values.extraEnv | default list) -}}
{{- $name := ($e.name | default "") -}}
{{- if and (hasKey $e "value") (regexMatch "(?i)(secret|password|passwd|token|api_?key|credential|private_key)" $name) -}}
{{- fail (printf "extraEnv entry %q carries a literal value for what looks like a secret. Use valueFrom.secretKeyRef, or add the key to the Secret named by secrets.existingSecret." $name) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Environment entries sourced from the referenced Secret. Emitted only for key names that
are non-empty, and `optional: true` so a missing provider key does not block startup
(the service reports it on use instead of crash-looping).
*/}}
{{- define "text2sql.secretEnv" -}}
{{- $secretName := .Values.secrets.existingSecret -}}
{{- if $secretName -}}
{{- range $field, $key := (.Values.secrets.keys | default dict) -}}
{{- if $key }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: {{ $key }}
      optional: true
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
