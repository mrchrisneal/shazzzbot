# shellcheck shell=bash

TXN_RE='^[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}$'
PARKING_STARTED=0
ROLLED_BACK=0
REPLAYING=0
REPLAY_SETTLE="${SHAZZZBOT_REPLAY_SETTLE:-30}"
APP_RESTORE=''
HELPER_RESTORE=''
LEGACY_RECOVERY=0
LAUNCH_SHA=''
ROLLBACK_COMPOSE_SHA=''
BUILD_STARTED=0
LEGACY_APP_APPROVAL=''

# shellcheck source=tools/setup_helper_recovery.sh
. "${BASH_SOURCE[0]%/*}/setup_helper_recovery.sh"

journal_file() { printf '%s/journal.%s\n' "${BACKUP_ROOT:?}" "${BACKUP_PATH##*/}"; }
commit_file() { printf '%s/commit.%s\n' "$BACKUP_ROOT" "$1"; }

journal_save() {
  [[ "${BACKUP_PATH##*/}" =~ $TXN_RE ]] || return 0
  if [ "$HELPER_ONLY" = 1 ]; then
    helper_transaction save-recovery "$BACKUP_PATH" "$HELPER_CHANGED" "$HELPER_WAS_RUNNING" "$COMMITTED" "$HELPER_RESTORE"
    return
  fi
  fs journal-save "$(journal_file)" "${BACKUP_PATH##*/}" role="$ROLE" method="$METHOD" app_dir="$APP_DIR" \
    backup_root="$BACKUP_ROOT" helper_dir="$HELPER_DIR" hook_dir="$HOOK_DIR" install_id="$INSTALL_ID" \
    docker_sock="$DOCKER_SOCK" st_ref="$ST_REF" old_bot_image="$OLD_BOT_IMAGE" old_proxy_image="$OLD_PROXY_IMAGE" \
    helper_was_running="$HELPER_WAS_RUNNING" service_changed="$SERVICE_CHANGED" helper_changed="$HELPER_CHANGED" \
    parking_started="$PARKING_STARTED" committed="$COMMITTED" rolled_back="$ROLLED_BACK" \
    app_restore="$APP_RESTORE" helper_restore="$HELPER_RESTORE" legacy="$LEGACY_RECOVERY" \
    launch_sha="$LAUNCH_SHA" compose_restore_sha="$ROLLBACK_COMPOSE_SHA" build_started="$BUILD_STARTED" \
    legacy_app_approval="$LEGACY_APP_APPROVAL" || return 1
  if [ "$HELPER_CHANGED$COMMITTED$ROLLED_BACK" = 100 ] && [ "${RECOVERING_SETS:-0}" = 0 ]; then
    fs helper-recovery-guard "$HELPER_DIR" "$BACKUP_PATH" || return 1
  fi
}

launch_file() { printf '%s/launch.%s.json\n' "${BACKUP_ROOT:?}" "${BACKUP_PATH##*/}"; }
drop_launch_record() {
  [ -z "$LAUNCH_SHA" ] || rm -f -- "$(launch_file)" "$(compose_launch_file)" "$(compose_rollback_file)"
}

launch_inspect() {
  docker inspect --format '{"mounts":{{json .Mounts}},"ports":{{json .HostConfig.PortBindings}}}' "$1"
}

launch_service_rows() {
  local svc id row owner seen_project slot image state extra name
  local -a fingerprints
  local format='{{.Id}}|{{.Image}}|{{.State.Status}}|{{index .Config.Labels "org.shazzzbot.install"}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}'
  for svc in "$@"; do
    if [[ "$METHOD" = compose-* ]]; then
      id="$(docker ps -a --no-trunc -q --filter "label=com.docker.compose.project=$PROJECT" \
        --filter "label=com.docker.compose.service=$svc")" || return 1
      if [ -z "$ST_REF" ]; then
        for name in "$PROJECT-$svc-1" "${PROJECT}_${svc}_1"; do
          row="$(container_row "$name")" && [ -z "$row" ] || return 1
        done
      fi
    else
      row="$(container_row "$svc")" || return 1
      id="${row%% *}"
    fi
    if [ -z "$id" ]; then printf 'service %s absent\n' "$svc"; continue; fi
    [[ -n "$ST_REF" && "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    row="$(docker inspect --format "$format" "$id")" || return 1
    IFS='|' read -r name image state owner seen_project slot extra <<< "$row"
    [ "$name" = "$id" ] && [ "$owner" = "$INSTALL_ID" ] && [ -z "$extra" ] \
      && [[ "$row" != *$'\n'* && "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    if [[ ! "$state" =~ ^(running|exited|created)$ ]]; then
      warn "container $svc is $state; left unchanged"
      return 1
    fi
    fingerprints=()
    if [[ "$METHOD" = compose-* ]]; then
      [ "$seen_project" = "$PROJECT" ] && [ "$slot" = "$svc" ] || return 1
      row="$(launch_inspect "$id" | fs compose-mount-fingerprints "$APP_DIR")" || return 1
      read -r -a fingerprints <<< "$row"
      [ "${#fingerprints[@]}" = 3 ] || return 1
    fi
    printf 'service %s %s %s %s' "$svc" "$id" "$image" "$state"
    if [ "${#fingerprints[@]}" -gt 0 ]; then printf ' %s' "${fingerprints[@]}"; fi
    printf '\n'
  done
}

launch_tag_rows() {
  local tag ids row id owner
  for tag in "$DEV_IMAGE" "$PREV_IMAGE"; do
    ids="$(docker image ls --no-trunc -q --filter "reference=$tag")" || return 1
    if [ -z "$ids" ]; then printf 'tag %s absent\n' "$tag"; continue; fi
    [[ "$ids" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    row="$(docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.shazzzbot.install"}}' "$tag")" || return 1
    IFS='|' read -r id owner <<< "$row"
    [ "$id" = "$ids" ] && [ "$owner" = "$INSTALL_ID" ] || return 1
    printf 'tag %s %s\n' "$tag" "$id"
  done
}

save_launch_record() {
  [ -z "$LAUNCH_SHA" ] || return 0
  local compose_project="" file="" rows
  local -a slots=()
  if [[ "$METHOD" = compose-* ]]; then
    compose_project="$PROJECT"
    file="$(compose_file)" || return 1
    slots=("$(service)")
    [ "$ROLE" != bot ] || slots+=(docker-proxy)
  else
    [ -z "$ST_REF" ] || [ "${1:-}" = data ] || return 0
    mapfile -t slots < <(park_services)
  fi
  backup_now
  rows="$(launch_service_rows "${slots[@]}" && { [ "$METHOD" != compose-build ] || launch_tag_rows; })" || return 1
  LAUNCH_SHA="$(fs launch-save "$(launch_file)" "${BACKUP_PATH##*/}" role="$ROLE" method="$METHOD" \
    project="$compose_project" \
    compose_file="$file" app_dir="$APP_DIR" backup_root="$BACKUP_ROOT" helper_dir="$HELPER_DIR" hook_dir="$HOOK_DIR" \
    install_id="$INSTALL_ID" docker_sock="$DOCKER_SOCK" st_ref="$ST_REF" <<< "$rows")" || return 1
  [[ "$LAUNCH_SHA" =~ ^[0-9a-f]{64}$ ]] || return 1
  say "Recorded the previous launch for ${BACKUP_PATH##*/}."
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: launch record method $METHOD"; fi
}

record_build_intent() {
  save_launch_record build || die "Cannot record the previous Compose build and tags. Nothing will be rebuilt."
  BUILD_STARTED=1
  mark_mutation
}

commit_ids() {
  local file lines=() i
  file="$(commit_file "$1")"
  [ -e "$file" ] || [ -L "$file" ] || return 1
  [ -f "$file" ] && [ ! -L "$file" ] && mapfile -t lines < "$file" || return 2
  [ "$(tail -c 1 "$file" | od -An -tx1 | tr -d ' ')" = 0a ] && [ "${lines[0]:-}" = "txn $1" ] || return 2
  for ((i = 1; i < ${#lines[@]}; i++)); do [[ "${lines[i]}" =~ ^[0-9a-f]{64}$ ]] || return 2; done
  COMMIT_IDS=("${lines[@]:1}")
}

commit_record() {
  local txn="${BACKUP_PATH##*/}" ids="" row name id state
  parked_record || { [ "$?" = 1 ] && return 0; warn "the container inventory $(parked_file) is unreadable"; return 1; }
  for row in "${PARKED_ROWS[@]}"; do
    read -r name id state <<< "$row"
    [[ ! "$id" =~ ^[0-9a-f]{64}$ ]] || ids+="$id"$'\n'
  done
  printf 'txn %s\n%s' "$txn" "$ids" | fs write "$(commit_file "$txn")"
}

remove_committed() {
  local txn="$1" id name failed=0
  commit_ids "$txn" || { [ "$?" = 1 ] && return 0; warn "the commit record $(commit_file "$txn") is unreadable"; return 1; }
  for id in "${COMMIT_IDS[@]+"${COMMIT_IDS[@]}"}"; do
    if ! name="$(docker inspect --format '{{.Name}}' "$id" 2>/dev/null)"; then
      name="$(docker ps -a -q --no-trunc --filter "id=$id")" && [ -z "$name" ] && continue
      warn "cannot confirm that kept container $id is gone; the next setup run removes it"
      failed=1
      continue
    fi
    if [[ "$name" != /*-prev-"$txn" ]] || ! held_docker rm "$id" >/dev/null; then
      warn "cannot remove kept container ${name#/}; the next setup run removes it"
      failed=1
    fi
  done
  [ "$failed" = 0 ] || return 1
  if [ "${2:-}" = keep-journal ]; then
    rm -f -- "$BACKUP_ROOT/parked.$txn" "$(commit_file "$txn")"
  else
    rm -f -- "$BACKUP_ROOT/parked.$txn" "$BACKUP_ROOT/journal.$txn" "$(commit_file "$txn")"
  fi
}

start_parking() {
  PARKING_STARTED=1
  journal_save
}

commit_install() {
  COMMITTED=1
  journal_save || { COMMITTED=0; return 1; }
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then data_debug "Saved the durable app and helper commit"; fi
  finish_commit
}

drop_marker() {
  if rm -f -- "$BACKUP_ROOT/pending" && [ ! -e "$BACKUP_ROOT/pending" ] && [ ! -L "$BACKUP_ROOT/pending" ] \
    && { [ ! -d "$BACKUP_ROOT" ] || sync -- "$BACKUP_ROOT"; }; then return 0; fi
  warn "cannot remove the recovery marker $BACKUP_ROOT/pending"
  return 1
}

finish_run() {
  if ! dry && [ "$COMMITTED" = 0 ] && [ "$HELPER_CHANGED" = 1 ] \
      && [ -d "$HELPER_DIR/generations" ]; then
    commit_install || die "cannot finish the committed helper generation"
    return
  fi
  dry || { drop_marker && drop_launch_record && rm -f -- "$(journal_file)"; } || die "cannot finish this setup run"
  COMMITTED=1
}

finish_rollback() {
  ROLLED_BACK=1
  HOLD_LOCK=1 journal_save || { warn "cannot save the recovery journal"; return 1; }
  if [ "$LEGACY_RECOVERY" = 0 ] && [ -n "$ST_REF" ] && [ -z "$LAUNCH_SHA" ]; then
    fs identity "$APP_DIR" "$ROLE" "$METHOD" "$ST_REF" || { warn "cannot record recovered identity"; return 1; }
  fi
  if [ "$HELPER_CHANGED" = 1 ]; then fs helper-recovery-clear "$HELPER_DIR" "$BACKUP_PATH" || return 1; fi
  rm -f -- "$(parked_file)"
  drop_marker || return 1
  drop_launch_record || return 1
  rm -f -- "$(journal_file)"
}

finish_commit() {
  local failed=0 data_phase="${DATA_REPLACEMENT:-0}"
  if [ "$data_phase" = 1 ]; then
    if [ "$HELPER_CHANGED" = 1 ]; then
      if ! finish_helper_generation || ! fs helper-recovery-clear "$HELPER_DIR" "$BACKUP_PATH"; then failed=1; fi
    fi
    ( data_finish_commit ) || { warn "App data activation is pending. Run setup.sh again to retry it."; failed=1; }
    [ "$failed" = 0 ] || return 1
    commit_record && remove_committed "${BACKUP_PATH##*/}" keep-journal || return 1
    if ! fs data-retire "$BACKUP_PATH" "$METHOD" "$ROLE" "$DOCKER_SOCK"; then
      warn "App data retirement is pending. Run setup.sh again to retry it."
      return 1
    fi
    drop_marker && drop_launch_record && rm -f -- "$(journal_file)"
    return
  fi
  commit_record || return 1
  if [ "$HELPER_CHANGED" = 1 ]; then
    finish_helper_generation || return 1
    fs helper-recovery-clear "$HELPER_DIR" "$BACKUP_PATH" || return 1
  fi
  drop_marker || return 1
  drop_launch_record || return 1
  remove_committed "${BACKUP_PATH##*/}" || true
  rm -f -- "$(parked_file)"
  rm -f -- "$(journal_file)"
}

finish_helper_generation() {
  local command
  local -a retry
  [ "$HELPER_CHANGED" = 1 ] && [ -d "$HELPER_DIR/generations" ] || return 0
  helper_inspect generation-finish "$HELPER_DIR" "$HOOK_DIR/script" && return 0
  retry=(env "SHAZZZBOT_HELPER_DIR=$HELPER_DIR" "SHAZZZBOT_HELPER_HOOK_DIR=$HOOK_DIR")
  if [ "$HELPER_ONLY" = 1 ]; then
    retry+=(bash "$SETUP_HOME/setup.sh" --helper-only)
    if [ -n "$SHAZZZBOT_HELPER_APP" ]; then retry+=(--dir "$SHAZZZBOT_HELPER_APP"); fi
  else
    retry+=("SHAZZZBOT_BACKUP_DIR=$BACKUP_ROOT" bash "$SETUP_HOME/setup.sh" --role "$ROLE" --dir "$APP_DIR")
  fi
  if [ -n "${VERSION_TAG:-}" ]; then retry+=(--version "$VERSION_TAG"); fi
  if [ -n "${SOURCE_SHA256:-}" ]; then retry+=(--source-sha256 "$SOURCE_SHA256"); fi
  if [ -n "${HELPER_BUNDLE:-}" ]; then retry+=(--helper-bundle "$HELPER_BUNDLE"); fi
  printf -v command '%q ' "${retry[@]}"
  warn "Keep the pending transaction. Restore $HELPER_DIR/transactions/generation.json from a verified copy."
  warn "To resume recovery, run ${command% }"
  return 1
}

check_parked_owners() {
  local name id state row actual txn="${BACKUP_PATH##*/}"
  for row in "${PARKED_ROWS[@]}"; do
    read -r name id state <<< "$row"
    [ "$id" != absent ] || continue
    actual="$(docker inspect --format '{{.Name}} {{index .Config.Labels "org.shazzzbot.install"}}' "$id")" \
      || { warn "kept container $name cannot be inspected"; return 1; }
    [[ "$actual" = "/$name $INSTALL_ID" || "$actual" = "/$name-prev-$txn $INSTALL_ID" ]] \
      || { warn "kept container $id is now ${actual%% *}; left unchanged"; return 1; }
  done
}

settle_parked() {
  local name id state row txn="${BACKUP_PATH##*/}"
  [ "${REPLAYING:-0}" = 1 ] && [ "$PARKING_STARTED" = 1 ] || return 0
  if [ "$1" = stop ]; then
    check_parked_owners || return 1
    for row in "${PARKED_ROWS[@]}"; do
      read -r name id state <<< "$row"
      [ "$state" = running ] || continue
      held_docker stop "$id" >/dev/null || { warn "cannot stop kept container $name"; return 1; }
    done
    return 0
  fi
  sleep "$REPLAY_SETTLE" || return 1
  row="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.txn=$txn")" && [ -z "$row" ] \
    || { warn "a container from the interrupted run appeared during recovery"; return 1; }
  for row in "${PARKED_ROWS[@]}"; do
    read -r name id state <<< "$row"
    if [ "$id" = absent ]; then
      row="$(container_row "$name")" && [ -z "$row" ] || { warn "container $name appeared during recovery"; return 1; }
      continue
    fi
    row="$(docker inspect --format '{{.Name}} {{.State.Status}}' "$id")" || return 1
    [ "$row" != "/$name $state" ] || continue
    warn "container $name changed during recovery"
    return 1
  done
}

stateless_names_absent() {
  local name row
  while read -r name; do
    row="$(container_row "$name")" && [ -z "$row" ] || return 1
  done < <(park_services)
}

app_restore_files() {
  fs "$1" "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" app "${APP_RESTORE#done:}"
}

setup_command_prefix() {
  if [ "$HELPER_DIR" != "$DEFAULT_HELPER_DIR" ]; then printf 'SHAZZZBOT_HELPER_DIR=%q ' "$HELPER_DIR"; fi
  if [ "$HOOK_DIR" != "$DEFAULT_HOOK_DIR" ]; then printf 'SHAZZZBOT_HELPER_HOOK_DIR=%q ' "$HOOK_DIR"; fi
  [ "$HELPER_ONLY" = 1 ] || [ -z "${BACKUP_REQUEST:-}" ] || printf 'SHAZZZBOT_BACKUP_DIR=%q ' "$BACKUP_ROOT"
  printf 'bash %q' "$SETUP_HOME/setup.sh"
}

recover_command() {
  setup_command_prefix
  if [ "$HELPER_ONLY" = 1 ]; then
    printf ' --helper-only --recover'
    return
  fi
  printf ' --recover --role %s --dir %q' "$ROLE" "$APP_DIR"
}

interactive() { [ "$UNATTENDED" = 0 ] && [ -t 0 ]; }

recover_probe() {
  resolve_paths >/dev/null 2>"$1" || return 2
  [ -e "$BACKUP_ROOT/pending" ] || [ -L "$BACKUP_ROOT/pending" ] || return 3
}

recover_only() {
  local role found=0 errors=/dev/null rc
  [ -z "$APP_DIR" ] || errors=/dev/stderr
  for role in ${ROLE:-bot relay}; do
    rc=0
    ( ROLE="$role" recover_probe "$errors" ) || rc=$?
    case "$rc" in
      0) found=1 ;;
      3) ;;
      *) [ -z "$APP_DIR" ] || return 1 ;;
    esac
  done
  if [ "$found" = 0 ]; then
    say "No interrupted setup was found; nothing to recover."
    return 0
  fi
  resume_interrupted
}

app_recovered() {
  local row name
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then data_verify_rollback || return 1; fi
  if [ -n "$LAUNCH_SHA" ] && { [[ "$METHOD" = compose-* ]] || [ -z "$ST_REF" ]; }; then
    verify_recorded_launch
    return
  fi
  if [[ "$METHOD" = compose-* ]] && [ "$SERVICE_CHANGED" = 0 ]; then return 0; fi
  if [ -z "$ST_REF" ]; then
    [[ "$METHOD" = compose-* ]] || stateless_names_absent
  elif parking_mode; then
    if [ "$PARKING_STARTED" = 1 ]; then
      parked_record && check_parked_owners && settle_parked check || return 1
    fi
    name="$(container)"
    row="$(container_row "$name")" || return 1
    [[ "$row" != *" running" ]] || { assert_container "$name"; healthy now; }
  else
    healthy now
  fi
}

legacy_app_recovery() {
  local service_name name id state image expected created restored label inspected
  if [ -z "$ST_REF" ]; then
    [ -z "$OLD_BOT_IMAGE$OLD_PROXY_IMAGE" ] && stateless_names_absent || return 1
    if [[ "$METHOD" = compose-* ]]; then
      id="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" && [ -z "$id" ] || return 1
    fi
    if [[ "$APP_RESTORE" = done:* ]]; then app_restore_files restore-verify
    else app_restore_files restore-apply; fi
    return
  fi
  app_restore_files restore-verify || return 1
  restored="$(fs backup-created "$BACKUP_PATH")" || return 1
  [[ "$restored" =~ ^[0-9]{1,12}$ ]] || return 1
  for service_name in "$(service)" docker-proxy; do
    if [ "$service_name" = docker-proxy ]; then
      [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ] || continue
      name=shazzzbot-proxy expected="$OLD_PROXY_IMAGE"
    else
      name="$(container)" expected="$OLD_BOT_IMAGE"
    fi
    if [[ "$METHOD" = compose-* ]]; then
      id="$(compose ps -a -q "$service_name")" || return 1
    else
      state="$(container_row "$name")" || return 1
      id="${state%% *}"
    fi
    [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] && [ -n "$expected" ] || return 1
    inspected="$(docker inspect --format '{{.Image}} {{index .Config.Labels "org.shazzzbot.install"}} {{.Created}}' "$id")" \
      || return 1
    read -r image label created <<< "$inspected"
    [ "$image" = "$expected" ] && [ "$label" = "$INSTALL_ID" ] || return 1
    [[ "$created" =~ ^[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}(\.[0-9]+)?Z$ ]] || return 1
    created="$(date -u -d "$created" +%s)" && [[ "$created" =~ ^[0-9]{1,12}$ ]] && [ "$created" -lt "$restored" ] \
      || return 1
  done
  healthy now
}

# shellcheck source=tools/setup_legacy_app.sh
. "${BASH_SOURCE[0]%/*}/setup_legacy_app.sh"

run_app_recovery() {
  local -x RECOVERY_END=$((SECONDS + 300))
  if [ -n "$LEGACY_APP_APPROVAL" ]; then
    if [[ "$APP_RESTORE" = done:* ]]; then legacy_app_verify; else legacy_app_resume; fi
    return
  fi
  if [ "$LEGACY_RECOVERY" = 1 ]; then
    legacy_app_recovery || { warn "Cannot safely recover the previous $ROLE service from this legacy backup: prior launch or running state cannot be verified. That service was left unchanged. The backup and pending marker were kept."; return 1; }
    return 0
  fi
  if [[ "$APP_RESTORE" = done:* ]]; then
    app_restore_files restore-verify && app_recovered
    return
  fi
  app_restore_files restore-check || return 1
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then data_check_rollback || return 1; fi
  rollback_app || return 1
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then data_finish_rollback || return 1; fi
}

recover_sets() {
  local failed=0 app_done=0 helper_result RECOVERING_SETS=1
  fs snapshot-binding "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" "$BACKUP_ROOT" "$INSTALL_ID" \
    || { warn "Cannot verify the recovery record. No recovery changes were made."; return 1; }
  if [ "${LEGACY_APP_REFUSED:-0}" = 1 ]; then failed=1
  elif [ -n "$APP_RESTORE" ] || { APP_RESTORE="$(fs restore-plan "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" app)" &&
      journal_save; }; then
    if { [ -z "$LAUNCH_SHA" ] || [[ "$METHOD" != compose-* ]] || [ "$SERVICE_CHANGED" = 0 ] ||
         [[ "$APP_RESTORE" = done:* ]] || prepare_compose_rollback; } &&
      { if [ -n "$LEGACY_APP_APPROVAL" ]; then run_app_recovery; else ( run_app_recovery ); fi; }; then
      if [[ "$APP_RESTORE" != done:* ]]; then
        APP_RESTORE="done:$APP_RESTORE"
        if HOLD_LOCK=1 journal_save; then app_done=1; else failed=1; fi
      else
        app_done=1
      fi
    else failed=1; warn "App recovery is pending. Run setup.sh again to retry it."; fi
  else
    APP_RESTORE=''
    warn "Cannot restore app files: recovery checks failed. That set was left unchanged."
    failed=1
  fi
  if [ "$HELPER_CHANGED" = 1 ]; then
    if [ "$LEGACY_RECOVERY" = 1 ] && [ -z "$HELPER_RESTORE" ]; then
      legacy_helper_admission || failed=1
    elif ! helper_update_lock; then
      failed=1
    elif helper_result="$(
      prepare_helper_recovery >&2 || exit 1
      printf 'done:%s' "${HELPER_RESTORE#done:}"
    )"; then
      HELPER_RESTORE="$helper_result"
      if journal_save; then warn "Helper recovery complete."; else failed=1; fi
    else
      warn "Helper recovery is pending. Run setup.sh again to retry it."
      failed=1
    fi
  fi
  if [ "$failed" = 1 ] && [ "$app_done" = 1 ] && [ -n "$ST_REF" ]; then
    warn "Previous $ROLE deployment restored."
  fi
  [ "$failed" = 0 ]
}

read_recovery_fields() {
  local fd reader_pid field key count=0 invalid=0
  local -a keys=(J_ROLE J_METHOD J_ST_REF J_HELPER_DIR J_HELPER_CHANGED J_OLD_BOT_IMAGE J_OLD_PROXY_IMAGE)
  local -A fields=()
  case "$1" in
    journal-check)
      keys+=(J_APP_DIR J_BACKUP_ROOT J_HOOK_DIR J_INSTALL_ID J_DOCKER_SOCK J_HELPER_WAS_RUNNING J_SERVICE_CHANGED
        J_PARKING_STARTED J_COMMITTED J_ROLLED_BACK J_APP_RESTORE J_HELPER_RESTORE J_LEGACY
        J_LAUNCH_SHA J_COMPOSE_RESTORE_SHA J_BUILD_STARTED J_LEGACY_APP_APPROVAL) ;;
    legacy-context) ;;
    *) return 1 ;;
  esac
  exec {fd}< <(fs "$@") || return 1
  reader_pid=$!
  while IFS= read -r -d '' field <&"$fd"; do
    key="${field%%=*}"
    if [[ "$field" != *=* || ! "$key" =~ ^J_[A-Z_]+$ || " ${keys[*]} " != *" $key "* ]]; then
      invalid=1
    elif [[ -n "${fields[$key]+present}" ]]; then
      invalid=1
    else
      fields[$key]="${field#*=}"
      count=$((count + 1))
    fi
  done
  exec {fd}<&-
  wait "$reader_pid" || return 1
  [ "$invalid" = 0 ] && [ -z "$field" ] && [ "$count" = "${#keys[@]}" ] || return 1
  for key in "${keys[@]}"; do
    printf -v "$key" '%s' "${fields[$key]}" || return 1
  done
}

replay_root() {
  local marker snapshot txn file J_ROLE='' J_METHOD='' J_APP_DIR='' J_BACKUP_ROOT='' J_HELPER_DIR='' J_HOOK_DIR='' \
    J_INSTALL_ID='' J_DOCKER_SOCK='' J_ST_REF='' J_OLD_BOT_IMAGE='' J_OLD_PROXY_IMAGE='' J_HELPER_WAS_RUNNING='' \
    J_SERVICE_CHANGED='' J_HELPER_CHANGED='' J_PARKING_STARTED='' J_COMMITTED='' J_ROLLED_BACK='' \
    J_APP_RESTORE='' J_HELPER_RESTORE='' J_LEGACY=0 J_LAUNCH_SHA='' J_COMPOSE_RESTORE_SHA='' J_BUILD_STARTED=0 \
    J_LEGACY_APP_APPROVAL='' requested="$APP_DIR" LEGACY_APP_REFUSED=0
  ROLE="$1"
  [ -n "$requested" ] || ( resolve_paths ) >/dev/null 2>&1 || return 0
  resolve_paths
  marker="$BACKUP_ROOT/pending"
  [ -e "$marker" ] || [ -L "$marker" ] || return 0
  fs work-root "$WORK_ROOT" || die "untrusted working directory"
  take_lock
  [ -e "$marker" ] || [ -L "$marker" ] || return 0
  fs trust "$marker" || die "untrusted recovery marker"
  snapshot="$(< "$marker")"
  txn="${snapshot##*/}"
  [ "$snapshot" = "$BACKUP_ROOT/$txn" ] && [[ "$txn" =~ $TXN_RE ]] || check_pending
  BACKUP_PATH="$snapshot"
  file="$(journal_file)"
  export SHAZZZBOT_HELPER_HOOK_DIR="$HOOK_DIR"
  if [ -e "$file" ] || [ -L "$file" ]; then
    read_recovery_fields journal-check "$file" "$txn" \
      || die "the recovery journal $file is unreadable; inspect $snapshot before retrying"
  else
    if ! read_recovery_fields legacy-context "$snapshot" "$APP_DIR" "$HELPER_DIR" "$INSTALL_ID"; then
      check_pending
      die "the legacy recovery record is unreadable; inspect $snapshot before retrying"
    fi
    J_APP_DIR="$APP_DIR" J_BACKUP_ROOT="$BACKUP_ROOT" J_INSTALL_ID="$INSTALL_ID" J_DOCKER_SOCK="$DOCKER_SOCK"
    J_HOOK_DIR="$HOOK_DIR" J_HELPER_WAS_RUNNING=0 J_SERVICE_CHANGED=0 J_PARKING_STARTED=0 J_COMMITTED=0 J_ROLLED_BACK=0
    J_LEGACY=1
  fi
  if [ "$J_ROLE" != "$ROLE" ] && [[ "$J_ROLE" = bot || "$J_ROLE" = relay ]]; then
    ROLE="$J_ROLE" APP_DIR="$requested"
    resolve_paths
  fi
  [ "$J_ROLE" = "$ROLE" ] && [ "$J_APP_DIR" = "$APP_DIR" ] && [ "$J_BACKUP_ROOT" = "$BACKUP_ROOT" ] \
    && [ "$J_INSTALL_ID" = "$INSTALL_ID" ] && [ "$J_HOOK_DIR" = "$HOOK_DIR" ] \
    || die "the recovery journal does not match this installation; inspect $snapshot before retrying"
  METHOD="$J_METHOD" ST_REF="$J_ST_REF"
  case "$ROLE/$METHOD" in
    bot/docker-run|bot/bot-only|bot/compose-image|bot/compose-build|relay/docker-run|relay/compose-image|relay/compose-build) ;;
    *) die "the recovery journal has an unsupported deployment method" ;;
  esac
  [[ -z "$ST_REF" || "$ST_REF" =~ ^(v[0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40})$ ]] \
    || die "the recovery journal has an invalid previous release"
  if [ "$J_LEGACY" = 0 ] && ! parking_mode && [ -z "$J_LAUNCH_SHA" ]; then
    [ "$J_SERVICE_CHANGED$J_BUILD_STARTED" = 00 ] || check_pending
  fi
  if [ "$J_LEGACY" = 0 ]; then
    docker_socket_gid "$J_DOCKER_SOCK" >/dev/null \
      || die "the recorded Docker socket is unusable; inspect $snapshot before retrying"
  fi
  DOCKER_SOCK="$J_DOCKER_SOCK"
  export DOCKER_HOST="unix://$DOCKER_SOCK" SHAZZZBOT_DOCKER_SOCK="$DOCKER_SOCK" INSTALL_ID ROLE
  HELPER_DIR="$J_HELPER_DIR" HOOK_DIR="$J_HOOK_DIR"
  export HELPER_RUNTIME="$J_HELPER_DIR/helper.pyz"
  OLD_BOT_IMAGE="$J_OLD_BOT_IMAGE" OLD_PROXY_IMAGE="$J_OLD_PROXY_IMAGE" HELPER_WAS_RUNNING="$J_HELPER_WAS_RUNNING"
  SERVICE_CHANGED="$J_SERVICE_CHANGED" HELPER_CHANGED="$J_HELPER_CHANGED" PARKING_STARTED="$J_PARKING_STARTED"
  COMMITTED="$J_COMMITTED" ROLLED_BACK="$J_ROLLED_BACK" REPLAYING=1
  APP_RESTORE="$J_APP_RESTORE" HELPER_RESTORE="$J_HELPER_RESTORE" LEGACY_RECOVERY="$J_LEGACY"
  LAUNCH_SHA="$J_LAUNCH_SHA" ROLLBACK_COMPOSE_SHA="$J_COMPOSE_RESTORE_SHA" BUILD_STARTED="$J_BUILD_STARTED"
  LEGACY_APP_APPROVAL="$J_LEGACY_APP_APPROVAL"
  if ! DATA_REPLACEMENT="$(fs data-intent "$BACKUP_PATH")" || [[ ! "$DATA_REPLACEMENT" =~ ^[01]$ ]]; then
    die "cannot identify the app data recovery set"
  fi
  if [ "$LEGACY_RECOVERY" = 1 ]; then
    local RECOVERING_SETS=1
    if [ -n "$ST_REF" ] && [ -z "$LEGACY_APP_APPROVAL" ] && ! legacy_app_admission; then
      LEGACY_APP_REFUSED=1
      [ -n "$HELPER_RESTORE" ] || die "App recovery is pending. The backup and pending marker were kept."
    elif [ "${RECOVER:-0}" = 1 ] && [ "$HELPER_CHANGED" = 1 ] && [ -z "$HELPER_RESTORE" ]; then
      legacy_helper_admission || die "Helper recovery is pending. The backup and pending marker were kept."
      if [ -n "$LEGACY_APP_APPROVAL" ]; then
        HOLD_LOCK=1 journal_save || die "cannot save the verified legacy recovery record"
      fi
    fi
    if [ "$LEGACY_APP_REFUSED" = 0 ] && [ -z "$LEGACY_APP_APPROVAL" ]; then
      journal_save || die "cannot save the verified legacy recovery record"
    fi
  fi
  say "recovering an interrupted install from $snapshot"
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then say "DEBUG: replay method $METHOD, committed=$COMMITTED"; fi
  if [ "$ROLLED_BACK" = 1 ]; then
    if [ -n "$LEGACY_APP_APPROVAL" ]; then
      legacy_app_verify || die "the recovered retained app launch could not be verified"
    elif [ -n "$LAUNCH_SHA" ]; then
      app_restore_files restore-verify && app_recovered || die "the recovered launch could not be verified"
    fi
    if [ "$HELPER_CHANGED" = 1 ]; then
      helper_update_lock && legacy_helper_intact && helper_restore_files restore-verify && helper_recovered \
        || die "the recovered helper could not be verified"
    fi
    finish_rollback
  elif [ "$COMMITTED" = 1 ]; then finish_commit
  else restore_previous
  fi || die "recovery of the interrupted install could not be verified; inspect $snapshot before retrying"
  say "recovered an interrupted install from $snapshot"
}

resume_interrupted() {
  local role
  dry && return 0
  for role in ${ROLE:-bot relay}; do
    ( replay_root "$role" ) || exit 1
  done
}
