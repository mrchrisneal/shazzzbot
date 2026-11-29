#!/usr/bin/env bash
# Download a Shazzzbot release, check its signature and hash, then run its setup.sh.
set -euo pipefail

REPO=https://github.com/mrchrisneal/shazzzbot/releases
SIGNER='shazzzbot-release namespaces="shazzzbot-release" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINtnJBEK2NXn3aYsCjRCx0k9/srt1hru+v3hbQKLJUE8'
NUM='(0|[1-9][0-9]{0,8})'

usage() {
  cat <<'EOF'
Usage: bash shazzzbot.sh COMMAND [--version vX.Y.Z] [setup options]

Commands:
  install    Install Shazzzbot, or change an install. Add --helper-only for the host helper alone.
  upgrade    Upgrade to the release. Keeps your settings and data.
  verify     Check the installed files against the signed release manifest. Changes no installed file.
  uninstall  Remove the install. Data stays unless you add --remove-data.
  recover    Finish an interrupted setup from its verified backup.
  help       Show this help.

Main options:
  --role bot|relay   Node type (asked when missing).
  --method NAME      compose-image, compose-build, docker-run, or bot-only (asked when missing).
  --dir DIR          Absolute bot or relay install directory.
  --helper           Also install or update the optional host helper.
  --no-helper        Do not install or update the host helper.
  -n, --dry-run      Show the setup plan without applying it.
  -y, --yes          Never prompt. Fail if input is missing.
  --version vX.Y.Z   Installer release, v1.1.0 or later (default: latest). For recovery, use the
                     installer release that printed the recovery command.

All setup options: bash shazzzbot.sh install --help
EOF
}

die() {
  printf 'shazzzbot.sh: %s\n' "$*" >&2
  exit 2
}

fetch() {
  curl -q -fsSL --proto '=https' --proto-redir '=https' --max-redirs 3 "$@"
}

main() {
  umask 077
  local cmd="${1:-}" version="" bundle=0 tool missing="" url tag sum work
  local -a mode=() args=()
  [ "$#" -eq 0 ] || shift
  case "$cmd" in
    install) ;;
    upgrade) mode=(--upgrade) ;;
    verify) mode=(--verify) ;;
    uninstall) mode=(--uninstall) ;;
    recover) mode=(--recover) ;;
    help|-h|--help) usage; exit 0 ;;
    "") usage >&2; exit 2 ;;
    *) usage >&2; die "unknown command: $cmd" ;;
  esac
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --upgrade|--verify|--uninstall|--recover|--source-sha256)
        die "$1 is set by the command; use: bash shazzzbot.sh COMMAND [options]" ;;
      --version)
        [ "$#" -ge 2 ] || die "--version needs a value"
        [ -n "$2" ] || die "--version needs a value"
        version="$2"
        shift 2 ;;
      --role|--method|--dir|--branch|--keep|--app-id|--guild-id|--status-channel|--audit-channel|\
--commands-channel|--timezone|--relay-allow|--ship-pack|--ship-revision|--config-source|--action|--helper-bundle)
        [ "$#" -ge 2 ] || die "$1 needs a value"
        if [ "$1" = --helper-bundle ]; then [ -n "$2" ] || die "--helper-bundle needs a value"; bundle=1; fi
        args+=("$1" "$2")
        shift 2 ;;
      *)
        args+=("$1")
        shift ;;
    esac
  done
  [[ -z "$version" || "$version" =~ ^v$NUM\.$NUM\.$NUM$ ]] || die "--version must be vX.Y.Z"
  for tool in bash curl tar gzip ssh-keygen sha256sum grep cut mktemp mkdir; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
  done
  [ -z "$missing" ] || die "install these tools first:$missing"

  tag="$version"
  if [ -z "$tag" ]; then
    url=$(fetch --max-time 30 -o /dev/null -w '%{url_effective}' "$REPO/latest") \
      || die "cannot find the latest release on GitHub"
    [[ "$url" =~ ^https://github\.com/mrchrisneal/shazzzbot/releases/tag/(v$NUM\.$NUM\.$NUM)$ ]] \
      || die "unexpected latest release address: $url"
    tag="${BASH_REMATCH[1]}"
  fi
  ! [[ "$tag" =~ ^v(0\.|1\.0\.) ]] || die "release $tag is older than v1.1.0; use --version v1.1.0 or later"
  work=$(mktemp -d) || die "cannot create a private setup directory"
  cd -- "$work" || die "cannot enter the setup directory"
  fetch --max-time 600 --max-filesize 67108864 --fail-early --remote-name-all \
    "$REPO/download/$tag/source.tar.gz" "$REPO/download/$tag/SHA256SUMS" "$REPO/download/$tag/SHA256SUMS.sig" \
    || die "download of release $tag failed"
  printf '%s\n' "$SIGNER" > signers
  ssh-keygen -Y verify -f signers -I shazzzbot-release -n shazzzbot-release -s SHA256SUMS.sig \
    < SHA256SUMS >/dev/null 2>&1 || die "release $tag: signature check failed"
  [ "$(grep -c 'source\.tar\.gz' SHA256SUMS)" = 1 ] || die "release $tag: SHA256SUMS must list source.tar.gz once"
  grep -E '^[0-9a-f]{64}  source\.tar\.gz$' SHA256SUMS > source.sum || die "release $tag: bad source.tar.gz row"
  sha256sum -c --status source.sum || die "release $tag: source.tar.gz hash check failed"
  mkdir src
  tar -xzf source.tar.gz -C src --strip-components=1
  printf 'Release %s verified. Files are in %s\n' "$tag" "$PWD"
  sum=$(cut -c1-64 source.sum)
  if { [ "$cmd" = install ] || [ "$cmd" = upgrade ]; } && [ "$bundle" = 0 ]; then
    mode+=(--source-sha256 "$sum")
  fi
  if [ -n "$version" ] && { [ "$cmd" = install ] || [ "$cmd" = upgrade ]; }; then args+=(--version "$version"); fi
  exec bash "$PWD/src/setup.sh" "${mode[@]}" "${args[@]}"
}

main "$@"
