"""ask_local_model: hand cheap reading work to the local model.

The main (cloud) model passes file paths or text plus a precise question;
the files are read here, sent to the local model and only its short answer
comes back, so a 50 kB log costs the main model ~100 tokens instead of ~15k.
Good for extracting numbers, errors, status and short summaries; not for
review or decisions (small models invent things). Models such as gemma3
cannot call tools, so the local model is a helper, never the agent.

Offered only when a model is reachable (see config.py); if it stops
answering, the tool is hidden for DOWN_S seconds and the agent does the work
itself. Paths are limited to read_roots, text files only, and anything that
looks like a credential is refused: this tool is also offered over Slack,
where read_file is not.
"""

from __future__ import annotations

import os
import re
import time

from . import config

MAX_CHARS = 60000
DOWN_S = 300             # hide the tool this long after a failure
PROBE_S = 60             # cache of the "is a model there" probe

_SECRET = re.compile(r"(key|token|secret|passw|credential|\.login|\.ssh|"
                     r"\.netrc|\.env\b|slack_bridge\.json|agent_settings)", re.I)
_state = {"down_until": 0.0, "probe": (0.0, None)}


def is_available() -> bool:
    if time.time() < _state["down_until"]:
        return False
    ts, val = _state["probe"]
    if time.time() - ts > PROBE_S:
        val = config.load() is not None
        _state["probe"] = (time.time(), val)
    return bool(val)


def _mark_down():
    _state["down_until"] = time.time() + DOWN_S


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


def tool_ask_local_model(question: str, paths=None, text: str = "") -> dict:
    if not question:
        return {"error": "question is required"}
    c = config.load()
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
    url, err = config.base_url(c)
    cl = config.client(url) if url else None
    model = config.pick_model(c, cl) if cl else None
    if err or not model:
        _mark_down()
        return {"error": (err or "no model installed") + f"; local model disabled "
                f"for {DOWN_S // 60} min, do the task yourself"}
    prompt = ("Answer the question using only the input below. Be brief and exact; "
              "quote numbers as written. If the input does not contain the answer, "
              "say so.\n\nQuestion: " + question + "\n\n--- input ---\n" + "\n".join(parts))
    t0 = time.time()
    try:
        answer = cl.generate(model=model, prompt=prompt,
                             options={"temperature": 0.1, "num_ctx": 32768}).response.strip()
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
