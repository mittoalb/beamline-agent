"""machine_status: CPU / memory / GPU / disk / online state of the beamline
and analysis computers, from a running lamn server (LAN monitoring).

OPTIONAL: offered only when the `lamn` package is installed AND its server
answers. The server address comes from lamn itself (headless.server_url():
$LAMN_URL, "server_url" in ~/.lamn_config.json, else 127.0.0.1:8000).
Read-only: lamn never changes anything on the hosts.
"""

from __future__ import annotations

import time
from importlib.util import find_spec

INSTALLED = find_spec("lamn") is not None
DISK_WARN = 90.0          # percent: listed under "attention"
STALE_S = 300             # seconds without an answer before a machine is flagged
PROBE_S = 60              # cache of the "server answers" check
_state = {"probe": (0.0, None)}


def _headless():
    from lamn import headless
    return headless


def is_available() -> bool:
    if not INSTALLED:
        return False
    ts, val = _state["probe"]
    if time.time() - ts > PROBE_S:
        try:
            _headless().get_metrics(timeout=3)
            val = True
        except Exception:
            val = False
        _state["probe"] = (time.time(), val)
    return bool(val)


def _short(name: str) -> str:
    name = name or ""
    if name.replace(".", "").isdigit():       # an IP address: keep it whole
        return name
    return name.split(".")[0]


def _age_s(iso) -> float | None:
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(iso))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds()
    except (TypeError, ValueError):
        return None


def _gb(n) -> float | None:
    try:
        return round(float(n) / 1e9, 1)
    except (TypeError, ValueError):
        return None


def _row(ip, d) -> dict:
    specs = d.get("specs") or {}
    disks = specs.get("disks") or []
    return {
        "host": _short(d.get("host") or ip), "ip": ip,
        "status": d.get("_status") or ("stale" if d.get("_last_success") else "unknown"),
        "cpu_pct": d.get("cpu"), "mem_pct": d.get("memory"),
        "gpu_pct": d.get("gpu"), "gpu": specs.get("gpu"),
        "fullest_disk": max(
            ({"mount": k["mountpoint"], "pct": k.get("percent_used"),
              "free_gb": _gb(k.get("free"))} for k in disks),
            key=lambda k: k["pct"] or 0, default=None),
        "last_seen": d.get("_last_success"),
    }


def tool_machine_status(host: str = "") -> dict:
    if not INSTALLED:
        return {"error": "lamn is not installed on this machine"}
    h = _headless()
    try:
        raw = h.get_metrics(timeout=8)
    except Exception as ex:
        _state["probe"] = (time.time(), False)
        return {"error": f"lamn server {h.server_url()} not reachable: {ex}"}

    if host:
        q = host.lower()
        hits = {ip: d for ip, d in raw.items()
                if q in ip.lower() or q in (d.get("host") or "").lower()}
        if not hits:
            return {"error": f"no monitored machine matches {host!r}",
                    "monitored": sorted(_short(d.get("host") or ip) for ip, d in raw.items())}
        out = []
        for ip, d in hits.items():
            specs = d.get("specs") or {}
            r = _row(ip, d)
            r.update({
                "cpu_model": specs.get("cpu"),
                "ram_gb": _gb(specs.get("ram")),
                "os": specs.get("os"),
                "disks": [{"mount": k["mountpoint"], "pct": k.get("percent_used"),
                           "free_gb": _gb(k.get("free")), "size_gb": _gb(k.get("total"))}
                          for k in specs.get("disks") or []],
                "last_error": d.get("_last_error"),
            })
            r.pop("fullest_disk", None)
            out.append(r)
        return {"server": h.server_url(), "machines": out}

    rows = sorted((_row(ip, d) for ip, d in raw.items()), key=lambda r: r["host"])
    attention = []
    for ip, d in raw.items():
        name = _short(d.get("host") or ip)
        st = d.get("_status") or "unknown"
        age = _age_s(d.get("_last_success"))
        # one missed poll is normal; flag a machine only when it is offline
        # or has not answered for STALE_S
        if st not in ("online", "ok") and (st != "stale" or age is None or age > STALE_S):
            attention.append(f"{name}: {st}" + (f" ({d['_last_error']})" if d.get("_last_error") else ""))
        for k in (d.get("specs") or {}).get("disks") or []:
            if (k.get("percent_used") or 0) >= DISK_WARN:
                attention.append(f"{name}: disk {k['mountpoint']} {k['percent_used']}% full "
                                 f"({_gb(k.get('free'))} GB free)")
    return {"server": h.server_url(), "machines": rows, "attention": sorted(attention)}


TOOL = {
    "name": "machine_status",
    "description": (
        "Live status of the beamline and analysis computers (lamn monitoring): "
        "online/offline, CPU %, memory %, GPU model and load %, and disk space per "
        "mount. No argument: every machine plus an 'attention' list (offline "
        f"machines, disks >= {DISK_WARN:.0f}% full). host='tomo3' (any part of the "
        "name or IP): full detail for that machine. Use for 'which computer has "
        "a free GPU', 'is tomodata full', 'is gauss up', 'machine status'. Read-only."),
    "schema": {"type": "object", "properties": {
        "host": {"type": "string", "description": "Part of a machine name or IP (optional)"},
    }, "required": []},
    "func": tool_machine_status,
    "available": is_available,
}
