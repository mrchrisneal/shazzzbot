# Contributing to Shazzzbot

Development happens in a private repository. This repository receives one commit per release. It may not be monitored regularly, and pull requests are disabled until Shazzzbot is confirmed stable.

The bot runs on Unraid. A relay can also run on Linux with Docker. For planned work, see the [roadmap](README.md#roadmap).

The maintainer and contributors review changes against these rules.

> [!IMPORTANT]
> The house rules come first. If a house rule and any other rule here, or an outside style guide such as
> PEP 8, disagree, the house rule wins.

## House rules

- Security and reliability come first. Performance is next.
- Host data mounts are read-only. The bot can change the host through the Docker socket proxy and the
  optional host helper. The proxy allows start, stop, and restart. The helper accepts a fixed list of actions.
- The bot never reboots or shuts down the server, and never stops or starts the array.
- Every privileged command must go through `shazzzbot/perms.py`: deny by default, a confirm button when the
  command is destructive, an audit post, and fail closed.
- Every file is ASCII only, with no emoji anywhere: code, comments, UI text, and docs. `tools/ascii_guard.py`
  enforces it. Status glyphs come from the escapes in `shazzzbot/glyphs.py`.
- The only dash is the plain hyphen. For a longer dash, write `--` joined to the words: `word--word`.
- Comments are rare. Write one only where the next reader would otherwise be confused. Never narrate code.
- Comments carry no attribution, dates, task numbers, or change notes. Git history is the changelog. The one
  exception is the `reviewed YEAR-MONTH` tag on a suppression.
- Docstrings are one line, and only where they help. Args and Returns blocks are not required.
- A file over 1000 lines gets split by responsibility.
- Suppress a check result only when nothing else works. Give the rule ID, a reason, and
  `reviewed YEAR-MONTH`, for example `# nosec B603 -- fixed argv, no shell. reviewed 2026-11`.
- Secrets, hostnames, and Discord ids live only in gitignored files (`.env`, `config.toml`).
- Test every change. The release check needs 100% line and branch coverage. Fix every mypy, Ruff, and Bandit error.

## Discord

- Request only the gateway intents the code uses. Today that is `guilds` only. Add a privileged intent
  (members, presences, message content) only for a real need.
- Send the first interaction response within 3 seconds. Call `defer()` before any network or disk I/O.
- Finish follow-ups and edits within 15 minutes, the lifetime of the interaction token.
- Send errors, denials, and private data as ephemeral replies.
- Let py-cord handle rate limits and 429 replies. Do not add retry loops around Discord calls.
- Stop and log on repeated 401 or 403 replies. Discord blocks the IP for a time after 10,000 invalid requests in 10 minutes.
- Validate the config before login, so a crash loop cannot use up the daily IDENTIFY limit.
- Let the library resume after a disconnect. Do not write custom reconnect code around `bot.run`.
- Change the presence sparingly. The gateway allows 120 sends per 60 seconds per connection.
- Register commands for the configured guild only (`debug_guilds`). The bot acts only in `guild_id`.
- Do not set `default_member_permissions`. It would hide commands from users that `shazzzbot/perms.py`
  grants by user or role id, and `perms.py` is the only authority.
- Install an `on_application_command_error` handler and a `View.on_error` handler. Each one logs through
  `logging` and answers the user.
- When a View's `interaction_check` rejects a user, answer that user ephemerally.
- Declare slash-command options with `@discord.option`.
- Pass `allowed_mentions` on every message that holds user-controlled text.
- Return at most 25 autocomplete choices.
- Each value of `guild_id` gets its own Discord application. The bot leaves all other guilds.
- Instances that share an application in one guild must all run the same version.
  Each instance syncs the command set when it connects.
- Close owned resources, such as the aiohttp session and background tasks, in an overridden `close()`.
  Free them before the container stops.

## Python and style

- The package uses a flat layout: `shazzzbot/` at the repo root, tests in `tests/`.
- The target is Python 3.14 (`ruff.toml`, `mypy.ini`, and the `python:3.14.10-slim` base image).
- Pin every direct dependency to an exact version (`==`) in `requirements.in` and `requirements-dev.in`.
- `requirements.txt` and `requirements-dev.txt` are locks with hashes for every package, transitive ones too.
  Do not edit them by hand. Regenerate them with `uv pip compile`, using the command in each file's header.
- Lines are at most 120 characters. ruff enforces it (E501), and `.editorconfig` sets the editor defaults.
- Use PEP 8 names for modules, classes, and constants. Start private names with `_`. Compare to `None` with `is`.
- Type every public function. mypy checks `shazzzbot/` with `check_untyped_defs`.
- Scope `ignore_missing_imports` to the module that needs it, and do not set it globally.
- General runtime messages go to the shared `shazzzbot` logger. Collector messages go to the logger that
  `collectors.LOGGERS` names, so that the level override of the collector applies. Configure handlers in `main()`.
- Pass log arguments in %-style (`log.info("x=%s", x)`). Call `log.exception` only inside `except`.
- Write to the standard container log streams, where Docker collects the output.
- The default level is INFO. At DEBUG, the log alone must be enough to find a fault on a machine you cannot
  access: log the inputs read, the decisions made, each external call with its result and time, and the time
  of each cycle. Never log a secret.
- Validate the config when it loads. Reject unknown keys and invalid values, and name the key that is wrong.
- Catch specific exceptions. A loop that must keep running can catch `Exception` and log a safe error summary.
  A request boundary can catch `Exception` to record the outcome or update accounting. It must then re-raise
  the original exception for the caller to handle.
- Keep mutable state on an instance. Do not change module-level state from another module.
- Keep functions near 40 lines. Past that, check whether a split makes the code clearer.
- Keep config keys stable. Deprecate a key before you remove it.

## Tests

- Tests live in `tests/`, in `test_*.py` files, with `test_*` functions named for the behavior they check,
  for example `test_restart_refused_when_not_allowlisted`.
- Test file names are unique.
- Test the negative paths: denied users, bad config, timeouts, Discord HTTP errors, and every fail-closed branch.
- Every test asserts an outcome. Coverage finds untested code. Review the assertions too.
- Put shared setup in fixtures in `tests/conftest.py`.
- Unit tests use no real network, Discord, or Docker. Fake the time.
- Keep tests independent of order and of each other. Wait for every task a test starts.
- Compare floats with `pytest.approx`.

## Docker

- The bot and relay image runs as UID 10001. The Docker proxy runs as UID and GID 99, and setup gives it
  the group of the Docker socket. On Unraid, the optional host helper runs as root.
- Each service sets `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, and `read_only: true`,
  with a `tmpfs` where the service must write.
- Each service sets `mem_limit` and `pids_limit`, so one container cannot starve the host.
- Each service sets json-file log rotation (`max-size`). The Docker default has no limit.
- Never expose the Docker socket. The proxy is the only service that mounts it, and the proxy publishes no port.
- Pin base images to an exact version and digest. `test.sh` reads its image from the Dockerfile, so both match.
- Keep the final image's `apt-get upgrade` step. Setup and the private CI image scan set `OS_REFRESH` to the UTC date.
- Keep a `HEALTHCHECK` that proves the main loop runs (`python -m shazzzbot.health`).
- Never put a secret in `ARG`, `ENV`, or `COPY`. Image layers keep them.
- `.dockerignore` is an allowlist, so `.env`, config files, and caches never enter the build context.

> [!WARNING]
> Access to the Docker socket gives root on the host. A change to `docker-proxy/haproxy.cfg` or to the
> socket mount needs a security review.

## Security

- Use multi-factor authentication on every account that can push or release.
- Never commit a token.
- Scan the full git history for secrets before the repository goes public. A secret in an old commit is
  public too.
- Before a release, make sure that GitHub secret scanning and push protection are on.
  Also make sure that the **Security** tab offers **Report a vulnerability**.
- Validate input at every trust boundary: slash-command arguments, autocomplete values,
  relay replies, Docker API JSON, host files, and helper replies.
- Each parser has a test with hostile input.
- Error replies to users stay generic. Details go to the log.
- Vet each new direct dependency: a real project, the correct name, and active maintenance.
- Keep dependencies current with a dependency update tool, and act on known vulnerabilities fast.
- Report a suspected vulnerability privately to the maintainer. Do not open a public issue for it.

## CI and releases

- Private CI runs the tests, scans, and dependency updates before a change reaches GitHub.
- Public test CI uses GitHub-hosted runners. The release workflow calls it for `v*` tags.
- Pin each action to a full commit SHA. Set top-level `permissions: contents: read`.
- Never put `${{ github.event.* }}` inside a `run:` step. Do not use `pull_request_target`.
- A release needs a green private CI run first.
- Keep changes small, with one purpose each.
- Commit messages are plain imperative sentences, for example `Defer before the Docker list call`.
  Conventional Commits are not required.
- `VERSION` holds a SemVer version. The bot and the helper read their version from this file.
- Use an annotated `vX.Y.Z` tag and publish the release notes on GitHub.
- Every release has a source archive, a digest-pinned image, and helper files. The signed release manifest
  names the image and lists the source and helper hashes. Before an image-method install, setup verifies it.
- The license is AGPL-3.0-or-later, in `LICENSE`. Source files carry no license or copyright headers.

## Local checks

Run these checks from the repository root. The test and lint commands use Docker.

```bash
./test.sh -n 2 tests/test_services.py
python3 tools/ascii_guard.py --check

# Lint and SAST
docker run --rm -v "$PWD:/src:ro" -w /src python:3.14.10-slim sh -c \
  "pip install -q --root-user-action=ignore ruff==0.17.4 bandit==1.9.4 \
   && ruff check --no-cache . && bandit -c .bandit.yaml -r shazzzbot/"
```

> [!NOTE]
> For a release, run `./test.sh --cov --cov-fail-under=100` on the release tree.
> Routine CI reports coverage without a minimum.
