# shellcheck shell=bash

UNINSTALL_LEFT=()

left() { UNINSTALL_LEFT+=("$1"); }

own() {
  if [ ! -f "$LEDGER" ]; then printf 'kept\n'; return 0; fi
  fs ledger-created "$LEDGER" "$INSTALL_ID" "$1" || die "cannot read the install ledger $LEDGER"
}

docker_ids() {
  docker "$1" ls -q --filter "label=org.shazzzbot.install=$INSTALL_ID" "${@:2}"
}

uninstall_report() {
  local line state path
  while IFS= read -r line; do
    state="${line%% *}" path="${line#* }"
    case "$state" in
      removed) say "removed $path" ;;
      kept) left "$path was not created by setup, or changed since; review it, then: rm -rf -- $(printf '%q' "$path")" ;;
      nonempty) left "$path holds files setup did not write; review them, then: rm -rf -- $(printf '%q' "$path")" ;;
    esac
  done <<< "$1"
}

uninstall() {
  local helper=0 hid ids id img f out app_own=kept backup_own=kept data_own=kept helper_own=kept target status
  local -a helper_code=(helper.pyz helper.pyz.prev shazzzbot-helper-unraid.py helper-unraid.json policy.json
    config.pinned.json helper.log helper.log.1)
  local -a helper_data=(config.json api.key backups transactions .identity.json)
  local helper_drafts="config.draft.*.json"
  local -a data=() targets=() roots=() trees=() generations=()
  if [ "$HELPER_ONLY" = 0 ]; then
    detect_installs
    find_install
    LEDGER="$BACKUP_ROOT/install-ledger.json"
  fi
  if [ "$HELPER_ONLY" = 1 ] || [ -e "$HELPER_DIR" ]; then
    HELPER_DIR="$(fs resolve-helper "$HELPER_DIR")" || die "cannot resolve helper storage to its mounted pool"
  fi
  if [ -f "$HELPER_DIR/.identity.json" ]; then
    hid="$(helper_inspect preflight "$HELPER_DIR" | helper_field install_id)" || die "untrusted helper installation"
    if [ "$HELPER_ONLY" = 1 ]; then INSTALL_ID="$hid" LEDGER="$HELPER_DIR/install-ledger.json"; fi
    if [ "$hid" = "$INSTALL_ID" ]; then helper=1
    else left "the helper in $HELPER_DIR belongs to another install; remove it with: setup.sh --uninstall --helper-only"; fi
  elif [ "$HELPER_ONLY" = 1 ]; then die "no helper install in $HELPER_DIR"; fi
  if [ "$HELPER_ONLY" = 0 ]; then
    # shellcheck disable=SC2034 # read by trust_install in setup_prereqs.sh; reviewed 2026-11
    if [ "$helper" = 1 ]; then HELPER=yes; else HELPER=no; fi
    trust_install
  fi
  if ! dry; then fs work-root "$WORK_ROOT" || die "untrusted working directory"; fi
  take_lock
  if [ -f "$LEDGER" ]; then
    if [ "$HELPER_ONLY" = 0 ]; then
      app_own="$(own "$APP_DIR")" backup_own="$(own "$BACKUP_ROOT")" data_own="$(own "$APP_DIR/data")"
    fi
    [ "$helper" = 0 ] || helper_own="$(own "$HELPER_DIR")"
  else
    warn "no install ledger at $LEDGER; directories that setup did not record are kept and listed at the end"
  fi
  if [ "$HELPER_ONLY" = 0 ]; then
    data=("$APP_DIR/.env" "$APP_DIR/config.toml" "$APP_DIR/config.toml.bak-*" "$APP_DIR/.setup-state"
      "$APP_DIR/.setup-identity" "$APP_DIR/data ($data_own)" "$BACKUP_ROOT ($backup_own)" "$APP_DIR ($app_own)")
    if [ -e "$APP_DIR/.setup-data" ] || [ -L "$APP_DIR/.setup-data" ]; then data+=("$APP_DIR/.setup-data"); fi
    out="$(fs data-inventory "$APP_DIR" "$BACKUP_ROOT" "$INSTALL_ID")" \
      || die "cannot verify app data generations; nothing changed"
    while read -r status f; do
      case "$status" in
        owned) generations+=("$f"); data+=("$f (created)") ;;
        kept) data+=("$f (kept)"); left "$f was not recorded as an owned data generation" ;;
        unknown) data+=("an entry with an unsupported name in $APP_DIR (kept)") ;;
      esac
    done <<< "$out"
    roots=("$APP_DIR" "$BACKUP_ROOT")
    say "uninstall plan for the $ROLE install in $APP_DIR:"
    say "  remove containers and networks labeled org.shazzzbot.install=$INSTALL_ID, and its local build tags"
    say "  remove the files setup wrote in $APP_DIR for $ST_METHOD, when they are unchanged"
  fi
  if [ "$helper" = 1 ]; then
    data+=("$HELPER_DIR: ${helper_data[*]} $helper_drafts $(basename "$LEDGER")" "$HELPER_DIR ($helper_own)")
    roots+=("$HELPER_DIR")
    say "  stop the helper; remove its User Scripts startup entry (a timestamped copy stays beside schedule.json)"
    say "  remove the hook $HOOK_DIR and the helper code in $HELPER_DIR"
  fi
  if [ "$REMOVE_DATA" = 1 ]; then
    say "  DELETE data (a directory marked kept existed before setup and stays):"
  else
    say "  keep data:"
  fi
  for f in "${data[@]}"; do say "    $f"; done
  if dry; then say "dry run: nothing changed"; return 0; fi
  if [ "$UNATTENDED" = 0 ] && ! confirm "Uninstall as listed? Nothing has changed yet." n; then
    say "nothing changed"
    return 0
  fi
  if [ "$REMOVE_DATA" = 1 ]; then
    target="$APP_DIR"
    [ "$HELPER_ONLY" = 0 ] || target="$HELPER_DIR"
    [ "$(ask_line "Type $target to delete the data listed above:")" = "$target" ] \
      || die "the typed path did not match; nothing changed"
  fi
  if [ "$HELPER_ONLY" = 0 ]; then
    check_pending
    out="$(fs occupants "$INSTALL_ID" "${roots[@]}")" || die "cannot list containers; nothing changed"
    [ -z "$out" ] || die "containers of another install use these paths: ${out//$'\n'/ }; nothing changed"
  fi
  if [ "$helper" = 1 ]; then
    if [ -e "$HELPER_DIR/transactions/pending" ] || [ -L "$HELPER_DIR/transactions/pending" ]; then
      die "an interrupted helper install needs recovery; inspect $HELPER_DIR/transactions/pending; nothing changed"
    fi
    if [ -e "$HOOK_DIR/script" ] || [ -L "$HOOK_DIR/script" ]; then
      fs check-launcher "$HOOK_DIR" "$HELPER_DIR" || die "the hook in $HOOK_DIR is not this helper's; nothing changed"
    fi
    fs schedule-owned "$HOOK_DIR" || die "the User Scripts schedule entry for $HOOK_DIR is not this helper's; nothing changed"
  fi
  if [ "$REMOVE_DATA" = 1 ]; then
    [ "$HELPER_ONLY" = 1 ] || trees+=("$APP_DIR/data" "$BACKUP_ROOT" "${generations[@]}")
    [ "$helper" = 0 ] || trees+=("$HELPER_DIR")
    out="$(fs mounts-under "${trees[@]}")" || die "cannot list mounts; nothing changed"
    [ -z "$out" ] || die "mounts sit inside the install: ${out//$'\n'/ }; unmount them first; nothing changed"
  fi
  local -a tags=()
  if [ "$HELPER_ONLY" = 0 ]; then
    for f in dev_image prev_image; do
      img="$(fs layout-info "$APP_DIR" "$f")" || die "cannot read image identity"
      ids="$(docker image ls -q "$img")" || die "cannot list image $img; nothing changed"
      [ -n "$ids" ] || continue
      assert_image "$img" || die "cannot inspect image $img; nothing changed"
      tags+=("$img")
    done
    ids="$(docker_ids container -a)" || die "cannot list this install's containers"
    for id in $ids; do docker rm -f "$id" >/dev/null || die "cannot remove container $id"; done
    ids="$(docker_ids network)" || die "cannot list this install's networks"
    for id in $ids; do docker network rm "$id" >/dev/null || die "cannot remove network $id"; done
    for img in "${tags[@]+"${tags[@]}"}"; do docker image rm "$img" >/dev/null || die "cannot remove image $img"; done
    say "removed this install's containers, networks, and build tags"
  fi
  if [ "$helper" = 1 ]; then
    export HELPER_RUNTIME="$HELPER_DIR/helper.pyz"
    if [ -d "$HELPER_DIR/generations" ]; then helper_update_lock; fi
    stop_helper || die "the helper did not stop; its files are unchanged"
    f="$(fs unschedule "$HOOK_DIR")" || die "cannot remove the User Scripts startup entry"
    say "User Scripts startup entry: $f"
    if [ -e "$HOOK_DIR/script" ]; then
      rm -f -- "$HOOK_DIR/script" "$HOOK_DIR/name" "$HOOK_DIR/description"
      rmdir -- "$HOOK_DIR" || left "$HOOK_DIR holds files setup did not write"
    elif [ -d "$HOOK_DIR" ]; then
      left "$HOOK_DIR has no hook script, so setup cannot prove it wrote the rest; review it"
    fi
    if [ -d "$HELPER_DIR/generations" ]; then
      out="$(helper_inspect generation-uninstall "$HELPER_DIR")" || die "cannot remove owned helper generations"
      uninstall_report "$out"
    fi
    for f in "${helper_code[@]}"; do targets+=(entry "$HELPER_DIR/$f"); done
  fi
  if [ "$HELPER_ONLY" = 0 ]; then
    out="$(fs remove-managed "$APP_DIR" "$ROLE" "$ST_METHOD" "$LEDGER" "$INSTALL_ID")" \
      || die "cannot check the files setup wrote"
    uninstall_report "$out"
    if [ "$ROLE" = bot ] && [ -d "$APP_DIR/docker-proxy" ]; then
      rmdir -- "$APP_DIR/docker-proxy" || left "$APP_DIR/docker-proxy holds other files"
    fi
  fi
  if [ "$REMOVE_DATA" = 0 ]; then
    left "data, as listed in the plan; delete it later with: setup.sh --uninstall --remove-data"
  else
    if [ "$HELPER_ONLY" = 0 ]; then
      targets+=(entry "$APP_DIR/.env" entry "$APP_DIR/config.toml" entry "$APP_DIR/config.toml.bak-*"
        tree "$APP_DIR/data")
      for f in "${generations[@]}"; do targets+=(tree "$f"); done
      targets+=(entry "$APP_DIR/.setup-data")
    fi
    if [ "$helper" = 1 ]; then
      for f in "${helper_data[@]}"; do targets+=(subtree "$HELPER_DIR/$f"); done
      targets+=(entry "$HELPER_DIR/$helper_drafts")
      [ "$HELPER_ONLY" = 1 ] || targets+=(entry "$HELPER_DIR/install-ledger.json")
      targets+=(dir "$HELPER_DIR")
    fi
    [ "$HELPER_ONLY" = 1 ] || targets+=(tree "$BACKUP_ROOT" entry "$APP_DIR/.setup-state"
      entry "$APP_DIR/.setup-identity" dir "$APP_DIR")
  fi
  if [ "${#targets[@]}" -gt 0 ]; then
    if [ -f "$LEDGER" ]; then
      out="$(fs ledger-remove "$LEDGER" "$INSTALL_ID" "${targets[@]}")" || die "cannot remove the install files"
      uninstall_report "$out"
    else
      for ((id = 1; id < ${#targets[@]}; id += 2)); do uninstall_report "kept ${targets[id]}"; done
    fi
  fi
  left "$WORK_ROOT, the shared working directory in RAM; it is cleared at the next server start, or: rm -rf -- $WORK_ROOT"
  say "uninstall finished"
  for f in "${UNINSTALL_LEFT[@]+"${UNINSTALL_LEFT[@]}"}"; do say "left in place: $f"; done
  say "left in place: pulled images (docker image ls) and anonymous volumes (docker volume ls -f dangling=true); setup never deletes these"
}
