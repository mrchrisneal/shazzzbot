from __future__ import annotations

import os
import re

_JOB = re.compile(r"^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+(.+)$")

_SCRIPT = re.compile(r"/user\.scripts/scripts/([^/]+)/script")

_RUNPARTS = re.compile(r"run-parts\s+/etc/cron\.(hourly|daily|weekly|monthly)")


def _name(comment: str, cmd: str) -> str:
    if m := _SCRIPT.search(cmd):
        return m.group(1)
    c = re.sub(r"^(Generated|Job for)\s+", "", comment.lstrip("#").strip())
    c = re.sub(r"\s*(schedule|cron settings)?\s*:?\s*$", "", c)
    if c:
        return c[:1].upper() + c[1:]
    words = cmd.split()
    return os.path.basename(next((w for w in words if "/" in w), words[0]))


def parse_cron(text: str) -> tuple[list[dict], dict[str, str]]:
    """(jobs, run-parts schedules). A job takes its name from the comment line right above it."""
    jobs, runparts, comment = [], {}, ""
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#"):
            comment = line
            continue
        m = _JOB.match(line)
        if m and not line.startswith("@"):
            cron, cmd = m.groups()
            if r := _RUNPARTS.search(cmd):
                runparts[r.group(1)] = cron
            else:
                jobs.append({"name": _name(comment, cmd), "cron": cron})
        comment = ""
    return jobs, runparts
