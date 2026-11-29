from unittest.mock import patch

import pytest

from shazzzbot import docker, forge, forgejo, forges, panel, view
from tests.test_forge import AT, TOKEN


def setting(kind="github", show=("ci", "pushes", "issues")):
    return forges.Settings(kind, "https://forge.example", "TEST_FORGE_TOKEN", ("owner/repo",), show)

def more_rows(parts):
    return [" ".join(" ".join(cells).split()) for part in parts if not part.only or "embed" in part.only.split()
            for level, cells in part.rows if level == panel.MORE]

def rendered(section, mode):
    if mode == "image":
        with patch.object(view, "draw_box", wraps=view.draw_box) as draw:
            assert view.image(section, now=AT).startswith(b"\x89PNG")
        return section.title + " " + repr([call.args[1] for call in draw.call_args_list])
    return str(getattr(view, mode)(section).to_dict())

@pytest.fixture
def maximum_forge_sections(monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    repos = [f"r{index:02d}" + "W" * 97 + "/" + "W" * 100 for index in range(10)]
    features = ("ci", "runs", "jobs", "vitals", "pushes", "issues")
    raw = [{"type": "forgejo", "url": f"https://forge{index}.example", "name": "W" * 64,
            "token_env": "TEST_FORGE_TOKEN", "repos": repos, "show": list(features),
            "pinned": [repos[-1], repos[0]],
            "filter": {kind: list(reversed(repos)) for kind in ("ci", "runs", "pushes", "issues")}}
           for index in range(3)]
    sections = []
    for index, settings in enumerate(forges.validate(raw)):
        monitor = forges.Monitor(settings, index)
        monitor.data = {
            "ci": tuple(forge.Entry(repo, ("fail",), AT - 98 * 86400, panel.CRITICAL) for repo in repos),
            "runs": tuple(forge.Entry(repos[0], ("W" * 62 + f"{run:02d} #1000000000", "fail"), AT - 98 * 86400,
                                      panel.CRITICAL, AT - 86400) for run in range(5))
                    + tuple(forge.Entry(repo, ("could not read (timeout)",), level=panel.WARNING)
                            for repo in repos[1:]),
            "jobs": tuple(forge.Entry(repos[job], ("W" * 64 + " / " + "W" * 64, "running"),
                                      AT - 98 * 86400, panel.WARNING) for job in range(5))
                    + tuple(forge.Entry(repo, ("could not read (timeout)",), level=panel.WARNING)
                            for repo in repos[5:]) + (forge.Entry(repos[1], (forgejo.PARTIAL,)),),
            "vitals": (forge.Entry("Forge", ("unreachable", "W" * 32, "10000 ms"), level=panel.CRITICAL),),
            "pushes": tuple(forge.Entry(f"{repo} {commit:07x}", ("W" * 64,), AT - 98 * 86400)
                            for repo in repos for commit in range(3)),
            "issues": tuple(forge.Entry(repo, (str(10**9), str(10**9))) for repo in repos),
        }
        monitor.expires = AT + 86400
        monitor.tasks = {10**9: "cancelled", 10**9 - 1: "failure"}
        orphans = [docker.Container(str(task), f"FORGEJO-ACTIONS-TASK-{task}_WORKFLOW-x", "running", "Up")
                   for task in monitor.tasks]
        section = monitor.section(AT, orphans)
        assert len(section.issues) == 38 and section.issues_limit == 5
        sections.append(section._replace(footer=view.footer(AT + 60, None)))
    return sections
