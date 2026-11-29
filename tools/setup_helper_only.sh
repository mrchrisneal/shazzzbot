# shellcheck shell=bash

helper_inspect() {
  bounded python3 -I -B -c \
    'import sys; sys.path.insert(0,sys.argv[1]); from tools.setup_helper_only import main; main(sys.argv[2:])' \
    "$SETUP_HOME" "$@"
}

helper_transaction() {
  bounded python3 -I -B - "$SETUP_HOME" "$@" <<'PYTHON'
import sys
sys.path.insert(0, sys.argv[1])
from tools.setup_helper_transaction import main
main(sys.argv[2:])
PYTHON
}

helper_field() {
  bounded python3 -I -B -c 'import json,sys; v=json.load(sys.stdin)[sys.argv[1]]; print(v if isinstance(v,str) else json.dumps(v))' "$1"
}

helper_local_bundle() {
  local destination="${1:-}"
  HELPER_RELEASE_TAG="$(bounded python3 -I -B - "$SETUP_HOME" "$HELPER_BUNDLE" \
    "${HELPER_RELEASE_TAG:-$VERSION_TAG}" "$destination" <<'PYTHON'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tools.setup_bundle import local_bundle, stage_bundle
bundle = local_bundle(Path(sys.argv[2]), sys.argv[3])
if sys.argv[4]:
    stage_bundle(bundle, Path(sys.argv[4]))
print(bundle.version)
PYTHON
)" || die "invalid local helper bundle; no installed helper files were changed"
}

helper_preflight() {
  probe hostpython || die "the host helper needs /usr/bin/python3 3.11 or later; Unraid: Apps > search Python 3 for UNRAID > Install"
  fs lock-parent "$(dirname "$HOOK_DIR")" || die "the User Scripts plugin scripts directory must exist and be trusted"
  HELPER_DIR="$(fs resolve-helper "$HELPER_DIR")" || die "cannot resolve helper storage to its mounted pool"
  export HELPER_RUNTIME="$HELPER_DIR/helper.pyz"
  HELPER_SEEN="$(helper_inspect preflight "$HELPER_DIR")" || die "untrusted helper installation"
  if [ -e "$HELPER_DIR/transactions/pending" ] || [ -L "$HELPER_DIR/transactions/pending" ]; then
    [ "${1:-}" != replay ] || return 0
    die "an interrupted helper install needs recovery; inspect $HELPER_DIR/transactions/pending"
  fi
  check_helper_launcher
  helper_flash_policy
  export HELPER_PREFLIGHT_DONE=1
}

helper_bind_context() {
  local info expected observed
  info="$(helper_inspect preflight "$HELPER_DIR")" || die "cannot bind helper directory identity"
  observed="$(printf '%s' "$info" | helper_field inode)"
  expected="$(printf '%s' "$HELPER_SEEN" | helper_field inode)"
  [ "$expected" = null ] || [ "$expected" = "$observed" ] || die "helper home changed during setup; rerun"
  [ "$(printf '%s' "$info" | helper_field install_id)" = "$INSTALL_ID" ] \
    || die "helper identity changed during setup; rerun"
  if [ "$expected" = null ]; then HELPER_SEEN="$info"; fi
  SHAZZZBOT_HELPER_INODE="$observed"
  export SHAZZZBOT_HELPER_INODE
  if [ "$HELPER_ONLY" = 1 ]; then
    export SHAZZZBOT_HELPER_HOME="$HELPER_DIR" SHAZZZBOT_HELPER_INSTALLING=1
  fi
}

helper_wire_env() {
  [ "$HELPER" = yes ] || return 0
  if [ "$HELPER_ONLY" = 1 ] && [ -z "$SHAZZZBOT_HELPER_APP" ]; then return 0; fi
  local needed changed
  if [ "$HELPER_ONLY" = 0 ]; then helper_bind_context; fi
  if [ -n "${1:-}" ]; then
    helper_inspect stage-env "$HELPER_DIR" "$1" "${2:-env}" || die "cannot wire the staged helper environment"
    return 0
  fi
  needed="$(helper_inspect env-needed "$APP_DIR" "$HELPER_DIR")" || die "cannot inspect the helper environment"
  [ "$needed" = 1 ] || return 0
  mark_mutation
  changed="$(bounded python3 -I -B - "$SETUP_HOME" "$APP_DIR" "$HELPER_DIR" "$BACKUP_PATH" <<'PYTHON'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tools.setup_helper_env import sync_env
print(int(sync_env(*map(Path, sys.argv[2:]))))
PYTHON
)" || die "cannot update the managed bot's helper environment"
  [ "$changed" != 1 ] || say "helper environment saved; the bot needs a recreate to read it"
}

helper_only_recover() {
  local -x ROLLING_BACK=1
  [ "$MUTATING" = 1 ] && [ "$COMMITTED" = 0 ] || return 0
  MUTATING=0
  warn "helper installation failed; restoring its verified backup"
  if ( finish_helper_recovery ); then
    warn "helper files restored; bot containers and user data were untouched"
  else
    warn "helper recovery could not be verified; keep the pending transaction and inspect $BACKUP_PATH"
  fi
}

finish_helper_recovery() {
  prepare_helper_recovery || return 1
  HELPER_RESTORE="done:${HELPER_RESTORE#done:}"
  journal_save && helper_transaction commit "$HELPER_DIR"
}

helper_only_replay() {
  local status attached app_id BACKUP_PATH COMMITTED HELPER_RESTORE
  local -x HELPER_CHANGED HELPER_WAS_RUNNING
  BACKUP_PATH="$(helper_transaction pending-path "$HELPER_DIR")" || return 1
  [ -n "$BACKUP_PATH" ] || return 0
  attached="$(helper_transaction pending-app "$BACKUP_PATH")" || return 1
  if [ "$attached" != "$SHAZZZBOT_HELPER_APP" ]; then
    [ -z "$SHAZZZBOT_HELPER_APP" ] && [ -n "$attached" ] || return 1
    app_id="$(unset SHAZZZBOT_BOT_INSTALL_ID; helper_inspect managed "$attached")" && [ -n "$app_id" ] || return 1
    local -x SHAZZZBOT_HELPER_APP="$attached" SHAZZZBOT_BOT_INSTALL_ID="$app_id"
  fi
  status="$(helper_transaction read-recovery "$BACKUP_PATH")" || return 1
  if [ -z "$status" ]; then
    if helper_transaction legacy-env-recovery "$BACKUP_PATH" 2>/dev/null; then
      status="0 0 0"
    else
      COMMITTED=0
      legacy_helper_admission && journal_save || return 1
      status="$HELPER_CHANGED $HELPER_WAS_RUNNING 0 $HELPER_RESTORE"
    fi
  fi
  read -r HELPER_CHANGED HELPER_WAS_RUNNING COMMITTED HELPER_RESTORE <<< "$status"
  if [ "$COMMITTED" = 1 ]; then
    finish_helper_generation || return 1
    helper_transaction commit "$HELPER_DIR" || return 1
  else
    finish_helper_recovery || return 1
  fi
  say "Helper recovery complete."
}

helper_only() {
  local seen info managed="" original_dir="$APP_DIR" profile="" mode pending=0
  [ "$REQUIRE_ROOT" = 0 ] || [ "$(id -u)" = 0 ] || die "helper setup must run as root"
  [ -f "$UNRAID_MARKER" ] || die "not supported yet: the host helper requires Unraid"
  export DETECTED_PLATFORM=unraid
  export SHAZZZBOT_HELPER_HOOK_DIR="$HOOK_DIR"
  if [ -n "$APP_DIR" ]; then
    APP_DIR="$(fs path "$APP_DIR")" || die "invalid bot directory"
    if [[ "$APP_DIR/" = /mnt/user/* ]]; then
      APP_DIR="$(fs resolve-helper "$APP_DIR")" || die "cannot resolve the bot appdata pool"
    fi
    managed="$(helper_inspect managed "$APP_DIR")" || die "untrusted bot install identity"
  fi
  export SHAZZZBOT_BOT_INSTALL_ID="$managed" SHAZZZBOT_HELPER_APP=""
  [ -z "$managed" ] || export SHAZZZBOT_HELPER_APP="$APP_DIR"
  HELPER_DIR="$(fs resolve-helper "$HELPER_DIR")" || die "cannot resolve helper storage to its mounted pool"
  if [ -e "$HELPER_DIR/transactions/pending" ] || [ -L "$HELPER_DIR/transactions/pending" ]; then pending=1; fi
  if [ "${RECOVER:-0}" = 1 ] && [ "$pending" = 0 ]; then
    say "No interrupted setup was found; nothing to recover."
    return 0
  fi
  helper_preflight replay
  if [ -n "$managed" ] && [ "${RECOVER:-0}" = 0 ]; then
    mode="$(candidate_mode "$APP_DIR/config.toml")" || die "cannot read the managed bot host source"
    if [ "$mode" = api ]; then profile=api; else profile=full; fi
  fi
  [ -z "$HELPER_BUNDLE" ] || helper_local_bundle ""
  INSTALL_ID="$(printf '%s' "$HELPER_SEEN" | helper_field install_id)"
  export SHAZZZBOT_INSTALL_ID="$INSTALL_ID" SHAZZZBOT_INSTALL_ROLE=bot
  if dry; then
    plan "install only the helper in $HELPER_DIR; bot directory ${original_dir:-not selected} stays untouched"
    return 0
  fi
  if [ "${RECOVER:-0}" = 0 ]; then
    confirm "Install only the host helper? No files have changed." y || { say "helper unchanged"; return 0; }
  fi
  fs work-root "$WORK_ROOT" || die "untrusted working directory"
  take_lock
  info="$(helper_inspect preflight "$HELPER_DIR")" || die "helper changed during setup; rerun"
  for seen in fingerprint inode; do
    [ "$(printf '%s' "$info" | helper_field "$seen")" = "$(printf '%s' "$HELPER_SEEN" | helper_field "$seen")" ] \
      || die "helper changed during setup; rerun"
  done
  if [ "$pending" = 1 ]; then
    helper_bind_context
    ( helper_only_replay ) || die "Helper recovery is pending."
    [ "${RECOVER:-0}" = 0 ] || return 0
    helper_preflight
  fi
  if [ -n "$managed" ]; then
    [ "$(helper_inspect managed "$APP_DIR")" = "$managed" ] || die "bot identity changed during setup; rerun"
    [ "$(candidate_mode "$APP_DIR/config.toml")" = "$mode" ] || die "bot host source changed during setup; rerun"
  fi
  if [ "$(printf '%s' "$HELPER_SEEN" | helper_field fresh)" = false ]; then helper_bind_context; fi
  prepare_helper_bundle
  helper_private_dir
  helper_bind_context
  helper_transaction check-pending "$HELPER_DIR" || die "an interrupted helper install needs recovery"
  export BACKUP_ROOT="$HELPER_DIR/transactions"
  install_helper "$profile"
  helper_wire_env ""
  COMMITTED=1
  if [ -n "$BACKUP_PATH" ]; then
    journal_save || { COMMITTED=0; die "cannot save the finished helper transaction"; }
    finish_helper_generation || die "cannot finish the committed helper generation"
    helper_transaction commit "$HELPER_DIR" || die "cannot finish helper transaction"
  fi
  say "helper socket directory: $WORK_ROOT/socket"
  say "helper key file: $HELPER_DIR/api.key"
  if [ -z "$managed" ]; then
    say "setup left the bot files as they are. If the bot is new to this helper, set SHAZZZBOT_HELPER_KEY to the key file above and HELPER_SOCKET_DIR to the socket directory above in its .env"
  fi
}
