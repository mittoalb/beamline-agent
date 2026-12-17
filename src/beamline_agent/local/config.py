"""Where the local model is and how to reach it.

~/.pystream/local_model.json (optional):
    {"host": "gpuhost",            # omit: use an Ollama running on this machine
     "port": 11434,
     "model": "gemma3:27b",        # omit: first model the server has
     "dir": "/path/to/ollama",     # optional: <dir>/ollama_ctl.sh start
     "read_roots": ["/data", "~/logs"],   # folders ask_local_model may read
     "enabled": true}

Ollama normally listens on the loopback of the GPU host only. From any other
machine an ssh tunnel localhost:<port+1> -> host:<port> is opened on demand
(BatchMode: needs key-based ssh to the host).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request

PYSTREAM_HOME = os.path.expanduser("~/.pystream")
CONFIG_FILE = os.path.join(PYSTREAM_HOME, "local_model.json")
DEFAULT_PORT = 11434
DEFAULT_ROOTS = ("~/logs", "~/.pystream")
_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


def load() -> dict | None:
    """Effective settings, or None when no local model is configured/found."""
    try:
        with open(CONFIG_FILE) as f:
            c = json.load(f)
    except FileNotFoundError:
        c = {}
    except (OSError, ValueError):
        return None
    if c.get("enabled") is False:
        return None
    c.setdefault("port", DEFAULT_PORT)
    c.setdefault("dir", "")
    c.setdefault("model", "")
    c.setdefault("read_roots", list(DEFAULT_ROOTS))
    if not c.get("host"):
        # no config: use an Ollama that is already running on this machine
        if not alive(f"http://127.0.0.1:{int(c['port'])}"):
            return None
        c["host"] = socket.gethostname().split(".")[0]
    return c


def is_local(c) -> bool:
    h = c["host"].split("@")[-1].split(".")[0]
    return h in ("localhost", "127", socket.gethostname().split(".")[0])


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def alive(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/version", timeout=3):
            return True
    except Exception:
        return False


def base_url(c, start: bool = True) -> tuple:
    """(url, None) for a reachable Ollama, else (None, error). Opens the ssh
    tunnel if needed and, with start=True and a configured dir, starts the
    server through <dir>/ollama_ctl.sh."""
    port, host = int(c["port"]), c["host"]
    local = is_local(c)
    if local:
        url = f"http://127.0.0.1:{port}"
    else:
        url = f"http://127.0.0.1:{port + 1}"
        if not port_open(port + 1):
            try:
                r = subprocess.run(
                    _SSH + ["-f", "-N", "-o", "ExitOnForwardFailure=yes",
                            "-o", "ServerAliveInterval=30",
                            "-L", f"127.0.0.1:{port + 1}:127.0.0.1:{port}", host],
                    capture_output=True, text=True, timeout=20)
            except Exception as ex:
                return None, f"cannot open the ssh tunnel to {host}: {ex}"
            if r.returncode != 0:
                return None, f"cannot open the ssh tunnel to {host}: {r.stderr.strip()[-300:]}"
            for _ in range(10):
                if port_open(port + 1):
                    break
                time.sleep(0.5)
    if alive(url):
        return url, None
    ctl = os.path.join(c["dir"], "ollama_ctl.sh") if c["dir"] else ""
    if start and ctl:
        cmd = ["bash", ctl, "start"] if local else _SSH + [host, "bash", ctl, "start"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except Exception:
            pass
        if alive(url):
            return url, None
    return None, f"local model server on {host} is not running"


def client(url: str, timeout: float = 600):
    import ollama
    return ollama.Client(host=url, timeout=timeout)


def pick_model(c, cl) -> str | None:
    if c.get("model"):
        return c["model"]
    try:
        models = cl.list().models
        return models[0].model if models else None
    except Exception:
        return None
