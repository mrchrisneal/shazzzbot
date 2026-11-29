# shellcheck shell=bash

compose_launch_file() { printf '%s/compose-launch.%s.yaml\n' "$BACKUP_ROOT" "${BACKUP_PATH##*/}"; }
compose_rollback_file() { printf '%s/rollback-compose.%s.yaml\n' "$BACKUP_ROOT" "${BACKUP_PATH##*/}"; }

compose_slot() {
  docker ps -a --no-trunc -q --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=$1"
}

missing_compose_refusal() {
  local file dir setup problem recovery=""
  file="$(compose_file)" || file=compose.yaml
  dir="$(printf '%q' "$APP_DIR")"
  setup="$(setup_command_prefix)"
  problem="$APP_DIR/$file is missing"
  [ "${2:-}" != mismatch ] ||
    problem="The previous $APP_DIR/$file and its settings do not match the containers they launched, or this setup run's backup cannot be verified,"
  [ "${2:-}" != late ] || problem="A verified prior copy of $APP_DIR/$file is not in this setup run's backup"
  if [ -n "${2:-}" ]; then
    recovery="If recovery then reports that the backup cannot be verified, keep $BACKUP_PATH and the pending marker,"
    recovery+=" restore the files under $BACKUP_PATH/app from copies that match their recorded digests, and rerun setup to"
    recovery+=" finish recovery. After recovery succeeds:"
  fi
  die "$problem and the recorded Compose slot $1 is occupied. Setup left the containers" \
    "unchanged because it cannot verify rollback. $recovery" \
    "Restore $APP_DIR/$file from a verified copy for this install" \
    "under $BACKUP_ROOT/<snapshot>/app/$file and retry. If no matching copy exists, run" \
    "'$setup --uninstall --role $ROLE --dir $dir' to remove the deployment and keep its data." \
    "Then run '$setup --action reinstall --role $ROLE --dir $dir'."
}

refuse_occupied_without_compose() {
  [ "${ACTION:-}" != migrate ] || return 0
  [ -z "$2" ] || missing_compose_refusal docker-proxy
  [ -z "$1" ] || missing_compose_refusal "$(service)"
}

compose_rollback_ready() {
  local row slot old file
  local -a launch_services launch_tags
  [[ "$METHOD" = compose-* ]] || return 0
  load_recorded_launch || return 1
  file="$(compose_file)" || return 1
  for row in "${launch_services[@]}"; do
    read -r slot old _ <<< "$row"
    [ "$old" != absent ] || continue
    watch_file "$APP_DIR/$file"
    fs prior-file "$BACKUP_PATH" app "$file" || missing_compose_refusal "$slot" late
    stage_compose_rollback check || missing_compose_refusal "$slot" mismatch
    if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: previous Compose launch verified before replacement"; fi
    return 0
  done
}

recovery_inspect() {
  local row format='{{.Id}}|{{.Name}}|{{.Image}}|{{.State.Status}}|{{index .Config.Labels "org.shazzzbot.install"}}'
  local label
  for label in com.docker.compose.project com.docker.compose.service org.shazzzbot.txn org.shazzzbot.rollback; do
    format+="|{{with index .Config.Labels \"$label\"}}{{.}}{{end}}"
  done
  row="$(docker inspect --format "$format" "$1")" || return 1
  [[ "$row" =~ ^([a-zA-Z0-9:/_.-]*\|){8}[a-zA-Z0-9_.-]*$ ]] || return 1
  printf '%s\n' "$row"
}

launch_slot_ids() {
  local slot="$1" id row name
  if [[ "$METHOD" = compose-* ]]; then
    id="$(compose_slot "$slot")" || return 1
    [[ -z "$id" || "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    for name in "$PROJECT-$slot-1" "${PROJECT}_${slot}_1"; do
      row="$(container_row "$name")" || return 1
      [ -z "$row" ] || [ "${row%% *}" = "$id" ] || return 1
    done
  else
    row="$(container_row "$slot")" || return 1
    id="${row%% *}"
  fi
  [[ -z "$id" || "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
  printf '%s' "$id"
}

load_recorded_launch() {
  local services tags
  services="$(fs launch-rows "$(journal_file)" "${BACKUP_PATH##*/}" services)" || return 1
  tags="$(fs launch-rows "$(journal_file)" "${BACKUP_PATH##*/}" tags)" || return 1
  [ -n "$services" ] || return 1
  mapfile -t launch_services <<< "$services"
  launch_tags=()
  if [ -n "$tags" ]; then mapfile -t launch_tags <<< "$tags"; fi
}

candidate_ids() {
  local txn="${BACKUP_PATH##*/}" ids id slot old row
  local -a expected=()
  ids="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.txn=$txn")" || return 1
  for row in "${launch_services[@]}"; do
    read -r slot old _ <<< "$row"
    id="$(launch_slot_ids "$slot")" || return 1
    if [ -z "$id" ] || [ "$id" = "$old" ]; then continue; fi
    row="$(recovery_inspect "$id")" || return 1
    [[ "$row" = "$id|"* && "$row" != *$'\n'* ]] || return 1
    if [[ "$METHOD" = compose-* ]]; then
      if [ "$old" != absent ] && [[ "$row" = *"|$INSTALL_ID|$PROJECT|$slot||$txn" ]]; then continue; fi
      [[ "$row" = *"|$INSTALL_ID|$PROJECT|$slot|$txn|" ]] || return 1
    else
      [[ "$row" = "$id|/$slot|"* && "$row" = *"|$INSTALL_ID|||$txn|" ]] || return 1
    fi
    expected+=("$id")
  done
  if [ "${#expected[@]}" = 0 ]; then [ -z "$ids" ]; return; fi
  [ "$(printf '%s\n' "${expected[@]}" | LC_ALL=C sort)" = "$(LC_ALL=C sort <<< "$ids")" ] || return 1
  printf '%s\n' "${expected[@]}"
}

compose_slot_changed() {
  warn "Compose slot $1 changed during launch. Setup refused to replace or start an unverified container."
  return 1
}

retire_compose_slot() {
  local slot="$1" old="$2" image="$3" state="$4" id
  id="$(launch_slot_ids "$slot")" && [ "$id" = "$old" ] \
    && check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || return 1
  if [ "$state" = running ]; then
    guarded_docker stop "$old" >/dev/null || return 1
    state=exited
  fi
  id="$(launch_slot_ids "$slot")" && [ "$id" = "$old" ] \
    && check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || return 1
  guarded_docker rm "$old" >/dev/null
}

quiesce_compose() {
  local id row slot old image state i
  local -a launch_services launch_tags
  load_recorded_launch || return 1
  for row in "${launch_services[@]}"; do
    read -r slot old image state _ <<< "$row"
    if [ "$old" != absent ]; then local_recovery_image "$image" || return 1; fi
    if ! id="$(launch_slot_ids "$slot")" || [ "${id:-absent}" != "$old" ]; then
      compose_slot_changed "$slot"
      return 1
    fi
    [ -z "$id" ] || check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || {
      compose_slot_changed "$slot"
      return 1
    }
  done
  for ((i=${#launch_services[@]}-1; i>=0; i--)); do
    read -r slot old image state _ <<< "${launch_services[i]}"
    if [ "$old" = absent ]; then continue; fi
    retire_compose_slot "$slot" "$old" "$image" "$state" || {
      compose_slot_changed "$slot"
      return 1
    }
  done
}

start_compose_candidate() {
  local override ids id row slot
  local -a launch_services launch_tags extra=() images=()
  load_recorded_launch || return 1
  override="$(compose_launch_file)" || return 1
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    extra=(--pull never)
    images=("$DATA_IMAGE" "$DATA_PROXY_IMAGE")
  else
    quiesce_compose || return 1
  fi
  fs compose-override "$override" "${BACKUP_PATH##*/}" "$ROLE" "${images[@]}" || return 1
  compose --launch-override "$override" up --no-start --no-build --no-recreate "${extra[@]}" || return 1
  if ! ids="$(candidate_ids)" || [ -z "$ids" ]; then
    compose_slot_changed "inventory"
    return 1
  fi
  for row in "${launch_services[@]}"; do
    read -r slot _ <<< "$row"
    if ! id="$(launch_slot_ids "$slot")" || [[ $'\n'"$ids"$'\n' != *$'\n'"$id"$'\n'* ]]; then
      compose_slot_changed "$slot"
      return 1
    fi
  done
  [ "${DATA_REPLACEMENT:-0}" != 1 ] || return 0
  while IFS= read -r id; do
    guarded_docker start "$id" >/dev/null || return 1
  done <<< "$ids"
}

local_recovery_image() {
  local image="$1" found
  found="$(docker image inspect --format '{{.Id}}' "$image")" && [ "$found" = "$image" ] && return 0
  warn "Missing recorded image $image. Restore it from a trusted local backup, then rerun setup.sh."
  return 1
}

legacy_compose_create() {
  local stage="$1" slot="$2"
  compose_from "$stage/legacy-compose.yaml" "$stage/.env" --legacy-recovery \
    up --no-start --no-deps --no-recreate --no-build --pull never "$slot" \
    || { warn "Could not create the previous $slot container from the approved Compose files."; return 1; }
}

check_compose_spec() {
  local file="$1" env_file="$2" config="$3" slot="$4" image="$5" profile=files
  shift 5
  if [ "$slot" = shazzzbot ]; then profile="$(fs bot-mounts "$config")" || return 1; fi
  compose_from "$file" "$env_file" config --no-env-resolution --format json "$slot" 2>/dev/null \
    | fs compose-mounts "$APP_DIR" "$slot" "$INSTALL_ID" "${BACKUP_PATH##*/}" "$image" "$profile" "$@"
}

prepare_compose_rollback() {
  if [ -z "$OLD_BOT_IMAGE$OLD_PROXY_IMAGE" ]; then return 0; fi
  if [ -n "$ROLLBACK_COMPOSE_SHA" ]; then
    if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: Reusing the recorded Compose rollback file"; fi
    fs compose-rollback-check "$(compose_rollback_file)" "$ROLLBACK_COMPOSE_SHA"
    return
  fi
  local checksum
  checksum="$(stage_compose_rollback)" || return 1
  [[ "$checksum" =~ ^[0-9a-f]{64}$ ]] || return 1
  ROLLBACK_COMPOSE_SHA="$checksum"
  journal_save
}

stage_compose_rollback() (
  local file row slot old image before without_notify ports captured mode="${1:-save}"
  local -a launch_services launch_tags
  load_recorded_launch || return 1
  file="$(compose_file)" || return 1
  if [ "$mode" = check ]; then
    for row in "${launch_services[@]}"; do
      read -r slot old image _ <<< "$row"
      [ "$old" != absent ] || continue
      captured="$OLD_BOT_IMAGE"
      [ "$slot" != docker-proxy ] || captured="$OLD_PROXY_IMAGE"
      [ "$image" = "$captured" ] || return 1
    done
    APP_RESTORE="$(fs restore-plan "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" app)" || return 1
  fi
  temp_in -d "$WORK_ROOT/rollback-compose.XXXXXX" || return 1
  trap 'rm -rf -- "$TMPF"' EXIT
  fs restore-launch "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" "$APP_RESTORE" "$TMPF" "$file" "$ROLE" || return 1
  fs layout-rollback-compose "$TMPF" "$TMPF/$file" "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE" "${BACKUP_PATH##*/}" \
    "$(journal_file)" || return 1
  for row in "${launch_services[@]}"; do
    read -r slot old image _ before without_notify ports <<< "$row"
    [ "$old" != absent ] || continue
    local_recovery_image "$image" || return 1
    check_compose_spec "$TMPF/$file" "$TMPF/.env" "$TMPF/config.toml" "$slot" "$image" "$before" "$without_notify" "$ports" || return 1
  done
  [ "$mode" != check ] || return 0
  fs compose-rollback-save "$(compose_rollback_file)" "$TMPF/$file"
)

recovery_tag_id() {
  local tag="$1" current owner
  current="$(docker image ls --no-trunc -q --filter "reference=$tag")" || return 1
  if [ -z "$current" ]; then return 0; fi
  [[ "$current" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  if ! owner="$(docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.shazzzbot.install"}}' "$tag")" \
    || [ "$owner" != "$current|$INSTALL_ID" ]; then
    warn "Tag $tag is not owned by this install." >&2
    return 1
  fi
  printf '%s' "$current"
}

check_recovery_tags() {
  local row tag old current
  for row in "${launch_tags[@]}"; do
    read -r tag old <<< "$row"
    current="$(recovery_tag_id "$tag")" || return 1
    if [ "$old" != absent ]; then
      if [ -z "$current" ]; then
        warn "Missing recorded tag $tag. Restore it from a trusted local backup, then rerun setup.sh."
        return 1
      fi
      local_recovery_image "$old" || return 1
    fi
  done
}

restore_recovery_tags() {
  local row tag old current
  check_recovery_tags || return 1
  for row in "${launch_tags[@]}"; do
    read -r tag old <<< "$row"
    current="$(recovery_tag_id "$tag")" || return 1
    if [ "$old" = absent ]; then
      [ -z "$current" ] || guarded_docker image rm --no-prune "$tag" >/dev/null || return 1
    elif [ "$current" != "$old" ]; then
      [ -n "$current" ] && guarded_docker tag "$old" "$tag" || return 1
    fi
  done
}

check_old_compose_slot() {
  local slot="$1" prior="$2" image="$3" state="$4" id="$5" row
  local txn="${BACKUP_PATH##*/}"
  row="$(recovery_inspect "$id")" || return 1
  [[ "$row" = "$id|"* && "$row" != *$'\n'* ]] || return 1
  if [ "$id" = "$prior" ]; then
    [[ "$row" = *"|$image|$state|$INSTALL_ID|$PROJECT|$slot|"* ||
       ( "${6:-}" = pending && "$state" = running && "$row" = *"|$image|exited|$INSTALL_ID|$PROJECT|$slot|"* ) ]]
  elif [ "$state" = running ]; then
    [[ "$row" = *"|$image|running|$INSTALL_ID|$PROJECT|$slot||$txn" ||
       ( "${6:-}" = pending && "$row" = *"|$image|created|$INSTALL_ID|$PROJECT|$slot||$txn" ) ]]
  else
    [[ "$row" = *"|$image|created|$INSTALL_ID|$PROJECT|$slot||$txn" ]]
  fi
}

verify_recorded_launch() (
  local row id slot old image state tags before without_notify ports fresh='' file=''
  local -a launch_services launch_tags
  load_recorded_launch || return 1
  if [ "$SERVICE_CHANGED" = 1 ]; then
    tags="$(candidate_ids)" && [ -z "$tags" ] || return 1
  fi
  if [ -n "$ROLLBACK_COMPOSE_SHA" ]; then
    file="$(compose_rollback_file)" || return 1
    fs compose-rollback-check "$file" "$ROLLBACK_COMPOSE_SHA" || return 1
    temp_in -d "$WORK_ROOT/check-compose.XXXXXX" || return 1
    trap 'rm -rf -- "$TMPF"' EXIT
  fi
  for row in "${launch_services[@]}"; do
    read -r slot old image state before without_notify ports <<< "$row"
    id="$(launch_slot_ids "$slot")" || return 1
    if [ "$old" = absent ]; then [ -z "$id" ] || return 1; continue; fi
    [ -n "$id" ] && check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || return 1
    if [ -n "$file" ] && [ "$id" != "$old" ]; then
      launch_inspect "$id" >"$TMPF/mounts" || return 1
      check_compose_spec "$file" "$APP_DIR/.env" "$APP_DIR/config.toml" "$slot" "$image" "$before" "$without_notify" "$ports" "$TMPF/mounts" || return 1
    fi
    if [ "$slot" = "$(service)" ] && [ "$state" = running ]; then fresh=1; fi
  done
  if [ "$BUILD_STARTED" = 1 ]; then
    for row in "${launch_tags[@]}"; do
      read -r slot old <<< "$row"
      image="$(docker image ls --no-trunc -q --filter "reference=$slot")" || return 1
      [ "${image:-absent}" = "$old" ] || return 1
    done
  fi
  [ -z "$fresh" ] || healthy now
)

restore_compose_slots() (
  local slot old image state id row file before without_notify ports since=""
  local -a order=("$(service)")
  [ "$ROLE" != bot ] || order=(docker-proxy "${order[@]}")
  [ -n "$ROLLBACK_COMPOSE_SHA" ] || { [ -z "$OLD_BOT_IMAGE$OLD_PROXY_IMAGE" ]; return; }
  file="$(compose_rollback_file)" || return 1
  fs compose-rollback-check "$file" "$ROLLBACK_COMPOSE_SHA" && check_launch_env || return 1
  temp_in -d "$WORK_ROOT/restore-compose.XXXXXX" || return 1
  trap 'rm -rf -- "$TMPF"' EXIT
  say "Restoring the previous $ROLE Compose launch."
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: rollback launch method $METHOD"; fi
  for slot in "${order[@]}"; do
    for row in "${launch_services[@]}"; do
      [[ "$row" = "$slot "* ]] && break
    done
    read -r slot old image state before without_notify ports <<< "$row"
    [ "$old" != absent ] || continue
    check_compose_spec "$file" "$APP_DIR/.env" "$APP_DIR/config.toml" "$slot" "$image" "$before" "$without_notify" "$ports" || return 1
    id="$(launch_slot_ids "$slot")" || return 1
    if [ -z "$id" ]; then
      compose_from "$file" "$APP_DIR/.env" up --no-start --no-build --no-deps --no-recreate --pull never "$slot" || return 1
      id="$(launch_slot_ids "$slot")" && [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    fi
    check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" pending || return 1
    if [ "$id" != "$old" ]; then
      launch_inspect "$id" >"$TMPF/mounts" || return 1
      check_compose_spec "$file" "$APP_DIR/.env" "$APP_DIR/config.toml" "$slot" "$image" "$before" "$without_notify" "$ports" "$TMPF/mounts" || return 1
    fi
    if [ "$state" = running ] && ! check_old_compose_slot "$slot" "$old" "$image" "$state" "$id"; then
      check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" pending || return 1
      if [ "$slot" = "$(service)" ]; then since="$(date -u +%Y-%m-%dT%H:%M:%SZ)" || return 1; fi
      guarded_docker start "$id" >/dev/null || return 1
    fi
    check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || return 1
  done
  [ -z "$since" ] || healthy "$since" previous
)

rollback_recorded_launch() {
  local row ids id slot old image state
  local -a launch_services launch_tags
  load_recorded_launch || return 1
  if [ "$BUILD_STARTED" = 1 ]; then check_recovery_tags || return 1; fi
  if [ "$SERVICE_CHANGED" = 0 ]; then
    for row in "${launch_services[@]}"; do
      read -r slot old image state _ <<< "$row"
      id="$(launch_slot_ids "$slot")" || return 1
      [ "${id:-absent}" = "$old" ] || return 1
      [ -z "$id" ] || check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" || return 1
    done
  else
    if [[ "$METHOD" = compose-* ]]; then ( assert_resources ) || return 1; fi
    ids="$(candidate_ids)" || { warn "Unexpected container in the recorded launch; app recovery stopped."; return 1; }
    for row in "${launch_services[@]}"; do
      read -r slot old image state _ <<< "$row"
      [ "$old" != absent ] || continue
      local_recovery_image "$image" || return 1
      id="$(launch_slot_ids "$slot")" || return 1
      [ -z "$id" ] || [[ $'\n'"$ids"$'\n' = *$'\n'"$id"$'\n'* ]] \
        || check_old_compose_slot "$slot" "$old" "$image" "$state" "$id" pending || return 1
    done
    while IFS= read -r id; do
      [ -n "$id" ] || continue
      row="$(candidate_ids)" && [[ $'\n'"$row"$'\n' = *$'\n'"$id"$'\n'* ]] || return 1
      guarded_docker rm -f "$id" >/dev/null || return 1
    done <<< "$ids"
    [ "$REPLAYING" = 0 ] || sleep "$REPLAY_SETTLE" || return 1
    ids="$(candidate_ids)" && [ -z "$ids" ] || return 1
  fi
  app_restore_files restore-apply || return 1
  if [ "$SERVICE_CHANGED" = 1 ] && [[ "$METHOD" = compose-* ]]; then restore_compose_slots || return 1; fi
  if [ "$BUILD_STARTED" = 1 ]; then restore_recovery_tags || return 1; fi
  verify_recorded_launch
}
