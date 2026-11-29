# shellcheck shell=bash

was() {
  if [ -e "$1" ] || [ -L "$1" ]; then printf 'existed\n'; else printf 'created\n'; fi
}

ledger() {
  dry && return 0
  [ -n "$LEDGER" ] || die "the install ledger path is not set"
  fs ledger "$LEDGER" "$INSTALL_ID" "$1" "$2" || die "cannot update the install ledger $LEDGER"
}

layout_activate() {
  if dry; then plan "use $APP_DIR for bot state and $WORK_ROOT for transient code"; return 0; fi
  local app_was backup_was
  app_was="$(was "$APP_DIR")"
  backup_was="$(was "$BACKUP_ROOT")"
  fs mkdir "$APP_DIR" || die "cannot prepare the bot directory"
  fs mkdir "$BACKUP_ROOT" || die "cannot prepare bot backups"
  fs remember-id "$BACKUP_ROOT" "$APP_DIR" "$INSTALL_ID" || die "cannot preserve installation identity"
  LEDGER="$BACKUP_ROOT/install-ledger.json"
  ledger "$APP_DIR" "$app_was"
  ledger "$BACKUP_ROOT" "$backup_was"
  if [ "$HELPER" = yes ]; then
    local helper_was
    helper_was="$(was "$HELPER_DIR")"
    fs init-helper "$HELPER_DIR" "$INSTALL_ID" || die "cannot initialize mounted helper storage"
    ledger "$HELPER_DIR" "$helper_was"
    helper_bind_context
    export SHAZZZBOT_HELPER_INSTALLING=1
  fi
  export SHAZZZBOT_INSTALL_ID="$INSTALL_ID" SHAZZZBOT_INSTALL_ROLE="$ROLE"
  temp_in -d "$WORK_ROOT/install.XXXXXX"
  SOURCE_DIR="$TMPF/source"
  DEV_IMAGE="$(fs layout-info "$APP_DIR" dev_image)" || die "cannot read image identity"
  PREV_IMAGE="$(fs layout-info "$APP_DIR" prev_image)" || die "cannot read rollback image identity"
  export SOURCE_DIR DEV_IMAGE PREV_IMAGE
  trust_install
  read_state
}
