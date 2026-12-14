#!/usr/bin/env bash
# End-to-end isolated Compose drill: build, direct migration CLI, SMTP auth and
# no-auth STARTTLS, resume, export, scale, failover, and full restore.
#
# Safety contract:
# * always creates a fresh private directory with mktemp under /var/tmp;
# * rejects positional paths, existing projects, volumes, networks and images;
# * runs Docker/Compose with a minimal explicit environment and unique -p;
# * overrides ports to 127.0.0.1 only in the drill overlay;
# * cleans only this run's Compose resources and image tags;
# * never leaves synthetic secrets, private keys, dumps or raw mail captures.
set -euo pipefail
umask 077

if (( $# != 0 )); then
  printf 'refusing positional paths; this script always creates a fresh /var/tmp directory\n' >&2
  exit 64
fi

for command_name in docker python3 openssl rsync sha256sum realpath; do
  command -v "$command_name" >/dev/null || {
    printf 'required command missing: %s\n' "$command_name" >&2
    exit 69
  }
done

SAFE_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
DOCKER_BIN=$(command -v docker)
ROOT=$(mktemp -d /var/tmp/file-upload-compose-drill.XXXXXX)
ROOT_REAL=$(realpath -e "$ROOT")
case "$ROOT_REAL" in
  /var/tmp/file-upload-compose-drill.*) ;;
  *) printf 'unsafe mktemp result: %s\n' "$ROOT_REAL" >&2; exit 64 ;;
esac
[[ -d "$ROOT" && ! -L "$ROOT" && -O "$ROOT" ]] || {
  printf 'drill root is not a private owned directory\n' >&2
  exit 64
}

cleanup_preflight() {
  local status=$?
  trap - EXIT
  set +e
  if [[ -n "${ROOT:-}" && -d "$ROOT" && ! -L "$ROOT" && -O "$ROOT" ]]; then
    rm -rf -- "$ROOT"
  fi
  exit "$status"
}
# Before every ownership preflight passes, the only cleanup permitted is the
# empty directory created by this invocation. Never call Docker here.
trap cleanup_preflight EXIT

chmod 700 "$ROOT"
mkdir -m 700 "$ROOT"/{src,evidence,secrets,state,restore-state,drill-certs,home,docker-config,runtime,tmp,migration-cli,security-tests}
REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SRC="$ROOT/src"
EVIDENCE="$ROOT/evidence"
ENV_FILE="$ROOT/secrets/drill.env"
APP_SECRET="$ROOT/secrets/app.secret"
RESTORE_ENV="$ROOT/secrets/restore.env"
ARCHIVE_HELPER="$SRC/tests/deployment/compose_drill_archive.py"
RUN_ID="$(date -u +%Y%m%d%H%M%S)-$(openssl rand -hex 4)-$$"
PROJECT="fusdrill-$RUN_ID"
RESTORE_PROJECT="fusdrillrestore-$RUN_ID"
IMAGE_SUFFIX="drill-$RUN_ID"
BACKEND_IMAGE="homework-upload-system-backend:$IMAGE_SUFFIX"
FRONTEND_IMAGE="homework-upload-system-frontend:$IMAGE_SUFFIX"
BACKEND_PY="$REPO_ROOT/backend/.venv/bin/python"
PRIMARY_RESOURCES_OWNED=0
RESTORE_RESOURCES_OWNED=0
IMAGES_OWNED=0

docker_safe() {
  env -i \
    PATH="$SAFE_PATH" \
    HOME="$ROOT/home" \
    DOCKER_CONFIG="$ROOT/docker-config" \
    DOCKER_HOST=unix:///var/run/docker.sock \
    DOCKER_CONTEXT=default \
    XDG_RUNTIME_DIR="$ROOT/runtime" \
    TMPDIR="$ROOT/tmp" \
    COMPOSE_DISABLE_ENV_FILE=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    "$DOCKER_BIN" "$@"
}

pick_port() {
  python3 - "$@" <<'PY'
import socket, sys
excluded = {int(value) for value in sys.argv[1:]}
for _ in range(100):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    if port not in excluded and port not in {5173, 8000}:
        print(port)
        break
else:
    raise SystemExit("could not allocate a host port")
PY
}

FRONTEND_PORT=$(pick_port)
POSTGRES_PORT=$(pick_port "$FRONTEND_PORT")
RESTORE_FRONTEND_PORT=$(pick_port "$FRONTEND_PORT" "$POSTGRES_PORT")
RESTORE_POSTGRES_PORT=$(pick_port "$FRONTEND_PORT" "$POSTGRES_PORT" "$RESTORE_FRONTEND_PORT")

primary() {
  docker_safe compose -p "$PROJECT" --project-directory "$SRC" \
    -f "$SRC/docker-compose.multi.yml" \
    -f "$SRC/tests/deployment/compose_drill.mail.yml" \
    --env-file "$ENV_FILE" "$@"
}
restore() {
  docker_safe compose -p "$RESTORE_PROJECT" --project-directory "$SRC" \
    -f "$SRC/docker-compose.multi.yml" \
    -f "$SRC/tests/deployment/compose_drill.mail.yml" \
    --env-file "$RESTORE_ENV" "$@"
}

assert_project_absent() {
  local project=$1 containers volumes networks
  containers=$(docker_safe ps -aq --filter "label=com.docker.compose.project=$project")
  volumes=$(docker_safe volume ls -q --filter "label=com.docker.compose.project=$project")
  networks=$(docker_safe network ls -q --filter "label=com.docker.compose.project=$project")
  if [[ -n "$containers$volumes$networks" ]]; then
    printf 'Compose project collision detected: %s\n' "$project" >&2
    return 1
  fi
}

assert_images_absent() {
  local image
  for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE"; do
    if docker_safe image inspect "$image" >/dev/null 2>&1; then
      printf 'image tag collision detected: %s\n' "$image" >&2
      return 1
    fi
  done
}

wait_healthy() {
  local compose_fn=$1 service=$2 expected=$3 timeout=${4:-120} i count healthy
  for ((i=0; i<timeout; i++)); do
    count=$("$compose_fn" ps -q "$service" | wc -l)
    healthy=$("$compose_fn" ps --format json "$service" | python3 -c 'import json,sys; print(sum(json.loads(x).get("Health")=="healthy" for x in sys.stdin if x.strip()))')
    [[ "$count" -eq "$expected" && "$healthy" -eq "$expected" ]] && return 0
    sleep 1
  done
  return 1
}

wait_frontend_healthy() {
  local compose_fn=$1 i health
  for ((i=0; i<60; i++)); do
    health=$("$compose_fn" ps --format json frontend | python3 -c 'import json,sys; rows=[json.loads(x) for x in sys.stdin if x.strip()]; print(int(bool(rows) and rows[0].get("Health")=="healthy"))')
    [[ "$health" -eq 1 ]] && return 0
    sleep 1
  done
  return 1
}

# BEGIN FINALIZER_FUNCTIONS
cleanup_resources() {
  local cleanup_status=0 remaining_containers remaining_volumes remaining_networks
  local backend_present=0 frontend_present=0 remove_targets=()
  local primary_containers restore_containers
  local primary_volumes restore_volumes
  local primary_networks restore_networks
  set +e

  # Project deletion is permitted only after this invocation passed preflight
  # and actually reached the corresponding `compose up` step.
  if [[ "$PRIMARY_RESOURCES_OWNED" -eq 1 && -f "$ENV_FILE" ]]; then
    primary down -v --remove-orphans > "$EVIDENCE/cleanup-primary.log" 2>&1
    local primary_status=$?
    [[ "$primary_status" -eq 0 ]] || cleanup_status=1
  fi
  if [[ "$RESTORE_RESOURCES_OWNED" -eq 1 && -f "$RESTORE_ENV" ]]; then
    restore down -v --remove-orphans > "$EVIDENCE/cleanup-restore.log" 2>&1
    local restore_status=$?
    [[ "$restore_status" -eq 0 ]] || cleanup_status=1
  fi

  # Images are deleted only after the build completed and both exact,
  # preflight-absent tags were inspected as this run's build outputs.
  if [[ "$IMAGES_OWNED" -eq 1 ]]; then
    docker_safe image inspect "$BACKEND_IMAGE" >/dev/null 2>&1 && remove_targets+=("$BACKEND_IMAGE")
    docker_safe image inspect "$FRONTEND_IMAGE" >/dev/null 2>&1 && remove_targets+=("$FRONTEND_IMAGE")
    if [[ ${#remove_targets[@]} -gt 0 ]]; then
      docker_safe image rm "${remove_targets[@]}" > "$EVIDENCE/cleanup-images.log" 2>&1
      local image_rm_status=$?
      [[ "$image_rm_status" -eq 0 ]] || cleanup_status=1
    else
      printf 'no owned image tags remained before removal\n' > "$EVIDENCE/cleanup-images.log"
    fi
  fi

  primary_containers=$(docker_safe ps -aq --filter "label=com.docker.compose.project=$PROJECT") || cleanup_status=1
  restore_containers=$(docker_safe ps -aq --filter "label=com.docker.compose.project=$RESTORE_PROJECT") || cleanup_status=1
  primary_volumes=$(docker_safe volume ls -q --filter "label=com.docker.compose.project=$PROJECT") || cleanup_status=1
  restore_volumes=$(docker_safe volume ls -q --filter "label=com.docker.compose.project=$RESTORE_PROJECT") || cleanup_status=1
  primary_networks=$(docker_safe network ls -q --filter "label=com.docker.compose.project=$PROJECT") || cleanup_status=1
  restore_networks=$(docker_safe network ls -q --filter "label=com.docker.compose.project=$RESTORE_PROJECT") || cleanup_status=1
  remaining_containers=$(printf '%s\n%s' "$primary_containers" "$restore_containers")
  remaining_volumes=$(printf '%s\n%s' "$primary_volumes" "$restore_volumes")
  remaining_networks=$(printf '%s\n%s' "$primary_networks" "$restore_networks")

  docker_safe image inspect "$BACKEND_IMAGE" >/dev/null 2>&1 && backend_present=1
  docker_safe image inspect "$FRONTEND_IMAGE" >/dev/null 2>&1 && frontend_present=1
  {
    printf 'containers=%s\nvolumes=%s\nnetworks=%s\n' \
      "$remaining_containers" "$remaining_volumes" "$remaining_networks"
    printf 'image_backend_present=%s\nimage_frontend_present=%s\n' \
      "$backend_present" "$frontend_present"
  } > "$EVIDENCE/cleanup-verification.txt"

  [[ "$cleanup_status" -eq 0 && -z "${remaining_containers//$'\n'/}" && \
     -z "${remaining_volumes//$'\n'/}" && -z "${remaining_networks//$'\n'/}" && \
     "$backend_present" -eq 0 && "$frontend_present" -eq 0 ]]
}

redact_evidence() {
  python3 - "$ROOT" <<'PY'
from pathlib import Path
import re, sys
root = Path(sys.argv[1])
values: set[str] = set()
for name in ("drill.env", "restore.env", "app.secret"):
    path = root / "secrets" / name
    if not path.is_file():
        continue
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value and ("PASSWORD" in key or "SECRET" in key or key == "DATABASE_URL"):
            values.add(value)
for base in (root / "evidence", root / "state", root / "restore-state"):
    if not base.exists():
        continue
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, PermissionError):
            continue
        original = text
        for value in sorted(values, key=len, reverse=True):
            text = text.replace(value, "<redacted>")
        text = re.sub(r'/api/export-jobs/downloads/[A-Za-z0-9_-]+', '/api/export-jobs/downloads/<redacted>', text)
        if text != original:
            path.write_text(text, encoding="utf-8")
        try:
            path.chmod(0o644)
        except PermissionError:
            pass
for path in (root / "evidence").rglob("*"):
    if not path.is_file():
        continue
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, PermissionError):
        continue
    if any(value in text for value in values):
        raise SystemExit(f"exact secret remained in {path}")
    if re.search(r"Bearer\s+[A-Za-z0-9._-]{20,}", text):
        raise SystemExit(f"bearer token remained in {path}")
    if re.search(r"验证码为[：:]\s*\d{6}", text):
        raise SystemExit(f"verification code remained in {path}")
    if re.search(r"/api/export-jobs/downloads/(?!<redacted>)[A-Za-z0-9_-]{16,}", text):
        raise SystemExit(f"download token remained in {path}")
print("evidence_privacy_scan=passed")
PY
}

remove_private_material() {
  local path cleanup_status=0
  for path in \
    "$ROOT/secrets" "$ROOT/backups" "$ROOT/state" "$ROOT/restore-state" \
    "$ROOT/drill-certs" "$ROOT/home" "$ROOT/docker-config" "$ROOT/runtime" \
    "$ROOT/tmp" "$ROOT/migration-cli" "$ROOT/security-tests"; do
    [[ -e "$path" ]] || continue
    find "$path" -depth -type f -delete || cleanup_status=1
    find "$path" -depth -type l -delete || cleanup_status=1
    find "$path" -depth -type d -empty -delete || cleanup_status=1
  done
  return "$cleanup_status"
}

finalize() {
  local run_status=$?
  trap - EXIT
  set +e

  # A success marker from any earlier attempt must never survive a failed
  # finalization. Recreate it only after every gate below succeeds.
  rm -f "$EVIDENCE/DRILL_COMPLETE"

  cleanup_resources
  local cleanup_status=$?
  redact_evidence
  local privacy_status=$?
  remove_private_material
  local private_status=$?

  local checksum_status=99
  if [[ "$run_status" -eq 0 && "$cleanup_status" -eq 0 && \
        "$privacy_status" -eq 0 && "$private_status" -eq 0 ]]; then
    if (cd "$EVIDENCE" && find . -maxdepth 1 -type f ! -name 'SHA256SUMS.evidence' -print0 | \
        sort -z | xargs -0 sha256sum > SHA256SUMS.evidence); then
      if (cd "$EVIDENCE" && sha256sum -c SHA256SUMS.evidence >/dev/null); then
        checksum_status=0
      else
        checksum_status=1
      fi
    else
      checksum_status=1
    fi
  fi

  if [[ "$run_status" -eq 0 && "$cleanup_status" -eq 0 && \
        "$privacy_status" -eq 0 && "$private_status" -eq 0 && \
        "$checksum_status" -eq 0 ]]; then
    local marker_tmp="$EVIDENCE/.DRILL_COMPLETE.$$"
    if printf 'full-stack, SMTP, migration, scale, failover and restore drill passed\n' > "$marker_tmp" && \
       chmod 644 "$marker_tmp" && mv "$marker_tmp" "$EVIDENCE/DRILL_COMPLETE"; then
      printf 'DRILL_COMPLETE evidence=%s\n' "$EVIDENCE"
      exit 0
    fi
    rm -f "$marker_tmp"
  fi

  if [[ "$checksum_status" -eq 99 ]]; then
    find "$EVIDENCE" -maxdepth 1 -name 'DRILL_COMPLETE' -delete
  fi
  printf 'DRILL_FAILED evidence=%s status=%s cleanup=%s privacy=%s private=%s checksum=%s\n' \
    "$EVIDENCE" "$run_status" "$cleanup_status" "$privacy_status" \
    "$private_status" "$checksum_status" >&2
  exit 1
}
# END FINALIZER_FUNCTIONS

[[ -x "$BACKEND_PY" ]] || { printf 'backend virtualenv missing: %s\n' "$BACKEND_PY" >&2; exit 69; }
assert_project_absent "$PROJECT"
assert_project_absent "$RESTORE_PROJECT"
assert_images_absent

# Ownership preflight is complete. From here failures may clean only resources
# explicitly marked as owned below; before this point Docker was read-only.
trap - EXIT
trap finalize EXIT
(cd "$REPO_ROOT" && sha256sum tests/deployment/compose_drill.sh) \
  > "$EVIDENCE/compose-drill-script.sha256"
[[ -s "$EVIDENCE/compose-drill-script.sha256" ]]

cp "$REPO_ROOT/docker-compose.multi.yml" "$SRC/docker-compose.multi.yml"
mkdir -p "$SRC/backend" "$SRC/frontend" "$SRC/tests/deployment"
cp "$REPO_ROOT/backend/Dockerfile" "$REPO_ROOT/backend/pyproject.toml" \
  "$REPO_ROOT/backend/README.md" "$REPO_ROOT/backend/uvicorn-logging.json" "$SRC/backend/"
cp -a "$REPO_ROOT/backend/app" "$SRC/backend/app"
rsync -a --exclude='.env*' --exclude='node_modules/' --exclude='dist/' \
  --exclude='.git/' --exclude='*.db' --exclude='*.sqlite3' \
  "$REPO_ROOT/frontend/" "$SRC/frontend/"
cp "$REPO_ROOT/tests/deployment/compose_drill_api.py" \
  "$REPO_ROOT/tests/deployment/compose_drill_smtp.py" \
  "$REPO_ROOT/tests/deployment/compose_drill_archive.py" \
  "$REPO_ROOT/tests/deployment/compose_drill.mail.yml" "$SRC/tests/deployment/"
find "$SRC" \( -name '.env' -o -name '.env.*' -o -name '*.db' -o -name '*.sqlite3' \) -print \
  > "$EVIDENCE/isolated-source-forbidden-material.txt"
[[ ! -s "$EVIDENCE/isolated-source-forbidden-material.txt" ]]

AUTH_SECRET=$(openssl rand -hex 32)
DB_PASSWORD=$(openssl rand -hex 24)
ADMIN_PASSWORD=$(openssl rand -hex 18)
STUDENT_PASSWORD=$(openssl rand -hex 18)
STUDENT_NEW_PASSWORD=$(openssl rand -hex 18)
SMTP_PASSWORD=$(openssl rand -hex 18)
cat > "$ENV_FILE" <<ENV
AUTH_SECRET_KEY=$AUTH_SECRET
AUTH_LEGACY_JWT_COMPAT=false
ADMIN_ACCOUNT=drill-admin
ADMIN_PASSWORD=$ADMIN_PASSWORD
ADMIN_EMAIL=admin@drill.invalid
ADMIN_NAME=Drill Admin
CORS_ORIGINS=http://127.0.0.1:$FRONTEND_PORT
DATABASE_URL=postgresql+psycopg://homework:$DB_PASSWORD@postgres:5432/homework
POSTGRES_DB=homework
POSTGRES_USER=homework
POSTGRES_PASSWORD=$DB_PASSWORD
BACKEND_REPLICAS=2
EXPORT_WORKER_CONCURRENCY=2
EXPORT_WORKER_POLL_SECONDS=1
FRONTEND_PORT=$FRONTEND_PORT
DRILL_POSTGRES_PORT=$POSTGRES_PORT
BACKEND_IMAGE=$BACKEND_IMAGE
FRONTEND_IMAGE=$FRONTEND_IMAGE
DRILL_SMTP_USERNAME=drill-local-user
DRILL_SMTP_PASSWORD=$SMTP_PASSWORD
DRILL_SMTP_SCRIPT=$SRC/tests/deployment/compose_drill_smtp.py
DRILL_API_SCRIPT=$SRC/tests/deployment/compose_drill_api.py
DRILL_CERT_DIR=$ROOT/drill-certs
DRILL_STATE_DIR=$ROOT/state
DRILL_STUDENT_PASSWORD=$STUDENT_PASSWORD
DRILL_STUDENT_NEW_PASSWORD=$STUDENT_NEW_PASSWORD
ENV
chmod 600 "$ENV_FILE"
cat > "$APP_SECRET" <<ENV
STUDENT_PASSWORD=$STUDENT_PASSWORD
STUDENT_NEW_PASSWORD=$STUDENT_NEW_PASSWORD
ENV
chmod 600 "$APP_SECRET"

cat > "$ROOT/drill-certs/server.ext" <<'EXT'
subjectAltName=DNS:smtp-capture-auth,DNS:smtp-capture-noauth,DNS:localhost,IP:127.0.0.1
extendedKeyUsage=serverAuth
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
EXT
openssl req -x509 -newkey rsa:2048 -nodes -days 3 -subj '/CN=Drill SMTP Local CA' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign' \
  -addext 'subjectKeyIdentifier=hash' \
  -keyout "$ROOT/drill-certs/ca.key" -out "$ROOT/drill-certs/ca.crt" >/dev/null 2>&1
openssl req -newkey rsa:2048 -nodes -subj '/CN=smtp-capture-auth' \
  -keyout "$ROOT/drill-certs/server.key" -out "$ROOT/drill-certs/server.csr" >/dev/null 2>&1
openssl x509 -req -days 3 -in "$ROOT/drill-certs/server.csr" \
  -CA "$ROOT/drill-certs/ca.crt" -CAkey "$ROOT/drill-certs/ca.key" \
  -CAcreateserial -extfile "$ROOT/drill-certs/server.ext" \
  -out "$ROOT/drill-certs/server.crt" >/dev/null 2>&1
chmod 600 "$ROOT/drill-certs/ca.key" "$ROOT/drill-certs/server.key"
openssl verify -CAfile "$ROOT/drill-certs/ca.crt" "$ROOT/drill-certs/server.crt" \
  > "$EVIDENCE/tls-certificate-verify.txt"

# Run repository checks with a minimal host environment.
(
  cd "$REPO_ROOT"
  env -i PATH="$SAFE_PATH" HOME="$ROOT/home" TMPDIR="$ROOT/tmp" \
    PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    python3 -m unittest -v \
      tests.deployment.test_deployment_configuration \
      tests.deployment.test_compose_drill_archive \
      tests.deployment.test_compose_drill_smtp \
      tests.deployment.test_compose_drill_script_safety
  bash -n tests/deployment/compose_drill.sh
  python3 -m py_compile \
    tests/deployment/compose_drill_api.py \
    tests/deployment/compose_drill_smtp.py \
    tests/deployment/compose_drill_archive.py
) > "$EVIDENCE/repository-static-tests.log" 2>&1

primary build backend frontend 2>&1 | tee "$EVIDENCE/build.log"
docker_safe image inspect "$BACKEND_IMAGE" "$FRONTEND_IMAGE" \
  --format '{{.RepoTags}} {{.Id}} {{.Size}}' > "$EVIDENCE/image-ids.txt"
[[ -s "$EVIDENCE/image-ids.txt" ]]
IMAGES_OWNED=1

PRIMARY_RESOURCES_OWNED=1
primary up -d --wait --wait-timeout 120 postgres 2>&1 | tee "$EVIDENCE/start-postgres.log"
# The direct module entry point must create an empty PostgreSQL schema in one
# process, then remain idempotent in a second independent process.
primary --profile migrate run --rm --no-deps migrate 2>&1 | tee "$EVIDENCE/postgres-direct-cli-fresh.log"
primary --profile migrate run --rm --no-deps migrate 2>&1 | tee "$EVIDENCE/postgres-direct-cli-idempotent.log"

# Exercise the same direct module CLI against a file SQLite database in two
# separate containers.
primary run --rm --no-deps -v "$ROOT/migration-cli:/migration" \
  --entrypoint python backend -m app.migrate_database upgrade \
  --database-url sqlite+pysqlite:////migration/cli.db \
  2>&1 | tee "$EVIDENCE/sqlite-direct-cli-fresh.log"
primary run --rm --no-deps -v "$ROOT/migration-cli:/migration" \
  --entrypoint python backend -m app.migrate_database upgrade \
  --database-url sqlite+pysqlite:////migration/cli.db \
  2>&1 | tee "$EVIDENCE/sqlite-direct-cli-idempotent.log"

# Targeted migration and email credential tests.  The PostgreSQL copy test is
# optional on the host and may skip when the host virtualenv lacks psycopg;
# direct PostgreSQL CLI coverage still runs inside the backend image below.
ADMIN_DB_URL="postgresql://homework:$DB_PASSWORD@127.0.0.1:$POSTGRES_PORT/postgres"
(
  cd "$REPO_ROOT/backend"
  env -i PATH="$SAFE_PATH" HOME="$ROOT/home" TMPDIR="$ROOT/tmp" \
    PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    TEST_POSTGRES_ADMIN_URL="$ADMIN_DB_URL" \
    "$BACKEND_PY" -m pytest -q -p no:cacheprovider \
      tests/unit/test_email_smtp_credentials.py \
      tests/database/test_database_extensions.py \
      tests/database/test_postgres_migration.py
) > "$EVIDENCE/targeted-backend-tests.log" 2>&1

primary --profile bootstrap run --rm --no-deps init 2>&1 | tee "$EVIDENCE/init-fresh.log"
primary up -d --wait --wait-timeout 180 postgres smtp-capture-auth smtp-capture-noauth \
  backend export-worker frontend 2>&1 | tee "$EVIDENCE/start-full-stack.log"
primary --profile drill run --rm --no-deps driver \
  /drill/compose_drill_api.py init 2>&1 | tee "$EVIDENCE/driver-init.log"
cp "$ROOT/state/evidence.json" "$EVIDENCE/business-core.json"
cp "$ROOT/state/state.json" "$EVIDENCE/business-state-redacted.json"

primary up -d --no-deps --scale backend=3 backend 2>&1 | tee "$EVIDENCE/scale-3.log"
wait_healthy primary backend 3 120
primary up -d --no-deps --force-recreate frontend 2>&1 | tee "$EVIDENCE/frontend-reload-3.log"
wait_frontend_healthy primary
primary exec -T frontend getent ahostsv4 backend | awk '$2=="STREAM" {print $1}' | sort -u > "$EVIDENCE/frontend-dns-3.txt"
[[ $(wc -l < "$EVIDENCE/frontend-dns-3.txt") -eq 3 ]]
primary --profile drill run --rm --no-deps driver \
  /drill/compose_drill_api.py health --expected-backends 3 2>&1 | tee "$EVIDENCE/health-3.log"

primary up -d --no-deps --scale backend=2 backend 2>&1 | tee "$EVIDENCE/scale-2.log"
wait_healthy primary backend 2 120
primary up -d --no-deps --force-recreate frontend 2>&1 | tee "$EVIDENCE/frontend-reload-2.log"
wait_frontend_healthy primary
primary exec -T frontend getent ahostsv4 backend | awk '$2=="STREAM" {print $1}' | sort -u > "$EVIDENCE/frontend-dns-2.txt"
[[ $(wc -l < "$EVIDENCE/frontend-dns-2.txt") -eq 2 ]]
primary --profile drill run --rm --no-deps driver \
  /drill/compose_drill_api.py health --expected-backends 2 2>&1 | tee "$EVIDENCE/health-2.log"

TARGET=$(primary ps --format json backend | python3 -c 'import json,sys; rows=[json.loads(x) for x in sys.stdin if x.strip()]; print(next(r["ID"] for r in rows if r["Name"].endswith("-backend-1")))')
docker_safe inspect "$TARGET" --format 'stopping={{.Name}} ip={{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' | tee "$EVIDENCE/failure-target.txt"
docker_safe stop "$TARGET" >/dev/null
primary --profile drill run --rm --no-deps driver \
  /drill/compose_drill_api.py verify-failover 2>&1 | tee "$EVIDENCE/driver-verify-failover.log"
primary up -d --no-deps --scale backend=2 backend 2>&1 | tee "$EVIDENCE/backend-recovery.log"
wait_healthy primary backend 2 120
primary up -d --no-deps --force-recreate frontend 2>&1 | tee "$EVIDENCE/frontend-reload-recovery.log"
wait_frontend_healthy primary

BACKUP="$ROOT/backups/primary-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP"; chmod 700 "$BACKUP"
primary stop backend export-worker frontend smtp-capture-auth smtp-capture-noauth \
  2>&1 | tee "$EVIDENCE/backup-quiesce.log"
primary exec -T postgres sh -c 'pg_dump --format=custom --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$BACKUP/postgres.dump"
primary --profile ops run --rm --no-deps -v "$BACKUP:/backup:rw" --entrypoint sh ops \
  -c 'tar czf /backup/shared-data.tar.gz -C /data uploaded_files tmp'
python3 "$ARCHIVE_HELPER" inspect --archive "$BACKUP/shared-data.tar.gz" \
  > "$BACKUP/shared-data-inspection.json"
docker_safe run --rm --name "fus-pgrestore-list-$RUN_ID" --label "org.openai.drill=$RUN_ID" \
  -v "$BACKUP:/backup:ro" postgres:16-alpine pg_restore --list /backup/postgres.dump \
  > "$BACKUP/postgres-restore.list"

# Prove malformed paths are rejected before extraction.
python3 - "$ROOT/security-tests/unsafe.tar.gz" <<'PY'
import io, sys, tarfile
with tarfile.open(sys.argv[1], "w:gz") as archive:
    info = tarfile.TarInfo("../escape.txt")
    info.size = 4
    archive.addfile(info, io.BytesIO(b"bad\n"))
PY
if python3 "$ARCHIVE_HELPER" inspect --archive "$ROOT/security-tests/unsafe.tar.gz" \
     > "$EVIDENCE/archive-reject.stdout" 2> "$EVIDENCE/archive-reject.stderr"; then
  printf 'unsafe archive unexpectedly passed validation\n' >&2
  exit 1
fi
mkdir -m 700 "$ROOT/security-tests/extract-target"
if python3 "$ARCHIVE_HELPER" safe-extract \
     --archive "$ROOT/security-tests/unsafe.tar.gz" \
     --destination "$ROOT/security-tests/extract-target" \
     >> "$EVIDENCE/archive-reject.stdout" 2>> "$EVIDENCE/archive-reject.stderr"; then
  printf 'unsafe archive unexpectedly extracted\n' >&2
  exit 1
fi
[[ ! -e "$ROOT/escape.txt" && ! -e "$ROOT/security-tests/escape.txt" ]]

cp "$BACKUP/shared-data-inspection.json" "$EVIDENCE/shared-data-inspection.json"
cp "$BACKUP/postgres-restore.list" "$EVIDENCE/backup-postgres-restore.list"
(
  cd "$BACKUP"
  sha256sum postgres.dump shared-data.tar.gz postgres-restore.list shared-data-inspection.json > SHA256SUMS
)

RESTORE_DB_PASSWORD=$(openssl rand -hex 24)
cp "$ROOT/state/state.json" "$ROOT/restore-state/state.json"
chmod 600 "$ROOT/restore-state/state.json"
python3 - "$ENV_FILE" "$RESTORE_ENV" "$RESTORE_PROJECT" "$RESTORE_FRONTEND_PORT" \
  "$RESTORE_POSTGRES_PORT" "$RESTORE_DB_PASSWORD" "$ROOT/restore-state" <<'PY'
from pathlib import Path
import sys
src, dst, _project, frontend_port, postgres_port, password, state = sys.argv[1:]
lines = []
for line in Path(src).read_text().splitlines():
    if line.startswith("POSTGRES_DB="): line = "POSTGRES_DB=homework_restored"
    elif line.startswith("POSTGRES_PASSWORD="): line = f"POSTGRES_PASSWORD={password}"
    elif line.startswith("DATABASE_URL="):
        line = f"DATABASE_URL=postgresql+psycopg://homework:{password}@postgres:5432/homework_restored"
    elif line.startswith("FRONTEND_PORT="): line = f"FRONTEND_PORT={frontend_port}"
    elif line.startswith("DRILL_POSTGRES_PORT="): line = f"DRILL_POSTGRES_PORT={postgres_port}"
    elif line.startswith("DRILL_STATE_DIR="): line = f"DRILL_STATE_DIR={state}"
    lines.append(line)
Path(dst).write_text("\n".join(lines) + "\n")
Path(dst).chmod(0o600)
PY
RESTORE_RESOURCES_OWNED=1
restore up -d --wait --wait-timeout 120 postgres 2>&1 | tee "$EVIDENCE/restore-start-postgres.log"
PRE_TABLES=$(restore exec -T postgres psql -U homework -d homework_restored -Atc \
  "SELECT count(*) FROM pg_tables WHERE schemaname='public'")
printf 'restored_target_tables_before_import=%s\n' "$PRE_TABLES" | tee "$EVIDENCE/restore-target-empty-check.txt"
[[ "$PRE_TABLES" -eq 0 ]]
(cd "$BACKUP" && sha256sum -c SHA256SUMS) 2>&1 | tee "$EVIDENCE/restore-checksum-verify.log"
restore exec -T postgres sh -c 'pg_restore --exit-on-error --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < "$BACKUP/postgres.dump" 2>&1 | tee "$EVIDENCE/pg-restore.log"
restore --profile ops run --rm --no-deps \
  -v "$BACKUP:/backup:ro" -v "$ARCHIVE_HELPER:/drill/archive.py:ro" \
  --entrypoint python ops /drill/archive.py safe-extract \
  --archive /backup/shared-data.tar.gz --destination /data \
  2>&1 | tee "$EVIDENCE/restore-shared-volumes.log"
restore exec -T postgres psql -U homework -d homework_restored -P pager=off -c \
  "SELECT 'users' AS table_name,count(*) FROM users UNION ALL SELECT 'classes',count(*) FROM classes UNION ALL SELECT 'courses',count(*) FROM courses UNION ALL SELECT 'assignments',count(*) FROM assignments UNION ALL SELECT 'submissions',count(*) FROM submissions UNION ALL SELECT 'export_jobs',count(*) FROM export_jobs;" \
  > "$EVIDENCE/restore-db-counts-before-start.txt"
restore exec -T postgres psql -U homework -d homework_restored -Atc \
  "SELECT count(*) FROM pg_constraint WHERE contype='f' AND NOT convalidated;" \
  > "$EVIDENCE/restore-unvalidated-foreign-keys.txt"
[[ $(cat "$EVIDENCE/restore-unvalidated-foreign-keys.txt") -eq 0 ]]
restore --profile migrate run --rm --no-deps migrate 2>&1 | tee "$EVIDENCE/restore-migrate-idempotent.log"
restore --profile bootstrap run --rm --no-deps init 2>&1 | tee "$EVIDENCE/restore-init-idempotent.log"
restore up -d --wait --wait-timeout 180 postgres smtp-capture-auth smtp-capture-noauth \
  backend export-worker frontend 2>&1 | tee "$EVIDENCE/restore-start-full-stack.log"
restore --profile drill run --rm --no-deps driver \
  /drill/compose_drill_api.py verify-restored 2>&1 | tee "$EVIDENCE/driver-verify-restored.log"
cp "$ROOT/restore-state/evidence.json" "$EVIDENCE/restore-business.json"
restore exec -T postgres psql -U homework -d homework_restored -P pager=off -c \
  "SELECT 'users' AS table_name,count(*) FROM users UNION ALL SELECT 'assignments',count(*) FROM assignments UNION ALL SELECT 'submissions',count(*) FROM submissions UNION ALL SELECT 'export_jobs',count(*) FROM export_jobs;" \
  > "$EVIDENCE/restore-db-counts-after-start.txt"

python3 - "$ROOT" "$PROJECT" "$RESTORE_PROJECT" "$FRONTEND_PORT" "$RESTORE_FRONTEND_PORT" \
  "$BACKEND_IMAGE" "$FRONTEND_IMAGE" <<'PY'
from pathlib import Path
import json, sys
root, project, restore_project, frontend_port, restore_port, backend_image, frontend_image = sys.argv[1:]
root = Path(root)
core = json.loads((root / "evidence" / "business-core.json").read_text())
restored = json.loads((root / "evidence" / "restore-business.json").read_text())
summary = {
    "format": "homework-upload-compose-drill-v2",
    "status": "passed",
    "project": project,
    "restoreProject": restore_project,
    "hostBindings": {
        "primaryFrontend": f"127.0.0.1:{frontend_port}",
        "primaryPostgres": "127.0.0.1",
        "restoreFrontend": f"127.0.0.1:{restore_port}",
    },
    "images": {"backend": backend_image, "frontend": frontend_image},
    "migration": {
        "directModulePostgresFreshAndIdempotent": True,
        "directModuleSqliteFreshAndIdempotent": True,
        "hostTargetedBackendTests": "see targeted-backend-tests.log",
    },
    "smtp": core["smtp"],
    "resumable": core["resumable"],
    "sharedAttachmentDownloads": core["sharedAttachmentDownloads"],
    "asyncExport": core["asyncExport"],
    "scaling": [2, 3, 2],
    "singleBackendFailure": True,
    "disasterRecovery": {
        "archivePathValidationRejectsTraversal": True,
        "restoreChecksumVerifiedBeforeImport": True,
        "targetWasEmptyBeforeRestore": True,
        "unvalidatedForeignKeys": 0,
        "restoredBusinessChecks": restored,
    },
    "cleanup": "only explicit project labels/tags; verified by finalizer",
    "limitations": [
        "No MinIO, real external SMTP, public HTTPS/LB/WAF, NFS lock semantics, or production capacity/soak testing.",
        "Synthetic local CA and loopback-only ports are drill controls, not production TLS or exposure settings.",
    ],
}
(root / "evidence" / "final-summary.json").write_text(
    json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY

cat > "$EVIDENCE/RESULTS.md" <<MD
# 隔离 Compose 全栈、SMTP 迁移与灾备演练结果

- 主项目：\`$PROJECT\`
- 恢复项目：\`$RESTORE_PROJECT\`
- 主发布：\`127.0.0.1:$FRONTEND_PORT\`；临时 PG：\`127.0.0.1:$POSTGRES_PORT\`
- 恢复发布：\`127.0.0.1:$RESTORE_FRONTEND_PORT\`；临时 PG：\`127.0.0.1:$RESTORE_POSTGRES_PORT\`
- 镜像：\`$BACKEND_IMAGE\`、\`$FRONTEND_IMAGE\`
- 已实测：直接模块 CLI 的 SQLite 与 PostgreSQL 空库/幂等升级、SMTP STARTTLS 认证与免认证
  双路径、双实例共享库/卷、跨实例续传与并发锁、异步 ZIP、2→3→2、单实例故障恢复、
  新项目/新库/新卷恢复、归档路径拦截、恢复前 SHA-256 与恢复后表/外键核对。
- 未覆盖：MinIO、真实企业 SMTP、公开 HTTPS/LB/WAF、NFS 锁一致性、1 GiB/容量/长时压测。
- 安全：脚本仅接受无参数调用，在 \`/var/tmp\` 原子创建新目录；Docker/Compose 使用最小
  显式环境和唯一 \`-p\`；清理仅限本次项目/镜像；失败时删除合成凭据、私钥、dump 和邮件。
MD

printf 'drill completed; finalizer will clean resources and private material\n'
