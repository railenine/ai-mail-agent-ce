#!/usr/bin/env bash
# Dedicated, disposable GitHub Linux runners only. Never accept a deployed Compose project.
set -euo pipefail
umask 077
[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$RUNNER_OS" == Linux && "$GITHUB_ACTIONS" == true ]]
[[ "$(docker context show)" == default && -z "${DOCKER_HOST:-}" ]]
root=$PWD
work=$(mktemp -d "$RUNNER_TEMP/mail-rehearsal.XXXXXXXX")
project="mailtest$(openssl rand -hex 7)"
envfile="$work/panel.env"
{
    echo "APP_AUTH_USERNAME=reader"
    echo "APP_AUTH_PASSWORD=$(openssl rand -hex 24)"
    echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
    echo "SECRET_KEY=$(openssl rand -hex 32)"
    echo 'POSTGRES_DB=fixture'
    echo 'POSTGRES_USER=fixture'
    echo 'IMAP_ENABLED=false'
    echo 'APP_PORT=18763'
} > "$envfile"
export APP_ENV_FILE="$envfile"
# The app and model fixture can only exchange data on the local test networks.
printf 'networks:\n  default:\n    internal: true\n  hermes:\n    internal: true\n' > "$work/internal.yml"
panel() {
    local dir=$1
    shift
    docker compose -p "$project" --env-file "$envfile" -f "$dir/docker-compose.yml" -f "$work/internal.yml" "$@"
}
probe() {
    local actual
    actual=$(panel "$1" exec -T app python - "$2" "$baseline_revision" < "$root/scripts/rehearsal_data.py" | tail -n 1)
    [[ "$actual" =~ ^[a-f0-9]{64}$ ]]
    if [[ "$2" == seed ]]; then expected=$actual; fi
    [[ "$actual" == "$expected" ]] || { echo "Data fingerprint changed in $2"; exit 1; }
    echo "$2 verified $actual"
}
upgrade() {
    local baseline=$1 old="$work/previous" archive="${project}_mail_archive"
    [[ "$baseline" =~ ^[a-f0-9]{40}$ ]]
    git merge-base --is-ancestor "$baseline" HEAD
    mkdir "$old"
    git archive "$baseline" | tar -xf - -C "$old"
    # Match the entire diff, including the status. Never allow edits to old
    # migrations, unrelated schema changes or a partial chain.
    local importance=alembic/versions/b560a3cd12ff_important_messages.py
    local planner=alembic/versions/c719e305f8bd_mail_planner.py
    local queue=alembic/versions/d47c6849a209_delivery_queue.py
    local library=alembic/versions/e813ac50fd67_compose_library.py
    local history=alembic/versions/a6c881f20ed3_chat_history.py
    local flags=alembic/versions/f4e3b2ca1100_flag_times.py
    local sync=alembic/versions/f6b81d430014_sync.py
    local up=alembic/sync_up.sql down=alembic/sync_down.sql
    local delta additions baseline_revision=f6b81d430014
    delta=$(git diff --name-status "$baseline" HEAD -- alembic/ alembic.ini)
    # git diff sorts paths lexically. Require the exact three-file sync extension.
    additions=$(printf 'A\t%s\n' "$planner" "$queue" "$library" "$flags")
    if [[ -n "$delta" ]]; then
        local prefix=$'A\t'"$down"$'\nA\t'"$up"$'\n' suffix=$'A\t'"$sync"
        [[ "$delta" == "$prefix"*"$suffix" ]] || { echo 'Unreviewed sync migration'; exit 1; }
        delta=${delta#"$prefix"}
        delta=${delta%"$suffix"}
        delta=${delta%$'\n'}
        if [[ -z "$delta" ]]; then
            baseline_revision=f4e3b2ca1100
        elif [[ "$delta" == $'A\t'"$flags" ]]; then
            baseline_revision=a6c881f20ed3
        elif [[ "$delta" == $'A\t'"$history"$'\nA\t'"$flags" ]]; then
            baseline_revision=e813ac50fd67
        elif [[ "$delta" == $'A\t'"$history"$'\n'"$additions" ]]; then
            baseline_revision=b560a3cd12ff
        elif [[ "$delta" == $'A\t'"$history"$'\nA\t'"$importance"$'\n'"$additions" ]]; then
            baseline_revision=a6c14239e8bd
        else
            echo 'Unreviewed schema change. Add a dedicated migration rehearsal.'
            exit 1
        fi
        [[ "$(git rev-parse "HEAD:$importance")" == 90d781d09c16edd071a79f9667c8c0b786ec42ca &&
           "$(git rev-parse "HEAD:$planner")" == cda892810d469bd7b305e6b8d93aede53e6d8936 &&
           "$(git rev-parse "HEAD:$queue")" == 2847331d89cd7e763d7ed8ca313fa843377c3cf0 &&
           "$(git rev-parse "HEAD:$library")" == defe6e9f9e0e205b4ec74f27012825ee7858966d &&
           "$(git rev-parse "HEAD:$history")" == 2ca78c54afecc17b53da23402a30f7773ef842d2 &&
           "$(git rev-parse "HEAD:$flags")" == e40b516bb67ccb63ae9ac1f2e84fd374ef73cdac &&
           "$(git rev-parse "HEAD:$down")" == 90ec949c23623731474afff7682949e1a0362c19 &&
           "$(git rev-parse "HEAD:$up")" == 6637b2edce741eba5fb9f2b866c5fdb549bbde48 &&
           "$(git rev-parse "HEAD:$sync")" == 53fb7722aef35acde1bfab6e81e672c4e0b24121 ]] || {
            echo 'Migration content differs from the reviewed version.'
            exit 1
        }
    fi
    echo "Rehearsing update from $(git rev-parse --short "$baseline") at revision $baseline_revision"
    panel "$old" up -d --wait --build
    probe "$old" seed
    panel "$old" stop app
    panel "$old" exec -T db pg_dump -Fc -U fixture fixture > "$work/pre.dump"
    docker run --rm --network none -v "$archive:/data:ro" postgres:16-alpine \
        tar -C /data -cf - . > "$work/pre.tar"
    cp "$envfile" "$work/pre.env"
    for phase in upgraded rolled-back; do
        local dir=$root
        if [[ "$phase" == rolled-back ]]; then
            if [[ "$baseline_revision" != f6b81d430014 ]]; then
                panel "$root" stop app
                panel "$root" run --rm --no-deps -T app python -m alembic downgrade "$baseline_revision"
            fi
            dir=$old
        fi
        panel "$dir" up -d --wait --build --no-deps --force-recreate app
        probe "$dir" "$phase"
    done
    panel "$old" down
    # Keep the original volumes and restore both backups to a different project.
    project="${project}restore"
    cmp "$envfile" "$work/pre.env"
    panel "$old" up -d --wait db
    panel "$old" exec -T db pg_restore -U fixture -d fixture --no-owner --no-acl --exit-on-error < "$work/pre.dump"
    panel "$old" create --build app
    docker run -i --rm --network none -v "${project}_mail_archive:/data" postgres:16-alpine \
        tar -xf - -C /data < "$work/pre.tar"
    panel "$old" up -d --wait app
    probe "$old" restored
}

agent() {
    sudo env MAIL_HERMES_NETWORK="${project}_hermes" MAIL_HERMES_ENV_FILE="$work/private/api.env" \
        MAIL_HERMES_PROFILE="$work/private/profile" MAIL_HERMES_IMAGE="$project:agent" \
        docker compose -p "$project-agent" --env-file /dev/null -f deploy/hermes-mail/compose.yml "$@"
}
prepare() {
    sudo python3 deploy/hermes-mail/prepare.py --app-env "$envfile" --service-dir "$work/private"
}
hermes() {
    df -h /
    docker build --platform linux/amd64 -t "$project:agent" -f deploy/hermes-mail/Dockerfile deploy/hermes-mail
    panel "$root" up -d --wait --build
    [[ ! -e "$work/private" ]]
    prepare
    grep -qx 'HERMES_BACKGROUND_LEARNING_ENABLED=false' "$envfile"
    cp "$envfile" "$work/post.env"
    prepare
    cmp "$envfile" "$work/post.env"
    [[ "$(sudo stat -c '%a:%u' "$work/private/api.env")" == 600:0 ]]
    [[ "$(sudo stat -c '%a:%u' "$work/private/profile/config.yaml")" == 600:10000 ]]
    panel "$root" up -d --no-deps --force-recreate --wait app
    agent up -d --wait --wait-timeout 160
    [[ -z "$(docker port hermes-mail)" ]]
    [[ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}:{{.Config.User}}' hermes-mail)" == true:10000:10000 ]]
    docker exec hermes-mail hermes model --help > /dev/null
    panel "$root" exec -T app python - <<'PY'
import httpx
from src.config import settings
assert not settings.hermes_background_learning_enabled
assert not settings.imap_enabled
with httpx.Client(base_url=settings.hermes_api_url, trust_env=False) as c:
    assert c.get("/health").json()["status"] == "waiting_for_owner"
    r = c.post("/v1/chat/completions", json={})
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_not_configured"
print("Fresh private profile, native model command and owner gate OK")
PY
    # OpenAI-compatible test endpoint on the isolated network. No external provider.
    docker run --rm -d --name model-fixture --network "${project}_hermes" \
        -v "$root/scripts/rehearsal_provider.py:/fixture.py:ro" \
        "$(panel "$root" images -q app | head -1)" python -u /fixture.py
    docker exec -i hermes-mail /opt/hermes/.venv/bin/python - <<'PY'
from pathlib import Path
from ruamel.yaml import YAML
import secrets
home = Path("/opt/data")
y = YAML()
config = y.load(home/"config.yaml")
config["model"] = dict(default="fixture-model", provider="custom", base_url="http://model-fixture:8888/v1",
                       api_key=secrets.token_hex(18), api_mode="chat_completions")
y.dump(config, home/"config.yaml")
(home/".mail-provider-enabled").touch()
PY
    agent up -d --force-recreate --wait --wait-timeout 180
    panel "$root" exec -T app python - <<'PY'
import asyncio
import httpx
from src.api.archive_assist import complete
from src.config import settings
with httpx.Client(base_url=settings.hermes_api_url, trust_env=False) as c:
    assert c.get("/health").status_code == 200
    assert c.post("/v1/chat/completions",json={}).status_code in (401,403)
result, partial = asyncio.run(complete([{"role":"user","content":"Synthetic message ref MAIL-DEMO-742."}]))
assert "DEMO-ACK-742" in result and not partial
print("App -> authenticated Hermes -> isolated model -> app OK after recreation")
PY
}
case "$1" in
    postgres) upgrade "$2" ;;
    hermes) hermes ;;
    *) exit 2 ;;
esac
# GitHub destroys the entire temporary VM, including synthetic credentials and volumes.
