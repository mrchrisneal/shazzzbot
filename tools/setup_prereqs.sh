# shellcheck shell=bash
# Prerequisite probes, the table, and the method and helper menus for setup.sh, which sources this file.

free_mb() {
  local kb
  kb="$(df -Pk -- "$(existing_parent "$1")" 2>/dev/null | awk 'NR == 2 { print $4 }')"
  [[ "$kb" =~ ^[0-9]+$ ]] && printf '%s\n' "$((kb / 1024))"
}

reach() {
  local code
  command -v curl >/dev/null || return 1
  code="$(curl -sS -o /dev/null --max-time 10 -w '%{http_code}' -- "$1" 2>/dev/null || true)"
  [[ "$code" =~ ^[1-5][0-9][0-9]$ ]]
}

probe() {
  case "$1" in
    root) [ "$REQUIRE_ROOT" = 0 ] || [ "$(id -u)" -eq 0 ] ;;
    unraid) [ -f "$UNRAID_MARKER" ] ;;
    flock) command -v flock >/dev/null ;;
    docker) command -v docker >/dev/null && docker info >/dev/null 2>&1 ;;
    compose)
      local v
      v="$(docker compose version --short 2>/dev/null || true)"
      v="${v#v}"
      [[ "${v%%.*}" =~ ^[0-9]+$ ]] && [ "${v%%.*}" -ge 2 ] ;;
    git) git --version >/dev/null 2>&1 ;;
    curl) command -v curl >/dev/null ;;
    tar) command -v tar >/dev/null ;;
    github) reach "$GITHUB_PROBE" ;;
    ghcr) reach "$GHCR_PROBE" ;;
    space)
      local available storage
      storage="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)" || return 1
      [[ "$storage" = /* ]] || return 1
      available="$(free_mb "$storage")" || return 1
      [ "$available" -ge "$MIN_FREE_MB" ] ;;
    appdata)
      local parent
      parent="$(existing_parent "$APP_DIR")"
      [ -w "$parent" ] && fs external-root "$parent" >/dev/null 2>&1 ;;
    socket) docker_socket_gid "$DOCKER_SOCK" >/dev/null 2>&1 ;;
    port)
      [ -n "$ST_METHOD" ] && return 0
      command -v ss >/dev/null || return 0
      [ -z "$(ss -ltnH "sport = :$RELAY_PORT" 2>/dev/null)" ] ;;
    values)
      [ "$UNATTENDED" = 0 ] && return 0
      if [ -n "${CONFIG_SOURCE:-}" ] && [ -f "$CONFIG_SOURCE/.env" ] \
          && { [ "$ROLE" = relay ] || [ -f "$CONFIG_SOURCE/config.toml" ]; }; then return 0; fi
      if [ ! -f "$APP_DIR/.env" ]; then
        if [ "$ROLE" = relay ]; then [ -n "${SHAZZZBOT_RELAY_ALLOW:-}" ]
        else [ -n "${SHAZZZBOT_DISCORD_TOKEN:-}" ] && [ -n "${SHAZZZBOT_GUILD_ID:-}" ] \
          && [ -n "${SHAZZZBOT_STATUS_CHANNEL_ID:-}" ]; fi
        return
      fi
      if [ "$ROLE" = relay ]; then
        [ -f "$APP_DIR/.env" ] || [ -n "${SHAZZZBOT_RELAY_ALLOW:-}" ]
      else
        { [ -f "$APP_DIR/.env" ] || [ -n "${SHAZZZBOT_DISCORD_TOKEN:-}" ]; } && { [ -f "$APP_DIR/config.toml" ] \
          || { [ -n "${SHAZZZBOT_GUILD_ID:-}" ] && [ -n "${SHAZZZBOT_STATUS_CHANNEL_ID:-}" ]; }; }
      fi ;;
    python) bounded python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1 ;;
    hostpython) [ -x /usr/bin/python3 ] \
      && bounded /usr/bin/python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1 ;;
    userscripts) [ -d "$(dirname "$HOOK_DIR")" ] ;;
    boot) [ -w "$(existing_parent "$HOOK_DIR")" ] ;;
  esac
}

probe_text() {
  case "$1" in
    root) printf 'running as root|Run the script as root: sudo bash setup.sh, or log in as root on Unraid' ;;
    unraid) printf 'Unraid (%s)|The bot node must be an Unraid server; use --role relay elsewhere' "$UNRAID_MARKER" ;;
    flock) printf 'flock|Install util-linux, for example apt install util-linux' ;;
    docker) printf 'Docker engine running|Unraid: Settings > Docker > Enable Docker: Yes. Elsewhere: https://docs.docker.com/engine/install/' ;;
    compose) printf 'docker compose v2|Unraid: Apps > search Docker Compose Manager > Install. Elsewhere: apt install docker-compose-plugin' ;;
    git) printf 'git|Unraid 7 includes git; on Unraid 6 install it from the NerdTools plugin. Elsewhere: apt install git' ;;
    curl) printf 'curl|Install curl, for example apt install curl' ;;
    tar) printf 'tar|Install tar, for example apt install tar' ;;
    github) printf 'network reach to github.com|Check DNS and the firewall: curl -I https://github.com' ;;
    ghcr) printf 'network reach to ghcr.io|Check DNS and the firewall: curl -I https://ghcr.io/v2/' ;;
    space) printf 'free space, %s MiB or more|Free space on the appdata share and in the Docker image (Settings > Docker)' "$MIN_FREE_MB" ;;
    appdata) printf 'install directory writable and trusted (%s)|Use a root-owned directory with root-owned ancestors and no group/other write access, or pass --dir' "$APP_DIR" ;;
    socket) printf 'Docker socket (%s) with group read and write permissions|Check the Docker socket permissions, or choose bot-only to skip the docker-proxy' "$DOCKER_SOCK" ;;
    port) printf 'port %s free on this machine|Stop the program on the port: ss -ltnp "sport = :%s". Then open %s in the firewall' \
      "$RELAY_PORT" "$RELAY_PORT" "$RELAY_PORT" ;;
    values)
      if [ "$ROLE" = relay ]; then
        printf 'relay names supplied|Set --relay-allow, or run once without --unattended'
      else
        printf 'Discord token and ids supplied|Set SHAZZZBOT_DISCORD_TOKEN, --guild-id, and --status-channel, or run without --unattended'
      fi ;;
    python) printf 'python3 3.11 or later|Unraid: Apps > search Python 3 for UNRAID > Install' ;;
    hostpython) printf '/usr/bin/python3 3.11 or later, for the helper|Unraid: Apps > search Python 3 for UNRAID > Install' ;;
    userscripts) printf 'User Scripts plugin, for the helper|Unraid: Apps > search User Scripts > Install' ;;
    boot) printf 'flash drive writable (%s), for the helper|Make sure that /boot is mounted read-write' "$(existing_parent "$HOOK_DIR")" ;;
  esac
}

needs() {
  local base="root python flock docker space appdata values"
  [ "$ROLE" = bot ] && base="unraid $base"
  [ "$ROLE" = relay ] && base="$base port"
  case "$1" in
    compose-image) printf '%s compose curl tar github ghcr%s\n' "$base" "$([ "$ROLE" = bot ] && echo ' socket')" ;;
    compose-build)
      if [ -n "${SHIP_PACK:-}" ]; then printf '%s compose git%s\n' "$base" "$([ "$ROLE" = bot ] && echo ' socket')"
      else printf '%s compose git curl github%s\n' "$base" "$([ "$ROLE" = bot ] && echo ' socket')"; fi ;;
    docker-run) printf '%s curl tar github ghcr%s\n' "$base" "$([ "$ROLE" = bot ] && echo ' socket')" ;;
    bot-only) printf '%s curl tar github ghcr\n' "$base" ;;
    helper) printf 'python hostpython userscripts boot\n' ;;
  esac
}

run_probes() {
  local p
  OK=()
  for p in root unraid flock docker compose git curl tar github ghcr space appdata socket port values python \
      hostpython userscripts boot; do
    if probe "$p"; then OK["$p"]=1; else OK["$p"]=0; fi
  done
}

missing() {
  local p out=""
  for p in $(needs "$1"); do
    [ "${OK[$p]}" = 1 ] || out+="$p "
  done
  printf '%s\n' "${out% }"
}

print_table() {
  local p text seen=" " m
  printf '\nPrerequisites (%s node):\n' "$ROLE"
  for m in $([ "$ROLE" = relay ] && echo "$METHODS_RELAY" || echo "$METHODS_BOT") helper; do
    [ "$m" = helper ] && [ "$ROLE" = relay ] && continue
    for p in $(needs "$m"); do
      [[ "$seen" == *" $p "* ]] && continue
      seen+="$p "
      text="$(probe_text "$p")"
      if [ "${OK[$p]}" = 1 ]; then
        printf '  ok       %s\n' "${text%%|*}"
      else
        printf '  MISSING  %s\n           fix: %s\n' "${text%%|*}" "${text#*|}"
      fi
    done
  done
}

fs() {
  case "$1" in
    data-clone|data-retire)
      HOLD_LOCK=1 COMMAND_TIMEOUT=1800 bounded nice -n 19 ionice -c3 python3 -I -B "$SETUP_HOME/tools/setup_manage.py" "$@" ;;
    layout-prepare|source-pack)
      bounded nice -n 19 ionice -c3 python3 -I -B "$SETUP_HOME/tools/setup_manage.py" "$@" ;;
    *) bounded python3 -I -B "$SETUP_HOME/tools/setup_manage.py" "$@" ;;
  esac
}

trust_install() {
  local p
  local -a paths=("$APP_DIR" "$BACKUP_ROOT")
  [ "$HELPER" != yes ] || paths+=("$HELPER_DIR")
  case "$APP_DIR/" in /boot/*) die "application code and Compose files must be outside /boot" ;; esac
  for p in "${paths[@]}"; do
    fs external-root "$(existing_parent "$p")" \
      || die "untrusted install path: $p; external Docker/Git path access still requires trusted ancestors"
    [[ "$p" != / && "$p" != *$'\n'* && "$p" != *$'\r'* && "$p" != *:* && "$p" != *,* ]] \
      || die "unsafe install path: parent traversal, control characters, colons, and commas are forbidden"
  done
  for p in .env config.toml compose.yaml compose.relay.yaml .setup-state .setup-identity docker-proxy/haproxy.cfg; do
    if [ -e "$APP_DIR/$p" ] || [ -L "$APP_DIR/$p" ]; then
      if [[ "$p" = .env || "$p" = config.toml ]]; then
        local owner=0; [ "$p" != config.toml ] || owner="$BOT_UID"
        [ "$REQUIRE_ROOT" = 1 ] || owner="$(id -u)"
        if [ "$p" = .env ]; then fs private-env "$APP_DIR/$p" "$owner" || die "untrusted .env"
        else fs private "$APP_DIR/$p" "$owner" || die "untrusted $p: require owner uid $owner and mode 0600 (0700 on vfat)"
        fi
      else fs trust "$APP_DIR/$p" || die "untrusted install file: $p"; fi
    fi
  done
  for p in compose.override.yaml compose.override.yml docker-compose.override.yaml docker-compose.override.yml; do
    if [ -e "$APP_DIR/$p" ] || [ -L "$APP_DIR/$p" ]; then die "remove the unreviewed Compose override $p before setup"; fi
  done
}

backup_now() {
  [ -z "$BACKUP_PATH" ] || return 0
  if dry; then BACKUP_PATH=dry; plan "back up and verify the install in $BACKUP_ROOT"; return 0; fi
  if [ "$HELPER_ONLY" = 1 ]; then
    BACKUP_PATH="$(helper_transaction snapshot "$HELPER_DIR" "$SHAZZZBOT_HELPER_APP" "$KEEP")" \
      || die "helper backup failed; nothing will be replaced"
    return 0
  fi
  BACKUP_PATH="$(fs backup "$APP_DIR" "$HELPER_DIR" "$BACKUP_ROOT" "$KEEP" "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE")" \
    || die "backup failed; nothing will be replaced"
  say "verified backup: $BACKUP_PATH"
}

mark_mutation() {
  backup_now
  if [ "$HELPER_ONLY" = 1 ]; then
    journal_save || die "cannot save the helper recovery record"
    MUTATING=1
    helper_transaction pending "$HELPER_DIR" "$BACKUP_PATH" || die "cannot save helper recovery marker"
    return 0
  fi
  if [ "$MUTATING" = 0 ]; then
    fs remember-id "$BACKUP_ROOT" "$APP_DIR" "$INSTALL_ID" || die "cannot preserve install identity for recovery"
  fi
  journal_save || die "cannot save the recovery journal"
  MUTATING=1
  printf '%s\n' "$BACKUP_PATH" | fs write "$BACKUP_ROOT/pending" || die "cannot save recovery marker"
}

audit_configuration() {
  local output status=0
  CONFIG_CURRENT=0
  [ "$ROLE" = bot ] || return 0
  if [ ! -e "$APP_DIR/config.toml" ] && [ ! -L "$APP_DIR/config.toml" ]; then return 0; fi
  if output="$(bounded python3 -I -B - "$SETUP_HOME" "$APP_DIR/config.toml" <<'PYTHON'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from tools.setup_files import read_safe
from tools.setup_schema import audit

try:
    original = read_safe(Path(sys.argv[2]), private=True)
    report = audit(original)
except (OSError, ValueError) as error:
    print("current\t0")
    print("! " + str(error))
    raise SystemExit(1) from None
print("current\t" + str(int(not report.errors and report.candidate == original)))
print(report.summary())
raise SystemExit(bool(report.errors))
PYTHON
)"; then :; else status=$?; fi
  case "$output" in
    $'current\t1\n'*) CONFIG_CURRENT=1; output="${output#*$'\n'}" ;;
    $'current\t0\n'*) output="${output#*$'\n'}" ;;
  esac
  printf '%s\n' "$output"
  return "$status"
}

migrate_configuration() {
  if dry; then plan "back up config.toml and add available defaults as comments"; return 0; fi
  [ "$ROLE" = bot ] || die "config migration is only available for bot installs"
  if [ ! -f "$APP_DIR/config.toml" ] || [ ! -f "$APP_DIR/.env" ]; then
    die "config migration needs existing config.toml and .env files"
  fi
  audit_configuration || die "config errors must be fixed before migration"
  [ "$CONFIG_CURRENT" = 0 ] || { say "Config is current; nothing to change"; return 0; }
  if [ -z "${SHAZZZBOT_WIZARD_PYTHON:-}" ]; then
    if [ -z "$OLD_BOT_IMAGE" ] || ! docker image inspect "$OLD_BOT_IMAGE" >/dev/null 2>&1; then
      die "config migration needs the installed bot image locally; no image was pulled"
    fi
  fi
  mark_mutation
  watch_file "$APP_DIR/config.toml"
  if [ -n "${SHAZZZBOT_WIZARD_PYTHON:-}" ]; then
    SHAZZZBOT_APP="${SHAZZZBOT_WIZARD_APP:-$SETUP_HOME}" bounded "$SHAZZZBOT_WIZARD_PYTHON" -I -B \
      "$SETUP_HOME/tools/setup_config.py" \
      --migrate-config "$APP_DIR/config.toml" --confirm --transaction "$BACKUP_PATH" || die "config migration failed"
  else
    bounded python3 -I -B - "$SETUP_HOME" "$APP_DIR" "$OLD_BOT_IMAGE" "$BACKUP_PATH" <<'PYTHON' || die "config migration failed"
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from shazzzbot import __version__
from tools.setup_files import read_safe
from tools.setup_schema import audit
from tools.setup_transaction import migrate_config

app = Path(sys.argv[2])
original = read_safe(app / "config.toml", private=True)
env = read_safe(app / ".env", private=True)
report = audit(original)
if report.errors:
    raise SystemExit("\n".join(report.errors))
code = '''import json, sys
sys.path.insert(0, "/setup")
from tools.setup_config import validate_config_bytes
data = json.load(sys.stdin)
validate_config_bytes(data["config"].encode("utf-8"), data["env"].encode("utf-8"))
'''
payload = json.dumps({"config": report.candidate.decode("utf-8"), "env": env.decode("utf-8")}).encode("utf-8")
subprocess.run(["docker", "run", "--rm", "-i", "--read-only", "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--user", "0", "-v", sys.argv[1] + ":/setup:ro",
                sys.argv[3], "python", "-I", "-B", "-c", code], input=payload, check=True, timeout=60)
migrate_config(app, original, report.candidate, __version__, Path(sys.argv[4]))
PYTHON
  fi
  seal_file "$APP_DIR/config.toml"
  watch_file "$APP_DIR/.setup-identity"
  fs identity-data "$APP_DIR" "$ROLE" "$METHOD" "$ST_REF" | replace_file "$APP_DIR/.setup-identity" \
    || die "cannot save migrated install identity"
  seal_file "$APP_DIR/.setup-identity"
  rm -f -- "$BACKUP_ROOT/pending"
  COMMITTED=1
  say "Config migrated; running containers were left unchanged"
}

validate_configs() {
  local candidate owner host_source installed_pair
  dry && return 0
  if [ -n "${API_PAIR:-}" ]; then
    installed_pair="$(fs api-pair "$APP_DIR")" || die "cannot verify the installed API candidate"
    [ "$installed_pair" = "$API_PAIR" ] || die "API candidate changed during setup; rerun"
    validate_runtime_paths
    return
  fi
  temp_in -d "$WORK_ROOT/candidate.XXXXXX"
  candidate="$TMPF"
  fs read-private-env "$APP_DIR/.env" "$(id -u)" | fs write "$candidate/.env" \
    || die "untrusted .env or could not stage it"
  if [ "$ROLE" = bot ]; then
    owner="$BOT_UID"
    [ "$REQUIRE_ROOT" = 1 ] || owner="$(id -u)"
    fs private "$APP_DIR/config.toml" "$owner" || die "untrusted config.toml: require owner uid $owner and mode 0600"
    fs read "$APP_DIR/config.toml" | fs write "$candidate/config.toml" || die "cannot stage the config candidate"
  fi
  validate_candidate "$candidate"
  if [ "$ROLE" = bot ]; then
    host_source="$(candidate_mode "$candidate/config.toml")" || die "cannot read the candidate host source"
    if [ "$host_source" = api ]; then publish_configs "$candidate"; fi
  fi
  validate_runtime_paths
}

validate_runtime_paths() {
  local dir gid profile
  [ "$ROLE" = bot ] || return 0
  profile="$(installed_mounts)" || die "cannot read the bot mount policy"
  [ "$profile" != api ] || return 0
  dir="$(env_value "$APP_DIR/.env" HELPER_SOCKET_DIR)"
  dir="${dir:-$WORK_ROOT/socket}"
  gid="$(env_value "$APP_DIR/.env" HELPER_GID)"
  gid="${gid:-10001}"
  if ! [[ "$dir" = "$WORK_ROOT/socket" && "$gid" =~ ^[0-9]{1,10}$ ]] \
    || [ "$((10#$gid))" -gt 4294967294 ]; then
    die "invalid helper socket path or group"
  fi
  fs external-root "$(existing_parent "$dir")" || die "helper socket ancestors must be private"
}

validate_candidate() {
  local candidate="$1" host_source profile cli=--validate access=:ro
  local -a options=() prompt=()
  host_source="$(candidate_mode "$candidate/config.toml")" || die "cannot read the candidate host source"
  if [ "$host_source" = api ] && [ "${2:-}" != final ]; then API_PREFLIGHT_ONLY=1; fi
  if [ "$host_source" = api ] && [ "${2:-}" = prepare ]; then
    cli=--prepare-api access=""
    options=(--network none)
    if [ "$UNATTENDED" = 1 ]; then prompt=(--no-prompt); fi
    if [ -t 0 ] && [ "$UNATTENDED" = 0 ]; then options+=(-it); fi
  fi
  if [ -n "${SHAZZZBOT_WIZARD_PYTHON:-}" ]; then
    SHAZZZBOT_APP="${SHAZZZBOT_WIZARD_APP:-$SRC}" bounded "$SHAZZZBOT_WIZARD_PYTHON" -I -B \
      "$SRC/tools/setup_config.py" "$cli" "$candidate" "$ROLE" "${prompt[@]}" || die "config validation failed"
  else
    if ! docker image inspect "$(wizard_image)" >/dev/null 2>&1 \
        || { [ "$METHOD" = compose-build ] && [ "$CODE_CHANGED" = 1 ]; }; then
      mark_mutation
      ensure_image
    fi
    docker run --rm "${options[@]}" --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m --cap-drop ALL \
      --security-opt no-new-privileges:true --user 0 -e TMPDIR=/tmp \
      -v "$SRC/tools/setup_config.py:/setup/setup_config.py:ro" -v "$candidate:/candidate$access" \
      "$(wizard_image)" python -I -B /setup/setup_config.py "$cli" /candidate "$ROLE" "${prompt[@]}" \
      || die "config validation failed"
  fi
  if [ "$host_source" = api ] && [ "${2:-}" != final ]; then
    probe_api_candidate "$candidate" || die "Unraid API preflight refused the candidate"
    profile="$(fs bot-mounts "$candidate/config.toml")" || die "cannot read the candidate mount policy"
    if [ "$HELPER" = yes ]; then
      install_helper api "$candidate/.env"
      helper_wire_env "$candidate" attach
      validate_candidate "$candidate" final
    elif [ "$profile" = api-helper ]; then
      local helper_home
      helper_home="$(fs resolve-helper "$HELPER_DIR")" || die "cannot resolve the helper storage"
      helper_inspect profile "$helper_home" api pinned \
        || die "helper profile mismatch or missing pin; review config.json and re-pin interactively"
    fi
    API_PAIR="$(fs api-pair "$candidate")" || die "cannot record the validated API candidate"
    API_PREFLIGHT_ONLY=0
  fi
}

compose_id_refusal() {
  local label="$1" kind="$2" stale file
  [ "${compose_id_hint:-0}" = 1 ] || return 0
  stale="$(fs compose-stale-id "$APP_DIR" "$label" "$ST_ROLE" "$ST_METHOD" "$ST_REF" 2>/dev/null)" || return 0
  [ "$stale" = 1 ] || return 0
  file="$(compose_file)" || return 0
  warn "Set SHAZZZBOT_INSTALL_ID in $APP_DIR/.env to the install_id in $APP_DIR/.setup-identity. Unset any shell override."
  warn "If the default network also has the stale label, service recreation reuses it. Verify it belongs exclusively to project $PROJECT before recreating it from $APP_DIR/$file."
  if [ "$kind" != network ]; then
    warn "On the same Docker engine, verify the affected services and their bind mounts belong to this install."
    warn "Recreate only those services from $APP_DIR/$file with project $PROJECT."
  fi
  warn "Then rerun setup."
}

assert_container() {
  local name="$1" label
  if ! docker container inspect "$name" >/dev/null 2>&1; then return 0; fi
  label="$(docker inspect --format '{{index .Config.Labels "org.shazzzbot.install"}}' "$name")" \
    || die "cannot read the owner of container $name"
  if [ "$label" != "$INSTALL_ID" ]; then
    compose_id_refusal "$label" container
    die "container $name is not owned by this install; left unchanged"
  fi
}

assert_resources() {
  local name ids compose_id_hint=0
  if [[ "$METHOD" = compose-* ]]; then
    if [ "$METHOD" = "${ST_METHOD:-}" ] && [ "${ROLE:-}" = "${ST_ROLE:-}" ] && [ -n "${ST_REF:-}" ] \
        && [ "${REPLAYING:-0}${ROLLING_BACK:-0}" = 00 ]; then compose_id_hint=1; fi
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" || die "cannot list project containers"
    while IFS= read -r name; do [ -z "$name" ] || assert_container "$name"; done <<< "$ids"
    assert_named_resource network "${PROJECT}_default"
  else
    if [ "$ROLE" = bot ]; then assert_named_resource network shazzzbot; fi
    assert_container "$(container)"
    if [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ]; then assert_container shazzzbot-proxy; fi
  fi
}

helper_identity() {
  [ -n "${HELPER_DIR:-}" ] || return 0
  [ -f "$HELPER_DIR/config.json" ] || { [ -d "$HELPER_DIR/generations" ] && [ -f "$HOOK_DIR/script" ]; } || return 0
  fs "$1" "$HELPER_DIR/config.json" "$HELPER_RUNTIME"
}

stop_helper() {
  local timeout deadline identity inspect="${1:-helper_identity}"
  timeout="$("$inspect" signal)" || return 1
  [ -n "$timeout" ] || return 0
  deadline=$((SECONDS + timeout))
  local -x REQUEST_END="$deadline"
  while :; do
    identity="$("$inspect" helper)" || return 1
    [ -n "$identity" ] || return 0
    [ "$SECONDS" -lt "$deadline" ] || { warn "helper did not stop before its active drain deadline"; return 1; }
    sleep 1
  done
}

start_helper() {
  check_helper_launcher
  COMMAND_TIMEOUT=86500 fs start-helper "$HOOK_DIR/script" "$HELPER_DIR/config.json" "$HELPER_DIR/helper.pyz"
}

rollback() {
  rollback_app
}

check_compose_recovery() (
  local file profile found image
  [ -n "$OLD_BOT_IMAGE" ] || return 1
  [ "$ROLE" != bot ] || [ -n "$OLD_PROXY_IMAGE" ] || return 1
  for image in "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE"; do
    [ -n "$image" ] || continue
    [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    found="$(docker image inspect --format '{{.Id}}' "$image")" && [ "$found" = "$image" ] || return 1
  done
  file="$(compose_file)" || return 1
  temp_in -d "$WORK_ROOT/rollback-compose.XXXXXX"
  trap 'rm -rf -- "$TMPF"' EXIT
  fs restore-launch "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" "$APP_RESTORE" "$TMPF" "$file" "$ROLE" || return 1
  fs layout-rollback-compose "$TMPF" "$TMPF/$file" "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE" || return 1
  if [ "$ROLE" = bot ]; then
    profile="$(fs bot-mounts "$TMPF/config.toml")" || return 1
    if [ "$profile" != files ]; then
      compose_from "$TMPF/$file" "$TMPF/.env" config --no-env-resolution --format json shazzzbot 2>/dev/null \
        | fs layout-check-api-mounts "$APP_DIR" "$profile"
      return
    fi
  fi
  compose_from "$TMPF/$file" "$TMPF/.env" config --no-env-resolution --format json "$(service)" >/dev/null 2>&1
)

rollback_app() {
  local since row failed=0
  local -a targets=("$(service)")
  [ "$ROLE" != bot ] || targets+=(docker-proxy)
  export ROLLING_BACK=1
  if [ -n "${LAUNCH_SHA:-}" ] && { [[ "$METHOD" = compose-* ]] || [ -z "$ST_REF" ]; }; then
    rollback_recorded_launch
    return
  fi
  [ -n "$BACKUP_PATH" ] && [ "$BACKUP_PATH" != dry ] || return 1
  if [ -n "${APP_RESTORE:-}" ] && [ "$SERVICE_CHANGED" = 0 ] && [[ "$METHOD" = compose-* ]]; then
    app_restore_files restore-apply
    return
  fi
  if [ -n "${APP_RESTORE:-}" ] && [ "$SERVICE_CHANGED" = 1 ] && [ -n "$ST_REF" ] && [[ "$METHOD" = compose-* ]]; then
    if ! ( assert_resources ) || ! check_compose_recovery; then
      warn "recovery refused the saved Compose launch"
      return 1
    fi
  fi
  if [ -z "$ST_REF" ] && [ "$SERVICE_CHANGED" = 1 ]; then
    if [[ "$METHOD" != compose-* ]] && [ -n "${APP_RESTORE:-}" ]; then
      (drop_candidates && stateless_names_absent) || failed=1
    elif (assert_resources); then
      if [[ "$METHOD" = compose-* ]] && [ -f "$APP_DIR/$(compose_file)" ]; then
        (compose rm -s -f "${targets[@]}") || failed=1
      fi
    else
      failed=1
    fi
  elif [ "$SERVICE_CHANGED" = 1 ] && parking_mode; then
    PARKED_STATE=0; parked_record || PARKED_STATE=$?
    if [ "$PARKED_STATE" = 2 ] || { [ "$PARKED_STATE" = 1 ] && [ "$PARKING_STARTED" = 1 ]; }; then failed=1
    elif [ "$PARKED_STATE" = 0 ] && ! check_parked_owners; then failed=1
    else (drop_candidates) || failed=1; fi
  fi
  if [ "$failed" != 0 ]; then warn "recovery stopped before file restoration; active resources remain"; return 1; fi
  if [ -n "${APP_RESTORE:-}" ]; then
    app_restore_files restore-apply || return 1
  else
    fs restore "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" 0 || return 1
  fi
  if [[ "$METHOD" = compose-* ]] && [ -n "$OLD_BOT_IMAGE$OLD_PROXY_IMAGE" ] && [ "${API_PREFLIGHT_ONLY:-0}" = 0 ]; then
    fs layout-rollback-compose "$APP_DIR" "$APP_DIR/$(compose_file)" "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE" || return 1
  fi
  if [ -z "$ST_REF" ]; then
    say "no previous deployment; fresh install files rolled back; Docker networks, volumes, and images were retained"
    return 0
  fi
  if [ "${DATA_REPLACEMENT:-0}" = 1 ] && [ "${DATA_ORIGINAL:-}" = absent ]; then
    settle_parked check
    return
  fi
  if [ "$SERVICE_CHANGED" = 0 ]; then
    if parking_mode; then
      row="$(container_row "$(container)")" || return 1
      [[ "$row" != *" running" ]] || { healthy now; return; }
      say "the previous $ROLE was not running; it is left stopped"
      return 0
    fi
    healthy now
    return
  fi
  if parking_mode; then rollback_parked; return; fi
  check_launch_env || { warn "relay environment refused before recovery launch"; return 1; }
  since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [ "$METHOD" = compose-build ] || [ "$METHOD" = compose-image ]; then
    restored_api_mounts_match || { warn "recovery refused the restored Compose mount policy"; return 1; }
    say "Starting the previous $ROLE deployment from the saved Compose configuration."
    if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: rollback launch method $METHOD"; fi
    compose up -d --no-build --force-recreate || return 1
  else
    run_containers "$ST_REF" || return 1
  fi
  healthy "$since" previous
}

restore_previous() {
  recover_sets && finish_rollback
}

recover() {
  if [ "$HELPER_ONLY" = 1 ]; then helper_only_recover; return; fi
  [ "$MUTATING" = 1 ] && [ "$COMMITTED" = 0 ] || return 0
  MUTATING=0
  warn "installation failed; restoring the verified backup"
  if restore_previous; then
    [ "${DATA_ORIGINAL:-}" != absent ] || return 0
    if [ -n "$ST_REF" ]; then warn "previous version runs again; recovery health verified"
    else warn "no previous deployment; fresh install files rolled back; Docker networks, volumes, and images were retained"; fi
  else warn "recovery could not be verified; inspect the install and backup $BACKUP_PATH before retrying"; fi
}

DISCOVER_PY='import runpy, sys; sys.path.insert(0, "/app"); runpy.run_module("shazzzbot.discover", run_name="__main__")'

readiness() {
  local phase="${1:-normal}" bot="${2:-}" proxy="${3:-}" component="${4:-all}" daemon result profile=files
  if [ "$ROLE" = bot ] && [ "$component" != proxy ]; then
    profile="$(installed_mounts)" || return 1
    if [ "$profile" != files ]; then
      if [ -z "$bot" ]; then
        if [[ "$METHOD" = compose-* ]]; then bot="$(compose ps -q shazzzbot)" || return 1
        else bot=shazzzbot; fi
      fi
      [ -n "$bot" ] && runtime_mounts_match "$bot" "$profile" "$phase" || return 1
    fi
  fi
  if [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ] && [ "$component" != primary ]; then
    if [ -z "$proxy" ]; then
      if [[ "$METHOD" = compose-* ]]; then proxy="$(compose ps -q docker-proxy)" || return 1
      else proxy=shazzzbot-proxy; fi
    fi
    [ -n "$proxy" ] || return 1
    docker exec "$proxy" haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg >/dev/null 2>&1 || return 1
    [ "$component" != proxy ] || return 0
    daemon="$(docker info --format '{{.ID}}')" || return 1
    [ -n "$daemon" ] || return 1
    if [ -z "$bot" ]; then
      if [[ "$METHOD" = compose-* ]]; then bot="$(compose ps -q shazzzbot)" || return 1
      else bot=shazzzbot; fi
    fi
    [ -n "$bot" ] || return 1
    docker exec "$bot" python -I -B -c \
      'import json,sys,urllib.request; o=urllib.request.build_opener(urllib.request.ProxyHandler({})); r=o.open("http://docker-proxy:2375/info",timeout=5); d=r.read(1048577); sys.exit(len(d)>1048576 or json.loads(d).get("ID")!=sys.argv[1])' \
      "$daemon" >/dev/null 2>&1 || return 1
  fi
  local -a discover=(python -I -B -c "$DISCOVER_PY")
  local -a command=("${discover[@]}")
  if [ "$phase" = trial ]; then
    [[ "$bot" =~ ^[0-9a-f]{64}$ ]] || return 1
    if [ "$ROLE" = bot ]; then command+=(ready-trial /config/config.toml)
    else command+=(ready-relay-trial); fi
    result="$(docker exec "$bot" "${command[@]}" 2>/dev/null)" || return 1
    [ "$result" = '{"result": "trial-ready"}' ]
    return
  fi
  if [ "$ROLE" = bot ]; then
    command+=(ready /config/config.toml)
  else
    command+=(ready-relay)
  fi
  if [ "$profile" != files ]; then
    docker exec "$bot" "${command[@]}" >/dev/null 2>&1 || return 1
    result="$(docker exec "$bot" "${discover[@]}" ready-api 2>/dev/null && printf '.')" || return 1
    [ "$result" = $'{"result": "api-ready"}\n.' ]
  elif [ -n "${2:-}" ]; then
    docker exec "$2" "${command[@]}" >/dev/null 2>&1
  elif [[ "$METHOD" = compose-* ]]; then
    compose exec -T "$(service)" "${command[@]}" >/dev/null 2>&1
  else
    docker exec "$(container)" "${command[@]}" >/dev/null 2>&1
  fi
}

check_pending() {
  if [ -e "$BACKUP_ROOT/pending" ] || [ -L "$BACKUP_ROOT/pending" ]; then
    fs trust "$BACKUP_ROOT/pending" || die "untrusted recovery marker"
    die "an interrupted install needs recovery from $(< "$BACKUP_ROOT/pending"); inspect it before retrying"
  fi
}

assert_image() {
  local label
  label="$(docker image inspect --format '{{index .Config.Labels "org.shazzzbot.install"}}' "$1")" || return 1
  [ "$label" = "$INSTALL_ID" ] || die "image $1 is not owned by this install"
}

capture_images() {
  local name found_image
  [ -n "$ST_METHOD" ] || return 0
  local app_container proxy_container=""
  [ "$ROLE" != bot ] || [ "$METHOD" = bot-only ] || proxy_container=shazzzbot-proxy
  app_container="$(container)" || die "cannot identify application container"
  if [[ "$METHOD" = compose-* ]]; then
    if [ ! -f "$APP_DIR/$(compose_file)" ]; then
      app_container="$(launch_slot_ids "$(service)")" || die "cannot identify current service"
      if [ "$ROLE" = bot ]; then
        proxy_container="$(launch_slot_ids docker-proxy)" || die "cannot identify current proxy"
      fi
      refuse_occupied_without_compose "$app_container" "$proxy_container"
    else
      app_container="$(compose ps -a -q "$(service)")" || die "cannot identify current service"
      if [ "$ROLE" = bot ]; then proxy_container="$(compose ps -a -q docker-proxy)" || die "cannot identify current proxy"; fi
    fi
  fi
  for name in "$app_container" "$proxy_container"; do
    [ -n "$name" ] || continue
    if docker container inspect "$name" >/dev/null 2>&1; then
      assert_container "$name"
      found_image="$(docker inspect --format '{{.Image}}' "$name")" || die "cannot capture the previous image"
      [[ "$found_image" =~ ^sha256:[0-9a-f]{64}$ ]] || die "invalid previous image identity"
      if [ "$name" = "$proxy_container" ]; then OLD_PROXY_IMAGE="$found_image"; else OLD_BOT_IMAGE="$found_image"; fi
    elif [[ "$METHOD" = compose-* ]]; then die "cannot inspect container $name"; fi
    if [ "$ROLE" != bot ] || [ "$METHOD" = bot-only ]; then break; fi
  done
}

assert_named_resource() {
  local kind="$1" name="$2" label
  if ! docker "$kind" inspect "$name" >/dev/null 2>&1; then return 0; fi
  label="$(docker "$kind" inspect --format '{{index .Labels "org.shazzzbot.install"}}' "$name")" || return 1
  if [ "$label" != "$INSTALL_ID" ]; then
    compose_id_refusal "$label" "$kind"
    die "$kind $name is not owned by this install"
  fi
}
