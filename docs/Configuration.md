# Configuration

`shazzzbot/schema.py` defines these settings.
Config checks and editor metadata use this schema at startup.
The example and this reference exist before startup, so the build creates them.

Set secrets in environment variables. Do not put tokens in TOML.
Replace the required Discord ids in `config.example.toml` before startup.
Patterns must match the whole value.

## config

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `config_format` | integer | `2` | - | Configuration format. Required. Minimum: 2. Maximum: 2. |
| `guild_id` | integer | Required | - | Discord server id. Minimum: 1. |
| `audit_channel_id` | integer | Unset | - | Audit channel id. Zero disables the channel. Minimum: 0. |
| `commands_channel_id` | integer | Unset | - | Only channel for slash commands. Unset or zero uses the output channels. Minimum: 0. |
| `cleanup_hours` | integer | `0` | hours | Delete messages older than this many hours from board and commands channels. This includes messages from other users. Zero (the default) disables cleanup. Minimum: 0. Maximum: 336. |
| `blowup_user_id` | integer | `0` | - | User to ping with /blowup. Zero disables it. Minimum: 0. |
| `interval` | integer | `10` | seconds | Seconds between host samples. Minimum: 5. |
| `edit_every` | integer | `60` | seconds | Default time between edits of a message without images. Minimum: 5. |
| `image_every` | integer | `60` | seconds | Default time between image uploads. A message with images changes only when they upload. The learned budget can delay uploads. Minimum: 60. |
| `state_file` | string | `"/data/state.json"` | - | State file in the bot data volume. |
| `log_level` | string | `"info"` | - | Log level. Changes need a restart. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `debug_hours` | integer | `24` | hours | Hours that debug logging stays on after a start, then info. Zero keeps it on. Minimum: 0. Maximum: 168. |
| `vms` | table | `{}` | - | VM display filters. The allowlist does not authorize actions. See [vms](#vms). |
| `events` | table | `{}` | - | Optional notification history. See [events](#events). |
| `collectors` | table | `{}` | - | Collector switches and log levels. Changes need a restart. See [collectors](#collectors). |
| `burst_commands` | integer | `10` | - | Commands from one account inside burst_seconds that post a flag to the audit channel. Zero turns the check off. Changes need a restart. Minimum: 0. Maximum: 100. |
| `burst_seconds` | integer | `60` | seconds | Window for burst_commands. Minimum: 1. Maximum: 3600. |
| `timezone` | string | `"UTC"` | - | IANA time zone for displayed times. |
| `green_ok` | boolean | `false` | - | Use a green dot for healthy rows. |
| `order` | list | `["system", "history", "disks", "services", "docker", "apps", "vms", "tasks", "forges", "events"]` | - | Section order. Unlisted sections follow. No duplicates. Each item: choices: `"system"`, `"history"`, `"disks"`, `"services"`, `"docker"`, `"apps"`, `"vms"`, `"tasks"`, `"forges"`, `"events"`. |
| `history` | table | `{}` | - | Chart history. See [history](#history). |
| `system` | table | `{}` | - | System card text. See [system](#system). |
| `host` | table | `{}` | - | Read-only host access. See [host](#host). |
| `unraid_api` | table | `{}` | - | Reserved for API mode, which is not available in this release. See [unraid_api](#unraid_api). |
| `jellyfin` | table | `{}` | - | Jellyfin now-playing. Requires JELLYFIN_KEY. See [jellyfin](#jellyfin). |
| `speedtest` | table | `{}` | - | Speedtest Tracker latest result. Requires SPEEDTEST_KEY. See [speedtest](#speedtest). |
| `ups` | table | `{}` | - | Read-only NUT UPS. See [ups](#ups). |
| `netdata` | table | `{}` | - | Netdata alarms. See [netdata](#netdata). |
| `tasks` | table | `{}` | - | Scheduled and running tasks. Running-task colors do not add alerts. Manual integrity checks can join the current run's progress count. See [tasks](#tasks). |
| `services` | table | `{}` | - | Container and external service checks. See [services](#services). |
| `restarts` | table | `{}` | - | Container restarts by /docker. See [restarts](#restarts). |
| `forges` | list | `[]` | - | Code forges to monitor. Maximum length: 3. Each item: see [forges](#forges). |
| `helper` | table | Unset | - | Signed host-helper connection. The key goes in .env, under the name that key_env sets. See [helper](#helper). |
| `render` | table | `{}` | - | Render mode per section. Unset sections use image mode. See [render](#render). |
| `thresholds` | table | `{resource = [80, 90], load = [0.7, 1.0], iowait = [13, 24], temp = [80, 95], disk_full = [90, 95], hdd_temp = [45, 55], ssd_temp = [60, 70], nvme_temp = [70, 80], disk_busy = 95}` | - | Warning and critical levels. One number sets warning only. See [thresholds](#thresholds). |
| `perms` | table | `{}` | - | Command permissions. Unlisted users and roles have no tier. See [perms](#perms). |
| `node_updates` | table | `{}` | - | Trusted terminal commands printed by /update. The bot never runs them. See [node_updates](#node_updates). |
| `preview` | table | Unset | - | Authenticated config preview. Omit it to disable the page. See [preview](#preview). |
| `outputs` | list | Required | - | One block per output channel. Channel ids must be different. Minimum length: 1. Each item: see [outputs](#outputs). |

## outputs

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `channel` | integer | Required | - | Discord channel id. Minimum: 1. |
| `render` | table | `{}` | - | Per-section overrides of the top-level [render]. See [render](#render). |
| `sections` | list | Unset | - | Sections to show, in the top-level order. Omit to show all. Minimum length: 1. No duplicates. Each item: choices: `"system"`, `"history"`, `"disks"`, `"services"`, `"docker"`, `"apps"`, `"vms"`, `"tasks"`, `"forges"`, `"events"`. |
| `image_every` | integer | Unset | seconds | Image period. Omit to inherit the global value. Minimum: 60. |
| `edit_every` | integer | Unset | seconds | Edit period. Omit to inherit the global value. Minimum: 5. |

## preview

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `enabled` | boolean | `false` | - | Enable the authenticated preview page. |
| `bind` | string | `"0.0.0.0"` | - | Container listen IP. compose.yaml publishes no port; add one on a single host address. Pattern: `[0-9A-Fa-f:.]{2,45}`. |
| `port` | integer | `8780` | - | Preview listen port. Minimum: 1024. Maximum: 65535. |
| `user` | string | `""` | - | Login name. Omit both credentials to generate a login. Pattern: `[A-Za-z0-9_.-]{0,64}`. |
| `password_hash` | string | Not shown | - | Password hash from python -m shazzzbot.preview hash. |

## vms

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `allow` | list | `[]` | - | Exact VM names to show and suggest. Empty shows all names. No duplicates. Each item: minimum length: 1. Maximum length: 128. |
| `states` | list | `["running", "paused", "stopped"]` | - | States to show. Stopped includes other libvirt states. No duplicates. Each item: choices: `"running"`, `"paused"`, `"stopped"`. |

## events

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `enabled` | boolean | `false` | - | Show the Events section. |
| `shown` | integer | `10` | - | Entries kept and shown. Minimum: 1. Maximum: 20. |
| `notifications` | string | `"/host/notifications"` | - | Read-only Unraid notifications directory. Empty skips Unraid notifications. |

## collectors

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `disabled` | list | `[]` | - | Collectors that never run. /botstats lists them as disabled. No duplicates. Each item: choices: `"docker"`, `"ups"`, `"netdata"`, `"jellyfin"`, `"forges"`, `"services"`, `"release"`, `"speedtest"`. |
| `log_levels` | table | `{}` | - | Log level per collector. Debug expires after debug_hours. See [collector_levels](#collector_levels). |

## collector_levels

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `docker` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `ups` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `netdata` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `jellyfin` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `forges` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `services` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `release` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |
| `speedtest` | string | `"info"` | - | Collector log level. Choices: `"debug"`, `"info"`, `"warning"`, `"error"`. |

## history

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `days` | integer | `7` | days | History retained in the data volume. Minimum: 1. Maximum: 7. |

## system

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `title` | string | `"Unraid System Info"` | - | System card title. |
| `subtitle` | string | `""` | - | System card subtitle. |

## host

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `source` | string | `"files"` | - | Host data source. Changes need a restart. Choices: `"files"`. |
| `root` | string | `"/host"` | - | Read-only host mount. |
| `emhttp` | string | `"/host/emhttp"` | - | Read-only emhttp data directory. |
| `docker_proxy` | string | Unset | - | Docker socket proxy URL. Omit it to disable Docker checks. |

## unraid_api

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `url` | string | `""` | - | Reserved for API mode, which is not available in this release. |
| `tls_name` | string | `""` | - | Reserved for API mode, which is not available in this release. |
| `tls_sha256` | string | `""` | - | Reserved for API mode, which is not available in this release. |

## jellyfin

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `url` | string | `""` | - | Jellyfin base URL. Requires JELLYFIN_KEY. |
| `allow_http` | boolean | `false` | - | Allow the Jellyfin key to be sent over unencrypted HTTP. |

## speedtest

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `url` | string | `""` | - | Speedtest Tracker base URL. Empty disables the row. Pattern: `(https?://[^\s/@]+(/[^\s@]*)?)?`. |
| `allow_http` | boolean | `false` | - | Allow Speedtest Tracker keys to be sent over unencrypted HTTP. |
| `stale_hours` | integer | `12` | hours | Hours without a new result before the row warns. Minimum: 1. Maximum: 168. |

## ups

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `target` | string | `""` | - | Read-only NUT target as name@host[:port]. The default port is 3493. |

## netdata

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `url` | string | `""` | - | Netdata base URL. Empty disables Netdata. |
| `ignore` | list | `[]` | - | Netdata chart and alarm globs to hide. |

## services

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `columns` | list | `["Local", "VPN", "Public"]` | - | Labels for Local, VPN and Public checks. Minimum length: 3. Maximum length: 3. Each item: minimum length: 1. |
| `ignore` | list | `[]` | - | Service names or globs to skip entirely. |
| `public_host` | string | `""` | - | Public name or IP to probe through configured relays. |
| `checks` | list | `[]` | - | One block per service check. Each item: see [service_check](#service_check). |

## restarts

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `allow` | list | `[]` | - | Container-name globs /docker restart may touch. Empty disables restarts. |
| `groups` | table | `{}` | - | Group names mapped to container-name globs. See [restart_groups](#restart_groups). |

## service_check

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `name` | string | Required | - | Display name. Minimum length: 1. |
| `container` | string | `""` | - | Docker container name. Omit it for an external check. |
| `url` | string | `""` | - | Local HTTP or HTTPS probe URL. |
| `expect` | string | `""` | - | Text that an HTTP response must contain. |
| `public_url` | string | `""` | - | Public HTTP or HTTPS URL, checked through a relay when configured. |
| `vpn_url` | string | `""` | - | VPN HTTP or HTTPS probe URL. |
| `tls_name` | string | `""` | - | TLS certificate name for local and VPN HTTPS probes. This keeps CA verification. |
| `tls_sha256` | string | `""` | - | Leaf certificate SHA-256 in hex for local and VPN HTTPS probes. This replaces CA verification. Pattern: `(?:[0-9a-fA-F]{64})?`. |
| `tcp` | string | `""` | - | Local TCP target as host:port or [IPv6]:port. |
| `vpn_tcp` | string | `""` | - | VPN TCP target. |
| `public_tcp` | string | `""` | - | Public TCP target, checked through a relay when configured. |
| `every` | integer | Unset | seconds | Check period. External checks need at least 60 seconds. Omit for the global cycle. Minimum: 1. |
| `token_env` | string | `""` | - | Environment variable, named CHECK_..., with a Bearer key for local and VPN URL probes. Keyed probes need a private, loopback or Tailscale IP and a 2xx reply. Pattern: `(?:CHECK_[A-Z0-9_]{1,64})?`. |
| `allow_http` | boolean | `false` | - | Allow the check's key to be sent over unencrypted HTTP. |

## forges

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `type` | string | Required | - | Forge provider. Choices: `"forgejo"`, `"github"`. |
| `url` | string | forgejo: `""`, github: `"https://api.github.com"` | - | Forge API base URL. Forgejo needs its server URL without /api/v1. |
| `allow_http` | boolean | `false` | - | Allow the forge token to be sent over unencrypted HTTP. |
| `token_env` | string | Required | - | Name of an environment variable. Pattern: `[A-Za-z_][A-Za-z0-9_]{0,127}`. |
| `repos` | list | Required | - | Tracked owner/name repositories. Minimum length: 1. Maximum length: 10. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `show` | list | forgejo: `["ci", "runs", "jobs", "vitals", "pushes", "issues"]`, github: `["ci", "runs", "pushes", "issues"]` | - | Features to show. The default includes every feature the provider supports. Minimum length: 1. No duplicates. Each item: choices: `"ci"`, `"runs"`, `"jobs"`, `"vitals"`, `"pushes"`, `"issues"`. |
| `name` | string | forgejo: `"Forgejo"`, github: `"GitHub"` | - | Display name. Do not include a private address. Maximum length: 64. Printable text. Must include a non-space character. |
| `system_row` | boolean | `false` | - | Add a short System row. At most one forge may enable it. |
| `latest` | integer | `5` | - | Maximum displayed runs, jobs and combined pushes. Minimum: 1. Maximum: 5. |
| `pinned` | list | `[]` | - | Tracked repos shown first. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `pushes` | string | `"per_repo"` | - | Pushes layout: per_repo shows a table per repo; combined shows the newest pushes across all repos in one table. Text output always uses combined. Choices: `"per_repo"`, `"combined"`. |
| `filter` | table | `{}` | - | Enabled activity kinds mapped to tracked repos to monitor. See [forge_filter](#forge_filter). |

## helper

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `socket` | string | Required | - | Unix socket path inside the bot container. |
| `key_env` | string | Required | - | Name of an environment variable. Pattern: `[A-Za-z_][A-Za-z0-9_]{0,127}`. |

## tasks

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `shown` | integer | `20` | - | Number of upcoming tasks to show. Minimum: 1. |
| `ignore` | list | `[]` | - | Task names or globs to hide. |
| `long_running_minutes` | duration | `60` | minutes | Emphasize long tasks. Zero or false disables the time trigger. Finite non-negative number or false. |
| `heavy_kinds` | list | `["parity", "file_integrity", "appdata_backup_plugin", "appdata_backup_script"]` | - | Task kinds to emphasize. An empty list disables this trigger. No duplicates. Each item: choices: `"parity"`, `"file_integrity"`, `"appdata_backup_plugin"`, `"appdata_backup_script"`. |
| `rename` | table | `{}` | - | Task names mapped to display names. See [text_map](#text_map). |

## thresholds

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `resource` | threshold | `[80, 90]` | percent | CPU and RAM use. One warning number or [warning, critical]. |
| `load` | threshold | `[0.7, 1.0]` | per core | Load average per CPU core. One warning number or [warning, critical]. |
| `iowait` | threshold | `[13, 24]` | percent | CPU time waiting for disk I/O. One warning number or [warning, critical]. |
| `temp` | threshold | `[80, 95]` | C | CPU temperature. One warning number or [warning, critical]. |
| `disk_full` | threshold | `[90, 95]` | percent | Disk space used. One warning number or [warning, critical]. |
| `hdd_temp` | threshold | `[45, 55]` | C | Hard disk temperature. One warning number or [warning, critical]. |
| `ssd_temp` | threshold | `[60, 70]` | C | SATA SSD temperature. One warning number or [warning, critical]. |
| `nvme_temp` | threshold | `[70, 80]` | C | NVMe drive temperature. One warning number or [warning, critical]. |
| `disk_busy` | threshold | `95` | percent | Time a disk is busy. One number sets warning only. One warning number or [warning, critical]. |

## permission

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `roles` | list | `[]` | - | Allowed Discord role ids. Each item: minimum: 1. |
| `users` | list | `[]` | - | Allowed Discord user ids. Each item: minimum: 1. |

## node_update

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `hostname` | string | Required | - | Node hostname or IP. Pattern: `[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}`. |
| `run_on` | string | Unset | - | Host where the command is pasted. Omit to use hostname. Pattern: `[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}`. |
| `command` | string | Required | - | One trusted ASCII command line. The bot only prints it. Minimum length: 1. Maximum length: 1000. Must include a non-space character. |

## render

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `system` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `history` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `disks` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `services` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `docker` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `apps` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `vms` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `tasks` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `forges` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |
| `events` | string | `"image"` | - | text, embed, or image. Choices: `"text"`, `"embed"`, `"image"`. |

## perms

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `view` | table | `{}` | - | Allowed users and roles. See [permission](#permission). |
| `operate` | table | `{}` | - | Allowed users and roles. See [permission](#permission). |
| `admin` | table | `{}` | - | Root admins. Only these may grant admin from Discord. See [permission](#permission). |

## perm_group

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `tier` | string | Required | - | Optional group tier. Choices: `"view"`, `"operate"`, `"admin"`. |
| `users` | list | Required | - | Group users. Maximum length: 25. No duplicates. Each item: minimum: 1. |
| `roles` | list | Required | - | Group roles. Maximum length: 25. No duplicates. Each item: minimum: 1. |
| `grants` | list | Required | - | Exact command grants. Maximum length: 50. Each item: see [perm_grant](#perm_grant). |

## perm_grant

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `command` | string | Required | - | Qualified command name. Pattern: `[a-z0-9][a-z0-9_-]{0,31}(?: [a-z0-9][a-z0-9_-]{0,31}){0,2}`. |
| `option` | string | Unset | - | Exact option name. Pattern: `[a-z0-9][a-z0-9_-]{0,31}`. |
| `value` | string | Unset | - | Exact option value. Maximum length: 128. |

## forge_filter

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `ci` | list | `[]` | - | Repos to monitor. Minimum length: 1. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `runs` | list | `[]` | - | Repos to monitor. Minimum length: 1. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `jobs` | list | `[]` | - | Repos to monitor. Minimum length: 1. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `pushes` | list | `[]` | - | Repos to monitor. Minimum length: 1. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |
| `issues` | list | `[]` | - | Repos to monitor. Minimum length: 1. Each item: pattern: `[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}`. |

## Environment variables

| Key | Type | Default | Unit | Description |
|---|---|---|---|---|
| `DISCORD_TOKEN` | string | Not shown | - | Discord bot token. Never put it in TOML. Required. |
| `UNRAID_API_KEY` | string | Not shown | - | Reserved for API mode, which is not available in this release. |
| `JELLYFIN_KEY` | string | Not shown | - | Jellyfin API key. |
| `SPEEDTEST_KEY` | string | Not shown | - | Speedtest Tracker API token (results:read; add speedtests:run for /speedtest run). |
| `SPEEDTEST_RUN_KEY` | string | Not shown | - | Optional second token with only speedtests:run. /speedtest run uses it instead of SPEEDTEST_KEY. |
| `RELAY` | string | Not shown | - | Secret relay pairing: https://host:port,key,fingerprint. Add _2, _3 and so on for more relays. |

## Named tables

### text_map

Names map to string values.

### restart_groups

Names map to list values. Minimum length: 1. Each item: must include a non-space character.

### node_updates

Names map to table values. See [node_update](#node_update).
