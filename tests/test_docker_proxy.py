import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml

CONFIG = Path(__file__).resolve().parents[1] / "docker-proxy/haproxy.cfg"


def test_compose_proxy_uses_the_image_account_and_requires_the_socket_group():
    proxy = yaml.safe_load((CONFIG.parents[1] / "compose.yaml").read_text())["services"]["docker-proxy"]
    assert proxy["user"] == "99:99"
    assert len(proxy["group_add"]) == 1 and proxy["group_add"][0].startswith("${DOCKER_GID:?")
    assert not proxy.get("ports")


def allowed(method, url):
    config = CONFIG.read_text()
    query_pattern = next(line.split()[-1] for line in config.splitlines() if "acl lifecycle_query " in line)
    rules = [line.strip() for line in config.splitlines() if line.strip().startswith("http-request ")]
    assert rules[-1] == "http-request deny deny_status 403"
    parts = urlsplit(url)
    for rule in rules[:-1]:
        match = re.fullmatch(r"http-request allow if METH_(GET|POST) \{ path,url_dec -m reg (\S+) \}"
                             r"( \{ query -m str stream=false \}| lifecycle_query)?", rule)
        assert match is not None, f"Unrecognized proxy rule: {rule}"
        verb, path, query = match.groups()
        query_ok = re.fullmatch(query_pattern, url) if query == " lifecycle_query" else \
            not query or parts.query == "stream=false"
        if method == verb and re.search(path, unquote(parts.path)) and query_ok:
            return True
    return False


@pytest.mark.parametrize("prefix", [""])
@pytest.mark.parametrize("name", ["web", "a1b2c3", "my.app_2-1"])
def test_only_named_container_operations_are_allowed(prefix, name):
    assert allowed("GET", prefix + "/containers/json?all=1")
    assert allowed("GET", prefix + "/info")
    for action in ("start", "stop", "restart"):
        assert allowed("POST", f"{prefix}/containers/{name}/{action}")
        assert allowed("POST", f"{prefix}/containers/{name}/{action}?t=20")
        assert not allowed("GET", f"{prefix}/containers/{name}/{action}")
    assert allowed("GET", f"{prefix}/containers/{name}/stats?stream=false")
    assert not allowed("POST", f"{prefix}/containers/{name}/stats?stream=false")


@pytest.mark.parametrize("query", ["", "t=0", "t=20", "t=999", "t=1000", "t=", "t=-1", "t=%32",
                                   "t=20&x=1", "t=1&t=2", "x=1", "T=1", "t=1;other=2"])
def test_lifecycle_accepts_only_an_empty_query_or_one_decimal_timeout(query):
    for action in ("start", "stop", "restart"):
        assert allowed("POST", f"/containers/web/{action}?{query}") == (query in {"", "t=0", "t=20", "t=999"})


@pytest.mark.parametrize("query", ["", "stream=true", "stream=false&x=1", "x=1&stream=false",
                                   "stream=false&stream=true", "stream=False", "stream=0", "stream=%66alse",
                                   "stream=false;foo=1"])
def test_stats_requires_exact_nonstreaming_query(query):
    assert not allowed("GET", "/containers/web/stats?" + query)


@pytest.mark.parametrize("method,path", [
    ("DELETE", "/containers/web"), ("POST", "/containers/web/kill"), ("POST", "/containers/web/exec"),
    ("POST", "/exec/id/start"), ("POST", "/containers/create"), ("POST", "/containers/web/pause"),
    ("GET", "/containers/web/logs"), ("POST", "/containers/../stop"), ("POST", "/containers/.x/start"),
    ("POST", "/containers/web%2Fother/stop"), ("POST", "/containers/web%252Fother/start"),
    ("GET", "/containers/web/other/stats?stream=false"), ("GET", "/info/anything"),
])
def test_other_operations_and_path_tricks_remain_denied(method, path):
    assert not allowed(method, path)


@pytest.mark.parametrize("prefix", ["/v1.23", "/v1.47", "/v1"])
def test_versioned_paths_are_denied_so_old_api_start_cannot_carry_host_config(prefix):
    for action in ("start", "stop", "restart"):
        assert not allowed("POST", f"{prefix}/containers/web/{action}")
    assert not allowed("GET", prefix + "/containers/json")
    assert not allowed("GET", f"{prefix}/containers/web/stats?stream=false")
