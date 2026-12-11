#!/bin/sh
# Connect this service to the local Gen2 registry (farmer-upstream-*). Safe to run again.
#
#  * Keycloak: nrlais-reader may read change requests; nrlais-approver approves this
#    service's own ones (the registry's approval rules already name it).
#  * Registry DB: a login, oan_land_reader, that may only read the land view.
#  * Partner Management: partner nrlais-land-partner with this service's public key.
#  * Registry Partner API: restarted with the approval engine settings it lacks.
#
# Settings and secrets go into .env, which git ignores. Local stack only.
set -eu
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."
umask 077
value() { sed -n "s/^$1=//p" .env 2>/dev/null | head -1; }
keep() { v=$(value "$1"); echo "${v:-$(openssl rand -hex 24)}"; }

reader_secret=$(keep LAND_SVC_KEYCLOAK_CLIENT_SECRET)
approver_secret=$(keep LAND_SVC_APPROVER_CLIENT_SECRET)
db_password=$(keep LAND_SVC_ODOO_PGPASSWORD)
nrlais_key=$(keep LAND_SVC_NRLAIS_API_KEY)
lookup_key=$(keep LAND_SVC_LOOKUP_API_KEY)
nrlais_url=$(value LAND_SVC_NRLAIS_BASE_URL)
max_attempts=$(value LAND_SVC_MAX_ATTEMPTS)
http_retries=$(value LAND_SVC_HTTP_RETRIES)
kid=$(value LAND_SVC_PARTNER_SIGNING_KID)
pem=$(value LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM)
if [ -z "$pem" ]; then
    pem=$(openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 2>/dev/null | awk '{printf "%s\\n", $0}')
    kid=nrlais-local-$(openssl rand -hex 4)
fi

cat > .env <<ENV
COMPOSE_FILE=docker-compose.yml;docker-compose.gen2.yml
LAND_SVC_NRLAIS_BASE_URL=${nrlais_url:-http://mock-nrlais:8080/pub-api/v1}
LAND_SVC_NRLAIS_API_KEY=$nrlais_key
LAND_SVC_ODOO_PGHOST=farmer-upstream-postgres
LAND_SVC_ODOO_PGPORT=5432
LAND_SVC_ODOO_PGDATABASE=farmer_registry_db
LAND_SVC_ODOO_PGUSER=oan_land_reader
LAND_SVC_ODOO_PGPASSWORD=$db_password
LAND_SVC_PARTNER_API_URL=http://farmer-upstream-partner-api:8000
LAND_SVC_PARTNER_SENDER_ID=nrlais-land-partner
LAND_SVC_PARTNER_SIGNING_KID=$kid
LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM=$pem
LAND_SVC_STAFF_API_URL=http://farmer-upstream-staff-api:8000
LAND_SVC_KEYCLOAK_TOKEN_URL=http://keycloak:8080/realms/farmer/protocol/openid-connect/token
LAND_SVC_KEYCLOAK_CLIENT_ID=nrlais-reader
LAND_SVC_KEYCLOAK_CLIENT_SECRET=$reader_secret
LAND_SVC_APPROVER_ENABLED=true
LAND_SVC_AWE_URL=http://farmer-upstream-awe:8000
LAND_SVC_APPROVER_TOKEN_URL=http://keycloak:8080/realms/farmer/protocol/openid-connect/token
LAND_SVC_APPROVER_CLIENT_ID=nrlais-approver
LAND_SVC_APPROVER_CLIENT_SECRET=$approver_secret
LAND_SVC_LOOKUP_API_KEY=$lookup_key
# tries per land before it is given up as 'dead', and quick tries of each NRLAIS call
LAND_SVC_MAX_ATTEMPTS=${max_attempts:-4}
LAND_SVC_HTTP_RETRIES=${http_retries:-3}
# local pace: look for work every 2 minutes, retry a waiting farmer after 1
LAND_SVC_ENQUEUE_SCHEDULE_SECONDS=120
LAND_SVC_APPROVALS_SCHEDULE_SECONDS=20
LAND_SVC_DEFERRED_BACKOFF_SECONDS=60
LAND_SVC_WORKER_CONCURRENCY=2
ENV
echo "wrote .env"

docker exec -e READER="$reader_secret" -e APPROVER="$approver_secret" farmer-upstream-keycloak sh -ec '
    kc="/opt/keycloak/bin/kcadm.sh"; cfg="--config /tmp/kc-nrlais.cfg"
    $kc config credentials --server http://localhost:8080 --realm master $cfg \
        --user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null 2>&1
    client() {
        id=$($kc get clients -r farmer -q clientId="$1" --fields id --format csv --noquotes $cfg)
        if [ -z "$id" ]; then
            $kc create clients -r farmer $cfg -s clientId="$1" -s enabled=true -s publicClient=false \
                -s serviceAccountsEnabled=true -s standardFlowEnabled=false \
                -s directAccessGrantsEnabled=false -s secret="$2" >/dev/null 2>&1
        else
            $kc update "clients/$id" -r farmer $cfg -s secret="$2" >/dev/null
        fi
        user=$($kc get users -r farmer -q username="service-account-$1" --fields id --format csv --noquotes $cfg)
        $kc update "users/$user" -r farmer $cfg -s firstName=NRLAIS -s lastName="$3"
        echo "keycloak: $1 ready"
    }
    client nrlais-reader "$READER" Reader
    $kc add-roles -r farmer $cfg --uusername service-account-nrlais-reader \
        --cclientid farmer-registry-staff-portal --rolename "Data Supervisor"
    client nrlais-approver "$APPROVER" Approver
    rm -f /tmp/kc-nrlais.cfg'

docker exec -i farmer-upstream-postgres psql -U postgres -d farmer_registry_db -q -v ON_ERROR_STOP=1 <<SQL
DO \$\$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oan_land_reader') THEN
        CREATE ROLE oan_land_reader LOGIN;
    END IF;
END \$\$;
ALTER ROLE oan_land_reader PASSWORD '$db_password';
GRANT CONNECT ON DATABASE farmer_registry_db TO oan_land_reader;
GRANT USAGE ON SCHEMA public TO oan_land_reader;
GRANT SELECT ON oan_land_enrichment_candidates TO oan_land_reader;
SQL
echo "registry database: oan_land_reader may read the land view"

public=$(printf '%b' "$pem" | openssl pkey -pubout)
docker exec -i -e KID="$kid" -e PUBLIC="$public" farmer-upstream-partner-api python - <<'PY'
import os
import httpx

E = os.environ
P = "REGISTRY_PARTNER_API_PARTNER_MGMT_ADMIN_"
partner, kid = "nrlais-land-partner", E["KID"]
token = httpx.post(E[P + "TOKEN_URL"], data={
    "grant_type": "client_credentials", "client_id": E[P + "CLIENT_ID"],
    "client_secret": E[P + "CLIENT_SECRET"]}).raise_for_status().json()["access_token"]
pm = httpx.Client(base_url=E[P + "API_URL"], headers={"Authorization": f"Bearer {token}"}, timeout=30)
known = pm.get(f"/partners/{partner}").status_code == 200
active = known and any(k["kid"] == kid and k["status"] == "active"
                       for k in (lambda b: b if isinstance(b, list) else b.get("keys", []))(
                           pm.get(f"/partners/{partner}/keys").json()))
if not active:
    body = {"partner_id": partner, "description": "oan_narlis_integration_gen2, local stack",
            "keys": [{"kid": kid, "algorithm": "RS256", "public_key": E["PUBLIC"]}]}
    if not known:
        body.update(name="NRLAIS land service", org_name="NRLAIS")
    made = pm.post("/partners/requests/" + ("key-update" if known else "onboarding"), json=body)
    made.raise_for_status()
    pm.post(f"/partners/requests/{made.json()['id']}/approve",
            json={"notes": "local stack"}).raise_for_status()
print(f"partner management: {partner} signs with {kid}")
PY

# The DCI message format, on top of the image the stack already has. Rebuilding it in full
# needs database columns this stack's registry does not have yet.
image=farmer-upstream-trial/partner-api:rc544-coss
src=${FARMER_REGISTRY_SRC:-../farmer-registry}/farmer-extension/src/openg2p_registry_farmer_extension
docker build -q -t "$image-dci" -f local/registry-partner-api.Dockerfile --build-arg BASE="$image" "$src" >/dev/null
docker exec -i farmer-upstream-postgres psql -U postgres -d farmer_registry_db -q -v ON_ERROR_STOP=1 \
    < "$src/meta_data/site-configuration/63_nrlais_ingestion.sql"
echo "registry: NRLAIS messages are DCI-shaped"

from_worker() { docker exec farmer-upstream-celery-worker printenv "REGISTRY_CELERY_WORKERS_AWE_$1"; }
AWE_CALLBACK_SECRET_ID=$(from_worker CALLBACK_SECRET_ID); export AWE_CALLBACK_SECRET_ID
AWE_CLIENT_ID=$(from_worker CLIENT_ID); export AWE_CLIENT_ID
AWE_CLIENT_SECRET=$(from_worker CLIENT_SECRET); export AWE_CLIENT_SECRET
stack=$(docker inspect farmer-upstream-partner-api \
    --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' | cut -d, -f1)
override=$(pwd -W 2>/dev/null || pwd)/local/registry-partner-api.override.yml
docker compose --project-directory "$(dirname "$(echo "$stack" | tr '\\' /)")" -f "$stack" -f "$override" \
    up -d --no-deps --no-build farmer-registry-partner-api
echo "Done. Start with: docker compose up -d --build"
