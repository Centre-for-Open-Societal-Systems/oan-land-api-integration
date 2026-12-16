# Deployment

The service is deployed the same way as `oan-pula-integration`: a Jenkins multibranch job, the image in ECR,
and a Helm release in the namespace `farmer-services` on dev (next to `oan-pula-integration`) and on staging (QA),
next to each environment's Farmer Registry.

## The pipeline

One multibranch Jenkins job reads the [`Jenkinsfile`](../Jenkinsfile).

| Branch | Test | Build | Publish to ECR | Deploy |
|---|---|---|---|---|
| `develop` (a push or a merge) | yes | yes | yes | dev: the image just published |
| `staging` (a merge from `develop`) | yes | yes | no | staging: the image `develop` published from the same tree |
| Pull requests and other branches | yes | yes | no | no |

* **Test**: [`ci/test.Dockerfile`](../ci/test.Dockerfile) runs [`ci/run_tests.sh`](../ci/run_tests.sh): every
  `tests/test_*.py` suite against a PostgreSQL, a Redis and the stub NRLAIS started in the same container
  (the setup [`tests/README.md`](../tests/README.md) describes, without Docker).
* **Build**: the [`Dockerfile`](../Dockerfile) image, then a check that the API, the Celery app and the CLI load in it.
* **Publish**: `aws-ecr-creds`, `ap-south-1`, repository `eoan/land-api-integration/land-api-service`, tag
  `<VERSION>-develop.<build>` ([`VERSION`](../VERSION)). [`ci/ecr_repository.py`](../ci/ecr_repository.py)
  creates the repository the first time, with immutable tags and scan on push. The same image also gets the tag
  `tree-<git tree hash>` ([`ci/tree_image.py`](../ci/tree_image.py)), which is how staging finds it.
* **Deploy (dev)**: on the `oan-ci-deploy` agent with `farmer-dev-kubeconfig`, `helm upgrade --install` of the
  oan-helm chart [`charts/oan-nrlais-integration`](https://github.com/Centre-for-Open-Societal-Systems/oan-helm/tree/main/charts/oan-nrlais-integration)
  (read from oan-helm `main`, `OAN_HELM_REF` in the Jenkinsfile) as release `oan-land-api-integration` in namespace
  `farmer-services`, with oan-helm's
  [`environments/dev/values/oan-nrlais-integration.yaml`](https://github.com/Centre-for-Open-Societal-Systems/oan-helm/blob/main/environments/dev/values/oan-nrlais-integration.yaml),
  this repository's [`mapping.yaml`](../mapping.yaml) (`--set-file mapping=mapping.yaml`) and the image just
  published, by digest. Chart and dev settings change in oan-helm; code and mapping here.
* **Find the develop image** and **Deploy (staging)**: on `staging`, nothing is published. `ci/tree_image.py find`
  looks up the image tagged with this commit's tree (a merge commit from `develop` has the tree of the `develop`
  commit it merges), then the `oan-ci-deploy` agent deploys it with `staging-farmer-kubeconfig` and oan-helm's
  [`environments/staging/values/oan-nrlais-integration.yaml`](https://github.com/Centre-for-Open-Societal-Systems/oan-helm/blob/main/environments/staging/values/oan-nrlais-integration.yaml),
  with `--reset-values --atomic` (a failed upgrade rolls back). If `develop` never built that tree the build fails
  before anything is deployed: merge into `staging` only after `develop`'s build has finished.

Both deploy stages run [`ci/deploy.sh`](../ci/deploy.sh) `dev|staging`.

**Promoting to staging.** Open a pull request from `develop` to `staging` and merge it with a merge commit. The
merged tree must be exactly `develop`'s, so `staging` never gets commits of its own: fixes go to `develop` first.
Settings that differ on staging go in oan-helm's staging values, never in this repository.

## What gets installed in `farmer-services`

| Pod | Kind | What it does |
|---|---|---|
| `oan-land-api-integration-api` | Deployment + Service (8000) | Operator UI, JSON API, `POST /v1/lookups` |
| `oan-land-api-integration-worker` | Deployment | NRLAIS lookups (queues `land.lookup`, `land.control`) |
| `oan-land-api-integration-control` | Deployment | Housekeeping: enqueue, reclaim, analytics (`land.control`) |
| `oan-land-api-integration-beat` | Deployment, always 1 | Creates the control tables, then schedules the tasks |
| `oan-land-api-integration-redis` | Deployment + Service | Celery broker and the fleet-wide NRLAIS pacer |
| `oan-land-api-integration-postgres-0` | StatefulSet + 5 Gi ReadWriteOnce volume | The service's own database, `land_api_service_db` |

The ECR pull secret's CronJob also starts a short-lived pod every 6 hours. Nothing in the `farmer` or
`commons` namespaces is changed by the pipeline.

**Public route.** The release also owns the Istio VirtualService `oan-land-api-integration` for
`nrlais.development.oanstaging.com` on the shared gateway `istio-system/development` (staging:
`nrlais.qa.oanstaging.com` on `istio-system/staging`), as the registries' charts do. The wildcard DNS, TLS and gateway already cover the name. It routes **only** `/v1/lookups` (which checks
`X-API-Key`) to the API Service; every other path on the host gets 404. The dashboard and `/api/*` have no
login, so they stay internal (oan-helm `docs/service-onboarding.md`): use `kubectl port-forward`. In-cluster
callers such as the registry can keep using `http://oan-land-api-integration-api.farmer-services.svc.cluster.local:8000`.

The service's own database is now the bundled PostgreSQL rather than a database on the registry's server;
the registry database is only reached through `LAND_SVC_ODOO_DATABASE_URL`. The `k8s*.yaml` manifests at the
repository root are the earlier hand-applied deployment (namespace `land-api`) and are not used here.

## Before the first deploy

Done once per environment, by an administrator. On staging (QA), step 2 is oan-helm
`environments/staging/rbac/farmer-services-deployer-rbac.yaml` (the namespace, and `farmer:farmer-ci` rights in it
including VirtualServices), the Jenkins credential is `staging-farmer-kubeconfig`, and the partner key id is
`nrlais-staging-1`; steps 3 and 4 are the same with the staging registry.

1. **Jenkins**: a multibranch job for this repository, like `oan-pula-integration`'s. It uses the existing
   credentials `aws-ecr-creds` and `farmer-dev-kubeconfig`, and the `oan-ci-deploy` agent.
2. **Access**: `aws-ecr-creds` may create and push to `eoan/land-api-integration/*`, and the dev nodes' IAM role
   may pull from it (`ecr:GetAuthorizationToken` and pull): the release keeps its own pull secret,
   `oan-land-api-integration-ecr`, written by a hook Job before every install or upgrade and refreshed by a
   CronJob every 6 hours. The namespace `farmer-services` and the `farmer:farmer-ci` RoleBinding in it already
   exist: `oan-pula-integration`'s `ci/k8s/farmer-services-deploy-rbac.yaml` made them. The release also creates
   a VirtualService, which `farmer-ci`'s `admin` role covers only if Istio's roles are aggregated into it. Check:
   `kubectl auth can-i create virtualservices.networking.istio.io -n farmer-services --as=system:serviceaccount:farmer:farmer-ci`.
   If that says `no`, an administrator grants it in `farmer-services` (a Role on `networking.istio.io`
   `virtualservices`), or deploy once with `--set virtualService.enabled=false`.
   On dev it is granted: Role `ci-deploy-istio` and RoleBinding `farmer-ci-istio` in `farmer-services`
   (VirtualServices only), added 2026-12-15.

**Deploying before the NRLAIS and registry keys exist.** If the Secret `oan-land-api-integration` is missing, the
pipeline creates a starter one with what it can make itself: `POSTGRES_PASSWORD` and `LAND_SVC_LOOKUP_API_KEY`.
Every pod starts and the UI works. Each lookup task fails with `Missing required env vars: ...` until steps 3
and 4 are done. After that, restart the pods (`kubectl -n farmer-services rollout restart deploy -l
app.kubernetes.io/instance=oan-land-api-integration`) or re-run the build.

3. **Registry accounts** (what [`local/setup_gen2.sh`](../local/setup_gen2.sh) does on a local stack):
   * Keycloak, realm `staff`: confidential client `nrlais-reader` with a service account, given the
     `farmer-registry-staff-portal` role **Data Supervisor**; and `nrlais-approver` if the approver is to be on.
   * Partner Management: partner `nrlais-land-partner` with an RS256 public key, key id `nrlais-dev-1`, approved.
   * Registry database: a login `oan_land_reader` with `SELECT` on `oan_land_enrichment_candidates` only.
   * NRLAIS: the host and API key from the registry's `narlis_integration` row. Set
     `LAND_SVC_NRLAIS_BASE_URL` in oan-helm `environments/dev/values/oan-nrlais-integration.yaml` to `<host_url>/pub-api/v1` (see the README's
     *Endpoints*: never the row's `end_point_url`).
4. **The Secret**: add the keys to the starter Secret, keeping `POSTGRES_PASSWORD` (the database was created
   with it) and `LAND_SVC_LOOKUP_API_KEY` (the registry's `OAN_LAND_LOOKUP_API_KEY` must match it):

   ```bash
   kubectl -n farmer-services get secret oan-land-api-integration -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d > pg
   kubectl -n farmer-services get secret oan-land-api-integration -o jsonpath='{.data.LAND_SVC_LOOKUP_API_KEY}' | base64 -d > lookup
   kubectl create secret generic oan-land-api-integration -n farmer-services \
     --from-file=POSTGRES_PASSWORD=pg \
     --from-file=LAND_SVC_LOOKUP_API_KEY=lookup \
     --from-literal=LAND_SVC_NRLAIS_API_KEY='<NRLAIS api_key>' \
     --from-literal=LAND_SVC_ODOO_DATABASE_URL='postgresql://oan_land_reader:<password>@<registry db host>:5432/farmer_registry_db' \
     --from-literal=LAND_SVC_KEYCLOAK_CLIENT_SECRET='<nrlais-reader secret>' \
     --from-file=LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM=nrlais-land.key \
     --dry-run=client -o yaml | kubectl apply -f -
   rm -f pg lookup
   ```

   Optional: `LAND_SVC_APPROVER_CLIENT_SECRET`, with `LAND_SVC_APPROVER_ENABLED: "true"` in
   oan-helm `environments/dev/values/oan-nrlais-integration.yaml`. The approver must never be on in two services at once.

## Checking a deploy

```bash
kubectl get pods -n farmer-services -l app.kubernetes.io/instance=oan-land-api-integration -o wide
kubectl logs -n farmer-services deploy/oan-land-api-integration-worker --tail=50
kubectl port-forward -n farmer-services svc/oan-land-api-integration-api 8080:8000   # http://localhost:8080
```

One-off CLI commands (what `k8s-cli-job.yaml` did) run in the worker:

```bash
kubectl -n farmer-services exec deploy/oan-land-api-integration-worker -- python main.py preview --limit 20
kubectl -n farmer-services exec deploy/oan-land-api-integration-worker -- python main.py status
kubectl -n farmer-services exec deploy/oan-land-api-integration-worker -- celery -A celery_app.app call land.enqueue
```

`Worker boot check failed` / `Missing required env vars: ...` in the worker log names what is still missing
from the Secret or from oan-helm `environments/dev/values/oan-nrlais-integration.yaml`.

## Changing the mapping

Edit [`mapping.yaml`](../mapping.yaml) and merge to `develop`: the release's mapping ConfigMap changes and the
pods that read it roll. No image change is needed.
