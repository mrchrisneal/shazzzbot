import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from shazzzbot import schema

needs_api = pytest.mark.skipif("api" not in schema.HOST_SOURCES, reason="API mode is not in this release")

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = ROOT / "setup.sh"

SCRIPTS = (SCRIPT, *sorted((ROOT / "tools").glob("setup_*.sh")))

TOKEN = "MTAxMjM0NTY3ODkwMTIzNDU2Nzg5.GaBcDe.abcdefghijklmnopqrstuvwxyz0123456789"

GUILD, STATUS, AUDIT, COMMANDS = "123456789012345678", "223456789012345678", "323456789012345678", "423456789012345678"

APP_ID = "523456789012345678"

SOURCE_FILES = ("VERSION", ".env.example", "config.example.toml", "compose.yaml", "compose.relay.yaml",
                "helper.example.json",
                "docker-proxy/haproxy.cfg", "tools/setup_config.py", "tools/setup_steps.py",
                "shazzzbot-helper-unraid.py",
                *(str(path.relative_to(ROOT)) for path in sorted((ROOT / "shazzzbot/helper").rglob("*.py"))))

BOT_ANSWERS = "y\n\nn\n\n\n\n\n\n\ny\n"

RELAY_ANSWERS = "y\n\ny\n"

RELAY_LOG = "relay listening on :8443\ncertificate SHA-256=" + "a" * 64 + "\n"

DOCKER_STUB = r"""#!/bin/bash
set +eu +o pipefail
printf '%s\n' "$*" >> "$STUB_LOG"
s="$STUB_ROOT"
model() { python3 "$STUB_DOCKER_MODEL" "$1" "$s" "$SHAZZZBOT_APP_DIR" "${@:2}"; }
relay_files() {
  if [ -d "$s/relay-data" ] && [ ! -f "$SHAZZZBOT_APP_DIR/data/api.key" ]; then
    cp "$s/relay-data/"*.pem "$s/relay-data/api.key" "$SHAZZZBOT_APP_DIR/data/"
    chmod 600 "$SHAZZZBOT_APP_DIR/data/api.key" "$SHAZZZBOT_APP_DIR/data/key.pem"
    chown 10001 "$SHAZZZBOT_APP_DIR/data" "$SHAZZZBOT_APP_DIR/data/"*.pem "$SHAZZZBOT_APP_DIR/data/api.key"
  fi
}
printf '%s|%s|%s\n' "${DOCKER_HOST:-}" "${DOCKER_CONTEXT:-unset}" "${COMPOSE_REMOVE_ORPHANS:-unset}" >> "$s/daemon.env"
last="${*: -1}"
mkdir -p "$s/ids"
id_named() { grep -lxF -- "$1" "$s"/ids/* 2>/dev/null | head -n 1 | sed 's#.*/##'; }
image_id() {
  if [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]]; then printf '%s\n' "$1"
  elif [ -f "$s/tag_$1" ]; then cat "$s/tag_$1"
  else echo sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; fi
}
container_image() {
  if [ -f "$s/image_$1" ]; then cat "$s/image_$1"; else image_id default; fi
}
register() {
  local id; id="$(id_named "$1")"
  [ -n "$id" ] || { id="$(printf '%s' "$1" | sha256sum | cut -c1-64)"; printf '%s\n' "$1" > "$s/ids/$id"; }
  printf '%s\n' "$id"
}
access() {
  local prev="" user="" sock="" groups="" a
  for a in "$@"; do
    [ "$prev" != --user ] || user="$a"
    [ "$prev" != --group-add ] || groups+="$a "
    [[ "$prev" != -v || "$a" != *:/var/run/docker.sock ]] || sock="${a%:/var/run/docker.sock};"
    prev="$a"
  done
  printf '%s|%s|%s\n' "$user" "$sock" "$groups" > "$s/access_$name"
}
state_of() {
  if [ -f "$s/state_$1" ]; then cat "$s/state_$1"; elif [ -f "$s/run_$1" ]; then echo running; else echo exited; fi
}
if [ -f "$s/fail_at" ]; then
  while IFS= read -r p || [ -n "$p" ]; do
    if [ -n "$p" ] && [[ "$*" == $p ]]; then
      grep -vxF -- "$p" "$s/fail_at" >"$s/fail_at.t" || true; mv "$s/fail_at.t" "$s/fail_at"
      [ -s "$s/fail_at" ] || rm "$s/fail_at"
      exit 1
    fi
  done <"$s/fail_at"
fi
if [ -f "$s/kill_at" ] && [[ "$*" == $(cat "$s/kill_at") ]]; then
  rm "$s/kill_at"
  p=$PPID
  while [ "$p" -gt 1 ] && [ -r "/proc/$p/stat" ]; do
    next="$(awk '{print $4}' "/proc/$p/stat")"
    ! tr '\0' ' ' < "/proc/$p/cmdline" | grep -q "bundle/setup.sh" || kill -KILL "$p"
    p="$next"
  done
  exit 1
fi
if [ -f "$s/corrupt_at" ] && [[ "$*" == $(cat "$s/corrupt_at") ]]; then
  rm "$s/corrupt_at"
  for f in "$s"/*/parked.*; do
    case "$(cat "$s/corrupt_mode")" in
      empty) : >"$f" ;;
      header) head -n 1 "$f" >"$f.t" && mv "$f.t" "$f" ;;
      row) head -n 2 "$f" >"$f.t" && mv "$f.t" "$f" ;;
      nonewline) head -c -1 "$f" >"$f.t" && mv "$f.t" "$f" ;;
      nul) head -c -1 "$f" >"$f.t" && printf '\0' >>"$f.t" && mv "$f.t" "$f" ;;
      *) printf 'junk\n' >>"$f" ;;
    esac
  done
  exit 1
fi
for f in "$s"/run_* "$s"/stopped_*; do
  [ -e "$f" ] || continue; n="${f##*/run_}"; n="${n##*/stopped_}"; register "$n" >/dev/null
done
case "$1" in
  create)
    prev=""; name=""; txn=""
    for a in "$@"; do
      [ "$prev" != --name ] || name="$a"
      [[ "$a" != org.shazzzbot.txn=* ]] || txn="${a#*=}"
      [[ "$a" != org.shazzzbot.install=* ]] || printf '%s\n' "${a#*=}" > "$s/owner"
      prev="$a"
    done
    if [[ "$name" == shazzzbot-new-* && -f "$s/fail_up" ]]; then rm "$s/fail_up"; exit 1; fi
    [ ! -e "$s/run_$name" ] && [ ! -e "$s/stopped_$name" ] || exit 1
    touch "$s/stopped_$name"; id="$(register "$name")"; printf '%s\n' "$txn" > "$s/txn_$id"
    echo created > "$s/state_$name"
    model record-cli "$id" "$@" || exit 1
    image_id "$last" > "$s/image_$id"
    access "$@"
    printf '%s\n' "$last" > "$s/running-image"
    [[ " $* " != *" SHAZZZBOT_ROLE=relay "* ]] || relay_files
    printf '%s\n' "$id" ;;
  rename)
    old="$(cat "$s/ids/$2" 2>/dev/null)" || exit 1
    [ ! -e "$s/run_$3" ] && [ ! -e "$s/stopped_$3" ] || exit 1
    for k in run stopped access state; do [ ! -e "$s/${k}_$old" ] || mv "$s/${k}_$old" "$s/${k}_$3"; done
    printf '%s\n' "$3" > "$s/ids/$2" ;;
  stop|start)
    n="$(cat "$s/ids/$2" 2>/dev/null)" || exit 1
    if [ "$1" = stop ] && [ -e "$s/run_$n" ]; then mv "$s/run_$n" "$s/stopped_$n"; fi
    if [ "$1" = start ] && [ -e "$s/stopped_$n" ]; then
      mv "$s/stopped_$n" "$s/run_$n"; rm -f "$s/state_$n"
      [ ! -f "$s/compose_$n" ] || echo running > "$s/state"
    fi ;;
  ps)
    if [[ " $* " == *" --filter name=^/"* ]]; then
      for a in "$@"; do [[ "$a" != name=* ]] || n="${a#name=^/}"; done; n="${n%\$}"
      [ ! -e "$s/run_$n" ] && [ ! -e "$s/stopped_$n" ] || printf '%s %s\n' "$(register "$n")" "$(state_of "$n")"
      exit 0
    fi
    if [[ " $* " == *" --filter id="* ]]; then
      for a in "$@"; do [[ "$a" != id=* ]] || [ ! -e "$s/ids/${a#id=}" ] || echo "${a#id=}"; done
      exit 0
    fi
    if [[ " $* " == *" --filter label=com.docker.compose.service="* ]]; then
      for a in "$@"; do [[ "$a" != label=com.docker.compose.service=* ]] || n="${a##*=}"; done
      [ ! -e "$s/run_$n" ] && [ ! -e "$s/stopped_$n" ] || register "$n"
      exit 0
    fi
    if [[ " $* " == *" --filter label=org.shazzzbot.txn="* ]]; then
      for a in "$@"; do [[ "$a" != label=org.shazzzbot.txn=* ]] || t="${a#*txn=}"; done
      for f in "$s"/txn_*; do [ ! -e "$f" ] || [ "$(cat "$f")" != "$t" ] || [ ! -e "$s/ids/${f##*/txn_}" ] \
        || echo "${f##*/txn_}"; done
      exit 0
    fi
    if [[ " $* " == *" {{.ID}} {{.Names}} {{.State}} "* ]]; then
      for f in "$s"/ids/*; do
        [ ! -e "$f" ] || printf '%s %s %s\n' "${f##*/}" "$(cat "$f")" "$(state_of "$(cat "$f")")"
      done
      exit 0
    fi
    if [ "$2 $3" = "-aq --no-trunc" ]; then
      for f in "$s"/ids/*; do [ ! -f "$f" ] || echo "${f##*/}"; done
      exit 0
    fi
    if [ "$#" -eq 2 ] && [ "$2" = -aq ]; then
      if [ -f "$SHAZZZBOT_APP_DIR/.setup-data" ]; then
        for f in "$s"/ids/*; do [ ! -f "$f" ] || echo "${f##*/}"; done
        exit 0
      fi
      [ ! -f "$s/run_shazzzbot" ] || echo aaaaaaaaaaaa
      if [ -f "$s/run_docker-proxy" ] || [ -f "$s/run_shazzzbot-proxy" ]; then echo bbbbbbbbbbbb; fi
      if [ -f "$s/run_relay" ] || [ -f "$s/run_shazzzbot-relay" ]; then echo cccccccccccc; fi
    fi ;;
  info) [ "${2:-}" = --format ] && echo "$s"; exit 0 ;;
  exec)
    [ ! -f "$s/not_ready" ] || exit 1
    if [[ "$2" =~ ^[0-9a-f]{64}$ ]]; then
      case " $* " in
        *" ready-trial "*|*" ready-relay-trial "*) model ready "$2" trial; exit $? ;;
        *" ready "*|*" ready-relay "*) model ready "$2" normal; exit $? ;;
      esac
    fi
    exit 0 ;;
  image)
    if [ "$2" = ls ]; then
      if [[ " $* " == *" --filter reference="* && -f "$s/image" ]]; then
        for a in "$@"; do [[ "$a" != reference=* ]] || tag="${a#reference=}"; done
        [ ! -f "$s/tag_$tag" ] || cat "$s/tag_$tag"
      elif [ "$#" = 4 ] && [ "$3" = -q ] && [ -f "$s/image" ]; then echo aaaaaaaaaaaa; fi
      exit 0
    fi
    if [ "$2" = rm ]; then
      printf '%s\n' "$last" >> "$s/removed-images"; rm -f "$s/tag_$last"; exit 0
    fi
    [ -f "$s/image" ] || exit 1
    if [[ "$*" == *RepoDigests* ]]; then
      echo "ghcr.io/owner/project@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"; exit 0
    fi
    if [ -f "$s/missing-image" ] && [ "$last" = "$(< "$s/missing-image")" ]; then exit 1; fi
    if [[ "$*" == *'{{.Id}}|'* ]]; then
      printf '%s|%s\n' "$(image_id "$last")" "${SHAZZZBOT_INSTALL_ID:-$SHAZZZBOT_APP_DIR}"; exit 0
    fi
    if [[ "$*" == *"{{.Id}}"* ]]; then image_id "$last"; exit 0; fi
    [[ "$*" != *--format* ]] || printf '%s\n' "${SHAZZZBOT_INSTALL_ID:-$SHAZZZBOT_APP_DIR}"
    exit 0 ;;
  build)
    touch "$s/image"
    if [ -f "$s/build-image" ]; then cat "$s/build-image"
    else echo sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; fi ;;
  tag)
    pin="${2#sha256:}"
    [ "${#pin}" = 64 ] || pin=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    printf 'sha256:%s\n' "$pin" > "$s/tag_$3" ;;
  pull) touch "$s/image" ;;
  compose)
    if [[ " $* " != *" version "* ]]; then
      file=""; previous=""
      override=""; env_file=""
      for argument in "$@"; do
        [ "$previous" != --env-file ] || env_file="$argument"
        if [ "$previous" = -f ]; then
          if [ -z "$file" ]; then file="$argument"; else override="$argument"; fi
        fi
        previous="$argument"
      done
      [ -f "$file" ] || { echo 'Compose file is missing or not a regular file' >&2; exit 1; }
    fi
    case " $* " in
      *" version "*) echo 2.29.1 ;;
      *" ps --format "*) cat "$s/state" 2>/dev/null ;;
      *" ps -q "*|*" ps -a -q "*) [ ! -f "$s/run_$last" ] || echo "$last" ;;
      *" logs "*) cat "$s/logs" ;;
      *" rm "*)
        for service in shazzzbot docker-proxy relay; do
          [[ " $* " != *" $service "* ]] || rm -f "$s/run_$service"
        done
        rm -f "$s/state" ;;
      *" config "*) model config "$file" "$override" "$last" "$env_file"; exit $? ;;
      *" up "*|*" create "*)
        printf '%s\n' "${DOCKER_GID-unset}" >> "$s/compose-gids"
        n=0; [ ! -f "$s/ups" ] || n="$(cat "$s/ups")"; echo "$((n + 1))" > "$s/ups"
        [ ! -f "$s/fail_up" ] || { rm "$s/fail_up"; exit 1; }
        [ ! -f "$s/not_ready" ] || { [ "$n" -lt 1 ] || rm "$s/not_ready"; }
        serial=0
        [ ! -f "$s/compose-sequence" ] || serial="$(cat "$s/compose-sequence")"
        serial=$((serial + 1))
        printf '%s\n' "$serial" > "$s/compose-sequence"
        awk '$1 == "image:" {print $2; exit}' "$file" > "$s/running-image"
        if [[ " $* " == *" --no-deps "* ]]; then services="$last"
        elif awk '/^  relay:/ {found=1} END {exit !found}' "$file"; then services=relay
        else services="shazzzbot docker-proxy"; fi
        network="$(model config "$file" "$override" "${services%% *}" "$env_file" | python3 -c '
import json
import sys

network = json.load(sys.stdin).get("networks", {}).get("default", {})
if name := network.get("name"):
    print(name + "|" + network.get("labels", {}).get("org.shazzzbot.install", ""))
')" || exit 1
        if [ -n "$network" ]; then
          IFS='|' read -r name owner <<< "$network"
          if [ ! -s "$s/net" ] || [ "$(cat "$s/net")" != "$name" ]; then
            printf '%s\n' "$name" > "$s/net"
            printf '%s\n' "$owner" > "$s/net-owner"
          fi
        fi
        for n in $services; do
          id="$(id_named "$n")"
          if [[ " $* " == *" --no-recreate "* ]] && { [ -f "$s/run_$n" ] || [ -f "$s/stopped_$n" ]; }; then
            continue
          fi
          [ -z "$id" ] || rm -f "$s/ids/$id"
          id="$(printf '%s:%s' "$n" "$serial" | sha256sum | cut -c1-64)"
          printf '%s\n' "$n" > "$s/ids/$id"
          reference="$(model record-compose "$id" "$file" "$override" "$n" "$env_file")" || exit 1
          image_id "$reference" > "$s/image_$id"
          printf '%s\n' "$file" > "$s/compose_$n"
          rm -f "$s/run_$n" "$s/stopped_$n" "$s/state_$n"
          if [ -n "$override" ]; then
            sed -nE 's/.*"org[.]shazzzbot[.]txn": "([0-9a-f.-]+)".*/\1/p' "$override" > "$s/txn_$id"
          fi
          sed -nE 's/.*org[.]shazzzbot[.]rollback: "([0-9a-f.-]+)".*/\1/p' "$file" | head -1 > "$s/rollback_$id"
          if [[ " $* " == *" --no-start "* || " $* " == *" create "* ]]; then
            touch "$s/stopped_$n"; echo created > "$s/state_$n"
          else touch "$s/run_$n"; echo running > "$s/state"; fi
          [ "$n" != relay ] || relay_files
        done
        printf '%s\n' "${SHAZZZBOT_INSTALL_ID:-$SHAZZZBOT_APP_DIR}" > "$s/owner" ;;
      *" exec "*) [ ! -f "$s/not_ready" ]; exit ;;
    esac ;;
  run)
    if [[ "$*" == *"from shazzzbot.upgradegate import capability"* ]]; then echo data-generation-v1; exit 0; fi
    if [[ " $* " == *" --name shazzzbot "* && -f "$s/fail_up" ]]; then
      rm "$s/fail_up"; exit 1
    fi
    prev=""; owned=0; txn=""
    for a in "$@"; do
      if [ "$prev" = --name ]; then
        name="$a"; access "$@"
        touch "$s/run_$a"; printf '%s\n' "${SHAZZZBOT_INSTALL_ID:-$SHAZZZBOT_APP_DIR}" > "$s/owner"; owned=1
      fi
      [[ "$a" != org.shazzzbot.txn=* ]] || txn="${a#*=}"
      [[ "$a" != org.shazzzbot.install=* ]] || printf '%s\n' "${a#*=}" > "$s/owner"
      prev="$a"
    done
    if [ "$owned" = 1 ]; then
      id="$(register "$name")"
      [ -z "$txn" ] || printf '%s\n' "$txn" > "$s/txn_$id"
      model record-cli "$id" "$@" || exit 1
      image_id "$last" > "$s/image_$id"
    fi
    [ "$owned" = 0 ] || printf '%s\n' "$last" > "$s/running-image"
    [[ " $* " != *" SHAZZZBOT_ROLE=relay "* ]] || relay_files
    echo id ;;
  inspect)
    if [[ "$*" == *'"ports":{{json .HostConfig.PortBindings}}}'* ]]; then model launch "$last"; exit $?; fi
    if [[ "$*" == *'--format {{json .Mounts}} '* ]]; then model mounts "$last"; exit $?; fi
    if [[ "$*" == *'--format {{json .Config.Env}} '* ]]; then model env "$last"; exit $?; fi
    if [[ "$*" == *'{{json .Mounts}}'* && "$last" =~ ^[0-9a-f]{64}$ ]]; then
      shift 3
      model rows "$@"; exit $?
    fi
    if [[ "$*" == *'{{json .Mounts}}'* ]]; then
      python3 - "$s" "$SHAZZZBOT_APP_DIR" "$@" <<'PY'
import json
import sys
from pathlib import Path
root, app = map(Path, sys.argv[1:3])
owner = (root / "owner").read_text().strip() if (root / "owner").is_file() else ""
state = json.loads((app / ".setup-state").read_text()) if (app / ".setup-state").is_file() else {}
version = state.get("ref", "") if state.get("ref", "").startswith("v") else ""
image = ((root / "running-image").read_text().strip() if (root / "running-image").is_file()
         else "ghcr.io/mrchrisneal/shazzzbot:v1.2.3")
for cid in sys.argv[3:]:
    service = {"aaaaaaaaaaaa": "shazzzbot", "bbbbbbbbbbbb": "docker-proxy", "cccccccccccc": "relay"}.get(cid)
    if service is None:
        continue
    labels = {"org.shazzzbot.install": owner, "org.opencontainers.image.version": version}
    if service != "docker-proxy":
        labels["org.opencontainers.image.source"] = "https://github.com/mrchrisneal/shazzzbot"
    if (app / "compose.yaml").is_file() or (app / "compose.relay.yaml").is_file():
        labels.update({"com.docker.compose.project": "shazzzbot_relay" if service == "relay" else "shazzzbot",
                       "com.docker.compose.project.working_dir": str(app), "com.docker.compose.service": service})
    elif service == "docker-proxy":
        labels["com.docker.compose.service"] = service
    print(json.dumps({"id": cid, "name": "/" + service, "image": "haproxy:3" if service == "docker-proxy" else image,
                      "labels": labels, "mounts": [{"Source": str(app), "Destination": "/config"}], "running": True}))
PY
      exit 0
    fi
    if [[ "$*" == *'{{.Config.User}}|'* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1
      if [[ "$*" == *'/usr/local/etc/haproxy/haproxy.cfg'* ]]; then
        [ -f "$s/access_$n" ] || exit 1
        printf '%s|%s\n' "$(< "$s/access_$n")" "$(model proxy-config "$last")"
        exit 0
      fi
      cat "$s/access_$n" 2>/dev/null; exit 0
    fi
    if [[ "$*" == *'{{.Id}}|{{.Name}}|'* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1
      project=""; slot=""
      if [ -f "$s/compose_$n" ]; then
        slot="$n"; if [ "$n" = relay ]; then project=shazzzbot_relay; else project=shazzzbot; fi
      fi
      printf '%s|/%s|%s|%s|%s|%s|%s|%s|%s\n' \
        "$last" "$n" "$(container_image "$last")" "$(state_of "$n")" "$(cat "$s/owner")" "$project" "$slot" \
        "$(cat "$s/txn_$last" 2>/dev/null)" "$(cat "$s/rollback_$last" 2>/dev/null)"
      exit 0
    fi
    if [[ "$*" == *'{{.Id}}|{{.Image}}|'* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1
      if [ "$n" = relay ]; then project=shazzzbot_relay; else project=shazzzbot; fi
      owner_file="$s/owner"; [ ! -f "$s/owner_$n" ] || owner_file="$s/owner_$n"
      printf '%s|%s|%s|%s|%s|%s\n' \
        "$last" "$(container_image "$last")" "$(state_of "$n")" "$(cat "$owner_file")" "$project" "$n"
    elif [[ "$*" == *org.shazzzbot.install* ]]; then
      n="$last"; [ ! -f "$s/ids/$last" ] || n="$(cat "$s/ids/$last")"
      [[ "$*" != *"{{.Name}}"* ]] || printf '/%s ' "$n"
      if [ -f "$s/owner_$n" ]; then cat "$s/owner_$n"; else cat "$s/owner" 2>/dev/null; fi
    elif [[ "$*" == *"--format {{.State.Status}} "* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1; state_of "$n"
    elif [[ "$*" == *"{{.Name}} {{.State.Status}}"* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1; echo "/$n $(state_of "$n")"
    elif [[ "$*" == *"{{.Name}} {{.State.Running}}"* ]]; then
      n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1
      if [ -f "$s/run_$n" ]; then echo "/$n true"; else echo "/$n false"; fi
    elif [[ "$*" == *"{{.Name}}"* ]]; then n="$(cat "$s/ids/$last" 2>/dev/null)" || exit 1; echo "/$n"
    elif [[ "$*" == *"{{.Config.Image}}"* ]]; then cat "$s/running-image"
    elif [[ "$*" == *"{{.Image}}"* ]]; then
      id="$last"; [ -f "$s/ids/$id" ] || id="$(id_named "$last")"; container_image "$id"
    else n="$last"; [ ! -f "$s/ids/$last" ] || n="$(cat "$s/ids/$last")"; [ -f "$s/run_$n" ] && echo true; fi
    exit 0 ;;
  container)
    if [ "$2" = ls ]; then
      [[ "$*" == *"label=org.shazzzbot.install=$(cat "$s/owner" 2>/dev/null)"* ]] || exit 0
      for f in "$s"/run_*; do [ ! -e "$f" ] || printf '%s\n' "${f##*/run_}"; done
      exit 0
    fi
    [ -f "$s/run_$last" ] || [ -f "$s/stopped_$last" ]; exit ;;
  rm)
    n="$last"; [ ! -f "$s/ids/$last" ] || n="$(cat "$s/ids/$last")"
    id="$(id_named "$n")"
    if [ "$#" = 2 ] && { [ -f "$s/run_$n" ] || [ -z "$id" ]; }; then exit 1; fi
    rm -f "$s/run_$n" "$s/stopped_$n" "$s/state_$n"; [ -z "$id" ] || rm -f "$s/ids/$id" ;;
  logs) cat "$s/logs" ;;
  network)
    if [ "$2" = ls ]; then
      if [ -s "$s/net" ]; then cat "$s/net"; elif [ -f "$s/net" ]; then echo shazzzbot; fi
      exit 0
    fi
    if [ "$2" = rm ]; then rm -f "$s/net" "$s/net-owner"; exit 0; fi
    if [ "$2" = inspect ]; then
      [ -f "$s/net" ] || exit 1
      [ ! -s "$s/net" ] || [ "$(cat "$s/net")" = "$last" ] || exit 1
      if [[ "$*" == *--format* ]]; then
        if [ -f "$s/net-owner" ]; then cat "$s/net-owner"; else printf '%s\n' "$SHAZZZBOT_INSTALL_ID"; fi
      fi
    else touch "$s/net"; printf '%s\n' "$SHAZZZBOT_INSTALL_ID" > "$s/net-owner"; fi ;;
esac
if [ -f "$s/fail_after" ] && [[ "$*" == $(cat "$s/fail_after") ]]; then rm "$s/fail_after"; exit 1; fi
exit 0
"""

GIT_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_LOG"
if [ "$1" = --version ]; then
  if [ -f "$STUB_ROOT/git_fails" ]; then rm "$STUB_ROOT/git_fails"; exit 1; fi
  echo git version 2.45.0; exit 0
fi
if [ "$1" = clone ]; then
  target="${*: -1}"
  cp -a "$STUB_CLONE_SOURCE/." "$target/"
  exit 0
fi
while [ "$1" = -c ]; do shift 2; done
[ "$1" = -C ] || exit 1
dir="$2"; shift 2
case "$1" in
  status) [ "${GIT_OPTIONAL_LOCKS:-}" = 0 ] || touch "$dir/.git/index" ;;
  config) cat "$dir/.git/origin" ;;
  ls-files) cat "$dir/.git/tracked" ;;
  rev-parse) cat "$dir/.git/HEAD_SHA" ;;
  *) exit 1 ;;
esac
"""

def select_release(root, tag: str) -> None:
    (Path(root) / "bundle/VERSION").write_text(tag.removeprefix("v") + "\n")


CURL_STUB = r"""#!/bin/bash
printf 'curl %s\n' "${*: -1}" >> "$STUB_LOG"
case " $* " in
  *code.test*)
    u="${*: -1}"; tag="$(basename "$(dirname "$u")")"
    output=""; prev=""
    for arg in "$@"; do [ "$prev" != -o ] || output="$arg"; prev="$arg"; done
    case "$u" in
      */release.json) file="$STUB_ROOT/manifest-$tag.json" ;;
      */files.json) file="$STUB_ROOT/files-$tag.json" ;;
      */files.json.sig) file="$STUB_ROOT/files-$tag.json.sig" ;;
      */SHA256SUMS) file="$STUB_ROOT/sums-$tag" ;;
      */SHA256SUMS.sig) file="$STUB_ROOT/sums-$tag.sig" ;;
      *) file="$STUB_ROOT/src-$tag.tar.gz" ;;
    esac
    if [ -n "$output" ]; then cat "$file" > "$output"; else cat "$file"; fi
    [[ " $* " != *" -w "* ]] || printf 200 ;;
  *" -w "*) printf 200 ;;
esac
"""

def private_archive_mode(info):
    info.mode &= ~0o022
    return info

def source_tar(tmp_path, tag, skip=()):
    with tarfile.open(tmp_path / f"src-{tag}.tar.gz", "w:gz") as tar:
        for name in (n for n in SOURCE_FILES if n not in skip):
            tar.add(ROOT / name, arcname=f"shazzzbot-{tag[1:]}/{name}", filter=private_archive_mode)
    image = "ghcr.io/mrchrisneal/shazzzbot:" + tag + "@sha256:" + hashlib.sha256(tag.encode()).hexdigest()
    (tmp_path / f"manifest-{tag}.json").write_text(json.dumps({
        "format": 1, "version": tag, "revision": "a" * 40,
        "source_sha256": hashlib.sha256((tmp_path / f"src-{tag}.tar.gz").read_bytes()).hexdigest(),
        "helper_sha256": "c" * 64, "image": image, "platforms": {"unraid": "d" * 64}}))
    (tmp_path / "image-pin").write_text(image)
    key = tmp_path / "release-key"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       check=True, capture_output=True, timeout=10)
    (tmp_path / "release-signers").write_text("shazzzbot-release " + key.with_suffix(".pub").read_text())
    files = {"format": 1, "project": "shazzzbot", "version": tag, "revision": "a" * 40, "image": image,
             "files": [{"path": name, "sha256": digest, "bytes": 1} for name, digest in (
                 ("helper/helper-unraid.json", "d" * 64), ("helper/helper.pyz", "c" * 64),
                 ("helper/shazzzbot-helper-unraid.py", "e" * 64))]}
    path = tmp_path / f"files-{tag}.json"
    path.write_text(json.dumps(files))
    hashes = {"source.tar.gz": hashlib.sha256((tmp_path / f"src-{tag}.tar.gz").read_bytes()).hexdigest(),
              "release.json": hashlib.sha256((tmp_path / f"manifest-{tag}.json").read_bytes()).hexdigest(),
              "files.json": hashlib.sha256(path.read_bytes()).hexdigest(), "helper.pyz": "c" * 64,
              "helper-unraid.json": "d" * 64, "shazzzbot-helper-unraid.py": "e" * 64}
    sums = tmp_path / f"sums-{tag}"
    sums.write_text("".join(f"{digest}  {name}\n" for name, digest in hashes.items()))
    for data in (path, sums):
        Path(str(data) + ".sig").unlink(missing_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "shazzzbot-release", str(data)],
                       check=True, capture_output=True, timeout=10)

def stub_environment(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("git", GIT_STUB), ("curl", CURL_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "logs").write_text("2026-11-18 11:07:53,909 INFO shazzzbot.connection: Discord connected\n")
    (tmp_path / "unraid-version").write_text('version="7.0.0"\n')
    (tmp_path / "machine-id").write_text("1" * 32)
    (tmp_path / "plugins").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(tmp_path / "docker.sock"))
    sock.close()
    (tmp_path / "docker.sock").chmod(0o660)
    values = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "calls.log"),
        "STUB_ROOT": str(tmp_path),
        "STUB_DOCKER_MODEL": str(ROOT / "tests/setup_shkit_docker.py"),
        "STUB_CLONE_SOURCE": str(tmp_path / "remote-repo"),
        "SHAZZZBOT_APP_DIR": str(tmp_path / "app"),
        "SHAZZZBOT_HELPER_DIR": str(tmp_path / "plugins" / "shazzzbot-helper"),
        "SHAZZZBOT_BACKUP_DIR": str(tmp_path / "backups"),
        "SHAZZZBOT_LOCK_FILE": str(tmp_path / "setup.lock"),
        "SHAZZZBOT_UNRAID_MARKER": str(tmp_path / "unraid-version"),
        "SHAZZZBOT_MACHINE_ID": str(tmp_path / "machine-id"),
        "SHAZZZBOT_DOCKER_SOCK": str(tmp_path / "docker.sock"),
        "SHAZZZBOT_SOURCE_URL": "https://code.test/tags",
        "SHAZZZBOT_MIN_FREE_MB": "1",
        "SHAZZZBOT_REQUIRE_ROOT": "0",
        "SHAZZZBOT_HEALTH_TIMEOUT": "0",
        "SHAZZZBOT_HEALTH_POLL": "1",
        "SHAZZZBOT_WIZARD_PYTHON": sys.executable,
        "SHAZZZBOT_WIZARD_APP": str(ROOT),
        "SHAZZZBOT_DISCORD_TOKEN": TOKEN,
        "SHAZZZBOT_APP_ID": APP_ID,
        "SHAZZZBOT_GUILD_ID": GUILD,
        "SHAZZZBOT_STATUS_CHANNEL_ID": STATUS,
        "SHAZZZBOT_AUDIT_CHANNEL_ID": AUDIT,
        "SHAZZZBOT_COMMANDS_CHANNEL_ID": COMMANDS,
    }
    return values


@pytest.fixture
def env(tmp_path):
    values = stub_environment(tmp_path)
    bundle = tmp_path / "bundle"
    (bundle / "tools").mkdir(parents=True)
    for file in ("setup.sh", *(str(path.relative_to(ROOT)) for path in sorted((ROOT / "tools").glob("setup_*"))),
                 "shazzzbot-helper-unraid.py", "tools/build_helper.py", "tools/release_check.py", "VERSION",
                 "tools/__init__.py", "tools/manifest.py", "release-signers"):
        shutil.copy(ROOT / file, bundle / file)
        (bundle / file).chmod(0o644)
    (bundle / "shazzzbot").mkdir()
    shutil.copy(ROOT / "shazzzbot/__init__.py", bundle / "shazzzbot/__init__.py")
    shutil.copy(ROOT / "shazzzbot/schema.py", bundle / "shazzzbot/schema.py")
    shutil.copy(ROOT / "shazzzbot/migrate.py", bundle / "shazzzbot/migrate.py")
    shutil.copytree(ROOT / "shazzzbot/helper", bundle / "shazzzbot/helper")
    for path in (bundle / "shazzzbot").rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    select_release(tmp_path, "v1.2.3")
    source_tar(tmp_path, "v1.2.3")
    shutil.copy(tmp_path / "release-signers", bundle / "release-signers")
    checkout(values)
    yield values


def checkout(env):
    app = Path(env["STUB_CLONE_SOURCE"])
    if (app / ".git").exists():
        return app
    for name in SOURCE_FILES:
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, app / name)
        (app / name).chmod(0o644)
    (app / ".git").mkdir()
    (app / ".git" / "origin").write_text("https://github.com/mrchrisneal/shazzzbot.git")
    (app / ".git" / "HEAD_SHA").write_text("a" * 40 + "\n")
    (app / ".git" / "HEAD").write_text("a" * 40 + "\n")
    (app / ".git" / "config").write_text('[remote "origin"]\nurl = https://github.com/mrchrisneal/shazzzbot.git\n')
    (app / ".git" / "tracked").write_bytes("\0".join(SOURCE_FILES).encode() + b"\0")
    return app

def run(env, *args, stdin="", timeout=180):
    script = Path(env["STUB_ROOT"]) / "bundle" / "setup.sh"
    result = subprocess.run(["bash", str(script), *args], env=env, input=stdin, capture_output=True,
                            text=True, timeout=timeout, check=False)
    assert TOKEN not in result.stdout + result.stderr
    assert TOKEN not in calls(env)
    return result

def calls(env):
    log = Path(env["STUB_LOG"])
    return log.read_text() if log.exists() else ""

def app_file(env, name):
    return (runtime_app(env) / name).read_text()

def runtime_app(env):
    return Path(env["SHAZZZBOT_APP_DIR"])


@pytest.fixture
def installed_docker_run(env, monkeypatch):
    return seed_app(env, monkeypatch)


def seed_app(env, monkeypatch, method="docker-run", role="bot", ref="v1.2.3"):
    from tools.setup_files import write_safe
    from tools.setup_layout import context, render_compose, state_data
    from tools.setup_manage import identity

    app, root = runtime_app(env), Path(env["STUB_ROOT"])
    sock = Path(env["SHAZZZBOT_DOCKER_SOCK"])
    gid, owner = sock.stat().st_gid, "a" * 32
    reference = f"ghcr.io/mrchrisneal/shazzzbot:{ref}"
    app.mkdir(mode=0o700)
    (app / "data").mkdir(mode=0o700)
    if role == "bot":
        if method != "bot-only":
            (app / "docker-proxy").mkdir(mode=0o700)
            proxy = app / "docker-proxy/haproxy.cfg"
            shutil.copyfile(ROOT / "docker-proxy/haproxy.cfg", proxy)
            proxy.chmod(0o644)
        write_safe(app / ".env", f"DISCORD_TOKEN={TOKEN}\nDOCKER_GID={gid}\n"
                                "HELPER_SOCKET_DIR=/tmp/shazzzbot-helper/socket\n".encode())
        write_safe(app / "config.toml", f"config_format = 2\nguild_id = {GUILD}\n"
                                       f"outputs = [{{channel = {STATUS}}}]\n".encode())
    else:
        env["SHAZZZBOT_REQUIRE_ROOT"] = "1"
        write_safe(app / ".env", b"RELAY_ALLOW=example.com\n")
        os.chown(app / "data", 10001, -1)
        for file in seed_relay_files(env).iterdir():
            path = app / "data" / file.name
            path.write_bytes(file.read_bytes())
            path.chmod(0o600)
            os.chown(path, 10001, -1)
    write_safe(app / ".setup-state", state_data(method, role, ref))
    compose = None
    with monkeypatch.context() as patch:
        patch.setenv("SHAZZZBOT_MACHINE_ID", env["SHAZZZBOT_MACHINE_ID"])
        patch.setenv("SHAZZZBOT_INSTALL_ID", owner)
        patch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
        if method.startswith("compose-"):
            name = "compose.yaml" if role == "bot" else "compose.relay.yaml"
            compose = app / (name if method == "compose-build" else "compose.yaml")
            template = (ROOT / name).read_text()
            if method == "compose-image":
                template = template.replace("    build: .\n", "").replace("shazzzbot:dev", reference)
            write_safe(compose, render_compose(template, context(), app).encode())
        write_safe(app / ".setup-identity", identity(app, role, method, ref))

    (root / "image").touch()
    (root / "net").touch()
    (root / "net-owner").write_text(f"{owner}\n")
    (root / "owner").write_text(f"{owner}\n")
    (root / "running-image").write_text(reference + "\n")
    (root / "access_shazzzbot-proxy").write_text(f"99:99|{sock};|{gid} \n")
    (root / "ids").mkdir()
    before = {}
    primary = ("relay" if compose else "shazzzbot-relay") if role == "relay" else "shazzzbot"
    if role == "bot" and method != "bot-only":
        names = (primary, "docker-proxy" if compose else "shazzzbot-proxy")
    else:
        names = (primary,)
    for name in names:
        ident = hashlib.sha256(name.encode()).hexdigest()
        (root / "ids" / ident).write_text(f"{name}\n")
        (root / f"run_{name}").touch()
        if compose:
            (root / f"compose_{name}").write_text(str(compose))
        before[name] = ident
    return root, before


def runtime_metadata(env):
    app = runtime_app(env)
    saved = app / ".setup-identity"
    if not saved.exists():
        saved = Path(env["SHAZZZBOT_BACKUP_DIR"]) / "install-identity.json"
    identifier = json.loads(saved.read_bytes())["install_id"]
    repository = "shazzzbot-" + hashlib.sha256(identifier.encode()).hexdigest()[:16]
    return {"dev_image": repository + ":dev", "prev_image": repository + ":prev"}

def backups(env):
    root = Path(env["SHAZZZBOT_BACKUP_DIR"])
    return sorted(path for path in root.iterdir() if path.is_dir()) if root.exists() else []

def bot(env, method, *extra, stdin=BOT_ANSWERS):
    return run(env, "--role", "bot", "--method", method, "--no-helper", *extra, stdin=stdin)

def seed_relay_files(env):
    root = Path(env["STUB_ROOT"]) / "relay-data"
    root.mkdir(mode=0o700)
    (root / "api.key").write_text("k" * 32)
    (root / "api.key").chmod(0o600)
    body = base64.b64encode(b"relay certificate fixture").decode()
    (root / "cert.pem").write_text(f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n")
    (root / "key.pem").write_text("relay key fixture\n")
    return root

def relay_lines(env):
    script = Path(env["STUB_ROOT"]) / "relay-lines.sh"
    script.write_text('''set -euo pipefail
source "$SETUP_HOME/tools/setup_deploy.sh"
bounded() { "$@"; }
die() { printf '%s\\n' "$*" >&2; exit 1; }
logs_since() { printf '%s\\n' 'logs must not be read' >&2; exit 99; }
print_relay_lines
''')
    return subprocess.run(["bash", str(script)],
                          env={**env, "SETUP_HOME": str(ROOT), "APP_DIR": str(runtime_app(env)), "RELAY_PORT": "8443"},
                          capture_output=True, text=True, timeout=10, check=False)

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "flock", "df", "mktemp", "find", "sort", "tar")),
    reason="setup.sh needs bash, flock, df, mktemp, find, sort, and tar")
