# shellcheck shell=bash

env_value() { fs env "$1" "$2"; }

candidate_mode() {
  if [ "$ROLE" = bot ]; then fs bot-source "$1"; else printf '%s\n' files; fi
}

installed_mounts() { fs bot-mounts "$APP_DIR/config.toml"; }

create_configs() {
  local -a create=() args=() pass=() tty=()
  local out name helper_key="" socket_dir="" v token="" probe=/dev/null config_path host_source
  for v in "${!SHAZZZBOT_RELAY_@}"; do
    if [[ "$v" =~ ^SHAZZZBOT_RELAY_(URL|KEY|FINGERPRINT)(_|$) ]]; then
      die "use SHAZZZBOT_RELAY instead of the old relay connection variables"
    fi
  done
  if [ -n "${1:-}" ]; then
    if [ ! -f "$1/.env" ] || { [ "$ROLE" = bot ] && [ ! -f "$1/config.toml" ]; }; then
      die "recorded installation needs an existing configuration; restore it before replacing the deployment"
    fi
    return 0
  fi
  [ -f "$APP_DIR/.env" ] || create+=(--create .env)
  if [ "$ROLE" = bot ]; then
    if [ -e "$APP_DIR/config.toml" ] && [ ! -f "$APP_DIR/config.toml" ]; then
      die "$APP_DIR/config.toml is not a file (Docker makes a directory when the file is missing); remove it and run again"
    fi
    [ -f "$APP_DIR/config.toml" ] || create+=(--create config.toml)
  fi
  if [ "${#create[@]}" -eq 0 ]; then
    say "configuration files exist; left unchanged"
    return 0
  fi
  [ "$MODE" = setup ] || [ "$ACTION" = repair ] || die "$APP_DIR lacks .env or config.toml; an upgrade never creates them"
  if dry; then
    plan "start the configuration questions and create: ${create[*]//--create /}"
    if [ "$ROLE" = bot ] && [ ! -f "$APP_DIR/config.toml" ]; then
      plan "choose an Unraid host source (default: files)"
    fi
    return 0
  fi
  mark_mutation
  ensure_image
  temp_in -d "$WORK_ROOT/wizard.XXXXXX"
  out="$TMPF"
  if [ "$HELPER" = yes ] && [ -f "$HELPER_DIR/api.key" ]; then
    helper_key="$(fs read "$HELPER_DIR/api.key")" || die "cannot read the private helper key"
    socket_dir="$WORK_ROOT/socket"
  fi
  SHAZZZBOT_HELPER_KEY="$helper_key" SHAZZZBOT_HELPER_SOCKET_DIR="$socket_dir" \
    fs restore-answers "$BACKUP_ROOT" "$out" "$APP_DIR" "$ROLE" "$METHOD" || die "cannot restore wizard answers"
  create=()
  [ -f "$APP_DIR/.env" ] || [ -f "$out/.env" ] || create+=(--create .env)
  if [ "$ROLE" = bot ]; then
    [ -f "$APP_DIR/config.toml" ] || [ -f "$out/config.toml" ] || create+=(--create config.toml)
  fi
  args=(--examples /setup --out /out --role "$ROLE" "${create[@]}")
  [ "$METHOD" = bot-only ] && args+=(--bot-only)
  [ "$UNATTENDED" = 1 ] && args+=(--no-prompt)
  if [ "$ROLE" = bot ]; then
    if [ "$HELPER" = yes ] && [ -f "$HELPER_DIR/api.key" ]; then
      helper_key="$(fs read "$HELPER_DIR/api.key")"
      socket_dir="$WORK_ROOT/socket"
    else
      socket_dir="$WORK_ROOT/socket"
    fi
  fi
  if [ -f "$APP_DIR/.env" ]; then
    helper_key="$(env_value "$APP_DIR/.env" SHAZZZBOT_HELPER_KEY)"
  fi
  for v in SHAZZZBOT_DISCORD_TOKEN SHAZZZBOT_APP_ID SHAZZZBOT_GUILD_ID SHAZZZBOT_STATUS_CHANNEL_ID \
      SHAZZZBOT_AUDIT_CHANNEL_ID SHAZZZBOT_COMMANDS_CHANNEL_ID SHAZZZBOT_TIMEZONE SHAZZZBOT_UPS SHAZZZBOT_RELAY \
      SHAZZZBOT_RELAY_ALLOW SHAZZZBOT_RELAY_KEYS SHAZZZBOT_HELPER_KEY \
      SHAZZZBOT_HELPER_SOCKET_DIR SHAZZZBOT_SET_ICON DISCORD_TOKEN SHAZZZBOT_NETDATA_URL SHAZZZBOT_JELLYFIN_URL \
      SHAZZZBOT_JELLYFIN_KEY SHAZZZBOT_RESTART_ALLOW SHAZZZBOT_PERMS_ADMIN_ROLES SHAZZZBOT_PERMS_OPERATE_ROLES \
      SHAZZZBOT_PERMS_VIEW_ROLES; do
    pass+=(-e "$v")
  done
  [ -f "$APP_DIR/.env" ] && token="$(env_value "$APP_DIR/.env" DISCORD_TOKEN)"
  if [ -t 0 ]; then tty=(-t); fi
  if [[ " ${create[*]} " == *" config.toml "* ]]; then
    temp_in "$WORK_ROOT/probe.XXXXXX"
    probe="$TMPF"
    say "looking for the time zone, UPS, Netdata, Jellyfin, and containers on this server"
    COMMAND_TIMEOUT=30 bounded python3 -I -B "$SETUP_HOME/tools/setup_probe.py" >"$probe" || : >"$probe"
  fi
  if [ "${#create[@]}" -eq 0 ]; then
    say "reusing saved wizard answers"
  elif [ -n "${SHAZZZBOT_WIZARD_PYTHON:-}" ]; then
    args=("${args[@]/#\/setup/$SRC}")
    args=("${args[@]/#\/out/$out}")
    DISCORD_TOKEN="$token" SHAZZZBOT_HELPER_KEY="$helper_key" SHAZZZBOT_HELPER_SOCKET_DIR="$socket_dir" \
      SHAZZZBOT_APP="${SHAZZZBOT_WIZARD_APP:-$SRC}" SHAZZZBOT_PROBE="$probe" COMMAND_TIMEOUT=1800 \
      bounded "$SHAZZZBOT_WIZARD_PYTHON" -I -B "$SRC/tools/setup_config.py" "${args[@]}" || die "configuration not created"
  else
    DISCORD_TOKEN="$token" SHAZZZBOT_HELPER_KEY="$helper_key" SHAZZZBOT_HELPER_SOCKET_DIR="$socket_dir" COMMAND_TIMEOUT=1800 \
      docker run --rm -i "${tty[@]+"${tty[@]}"}" --read-only \
      --tmpfs /tmp:rw,noexec,nosuid,size=16m -e TMPDIR=/tmp --cap-drop ALL \
      --security-opt no-new-privileges:true --user 0 "${pass[@]}" -e SHAZZZBOT_PROBE=/setup/probe.json \
      -v "$SRC/tools/setup_config.py:/setup/setup_config.py:ro" \
      -v "$SRC/tools/setup_steps.py:/setup/setup_steps.py:ro" \
      -v "$probe:/setup/probe.json:ro" -v "$SRC/.env.example:/setup/.env.example:ro" \
      -v "$SRC/config.example.toml:/setup/config.example.toml:ro" -v "$out:/out" \
      "$(wizard_image)" python -I -B /setup/setup_config.py "${args[@]}" || die "configuration not created"
  fi
  config_path="$out/config.toml"
  [ -f "$config_path" ] || config_path="$APP_DIR/config.toml"
  if [ -f "$out/.env" ] || [ -f "$out/config.toml" ]; then
    host_source="$(candidate_mode "$config_path")" || die "cannot read the candidate host source"
    if [ "$host_source" = api ]; then
      for name in .env config.toml; do
        [ -f "$out/$name" ] && continue
        if [ "$name" = .env ]; then
          fs read-private-env "$APP_DIR/$name" "$(id -u)" | fs write "$out/$name" || die "cannot stage current environment"
        else fs read "$APP_DIR/$name" | fs write "$out/$name" || die "cannot stage current configuration"; fi
      done
      validate_candidate "$out" prepare
    elif [ "$ROLE" = bot ] && [ "$HELPER" = yes ] && [ ! -f "$APP_DIR/.env" ] && [ -f "$out/.env" ]; then
      install_helper full "$out/.env"
      if [ -f "$out/config.toml" ]; then helper_wire_env "$out" attach
      else helper_wire_env "$out"; fi
    fi
  fi
  fs save-answers "$BACKUP_ROOT" "$out" "$APP_DIR" "$ROLE" "$METHOD" || die "cannot preserve wizard answers"
  for name in .env config.toml; do
    [ -f "$out/$name" ] || continue
    fs trust "$out/$name" || die "wizard produced an untrusted file"
    chmod 600 -- "$out/$name"
    if [ "$name" = config.toml ] && [ "$REQUIRE_ROOT" = 1 ]; then chown "$BOT_UID" -- "$out/$name"; fi
    watch_file "$APP_DIR/$name"
    local owner
    owner="$(id -u)"
    if [ "$name" = config.toml ] && [ "$REQUIRE_ROOT" = 1 ]; then owner="$BOT_UID"; fi
    bounded cat -- "$out/$name" | replace_file "$APP_DIR/$name" "$owner" || die "cannot install wizard output"
    seal_file "$APP_DIR/$name"
    # shellcheck disable=SC2034 # read by deploy in setup_deploy.sh; reviewed 2026-11
    CREATED_CFG=1
    say "created $APP_DIR/$name (mode 600)"
  done
}

ensure_dirs() {
  local dir gid data_uid profile
  if [ "${DATA_REPLACEMENT:-0}" = 0 ]; then
    if [ ! -d "$APP_DIR/data" ]; then
      [ -z "${ST_REF:-}" ] || die "recorded installation data directory is missing: $APP_DIR/data"
      if dry; then plan "mkdir $APP_DIR/data"; else
        fs mkdir "$APP_DIR/data" || die "cannot create the data directory"
        ledger "$APP_DIR/data" created
        if [ "$REQUIRE_ROOT" = 1 ]; then chown "$BOT_UID" -- "$APP_DIR/data"; fi
      fi
    fi
    data_uid="$(id -u)"
    [ "$REQUIRE_ROOT" != 1 ] || data_uid="$BOT_UID"
    dry || fs data-directory "$APP_DIR/data" "$data_uid" || die "untrusted data directory"
  fi
  [ "$ROLE" = bot ] || return 0
  profile="$(installed_mounts)" || die "cannot read the bot mount policy"
  [ "$profile" != api ] || return 0
  dir="$(env_value "$APP_DIR/.env" HELPER_SOCKET_DIR)"
  [ "$dir" = "$WORK_ROOT/socket" ] || die "HELPER_SOCKET_DIR must be $WORK_ROOT/socket"
  gid="$(env_value "$APP_DIR/.env" HELPER_GID)"
  gid="${gid:-10001}"
  fs socket-directory "$dir" "$gid" || die "cannot prepare the helper socket directory in place"

}


select_method() {
  local m answer n
  local -a avail=() names
  read -r -a names <<< "$([ "$ROLE" = relay ] && echo "$METHODS_RELAY" || echo "$METHODS_BOT")"
  [ -z "$METHOD" ] || [[ " ${names[*]} " == *" $METHOD "* ]] || die "method $METHOD is not offered for a $ROLE node"
  while :; do
    run_probes
    print_table
    avail=()
    for m in "${names[@]}"; do
      [ -z "$(missing "$m")" ] && avail+=("$m")
    done
    if [ -n "$METHOD" ]; then
      [ -z "$(missing "$METHOD")" ] && return 0
      say "method $METHOD needs: $(missing "$METHOD")"
      [ "$UNATTENDED" = 0 ] || die "missing prerequisites for $METHOD: $(missing "$METHOD"); see the table above"
    elif [ "$UNATTENDED" = 1 ]; then
      die "--unattended needs --method (available now: ${avail[*]:-none})"
    fi
    printf '\nInstall methods:\n'
    n=0
    for m in "${names[@]}"; do
      if [[ " ${avail[*]} " == *" $m "* ]]; then
        n=$((n + 1))
        printf '  %s) %s\n' "$n" "$m"
      else
        printf '  -  %s (needs: %s)\n' "$m" "$(missing "$m")"
      fi
    done
    answer="$(ask_line "Choose a number, r to recheck, or c to cancel:")" || exit 1
    case "$answer" in
      r|R) continue ;;
      c|C) die "setup cancelled" ;;
      *)
        if [[ "$answer" =~ ^[0-9]+$ ]] && [ "$answer" -ge 1 ] && [ "$answer" -le "${#avail[@]}" ]; then
          METHOD="${avail[$((answer - 1))]}"
          return 0
        fi
        warn "not a choice: $answer" ;;
    esac
  done
}

select_helper() {
  local answer installed=0
  if [ "$ROLE" = relay ]; then
    HELPER=no
    return 0
  fi
  [ "$HELPER" = no ] && return 0
  if [ -e "$HELPER_DIR" ] || [ -L "$HELPER_DIR" ] || [ -e "$HOOK_DIR/script" ] || [ -L "$HOOK_DIR/script" ]; then
    installed="$(helper_inspect installed "$HELPER_DIR")" || die "cannot verify the installed helper"
  fi
  if [ "$HELPER" = ask ] && [ "$installed" = 0 ] && { [ "$MODE" = upgrade ] || [ "$UNATTENDED" = 1 ] || dry; }; then
    HELPER=no
    return 0
  fi
  while :; do
    if [ -z "$(missing helper)" ]; then
      if [ "$HELPER" = ask ] && [ "$installed" = 0 ]; then
        if confirm "Install the optional host helper (Tasks section and UPS settings)?" n; then
          HELPER=yes
        else
          HELPER=no
        fi
      else
        HELPER=yes
      fi
      return 0
    fi
    say "the host helper needs: $(missing helper); see the table above"
    if [ "$UNATTENDED" = 1 ]; then
      [ "$HELPER" = yes ] && die "--helper given, but the helper prerequisites are missing"
      warn "host helper update skipped"
      HELPER=no
      return 0
    fi
    answer="$(ask_line "Helper: s to skip it, r to recheck, or c to cancel:")" || exit 1
    case "$answer" in
      s|S) HELPER=no; return 0 ;;
      r|R) run_probes; print_table ;;
      c|C) die "setup cancelled" ;;
    esac
  done
}

run_migration() {
  trust_install
  trust_identity
  assert_resources
  capture_images
  migrate_configuration
}
