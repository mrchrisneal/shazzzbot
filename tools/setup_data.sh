# shellcheck shell=bash

APP_CANDIDATE=""
DATA_ORIGINAL=""
DATA_BIND=""
DATA_REPLACEMENT=0
DATA_NOOP=0
DATA_GENERATION=""
DATA_IMAGE=""
DATA_PROXY_IMAGE=""
DATA_PRIMARY=""
DATA_PROXY=""

data_debug() {
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then printf 'DEBUG: %s\n' "$1" >&2; fi
}

runtime_data_matches() {
  [ ! -e "${APP_DIR:-}/.setup-data" ] && [ ! -L "${APP_DIR:-}/.setup-data" ] && return 0
  local uid="$BOT_UID" slot id="${1:-}"
  [ "$REQUIRE_ROOT" = 1 ] || uid="$(id -u)"
  if [[ ! "$id" =~ ^[0-9a-f]{64}$ ]]; then
    if [[ "$METHOD" = compose-* ]]; then slot="$(service)"; else slot="$(container)"; fi
    id="$(launch_slot_ids "$slot")" && [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
  fi
  fs data-runtime "$APP_DIR" "$INSTALL_ID" "$id" "$ROLE" "$uid"
}

stage_recorded_configs() {
  local owner
  ship_configs stage
  if [ -z "$APP_CANDIDATE" ]; then
    temp_in -d "$WORK_ROOT/candidate.XXXXXX"
    APP_CANDIDATE="$TMPF"
    fs read-private-env "$APP_DIR/.env" "$(id -u)" | fs write "$APP_CANDIDATE/.env" \
      || die "cannot stage the recorded environment"
    if [ "$ROLE" = bot ]; then
      owner="$BOT_UID"
      [ "$REQUIRE_ROOT" = 1 ] || owner="$(id -u)"
      fs private "$APP_DIR/config.toml" "$owner" || die "cannot verify the recorded bot configuration"
      fs read "$APP_DIR/config.toml" | fs write "$APP_CANDIDATE/config.toml" \
        || die "cannot stage the recorded bot configuration"
    fi
  fi
  create_configs "$APP_CANDIDATE"
  persist_docker_gid "$APP_CANDIDATE"
}

data_layout_current() {
  local candidate
  fs drift "$APP_DIR" "$ROLE" "$METHOD" "$REF" >/dev/null 2>&1 || return 1
  cmp -s "$APP_CANDIDATE/.env" "$APP_DIR/.env" || return 1
  if [ "$ROLE" = bot ]; then
    cmp -s "$APP_CANDIDATE/config.toml" "$APP_DIR/config.toml" || return 1
    if [ "$METHOD" != bot-only ]; then
      cmp -s "$SRC/docker-proxy/haproxy.cfg" "$APP_DIR/docker-proxy/haproxy.cfg" || return 1
    fi
  fi
  if [[ "$METHOD" = compose-* ]]; then
    candidate="$(render_install_compose)" || return 1
    [ -f "$APP_DIR/$(compose_file)" ] && [ "$(< "$APP_DIR/$(compose_file)")" = "$candidate" ] || return 1
  fi
  deployment_current || return 1
  if [ "$HELPER" = yes ]; then
    prepare_helper_bundle
    [ "$(helper_inspect current "$HELPER_DIR" "${HELPER_STAGE%/*}")" = 1 ] || return 1
    if [ "$(helper_inspect generation-format "$HELPER_STAGE")" != 2 ]; then helper_running || return 1; fi
    [ "$(helper_inspect env-needed "$APP_DIR" "$HELPER_DIR")" = 0 ] || return 1
  fi
}

recorded_slots_absent() {
  local slots slot id
  if [[ "$METHOD" = compose-* ]]; then
    slots="$(service)"
    if [ "$ROLE" = bot ]; then slots+=$'\n'docker-proxy; fi
  else slots="$(park_services)"; fi
  while IFS= read -r slot; do
    id="$(launch_slot_ids "$slot")" || { warn "Cannot verify that container slot $slot is empty."; return 1; }
    [ -z "$id" ] || { warn "Container slot $slot is occupied; left unchanged."; return 1; }
  done <<< "$slots"
  data_debug "Verified all recorded container slots are empty"
}

prepare_recorded_deployment() {
  local uid="$BOT_UID" config="" slot kept item
  local -a selection
  [ "$REQUIRE_ROOT" = 1 ] || uid="$(id -u)"
  if [ "$ROLE" = bot ]; then config="$APP_CANDIDATE/config.toml"; fi
  if [[ "$METHOD" = compose-* ]]; then slot="$(service)"; else slot="$(container)"; fi
  DATA_ORIGINAL="$(launch_slot_ids "$slot")" || die "cannot identify the previous app container"
  if [ -z "$DATA_ORIGINAL" ]; then
    recorded_slots_absent || die "Cannot reuse retained app data while a recorded slot is occupied or unreadable."
    DATA_ORIGINAL=absent
  fi
  DATA_BIND="$(fs data-installed "$APP_DIR" "$INSTALL_ID" "$DATA_ORIGINAL" "$ROLE" "$uid")" \
    || die "cannot verify the previous app data bind"
  if [ "$DATA_ORIGINAL" != absent ] && data_layout_current; then
    DATA_NOOP=1
    data_debug "Kept the verified data generation for the current deployment"
    say "the $ROLE already runs ${REF:0:12}; nothing to change"
    return 0
  fi
  kept="$(fs data-check-retention "$APP_DIR" "$BACKUP_ROOT" "$INSTALL_ID" "$uid")" \
    || die "cannot verify data retention before replacement"
  if [ -n "$kept" ]; then
    while IFS= read -r item; do warn "Unrecorded data entry kept: $item"; done <<< "$kept"
  fi
  if [ "$MODE" = setup ] && ! confirm "Start the replacement $ROLE after preparing its data clone?" y; then
    DATA_NOOP=1
    data_debug "Replacement declined; kept the previous deployment (no-op=$DATA_NOOP)"
    say "previous deployment left unchanged"
    return 0
  fi
  selection=("$APP_DIR" "$BACKUP_ROOT" "$HELPER_DIR" "$INSTALL_ID" "$DATA_ORIGINAL" "$ROLE"
             "$APP_CANDIDATE/.env" "$config" "$uid")
  [ "$DATA_ORIGINAL" != absent ] || recorded_slots_absent || die "The retained launch changed before staging."
  save_launch_record data || die "Cannot verify the previous launch. No containers will be replaced."
  mark_mutation
  fs data-begin "$BACKUP_PATH" "${selection[@]}" || die "cannot bind the app data copy intent"
  DATA_REPLACEMENT=1
  data_debug "Bound app data intent before live configuration or helper changes (replacement=$DATA_REPLACEMENT)"
  validate_candidate "$APP_CANDIDATE" prepare
  install_helper full "$APP_CANDIDATE/.env"
  helper_wire_env "$APP_CANDIDATE"
  fs data-final-config "$BACKUP_PATH" "$DATA_ORIGINAL" "$ROLE" "$APP_CANDIDATE/.env" "$config" \
    || die "the final staged configuration failed data preflight"
  publish_configs "$APP_CANDIDATE"
  validate_runtime_paths
  install_files
}

data_prepare_images() {
  local reference capability
  reference="$(wizard_image)" || return 1
  DATA_IMAGE="$(docker image inspect --format '{{.Id}}' "$reference")" || return 1
  [[ "$DATA_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  if [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ]; then
    reference="$(proxy_image)" || return 1
    if ! DATA_PROXY_IMAGE="$(docker image inspect --format '{{.Id}}' "$reference" 2>/dev/null)"; then
      COMMAND_TIMEOUT=600 docker pull -q "$reference" >/dev/null || return 1
      DATA_PROXY_IMAGE="$(docker image inspect --format '{{.Id}}' "$reference")" || return 1
    fi
    [[ "$DATA_PROXY_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  fi
  capability="$(docker run --rm --pull never --network none --read-only --cap-drop ALL --entrypoint python "$DATA_IMAGE" \
    -I -B -c 'import sys; sys.path.insert(0, "/app"); from shazzzbot.upgradegate import capability; capability()' \
    )" && [ "$capability" = data-generation-v1 ] || return 1
  data_debug "Verified exact candidate images and data trial support"
}

data_quiesce_and_clone() {
  if [[ "$METHOD" = compose-* ]]; then quiesce_compose || return 1
  else park_containers || return 1; fi
  data_debug "Quiesced the verified previous deployment"
  COMMAND_TIMEOUT=1800 fs data-clone "$BACKUP_PATH" >/dev/null || return 1
  DATA_GENERATION="data.${BACKUP_PATH##*/}"
  DATA_BIND="$APP_DIR/$DATA_GENERATION/data"
  fs data-verify "$BACKUP_PATH" >/dev/null || return 1
  [ "$DATA_ORIGINAL" != absent ] || recorded_slots_absent || return 1
  if [[ "$METHOD" = compose-* ]]; then install_files; fi
  data_debug "Prepared the replacement data bind at $DATA_BIND"
}

data_start_candidates() {
  local slot id entries="" primary proxy=""
  local -a ids=() order=()
  if [[ "$METHOD" = compose-* ]]; then primary="$(service)"; proxy=docker-proxy
  else primary="$(container)"; proxy=shazzzbot-proxy; fi
  if [ -n "$DATA_PROXY_IMAGE" ]; then order+=("$proxy"); fi
  order+=("$primary")
  for slot in "${order[@]}"; do
    id="$(launch_slot_ids "$slot")" && [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    if [ "$slot" = "$primary" ]; then
      DATA_PRIMARY="$id"
      entries+="$slot $id $DATA_IMAGE"$'\n'
    else
      DATA_PROXY="$id"
      entries+="$slot $DATA_PROXY $DATA_PROXY_IMAGE"$'\n'
    fi
    ids+=("$id")
  done
  fs data-register-launch "$BACKUP_PATH" "$METHOD" "$ROLE" "$DOCKER_SOCK" <<< "${entries%$'\n'}" || return 1
  for id in "${ids[@]}"; do held_docker start "$id" >/dev/null || return 1; done
  data_debug "Started the registered data trial container IDs"
}

data_select_candidate() {
  local id
  id="$(fs data-verify-launch "$BACKUP_PATH" "$METHOD" "$ROLE" "$DOCKER_SOCK")" \
    && [ "$id" = "$DATA_PRIMARY" ] || return 1
  watch_file "$APP_DIR/.setup-data"
  fs data-pointer "$BACKUP_PATH" | replace_file "$APP_DIR/.setup-data" || return 1
  seal_file "$APP_DIR/.setup-data"
  data_debug "Published the trial generation selection before the durable decision"
}

data_finish_commit() {
  local ids primary proxy id state
  ids="$(fs data-publish-admission "$BACKUP_PATH" "$METHOD" "$ROLE" "$DOCKER_SOCK")" || return 1
  read -r primary proxy <<< "$ids"
  [[ "$primary" =~ ^[0-9a-f]{64}$ ]] && [[ -z "$proxy" || "$proxy" =~ ^[0-9a-f]{64}$ ]] || return 1
  for id in $proxy "$primary"; do
    state="$(docker inspect --format '{{.State.Status}}' "$id")" || return 1
    case "$state" in
      running|restarting) ;;
      exited|created) held_docker start "$id" >/dev/null || return 1 ;;
      *) return 1 ;;
    esac
  done
  healthy now normal "$primary" "$proxy" || return 1
  fs data-verify-committed "$BACKUP_PATH" "$METHOD" "$ROLE" "$DOCKER_SOCK" >/dev/null || return 1
  data_debug "Verified normal activation of the committed data generation"
}

data_check_rollback() {
  local row slot old
  local -a launch_services launch_tags
  local primary
  if [[ "$METHOD" = compose-* ]]; then primary="$(service)"; else primary="$(container)"; fi
  load_recorded_launch || return 1
  [[ "$METHOD" = compose-* ]] || [ "${#launch_tags[@]}" -eq 0 ] || return 1
  for row in "${launch_services[@]}"; do
    read -r slot old _ <<< "$row"
    if [ "$slot" = "$primary" ]; then
      [[ "$METHOD" != compose-* ]] || [ "$old" = absent ] || return 0
      fs data-check-restore "$BACKUP_PATH" "$old" || return 1
      DATA_ORIGINAL="$old"
      return 0
    fi
  done
  return 1
}

data_verify_rollback() {
  local slot restored
  if [[ "$METHOD" = compose-* ]]; then slot="$(service)"; else slot="$(container)"; fi
  restored="$(launch_slot_ids "$slot")" || return 1
  [ -n "$restored" ] || recorded_slots_absent || return 1
  fs data-restored "$BACKUP_PATH" "${restored:-absent}" || return 1
  if [ -z "$restored" ] && [ "${1:-}" = announce ]; then
    say "Restored the retained data. No previous container was running."
  fi
}

data_finish_rollback() {
  data_verify_rollback announce && fs data-cleanup "$BACKUP_PATH"
}

prepare_app_deployment() {
  if [ -n "$ST_REF" ] && ! dry; then
    stage_recorded_configs
    prepare_recorded_deployment
    return
  fi
  ship_configs
  create_configs
  validate_configs
  persist_docker_gid
  install_files
  install_helper full
  helper_wire_env ""
}
