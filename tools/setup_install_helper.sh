# shellcheck shell=bash

helper_running() {
  local identity
  if [ "${1:-}" = pinned ] && [ ! -f "$HELPER_DIR/config.json" ]; then
    identity="$(fs helper "$HELPER_DIR/config.json" "$HELPER_RUNTIME")" || die "helper identity could not be verified"
  else
    identity="$(helper_identity helper)" || die "helper identity could not be verified"
  fi
  [ -n "$identity" ]
}

# Recovery restart: an entry disabled during setup (a successful read) keeps the helper stopped.
resume_helper() {
  local state i
  for i in 1 2 3; do
    if state="$(fs hook-active "$HOOK_DIR" "$HELPER_DIR")"; then
      [ "$state" = 1 ] || { warn "the User Scripts startup entry is disabled; the helper stays stopped"; return 0; }
      break
    fi
    [ "$i" = 3 ] || sleep 2
  done
  start_helper
}


helper_private_dir() {
  helper_update_lock
  check_helper_release_version
  local helper_was
  if [ "$HELPER_ONLY" = 1 ] && [ -n "${SHAZZZBOT_HELPER_HOME:-}" ]; then
    helper_transaction check-pending "$HELPER_DIR" || die "helper home changed or needs transaction recovery"
    export HELPER_RUNTIME="$HELPER_DIR/helper.pyz"
    return 0
  fi
  HELPER_DIR="$(fs resolve-helper "$HELPER_DIR")" || die "cannot resolve the helper appdata pool"
  helper_was="$(was "$HELPER_DIR")"
  fs init-helper "$HELPER_DIR" "$INSTALL_ID" || die "cannot initialize the helper private home"
  # shellcheck disable=SC2034 # read by ledger in setup_layout.sh; reviewed 2026-11
  if [ "$HELPER_ONLY" = 1 ]; then LEDGER="$HELPER_DIR/install-ledger.json"; fi
  ledger "$HELPER_DIR" "$helper_was"
  HELPER_RUNTIME="$HELPER_DIR/helper.pyz"
  export HELPER_RUNTIME
}

check_helper_release_version() {
  local status=0
  helper_inspect release-version "$HELPER_DIR" "$HELPER_RELEASE_TAG" "$VERSION_TAG" || status=$?
  case "$status" in
    0) return 0 ;;
    2) die "The selected helper release is older than the installed helper. Download a newer installer or use --version for an explicit rollback." ;;
    *) die "helper release version validation failed; use --version for an explicit rollback" ;;
  esac
}

helper_update_lock() {
  local descriptor
  if [ -z "${SHAZZZBOT_HELPER_UPDATE_LOCK_FD:-}" ]; then
    helper_inspect update-lock "$WORK_ROOT/socket" || die "cannot prepare the helper update lock"
    exec {descriptor}<>"$WORK_ROOT/socket/update.lock"
    export SHAZZZBOT_HELPER_UPDATE_LOCK_FD="$descriptor"
  fi
  helper_inspect update-lock "$WORK_ROOT/socket" || die "cannot acquire the helper update lock"
}

helper_release_manifest() {
  local tag="${VERSION_TAG:-$OWN_TAG}"
  [ "$DETECTED_PLATFORM" = unraid ] || die "not supported yet: helper platform $DETECTED_PLATFORM"
  if [ -n "${RELEASE_DATA:-}" ]; then tag="$RELEASE_VERIFIED_TAG"; fi
  if [ "$METHOD" = compose-build ] && [ -z "$VERSION_TAG" ]; then
    tag="v$(bounded python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from shazzzbot.helper.constants import parse_version; print(parse_version(open(sys.argv[2], "rb").read(64)))' \
      "$SETUP_HOME" "$SRC/VERSION")" || die "the checkout has no valid VERSION file; use --no-helper"
  fi
  [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "invalid helper release version"
  [ -z "$VERSION_TAG" ] || [ "$tag" = "$VERSION_TAG" ] || die "helper release version mismatch"
  if [ -z "${RELEASE_DATA:-}" ]; then
    temp_in -d "$WORK_ROOT/helper-manifest.XXXXXX"
    RELEASE_MANIFEST="$TMPF/release.json"
    curl -fsSL --proto '=https' --max-time 30 --max-filesize 65536 -o "$RELEASE_MANIFEST" \
      -- "$SOURCE_URL/$tag/release.json" || die "cannot download the helper digest manifest"
    authenticate_release "$tag"
    check_source_handoff "$tag"
  fi
  release_field "$tag" helper_sha256 >/dev/null || die "invalid helper release manifest"
  HELPER_RELEASE_TAG="$tag"
  if [ "$METHOD" = compose-build ]; then
    [ "$(release_field "$tag" revision)" = "$REF" ] \
      || die "the checkout has no matching released helper digest; use --no-helper or a released revision"
  fi
}

helper_platform_bundle() {
  local stage="$1" manifest rows name digest size
  HELPER_RELEASE_PROOF=""
  [ "$DETECTED_PLATFORM" = unraid ] || die "not supported yet: helper platform $DETECTED_PLATFORM"
  if [ -n "$HELPER_BUNDLE" ]; then helper_local_bundle "$stage"; return; fi
  [ -n "${RELEASE_DATA:-}" ] || die "release signature was not verified"
  manifest="$stage/helper-unraid.json"
  curl -fsSL --proto '=https' --max-time 30 --max-filesize 65536 -o "$manifest" \
    -- "$SOURCE_URL/$HELPER_RELEASE_TAG/helper-unraid.json" || die "cannot download the Unraid helper manifest"
  rows="$(bounded python3 -I -B - "$SETUP_HOME" "$RELEASE_DATA" "$manifest" "$HELPER_RELEASE_TAG" "$DETECTED_PLATFORM" <<'PYTHON'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from tools.setup_artifacts import platform_manifest, release_bytes

value = platform_manifest(Path(sys.argv[3]), release_bytes(sys.argv[2].encode(), sys.argv[4]), sys.argv[5])
for name, record in value['files'].items():
    print(name, record['sha256'], record['size'], sep='\t')
PYTHON
)" || die "invalid platform helper manifest; nothing was executed"
  while IFS=$'\t' read -r name digest size; do
    curl -fsSL --proto '=https' --max-time 120 --max-filesize "$size" -o "$stage/$name" \
      -- "$SOURCE_URL/$HELPER_RELEASE_TAG/$name" || die "cannot download verified helper file $name"
    fs verify "$stage/$name" "$digest" || die "helper file differs from its released digest: $name"
  done <<< "$rows"
  HELPER_RELEASE_PROOF="$RELEASE_DATA"
}

helper_flash_policy() {
  local writable
  fs code "$SETUP_HOME" || die "installer code is not trusted"
  writable="$(bounded python3 -I -B - "$SETUP_HOME" <<'PYTHON'
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from shazzzbot.helper import process
from shazzzbot.helper.constants import ENV, MAX_UPDATE
from shazzzbot.helper.platforms.unraid import flash_writable, nfs_flash_writable

async def inspect():
    rc, lines, truncated = await process.execute(["/usr/bin/testparm", "-s"], 5, MAX_UPDATE, errors=False,
        env={**ENV, "HOME": "/", "TMPDIR": "/"})
    if rc or truncated:
        raise ValueError("flash SMB configuration unavailable")
    smb, nfs = flash_writable("\n".join(lines)), nfs_flash_writable()
    return smb or nfs

print(int(asyncio.run(inspect())))
PYTHON
)" || die "cannot prove the flash SMB share is safe; no helper secrets were created"
  if [ "$writable" = 1 ]; then
    [ "$ACCEPT_FLASH" = 1 ] || die "flash is writable over SMB/NFS; disable write access or pass --accept-flash-share"
    warn "--accept-flash-share allows anyone who can write the flash share to run code as root"
    confirm "Accept that anyone who can write the flash share can run code as root?" n \
      || { [ "$UNATTENDED" = 1 ] || die "writable flash was not accepted"; }
  fi
}

check_helper_launcher() {
  if [ -f "$HELPER_DIR/policy.json" ]; then
    fs helper-policy "$HELPER_DIR" || die "existing helper policy leaves its private home"
  fi
  if [ -e "$HOOK_DIR/script" ] || [ -L "$HOOK_DIR/script" ]; then
    fs check-launcher "$HOOK_DIR" "$HELPER_DIR" || die "existing helper hook does not match its identity"
  elif [ -d "$HOOK_DIR" ]; then
    fs empty "$HOOK_DIR" || die "the User Scripts entry contains unidentified files"
  fi
}

prepare_helper_bundle() {
  local HELPER_RELEASE_PROOF="" format installed
  [ -z "$HELPER_STAGE" ] || return 0
  if [ "$HELPER_PREFLIGHT_DONE" = 0 ]; then helper_flash_policy; fi
  if [ -z "$HELPER_BUNDLE" ]; then helper_release_manifest; fi
  temp_in -d "$WORK_ROOT/helper-bundle.XXXXXX"
  helper_platform_bundle "$TMPF"
  HELPER_STAGE="$TMPF/helper.pyz"
  if [ -n "$HELPER_BUNDLE" ]; then
    HELPER_EXPECTED="$(bounded python3 -I -B -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' \
      "$HELPER_STAGE")" || die "cannot read the local helper digest"
  else
    HELPER_EXPECTED="$(release_field "$HELPER_RELEASE_TAG" helper_sha256)" || die "cannot read the released helper digest"
  fi
  fs verify "$HELPER_STAGE" "$HELPER_EXPECTED" || die "helper differs from its verified digest; nothing was executed"
  format="$(helper_inspect generation-format "$HELPER_STAGE")" || die "cannot verify helper archive format"
  if [ "$format" = 1 ]; then
    installed="$(helper_inspect installed-trust-format "$HELPER_DIR" "$HOOK_DIR/script")" \
      || die "cannot verify the installed helper; nothing was changed"
    [ "$installed" != 0 ] || die "This helper bundle uses the old flat layout, which cannot update a v1.0.0 helper. Run the published installer without --helper-bundle, or build a bundle with: python3 tools/build_helper.py --bundle-dir DIR --revision COMMIT"
  fi
  if [ -n "$HELPER_RELEASE_PROOF" ]; then
    printf '%s' "$HELPER_RELEASE_PROOF" | fs write "${HELPER_STAGE%/*}/verified-release.json" \
      || die "cannot record verified helper release for config approval"
  fi
}

install_helper() {
  local stage expected text gid is_current previous="" was_running=0 was_active=0 template="$SRC/helper.example.json"
  local profile="${1:-}" helper_env="${2:-}" generation_format repin confirmed=""
  local -a approval_mode=()
  [ "$HELPER" = yes ] && [ "$HELPER_DONE" = 0 ] || return 0
  HELPER_DONE=1
  if dry; then
    plan "verify the helper in $WORK_ROOT, install in real-pool appdata, and prepare one User Scripts hook"
    return 0
  fi
  prepare_helper_bundle
  stage="$HELPER_STAGE" expected="$HELPER_EXPECTED"
  helper_private_dir
  check_helper_launcher
  generation_format="$(helper_inspect generation-format "$stage")" || die "cannot verify helper archive format"
  if [ "${UNATTENDED:-0}" != 0 ] || [ ! -t 0 ]; then approval_mode=(baseline-only); fi
  is_current="$(helper_inspect current "$HELPER_DIR" "${stage%/*}" "${approval_mode[@]}")" || die "cannot verify the current helper"
  if [ "$is_current" = 1 ] && { [ "$generation_format" = 2 ] || helper_running; }; then
    if [ -n "$profile" ]; then
      helper_inspect profile "$HELPER_DIR" "$profile" || die "helper profile mismatch; review config.json and re-pin interactively"
    fi
    [ "$generation_format" = 2 ] || bounded env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B \
      "$stage" --config "$HELPER_DIR/config.json" --check || die "the installed helper configuration is invalid"
    if [ "$generation_format" = 2 ]; then
      helper_inspect generation-retain "$HELPER_DIR" || warn "helper generation retention could not be completed"
    fi
    say "helper is current; nothing to install"
    return 0
  fi
  helper_inspect capture "$HELPER_DIR" "${stage%/*}" "${approval_mode[@]}" || die "cannot capture the helper config"
  if [ "$generation_format" != 2 ] && [ ! -f "$HELPER_DIR/config.json" ] && [ -f "${stage%/*}/config.approved.json" ]; then
    die "installed helper config is missing; setup cannot replace it safely"
  fi
  repin="$(helper_inspect repin-needed "${stage%/*}")" || die "cannot verify helper re-pin status"
  case "$repin" in 0|1) ;; *) die "invalid helper re-pin status" ;; esac
  if [ "$repin" = 1 ]; then
    if [ "$generation_format" = 2 ] && [ ! -f "${stage%/*}/config.previous.json" ]; then
      die "Restore config.pinned.json to the bytes matching the installed flash pin, then rerun setup. Generation cutover needs a verified rollback config."
    fi
    if [ "$UNATTENDED" != 0 ] || [ ! -t 0 ]; then
      die "changed helper config requires interactive re-pin approval; --yes cannot approve it. Rerun setup in a TTY without --unattended or --yes."
    fi
    confirmed="$(helper_inspect candidate-digest "${stage%/*}")" || die "cannot verify the helper config approval digest"
    [[ "$confirmed" =~ ^[0-9a-f]{64}$ ]] || die "invalid helper config approval digest"
    confirm "Re-pin helper config SHA-256 $confirmed?" n || die "helper config re-pin refused"
  fi
  if [ -n "$profile" ]; then
    helper_inspect profile "$HELPER_DIR" "$profile" "${stage%/*}" \
      || die "helper profile mismatch; review config.json and re-pin interactively"
  fi
  helper_inspect revalidate "$HELPER_DIR" "${stage%/*}" ${confirmed:+"$confirmed"} \
    || die "helper changed during config approval"
  if [ "$generation_format" != 2 ] && [ -e "$HELPER_DIR/config.json" ]; then
    bounded env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B \
      "$stage" --config "$HELPER_DIR/config.json" --check || die "the helper configuration is invalid"
  fi
  if [ "$generation_format" != 2 ] && { [ -e "$HELPER_DIR/helper.pyz" ] || [ -L "$HELPER_DIR/helper.pyz" ] \
      || [ -e "$HELPER_DIR/helper.pyz.prev" ] || [ -L "$HELPER_DIR/helper.pyz.prev" ]; }; then
    backup_now
    previous="$(fs select-helper "$HELPER_DIR" "${stage%/*}/rollback.pyz" "$BACKUP_PATH")" \
      || die "no pinned helper archive is available for rollback"
  fi
  if [ "$generation_format" != 2 ] && [ -n "$BACKUP_PATH" ]; then
    helper_inspect backup-config "$HELPER_DIR" "${stage%/*}" "$BACKUP_PATH" || die "cannot save the verified config baseline"
  fi
  was_active="$(fs read "$HELPER_DIR/.identity.json" | bounded python3 -I -B -c \
    'import json,sys; print(int(json.load(sys.stdin)["active"] is True))')" || die "cannot read the helper identity"
  if [ "$was_active" = 1 ]; then
    was_active="$(fs hook-active "$HOOK_DIR")" || die "cannot read the helper startup schedule"
  fi
  if [ "$generation_format" = 2 ] && [ -f "${stage%/*}/config.previous.json" ]; then
    if helper_running pinned; then was_running=1; fi
    if [ "${SHAZZZBOT_SETUP_DEBUG:-0}" = 1 ]; then
      printf 'DEBUG: Verified prior helper liveness for generation cutover: %s\n' "$was_running" >&2
    fi
  elif [ -f "$HELPER_DIR/config.json" ] && helper_running; then
    was_running=1
  fi
  mark_mutation
  export HELPER_CHANGED=1
  [ "$was_running" = 0 ] || export HELPER_WAS_RUNNING=1
  journal_save || die "cannot save the recovery journal"
  if [ "$generation_format" != 2 ] && [ "$was_running" = 1 ]; then
    stop_helper || die "helper did not drain; its installed files are unchanged"
  fi
  helper_inspect revalidate "$HELPER_DIR" "${stage%/*}" ${confirmed:+"$confirmed"} \
    || die "helper changed before config publication"
  if [ "$generation_format" != 2 ] && [ "$was_active" = 1 ]; then
    fs helper-identity "$HELPER_DIR" "$INSTALL_ID" "$HOOK_DIR/script" 0 \
      | replace_file "$HELPER_DIR/.identity.json" || die "cannot pause the helper startup hook"
  fi
  if [ ! -f "$HELPER_DIR/config.json" ] && [ ! -f "${stage%/*}/config.approved.json" ]; then
    gid=""
    if [ "$HELPER_ONLY" = 1 ]; then template="$SETUP_HOME/helper.example.json"; fi
    if [ "$HELPER_ONLY" = 0 ] || [ -n "${SHAZZZBOT_HELPER_APP:-}" ]; then
      gid="$(env_value "${helper_env:-$APP_DIR/.env}" HELPER_GID)"
    fi
    text="$(bounded python3 -I -B - "$template" "$HELPER_DIR" "${gid:-10001}" "$ACCEPT_FLASH" "$SETUP_HOME" "${profile:-full}" <<'PYTHON'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[5])
from shazzzbot.helper.formats import dump, load
cfg = load(json.loads(Path(sys.argv[1]).read_text()), 'helper config', 1)
root = Path(sys.argv[2])
profile = sys.argv[6]
cfg.update(profile=profile, enabled=['tasks', 'ups_shutdown', 'telemetry' if profile == 'api' else 'vms'],
           key_file=str(root / 'api.key'),
           log_file=str(root / 'helper.log'), socket='/tmp/shazzzbot-helper/socket/helper.sock',
           socket_gid=int(sys.argv[3]), installation_policy=str(root / 'policy.json'))
if sys.argv[4] == '1':
    cfg['accept_flash_share'] = True
print(json.dumps(dump(cfg, 1), indent=2))
PYTHON
)" || die "cannot prepare the helper configuration"
    install_file "$text" "$HELPER_DIR/config.json"
  elif [ "$generation_format" != 2 ]; then
    helper_inspect approved-data "$HELPER_DIR" "${stage%/*}" | replace_file "$HELPER_DIR/config.json" \
      || die "cannot publish the approved helper config"
  fi
  if [ ! -f "$HELPER_DIR/api.key" ]; then
    bounded python3 -I -B -c 'import secrets; print(secrets.token_hex(32))' \
      | replace_file "$HELPER_DIR/api.key" || die "cannot create the helper key"
  fi
  if [ "$generation_format" = 2 ]; then
    install_helper_generation "${stage%/*}" "$was_running" "$was_active"
    return
  fi
  text="$(bounded python3 -I -B - "$HELPER_DIR/helper.pyz" "$expected" "$HELPER_DIR/config.json" "$SETUP_HOME" <<'PYTHON'
import json, sys
sys.path.insert(0, sys.argv[4])
from shazzzbot.helper.formats import dump
print(json.dumps(dump(dict(zip(('artifact', 'sha256', 'config'), sys.argv[1:4])), 1)))
PYTHON
)" || die "cannot prepare the helper pin"
  if [ -n "$previous" ]; then
    fs read "${stage%/*}/rollback.pyz" | replace_file "$HELPER_DIR/helper.pyz.prev" || die "cannot save the old helper"
    text="$(printf '%s' "$text" | bounded python3 -I -B -c \
      'import json,sys; p=json.load(sys.stdin); p["previous_sha256"]=sys.argv[1]; print(json.dumps(p))' "$previous")" \
      || die "cannot prepare the previous helper pin"
  fi
  install_file "$text" "$HELPER_DIR/policy.json"
  fs read "$stage" | replace_file "$HELPER_DIR/helper.pyz" || die "cannot install the verified helper"
  fs read "${stage%/*}/shazzzbot-helper-unraid.py" | replace_file "$HELPER_DIR/shazzzbot-helper-unraid.py" \
    || die "cannot install the verified Unraid helper entry"
  fs read "${stage%/*}/helper-unraid.json" | replace_file "$HELPER_DIR/helper-unraid.json" \
    || die "cannot install the verified Unraid helper manifest"
  text="$(fs launcher-text "$HELPER_DIR" "$HOOK_DIR/script" "${stage%/*}/shazzzbot-helper-unraid.py")" \
    || die "cannot prepare the helper boot hook"
  printf '%s\n' "$text" | helper_inspect publish-hook "$HELPER_DIR" "${stage%/*}" "$BACKUP_PATH" \
    || die "helper hook changed before publication"
  export FILES_CHANGED=1
  say "wrote $HOOK_DIR/script"
  install_file shazzzbot-helper "$HOOK_DIR/name"
  install_file 'Verified read-only host checks for Shazzzbot' "$HOOK_DIR/description"
  fs helper-identity "$HELPER_DIR" "$INSTALL_ID" "$HOOK_DIR/script" 0 \
    | replace_file "$HELPER_DIR/.identity.json" || die "cannot record the prepared helper"
  bounded env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B \
    "$stage" --config "$HELPER_DIR/config.json" --check || die "the verified helper failed its configuration check"
  local scheduled=disabled
  if [ "$was_active" = 1 ]; then
    scheduled="$(fs schedule "$HOOK_DIR" "$BACKUP_PATH" preserve)" || die "cannot read the User Scripts startup schedule"
    [ "$scheduled" = enabled ] || { was_active=0 was_running=0; export HELPER_WAS_RUNNING=0; warn "the User Scripts startup entry was disabled during setup; leaving it disabled"; journal_save || die "cannot save the recovery journal"; }
  elif confirm "Schedule the helper At Startup of Array in User Scripts?" n; then
    scheduled="$(fs schedule "$HOOK_DIR" "$BACKUP_PATH")" || die "cannot save the User Scripts startup schedule"
  fi
  if [ "$scheduled" = enabled ]; then
    fs helper-identity "$HELPER_DIR" "$INSTALL_ID" "$HOOK_DIR/script" 1 \
      | replace_file "$HELPER_DIR/.identity.json" || die "cannot activate the helper hook"
  else
    say "helper installed but NOT running; rerun setup.sh --helper to enable its startup hook"
    return 0
  fi
  if [ "$was_running" = 1 ] || [ "$was_active" = 1 ] || confirm "Start the host helper now?" n; then
    start_helper || die "helper startup failed; inspect $HELPER_DIR/helper.log"
    helper_inspect approved-data "$HELPER_DIR" "${stage%/*}" | replace_file "$HELPER_DIR/config.pinned.json" \
      || die "cannot save the pinned helper config baseline"
    say "helper running; storage $HELPER_DIR, socket $WORK_ROOT/socket"
  else
    say "helper installed but NOT running; start it with: /bin/bash $(printf '%q' "$HOOK_DIR/script")"
  fi
}

install_helper_generation() {
  local stage="$1" running="$2" enabled="$3" start=0 app="$APP_DIR" timeout
  if [ "$HELPER_ONLY" = 1 ]; then app="$SHAZZZBOT_HELPER_APP"; fi
  if [ ! -e "$HOOK_DIR/script" ]; then
    if confirm "Schedule the helper At Startup of Array in User Scripts?" n; then
      enabled=1
      if confirm "Start the host helper now?" n; then start=1; fi
    fi
  elif [ "$running$enabled" = 11 ]; then start=1; fi
  timeout="$(helper_inspect generation-timeout "$HELPER_DIR" "$running" "$start")" \
    || die "cannot determine the helper cutover deadline"
  COMMAND_TIMEOUT="$timeout" helper_inspect generation-install "$HELPER_DIR" "$HOOK_DIR/script" "$BACKUP_PATH" \
    "$app" "$stage" "$INSTALL_ID" "$HELPER_ONLY" "$running" "$enabled" "$start" \
    || die "helper generation cutover failed; its verified backup will be restored"
  export FILES_CHANGED=1
  install_file shazzzbot-helper "$HOOK_DIR/name"
  install_file 'Verified read-only host checks for Shazzzbot' "$HOOK_DIR/description"
}
