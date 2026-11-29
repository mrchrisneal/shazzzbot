"""Record mounts when the Docker test double creates a container."""
import json
import os
import re
import subprocess
import sys
from itertools import pairwise
from pathlib import Path

import yaml

KEYS = {"HEARTBEAT", "RELAY_DIR", "SHAZZZBOT_CONFIG", "SHAZZZBOT_DATA_GENERATION"}
PROXY_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"


def dotenv(path):
    values = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        name, sep, value = line.removeprefix("export ").strip().partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            values[name] = value.strip().strip("'\"")
    return values


def config(app, source, override, slot, env_file=""):
    env = {**dotenv(Path(env_file) if env_file else app / ".env"), **os.environ}

    def expand(match):
        key, default = match.groups()
        return env.get(key) or default or "/tmp/shazzzbot-helper/socket"

    text = re.sub(r"(?<!\$)\$\{(\w+)(?::[-?]([^}]+))?\}", expand, Path(source).read_text())
    doc = yaml.safe_load(text.replace("$$", "$"))
    row = doc["services"][slot]
    if override:
        patch = json.loads(Path(override).read_text())["services"].get(slot, {})
        labels = {**row.get("labels", {}), **patch.get("labels", {})}
        row.update(patch, labels=labels)
    mounts = []
    for volume in row.get("volumes", []):
        if isinstance(volume, str):
            path, target, *mode = volume.split(":")
            volume = {"type": "bind", "source": path, "target": target, "read_only": mode == ["ro"]}
        volume["source"] = str(app / volume["source"])
        mounts.append(volume)
    row["volumes"] = mounts
    ports = []
    for port in row.get("ports", []):
        if isinstance(port, str):
            *host, published, target = port.split(":")
            target, _, protocol = target.partition("/")
            port = {"mode": "ingress", "target": int(target), "published": published, "protocol": protocol or "tcp"}
            if host:
                port["host_ip"] = host[0]
        ports.append(port)
    if ports:
        row["ports"] = ports
    return doc


def port_bindings(ports):
    bindings = {}
    for port in ports:
        key = f"{port['target']}/{port.get('protocol', 'tcp')}"
        bindings.setdefault(key, []).append({"HostIp": port.get("host_ip", ""), "HostPort": port.get("published", "")})
    return bindings


def bind(source, target, *, rw=True):
    return {"Type": "bind", "Source": str(source), "Destination": target, "RW": rw}


def known_env(env):
    return [key + "=" + str(env[key]) for key in sorted(KEYS & env.keys())]


def from_cli(argv):
    mounts, env = [], {}
    for option, value in pairwise(argv):
        if option == "-v":
            source, target, *mode = value.split(":")
            mounts.append(bind(source, target, rw=mode != ["ro"]))
        elif option == "--mount":
            settings = dict((token.split("=", 1) if "=" in token else (token, "")) for token in value.split(","))
            mounts.append(bind(settings["source"], settings["target"], rw="readonly" not in settings))
        elif option == "--env-file":
            env.update(dotenv(Path(value)))
        elif option == "-e" and "=" in value:
            key, setting = value.split("=", 1)
            env[key] = setting
    return {"mounts": mounts, "env": known_env(env)}


def fallback(app, name):
    if name == "shazzzbot-proxy":
        return [bind(app / "docker-proxy/haproxy.cfg", PROXY_CONFIG, rw=False)]
    if name == "docker-proxy":
        return []
    mounts = [bind(app / "data", "/data")]
    if name.startswith("shazzzbot") and not name.startswith("shazzzbot-relay"):
        mounts.append(bind(app / "config.toml", "/config/config.toml", rw=False))
    return mounts


def compose_runtime(app, source, override, slot, env_file=""):
    service = config(app, source, override, slot, env_file)["services"][slot]
    mounts = [bind(v["source"], v["target"], rw=not v.get("read_only", False)) for v in service["volumes"]]
    env = {**dotenv(app / ".env"), **service.get("environment", {})}
    return {"mounts": mounts, "env": known_env(env), "ports": port_bindings(service.get("ports", []))}, service["image"]


def row(root, app, cid):
    def get(name, default=""):
        file = root / name
        return file.read_text().strip() if file.is_file() else default

    name = get("ids/" + cid)
    if not name:
        raise ValueError("missing Docker test fixture ID")
    stored = root / ("runtime_" + cid)
    compose = get("compose_" + name)
    if stored.is_file():
        value = json.loads(stored.read_text())
    elif compose and Path(compose).is_file():
        value, _ = compose_runtime(app, compose, "", name)
        stored.write_text(json.dumps(value))
    else:
        value = {"mounts": fallback(app, name), "env": []}
    role = "relay" if name.startswith(("relay", "shazzzbot-relay")) else "bot"
    labels = {"org.shazzzbot.install": get("owner_" + name, get("owner"))}
    if txn := get("txn_" + cid):
        labels["org.shazzzbot.txn"] = txn
    if compose:
        labels.update({"com.docker.compose.project": "shazzzbot_relay" if role == "relay" else "shazzzbot",
                       "com.docker.compose.service": name, "com.docker.compose.project.working_dir": str(app)})
    proxy = name.startswith(("docker-proxy", "shazzzbot-proxy"))
    state_file = app / ".setup-state"
    ref = json.loads(state_file.read_bytes())["ref"] if state_file.is_file() else ""
    if not proxy:
        labels["org.opencontainers.image.source"] = "https://github.com/mrchrisneal/shazzzbot"
    if ref.startswith("v"):
        labels["org.opencontainers.image.version"] = ref
    state = get("state_" + name, "running" if (root / ("run_" + name)).is_file() else "exited")
    return {**value, "id": cid, "name": "/" + name, "image": "haproxy:3" if proxy else get("running-image"),
            "labels": labels,
            "running": state == "running", "state": state, "health": None}


def main():
    mode, root, app, *args = sys.argv[1:]
    root, app = Path(root), Path(app)
    if mode == "config":
        print(json.dumps(config(app, *args)))
    elif mode == "record-cli":
        cid, *argv = args
        (root / ("runtime_" + cid)).write_text(json.dumps(from_cli(argv)))
    elif mode == "record-compose":
        cid, source, override, slot, env_file = args
        value, image = compose_runtime(app, source, override, slot, env_file)
        (root / ("runtime_" + cid)).write_text(json.dumps(value))
        print(image)
    elif mode == "rows":
        for cid in args:
            print(json.dumps(row(root, app, cid)))
    else:
        value = row(root, app, args[0])
        if mode == "proxy-config":
            for item in value["mounts"]:
                if item["Destination"] == PROXY_CONFIG:
                    print(item["Source"] if item["Type"] == "bind" and not item["RW"] else "!", end=";")
        elif mode == "ready":
            trial = args[1] == "trial"
            for setting in value["env"]:
                key, _, generation = setting.partition("=")
                if key == "SHAZZZBOT_DATA_GENERATION" and generation:
                    committed = app / generation / "committed"
                    if trial != (not committed.is_file()):
                        raise SystemExit(1)
            if trial:
                if script := os.environ.get("STUB_DATA_TRIAL_SCRIPT"):
                    source = next(m["Source"] for m in value["mounts"] if m["Destination"] == "/data")
                    subprocess.run([sys.executable, script, source], check=True)
                print('{"result": "trial-ready"}')
        elif mode == "launch":
            print(json.dumps({"mounts": value["mounts"], "ports": value.get("ports") or None}))
        else:
            print(json.dumps(value[mode]))


if __name__ == "__main__":
    main()
