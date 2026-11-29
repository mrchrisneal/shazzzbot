# shellcheck shell=bash

legacy_app_debug() {
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: $*" >&2; fi
}

legacy_app_leave_alone() {
  [[ "$METHOD" = compose-* ]] || return 1
  case "$1" in
    docker-proxy) [ -z "$OLD_PROXY_IMAGE" ] ;;
    shazzzbot|relay) [ -z "$OLD_BOT_IMAGE" ] ;;
    *) return 1 ;;
  esac
}

legacy_app_slot() {
  local slot="$1" id row identity name image state owner observed_project service_name txn rollback_label expected
  id="$(launch_slot_ids "$slot")" || { warn "Cannot verify the previous container slot $slot."; return 1; }
  if [ -z "$id" ]; then
    expected="$OLD_BOT_IMAGE"
    if [[ "$slot" = docker-proxy || "$slot" = shazzzbot-proxy ]]; then expected="$OLD_PROXY_IMAGE"; fi
    legacy_app_debug "previous slot $slot is absent"
    printf '%s,absent,%s,-,-\n' "$slot" "$expected"
    return
  fi
  row="$(recovery_inspect "$id")" || return 1
  IFS='|' read -r identity name image state owner observed_project service_name txn rollback_label <<< "$row"
  if [ "$identity" != "$id" ] || [ "$owner" != "$INSTALL_ID" ] || [ -n "$txn" ] \
    || [[ ! "$image" =~ ^sha256:[0-9a-f]{64}$ || ! "$state" =~ ^(running|exited|created)$ ]]; then
    legacy_app_debug "slot $slot proof failed: unexpected identity, owner, transaction, image or state"
    warn "Cannot verify the previous container for $slot."
    return 1
  fi
  if [[ "$METHOD" = compose-* ]]; then
    [ "$observed_project" = "$PROJECT" ] && [ "$service_name" = "$slot" ] && [[ "$name" = /* ]] \
      || { legacy_app_debug "slot $slot proof failed: Compose project or service differs"
           warn "The previous container for $slot belongs to another Compose project or service."; return 1; }
  else
    [ -z "$observed_project$service_name" ] && [ "$name" = "/$slot" ] \
      || { warn "The previous container for $slot has an unexpected name or Compose labels."; return 1; }
  fi
  legacy_app_debug "previous slot $slot is $state"
  if [ -n "$rollback_label" ]; then
    if [ -z "$LEGACY_APP_APPROVAL" ] || [ "$rollback_label" != "${BACKUP_PATH##*/}" ]; then
      legacy_app_debug "slot $slot proof failed: unexpected rollback label"
      warn "The previous container for $slot belongs to another recovery."
      return 1
    fi
    printf '%s,%s,%s,-,%s\n' "$slot" "$state" "$image" "$id"
  else printf '%s,%s,%s,%s,-\n' "$slot" "$state" "$image" "$id"; fi
}

legacy_app_slots() {
  local name row state id replacement ids check=0 keep_absent=0
  local -a slots found=() occupied=()
  if [[ "$METHOD" = compose-* ]]; then
    slots=("$(service)")
    [ "$ROLE" != bot ] || slots+=(docker-proxy)
  else mapfile -t slots < <(park_services); fi
  for name in "${slots[@]}"; do
    row="$(legacy_app_slot "$name")" || return 1
    IFS=, read -r _ state _ id replacement <<< "$row"
    if [ "$replacement" != - ]; then found+=("$replacement"); occupied+=("$replacement"); check=1
    elif [ "$state" = absent ]; then
      check=1
      if legacy_app_leave_alone "$name"; then keep_absent=1; fi
    else occupied+=("$id"); fi
    printf '%s\n' "$row"
  done
  if [ "$check" = 1 ] || [[ "$LEGACY_APP_APPROVAL" = *",absent,"* ]]; then
    ids="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.rollback=${BACKUP_PATH##*/}")" || return 1
    if [ "$(LC_ALL=C sort <<< "$ids")" != "$(printf '%s\n' "${found[@]}" | LC_ALL=C sort)" ]; then
      warn "Unexpected transaction-labelled containers. App recovery stays pending."
      return 1
    fi
  fi
  if [ "$keep_absent" = 1 ]; then
    ids="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.install=$INSTALL_ID")" || return 1
    if [ "$(LC_ALL=C sort <<< "$ids")" != "$(printf '%s\n' "${occupied[@]}" | LC_ALL=C sort)" ]; then
      legacy_app_debug "empty-slot proof failed: unexpected install-owned container"
      warn "Unexpected install-owned containers. App recovery stays pending."
      return 1
    fi
    ids="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.txn=${BACKUP_PATH##*/}")" || return 1
    if [ -n "$ids" ]; then
      legacy_app_debug "empty-slot proof failed: install transaction-labelled container exists"
      warn "Unexpected transaction-labelled containers. App recovery stays pending."
      return 1
    fi
    legacy_app_debug "verified empty Compose slots with no recorded image"
  fi
}

legacy_app_plan() {
  fs legacy-app-plan "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" "$BACKUP_ROOT" "$DOCKER_SOCK" "$WORK_ROOT" \
    "$OLD_BOT_IMAGE" "$OLD_PROXY_IMAGE" "$@"
}

legacy_app_check() {
  local rows="$1" mismatches id
  mismatches="$(legacy_app_plan verify "$APP_RESTORE" "$LEGACY_APP_APPROVAL" <<< "$rows")" || return 1
  [ -n "$mismatches" ] || return 0
  while IFS= read -r id; do
    [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    warn "Replacement $id did not join the approved Docker network. App recovery stays pending."
    if [[ "$APP_RESTORE" != done:* ]]; then
      guarded_docker stop "$id" >/dev/null || warn "Could not stop replacement $id."
    fi
  done <<< "$mismatches"
  return 1
}

legacy_app_admission() {
  local rows row slot state image stopped='' result digest spec extra approved command missing=0 description
  local kept_stopped='' kept_absent=''
  local -a stopped_slots=()
  rows="$(legacy_app_slots)" || return 1
  while IFS=, read -r slot state image _; do
    if [ "$state" = absent ]; then
      missing=1
      if [ -z "$image" ] && ! legacy_app_leave_alone "$slot"; then
        warn "Setup cannot recreate $slot: the backup has no recorded image ID. The backup and pending marker are kept."
        return 1
      fi
    fi
    [ "$state" = running ] || stopped_slots=("$slot" "${stopped_slots[@]}")
  done <<< "$rows"
  [ "${#stopped_slots[@]}" -gt 0 ] || return 0
  command="$(recover_command)"
  if [ "${RECOVER:-0}" = 0 ] || ! interactive; then
    description="The previous containers are stopped."
    if [ "$missing" = 1 ]; then description="A previous container is missing."; fi
    warn "$description To verify and restore them, run in a terminal: $command"
    return 1
  fi
  result="$(legacy_app_plan check <<< "$rows")" || return 1
  read -r digest spec extra <<< "$result"
  [[ "$digest" =~ ^[0-9a-f]{64}$ && "$spec" =~ ^[0-9a-f]{64}$ && -z "$extra" ]] || return 1
  for slot in "${stopped_slots[@]}"; do
    if legacy_app_leave_alone "$slot"; then
      if [[ "$rows" = *"$slot,absent,"* ]]; then kept_absent+="${kept_absent:+, }$slot"
      else kept_stopped+="${kept_stopped:+, }$slot"; fi
    elif [ "$missing" = 0 ]; then stopped+="${stopped:+, }$slot"
    elif [[ "$rows" = *"$slot,absent,"* ]]; then stopped+="${stopped:+, then }recreate and start $slot"
    else stopped+="${stopped:+, then }start $slot"; fi
  done
  if [ -n "$kept_stopped$kept_absent" ]; then
    description="Restore the previous files"
    if [ -n "$kept_stopped" ]; then description+=" and leave $kept_stopped stopped"; fi
    if [ -n "$kept_absent" ]; then description+=" and leave $kept_absent absent"; fi
    if [ -n "$stopped" ]; then
      if [ "$missing" = 0 ]; then description+=" and start $stopped"; else description+=", then $stopped"; fi
    fi
  elif [ "$missing" = 0 ]; then description="Restore the previous files and start $stopped"
  else description="Restore the previous files, $stopped"; fi
  if ! confirm "$description?" n; then
    legacy_app_debug "retained app recovery declined"
    warn "App recovery declined. Nothing was changed. To retry, run: $command"
    return 1
  fi
  legacy_app_debug "retained app recovery approved"
  approved="yes|$spec|${rows//$'\n'/;}"
  if ! row="$(legacy_app_slots)" || [ "$row" != "$rows" ]; then
    warn "A retained app slot changed after approval. Nothing was restored."
    return 1
  fi
  HOLD_LOCK=1 legacy_app_plan save "$digest" "$approved" <<< "$row" || return 1
  APP_RESTORE="$digest" LEGACY_APP_APPROVAL="$approved"
  HOLD_LOCK=1 journal_save || return 1
  legacy_app_debug "saved retained app recovery decision"
}

legacy_app_verify() {
  local rows after slot state id replacement primary='' proxy='' entry
  local -a kept=()
  app_restore_files restore-verify || return 1
  rows="$(legacy_app_slots)" || return 1
  legacy_app_check "$rows" || return 1
  while IFS=, read -r slot state _ id replacement; do
    if legacy_app_leave_alone "$slot"; then
      legacy_app_debug "skipping readiness for $slot: approved to remain $state"
      kept+=("$slot,$state")
      continue
    fi
    [ "$state" = running ] || return 1
    if [ "$id" = - ]; then id="$replacement"; fi
    case "$slot" in docker-proxy|shazzzbot-proxy) proxy="$id" ;; *) primary="$id" ;; esac
  done <<< "$rows"
  if [ "${#kept[@]}" = 0 ]; then
    [ -n "$primary" ] && healthy now previous "$primary" "$proxy" || return 1
  elif [ -n "$primary" ]; then
    healthy now previous "$primary" '' primary || return 1
  elif [ -n "$proxy" ]; then
    healthy now previous "$proxy" "$proxy" proxy || return 1
  fi
  after="$(legacy_app_slots)" && [ "$rows" = "$after" ] || return 1
  legacy_app_check "$after" || return 1
  for entry in "${kept[@]}"; do
    slot="${entry%,*}"
    if [[ "$entry" = *,absent ]]; then say "The previous $slot container is still absent."
    else say "The previous $slot container was left stopped."; fi
  done
  legacy_app_debug "verified retained app slots and readiness where required"
}

legacy_app_create() (
  local slot="$1" rows current gid
  local -a argv
  temp_in -d "$WORK_ROOT/legacy-app.XXXXXX" || return 1
  local stage="$TMPF"
  trap 'rm -rf -- "$stage"' EXIT
  rows="$(legacy_app_slots)" || return 1
  legacy_app_plan stage "$APP_RESTORE" "$LEGACY_APP_APPROVAL" "$stage" "$slot" <<< "$rows" || return 1
  if [ -f "$stage/socket-group" ]; then
    IFS= read -r gid < "$stage/socket-group" || return 1
    fs socket-directory "$WORK_ROOT/socket" "$gid" || return 1
  fi
  current="$(legacy_app_slot "$slot")" && [[ "$current" = "$slot,absent,"* ]] || return 1
  legacy_app_debug "creating missing $slot"
  if [[ "$METHOD" = compose-* ]]; then legacy_compose_create "$stage" "$slot"
  else
    mapfile -d '' -t argv < "$stage/argv.$slot" && [ "${#argv[@]}" -gt 0 ] || return 1
    guarded_docker create "${argv[@]}"
  fi
)

legacy_app_resume() {
  local rows row slot state image id current i prefix replacement observed verified joined
  local -a approved
  rows="$(legacy_app_slots)" || return 1
  legacy_app_check "$rows" || return 1
  HOLD_LOCK=1 app_restore_files restore-apply || return 1
  if [[ "$METHOD" = compose-* ]] && { [ -z "$OLD_BOT_IMAGE" ] || { [ "$ROLE" = bot ] && [ -z "$OLD_PROXY_IMAGE" ]; }; }; then
    rows="$(legacy_app_slots)" && legacy_app_check "$rows" || return 1
  fi
  IFS=';' read -r -a approved <<< "${LEGACY_APP_APPROVAL##*|}"
  prefix="${LEGACY_APP_APPROVAL%|*}"
  for ((i = ${#approved[@]} - 1; i >= 0; i--)); do
    row="${approved[i]}"
    IFS=, read -r slot state image id replacement <<< "$row"
    current="$(legacy_app_slot "$slot")" || return 1
    if legacy_app_leave_alone "$slot"; then
      [ "$current" = "$row" ] || { warn "The previous $slot container changed after approval. App recovery stays pending."; return 1; }
      legacy_app_debug "skipping create and start for $slot: approved to remain $state"
      continue
    fi
    if [ "$state" = absent ]; then
      if [ "$replacement" = - ]; then
        if [ "$current" = "$row" ]; then legacy_app_create "$slot" >/dev/null || return 1; fi
        rows="$(legacy_app_slots)" || return 1
        legacy_app_check "$rows" || return 1
        verified="$(awk -F, -v slot="$slot" '$1 == slot' <<< "$rows")"
        current="$(legacy_app_slot "$slot")" && [ "$current" = "$verified" ] || return 1
        IFS=, read -r _ observed _ _ replacement <<< "$verified"
        [[ "$observed" = created && "$replacement" =~ ^[0-9a-f]{64}$ ]] || return 1
        approved[i]="$slot,absent,$image,-,$replacement"
        joined="$(printf '%s;' "${approved[@]}")"
        LEGACY_APP_APPROVAL="$prefix|${joined%;}"
        HOLD_LOCK=1 journal_save || return 1
        legacy_app_debug "saved replacement ID $replacement for $slot"
        current="$(legacy_app_slot "$slot")" && [ "$current" = "$verified" ] || return 1
      fi
      [ "$current" != "$slot,running,$image,-,$replacement" ] || continue
      [[ "$current" = "$slot,created,$image,-,$replacement" ||
         "$current" = "$slot,exited,$image,-,$replacement" ]] || return 1
      id="$replacement"
    else
      [ "$current" != "$slot,running,$image,$id,-" ] || continue
      [ "$current" = "$row" ] && [ "$state" != running ] || return 1
    fi
    legacy_app_debug "starting $slot by approved ID $id"
    guarded_docker start "$id" >/dev/null || return 1
    if [ "$state" = absent ]; then
      rows="$(legacy_app_slots)" && legacy_app_check "$rows" || return 1
    fi
  done
  legacy_app_verify
}
