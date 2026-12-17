"""ask_local_model: hand cheap reading work to a local Ollama model.

The main (cloud) model passes file paths or text plus a precise question;
the files are read here, sent to the local model and only its short answer
comes back, so a 50 kB log costs the main model ~100 tokens instead of ~15k.
Good for extracting numbers, errors, status and short summaries; not for
review or decisions (small models invent things). Models such as gemma3
cannot call tools, so the local model is a helper, never the agent.

OPTIONAL and auto-detected; the tool exists only when a model is reachable:
  - Ollama on this machine (127.0.0.1:11434) is used without any config;
  - a model on another machine (e.g. the GPU host) is configured in
    ~/.pystream/local_model.json:
        {"host": "gpuhost", "port": 11434, "model": "gemma3:27b",
         "dir": "/path/to/ollama",      # optional: <dir>/ollama_ctl.sh start
         "read_roots": ["/data", "~/logs"]}
    and reached through an ssh tunnel localhost:<port+1> -> host:<port>;
  - {"enabled": false} turns it off.
If the model stops answering, the tool is hidden for DOWN_S seconds and the
agent does the work itself.

Paths are limited to read_roots (default: ~/logs and ~/.pystream), text
files only, and anything that looks like a credential is refused: this tool
is also offered over Slack, where read_file is not.

Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.request

PYSTREAM_HOME = os.path.expanduser("~/.pystream")
CONFIG_FILE = os.path.join(PYSTREAM_HOME, "local_model.json")
DEFAULT_PORT = 11434
DEFAULT_ROOTS = ("~/logs", "~/.pystream")
MAX_CHARS = 60000
DOWN_S = 300             # hide the tool this long after a failure
PROBE_S = 60             # cache of the "is a model there" probe

_SECRET = re.compile(r"(key|token|secret|passw|credential|\.login|\.ssh|"
                     r"\.netrc|\.env\b|slack_bridge\.json|agent_settings)", re.I)
_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
_state = {"down_until": 0.0, "probe": (0.0, None)}


# ── configuration / discovery ───────────────────────────────────────────

def _cfg() -> dict | None:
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
    c.setdefault("read_roots", list(DEFAULT_ROOTS))
    if not c.get("host"):
        # no config: use an Ollama that is already running on this machine
        if not _alive(f"http://127.0.0.1:{int(c['port'])}"):
            return None
        c["host"] = socket.gethostname().split(".")[0]
    return c


def _is_local(c) -> bool:
    h = c["host"].split("@")[-1].split(".")[0]
    return h in ("localhost", "127", socket.gethostname().split(".")[0])


def is_available() -> bool:
    if time.time() < _state["down_until"]:
        return False
    ts, val = _state["probe"]
    if time.time() - ts > PROBE_S:
        val = _cfg() is not None
        _state["probe"] = (time.time(), val)
    return bool(val)


def _mark_down():
    _state["down_until"] = time.time() + DOWN_S


# ── transport ───────────────────────────────────────────────────────────

def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _alive(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/version", timeout=3):
            return True
    except Exception:
        return False


def _base_url(c) -> tuple:
    """(url, None) for a reachable Ollama, else (None, error)."""
    port, host = int(c["port"]), c["host"]
    local = _is_local(c)
    if local:
        url = f"http://127.0.0.1:{port}"
    else:
        url = f"http://127.0.0.1:{port + 1}"
        if not _port_open(port + 1):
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
                if _port_open(port + 1):
                    break
                time.sleep(0.5)
    if _alive(url):
        return url, None
    ctl = os.path.join(c["dir"], "ollama_ctl.sh") if c["dir"] else ""
    if ctl:                                   # server down: try to start it
        cmd = ["bash", ctl, "start"] if local else _SSH + [host, "bash", ctl, "start"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except Exception:
            pass
        if _alive(url):
            return url, None
    return None, f"local model server on {host} is not running"


def _model(c, url) -> str | None:
    if c.get("model"):
        return c["model"]
    try:                                       # first installed model
        with urllib.request.urlopen(url + "/api/tags", timeout=5) as r:
            models = json.load(r).get("models") or []
        return models[0]["name"] if models else None
    except Exception:
        return None


# ── file access ─────────────────────────────────────────────────────────

def _check_path(path, roots) -> tuple:
    if not path or not isinstance(path, str):
        return None, "empty path"
    real = os.path.realpath(os.path.expanduser(path))
    if _SECRET.search(real):
        return None, "refused: looks like a credential file"
    ok_roots = [os.path.realpath(os.path.expanduser(r)) for r in roots]
    if not any(os.path.commonpath([real, r]) == r for r in ok_roots if os.path.exists(r)):
        return None, "outside the readable folders " + ", ".join(roots)
    if not os.path.isfile(real):
        return None, "not a file"
    return real, None


def _read_tail(path: str, budget: int) -> str:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - budget))
        raw = f.read()
    if b"\0" in raw[:4096]:
        raise ValueError("binary file")
    cut = f", last {budget} chars" if size > budget else ""
    return f"=== {path} ({size} bytes{cut}) ===\n" + raw.decode("utf-8", "replace")


# ── the tool ────────────────────────────────────────────────────────────

def tool_ask_local_model(question: str, paths=None, text: str = "") -> dict:
    if not question:
        return {"error": "question is required"}
    c = _cfg()
    if c is None:
        return {"error": "no local model on this installation; do the task yourself"}
    paths = [paths] if isinstance(paths, str) else list(paths or [])[:10]
    parts, skipped = [], {}
    budget = MAX_CHARS // max(1, len(paths)) if paths else 0
    for p in paths:
        real, err = _check_path(p, c["read_roots"])
        if err:
            skipped[p] = err
            continue
        try:
            parts.append(_read_tail(real, budget))
        except (OSError, ValueError) as ex:
            skipped[p] = str(ex)
    if text:
        parts.append(str(text)[-MAX_CHARS:])
    if not parts:
        return {"error": "nothing to read", "skipped": skipped}
    url, err = _base_url(c)
    model = _model(c, url) if url else None
    if err or not model:
        _mark_down()
        return {"error": (err or "no model installed") + f"; local model disabled "
                f"for {DOWN_S // 60} min, do the task yourself"}
    prompt = ("Answer the question using only the input below. Be brief and exact; "
              "quote numbers as written. If the input does not contain the answer, "
              "say so.\n\nQuestion: " + question + "\n\n--- input ---\n" + "\n".join(parts))
    body = {"model": model, "prompt": prompt, "stream": False,
            "options": {"temperature": 0.1, "num_ctx": 32768}}
    t0 = time.time()
    try:
        req = urllib.request.Request(url + "/api/generate", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            answer = json.load(r)["response"].strip()
    except Exception as ex:
        _mark_down()
        return {"error": f"local model call failed: {ex}; disabled for "
                         f"{DOWN_S // 60} min, do the task yourself"}
    out = {"answer": answer, "model": model, "seconds": round(time.time() - t0, 1),
           "note": "local model answer; verify key numbers before acting on them"}
    if skipped:
        out["skipped"] = skipped
    return out


TOOL = {
    "name": "ask_local_model",
    "description": (
        "Hand simple reading work to the local model (no cloud tokens) and get "
        "back only its short answer. Use it INSTEAD of reading long logs/text "
        "yourself: pass file paths (log and data folders) or text, and a precise "
        "question, e.g. 'list every ERROR line and the final status'. Reads the "
        f"last {MAX_CHARS} characters, text files only. Good for extracting "
        "numbers, errors, status, short summaries or rewording. Not for code "
        "review, correctness judgements or decisions (it can invent things); "
        "check key numbers before acting. First call may take ~30 s to load."),
    "schema": {"type": "object", "properties": {
        "question": {"type": "string"},
        "paths": {"type": "array", "items": {"type": "string"},
                  "description": "Absolute file paths (max 10)"},
        "text": {"type": "string", "description": "Text to use instead of / besides files"},
    }, "required": ["question"]},
    "func": tool_ask_local_model,
    "available": is_available,
    "prompt": (
        "SAVE TOKENS: a local model works for you through ask_local_model. Give "
        "it the simple reading jobs (long logs, job output, long text: pull out "
        "errors, numbers, status, a short summary) and pass file paths rather "
        "than reading big files yourself. Keep judgement, decisions and anything "
        "you will act on for yourself, and spot-check numbers it returns before "
        "acting on them. If it reports an error, just do the task yourself."),
}
