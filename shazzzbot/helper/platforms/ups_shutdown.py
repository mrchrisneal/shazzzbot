from __future__ import annotations

import errno
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

from ..files import trusted_open

CONFIG = Path("/boot/config/plugins/nut-dw/nut-dw.cfg")
MAX_BYTES = 65536
FIELDS = {"batt_level": "BATTERYLEVEL", "batt_timer": "RTVALUE", "sec_timer": "TIMEOUT"}
LINE = re.compile(r'^\s*(SHUTDOWN|BATTERYLEVEL|RTVALUE|TIMEOUT)\s*=\s*"([^"\r\n]*)"\s*$')
log = logging.getLogger("shazzzbot")
_outcome: str | None = None


def parse(text: str) -> dict[str, Any]:
    values = {}
    for line in text.splitlines():
        match = LINE.fullmatch(line)
        if match:
            name, value = match.groups()
            if name in values:
                return {}
            values[name] = value
    mode = values.get("SHUTDOWN", "")
    if mode not in FIELDS:
        return {}
    try:
        value = float(values.get(FIELDS[mode], ""))
    except ValueError:
        return {}
    return {"mode": mode, "value": value} if math.isfinite(value) and value >= 0 else {}


def _record(outcome: str, size: int = 0, cap: int = MAX_BYTES) -> None:
    global _outcome
    previous, _outcome = _outcome, outcome
    if previous == outcome:
        return
    if outcome == "missing":
        log.debug("ups shutdown threshold unavailable: missing")
    elif outcome == "ok":
        if previous is not None:
            log.info("ups shutdown threshold readable again")
    elif outcome == "too_large":
        log.warning("ups shutdown threshold unavailable: too_large (%d/%d bytes)", size, cap)
    else:
        log.warning("ups shutdown threshold unavailable: %s", outcome)


def read(path: Path = CONFIG, cap: int = MAX_BYTES) -> dict[str, Any]:
    cap = min(cap, MAX_BYTES)
    try:
        with trusted_open(path.parent, (path.name,)) as fd, os.fdopen(os.dup(fd), "rb") as stream:
            size = os.fstat(fd).st_size
            if size > cap:
                _record("too_large", size, cap)
                return {}
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            _record("too_large", len(raw), cap)
            return {}
        result = parse(raw.decode("utf-8"))
        _record("ok" if result else "rejected")
        return result
    except FileNotFoundError:
        outcome = "missing"
    except UnicodeDecodeError:
        outcome = "not_utf8"
    except OSError as error:
        outcome = "error:" + errno.errorcode.get(error.errno or 0, "UNKNOWN")
    except ValueError:
        outcome = "untrusted"
    _record(outcome)
    return {}
