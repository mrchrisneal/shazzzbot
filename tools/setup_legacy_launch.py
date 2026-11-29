from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path

from tools.setup_compose_recovery import CANDIDATE, ROLLBACK, _mounts, _ports
from tools.setup_config import dotenv
from tools.setup_detect import _run
from tools.setup_files import opened, private_env, read_safe, write_safe
from tools.setup_journal import IMAGE, SHA
from tools.setup_layout import pin_rollback_images

OWNER = "org.shazzzbot.install"
SECURITY = "no-new-privileges:true"
PROXY_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
DOCKER_SOCKET = "/var/run/docker.sock"
HELPER_SOCKET = "/run/shazzzbot-helper"
LOG_OPTIONS = {"max-size": "10m", "max-file": "3"}
COMPOSE_FIELDS = {"image", "labels", "command", "entrypoint", "environment", "group_add", "user",
                  "networks", "depends_on", "volumes", "ports", "read_only", "tmpfs", "cap_drop",
                  "security_opt", "mem_limit", "pids_limit", "logging", "restart"}
IMAGE_FIELDS = ("Cmd", "Entrypoint", "User", "WorkingDir", "StopSignal", "StopTimeout", "Healthcheck")


def container_timestamp(value: str) -> int:
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.([0-9]{1,9}))?Z", value)
    if match is None:
        raise ValueError("invalid previous container creation time")
    second = int(datetime.fromisoformat(match[1]).replace(tzinfo=UTC).timestamp())
    return second * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))


def check_stopped_evidence(info: dict, state: str, created: int, snapshot_time: int) -> None:
    labels = info["config"]["Labels"]
    if CANDIDATE in labels or ROLLBACK in labels:
        raise ValueError("the container has a transaction or rollback label")
    if created <= 0:
        raise ValueError("Docker did not record a creation time")
    if state == "exited":
        finished = info.get("finished")
        if not isinstance(finished, str) or finished.startswith("0001-"):
            raise ValueError("Docker did not record a finish time")
        try:
            finished_at = container_timestamp(finished)
        except ValueError:
            raise ValueError("Docker recorded an invalid finish time") from None
        if not created <= finished_at < snapshot_time:
            raise ValueError("Docker finish time is outside the creation-to-backup interval")


def _inspect(args: list[str]) -> dict:
    try:
        value = json.loads(_run(["docker", *args]))
    except (ValueError, OSError, RecursionError):
        raise ValueError("cannot read the Docker launch evidence") from None
    if not isinstance(value, dict):
        raise TypeError("invalid Docker launch evidence")
    return value


def local_image(identifier: str, slot: str, owner: str | None) -> dict:
    if IMAGE.fullmatch(identifier) is None:
        raise ValueError(f"Setup cannot recreate {slot}: the backup has no recorded image ID.")
    template = '{"id":{{json .Id}},"config":{{json .Config}}}'
    try:
        image = _inspect(["image", "inspect", "--format", template, identifier])
    except (ValueError, OSError):
        raise ValueError(f"Missing recorded image {identifier}. Restore it from a trusted local backup, "
                         "then rerun setup.sh.") from None
    config = image.get("config")
    if image.get("id") != identifier or not isinstance(config, dict) or config.get("Volumes"):
        raise ValueError(f"cannot verify the recorded image settings for {slot}")
    if owner is not None and (config.get("Labels") or {}).get(OWNER) != owner:
        raise ValueError(f"the recorded build image for {slot} is not owned by this installation")
    return config


def _network(name: str, owner: str | None) -> str:
    template = ('{"name":{{json .Name}},"id":{{json .Id}},"labels":{{json .Labels}},'
                '"driver":{{json .Driver}},"scope":{{json .Scope}},"options":{{json .Options}}}')
    network = _inspect(["network", "inspect", "--format", template, name])
    found = network.get("id")
    if network.get("name") != name or not isinstance(found, str) or SHA.fullmatch(found) is None \
            or owner is not None and (network.get("labels") or {}).get(OWNER) != owner:
        raise ValueError("the required Docker network is unavailable or belongs to another installation")
    if owner is None and (name != "bridge" or network.get("driver") != "bridge" or network.get("scope") != "local"
                          or (network.get("options") or {}).get("com.docker.network.bridge.default_bridge") != "true"):
        raise ValueError("the required Docker network is not the built-in bridge")
    return found


def _env_map(values: list[str] | None) -> dict[str, str]:
    result = {}
    if values is not None and not isinstance(values, list):
        raise ValueError("invalid Docker launch environment")
    for value in values or []:
        if not isinstance(value, str):
            raise TypeError("invalid Docker launch environment")
        key, sep, setting = value.partition("=")
        if not sep or key in result or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) is None:
            raise ValueError("invalid Docker launch environment")
        result[key] = setting
    return result


def _data_identity(app: Path) -> list[int]:
    data = app / "data"
    node = data.lstat()
    if node.st_uid not in {0, 10001} or not stat.S_ISDIR(node.st_mode):
        raise ValueError("previous data path is not a trusted directory")
    with opened(data, directory=True, uid=node.st_uid) as fd:
        actual = os.fstat(fd)
    return [actual.st_dev, actual.st_ino]


def _bind(source: Path | str, target: str, *, readonly: bool = False) -> dict:
    return {"type": "bind", "source": str(source), "target": target, "read_only": readonly,
            "bind": {"create_host_path": False}}


def _service(app: Path, socket: Path, work: Path, env: dict[str, str], slot: str, image: str) -> dict:
    proxy, relay = slot == "shazzzbot-proxy", slot == "shazzzbot-relay"
    service: dict = {
        "image": image, "read_only": True, "tmpfs": ["/tmp"], "cap_drop": ["ALL"], "security_opt": [SECURITY],
        "restart": "unless-stopped", "pids_limit": 64 if proxy else 128,
        "mem_limit": (128 if proxy else 256 if relay else 512) * 1024**2,
        "logging": {"driver": "json-file", "options": LOG_OPTIONS},
    }
    if proxy:
        service.update(user="0", volumes=[_bind(app / "docker-proxy/haproxy.cfg", PROXY_CONFIG, readonly=True),
                                         _bind(socket, DOCKER_SOCKET)])
    else:
        service.update(environment={**env, "SHAZZZBOT_ROLE": "relay" if relay else "bot"},
                       volumes=[_bind(app / "data", "/data")])
        if relay:
            bind = env.get("RELAY_BIND") or "0.0.0.0"
            if bind.startswith("[") and bind.endswith("]"):
                bind = bind[1:-1]
            service["ports"] = [{"host_ip": bind, "published": "8443", "target": 8443}]
        else:
            service["group_add"] = [env.get("HELPER_GID") or "10001"]
            helper = env.get("HELPER_SOCKET_DIR")
            if helper != str(work / "socket"):
                raise ValueError("previous helper socket directory does not match the installer work directory")
            emhttp = env.get("EMHTTP_DIR") or "/var/local/emhttp"
            service["volumes"].extend([_bind("/proc", "/host/proc", readonly=True),
                                       _bind("/sys", "/host/sys", readonly=True),
                                       _bind(emhttp, "/host/emhttp", readonly=True),
                                       _bind(app / "config.toml", "/config/config.toml", readonly=True),
                                       _bind(helper, HELPER_SOCKET, readonly=True)])
    return service


def _compose(app: Path, socket: Path, stage: Path, project: str, owner: str, txn: str,
             images: dict[str, str], template: str) -> dict:
    source = stage / "legacy-compose.yaml"
    text = read_safe(stage / template, private=True).decode()
    if re.search(r"\b(?:extends|include)[\"']?\s*:|\\[xuU][0-9a-fA-F]", text):
        raise ValueError("the previous Compose file contains unsupported references")
    if any(line.strip() != "env_file: .env" for line in text.splitlines()
           if re.search(r"\benv_file[\"']?\s*:", line)):
        raise ValueError("the previous Compose file uses an unsupported environment file")
    env_file = stage / ".env"
    text = text.replace("    env_file: .env\n", f"    env_file: {json.dumps(str(env_file))}\n")
    if any(line.strip() != "build: ." for line in text.splitlines() if line.lstrip().startswith("build:")):
        raise ValueError("the previous Compose file uses an unsupported build context")
    primary = "relay" if "relay" in images else "shazzzbot"
    pins = {slot: image for slot, image in images.items() if image}
    write_safe(source, pin_rollback_images(text, pins, primary).encode())
    env = ["env", "-i", "PATH=" + os.environ.get("PATH", os.defpath), "HOME=" + os.environ.get("HOME", "/root"),
           f"DOCKER_HOST=unix://{socket}", f"SHAZZZBOT_INSTALL_ID={owner}", f"SHAZZZBOT_DOCKER_SOCK={socket}"]
    try:
        doc = json.loads(_run([*env, "docker", "compose", "--project-directory", str(app), "--env-file",
                               str(env_file), "-p", project, "-f", str(source), "config", "--format", "json"]))
    except (ValueError, OSError, RecursionError):
        raise ValueError("cannot verify the saved Compose configuration") from None
    if not isinstance(doc, dict) or set(doc) - {"name", "services", "networks", "x-logging"} \
            or doc.get("name") != project or set(doc["services"]) != set(images) or set(doc["networks"]) != {"default"}:
        raise ValueError("the previous Compose project contains unsupported settings")
    if doc.pop("x-logging", {"driver": "json-file", "options": LOG_OPTIONS}) != {
        "driver": "json-file", "options": LOG_OPTIONS,
    }:
        raise ValueError("the previous Compose file uses unsupported logging settings")
    network = doc["networks"]["default"]
    if set(network) - {"name", "labels", "ipam"} or network.get("ipam") or network["labels"] != {OWNER: owner}:
        raise ValueError("the previous Compose network is not bound to this installation")
    omitted = images.keys() - pins.keys()
    for slot in omitted:
        del doc["services"][slot]
    for slot, service in doc["services"].items():
        if set(service) - COMPOSE_FIELDS or service["image"] != pins[slot] \
                or service["labels"] != {OWNER: owner} or set(service["networks"]) != {"default"} \
                or service["networks"]["default"] not in ({}, None):
            raise ValueError(f"unsupported previous Compose settings for {slot}")
        if omitted and "depends_on" in service:
            dependencies = service["depends_on"]
            if not isinstance(dependencies, dict):
                raise ValueError(f"unsupported previous Compose dependencies for {slot}")
            service["depends_on"] = {name: value for name, value in dependencies.items() if name not in omitted}
        service["labels"][ROLLBACK] = txn
        for volume in service.get("volumes", []):
            if set(volume) - {"type", "source", "target", "read_only", "bind"} \
                    or volume.get("type") != "bind" or set(volume.get("bind", {})) - {"create_host_path"}:
                raise ValueError("the previous Compose file uses an unsupported bind")
            volume["bind"] = {"create_host_path": False}
    launch = {**doc, "networks": {"default": {"name": network["name"], "external": True}}}
    # Compose interpolates string values again when it reads the private launch file.
    write_safe(source, json.dumps(launch, sort_keys=True).replace("$", "$$").encode())
    return doc


def desired_launch(app: Path, socket: Path, work: Path, stage: Path, method: str, project: str,
                   owner: str, txn: str, images: dict[str, str], missing: list[str], *, network_id: str = "") -> dict:
    role = "relay" if any(slot in {"relay", "shazzzbot-relay"} for slot in images) else "bot"
    env = dotenv(private_env(stage / ".env", os.geteuid(), relay=role == "relay").decode())
    if project:
        template = "compose.relay.yaml" if role == "relay" and method == "compose-build" else "compose.yaml"
        doc = _compose(app, socket, stage, project, owner, txn, images, template)
        services = doc["services"]
        network = doc["networks"]["default"]["name"]
        if network != f"{project}_default":
            raise ValueError("the previous Compose network name differs from the released project")
    else:
        services = {slot: _service(app, socket, work, env, slot, images[slot]) for slot in missing}
        network = "bridge" if role == "relay" else "shazzzbot"
    network_id = network_id or _network(network, None if network == "bridge" and not project else owner)

    result = {}
    for slot in missing:
        service = services[slot]
        image = local_image(images[slot], slot, owner if method == "compose-build" and slot != "docker-proxy" else None)
        proxy = slot in {"docker-proxy", "shazzzbot-proxy"}
        memory = (128 if proxy else 256 if role == "relay" else 512) * 1024**2
        pids = 64 if proxy else 128
        if service.get("command") is not None or service.get("entrypoint") is not None or (
            service.get("read_only"), service.get("cap_drop"), service.get("security_opt"),
            service.get("restart"), service.get("tmpfs")
        ) != (True, ["ALL"], [SECURITY], "unless-stopped", ["/tmp"]):
            raise ValueError("the previous launch does not match the released security settings")
        if int(service["mem_limit"]) != memory or service["pids_limit"] != pids \
                or service["logging"] != {"driver": "json-file", "options": LOG_OPTIONS}:
            raise ValueError("the previous launch does not match the released resource limits")
        mounts = _mounts(service.get("volumes", []), False, app)
        sources = {target: (Path(source), readonly) for _, source, target, readonly in mounts}
        required = {DOCKER_SOCKET: (socket, False), PROXY_CONFIG: (app / "docker-proxy/haproxy.cfg", True)} if proxy \
            else {"/data": (app / "data", False)}
        if not proxy and role == "bot":
            required["/config/config.toml"] = (app / "config.toml", True)
        allowed = set(required)
        if not proxy and role == "bot":
            allowed.update({"/host/proc", "/host/sys", "/host/emhttp", HELPER_SOCKET})
        if set(sources) != allowed or any(sources.get(key) != value for key, value in required.items()):
            raise ValueError(f"previous bind paths differ from the installation for {slot}")
        for target, (source, readonly) in sources.items():
            if target in required:
                continue
            if not readonly or source.is_symlink() or ".." in source.parts:
                raise ValueError("a previous host bind is not a trusted read-only path")
            if target == HELPER_SOCKET:
                if source != work / "socket":
                    raise ValueError("previous helper socket does not match the private work directory")
                with opened(source if source.exists() else work, directory=True):
                    pass
            elif not source.is_dir() or target == "/host/proc" and source != Path("/proc") \
                    or target == "/host/sys" and source != Path("/sys"):
                raise ValueError("a previous host bind directory is unavailable")
        ports = _ports(service.get("ports", []), False)
        if role != "relay" and ports or role == "relay" and (len(ports) != 1 or ports[0][1:] != ("8443", 8443, "tcp")):
            raise ValueError(f"the previous published ports cannot be verified for {slot}")
        for host, *_ in ports:
            try:
                ip_address(host)
            except ValueError:
                raise ValueError("the previous relay bind address is invalid") from None
        labels = {**(image.get("Labels") or {}), OWNER: owner, ROLLBACK: txn}
        if CANDIDATE in labels:
            raise ValueError("the recorded image has a transaction label")
        settings = {key: image.get(key) for key in IMAGE_FIELDS}
        settings["User"] = service.get("user", settings["User"]) or ""
        if proxy and settings["User"] != "0":
            raise ValueError("the previous proxy does not use the released UID")
        service_env = service.get("environment", {})
        groups = service.get("group_add", [])
        if ((proxy and service_env) or (not proxy and service_env.get("SHAZZZBOT_ROLE") != role)
                or (proxy or role == "relay") and groups
                or not proxy and role == "bot" and not (len(groups) == 1 and _gid(groups[0]))):
            raise ValueError("the previous launch does not match the released role or groups")
        environment = {**_env_map(image.get("Env")), **service_env}
        if any(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) is None or type(value) is not str
               or any(c in value for c in "\n\r\0") for key, value in environment.items()):
            raise ValueError("invalid previous container environment")
        result[slot] = {"image": images[slot], "labels": labels, "settings": settings, "env": environment,
                        "mounts": mounts, "ports": ports, "network": network, "network_id": network_id,
                        "groups": groups, "memory": memory, "pids": pids, "logging": service["logging"],
                        "data": None if proxy else _data_identity(app)}
    return result


def _gid(value: str) -> bool:
    return re.fullmatch(r"(?:0|[1-9][0-9]{0,9})", value) is not None and int(value) < 2**32 - 1


def verify_network(spec: dict, project: str) -> None:
    name = spec["network"]
    owner = None if name == "bridge" and not project else spec["labels"][OWNER]
    if _network(name, owner) != spec["network_id"]:
        raise ValueError("the required Docker network changed after approval")


def docker_create_args(stage: Path, slot: str, spec: dict) -> list[str]:
    args = ["--name", slot, "--network", spec["network"], "--pull", "never", "--restart", "unless-stopped",
            "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", SECURITY,
            "--memory", str(spec["memory"]),
            "--pids-limit", str(spec["pids"]), "--log-driver", spec["logging"]["driver"]]
    for name, value in spec["logging"]["options"].items():
        args.extend(("--log-opt", f"{name}={value}"))
    if slot == "shazzzbot-proxy":
        args.extend(("--user", "0", "--network-alias", "docker-proxy"))
    for key in (OWNER, ROLLBACK):
        args.extend(("--label", f"{key}={spec['labels'][key]}"))
    for group in spec["groups"]:
        args.extend(("--group-add", group))
    for _, source, target, readonly in spec["mounts"]:
        if any(char in source for char in ',\r\n"'):
            raise ValueError("the previous mount path cannot be passed to Docker")
        args.extend(("--mount", f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")))
    for host, port, target, protocol in spec["ports"]:
        host = f"[{host}]" if ":" in host else host
        args.extend(("--publish", f"{host}:{port}:{target}/{protocol}"))
    env = stage / "docker.env"
    write_safe(env, "".join(f"{key}={value}\n" for key, value in spec["env"].items()).encode())
    return [*args, "--env-file", str(env), spec["image"]]


def replacement_matches(info: dict, spec: dict, slot: str, project: str, app: Path) -> bool:
    config, host = info["config"], info["host"]
    labels = config["Labels"]
    extra = {key: value for key, value in labels.items() if not key.startswith("com.docker.compose.")}
    if info["image"] != spec["image"] or extra != spec["labels"] or (not project and labels != extra) \
            or (project and (labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service"))
                != (project, slot)):
        raise ValueError(f"replacement identity differs for {slot}")
    if any(config.get(key) != value for key, value in spec["settings"].items()) \
            or any(config.get(key) for key in ("Domainname", "Tty", "OpenStdin", "NetworkDisabled")) \
            or _env_map(config.get("Env")) != spec["env"]:
        raise ValueError(f"replacement environment or image settings differ for {slot}")
    mounts = info["mounts"]
    if any(mount.get("Propagation") not in {"", "rprivate", None}
           or (mount["Type"] == "tmpfs" and mount["Destination"] != "/tmp") for mount in mounts) \
            or _mounts(mounts, True, app) != spec["mounts"] or _ports(host.get("PortBindings"), True) != spec["ports"]:
        raise ValueError(f"replacement binds or published ports differ for {slot}")
    if any(host.get(key) for key in ("Privileged", "CapAdd", "Devices", "DeviceRequests", "DeviceCgroupRules",
                                    "PidMode", "UsernsMode", "UTSMode", "Links", "VolumesFrom", "PublishAllPorts",
                                    "ExtraHosts", "Dns", "DnsOptions", "DnsSearch", "Sysctls", "OomKillDisable",
                                    "AutoRemove", "StorageOpt")) \
            or host.get("IpcMode") not in {"", "private", None}:
        raise ValueError(f"replacement privileges or namespaces differ for {slot}")
    expected = {"ReadonlyRootfs": True, "CapDrop": ["ALL"], "SecurityOpt": [SECURITY],
                "Memory": spec["memory"], "PidsLimit": spec["pids"], "Tmpfs": {"/tmp": ""},
                "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                "LogConfig": {"Type": spec["logging"]["driver"], "Config": spec["logging"]["options"]}}
    if any(host.get(key) != value for key, value in expected.items()) \
            or (host.get("GroupAdd") or []) != spec["groups"]:
        raise ValueError(f"replacement runtime settings differ for {slot}")
    networks = info["networks"]
    network = spec["network"]
    mode = host.get("NetworkMode")
    endpoint = networks.get(network, {})
    aliases = {"docker-proxy"} if slot == "shazzzbot-proxy" else set()
    if project:
        aliases = {slot, info["name"].removeprefix("/")}
    network_id = endpoint.get("NetworkID")
    matches = (set(networks) == {network}
               and (mode == network or (network, mode) == ("bridge", "default"))
               and set(endpoint.get("Aliases") or []) == aliases)
    if info["state"] == "running":
        return matches and network_id == spec["network_id"]
    allowed = {spec["network_id"]}
    if info["state"] == "created":
        allowed.add("")
        if any(endpoint.get(key) for key in ("Links", "DriverOpts", "GwPriority", "MacAddress")) \
                or any((endpoint.get("IPAMConfig") or {}).values()):
            raise ValueError(f"replacement network has unexpected endpoint settings for {slot}")
    if not matches or network_id not in allowed:
        raise ValueError(f"replacement network differs for {slot}")
    verify_network(spec, project)
    return True
