# shellcheck shell=bash

install_file() {
  local text="$1" dest="$2"
  if [ -f "$dest" ] && [ "$(< "$dest")" = "$text" ]; then
    if [ "${METHOD:-}" != docker-run ] || [ "$dest" != "${APP_DIR:-}/docker-proxy/haproxy.cfg" ] \
      || fs proxy-readable "$APP_DIR" >/dev/null 2>&1; then return 0; fi
  fi
  if dry; then plan "write $dest"; return 0; fi
  mark_mutation
  watch_file "$dest"
  fs mkdir "$(dirname "$dest")" || die "cannot create destination directory"
  printf '%s\n' "$text" | replace_file "$dest" || die "cannot safely replace $dest"
  seal_file "$dest"
  FILES_CHANGED=1
  say "wrote $dest"
}

install_files() {
  local text
  if dry; then
    plan "install the $REF compose file and docker-proxy/haproxy.cfg into $APP_DIR as needed"
    return 0
  fi
  if [[ "$METHOD" = compose-* ]]; then
    text="$(render_install_compose)" || die "cannot prepare the Compose candidate"
    install_file "$text" "$APP_DIR/$(compose_file)"
  fi
  if [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ]; then
    text="$(fs read "$SRC/docker-proxy/haproxy.cfg")" || die "cannot read the required proxy configuration"
    [ -n "$text" ] || die "the required proxy configuration is empty"
    install_file "$text" "$APP_DIR/docker-proxy/haproxy.cfg"
  fi
}

render_install_compose() {
  local file=compose.yaml text
  [ "$ROLE" = bot ] || file=compose.relay.yaml
  if [ "$METHOD" = compose-image ]; then
    text="$(compose_for_image "$SRC/$file")" || return 1
    printf '%s\n' "$text" | fs layout-compose-input "$APP_DIR" "${DATA_BIND:-$APP_DIR/data}"
  else
    fs layout-compose "$APP_DIR" "$SRC/$file" "$SOURCE_DIR" "${DATA_BIND:-$APP_DIR/data}"
  fi
}

persist_docker_gid() {
  [ "$ROLE" = bot ] && [ "$METHOD" != bot-only ] && ! dry || return 0
  local gid dest="${1:-$APP_DIR}/.env"
  gid="$(docker_socket_gid "$DOCKER_SOCK")" || die "cannot configure docker-proxy"
  if [ "$(env_value "$dest" DOCKER_GID)" = "$gid" ]; then return 0; fi
  if [ -n "${1:-}" ]; then
    fs docker-env "$dest" "$gid" | fs write "$dest" || die "cannot prepare the candidate Docker socket group"
    return 0
  fi
  mark_mutation
  fs docker-env "$dest" "$gid" "$BACKUP_PATH" || die "cannot save DOCKER_GID in .env"
  seal_file "$dest"
  FILES_CHANGED=1
}

proxy_image() {
  local line
  while IFS= read -r line; do
    if [[ "$line" =~ ^[[:space:]]+image:[[:space:]]+(haproxy:[^[:space:]]+@sha256:[0-9a-f]{64})$ ]]; then
      printf '%s\n' "${BASH_REMATCH[1]}"
      return 0
    fi
  done < "$SRC/compose.yaml"
  die "compose.yaml has no digest-pinned haproxy image"
}

ensure_image() {
  local built version
  [ "$IMAGE_READY" = 1 ] && return 0
  case "$METHOD" in
    compose-build)
      version="$(fs read "$SOURCE_DIR/VERSION")" || die "cannot read the build VERSION"
      [[ "$version" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] \
        || die "build VERSION must be canonical MAJOR.MINOR.PATCH"
      record_build_intent
      if docker image inspect "$DEV_IMAGE" >/dev/null 2>&1; then
        assert_image "$DEV_IMAGE"
        if docker image inspect "$PREV_IMAGE" >/dev/null 2>&1; then assert_image "$PREV_IMAGE"; fi
        guarded_docker tag "$DEV_IMAGE" "$PREV_IMAGE" || die "cannot save previous image"
      fi
      say "building the image"
      built="$(cd "$SOURCE_DIR" && GUARD_DOCKER_GROUP=1 COMMAND_TIMEOUT=1800 bounded nice -n 19 ionice -c3 docker build -q \
        --build-arg OS_REFRESH="$(date -u +%F)" --label "org.shazzzbot.install=$INSTALL_ID" --label "org.opencontainers.image.revision=$REF" \
        --label "org.opencontainers.image.source=${REPO_URL%.git}" \
        --label "org.opencontainers.image.version=$version" .)" \
        || die "build failed; the running containers are unchanged"
      [[ "$built" =~ ^sha256:[0-9a-f]{64}$ ]] || die "build returned an invalid image identity"
      guarded_docker tag "$built" "$DEV_IMAGE" || die "cannot promote the completed image"
      ;;
    *)
      # shellcheck disable=SC2153 # IMAGE is initialized by setup.sh; reviewed 2026-11
      say "pulling $IMAGE:$REF"
      COMMAND_TIMEOUT=600 docker pull -q "${PINNED_IMAGE:-$IMAGE:$REF}" >/dev/null || die "cannot pull $IMAGE:$REF"
      ;;
  esac
  IMAGE_READY=1
}

wizard_image() {
  if [ "$METHOD" = compose-build ]; then printf '%s\n' "$DEV_IMAGE"; else printf '%s\n' "$PINNED_IMAGE"; fi
}

compose_file() {
  if [ "$ROLE" = relay ] && [ "$METHOD" = compose-build ]; then printf 'compose.relay.yaml\n'
  else printf 'compose.yaml\n'; fi
}

compose() {
  compose_from "$APP_DIR/$(compose_file)" "$APP_DIR/.env" "$@"
}

compose_from() {
  local file="$1" env_file="$2" socket_gid=""
  shift 2
  local guard=0 legacy=0
  local -a files=(-f "$file")
  if [ "${1:-}" = --legacy-recovery ]; then legacy=1; shift; fi
  if [ "${1:-}" = --launch-override ]; then files+=(-f "$2"); shift 2; fi
  case "${1:-}" in up|create|start|stop|rm|pull) guard=1 ;; esac
  if [ "$ROLE" = bot ] && [ "$legacy" = 0 ]; then socket_gid="$(docker_socket_gid "$DOCKER_SOCK")" || return 1; fi
  (cd "$APP_DIR" && GUARD_DOCKER_GROUP="$guard" DOCKER_GID="$socket_gid" SHAZZZBOT_INSTALL_ID="$INSTALL_ID" \
    docker compose --project-directory "$APP_DIR" --env-file "$env_file" -p "$PROJECT" "${files[@]}" "$@")
}

service() { if [ "$ROLE" = relay ]; then echo relay; else echo shazzzbot; fi; }
container() { if [ "$ROLE" = relay ]; then echo shazzzbot-relay; else echo shazzzbot; fi; }

running() {
  case "$METHOD" in
    compose-*) [ "$(compose ps --format '{{.State}}' "$(service)" 2>/dev/null || true)" = running ] ;;
    *) [ "$(docker inspect --format '{{.State.Running}}' "$(container)" 2>/dev/null || true)" = true ] ;;
  esac
}

logs_since() {
  case "$METHOD" in
    compose-*) compose logs --no-log-prefix --since "$1" "$(service)" 2>&1 || true ;;
    *) docker logs --since "$1" "$(container)" 2>&1 || true ;;
  esac
}

PARK_RE='^(shazzzbot|shazzzbot-proxy|shazzzbot-relay)-(prev|new)-[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}$'
RESTARTED=0
PARKED_ROWS=()

parking_mode() {
  [[ "$METHOD" != compose-* ]] && [ -n "$ST_REF" ] && [[ "${BACKUP_PATH##*/}" =~ ^[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}$ ]]
}

parking() { parking_mode && [ "${ROLLING_BACK:-0}" = 0 ]; }

park_services() {
  if [ "$ROLE" = relay ]; then echo shazzzbot-relay
  elif [ "$METHOD" = docker-run ]; then printf '%s\n' shazzzbot shazzzbot-proxy
  else echo shazzzbot; fi
}

container_row() {
  local out
  out="$(docker ps -a --no-trunc --filter "name=^/$1\$" --format '{{.ID}} {{.State}}')" || return 1
  [[ -z "$out" || "$out" =~ ^[0-9a-f]{64}\ [a-z]+$ ]] || return 1
  printf '%s\n' "$out"
}

check_unrecorded_containers() {
  local name row
  [ -z "$ST_REF" ] && [[ "$METHOD" = docker-run || "$METHOD" = bot-only ]] || return 0
  for name in $(park_services); do
    row="$(container_row "$name")" || die "Cannot verify that $name is absent. The container was left unchanged."
    [ -z "$row" ] || die "Cannot replace $name without .setup-state. Restore deployment state from a verified backup and rerun setup. The container was left unchanged."
  done
}

check_proxy_rollback_access() {
  local unverified='Cannot verify Docker socket access for the previous proxy. Setup left the containers unchanged.'
  local info user source src groups uid ugid owner perm gid g config extra socket_ok=0 num='^(0|[1-9][0-9]{0,9})$'
  local -a group_ids=()
  local format='{{.Config.User}}|{{range .Mounts}}{{if eq .Destination "/var/run/docker.sock"}}{{.Source}};'
  format+='{{end}}{{end}}|{{range .HostConfig.GroupAdd}}{{.}} {{end}}'
  format+='|{{range .Mounts}}{{if eq .Destination "/usr/local/etc/haproxy/haproxy.cfg"}}'
  format+='{{if and (eq .Type "bind") (not .RW)}}{{.Source}}{{else}}!{{end}};{{end}}{{end}}'
  info="$(docker inspect --format "$format" "$1")" || die "$unverified"
  IFS='|' read -r user source groups config extra <<< "$info" || die "$unverified"
  src="${source%;}"
  [[ -n "$src" && "$src;" = "$source" && "$src" != *";"* ]] || die "$unverified"
  local node
  node="$(stat -Lc '%d:%i' -- "$src" 2>/dev/null)" && [ "$node" = "$(stat -Lc '%d:%i' -- "$DOCKER_SOCK" 2>/dev/null)" ] \
    || die "$unverified"
  uid="${user%%:*}"; ugid=""; [ "$user" = "$uid" ] || ugid="${user#*:}"
  [[ "$uid" =~ $num ]] || die "$unverified"
  [ -z "$ugid" ] || [[ "$ugid" =~ $num ]] || die "$unverified"
  for g in $ugid $groups; do
    [[ "$g" =~ $num ]] || die "$unverified"
    group_ids+=("$g")
  done
  gid="$(docker_socket_gid "$src" 2>/dev/null)" || die "$unverified"
  read -r owner perm < <(stat -Lc '%u %a' -- "$src") && [[ "$owner" =~ $num && "$perm" =~ ^[0-7]{1,4}$ ]] \
    || die "$unverified"
  if [ "$uid" = "$owner" ]; then
    (( (8#$perm & 0600) != 0600 )) || socket_ok=1
  else
    for g in "${group_ids[@]}"; do [ "$g" != "$gid" ] || socket_ok=1; done
  fi
  [ "$socket_ok" = 1 ] \
    || die "The previous Docker proxy cannot use the current Docker socket after a restart. Setup left the containers unchanged."
  [[ -z "$extra" && "$info" != *$'\n'* && "$config" = /*\; && "${config%;}" != *\;* ]] \
    || die "Cannot verify the previous Docker proxy configuration bind. Setup left the containers unchanged."
  if ! fs proxy-rollback-readable "$APP_DIR" "$BACKUP_PATH" "$HELPER_DIR" "${config%;}" "$uid" "$ugid" "${group_ids[@]}"; then
    die "The previous Docker proxy cannot read its restored configuration after a restart. Setup left the containers unchanged."
  fi
}

sweep_parked() {
  local rows id name state label txn file
  rows="$(docker ps -a --no-trunc --format '{{.ID}} {{.Names}} {{.State}}')" || die "cannot list containers"
  while read -r id name state; do
    [[ "$name" =~ $PARK_RE ]] || continue
    label="$(docker inspect --format '{{index .Config.Labels "org.shazzzbot.install"}}' "$id")" \
      || die "cannot inspect container $name"
    [ "$label" = "$INSTALL_ID" ] || die "container $name is not owned by this install; left unchanged"
    [ "$state" != running ] || die "kept container $name is running; left unchanged"
    [ "${BASH_REMATCH[2]}" = prev ] || continue
    txn="${name##*-prev-}"
    commit_ids "$txn" && [[ " ${COMMIT_IDS[*]} " = *" $id "* ]] \
      || die "container $name is an original kept by an unfinished recovery; nothing changed"
  done <<< "$rows"
  while read -r id name state; do
    [[ "$name" =~ $PARK_RE ]] || continue
    held_docker rm "$id" >/dev/null || die "cannot remove kept container $name"
    say "removed $name, left by an earlier run"
  done <<< "$rows"
  for file in "$BACKUP_ROOT"/commit.*; do
    [ -e "$file" ] || continue
    remove_committed "${file##*/commit.}" || die "cannot finish removing containers kept by an earlier run"
  done
}

park_containers() {
  local txn="${BACKUP_PATH##*/}" name row id state inventory
  local expected slot old old_image old_state
  local -a launch_services launch_tags
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    load_recorded_launch && [ "${#launch_tags[@]}" -eq 0 ] || return 1
  fi
  inventory="txn $txn"$'\n'
  while read -r name; do
    row="$(container_row "$name")" || die "cannot look up container $name"
    if [ -z "$row" ]; then inventory+="$name absent"$'\n'; continue; fi
    read -r id state <<< "$row"
    [[ "$state" =~ ^(running|exited|created)$ ]] || die "container $name is $state; left unchanged"
    [ "$(docker inspect --format '{{.Name}} {{index .Config.Labels "org.shazzzbot.install"}}' "$id")" \
      = "/$name $INSTALL_ID" ] || die "container $name is not owned by this install; left unchanged"
    [ "$name" != shazzzbot-proxy ] || check_proxy_rollback_access "$id"
    inventory+="$name $id $state"$'\n'
  done < <(park_services)
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    expected="txn $txn"$'\n'
    for row in "${launch_services[@]}"; do
      read -r slot old old_image old_state _ <<< "$row"
      if [ "$old" = absent ]; then expected+="$slot absent"$'\n'; continue; fi
      [ "$(docker inspect --format '{{.Image}}' "$old")" = "$old_image" ] || return 1
      expected+="$slot $old $old_state"$'\n'
    done
    [ "$inventory" = "$expected" ] || die "the recorded Docker slots changed before parking"
  fi
  sweep_parked
  printf '%s' "$inventory" | fs write "$(parked_file)" || die "cannot save the container inventory"
  start_parking || die "cannot save the recovery journal"
  while read -r name id state; do
    [[ "$id" =~ ^[0-9a-f]{64}$ ]] || continue
    held_docker rename "$id" "$name-prev-$txn" >/dev/null || die "cannot set aside container $name"
    say "kept $name as $name-prev-$txn"
    held_docker stop "$id" >/dev/null || die "cannot stop container $name-prev-$txn"
  done <<< "$inventory"
}

launch() {
  local name="$1" txn="${BACKUP_PATH##*/}" id
  shift
  if ! parking; then
    if [[ "$txn" =~ ^[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}$ ]]; then
      [ -z "$ST_REF" ] || return 1
      guarded_docker run -d --name "$name" --label "org.shazzzbot.txn=$txn" "$@" >/dev/null
      return
    fi
    docker run -d --name "$name" "$@" >/dev/null
    return
  fi
  id="$(held_docker create --name "$name-new-$txn" --label "org.shazzzbot.txn=$txn" "$@")" || return 1
  [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
  held_docker rename "$id" "$name" >/dev/null || return 1
  [ "${DATA_REPLACEMENT:-0}" != 1 ] || return 0
  held_docker start "$id" >/dev/null
}

parked_file() { printf '%s/parked.%s\n' "$BACKUP_ROOT" "${BACKUP_PATH##*/}"; }

parked_record() {
  local file lines=() svc i=0 ids=" " bad
  file="$(parked_file)"
  [ -e "$file" ] || [ -L "$file" ] || return 1
  [ -f "$file" ] && [ ! -L "$file" ] && mapfile -t lines < "$file" || return 2
  [ "$(tail -c 1 "$file" | od -An -tx1 | tr -d ' ')" = 0a ] || return 2
  bad="$(LC_ALL=C tr -d 'a-z0-9 .\n-' < "$file" | wc -c)" && [ "$bad" = 0 ] || return 2
  [ "${lines[0]:-}" = "txn ${BACKUP_PATH##*/}" ] || return 2
  while read -r svc; do
    i=$((i + 1))
    [[ "${lines[i]:-}" =~ ^$svc\ (([0-9a-f]{64})\ (running|exited|created)|absent)$ ]] || return 2
    [ -z "${BASH_REMATCH[2]}" ] || [[ "$ids" != *" ${BASH_REMATCH[2]} "* ]] || return 2
    ids+="${BASH_REMATCH[2]} "
  done < <(park_services)
  [ "${#lines[@]}" = $((i + 1)) ] || return 2
  PARKED_ROWS=("${lines[@]:1}")
}

rollback_parked() {
  local since record row
  since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  record="${PARKED_STATE:-2}"
  [ "$record" != 2 ] || { warn "the container inventory $(parked_file) is unreadable"; return 1; }
  if [ "$record" = 0 ]; then
    settle_parked stop && restore_parked && settle_parked check || return 1
  fi
  row="$(container_row "$(container)")" || return 1
  if [ "$RESTARTED" = 1 ]; then healthy "$since" previous || return 1
  elif [[ "$row" = *" running" ]]; then healthy now || return 1
  else say "the previous $ROLE was not running; it is left stopped"; fi
}

drop_candidates() {
  local ids id txn="${BACKUP_PATH##*/}"
  local -a rows
  [[ "$txn" =~ ^[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}$ ]] || return 1
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    ids="$(fs data-rollback-candidates "$BACKUP_PATH" "$METHOD" "$ROLE")" || return 1
  else
    ids="$(docker ps -a --no-trunc -q --filter "label=org.shazzzbot.txn=$txn" \
      --filter "label=org.shazzzbot.install=$INSTALL_ID")" || return 1
  fi
  [ -n "$ids" ] || return 0
  mapfile -t rows <<< "$ids"
  for id in "${rows[@]}"; do [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1; done
  for id in "${rows[@]}"; do held_docker rm -f "$id" >/dev/null || return 1; done
}

restore_parked() {
  local txn="${BACKUP_PATH##*/}" name id state actual row i
  [ "${#PARKED_ROWS[@]}" -gt 0 ] || return 1
  for ((i = ${#PARKED_ROWS[@]} - 1; i >= 0; i--)); do
    read -r name id state <<< "${PARKED_ROWS[i]}"
    if [ "$id" = absent ]; then
      row="$(container_row "$name")" && [ -z "$row" ] || { warn "container $name should not exist"; return 1; }
      continue
    fi
    actual="$(docker inspect --format '{{.Name}}' "$id")" || return 1
    case "$actual" in
      "/$name") ;;
      "/$name-prev-$txn") held_docker rename "$id" "$name" >/dev/null || return 1 ;;
      *) warn "kept container $id is now named $actual; left unchanged"; return 1 ;;
    esac
    if [ "$state" = running ] && [ "$(docker inspect --format '{{.State.Running}}' "$id")" != true ]; then
      held_docker start "$id" >/dev/null || return 1
      [ "$name" != "$(container)" ] || RESTARTED=1
    fi
    [ "$(docker inspect --format '{{.Name}} {{.State.Running}}' "$id")" = "/$name $([ "$state" = running ] \
      && echo true || echo false)" ] || { warn "container $name did not return to its recorded state"; return 1; }
    say "restored $name"
  done
}

run_containers() {
  local emhttp notify socket_dir gid bind normalized proxy="" socket_gid profile image="${PINNED_IMAGE:-$IMAGE:$1}"
  local -a host_binds=() helper_bind=() groups=() data_binds=()
  if [ "$ROLLING_BACK" = 1 ] && [ -n "$OLD_BOT_IMAGE" ]; then image="$OLD_BOT_IMAGE"; fi
  if [ "$ROLE" = bot ] && [ "$METHOD" = docker-run ]; then
    socket_gid="$(docker_socket_gid "$DOCKER_SOCK")" || return 1
    if [ "$ROLLING_BACK" = 1 ] && [ -n "$OLD_PROXY_IMAGE" ]; then proxy="$OLD_PROXY_IMAGE"
    else proxy="$(proxy_image)" || return 1; fi
  fi
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    image="$DATA_IMAGE"
    proxy="$DATA_PROXY_IMAGE"
  fi
  data_binds=(--mount "type=bind,source=${DATA_BIND:-$APP_DIR/data},target=/data" -e "SHAZZZBOT_DATA_GENERATION=${DATA_GENERATION:-}")
  if [ -n "${DATA_GENERATION:-}" ]; then
    data_binds+=(--mount "type=bind,source=${DATA_BIND%/data},target=/run/shazzzbot-upgrade,readonly")
  fi
  temp_in -d "$WORK_ROOT/env.XXXXXX"
  normalized="$TMPF/.env"
  fs env-file "$APP_DIR/.env" "$normalized" || die "cannot normalize the environment file"
  local -a common=(--label "org.shazzzbot.install=$INSTALL_ID" --restart unless-stopped --read-only --tmpfs /tmp --cap-drop ALL
    --log-driver json-file
    --security-opt no-new-privileges:true --log-opt max-size=10m --log-opt max-file=3)
  if [ "$ROLE" = relay ]; then
    bind="$(env_value "$APP_DIR/.env" RELAY_BIND)"
    launch shazzzbot-relay "${common[@]}" --memory 256m --pids-limit 128 -e SHAZZZBOT_ROLE=relay --env-file "$normalized" \
      -p "${bind:-0.0.0.0}:$RELAY_PORT:$RELAY_PORT" "${data_binds[@]}" "$image"
    return
  fi
  profile="$(installed_mounts)" || die "cannot read the bot mount policy"
  if [ "$profile" = files ]; then
    notify="$(env_value "$APP_DIR/.env" NOTIFY_DIR)"
    emhttp="$(env_value "$APP_DIR/.env" EMHTTP_DIR)"
    notify="${notify:-/tmp/notifications}"
    while [[ "$notify" = ?*/ ]]; do notify="${notify%/}"; done
    host_binds=(-v /proc:/host/proc:ro -v /sys:/host/sys:ro -v "${emhttp:-/var/local/emhttp}:/host/emhttp:ro")
    if [[ "$notify" = /* && "$notify" != *,* && "/$notify/" != */./* && "/$notify/" != */../* ]] \
        && [ -d "$notify" ] && [ ! -L "$notify" ]; then
      host_binds+=(--mount "type=bind,source=$notify,target=/host/notifications,readonly")
    else
      say "notifications folder '$notify' is not a real folder; starting without Unraid notifications"
    fi
  fi
  if [ "$profile" != api ]; then
    socket_dir="$(env_value "$APP_DIR/.env" HELPER_SOCKET_DIR)"
    [ -n "$socket_dir" ] || die "HELPER_SOCKET_DIR must name the prepared socket directory"
    gid="$(env_value "$APP_DIR/.env" HELPER_GID)"
    groups=(--group-add "${gid:-10001}")
    helper_bind=(-v "$socket_dir:/run/shazzzbot-helper:ro")
  fi
  if ! docker network inspect shazzzbot >/dev/null 2>&1; then
    docker network create --label "org.shazzzbot.install=$INSTALL_ID" shazzzbot >/dev/null || return 1
  else
    [ "$(docker network inspect --format '{{index .Labels "org.shazzzbot.install"}}' shazzzbot)" = "$INSTALL_ID" ] \
      || die "network shazzzbot is not owned by this install"
  fi
  if [ "$METHOD" = docker-run ]; then
    launch shazzzbot-proxy --network shazzzbot --network-alias docker-proxy "${common[@]}" \
      --user 99:99 --group-add "$socket_gid" --memory 128m --pids-limit 64 \
      -v "$APP_DIR/docker-proxy/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro" \
      -v "$DOCKER_SOCK:/var/run/docker.sock" "$proxy" || return 1
  fi
  launch shazzzbot --network shazzzbot "${common[@]}" --memory 512m --pids-limit 128 \
    "${groups[@]}" --env-file "$normalized" -e SHAZZZBOT_ROLE=bot "${host_binds[@]}" \
    -v "$APP_DIR/config.toml:/config/config.toml:ro" "${data_binds[@]}" \
    "${helper_bind[@]}" \
    "$image"
}

check_launch_env() {
  [ "$ROLE" != relay ] || fs private-env "$APP_DIR/.env" "$(id -u)" relay
}

start() {
  check_launch_env || die "relay environment refused before launch"
  if [ "$ROLE" = bot ] && [ "$METHOD" = docker-run ]; then
    fs proxy-readable "$APP_DIR" || die "Cannot verify the replacement Docker proxy configuration. Setup left the containers unchanged."
  fi
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    data_quiesce_and_clone || die "cannot quiesce the previous launch and clone its data"
  elif parking; then
    park_containers
  fi
  case "$METHOD" in
    compose-build|compose-image)
      if [ "$METHOD" = compose-image ] && [ "${DATA_REPLACEMENT:-0}" = 0 ]; then
        compose pull -q || die "docker compose pull failed"
      fi
      start_compose_candidate || die "Docker Compose launch failed"
      ;;
    *) run_containers "$REF" || die "docker run failed" ;;
  esac
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then data_start_candidates || die "cannot start verified data candidates"; fi
}

healthy() {
  local since="$1" phase="${2:-normal}" id="${3:-}" proxy="${4:-}" component="${5:-all}"
  local deadline=$((SECONDS + (HEALTH_TIMEOUT > 0 ? HEALTH_TIMEOUT : 5))) COMMAND_TIMEOUT
  local connected='INFO shazzzbot\.connection: Discord connected'
  # A rolled-back container runs the previous release, which announces itself in its own words.
  [ "$phase" != previous ] || connected='INFO shazzzbot(\.connection)?: (Discord connected|logged in as .+)'
  local -x REQUEST_END="$deadline"
  while :; do
    COMMAND_TIMEOUT=$((deadline - SECONDS))
    [ "$COMMAND_TIMEOUT" -gt 0 ] || COMMAND_TIMEOUT=1
    if [ -n "$id" ]; then
      if [ "$(docker inspect --format '{{.State.Running}}' "$id" 2>/dev/null)" = true ] \
          && readiness "$phase" "$id" "$proxy" "$component"; then return 0; fi
    elif running && readiness; then
      if [ "$ROLE" = relay ] || [ "$since" = now ]; then return 0; fi
      if logs_since "$since" | grep -Eq "^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} $connected\$"; then
        return 0
      fi
    fi
    if [ "$HEALTH_TIMEOUT" = 0 ] || [ "$SECONDS" -ge "$deadline" ]; then break; fi
    sleep "$HEALTH_POLL"
  done
  say "readiness not confirmed since $since" >&2
  return 1
}

print_relay_lines() {
  local values key fp address="<this machine's address>" detected="" candidate=""
  values="$(bounded python3 -I -B "$SETUP_HOME/tools/setup_manage.py" data-relay-pair "$APP_DIR" "${INSTALL_ID:-}")" \
    || die "cannot read relay data/api.key and cert.pem; api.key must be a regular file owned by uid 10001, mode 0600"
  key="${values%%$'\n'*}"
  fp="${values#*$'\n'}"
  if detected="$(COMMAND_TIMEOUT=5 bounded tailscale ip -4 2>/dev/null)" \
    && candidate="$(printf '%s' "$detected" | COMMAND_TIMEOUT=5 bounded python3 -I -B -c \
      'import ipaddress,sys; print(ipaddress.IPv4Address(sys.stdin.read()))' 2>/dev/null)"; then
    address="$candidate"
    printf '\nUsing this machine\047s Tailscale IPv4 address.\n'
  else
    printf '\nPairing template: replace <this machine\047s address> with an address the bot can reach.\n'
  fi
  printf 'Add this secret line to the bot\047s .env:\n\n'
  printf 'RELAY=https://%s:%s,%s,%s\n\n' "$address" "$RELAY_PORT" "$key" "$fp"
  printf 'The bot must reach this machine directly on TCP %s.\n' "$RELAY_PORT"
  printf 'Tailscale is recommended. Set RELAY_BIND to the Tailscale IPv4 address, then run:\n'
  printf '  bash setup.sh --role relay --action reinstall\n'
  printf 'No port forward is needed with Tailscale. Address detection does not change RELAY_BIND.\n'
  printf 'Otherwise, open the host firewall and forward TCP %s to this machine where needed.\n' "$RELAY_PORT"
  printf 'Recreate the bot after saving its .env.\n'
}

deploy() {
  local since profile=files primary_phase=normal
  [ "${DATA_NOOP:-0}" = 0 ] || return 0
  if dry; then
    plan "prepare the image, start the $ROLE with $METHOD, and wait for it to report healthy"
    return 0
  fi
  if [ -n "$ST_METHOD" ] && ! fs drift "$APP_DIR" "$ROLE" "$METHOD" "$REF" >/dev/null 2>&1; then
    CONFIG_DRIFT=1
  fi
  if [ "${DATA_REPLACEMENT:-0}" = 0 ] && deployment_current; then
    say "the $ROLE already runs ${REF:0:12}; nothing to change"
    return 0
  fi
  prepared_identity
  if [ "${DATA_REPLACEMENT:-0}" = 0 ] && [ "$MODE" = setup ] && ! confirm "Start the $ROLE now?" y; then
    say "not started; run setup.sh again to start it"
    return 0
  fi
  if [ "$ROLE" = bot ]; then profile="$(installed_mounts)" || die "cannot read the bot mount policy"; fi
  save_launch_record normal || die "Cannot verify the previous launch. No containers will be replaced."
  mark_mutation
  ensure_image
  ensure_dirs
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
    data_prepare_images || die "candidate image cannot run a verified data trial; use an installer with trial support"
  fi
  since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  say "starting the $ROLE ($METHOD)"
  compose_rollback_ready || die "Cannot verify the previous Compose launch. No containers will be replaced."
  if [ -n "$LAUNCH_SHA" ]; then
    SERVICE_CHANGED=1 journal_save || die "Cannot record the container launch intent."
  fi
  # shellcheck disable=SC2034 # read by rollback in setup_prereqs.sh; reviewed 2026-11
  SERVICE_CHANGED=1
  start
  if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then primary_phase=trial; fi
  say "waiting up to ${HEALTH_TIMEOUT}s for the $ROLE to report healthy"
  if healthy "$since" "$primary_phase" "${DATA_PRIMARY:-}" "${DATA_PROXY:-}"; then
    if [ "${DATA_REPLACEMENT:-0}" = 1 ]; then
      data_select_candidate || die "cannot publish the verified data selection"
    fi
    watch_file "$(state_file)"
    fs layout-state-data "$APP_DIR" "$METHOD" "$ROLE" "$REF" | replace_file "$(state_file)" \
      || die "cannot save deployment state"
    seal_file "$(state_file)"
    watch_file "$APP_DIR/.setup-identity"
    fs identity-data "$APP_DIR" "$ROLE" "$METHOD" "$REF" | replace_file "$APP_DIR/.setup-identity" \
      || die "cannot save install identity"
    seal_file "$APP_DIR/.setup-identity"
    commit_install || die "cannot record the finished install; the next setup run completes it"
    say "OK: the $ROLE runs ${REF:0:12}"
    [ "$ROLE" = relay ] && print_relay_lines
    return 0
  fi
  if [[ "$profile" = api || "$profile" = api-helper ]]; then
    die "API-mode readiness failed. Check the bot log and Unraid API admission."
  fi
  logs_since "$since" | grep -v -E '(^|[^[:alnum:]_])RELAY(_[0-9]+)?=' | tail -n 20 | sed 's/^/  log: /' >&2 || true
  die "the $ROLE did not report healthy within ${HEALTH_TIMEOUT}s; check its log"
}

runtime_matches() {
  local name expected="${PINNED_IMAGE:-$IMAGE:$REF}" expected_id actual_id running_ref
  [ "$METHOD" != compose-build ] || expected="$DEV_IMAGE"
  if [[ "$METHOD" = compose-* ]]; then name="$(compose ps -q "$(service)")" || return 1
  else name="$(container)"; fi
  [ -n "$name" ] || return 1
  running_ref="$(docker inspect --format '{{.Config.Image}}' "$name")" || return 1
  expected_id="$(docker image inspect --format '{{.Id}}' "$expected")" || return 1
  [[ "$running_ref" = "$expected" || "$running_ref" = "$expected_id" ]] || return 1
  actual_id="$(docker inspect --format '{{.Image}}' "$name")" || return 1
  if [ -e "${APP_DIR:-}/.setup-data" ] || [ -L "${APP_DIR:-}/.setup-data" ]; then
    runtime_data_matches "$name" || return 1
  fi
  [[ "$expected_id" =~ ^sha256:[0-9a-f]{64}$ ]] && [ "$expected_id" = "$actual_id" ] && runtime_mounts_match "$name"
}

deployment_current() {
  [ "$CODE_CHANGED" = 0 ] && [ "$CREATED_CFG" = 0 ] && [ "$FILES_CHANGED" = 0 ] && [ "$ST_METHOD" = "$METHOD" ] \
    && [ "$ST_ROLE" = "$ROLE" ] && [ "$ST_REF" = "$REF" ] && [ "$CONFIG_DRIFT" = 0 ] \
    && running && runtime_matches && healthy now
}

report() {
  dry && return 0
  case "$METHOD" in
    compose-*) compose ps 2>&1 | sed 's/^/  /' || true ;;
    *) docker ps --filter name=shazzzbot 2>&1 | sed 's/^/  /' || true ;;
  esac
  say "images retained by this install (no cleanup performed):"
  docker image ls --filter "reference=$IMAGE*" \
    --filter "label=org.opencontainers.image.source=${REPO_URL%.git}" \
    --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | sed 's/^/  /' || warn "cannot list retained images"
  docker image ls --filter "label=org.shazzzbot.install=$INSTALL_ID" \
    --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | sed 's/^/  /' || warn "cannot list retained build images"
  [ -z "$BACKUP_PATH" ] || [ "$BACKUP_PATH" = none ] || say "backup of the previous files: $BACKUP_PATH"
}

