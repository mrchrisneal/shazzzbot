# shellcheck shell=bash

cleanup_api_probe() {
  local label="$1" probe_container probe_network rc=0
  probe_container="$(docker container ls --all -q --no-trunc --filter "label=$label")" || rc=1
  if [ -n "$probe_container" ]; then
    if [[ "$probe_container" =~ ^[0-9a-f]{64}$ ]]; then
      docker container rm -fv "$probe_container" >/dev/null || rc=1
    else rc=1; fi
  fi
  probe_network="$(docker network ls -q --no-trunc --filter "label=$label")" || rc=1
  if [ -n "$probe_network" ]; then
    if [[ "$probe_network" =~ ^[0-9a-f]{64}$ ]]; then
      docker network rm "$probe_network" >/dev/null || rc=1
    else rc=1; fi
  fi
  return "$rc"
}

probe_api_candidate() (
  dry && return 0
  local candidate="$1" target=shazzzbot bridge metadata image probe_id probe_name probe_label
  local -x COMMAND_TIMEOUT=10
  if [[ "$METHOD" = compose-* ]]; then target="${PROJECT}_default"; fi
  image="$(docker image inspect --format '{{.Id}}' "$(wizard_image)")" || die "cannot resolve the API probe image"
  [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || die "invalid API probe image identity"
  if [ "$METHOD" = compose-build ]; then assert_image "$image" || die "cannot verify ownership of the API probe image"; fi

  bridge="$(docker network ls -q --no-trunc --filter "name=^$target\$")" || die "cannot find the API probe network"
  if [ -n "$bridge" ]; then
    [[ "$bridge" =~ ^[0-9a-f]{64}$ ]] || die "ambiguous API probe network"
    metadata="$(docker network inspect --format '{{.Name}} {{.Driver}} {{index .Labels "org.shazzzbot.install"}}' \
      "$bridge")" || die "cannot verify the API probe network"
    [ "$metadata" = "$target bridge $INSTALL_ID" ] || die "API probe needs the owned bridge network"
  fi

  probe_id="$(bounded python3 -I -B -c 'import secrets; print(secrets.token_hex(16))')" \
    || die "cannot name the API probe"
  [[ "$probe_id" =~ ^[0-9a-f]{32}$ ]] || die "invalid API probe identity"
  probe_name="shazzzbot-api-probe-$probe_id"
  probe_label="org.shazzzbot.api-probe=$probe_id"
  trap 'rc=$?; if ! cleanup_api_probe "$probe_label"; then warn "cannot clean up the API probe"; rc=1; fi; exit "$rc"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [ -z "$bridge" ]; then
    bridge="$(docker network create --driver bridge --label "$probe_label" "$probe_name")" \
      || die "cannot create the temporary API probe bridge"
    [[ "$bridge" =~ ^[0-9a-f]{64}$ ]] || die "invalid API probe bridge identity"
  fi
  COMMAND_TIMEOUT=60 docker run --rm --pull never --name "$probe_name" --label "$probe_label" --network "$bridge" \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m --tmpfs /data:ro,noexec,nosuid,size=1m \
    --cap-drop ALL --security-opt no-new-privileges:true --user 0 --memory 512m --pids-limit 128 --log-driver none \
    -v "$SRC/tools/setup_config.py:/setup/setup_config.py:ro" -v "$candidate:/candidate:ro" \
    "$image" python -I -B /setup/setup_config.py --probe-api /candidate
)

runtime_mounts_match() {
  [ "$ROLE" = bot ] || return 0
  local profile="${2:-}" name="${1:-}" actual expected
  if [ -z "$profile" ]; then profile="$(installed_mounts)" || return 1; fi
  [ "$profile" != files ] || return 0
  if [ -z "$name" ]; then
    if [[ "$METHOD" = compose-* ]]; then name="$(compose ps -q shazzzbot)" || return 1
    else name=shazzzbot; fi
  fi
  [ -n "$name" ] || return 1
  if [ "${3:-normal}" != trial ] && { [ -e "${APP_DIR:-}/.setup-data" ] || [ -L "${APP_DIR:-}/.setup-data" ]; }; then
    runtime_data_matches "$name" || return 1
  fi
  local format='{{println (index .Config.Labels "org.shazzzbot.install")}}{{range .Mounts}}'
  format+='{{if not (and (eq .Destination "/tmp") (eq .Type "tmpfs"))}}{{printf "%s %s %t\n" .Destination .Type .RW}}{{end}}{{end}}'
  actual="$(docker inspect --type container --format "$format" "$name")" || return 1
  [ "${actual%%$'\n'*}" = "$INSTALL_ID" ] || return 1
  expected=$'/config/config.toml bind false\n/data bind true'
  if [ "$profile" = api-helper ]; then expected+=$'\n/run/shazzzbot-helper bind false'; fi
  if { [ "${3:-normal}" = trial ] && [ -n "${DATA_GENERATION:-}" ]; } || [ -f "$APP_DIR/.setup-data" ]; then
    expected+=$'\n/run/shazzzbot-upgrade bind false'
  fi
  [ "$(printf '%s\n' "${actual#*$'\n'}" | LC_ALL=C sort)" = "$expected" ]
}

restored_api_mounts_match() {
  [ "$ROLE" = bot ] || return 0
  local profile generation=0
  profile="$(installed_mounts)" || return 1
  [ "$profile" != files ] || return 0
  if [ -f "$APP_DIR/.setup-data" ]; then generation=1; fi
  compose config --no-env-resolution --format json shazzzbot 2>/dev/null \
    | fs layout-check-api-mounts "$APP_DIR" "$profile" "$generation"
}
