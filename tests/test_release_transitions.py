import ast
import json
import re
import textwrap
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
INVENTORY = TESTS / "fixtures/released/contracts.json"
KINDS = {"forward", "rollback", "mixed", "refusal", "regenerate"}
CONSTANTS = {"FORMAT", "PROTOCOL", "TRUST_FORMAT"}


def scoped(node, scope=""):
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        scope = ".".join(filter(None, (scope, node.name)))
    yield scope, node
    for child in ast.iter_child_nodes(node):
        yield from scoped(child, scope)


def field_nodes(node):
    return {key.value: value for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)}


def assignments(node):
    if isinstance(node, ast.Assign):
        return [(target.id, node.value) for target in node.targets if isinstance(target, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
        return [(node.target.id, node.value)]
    return []


def version_sites(tree, path):
    for scope, node in scoped(tree):
        for name, value in assignments(node):
            if (name in CONSTANTS or (path, name) == ("shazzzbot/discordlog.py", "VERSION")) \
                    and not (isinstance(value, ast.Constant) and value.value is None):
                yield (scope, "constant", name), value
        if isinstance(node, ast.Dict):
            fields = field_nodes(node)
            for name in {"format", "TRUST_FORMAT"} & fields.keys():
                if not isinstance(fields[name], (ast.Constant, ast.Name)):
                    continue
                keys = [key for key in fields if key != name]
                yield (scope, "field", "/".join([name, *keys[:1]])), fields[name]
            if "config_format" in fields and path == "shazzzbot/schema.py":
                yield (scope, "schema", "config_format"), fields["config_format"].args[1]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if arg.arg == "trust_format" and default is not None:
                    yield (scope, "default", arg.arg), default
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in {"formats.dump", "formats.sqlite"}:
                kind = name.split(".")[1]
                fields = field_nodes(node.args[0]) if isinstance(node.args[0], ast.Dict) else {}
                yield (scope, kind, next(iter(fields), "")), node.args[1 if kind == "dump" else 2]
            if name == "formats.load" and len(node.args) >= 3 and isinstance(node.args[1], ast.Constant):
                yield (scope, "load", node.args[1].value), node.args[2]
            if path == "shazzzbot/upgradegate.py" and scope == "capability" and name == "print":
                yield (scope, "admission", ""), node.args[0]
        if path == "shazzzbot/helper/recovery_journal.py" and scope == "render" and isinstance(node, ast.JoinedStr) \
                and isinstance(node.values[0], ast.Constant) and node.values[0].value == "format ":
            yield (scope, "journal", "format"), node.values[1].value


def probe_value(tree, node):
    if isinstance(node, ast.Name):
        matches = [value for item in tree.body for name, value in assignments(item) if name == node.id]
        assert len(matches) == 1, node.id
        return ast.literal_eval(matches[0])
    if isinstance(node, ast.IfExp):
        choices = []
        while isinstance(node, ast.IfExp):
            choices.append(ast.literal_eval(node.body))
            node = node.orelse
        return tuple(sorted((*choices, ast.literal_eval(node))))
    return ast.literal_eval(node)


def python_sources():
    yield from sorted((ROOT / "shazzzbot").rglob("*.py"))
    yield from sorted((ROOT / "tools").glob("*.py"))
    yield ROOT / "shazzzbot-helper-unraid.py"


def current_contracts(rows):
    selected = defaultdict(set)
    for row in rows:
        for path, *probe in row["probes"]:
            selected[path].add(tuple(probe))
    values = {}
    for file in python_sources():
        path = file.relative_to(ROOT).as_posix()
        source = file.read_text(encoding="utf-8")
        writer_pattern = (r"formats\.(?:dump|sqlite)\(|[\"'](?:format|TRUST_FORMAT)[\"']\s*:|"
                          r"^\s*(?:FORMAT|PROTOCOL|TRUST_FORMAT)\s*[:=]")
        if not selected[path] and not re.search(writer_pattern, source, re.MULTILINE):
            continue
        tree = ast.parse(source, filename=path)
        grouped = defaultdict(list)
        for site, node in version_sites(tree, path):
            grouped[site].append(node)
        for site in selected[path]:
            assert len(grouped[site]) == 1, f"{path} {site}: expected exactly one version site"
            values[path, *site] = probe_value(tree, grouped[site][0])
        # Discovery covers these writer forms in shipped Python, not custom encoders, aliases or indirect writes.
        writers = {site for site in grouped if site[1] != "load"}
        assert writers <= selected[path], f"{path}: unlisted version writers {sorted(writers - selected[path])}"
    shell = (ROOT / "tools/setup_data.sh").read_text(encoding="ascii")
    matches = re.findall(r'(?m)^\s*\)" && \[ "\$capability" = (data-generation-v[0-9]+) \] \|\| return 1$', shell)
    site = ("data_prepare_images", "shell", "capability")
    assert selected["tools/setup_data.sh"] == {site}, "tools/setup_data.sh: unlisted admission capability check"
    assert len(matches) == 1, "tools/setup_data.sh: expected one admission capability check"
    values["tools/setup_data.sh", *site] = matches[0]
    release = ".github/workflows/release.yml"
    workflow = (ROOT / release).read_text(encoding="utf-8")
    blocks = re.findall(r"(?ms)^ +python3 - <<'PY'\n(.*?)^ +PY$", workflow)
    writers = [ast.parse(textwrap.dedent(block)) for block in blocks if '"dist/release.json"' in block]
    site = ("release.json", "workflow", "dump")
    assert selected[release] == {site} and len(writers) == 1
    versions = [node.args[1] for node in ast.walk(writers[0])
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "dump"]
    assert len(versions) == 1
    values[release, *site] = ast.literal_eval(versions[0])
    return values


def parameter_marks(decorator):
    if ast.unparse(decorator.func) != "pytest.mark.parametrize":
        return
    values = next((word.value for word in decorator.keywords if word.arg == "argvalues"),
                  decorator.args[1] if len(decorator.args) > 1 else None)
    if not isinstance(values, (ast.List, ast.Tuple)):
        return
    for value in values.elts:
        if not isinstance(value, ast.Call) or ast.unparse(value.func) != "pytest.param":
            continue
        for word in value.keywords:
            if word.arg == "marks":
                if isinstance(word.value, (ast.List, ast.Tuple)):
                    yield from word.value.elts
                else:
                    yield word.value


def transition_markers():
    cases = defaultdict(set)
    for path in sorted(TESTS.rglob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if path == Path(__file__) or "pytest.mark.transition" not in text:
            continue
        for test in ast.parse(text, filename=str(path)).body:
            if not isinstance(test, (ast.FunctionDef, ast.AsyncFunctionDef)) or not test.name.startswith("test_"):
                continue
            decorators = [node for node in test.decorator_list if isinstance(node, ast.Call)]
            markers = [*decorators, *(mark for decorator in decorators for mark in parameter_marks(decorator))]
            for call in markers:
                if not isinstance(call, ast.Call) or ast.unparse(call.func) != "pytest.mark.transition":
                    continue
                contract, released, current, kind = (ast.literal_eval(arg) for arg in call.args)
                assert kind in KINDS and not call.keywords, (path, test.name, kind)
                cases[contract, released, current].add(kind)
    return cases


def test_released_contract_transitions():
    inventory = json.loads(INVENTORY.read_bytes())
    assert re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", inventory["release"])
    rows = inventory["contracts"]
    assert len({row["contract"] for row in rows}) == len(rows)
    values = current_contracts(rows)
    cases = transition_markers()
    gaps = []
    pending = []
    for row in rows:
        contract = row["contract"]
        released = row["released"]
        current, *other = [values[tuple(probe)] for probe in row["probes"]]
        assert all(value == current for value in other), (contract, current, other)
        kinds = cases.get((contract, released, current), set())
        assert not {"pending", "refused"} <= row.keys(), contract
        if "pending" in row:
            issue = row["pending"]
            assert re.fullmatch(r"Vik [0-9]+|NEW", issue), (contract, issue)
            assert issue != "NEW" or row.get("description"), contract
            pending.append(f"{contract}: {issue}" + (f" ({row['description']})" if "description" in row else ""))
            required = {"refusal"}
        elif "refused" in row:
            assert (contract, released, current) == ("flat-helper-trust", 0, 1), contract
            assert isinstance(row["refused"], str) and row["refused"], contract
            required = {"refusal"}
        elif released == current:
            continue
        elif contract == "preview-capture":
            required = {"refusal", "regenerate"}
        else:
            required = {"forward"}
            if not kinds & {"rollback", "mixed", "refusal"}:
                gaps.append(f"{contract} {released} -> {current!r}: need rollback, mixed or refusal")
        missing = required - kinds
        if missing:
            gaps.append(f"{contract} {released} -> {current!r}: missing {', '.join(sorted(missing))}")
    assert not gaps, "\n".join([*gaps, "Pending exceptions:", *pending])
