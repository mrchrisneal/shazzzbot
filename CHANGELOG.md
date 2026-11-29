# Changelog

## 1.1.0
Released on November 29, 2026

### Upgrading from 1.0.x

- FIX: Setup and the bot read a 1.0.x config file in place, so `config_format = 1` can stay. Old forge `runners` settings now map to `vitals`. Relay variable sets in `.env` still work if they are complete and valid.
- SEC: Jellyfin, Speedtest Tracker, and forge URLs must use HTTPS. Setup and the bot refuse an HTTP URL unless you set `allow_http = true` in `[jellyfin]`, `[speedtest]`, or the matching `[[forges]]` entry. To send its key over HTTP, a service check also needs `allow_http = true`.
- FIX: A relay URL must use HTTPS and contain only a host and an explicit port. It cannot have a path, query, fragment, or credentials. Change the pairing and any `node_updates` key that matches it. For an invalid relay key, replace the key on the relay first, and then update the pairing. For an invalid fingerprint, copy the fingerprint from the relay setup output. Use one pairing for each relay.
- FEAT: Every release includes `shazzzbot.sh`. This file downloads a release, checks its signature and archive hash, and then starts `setup.sh`. Run `d=$(mktemp -d) && cd "$d" && curl -fsSLO https://github.com/mrchrisneal/shazzzbot/releases/latest/download/shazzzbot.sh && bash shazzzbot.sh upgrade` to upgrade from 1.0.x. Setup commands are `install`, `upgrade`, `verify`, `uninstall`, and `recover`. Run `bash shazzzbot.sh help` for usage. A 1.0 `node_updates` example command automatically changes to this form.
- CHORE: Public releases no longer include `deploy.sh`. Use `shazzzbot.sh` to install or upgrade.
- FIX: Setup copies the app data into a new directory, called a generation, when it replaces a bot or relay or reuses data that uninstall kept. The app data pool must have free space for the estimated copy, plus 64 MiB or 10% of the copy, whichever is larger. If the filesystem reports inodes, enough of them must also be free. Until commit, setup keeps the previous data for rollback.
- FIX: Setup 1.1.0 cannot use a 1.0.x bot or relay image as its trial replacement. When an upgrade fails before commit, setup can still restore the verified old deployment.
- FIX: Before setup stops or replaces an occupied Compose service, it makes sure that it can restore the recorded launch. Setup needs a verified previous Compose file, matching mounts, and the recorded images on the local host. If setup cannot verify the previous Compose file, find the recorded images locally, or validate the staged rollback, it does not change the previous containers. The Compose file is `compose.yaml`, or `compose.relay.yaml` for a relay with `compose-build`. First finish any pending recovery. Next, restore the file from a verified backup and run setup again. If setup names a local image that is missing, restore that image from a trusted local backup. If there is no matching copy, the error message gives the commands to uninstall, which keeps the data, and to reinstall. Every previous port binding that setup records must have a fixed host port. On a rollback, setup uses the previous bindings, also when the replacement relay uses a new `RELAY_BIND`.
- FIX: If a 1.0.x setup run stopped part way and its recovery needs your approval, setup keeps the backup and the recovery marker and prints a `--recover` command. Run that command in a terminal. The command includes any nondefault helper and startup hook directories. For a full recovery, it also includes the custom backup directory if you set one. This lets the command work from a new shell too. If a reboot removes the installer, download `shazzzbot.sh` again. Run `bash shazzzbot.sh recover --version vX.Y.Z` with the installer version that printed the command. Keep its environment variable assignments and any `--role`, `--dir`, or `--helper-only` options. Before it restores files, setup checks each recovery set against this installation. If you decline the app recovery, setup does not change the app and prints the command again. If the app recovery stays pending, a changed helper can stay pending too. If setup verifies that the restored startup entry is enabled and can start the helper, it asks whether to start it. The default is no. If you decline, the helper stays stopped. Setup starts an approved stopped container by its exact ID. It recreates an approved missing container from its exact local image on its verified Docker network. When the backup has no image for a stopped or missing Compose container, setup must verify the stopped container, or prove that its slot is empty, before it restores the app files. Setup leaves that slot as it found it.
- CHORE: To upgrade the helper, run the verified release installer with `--upgrade --helper`. `/update` shows this as the default helper command. The v1.0.0 hook refuses the 1.1.0 archive before it replaces the installed copy or reloads the helper. The hook of a helper generation refuses `--update`. If setup refuses a local flat bundle over a v1.0.0 helper, run the published installer without `--helper-bundle`. You can also build a new bundle from the current source.
- FIX: Setup refuses an implicit helper downgrade. To install an older helper release, name it explicitly with `--version`. That bundle must still pass the compatibility checks.

### Other changes

- FEAT: Add `/net hosts`, `/net ping`, `/net port`, `/net dns`, and `/net trace`. `/net add` and `/net remove` edit the host list, and `/net ping-all` checks every host on it.
- FEAT: Add `/docker start`, `/docker stop` (with a confirm button), and `/docker stats`.
- FEAT: Add `/parity start`, `pause`, `resume`, and `cancel`, and `/vm start`, `shutdown`, `restart`, `pause`, `resume`, and `force-stop`. Parity and VM actions need the host helper.
- FEAT: Add a VMs section. Its data comes from a read-only helper inventory.
- FEAT: Add `/services`, `/schedule`, `/ping`, `/botstats`, and `/speedtest run`.
- FEAT: Add `/config show`, `set`, and `reset` for display settings, `/perms` for permission groups, and `/maintenance on` and `off`.
- FEAT: Add `/doctor`. It compares the Discord permissions with the config and gives the fix for each problem it finds. The bot runs the same check at start, but without the member scan.
- FEAT: Show the capacity of the array and of each pool.
- FEAT: Show progress for a running File Integrity check: the disks that are done, the total percent when the data is complete, and an ETA if there is one.
- FEAT: Show the name of the running array operation, and its ETA if known. Emulated and missing array disks now show too.
- FEAT: For a running task, show how long its last run took. If the elapsed time is known and is still shorter than that, show an ETA as well. This applies to the Mover, which the bot times itself, and to an unpaused parity check that has no ETA of its own.
- FEAT: Add an Events section, off by default, for Unraid notifications, task starts and finishes, and UPS power state changes.
- FEAT: When one account sends a burst of commands, post a flag to the audit channel.
- FEAT: Add sparklines and a per-core strip to the System rows, network totals for the default interface, UPS load and watts, and a Speedtest row.
- FEAT: You can turn each collector on or off and set its log level. `/botstats` shows the state of every collector, with a red mark and the reason for each failure.
- FEAT: Store the last ten Discord rate limits for `/ratelimits`.
- FEAT: The static web demo shows three prebuilt frames for each profile.
- FEAT: Add `setup.sh --uninstall`. It deletes the containers, networks, build tags, and services of the install, and the app files that setup wrote and that are unchanged. If the helper belongs to that install, a full uninstall also deletes the helper program, policy, and log files and its User Scripts startup entry. Add `--helper-only` to uninstall only the helper. To delete eligible data with `--remove-data`, type the app directory, or the helper directory for a helper-only uninstall. Setup keeps any directory that it cannot prove it created, and any data generation that it cannot verify it owns.
- FEAT: The SMART column of the Disks section shows `ok`, a warning count, or `-`. The details appear in the Issues & Alerts row, and a green disk dot becomes yellow. If the Unraid SMART monitor flags are available, the warnings match the ones the Unraid dashboard raises. Only root can read that file on Unraid, so the host helper sends the flags with its Tasks data. Without the helper flags, the bot reads the file itself if it can. The details name at most three flagged attributes with their raw values and give a count of the others. A disk with warnings that you acknowledged in Unraid shows `ok`. If there are no monitor flags, the cached SMART counters decide, and the warning count from the helper can raise them. Without the monitor flags, the details can show reallocated, pending, uncorrectable, or CRC counts, or NVMe media errors.
- FEAT: `/update` shows the terminal command configured for each node, and a default verified installer command for the helper. The report says when a bot or relay command is missing. The optional `run_on` label defaults to the hostname on display. A refresh can take at most 30 seconds, and the full command at most 60 seconds. A long summary comes as an attachment. When the summary reaches its size limit, it gives the number of node reports it left out.
- FEAT: Add channel cleanup, off by default. Set `cleanup_hours` to delete older messages in the output and commands channels. When it is on, cleanup usually runs every hour and skips the audit channel. The invite link now requests Manage Messages.
- FEAT: Reply to slash commands only in `commands_channel_id`, or in the output channels if it is not set.
- FEAT: The forge CI and issue tables show all monitored repos. In embed and image output, each repo with push entries gets its own push table. Text output has one combined push table. `latest` now sets the limit only for runs, jobs, and combined pushes.
- FEAT: Add the forge `pushes = "combined"` option. It shows the newest pushes from all repos in one table.
- FEAT: Warn 14 days before a GitHub forge token expires. When authentication fails, suggest an expired or revoked token as the cause.
- FEAT: When every repo of a forge has the same owner, the forge tables drop the owner from repo names. Alerts still use the full name.
- FEAT: Add `logscrub.py`. Before you share a saved log, it removes the tokens, credentials, Discord ids, IP and MAC addresses, and email addresses that it recognizes.
- FIX: Log the reason when an image upload waits, and when the state file, emhttp, the UPS shutdown threshold, or the helper start fails.
- SEC: Each release has a signed file manifest. `setup.sh --verify` checks an installation against it.
- SEC: Manifest signature verification takes `ssh-keygen` from standard system directories, and the Git check of the release manifest takes `git` from the same directories. Neither check uses your shell's `PATH`.
- FEAT: Publish `runtime.cdx.json`, a CycloneDX list of the packages in the bot image. Its checksum is in `SHA256SUMS`.
- FEAT: A service check can set an optional TLS name (`tls_name`) or certificate pin (`tls_sha256`) for its local and VPN HTTPS probes.
- FEAT: Log a warning, at most once a minute, when the event loop stalls for 1 s or longer.
- FEAT: The local and VPN probes of a service check can send a Bearer key from a `CHECK_*` environment variable. A probe with a key goes only to a private, loopback, or Tailscale IP address, and it needs a 2xx reply. The public stage and relays never get the key.
- FIX: When a service check finds a reply without its `expect` text, the panel now shows `down` instead of `bad body`. A 1.0 relay can still return `bad body` for a public probe.
- FIX: The current host helper still finds its enabled startup entry after User Scripts Apply changes the entry key. In a helper generation upgrade, setup starts the replacement only when the previous helper was running and its startup entry is still enabled. A restored 1.0.0 helper still needs the original shazzzbot-helper entry key.
- FIX: Setup 1.1.0 keeps the previous containers until commit when it replaces a recorded `docker run` deployment. If a run is interrupted, the next setup run checks the recovery record, then either finishes the commit or rolls back. A rollback restores the same containers, starts only the ones that were running, and keeps the saved HAProxy config permissions. Before the replacement, setup makes sure that the previous proxy can read the restored config.
- FIX: If a Compose install or upgrade that setup 1.1.0 started is interrupted, the next normal setup run verifies the recovery record before it resumes. A rollback uses the recorded local images and starts only the services that were running before setup.
- FIX: Setup checks the health of the trial before it commits the upgrade. Until commit, the trial bot does not handle commands or update the panel, and the trial relay does not run probes. On a data generation, the bot reports normal health after command sync and its first Discord startup checks. Setup does not clear the data recovery record until it sees normal health. To retry an activation that is still pending after commit, run setup again.
- FIX: A repair or reinstall can reuse the data that uninstall kept. Setup verifies the saved install and data and makes sure that the container slots are empty.
- FIX: Each host helper goes into its own verified generation directory. Setup tests the new generation on a private socket, and moves the startup hook to it only after that test passes. The next setup run, or the startup hook at boot, can recover a verified helper switch. When setup cannot verify recovery, the transaction stays pending. If setup asks you to restore `transactions/generation.json`, use a verified copy, and do this before you run the printed retry command.
- FIX: If the Unraid notifications folder is missing or its path fails the checks, setup skips that mount. Setup reports the skipped mount and can start the bot without it.
- FIX: When no check fails but `setup.sh --verify` cannot check the helper startup hook, it now reports `INCOMPLETE` with exit code 2, not `PASS`. It also fails when curl does not finish a download. A backup in another format no longer prevents a new backup.
- FIX: The image methods install a single signed release. This is the release of the `setup.sh` that you run, unless `--version` selects a different one. The source, the image, and the downloaded helper all come from it. If you omit `--version`, `shazzzbot.sh` looks up the latest tag once. It downloads the selected release. For `install` and `upgrade`, it passes the verified source SHA-256 to setup unless you use a local helper bundle. The default helper command in `/update` uses the same script. `--helper-bundle` now requires `--helper-only` or `compose-build`.
- FIX: When setup restores your saved answers, quoted values and comments in `.env` stay.
- FIX: Count each command before it runs, so `/botstats` counts itself too.
- FIX: Command replies now say what happened. This covers partial `/blowup` and restart results, and cooldowns that start only after success. `/panel refresh` replies `Refresh requested.`
- FIX: A deploy now replaces the bot even when the image has not changed, so a change to the config alone also loads. If the files, image, and mounts of a healthy deployment still match, setup keeps it. Before this fix, setup waited for a start that did not come, and then rolled back.
- FIX: Autocomplete offers only the choices that the member may run.
- FIX: A disk I/O sample with no measurement shows as a gap in the chart, not as a drop to zero.
- FIX: Other `/chartgen` requests can render while a slow upload waits. If you send a second request while your chart is still on its way, the reply tells you so.
- FIX: When a channel reaches the 500-message scan limit or a scan times out, retry cleanup after 10 minutes. After a sweep with neither problem, go back to the hourly schedule. Do not delete pinned messages, messages from other bots, or panels that are live or that may be in recovery.
- FIX: Show identical rows one time in `/ratelimits`. Keep two forge workflows that share a name separate.
- FIX: Use the ETag to check for a new release, and keep the known release if nothing changed.
- FIX: The editor that the bot serves now loads. It asked for demo frames that were never in the image, so it stopped at the splash screen. Now it renders the demo profiles from the bundled sample data.
- FIX: An image that setup builds from source now starts. Setup cloned the source with private file permissions, so the bot could not read its own code and stopped at start.
- FIX: An install or upgrade on a healthy bot now finishes. The setup readiness check could not load the bot code in the image, so it always timed out and rolled back.
- FIX: Setup now finds an existing install on a host that runs a container with no health check. Before, it reported "detection unavailable" on such a host.
- FIX: Name the `thresholds` table in its config errors, as in `config.toml: thresholds.temp: ...`.
- FIX: The status line under the editor shows the first config error, not only when the pointer is on that line.
- FIX: When maintenance mode stops a `/docker` start or stop, write the audit line before the reply changes, so a failed reply edit cannot lose it.
- SEC: Check every command against its exact grant. Get the current Discord roles before a privileged change, a network probe, a panel refresh, or delivery of `/update` and `/chartgen` results. After its audit line, a Docker action reads the container again, and stops if the container was renamed or removed.
- SEC: Before they run setup, the documented install and upgrade commands verify the release signature and the source checksum. The image methods make sure that the downloaded source and image match the signed release record. Setup also checks a downloaded helper bundle against its signed release record. The startup hook pins the helper archive and config.
- SEC: Refuse an audit channel that is outside the configured guild, and refuse the everyone role in the admin tier. `/net` commands refuse link-local targets.
- SEC: Before each parity command, the helper checks the array state again. `/parity start` requires both resync counters to be zero.
- SEC: Rate-limit preview logins. Strip URL credentials and query strings from preview snapshots, and forge tokens from preview logs. A relay lockdown ends at a fixed deadline.
- SEC: On each UTC day, refresh the OS packages in the first image that setup builds.
- SEC: The proxy denies versioned Docker API paths. The relay key stays out of logs. For a malformed relay reply, log the error type.
- SEC: Refuse Docker proxy replies that are malformed or too large. The bot rejects compressed replies, deeply nested JSON, duplicate container IDs or names, and an inventory of more than 4,096 containers.
- SEC: Redact Digest credentials and Authorization and Cookie values in arrays. Redact tokens in escaped webhook URLs and query values whose decoded names identify secrets. Redact credentials in curl `--user` arguments.
- SEC: Verify the SHA-256 of every Python runtime file that the demo prefetches from the CDN.

## 1.0.1
Released on November 14, 2026

- FIX: Answer a slash command used outside the bot's channels with a private reply that names them, and end the wait of its autocomplete.
- FIX: Suggest in `/docker restart` only the containers that `restarts.allow` permits.
- FEAT: Warn in the log and in the audit channel at start when Discord lets members use the bot's commands outside its channels.
- DOCS: Explain how to limit the commands of each bot to its own channels.

## 1.0.0
Released on November 14, 2026

- FEAT: Show host health, disks, Docker stacks, services, scheduled tasks, and forge activity in Discord.
- FEAT: Choose image, embed, or text output for each section and configure separate channel schedules.
- FEAT: Save chart and per-app history across restarts, with usage trends and recorded task durations.
- FEAT: Read scheduled tasks and UPS shutdown settings through the optional signed host helper.
- FEAT: Show NUT battery status, runtime, and the configured UPS shutdown threshold.
- FEAT: Check local, VPN, and public services with HTTP, TCP, and optional relay nodes.
- FEAT: Monitor Forgejo and GitHub CI, commits, and issues.
- FEAT: Manage allowlisted container, Compose stack, and configured group restarts from Discord.
- FEAT: Preview display settings in a browser with live data and sample profiles.
- FEAT: Send history charts on request with /chartgen, and show the learned Discord rate budget with /ratelimits.
- FEAT: Find the time zone, UPS, Netdata, Jellyfin, and running containers during setup, and pick permissions, restarts, and service checks from menus.
- FEAT: Turn on debug logging with `log_level`, which returns to `info` after `debug_hours`.
- FEAT: Pace image uploads on one shared clock, under Discord's measured upload limit, and learn the rest from its replies.
- FIX: Keep configured render modes when a panel spans two or more messages.
- FIX: Match image timestamps and update footers to the rendered content and delivery schedule.
- SEC: Gate container restarts with permission checks, confirmation, and audit records.
- SEC: Reject unsupported stored formats and unsafe helper paths.
- SEC: Verify helper updates against configured version and SHA-256 pins before publication.
- DOCS: Document configuration, permissions, security, and third-party licenses.
- CHORE: Add installer prerequisite checks, backups, health checks, and rollback.
