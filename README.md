# land-api-service

NRLAIS land-record enrichment as a standalone Celery service. It calls the
NRLAIS public API (`GET /v1/parcel-data`, `data-depth=3`), writes the results
**directly into the registry database**, and keeps its own state — queue,
retries and a failure ledger — in a **database of its own**.

It replaces `fetch_land_records()` in
draft_import_records.py
(the `NRLIS Integration` `ir.cron`), which walks the same records one at a time
inside an Odoo cron with no rate limiting, no retries, no adjudication-ID
fallback and no record of what failed.

```
                    ┌──────────── control DB (this service owns it) ────────────┐
                    │  land_lookup_queue    one row per land_id + its state      │
                    │  land_lookup_failure  one row per failed LAND RECORD       │
                    │  land_lookup_run_log  one row per enqueue / drain run      │
                    └───────────────────────────────────────────────────────────┘
                              ▲                                   ▲
  registry DB ──► land.enqueue ──► queue ──► land.drain ──► NRLAIS API
  (what is                (Beat, hourly)     (workers, pull)      │
   still pending)                                                 ▼
                                                    registry DB (results)
```

## Flow

1. **`land.enqueue`** (Beat, hourly) reads the registry for land records with a
   non-empty `land_id` and `integration_status` NULL or `'invalid'`, groups them
   by `land_id`, and upserts each into `land_lookup_queue`. A land_id is queued
   at **priority 0 when any of its records was never attempted** and priority 1
   when they are all retries of a previous `invalid`, so **untouched records are
   always looked up first**. Re-running it is a no-op; it never resets a backoff
   or resurrects a row you deliberately left invalid.
2. **`land.drain`** (workers) claims a batch (`FOR UPDATE SKIP LOCKED`, priority
   order), processes it, and re-dispatches itself while work remains. Workers
   pull from the queue table rather than receiving land_ids in the message, so a
   duplicate delivery finds nothing to claim and exits.
3. **Two requests per land ID.** `land_id` may hold either a **UPID** or an
   **adjudication ID**, and `/v1/parcel-data` accepts exactly one identifier per
   call (spec §5.1), so each land_id is tried as `?upid=…` first and, on 404, as
   `?adjudication-id=…`. The queue is keyed by land_id, so records sharing one
   cost a single lookup.
4. **`land.reclaim_stuck`** (Beat, 5-minutely) returns rows claimed by a worker
   that died back to `pending`.

| Outcome | API result | Land record | Queue row | Failure ledger |
|---|---|---|---|---|
| matched | 200 with `parcel` | `valid` + parcel fields | `valid` (+ `matched_by`) | resolved |
| not found | 404 on **both** identifiers | `invalid` | `invalid` | `not_found` |
| ambiguous | 400 on `adjudication-id` (>1 parcel) | `invalid` | `invalid` | `ambiguous_adjudication_id` |
| transient | timeout, 5xx, 429 | **untouched** — stays pending | back to `pending` with backoff, `dead` after `MAX_ATTEMPTS` | `http_error` |
| partial | parcel found, geometry missing/unparseable | `valid`, geometry left alone | `valid` | `missing_geometry` / `geometry_error` |
| auth | 401 / 403 | untouched | retried, attempt refunded | — (a bad key is a deployment fault, not a data fault; it shows up in `queue.last_error`) |

## Message to the Gen2 registry

One signed message per farmer, posted to the Partner API
(`/partner/ingest_data?data_model=NRLAIS_LAND_UPDATE`) as a DCI-shaped envelope.
The registry takes exactly one record per message and turns it into one change request:

```json
{
  "signature": "<RS256 JWT over the message id and the SHA-256 of message>",
  "header": {"message_id": "…", "sender_id": "nrlais-land-partner", "signature_algorithm": "RS256"},
  "message": {"search_response": [{"data": {
    "reg_type": "Farmer", "reg_record_type": "Farmer",
    "reg_records": [{
      "farmer_internal_record_id": "…", "section_id": "farmer_lands",
      "rows": [{"internal_record_id": "…", "land_size": 18250.5, "nrlais_status": "valid"}]
    }]
  }}]}
}
```

The earlier format (`header.signature` and `message.payload`) is refused by the registry.

Lands of a farmer form that is still draft or awaiting approval are looked up too, when they
have a land ID, size and unit. The registry saves those values on the form and answers with
`intake-form:<submission id>`: there is no change request to wait for. Deploy this service
before a registry that lists such lands.

To test locally, `local/test_lands.sql` adds lands that match the mock's `TEST-*` parcels.

## Failure ledger

`land_lookup_failure` is keyed on the **land record**, so every failure carries
who it belongs to and is readable without joining back into the registry:

| column | |
|---|---|
| `farmer_id` | `res_partner.farmer_id`, when the deployment has it |
| `partner_id` | the owning partner |
| `land_id` | the id that was looked up |
| `land_record_id` | `g2p_land_information.id` |
| `reason_code` | `not_found`, `ambiguous_adjudication_id`, `http_error`, `geometry_error`, `missing_geometry`, `write_error` |
| `reason` | the API's own error text, or the exception |
| `identifier` / `http_status` | which of upid/adjudication-id failed, and how |
| `record_state` | what happened to the record: `invalid`, `unchanged`, `valid_partial`, `dead` |
| `attempts`, `first_failed_at`, `last_failed_at`, `resolved_at` | |

Re-failing the same record bumps `attempts` instead of duplicating the row, and
a record that later succeeds gets `resolved_at` set. `land_lookup_open_failures`
is the unresolved view.

```bash
python main.py failures --reason not_found
python main.py failures --csv failures.csv    # farmer_id, partner_id, land_id, reason, ...
```

## Data points — [mapping.yaml](mapping.yaml)

**The list of data points is the only thing taken from the Gen1 Odoo module.**
Everything else — table names, column names, status values, units, the mapping
itself — is declared in `mapping.yaml` and mounted as a ConfigMap, so changing
where a parcel field lands is a config edit, not a code change. No line of that
Odoo module's implementation is carried over.

| API field (depth 3) | Written to | transform |
|---|---|---|
| `parcel.geometryWkt` | `g2p_land_information.polygon_data` | `coordinates` — `[[lat, lng], …]` |
| `parcel.parcelArea` | `g2p_land_information.total_land_area` | `number`, `unit: ha` |
| `parcel.landUse` | `g2p_land_information.current_land_use` | `text` |
| centroid of the geometry | `res_partner.partner_latitude` / `partner_longitude` | `coordinate` |
| `parcel.rights[0].party.isorphan` | `res_partner.is_orphan` | `yes_no` |
| — | `g2p_land_information.integration_status` = `valid_status` | |

`source` is a dotted path into the parcel payload (numeric segments index
lists), so adding a field NRLAIS returns is two lines of YAML. An absent or
unparseable source never blanks an existing column — it is logged in the failure
ledger instead. Depth 3 is what makes `geometryWkt` and `rights` available
(depth ≥ 2) along with `restrictions` (depth 3); `restrictions`, `titleDeedNo`,
the owner summaries and mortgage data have no registry column today and are not
mapped.

**Check `unit:` on `parcelArea` before the first real run.** The spec documents
it in **square meters**, but the Odoo column is *Area In Hectare* and the
existing cron assigns it unchanged. `ha` (shipped) preserves current behaviour;
`m2` divides by 10,000. Confirm against a known parcel.

### What is *not* taken from the Gen1 Odoo module

The Odoo module is a reference for the data points and nothing else. This
service does not reuse its approach anywhere:

| `fetch_land_records()` | here |
|---|---|
| Odoo ORM inside an `ir.cron` | direct SQL, no Odoo runtime |
| config read from the `narlis.integration` model | env vars + `mapping.yaml` |
| one HTTP request per land record | one per distinct `land_id`, queued and deduplicated |
| UPID lookup only | UPID, then adjudication ID on 404 |
| any exception ⇒ record marked `invalid` | transient errors leave the record pending and retry with backoff |
| failures leave no trace | every failure recorded with farmer, partner, land id and reason |
| no rate limiting | fleet-wide weight budget shared through Redis |
| stores raw `geometryWkt` — which `action_open_map_view` cannot `literal_eval`, so the map never renders | stores `[[lat, lng], …]`, handling both Adindan UTM 37N and WGS84 |
| `is_orphan` set via `.lower()` on the raw value — crashes on a JSON boolean | normalised to the `yes`/`no` selection values |

## Endpoints — spec V1.2, not the old API

`fetch_land_records()` targets the **pre-V1.2 API**: it builds
`host_url + end_point_url` from the `narlis.integration` row and sends
`?version=v1&upid=…&data-depth=3`. Spec V1.2 versions **by path** and lists no
`version` parameter at all, so that request shape is obsolete — copying
`end_point_url` from that row forward would point this service at the old
endpoint.

| | V1.2 (this service) | old API (the Gen1 Odoo module) |
|---|---|---|
| base path | `/pub-api/v1` — or `/v1` where the gateway maps `/pub-api` itself | `end_point_url` from the DB row |
| version | in the path | `?version=v1` query parameter |
| endpoint | `GET /v1/parcel-data` | same name, reached via the configured path |
| identifiers | exactly one of `upid`, `title-deed-no`, `adjudication-id`, `national-id` | `upid` only |
| depth | `data-depth` 1–3 | `data-depth` |
| auth | `api-key` header | `api-key` header |

A key is licensed for particular lookups (spec §3), so a deployment may accept
`upid` but reject `adjudication-id` with 401. That is not fatal: the client drops
the rejected identifier, logs it once, and carries on with the rest — the
affected land IDs land in the ledger as `not_found` with reason
"adjudication-id lookup not permitted by this API key". A 401 on the *first*
identifier still aborts the run, because that means the key itself is bad. Set
`LAND_SVC_IDENTIFIERS=upid` to skip the rejected call entirely and halve the
request weight.

So `LAND_SVC_NRLAIS_BASE_URL` is `https://<host>/pub-api/v1` and
`LAND_SVC_NRLAIS_PARCEL_PATH` is `/parcel-data`. Startup refuses a base URL
carrying a query string (the old `?version=` shape) or one that already ends in
the endpoint path, and warns when it does not end in a version segment.

The other V1.2 endpoints — `/v1/attachment-data`, `/v1/mortgage-data`,
`/v1/batch-parcel-export` (+ `/{jobId}` and `/v1/file-stream/{jobId}`) — are not
used. Batch export is the documented way to resolve an adjudication ID that
matches several parcels, which is the one case this service records as
`ambiguous_adjudication_id` rather than resolving.

## Operator UI

`ROLE=api` serves a dashboard and a JSON API from the same image — FastAPI plus
one self-contained `static/index.html`, so no second tech stack, no build
step, no node.

```bash
kubectl -n land-api port-forward svc/land-api-ui 8080:80    # then http://localhost:8080
```

| | |
|---|---|
| KPI cards | matched, not found, pending (+ in flight), gave up, last hour, processed — with the match rate and how many land records were enriched |
| Progress bar | every queue state, proportional, with counts |
| Coverage by prefix | which land-ID prefixes NRLAIS actually resolves — the AM/DD-vs-AM/CC question at a glance |
| Open failures | count per reason, and a filter for each |
| Table | land ID, when first requested, when last updated, status, **matched by** (upid / adjudication-id), land records, farmer, failure reason, retry |
| Search | land ID, farmer ID or partner ID |
| Retry | per row, or bulk for every `invalid` + `dead` |

Endpoints: `GET /api/stats`, `GET /api/records`, `GET /api/prefixes`,
`POST /api/records/{id}/retry`, `POST /api/retry`, `GET /healthz` `/readyz`.
A retry only sets a queue row back to `pending`; the workers pick it up on
their next claim, so the UI never calls NRLAIS itself.

## Woreda scope

`LAND_SVC_WOREDA` narrows the whole service — enqueue *and* enrichment — to
specific woredas. Empty (the default) means every woreda.

```yaml
LAND_SVC_WOREDA: "ET040505,ET040506"   # codes, or names: "Cheliya,Dendi"
```

How a land record resolves to a woreda is declared in `mapping.yaml`, so it is
config rather than code:

```yaml
woreda:
  source: partner        # res_partner.woreda -> g2p_woreda
  # source: kebele       # g2p_land_information.land_kebele -> g2p_kebele -> g2p_woreda
  match_columns: [code, name]
```

The scope applies to both queries that touch the registry: which land IDs get
queued, and which land records a matched parcel is written to — so a land_id
shared across woredas never drags in records outside the scope.

## Analytics — why the dashboard is fast

Aggregating ~1M queue rows on every page load is seconds of database work every
15 seconds. Instead `land.refresh_analytics` (Beat, every
`LAND_SVC_ANALYTICS_SCHEDULE_SECONDS`, default 120) computes one payload and
stores it in `land_lookup_analytics`; `GET /api/stats` is then a single indexed
row read, and the prefix table travels in the same payload rather than costing
a second aggregate.

- A snapshot older than `LAND_SVC_ANALYTICS_MAX_AGE_SECONDS` (default 900) is
  recomputed on demand, so the page still works if Beat is down.
- `?fresh=1` forces a recompute. The UI uses it right after a retry, so the KPIs
  move immediately instead of waiting for the next Beat cycle.
- `GET /api/history` returns recent snapshots — progress over time, for free.
- `python main.py analytics` refreshes it by hand.

Only `LAND_SVC_ANALYTICS_KEEP` (200) snapshots are retained.

## Rate limiting

NRLAIS bills per API key by request **weight**: a `parcel-data` call weighs its
`data-depth`, so a depth-3 lookup costs 3 and a UPID miss plus adjudication-ID
retry costs 6. `LAND_SVC_RATE_LIMIT_WEIGHT_PER_MINUTE` is enforced across the
**whole worker fleet** through a Redis fixed-window counter, so adding replicas
raises throughput only up to the key's budget and never past it. A worker that
finds no headroom within `LAND_SVC_RATE_LIMIT_MAX_WAIT` returns the land_id to
the queue instead of holding the slot, and the attempt is refunded. 429/503
honour `Retry-After`.

## Running it

### Initialize the local database only

The control database can stay Docker-managed while remaining directly
accessible to DBeaver and other projects on the host. Its data persists in the
`control-db-data` Docker volume, and Compose publishes PostgreSQL on port
`55432` by default:

```bash
cp .env.example .env
docker compose up -d control-db
docker compose run --rm cli init-db
```

Connection settings for host-side clients:

| setting | value |
|---|---|
| host | `localhost` |
| port | `55432` (or `LAND_SVC_CONTROL_HOST_PORT`) |
| database | `land_api_service_db` |
| user | `postgres` |
| password | `postgres` |

Use `postgresql://postgres:postgres@localhost:55432/land_api_service_db` from
another host-side project. Do not use that address from another container;
containers on this Compose network use
`postgresql://postgres:postgres@control-db:5432/land_api_service_db` instead.

The database-only startup does not require NRLAIS or Odoo credentials. Those
are required before starting the worker and Beat services.

### Run the service

```bash
cp .env.example .env      # NRLAIS key + URL, control DB, registry DB
docker compose up --build                    # redis + control-db + worker + beat
docker compose up --build --scale worker=3   # more lookup capacity
docker compose run --rm cli status
```

Without containers:

```bash
pip install -r requirements.txt
python main.py init-db                 # create the control DB + tables
python main.py preview --limit 50      # dry run: fetch, report, write nothing
python main.py enqueue                 # refresh the queue from the registry
python main.py run --limit 500         # claim + process here, no broker needed
python main.py status                  # queue and open-failure counts
python main.py requeue                 # invalid + dead -> pending
celery -A celery_app.app worker -Q land.lookup,land.control
celery -A celery_app.app beat
```

`preview` and `run --limit` are the safe way to try a new deployment: `preview`
writes to neither database, and `run` needs no broker.

## Deploying to Kubernetes

**Dev and staging (`farmer-services`)**: deployed by Jenkins with the oan-helm chart
[`oan-nrlais-integration`](https://github.com/Centre-for-Open-Societal-Systems/oan-helm/tree/main/charts/oan-nrlais-integration)
and each environment's values in oan-helm: `develop` publishes and deploys dev; a merge into `staging` deploys the
image develop built from the same tree to staging (QA). See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). The manifests below are the earlier
hand-applied deployment.

`k8s.yaml` ships its own Redis, a ConfigMap, the worker Deployment and one Beat.
`ROLE` selects `worker | beat | cli` from one image.

Both databases are on **your-db-host**, reached as `postgres` with the existing
`land-api-db` secret (key `postgres-password`):

| database | role |
|---|---|
| `registry_db` | the registry — read for pending land records, written with results |
| `land_api_service_db` | the service's own queue, failure ledger and run log |

Same server, separate database: no service table is ever added to the Odoo
schema, and `land_api_service_db` is created on first boot because `postgres`
has `CREATEDB`.

```bash
docker push your-registry/land-api-service:v1        # and :latest

# 1. the NRLAIS host + key live in the Odoo narlis_integration row.
#    Take the HOST and the KEY only -- see "Endpoints" above: end_point_url is
#    the old API's path and must not be reused.
psql -h your-db-host -U postgres -d registry_db \
  -c "SELECT host_url, end_point_url, api_key FROM narlis_integration LIMIT 1;"

# 2. put the key in a secret, the host in the ConfigMap
kubectl -n land-api create secret generic nrlais-api --from-literal=api-key='<api_key>'
kubectl -n land-api create configmap land-api-mapping --from-file=mapping.yaml
#    set LAND_SVC_NRLAIS_BASE_URL in k8s.yaml to "<host_url>/pub-api/v1"
#    (or "<host_url>/v1" if the gateway already maps /pub-api) and leave
#    LAND_SVC_NRLAIS_PARCEL_PATH at /parcel-data

# 3. dry run first -- writes to neither database
kubectl -n land-api apply -f k8s.yaml
kubectl -n land-api delete job land-api-cli --ignore-not-found
kubectl -n land-api apply -f k8s-cli-job.yaml
kubectl -n land-api logs job/land-api-cli -f

# 4. once the dry run looks right, the workers are already running; Beat
#    enqueues within the hour, or kick it now:
kubectl -n land-api exec deploy/land-api-worker -- \
  celery -A celery_app.app call land.enqueue
kubectl -n land-api logs -l app=land-api-worker -f --tail=50
```

To change the data-point mapping later: edit `mapping.yaml`, recreate the
`land-api-mapping` ConfigMap and restart the two Deployments — no image rebuild.

`k8s-cli-job.yaml` is the one-off runner — edit its `args` for `status`,
`failures`, `enqueue` or `requeue`. Adding worker replicas raises availability,
not throughput: the Redis weight pacer holds the fleet to one API-key budget.

If you point the control DB at a server whose user lacks `CREATEDB`, create
`land_api_service_db` by hand and set `LAND_SVC_CONTROL_AUTO_CREATE=false`.

Tests: see [tests/README.md](tests/README.md) — two end-to-end suites over a
throwaway Postgres, Redis and a stub NRLAIS server.

## Notes

- The two databases are never in one transaction, so the design is
  at-least-once: a task that dies between writing the registry and marking the
  queue is redelivered and redoes the same idempotent UPDATE.
- Once this is live, disable the Odoo-side cron (`NRLIS Integration` in
  land_integration_scheduled_action.xml)
  so the two do not fight over `integration_status`.
