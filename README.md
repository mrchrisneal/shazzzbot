<p align="center"><img src="assets/icon.svg" alt="Shazzzbot icon" width="96"></p>

# Shazzzbot

[![Release](https://github.com/mrchrisneal/shazzzbot/actions/workflows/release.yml/badge.svg)](https://github.com/mrchrisneal/shazzzbot/actions/workflows/release.yml)
[![Coverage](https://img.shields.io/badge/coverage-100%25-brightgreen)](.coveragerc)
[![Python](https://img.shields.io/badge/python-3.14-blue?logo=python&logoColor=white)](https://www.python.org)
[![py-cord](https://img.shields.io/badge/py--cord-5865F2?logo=discord&logoColor=white)](https://pycord.dev)
[![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)](compose.yaml)
[![Unraid](https://img.shields.io/badge/Unraid-F15A2C?logo=unraid&logoColor=white)](https://unraid.net)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://www.mypy-lang.org/static/mypy_badge.svg)](https://mypy-lang.org)
[![security: bandit](https://img.shields.io/badge/security-bandit-yellow.svg)](https://github.com/PyCQA/bandit)
[![License](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue)](LICENSE)

**Shazzzbot: because all the good names are taken.**

<p align="center"><a href="docs/demo/frames/helper/21/system.png"><img src="docs/demo/frames/helper/21/system.png" alt="System panel with high RAM, hot disks, and a list of issues in red and yellow" width="480"></a></p>

Shazzzbot is a Discord bot that keeps watch over your Unraid server. (For the uninitiated: a bot is an automated member of your Discord server. It posts messages and answers commands like a person would, but it never sleeps.)

Shazzzbot pins a live status board in a channel you choose: CPU, memory, disks, containers, and whether your services--internal or external--are running properly. It updates that board on its own, all day, as often as Discord allows. When something goes wrong, that part of the board turns yellow or red, so you can quickly spot it before anyone asks you "Why can't I access X, Y, or Z?"

It works from the other side too: your server members get the same at-a-glance view you have, so they can check for themselves. Fewer "is it down?" messages, more time for whatever you would rather be doing.

Try the panel and the settings editor in your browser on the [preview site](https://shazzzbot.neal.media).

> [!WARNING]
> **Shazzzbot should be considered BETA software, provided as-is with no guarantees.** It is released, but new and under active development, so some things may not work properly. If something breaks, set `log_level = "debug"` in `config.toml`, restart the bot, (try to) make it happen again, then please [open an issue](https://github.com/mrchrisneal/shazzzbot/issues/new/choose) or email [chris@neal.media](mailto:chris@neal.media) with the log ([how](https://github.com/mrchrisneal/shazzzbot/wiki/Troubleshooting#logs), and how to [remove private values](https://github.com/mrchrisneal/shazzzbot/wiki/Troubleshooting#share-a-log) from it). Pull requests are disabled until Shazzzbot is confirmed stable.

### The good

- One status panel that keeps itself current. The bot edits its own messages instead of spamming the channel, and sweeps up its own old posts.
- Charts that remember. CPU, RAM, disk I/O, and network I/O history is kept on disk for up to 7 days, so a restart does not wipe the graphs.
- Everything at a glance: system stats, the ten busiest containers, VMs, and processes, alerts, disk health and temperatures, live disk I/O, Docker stacks, scheduled tasks, parity checks, the mover, and Jellyfin streams.
- Service checks that follow the whole path: is the container up, does the local URL answer, does the public URL answer. Add a relay and the public check runs from outside your network, and can list the ports your containers really expose.
- Draw it your way. Each section can be an image, a phone-friendly text table, or plain Discord fields. Mirror the whole panel into other channels, each in its own style.
- Slash commands behind permission tiers. Restart an allowlisted container with a confirm button, change the chart span, or pull up the full status privately.
- An audit channel that shows who did what. Every restart, chart request, `/blowup`, and `/update` is posted there with the name of the user. A restart is posted before it runs, and if that post fails, nothing restarts. Without an audit channel, all changes are off.
- The bot runs as a non-root user and reads the host through read-only mounts. Only six method and path pairs get through the Docker proxy.
- A small footprint that is easy to remove. An install lives in at most three directories. Beyond those, it adds a temporary work directory in `/tmp` (RAM on Unraid), one User Scripts schedule entry, and its Docker images and containers. Setup never prunes Docker images or volumes, restarts the server, or touches the array.
  - `/mnt/user/appdata/shazzzbot`: the bot, its config, its data, and its backups in `backups/`.
  - `/mnt/user/appdata/shazzzbot-helper`: the optional Host helper only.
  - `/boot/config/plugins/user.scripts/scripts/shazzzbot-helper`: the helper's User Scripts hook, with the helper only.

### The bad

- Discord caps image uploads per server and does not publish the cap. In a test, 48 uploads an hour held and refusals began near 65, counted across all channels. Uploads by other bots appear to count too. So a message that holds images changes at most once every 75 seconds, one upload shared by every output. A message with only text sections is not affected.
- Unraid only. The array, disk, and task sections read Unraid's own files.
- One Discord server per bot. Invite it anywhere else and it leaves.
- The bot can start, stop, or restart a container. Container logs and shells stay blocked at the Docker proxy.
- Seven days of history, no more.

### The ugly

This is a one-person project, built for one person's server and shared because, well, *why not?* :)

Support happens when free time does. Issues are read, pull requests are disabled until Shazzzbot is confirmed stable, and response times follow no SLA known to science.

## What it shows

The status message is a stack of embeds (the boxes Discord draws around bot content):

- **System**: the OS version, uptime, CPU, RAM, temperature, load, disk I/O, network I/O, and array usage. Alerts, tasks, and Jellyfin streams appear here too. When Netdata is configured, its active alarms are added.
- **History**: CPU, RAM, disk I/O, and network I/O charts. In image mode, the used-space bar of each disk is under the System image.
- **Top apps**: the ten busiest containers, VMs, and host processes by CPU and by RAM.
- **Disks**: temperature, disk space, I/O rates, disk utilization, errors, and SMART health.
- **Docker Containers**: the engine version, the number of containers that run, and the state of each Compose stack.
- **Services**: the result of each service check (see [Service checks](https://github.com/mrchrisneal/shazzzbot/wiki/Service-checks)).
- **Tasks**: the scheduled tasks that run now and the tasks that run next, plus parity checks and the mover.
- **Forges**: the latest CI result, recent runs, recent pushes, open issues, and pull requests of each Forgejo or GitHub repository.

The Docker Containers section appears only when `[host] docker_proxy` is set. The Forges section appears only when a `[[forges]]` block is configured. The Services section appears only when service checks or a relay are configured.

The bot reads the host every `interval` seconds (default 10). Every section is an image by default. A message that holds images changes only when its images upload, on the `image_every` schedule (default 60): the text and the images go in one request. `edit_every` (default 60) applies only to messages without images. The bot keeps the chart history in `/data/history.db`, so the charts survive a restart.

## Requirements

The bot runs on Unraid. For a relay on Linux, see the [relay setup](https://github.com/mrchrisneal/shazzzbot/wiki/Installation#relay-node).

- An Unraid server with a root login and Bash.
- `python3` 3.11 or later on the `PATH`, for `setup.sh` itself. On Unraid, go to Apps, search for "Python 3 for UNRAID", and install it.
- Docker. The `compose-image` and `compose-build` methods also need Docker Compose v2 or later (the `docker compose` command), which the Docker Compose Manager plugin supplies on Unraid.
- `flock`. The install script also uses `curl`, `tar`, `gzip`, `ssh-keygen`, and `sha256sum`.
- The image methods (`compose-image`, `docker-run`, and `bot-only`) need `curl` and `tar`. A `compose-build` install needs `git` and `curl`.
- Network access to `github.com`. The image methods also need `ghcr.io`. Docker Hub is needed if Docker must pull the build base image or the proxy image.
- A Discord account with permission to add a bot to your Discord server.
- Optional [Netdata](https://github.com/netdata/netdata). Its active alarms appear in the Shazzzbot alerts.
- For the optional [Host helper](https://github.com/mrchrisneal/shazzzbot/wiki/Host-helper) only: `/usr/bin/python3` 3.11 or later (the same "Python 3 for UNRAID" plugin supplies it), the User Scripts plugin, and a writable flash drive. Turn off SMB and NFS write access to the flash drive. Keep the helper directory on one mounted appdata pool. With the helper, the bot shows the scheduled tasks and the UPS shutdown setting.

## Integrations

[Integrations](https://github.com/mrchrisneal/shazzzbot/wiki/Integrations) lists the supported services, their settings, and the credentials they use.

## Quick start

1. Create the Discord application. Copy its Application ID and bot token.
   Follow the [Discord setup steps](https://github.com/mrchrisneal/shazzzbot/wiki/Installation#discord-application-and-bot).
2. Run this command as root on the Unraid server:

   ```bash
   d=$(mktemp -d) && cd "$d" && curl -fsSLO https://github.com/mrchrisneal/shazzzbot/releases/latest/download/shazzzbot.sh && bash shazzzbot.sh install
   ```

3. Answer the prompts. Setup checks the prerequisites and lists the install methods that are available. Then it
   asks for the Discord values.

`shazzzbot.sh` downloads the release and checks the release signature first, then the archive hash. It starts
`setup.sh` only if both checks pass. The fingerprint of the release signing key is
`SHA256:J3QiREDolckWadYUOdNolc2h5m0m6nL4cYLoTR8E8hs`. Compare it with a fingerprint from another
source. To read the scripts before you run them, see [The setup files](https://github.com/mrchrisneal/shazzzbot/wiki/Installation#the-setup-files).

| Command | What it does |
| --- | --- |
| `bash shazzzbot.sh install` | Installs Shazzzbot, or changes an existing install. |
| `bash shazzzbot.sh upgrade` | Upgrades to the latest release, and keeps your settings and data. |
| `bash shazzzbot.sh verify` | Compares the installed files with the signed release. The installation does not change. |
| `bash shazzzbot.sh uninstall` | Removes the install. Unless you add `--remove-data`, the data stays. |
| `bash shazzzbot.sh recover` | Completes an interrupted setup from its verified backup. |

To upgrade, use one line that downloads the latest `shazzzbot.sh` again:

```bash
d=$(mktemp -d) && cd "$d" && curl -fsSLO https://github.com/mrchrisneal/shazzzbot/releases/latest/download/shazzzbot.sh && bash shazzzbot.sh upgrade
```

Before you upgrade from 1.0.x, read the upgrade notes in [CHANGELOG.md](CHANGELOG.md).

| Option | Use |
| --- | --- |
| `--role bot` or `--role relay` | The node type. If it is missing, a new install asks, or uses `bot` with `--yes`. An upgrade uses the recorded role. |
| `--method NAME` | `compose-image`, `compose-build`, `docker-run`, or `bot-only`. If it is missing, a new install asks. With `--yes`, a new install needs it. An upgrade uses the recorded method. |
| `--dir DIR` | The absolute install directory of a bot or relay. |
| `--helper`, `--no-helper` | Install or skip the optional host helper. |
| `--helper-only` | With `install`, installs or updates the host helper. The bot containers do not change. With `--dir`, setup can update the helper settings of that bot. |
| `-n`, `--dry-run` | Shows the setup plan, but does not apply it. `shazzzbot.sh` still downloads the installer and extracts it. |
| `-y`, `--yes` | Does not prompt. If an answer is missing, it fails. |
| `--version vX.Y.Z` | Uses that release instead of the latest. It must be v1.1.0 or later. For recovery, give the installer release that printed the recovery command. |

To see all options, run `bash shazzzbot.sh install --help`. If an upgrade stops and prints a recovery command, see
[Troubleshooting](https://github.com/mrchrisneal/shazzzbot/wiki/Troubleshooting#setup-stops-with-a-recovery-command).

## Configuration

Credentials go in `.env`, and bot settings go in `config.toml`. See [`.env.example`](.env.example) and [`config.example.toml`](config.example.toml).

> [!NOTE]
> Keep `.env` owned by root and private. Leave `UNRAID_API_KEY` unset in 1.1.0.
> Anyone with Docker admin access can read the credentials that the container gets as environment variables.

On an install or repair, setup creates the files that are missing. Before you replace a recorded deployment, restore any missing configuration, or provide the missing files with `--config-source DIR`. That directory must be private and inside `/tmp/shazzzbot-helper`. `--action migrate` writes the current config format for a recorded bot install. It does not change the running container.
In an existing `.env`, setup can also set `DOCKER_GID` for the Docker proxy, and `SHAZZZBOT_HELPER_KEY` and `HELPER_SOCKET_DIR` for the host helper.

For a new config, set `config_format = 2`, `guild_id`, and at least one `[[outputs]]` block.
The bot converts a supported format-1 config in memory and checks the result before it connects to Discord.
For defaults, limits, and examples, see [Configuration](https://github.com/mrchrisneal/shazzzbot/wiki/Configuration).

To try a configuration in the browser, use the [Shazzzbot Editor](https://shazzzbot.neal.media).

## Slash commands

Commands run in `commands_channel_id`, or in the output channels when it is not set. In any other channel of the configured server, the bot sends a private reply that names the allowed channels.

`/status` shows the first output in a private reply. See [Slash commands](https://github.com/mrchrisneal/shazzzbot/wiki/Slash-commands) for command options and permissions.

`/docker stats` needs a running container and an audit channel in the configured server. It reads the stats without a test post or an audit post.
The Docker start, stop, and restart commands act only after a successful audit post. For these commands and for stats, the container name must match `[restarts] allow`. Docker stop asks you to confirm. It works only if the bot can find its own Compose project, and it refuses the containers of that project.

## Documentation

The full documentation is in the wiki:

- [Installation](https://github.com/mrchrisneal/shazzzbot/wiki/Installation): setup steps, and deployment from another machine.
- [Configuration](https://github.com/mrchrisneal/shazzzbot/wiki/Configuration): settings, outputs, thresholds, permissions, and environment variables.
- [Integrations](https://github.com/mrchrisneal/shazzzbot/wiki/Integrations): services, settings, and credentials.
- [Slash commands](https://github.com/mrchrisneal/shazzzbot/wiki/Slash-commands): commands, permission tiers, and the restart flow.
- [Service checks](https://github.com/mrchrisneal/shazzzbot/wiki/Service-checks): check stages, table values, and the relay.
- [Host helper](https://github.com/mrchrisneal/shazzzbot/wiki/Host-helper): install, configuration, updates, and the security model of the optional root helper.
- [Security model](https://github.com/mrchrisneal/shazzzbot/wiki/Security-model): host access, container limits, and the Docker proxy allowlist.
- [Troubleshooting](https://github.com/mrchrisneal/shazzzbot/wiki/Troubleshooting): configuration errors, logs, and common symptoms.

## Security

Host data reaches the bot through read-only mounts. The Docker proxy lets through container lists, engine information, one-shot stats, and container start, stop, and restart.

The bot runs as a non-root user in a read-only container without Linux capabilities. It leaves every Discord server except `guild_id`.
The optional host helper runs as root and accepts authenticated requests for a fixed list of actions over a Unix socket. See [Security model](https://github.com/mrchrisneal/shazzzbot/wiki/Security-model).

> [!WARNING]
> Report a vulnerability privately. Do not open a public issue for it. See [SECURITY.md](SECURITY.md) for the steps.

## Development

`./test.sh` runs pytest, then mypy, in a temporary Docker container. It uses the first base image in `Dockerfile` and installs the test packages from `requirements-dev.txt` each time it runs.

```bash
./test.sh
./test.sh -k services
```

The script passes its arguments to `pytest`. It mounts the repository read-only, so a test run changes no file.

The dependency pins are in `requirements.in` and `requirements-dev.in`. `uv` compiles them to `requirements.txt` and `requirements-dev.txt`, which lock each package with its hash. For the full rules and checks, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Roadmap

These items are planned, with no dates:

- **DashPad merge.** The long-term goal is to merge Shazzzbot and DashPad into one all-in-one tool. DashPad is a separate project and is still in progress.

## License

Shazzzbot is licensed AGPL-3.0-or-later. See [LICENSE](LICENSE). The source code is at <https://github.com/mrchrisneal/shazzzbot>. In Discord, the `/about` command shows the same link.

## Contributing

Development happens in a private repository. This repository receives one commit per release. It may not be monitored regularly, and pull requests are disabled until Shazzzbot is confirmed stable.

For the coding and project rules, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

Shazzzbot would not be possible without the following incredible tools, projects, and people:

### Runtime

- [Python](https://www.python.org/), the language Shazzzbot is written in.
- [py-cord](https://pycord.dev), the Discord library.
- [aiohttp](https://github.com/aio-libs/aiohttp), for the web requests.

### Rendering

- [Pillow](https://python-pillow.org), which draws the charts and the image sections.
- [Noto Sans](https://github.com/notofonts/latin-greek-cyrillic), the font in every image.
- [Octicons](https://primer.style/octicons/), for the GitHub icon.

### Editor

- [CodeMirror](https://www.npmjs.com/package/codemirror), the config editor in Shazzzbot Editor.
- [Pyodide](https://pyodide.org/), which runs the Shazzzbot Python code in the browser.

### Infrastructure

- [HAProxy](https://github.com/haproxy/haproxy), the Docker socket proxy.
- The [Python Docker image](https://github.com/docker-library/python), the base of the bot image.
- [pytest](https://docs.pytest.org/en/latest/), [mypy](https://www.mypy-lang.org/), [Ruff](https://github.com/astral-sh/ruff), and [Bandit](https://github.com/PyCQA/bandit), for the tests and checks.

For the full list of components and their licenses, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
