#!/bin/zsh
# Throwaway Fleet on a GitHub macOS runner for the catalog-PR host cycle (soak/prhost.py darwin, phase 5 step 2).
#
#   prserver.sh up <fleet binary> <fleetctl binary>   MySQL + Redis (brew), a self-signed TLS cert, the local FMA origin
#                                                      (origin.py, empty until prhost.py publishes a PR's manifest),
#                                                      Fleet --dev --dev_license on https://localhost:8443, an admin, a
#                                                      "pr-checks" fleet; writes state/env (sourced by the workflow)
#   prserver.sh enroll                                 fleetd (fleetctl package, pinned to the cert) into that fleet
#
# Everything lives and dies with the runner: nothing here talks to qa.fleetdm.com.
set -e
HERE=${0:A:h}
ST=$HERE/state; mkdir -p $ST
PORT=8443; ORIGIN_PORT=8197
URL=https://localhost:$PORT

case $1 in
up)
  FLEET=$2; CTL=$3
  brew services start mysql@8.0 >/dev/null; brew services start redis >/dev/null
  MYSQL=$(brew --prefix mysql@8.0)/bin/mysql
  for i in {1..60}; do $MYSQL -uroot -e "select 1" >/dev/null 2>&1 && break; sleep 2; done
  $MYSQL -uroot -e "create database if not exists fleet character set utf8mb4;
    create user if not exists 'fleet'@'localhost' identified by 'insecure'; grant all on fleet.* to 'fleet'@'localhost';"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" -keyout $ST/key.pem -out $ST/cert.pem 2>/dev/null
  openssl rand -hex 32 > $ST/privkey
  COMMON=(--mysql_address 127.0.0.1:3306 --mysql_database fleet --mysql_username fleet --mysql_password insecure)
  $FLEET prepare db --dev "${COMMON[@]}" > $ST/prepare.log 2>&1
  mkdir -p $ST/origin/catalog
  echo '{"version": 2, "apps": []}' > $ST/origin/catalog/apps.json
  nohup python3 $HERE/origin.py serve $ST/origin $ORIGIN_PORT > $ST/origin.log 2>&1 &
  FLEET_DEV_SKIP_S3_CONFIG=1 FLEET_SERVER_PRIVATE_KEY=$(cat $ST/privkey) \
  FLEET_DEV_MAINTAINED_APPS_BASE_URL=http://127.0.0.1:$ORIGIN_PORT \
  FLEET_DEV_MAINTAINED_APPS_FALLBACK_BASE_URL=http://127.0.0.1:$ORIGIN_PORT \
  FLEET_VULNERABILITIES_DISABLE_DATA_SYNC=true FLEET_VULNERABILITIES_DATABASES_PATH=$ST/vulndb \
  FLEET_OSQUERY_STATUS_LOG_FILE=$ST/osq-status.log FLEET_OSQUERY_RESULT_LOG_FILE=$ST/osq-result.log \
  nohup $FLEET serve --dev --dev_license --logging_debug --server_address 0.0.0.0:$PORT \
    --server_cert $ST/cert.pem --server_key $ST/key.pem \
    "${COMMON[@]}" --redis_address localhost:6379 > $ST/server.log 2>&1 &
  for i in {1..90}; do curl -s --cacert $ST/cert.pem -o /dev/null -w '%{http_code}' $URL/healthz | grep -q 200 && break; sleep 2; done
  curl -sf --cacert $ST/cert.pem $URL/healthz >/dev/null || { tail -30 $ST/server.log; exit 1; }
  PW="Qa-$(openssl rand -hex 10)!"
  $CTL config set --config $ST/ctl.yml --address $URL --rootca $ST/cert.pem >/dev/null
  $CTL setup --config $ST/ctl.yml --email pr-checks@example.com --name "PR checks" --password "$PW" --org-name pr-checks >/dev/null
  TOKEN=$(awk '/token:/{print $2}' $ST/ctl.yml)
  api() { curl -sf --cacert $ST/cert.pem -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' "$@"; }
  FID=$(api -X POST $URL/api/latest/fleet/fleets -d '{"name":"pr-checks"}' | python3 -c 'import json,sys;d=json.load(sys.stdin);print((d.get("fleet") or d.get("team"))["id"])')
  SECRET=$(api $URL/api/latest/fleet/fleets/$FID/secrets | python3 -c 'import json,sys;print(json.load(sys.stdin)["secrets"][0]["secret"])')
  # the workflow masks the token and secret before sourcing this (add-mask), so they never reach the log
  { echo "PR_FLEET_ID=$FID"; echo "PR_TOKEN=$TOKEN"; echo "PR_ENROLL_SECRET=$SECRET"; } > $ST/env
  echo "up: $URL ($(curl -s --cacert $ST/cert.pem $URL/version | python3 -c 'import json,sys;v=json.load(sys.stdin);print(v["version"], v["revision"][:10])')), fleet $FID"
  ;;
enroll)
  source $ST/env
  npm i -g -s fleetctl
  fleetctl package --type=pkg --fleet-url=$URL --enroll-secret="$PR_ENROLL_SECRET" --fleet-certificate=$ST/cert.pem \
    --enable-scripts --fleet-desktop --host-identifier=instance --disable-open-folder --outfile "$ST/fleetd.pkg" >/dev/null
  sudo installer -pkg "$ST/fleetd.pkg" -target / >/dev/null
  for i in {1..60}; do
    H=$(curl -s --cacert $ST/cert.pem -H "Authorization: Bearer $PR_TOKEN" "$URL/api/latest/fleet/hosts?fleet_id=$PR_FLEET_ID" \
        | python3 -c 'import json,sys;h=json.load(sys.stdin).get("hosts") or [];print(h[0]["id"] if h else "")')
    [[ -n $H ]] && { echo $H; exit 0; }
    sleep 10
  done
  echo "fleetd didn't enroll within 10 min" >&2; exit 1
  ;;
*) echo "usage: prserver.sh up <fleet> <fleetctl> | enroll"; exit 1 ;;
esac
