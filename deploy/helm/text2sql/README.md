# text2sql Helm chart

Installs the text-to-SQL API into a Kubernetes cluster you control. The chart ships the
API only. PostgreSQL (metadata and LangGraph checkpoints) and Redis (rate limits and
cache) are expected to exist already — a managed instance, or your own — and are reached
through URLs you put in a Kubernetes Secret.

The chart has never been installed or linted with Helm in this repository: there is no
Helm binary in the build environment. It is checked by a small renderer in
`tests/deploy/`, which covers template substitution, control flow and the secret guard,
not Helm's full semantics. Run `helm lint` and `helm template` before you trust it.

## What it creates

| Object | When |
|---|---|
| Deployment, Service, ConfigMap | always |
| ServiceAccount | `serviceAccount.create` (default true) |
| HorizontalPodAutoscaler | `autoscaling.enabled` (default true) |
| PodDisruptionBudget | `podDisruptionBudget.enabled` (default true) |
| NetworkPolicy | `networkPolicy.enabled` (default true) |
| Secret (empty, for you to fill) | `createPlaceholderSecret` (default false) |
| Ingress | `ingress.enabled` (default false) |
| ServiceMonitor | `serviceMonitor.enabled` (default false) |

## Secrets

The chart takes secrets **by reference only**. Create the Secret first:

```bash
kubectl -n text2sql create secret generic text2sql-secrets \
  --from-literal=T2S_SECRET_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  --from-literal=T2S_ADMIN_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  --from-literal=T2S_METADATA_URL='postgresql+psycopg://t2s:PASSWORD@pg.internal:5432/t2s' \
  --from-literal=T2S_CHECKPOINT_URL='postgresql://t2s:PASSWORD@pg.internal:5432/t2s' \
  --from-literal=T2S_REDIS_URL='redis://redis.internal:6379/0' \
  --from-literal=GROQ_API_KEY='...'
```

`secrets.keys.*` holds the **names** of keys inside that Secret, never values. A value
passed by accident fails the render with an explanation: `secrets.keys.*` must match
`^[A-Za-z_][A-Za-z0-9_.-]*$`, any other property under `secrets` is rejected, a URL with
an embedded password under `settings.*` is rejected, and an `extraEnv` entry with a
secret-looking name and a literal `value` is rejected. Every secret-sourced variable is
marked `optional: true`, so a key you leave out of the Secret is simply unset rather than
a crash loop.

If you lose `T2S_SECRET_KEY` the stored database passwords cannot be decrypted and every
connection has to be registered again. To rotate it, put the new key first and keep the
old one after a comma, then restart the pods — a change to the Secret does not roll them
by itself.

## Install

Minimum viable install, with the Secret above already in place:

```bash
helm install t2s deploy/helm/text2sql -n text2sql --create-namespace \
  --set image.repository=registry.example.com/text2sql/api \
  --set image.tag=2.0.0 \
  --set secrets.existingSecret=text2sql-secrets \
  --set settings.allowPrivateHosts=true
```

`settings.allowPrivateHosts=true` is in that line because a database inside the cluster
or the same VPC has a private address, which the connection registry refuses by default.
Leave it false if your tenants register only public databases: the check is what stops a
tenant from aiming the service at your internal network, and `true` removes it for every
tenant.

For a real deployment, start from `values-production.example.yaml`:

```bash
helm install t2s deploy/helm/text2sql -n text2sql -f values-production.example.yaml
```

## Upgrade

```bash
helm upgrade t2s deploy/helm/text2sql -n text2sql -f my-values.yaml --atomic --timeout 5m
```

`--atomic` rolls back automatically if the new pods never become ready. The Deployment
uses `maxUnavailable: 0`, so an upgrade adds a pod before taking one away.

## Rollback

```bash
helm history t2s -n text2sql
helm rollback t2s <REVISION> -n text2sql --wait
```

A rollback replaces the Deployment, the ConfigMap and the other chart objects. It does
**not** undo anything in PostgreSQL: tenants, API keys, registered connections and
checkpoints survive, and a schema migration that a newer version applied is not reversed.
The placeholder Secret is annotated `helm.sh/resource-policy: keep` and is left alone.

## Things worth knowing

- **Readiness.** `/healthz` has no dependencies. `/readyz` checks the metadata database,
  the checkpointer and the connection registry and answers 503 until all three are up, so
  it is the right probe for traffic. The schema catalog is built per connection after
  startup, on demand, and a build can hold a worker thread for a while; the readiness
  `failureThreshold` is deliberately loose for that reason.
- **Checkpoints and replicas.** With `T2S_CHECKPOINT_URL` unset each pod keeps
  conversation state in its own memory, so a follow-up question that lands on another pod
  loses the thread. Point it at PostgreSQL for more than one replica.
- **Read-only root filesystem.** The container cannot write outside the three `emptyDir`
  mounts in `writableVolumes` (`/app/.t2s`, `/tmp`, `/home/app`). Add a mount there if you
  enable something that needs to write elsewhere.
- **Metrics.** `serviceMonitor.enabled` renders a ServiceMonitor, but this build exposes
  no `/metrics` endpoint, so it will scrape nothing. The flag is there for when one is
  added.
- **Resource defaults** come from `docs/load-test-2026-11.md`, measured on a shared
  container with a scripted model. Re-measure against your own schemas and a real provider
  before relying on them.
