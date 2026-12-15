# Easy Chain on Kubernetes

The Helm chart in `deploy/helm/easychain` runs Easy Chain on a Kubernetes cluster: the API and
web app, workers that run the flows (as many as you like, scaled on CPU if you want), a
bundled Postgres with pgvector (or your own database), an optional ingress, and the secrets
they need. CI installs it on a [kind](https://kind.sigs.k8s.io) cluster and runs a flow on
every push.

## Install

Release images and the chart are published to GitHub's registry for each version
(decision 6.3):

```bash
helm install easychain oci://ghcr.io/shubham-wiz/charts/easychain --version 0.5.0
```

From a checkout of this repository, the same chart is `deploy/helm/easychain`:

```bash
helm install easychain deploy/helm/easychain
```

Then open it:

```bash
kubectl port-forward svc/easychain 8000:80      # http://localhost:8000
kubectl logs deploy/easychain-api | grep -A2 "enter the code"
```

Sign-in is on. The first account (an Owner) needs the code the API prints in its log, as in
Docker ([people.md](people.md)).

## What it makes

| Piece | What it is |
|---|---|
| `<release>-easychain-api` | The API and web app (`easychain dev` with `EASYCHAIN_WORKER=off`): it only queues runs. A Service in front of it, port 80. |
| `<release>-easychain-worker` | Workers (`easychain worker`), 2 by default. Stopping one hands its runs back; losing one is safe too (its lease runs out and another takes over). With `worker.autoscaling.enabled`, a HorizontalPodAutoscaler scales them on CPU. |
| `<release>-easychain-postgres` | Postgres 16 with pgvector, one replica, its own volume. Turn it off for production and give your own database. |
| `<release>-easychain-data` | The folder the API and the workers share: flows, the secrets vault, uploads. |
| `<release>-easychain-secrets` | The vault key and the database password, made at install and **kept across upgrades and uninstalls** (secrets saved with one key can't be read with another). |
| Ingress | Optional (`ingress.enabled`). |

The data volume and the generated Secret are kept when the release is uninstalled, so a
reinstall finds the same flows and can still read the vault. Delete them by hand to start
afresh.

## Settings

The values most installs change (all of them are in `values.yaml`, with notes):

| Value | Default | What it does |
|---|---|---|
| `image.repository`, `image.tag` | `ghcr.io/shubham-wiz/easychain`, the chart's version | The Easy Chain image |
| `publicUrl` | | The address people use; notification links and the chat page point here, and its host name is allowed |
| `ingress.enabled`, `ingress.host`, `ingress.className`, `ingress.tls` | off | An Ingress for the API; its host is allowed by the API's host check |
| `allowedHosts` | | More host names the API answers to (it refuses unknown ones, against DNS rebinding) |
| `auth` | `on` | Sign-in; turn it off only where no one else can reach the cluster |
| `egress` | (public on a network) | Where server-side fetches may go: `open`, `public` or `allow-list` ([network.md](network.md)) |
| `env`, `envFrom` | | Extra environment for the API and workers, e.g. model keys from a Secret |
| `worker.replicas`, `worker.concurrency` | 2, 4 | Workers, and runs at once in each |
| `worker.autoscaling.*` | off | Scale workers on CPU |
| `persistence.size`, `persistence.accessMode`, `persistence.storageClass`, `persistence.existingClaim` | 5Gi, ReadWriteOnce | The shared data folder |
| `postgres.enabled` | true | The bundled Postgres |
| `externalDatabase.url` or `externalDatabase.existingSecret` | | Your own Postgres, when `postgres.enabled` is false |
| `secretKey.value` or `secretKey.existingSecret` | made at install | The vault key (a Fernet key) |

Model keys, for example:

```bash
kubectl create secret generic model-keys --from-literal=OPENAI_API_KEY=sk-...
helm upgrade easychain deploy/helm/easychain --reuse-values \
  --set 'envFrom[0].secretRef.name=model-keys'
```

Keys can also be added in the app (Settings → Keys and providers), where they are stored
encrypted in the shared data folder.

## Several nodes

The API and the workers share one data folder. With the default `ReadWriteOnce` volume they
must run on one node. On several nodes, use a storage class that supports `ReadWriteMany`
(NFS, CephFS, Azure Files, Amazon EFS…) and set `persistence.accessMode: ReadWriteMany`.

## Editing together

People editing one flow at once ([collaboration.md](collaboration.md)) stay connected over a
WebSocket (`/api/flows/{id}/live`) for as long as the flow is open.

- **The Ingress must pass WebSockets.** ingress-nginx does, but it closes a connection that has
  been quiet for 60 seconds. The editor pings every 25 seconds, but raise the timeouts anyway:

  ```yaml
  ingress:
    enabled: true
    annotations:
      nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"
      nginx.ingress.kubernetes.io/proxy-send-timeout: "3600"
  ```

  Other ingress controllers and load balancers need WebSockets allowed and an idle timeout of a
  few minutes or more. On AWS, that is the ALB's `idle_timeout.timeout_seconds`.
- **Several API replicas** (`api.replicas`) share each flow's room through Postgres
  (`LISTEN`/`NOTIFY`). Nobody needs to be sent to the same replica, so no session affinity is
  needed.
- If the WebSocket can't open, the editor still saves (the old way) and says that live editing
  isn't available.

## Code steps

The Docker sandbox for Code steps ([sandbox.md](sandbox.md)) needs a Docker daemon, which a
Kubernetes pod doesn't have, so on Kubernetes Code steps run inside the workers. The check
before a run says so. Let only people you trust edit Code steps (Editors).
