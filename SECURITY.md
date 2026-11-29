# Security policy

## Supported versions

Only the latest release gets security fixes.

## Report a vulnerability

In the GitHub repository, open the **Security** tab and select **Report a vulnerability**.

> [!WARNING]
> Do not open a public issue for a vulnerability. It can expose the problem before a fix is available.

Include this information in the report:

- The Shazzzbot version or commit.
- Relevant lines from `config.toml` and `compose.yaml`. Take out secrets, IDs, hostnames, and IP addresses first.
- The steps that reproduce the problem, and what happens.

## Scope

- The bot, in `shazzzbot/`.
- The Docker proxy allowlist, in `docker-proxy/haproxy.cfg`.
- The host helper and its launcher, in `shazzzbot/helper/` and `shazzzbot-helper-unraid.py`.
- The Compose files, `compose.yaml` and `compose.relay.yaml`.
- The relay, in `shazzzbot/relay.py`.
- The root installer and its modules, in `setup.sh` and `tools/setup_*`.
- The signature and manifest checks that setup and `setup.sh --verify` run.
