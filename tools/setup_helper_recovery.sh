# shellcheck shell=bash

helper_restore_files() {
  if [ "$HELPER_ONLY" = 1 ]; then
    helper_transaction "$1" "$BACKUP_PATH" "$SHAZZZBOT_HELPER_APP" "$HELPER_DIR" "${HELPER_RESTORE#done:}"
  else
    fs "$1" "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" helper "${HELPER_RESTORE#done:}"
  fi
}

helper_recovery_process() {
  local app="$APP_DIR"
  if [ "$HELPER_ONLY" = 1 ]; then app="$SHAZZZBOT_HELPER_APP"; fi
  helper_inspect generation-recovery-process "$HELPER_DIR" "$BACKUP_PATH" "$app" "$1"
}

helper_recovered() {
  local active
  [ "$HELPER_CHANGED" = 1 ] || return 0
  if [ "$HELPER_WAS_RUNNING" = 1 ]; then
    active="$(fs hook-active "$HOOK_DIR" "$HELPER_DIR")" || return 1
    case "$active" in
      1) helper_running; return ;;
      0) ;;
      *) return 1 ;;
    esac
  fi
  if helper_running; then return 1; fi
}

legacy_helper_intact() {
  [ "$HELPER_CHANGED" = 1 ] && [ -n "$HELPER_RESTORE" ] || return 0
  [ "$HELPER_ONLY" = 1 ] || [ "$LEGACY_RECOVERY" = 1 ] || return 0
  legacy_helper_check verify "$HELPER_RESTORE" >/dev/null \
    || { warn "The helper files changed after their recovery was approved. Recovery stays pending."; return 1; }
}

rollback_helper() {
  local active=0
  legacy_helper_intact || return 1
  if [[ "$HELPER_RESTORE" = done:* ]]; then
    helper_restore_files restore-verify && helper_recovered
    return
  fi
  if ! helper_restore_files restore-verify 2>/dev/null; then
    helper_restore_files restore-check || return 1
    if [ "$HELPER_CHANGED" = 1 ]; then
      if [ -d "$HELPER_DIR/generations" ]; then stop_helper helper_recovery_process || return 1
      else stop_helper || return 1; fi
    fi
    helper_restore_files restore-apply || return 1
  fi
  legacy_helper_intact || return 1
  if helper_recovered; then return 0; fi
  if [ "$HELPER_WAS_RUNNING" = 1 ]; then active="$(fs hook-active "$HOOK_DIR" "$HELPER_DIR")" || return 1; fi
  case "$active" in
    1) resume_helper || return 1 ;;
    0) stop_helper || return 1 ;;
    *) return 1 ;;
  esac
  helper_recovered
}

legacy_helper_check() {
  if [ "$HELPER_ONLY" = 1 ]; then
    helper_transaction legacy-helper-recovery "$BACKUP_PATH" "$@"
  else
    fs legacy-helper-recovery "$BACKUP_PATH" "$APP_DIR" "$HELPER_DIR" "$BACKUP_ROOT" "$INSTALL_ID" "$@"
  fi
}

legacy_helper_admission() {
  local result digest proof startable
  if [ "${RECOVER:-0}" = 0 ]; then
    warn "This interrupted setup changed the host helper before it recorded whether the helper was running. The helper and its backup were left unchanged. To verify the backup and restore it, run: $(recover_command)"
    return 1
  fi
  if ! interactive; then
    warn "--recover needs an answer; run it in a terminal. Nothing was changed."
    return 1
  fi
  helper_update_lock || return 1
  result="$(legacy_helper_check check)" \
    || { warn "Cannot verify the helper backup $BACKUP_PATH as this install's. Nothing was changed."; return 1; }
  read -r digest proof startable <<< "$result"
  HELPER_WAS_RUNNING=0
  if [ "$startable" = 1 ]; then
    if confirm "Start the host helper after it is restored?" n; then HELPER_WAS_RUNNING=1; fi
  else
    say "The helper will be restored but not started: its startup schedule entry is off or changed."
  fi
  legacy_helper_check save "$digest:$proof" >/dev/null \
    || { warn "The helper backup changed while setup checked it. Nothing was changed."; return 1; }
  HELPER_CHANGED=1 HELPER_RESTORE="$digest"
  if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then
    say "DEBUG: legacy helper recovery plan $digest, startable=$startable, start=$HELPER_WAS_RUNNING"
  fi
}

prepare_helper_recovery() {
  local -x RECOVERY_END=$((SECONDS + 86730))
  helper_update_lock || return 1
  if [ "$HELPER_ONLY" = 0 ]; then
    fs helper-recovery-guard "$HELPER_DIR" "$BACKUP_PATH" || return 1
  fi
  if [ -z "$HELPER_RESTORE" ]; then
    HELPER_RESTORE="$(helper_restore_files restore-plan)" || return 1
    journal_save || return 1
  fi
  rollback_helper || return 1
  if [ "$HELPER_CHANGED" = 1 ] && { [ -e "$HELPER_DIR/transactions/generation.json" ] \
      || [ -L "$HELPER_DIR/transactions/generation.json" ]; }; then
    helper_inspect generation-rollback "$HELPER_DIR" "$BACKUP_PATH" || return 1
  fi
}
