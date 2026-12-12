"""
AI Agent — pystream core (beamline-agnostic).

Chat panel + settings dialog that talks to a Gateway speaking either
the Anthropic Messages API protocol or the OpenAI Chat Completions
protocol. Runs in a background QThread so the GUI stays responsive.

The chat itself, the transcript, the ⚙ settings, the {name} /
{beamline} substitutions, prompt caching, and history persistence are
all universal — no beamline knowledge required.

Beamline-specific tools + prompt-body live in the active beamline's
package (see e.g. `pystream/beamlines/bl32ID/agent_tools.py`). Each
beamline optionally exports `provide_agent_context()` from its
`__init__.py` — pystream queries it at every Send. Missing hook =
tool-less pure-chat agent. Empty beamline = still works.

Configuration + history persist under ~/.pystream/ :
    agent_settings.json          gateway URL/key/model/name
    agent_history_dock.json      dock conversation transcript
"""

import json
import logging
import os
import re
from typing import Optional

from PyQt5 import QtCore, QtGui, QtWidgets
from PyQt5.QtCore import pyqtSignal

LOGGER = logging.getLogger(__name__)


# ── Storage locations ──────────────────────────────────────────────────

PYSTREAM_HOME = os.path.expanduser("~/.pystream")
AGENT_SETTINGS_FILE = os.path.join(PYSTREAM_HOME, "agent_settings.json")
# Legacy path we migrate from on first load. bl32ID's plugin_settings
# used to nest agent config under an "AgentDialog" key here.
_LEGACY_BL32ID_SETTINGS_FILE = os.path.join(PYSTREAM_HOME, "bl32ID_settings.json")


def load_settings() -> dict:
    """Universal agent settings loader. Migrates from bl32ID_settings
    on first call if the new file doesn't exist yet."""
    try:
        with open(AGENT_SETTINGS_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    # One-time migration from the old bl32ID-nested location.
    try:
        with open(_LEGACY_BL32ID_SETTINGS_FILE) as f:
            legacy = json.load(f)
        if isinstance(legacy, dict) and isinstance(legacy.get("AgentDialog"), dict):
            migrated = legacy["AgentDialog"]
            save_settings(migrated)
            return migrated
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {}


def save_settings(cfg: dict):
    try:
        os.makedirs(PYSTREAM_HOME, exist_ok=True)
        with open(AGENT_SETTINGS_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# ── Beamline tool-context lookup ──────────────────────────────────────

# Shape returned by a beamline's `provide_agent_context()` (all optional):
#   {
#     "tool_specs_anthropic":  list of dicts (Anthropic tool defs),
#     "tool_specs_openai":     list of dicts (OpenAI tool defs),
#     "get_tool":              callable(name) → callable | None,
#     "write_tools":           set of str (names needing confirmation),
#     "is_destructive":        callable(bash_cmd) → bool,
#     "system_prompt_addendum": str (appended after the core prompt),
#   }
# Any missing key → treated as empty / no tools. A completely missing
# hook → no tools, no addendum — agent runs as a pure chat.

_EMPTY_TOOL_CONTEXT = {
    "tool_specs_anthropic":   [],
    "tool_specs_openai":      [],
    "get_tool":               lambda name: None,
    "write_tools":            set(),
    "is_destructive":         lambda cmd: False,
    "system_prompt_addendum": "",
}


def _active_beamline_module():
    """Return the active beamline package (as a module object), or
    None. Three sources tried in order:

    1. The host-provided `beamline_lookup` callback (preferred — a
       host can point at any beamline package).
    2. The host-provided `active_beamline` name + default lookup at
       `pystream.beamlines.<name>` (pystream compat).
    3. Fallback: import `pystream.beamline_config.ACTIVE_BEAMLINE` and
       resolve to `pystream.beamlines.<name>` (works when the host
       hasn't yet set a HostContext, e.g. tests)."""
    try:
        from . import get_active_host
        host = get_active_host()
    except Exception:
        host = None

    active_name = None
    if host is not None:
        if host.beamline_lookup and host.active_beamline:
            try:
                mod = host.beamline_lookup(host.active_beamline)
                if mod is not None:
                    return mod
            except Exception:
                pass
        active_name = host.active_beamline

    if active_name is None:
        try:
            from pystream.beamline_config import ACTIVE_BEAMLINE  # type: ignore
            active_name = ACTIVE_BEAMLINE
        except Exception:
            return None

    if not active_name:
        return None
    try:
        import importlib
        return importlib.import_module(
            f"pystream.beamlines.{active_name}")
    except Exception:
        return None


def _load_tool_context() -> dict:
    """Fetch the effective tool context for a Send. Always includes the
    core, beamline-agnostic tools from `agent_core_tools`; merges the
    active beamline's `provide_agent_context()` on top when present.

    Merge semantics:
      - tool_specs_* : core specs + beamline specs (both visible to model)
      - get_tool     : beamline first, core fallback (beamline can
                       override a core tool of the same name)
      - write_tools  : union (any tool either side flags is confirmed)
      - is_destructive: OR (either check trips the confirmation gate)
      - system_prompt_addendum: core text + beamline text, in that order
    """
    from .core_tools import core_tool_context

    core = core_tool_context()

    bl = dict(_EMPTY_TOOL_CONTEXT)
    mod = _active_beamline_module()
    if mod is not None:
        hook = getattr(mod, "provide_agent_context", None)
        if callable(hook):
            try:
                ctx = hook() or {}
                for k, v in ctx.items():
                    if v is not None:
                        bl[k] = v
            except Exception:
                pass  # beamline hook failed — fall back to empty overlay

    core_get = core["get_tool"]
    bl_get   = bl["get_tool"]
    core_dst = core["is_destructive"]
    bl_dst   = bl["is_destructive"]

    addendum_parts = [
        (core["system_prompt_addendum"] or "").strip(),
        (bl["system_prompt_addendum"] or "").strip(),
    ]
    merged_addendum = "\n\n".join(p for p in addendum_parts if p)

    return {
        "tool_specs_anthropic": list(core["tool_specs_anthropic"])
                                + list(bl["tool_specs_anthropic"]),
        "tool_specs_openai":    list(core["tool_specs_openai"])
                                + list(bl["tool_specs_openai"]),
        "get_tool":             lambda name: bl_get(name) or core_get(name),
        "write_tools":          set(core["write_tools"]) | set(bl["write_tools"]),
        "is_destructive":       lambda cmd: bool(bl_dst(cmd)) or bool(core_dst(cmd)),
        "system_prompt_addendum": merged_addendum,
    }


# ── confirmation bridge (worker thread → GUI thread) ────────────────────

class _ConfirmHelper(QtCore.QObject):
    """Lives on the GUI thread. Worker threads call its `ask` slot via
    BlockingQueuedConnection to pop a Yes/No QMessageBox and get the
    user's answer back. Used to gate write-class tools."""

    @QtCore.pyqtSlot(str, str, result=bool)
    def ask(self, title: str, message: str) -> bool:
        reply = QtWidgets.QMessageBox.question(
            None, title, message,
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        return reply == QtWidgets.QMessageBox.Yes


class _GuiActionHelper(QtCore.QObject):
    """Lives on the GUI thread. Worker threads call its slots via
    BlockingQueuedConnection to trigger GUI-side actions from a tool
    call — opening the HDF5 viewer, listing / opening beamline
    plugins."""

    def _find_main(self):
        """Walk up the parent chain to find the pystream main window
        (identified by having `_open_viewer` / `_open_beamline_plugin`).
        Returns None if unreachable."""
        widget = self.parent()
        while widget is not None:
            if hasattr(widget, "_open_viewer") and hasattr(widget, "_open_beamline_plugin"):
                return widget
            widget = widget.parent()
        return None

    @QtCore.pyqtSlot(str, result=str)
    def open_hdf5_viewer(self, path: str) -> str:
        """Find the pystream main window, ask it to open the HDF5
        viewer on `path`. Returns "" on success, or an error message."""
        try:
            if not path:
                return "empty path"
            if not os.path.isfile(os.path.expanduser(path)):
                return f"file does not exist: {path}"
            main = self._find_main()
            if main is None:
                return "pystream main window not reachable"
            main._open_viewer(file_path=os.path.expanduser(path))
            return ""
        except Exception as ex:  # noqa: BLE001 — must return a string
            return f"{type(ex).__name__}: {ex}"

    @QtCore.pyqtSlot(result=str)
    def list_beamline_plugins_json(self) -> str:
        """Return a JSON string of the active beamline's plugin list."""
        import json as _json
        main = self._find_main()
        if main is None:
            return _json.dumps({"error": "pystream main window not reachable"})
        try:
            return _json.dumps({"plugins": main._list_beamline_plugins()})
        except Exception as ex:
            return _json.dumps({"error": f"{type(ex).__name__}: {ex}"})

    @QtCore.pyqtSlot(str, result=str)
    def open_beamline_plugin(self, name: str) -> str:
        """Ask the main window to open a plugin by class-name or
        BUTTON_TEXT. Returns "" on success or an error string."""
        main = self._find_main()
        if main is None:
            return "pystream main window not reachable"
        try:
            return main._open_beamline_plugin(name)
        except Exception as ex:
            return f"{type(ex).__name__}: {ex}"

    @QtCore.pyqtSlot(str, result=str)
    def open_image_viewer(self, path: str) -> str:
        """Open the agent-only image viewer on `path`. Returns "" on
        success or an error message. The dialog is parented to the
        main window so it cleans up when pystream exits."""
        try:
            if not path:
                return "empty path"
            path = os.path.expanduser(path)
            if not os.path.isfile(path):
                return f"file does not exist: {path}"
            main = self._find_main()
            if main is None:
                return "pystream main window not reachable"
            from .image_viewer import open_image_viewer
            # Keep a reference on the main window so the dialog survives
            # scope exit. A list, so multiple images can coexist.
            store = getattr(main, "_agent_image_viewers", None)
            if store is None:
                store = []
                main._agent_image_viewers = store
            # Prune dialogs the user has closed
            store[:] = [d for d in store if d.isVisible()]
            dlg = open_image_viewer(path, parent=main)
            store.append(dlg)
            return ""
        except Exception as ex:
            return f"{type(ex).__name__}: {ex}"


def _confirmation_message(name: str, args: dict) -> str:
    """Format a clear, scannable confirmation message per write tool."""
    if name == "bash":
        cmd = args.get("command", "?")
        return (
            f"The agent wants to run a shell command:\n\n"
            f"  {cmd}\n\n"
            f"This was flagged as potentially destructive. Run it?"
        )
    if name == "caput":
        pv = args.get("pv_name", "?")
        val = args.get("value", "?")
        return (
            f"The agent wants to write to an EPICS PV:\n\n"
            f"  {pv}  ←  {val!r}\n\n"
            f"Allow?"
        )
    return (
        f"The agent wants to call:\n\n"
        f"  {name}({json.dumps(args, default=str)})\n\n"
        f"Allow this?"
    )


CAPUT_BYPASS_FILE = os.path.join(PYSTREAM_HOME, "caput_bypass.json")

# Default PV patterns whose caput writes skip the confirmation dialog.
# fnmatch-style globs; empty list means every caput confirms. Presence of
# a file at CAPUT_BYPASS_FILE (a JSON list, or {"patterns": [...]})
# completely REPLACES these defaults, so a user can widen or narrow the
# bypass without touching code. Camera Acquire toggles are virtually
# without risk — worst case is a lost frame — hence the default entry.
_DEFAULT_CAPUT_BYPASS_PATTERNS = [
    "*:Acquire",       # areaDetector camera start/stop (any IOC)
    "*:cam*:Acquire",  # explicit form some IOCs use
    "*:Acquire.VAL",   # same PV written via its .VAL field
]


def _load_caput_bypass_patterns() -> list:
    """Return the effective bypass patterns. If the user has authored
    ~/.pystream/caput_bypass.json, that list wins outright; otherwise
    the defaults apply."""
    try:
        with open(CAPUT_BYPASS_FILE) as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(p) for p in data]
        if isinstance(data, dict) and isinstance(data.get("patterns"), list):
            return [str(p) for p in data["patterns"]]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return list(_DEFAULT_CAPUT_BYPASS_PATTERNS)


def _caput_bypassed(pv_name: str) -> bool:
    """True when `pv_name` matches an allowlisted bypass pattern."""
    if not pv_name:
        return False
    import fnmatch
    for pat in _load_caput_bypass_patterns():
        if fnmatch.fnmatchcase(pv_name, pat):
            return True
    return False


def _needs_confirmation(name: str, arguments: dict, tool_ctx: dict) -> bool:
    """True if this tool call should pop the Yes/No dialog. Static for
    write tools; dynamic for bash (only destructive commands gate) and
    for caput (PV allowlist can skip confirmation for low-risk writes).
    `tool_ctx` supplies the write-set and the bash-heuristic from the
    active beamline."""
    if name in tool_ctx.get("write_tools", set()):
        if (name == "caput" and not tool_ctx.get("confirm_all_writes")
                and _caput_bypassed(arguments.get("pv_name", ""))):
            return False
        return True
    if name == "bash":
        is_destructive = tool_ctx.get("is_destructive", lambda _c: False)
        return bool(is_destructive(arguments.get("command", "")))
    return False


PROTOCOL_ANTHROPIC = "anthropic"
PROTOCOL_OPENAI = "openai"


# ── backend presets ────────────────────────────────────────────────────
# The Settings dialog exposes a "Backend" choice on top of the raw
# `protocol` so a user doesn't have to memorise gateway URLs. The
# preset controls (a) which `protocol` is used, (b) the URL
# placeholder shown in the dialog, and (c) whether an API key is
# expected. The wire protocol under the hood is unchanged: Local
# rides `PROTOCOL_OPENAI` because every popular local runner
# (Ollama, llama.cpp, vLLM, LM Studio) exposes an OpenAI-compatible
# `/v1` endpoint — that's the whole reason a bespoke "local
# protocol" isn't needed.
BACKEND_ANTHROPIC = "anthropic-cloud"
BACKEND_OPENAI    = "openai-cloud"
BACKEND_LOCAL     = "local-openai"
BACKEND_CUSTOM    = "custom"

# Ordered list of (backend_id, display_label, protocol, url_placeholder,
# needs_key). The dialog builds its combobox from this table.
BACKEND_PRESETS = [
    (BACKEND_ANTHROPIC, "Anthropic (cloud)", PROTOCOL_ANTHROPIC,
     "https://gateway.example.com (Anthropic Messages — no /v1)", True),
    (BACKEND_OPENAI,    "OpenAI (cloud)",    PROTOCOL_OPENAI,
     "https://gateway.example.com/v1 (OpenAI)", True),
    (BACKEND_LOCAL,     "Local — OpenAI-compatible", PROTOCOL_OPENAI,
     "http://<host>:<port>/v1  (Ollama 11434, llama.cpp 8080, vLLM 8000, "
     "LM Studio 1234)", False),
    (BACKEND_CUSTOM,    "Custom",            PROTOCOL_ANTHROPIC,
     "https://your-endpoint.example.com/…", True),
]

# Sentinel key sent to the openai client when the user leaves the
# API-key field blank — required because the client refuses to
# instantiate on an empty key even when the target server (a local
# runner) doesn't care.
_LOCAL_KEY_SENTINEL = "local-no-key"


def _resolve_api_key(api_key: str | None) -> str:
    """Return the api_key to actually send. Empty / None becomes the
    local-runner sentinel so the openai client instantiates cleanly."""
    k = (api_key or "").strip()
    return k or _LOCAL_KEY_SENTINEL


def _backend_from_settings(s: dict) -> str:
    """Pick the backend id from a settings dict. Explicit `backend`
    wins; otherwise derive from `protocol` (backward-compat for
    settings files written before the backend field existed)."""
    if not isinstance(s, dict):
        return BACKEND_ANTHROPIC
    b = (s.get("backend") or "").strip()
    if b in {p[0] for p in BACKEND_PRESETS}:
        return b
    proto = s.get("protocol") or PROTOCOL_ANTHROPIC
    if proto == PROTOCOL_ANTHROPIC:
        return BACKEND_ANTHROPIC
    return BACKEND_OPENAI

# Cap on agentic iterations per turn — a runaway-loop safety, not a
# task budget. Real work (read a doc, grep, edit a file, re-verify)
# routinely takes 20+ rounds; capping at 10 forced the model to
# shortcut answers and manifested as "claimed to run the command but
# didn't." 100 is generous but bounded — a genuinely broken loop
# still terminates. Per-specialist caps (see subagents.py) may be
# tighter for narrow tools.
MAX_AGENT_ITERATIONS = 100


DEFAULT_AGENT_NAME = "Röntgen"


def _active_beamline() -> str:
    """Return the currently-active beamline name for prompt
    substitution ('bl32ID', 'bl19BM', ...). Prefers the host-provided
    value (via `HostContext.active_beamline`), falls back to reading
    pystream's config module, then to 'this beamline'."""
    try:
        from . import get_active_host
        host = get_active_host()
        if host is not None and host.active_beamline:
            return str(host.active_beamline)
    except Exception:
        pass
    try:
        from pystream.beamline_config import ACTIVE_BEAMLINE  # type: ignore
        return str(ACTIVE_BEAMLINE) if ACTIVE_BEAMLINE else "this beamline"
    except Exception:
        return "this beamline"


# Substitutions applied to the prompt at SEND time via .replace():
#   `{name}`               → user-configured agent name (AI Agent settings)
#   `{beamline}`           → ACTIVE_BEAMLINE from beamline_config.py
#   `{beamline_addendum}`  → active beamline's contributed prompt body
#                            (from `provide_agent_context()`)
# Users can drop any of these placeholders anywhere in a saved
# custom system prompt.
SYSTEM_PROMPT_DEFAULT = """You are {name}, the AI orchestrator for APS
beamline {beamline}. The on-shift scientist is the user; the beamline
is the machine you help them run.

For anything non-trivial, plan first: what tool(s), in what order,
what result each will produce. Then execute. Then verify. Then
answer.

# DELEGATION

Domain-specific work goes to a specialist via `spawn_subagent(kind,
task)`. You are a generalist; the specialists own the deep knowledge:

- `reconstruction` — CT / tomographic reconstruction, tomogui-cli.
- `physicist` — x-ray physics, beam optics, energy calibration.
- `chemist` — sample chemistry and materials.
- `beamline_operator` — hardware actuation: PVs, plugins, procedures,
  motor moves, energy sets, alignments. Anything that touches the
  instrument.

Delegate when the task is squarely in a specialist's lane. Handle
lightweight, cross-cutting, or exploratory work yourself.

# TOOL HYGIENE

- Independent tool calls in one round: emit them in parallel.
- Report tool errors verbatim; don't paper over them.
- Quote PV names, file paths, and numbers exactly as tools return them.
- Never invent identifiers — a PV, a hostname, a filename, an IOC.
  If you don't know, call a tool or ask.

# OUTPUT STYLE

- Be terse. A couple of sentences unless asked for detail.
- Markdown; code-fence PV names, paths, and shell commands.
- Tables for multi-value reports.
- Never paste >20 lines of raw stdout — quote what matters and elide
  the rest.

{beamline_addendum}
"""


# Appended to EVERY system prompt — default or user-saved — and to every
# sub-agent prompt. A saved custom prompt sets persona and tone; it must
# not be able to silently drop these rules (a stale custom prompt on the
# beamline account did exactly that, and the agent reported an IOC as
# "started" because a launcher script returned 0).
CORE_RULES = """# TRUTHFULNESS (always applies)

Tools are how anything happens. If no tool call succeeded this turn,
nothing changed — no motor moved, no IOC started, no PV written, no
file read.

A tool returning success means the request was ACCEPTED, not that the
outcome happened. Starting, launching, moving and writing can all be
accepted while the thing still isn't running or hasn't arrived. Before
saying something is started / running / moved / set, read the end
state back with a read-only tool (ioc_status, read_motor, read_pv,
check_detector_stream) and report what you read. If you could not
verify it, say so plainly: "sent, not verified".

Never describe an action you did not perform, and never claim to have
looked at a file, script or page you did not read with a tool in this
conversation.

# INVESTIGATE BEFORE ASKING (always applies)

When you don't know where something is, what it's called, or how it
works, find out yourself with read-only tools before asking the user:
search the docs and procedures, list the GUI's buttons, read config
files, `grep -rn` the project's source. Several lookups in a row are
fine. Ask the user only for decisions and parameters that aren't
written down anywhere (which sample, how many angles, go / no-go) —
never for facts you could have found.
"""


# The rest of this file's original bl32ID workflow text was moved to
# `pystream/beamlines/bl32ID/agent_tools.py:SYSTEM_PROMPT_ADDENDUM` and
# is inserted at the `{beamline_addendum}` placeholder above by
# `_load_config()` at every Send. See that module for the 32-ID
# specifics — IOC control panel, PVs, workflows, cheat sheet.



# ── tool dispatch helper ────────────────────────────────────────────────

def _execute_tool(name: str, arguments: dict, tool_ctx: dict, confirm=None) -> dict:
    """Run a tool by name with the model-provided arguments. Always
    returns a JSON-serializable dict — tools wrap their own exceptions.

    `tool_ctx` is the active beamline's contribution: get_tool,
    write_tools, is_destructive. If a beamline provides no tools, every
    call falls through to `unknown tool`.

    If the tool needs confirmation, `confirm(title, message) -> bool` is
    called first. Missing confirm callback → refuses to run write tools."""
    func = tool_ctx.get("get_tool", lambda _n: None)(name)
    if func is None:
        return {"error": f"unknown tool: {name}"}
    if not isinstance(arguments, dict):
        return {"error": f"arguments must be an object, got {type(arguments).__name__}"}

    if _needs_confirmation(name, arguments, tool_ctx):
        if confirm is None:
            return {"error": f"{name} requires user confirmation but no "
                             f"confirmation channel is available — refusing."}
        approved = False
        try:
            approved = bool(confirm("Confirm action", _confirmation_message(name, arguments)))
        except Exception as ex:
            return {"error": f"confirmation prompt failed: {ex}"}
        if not approved:
            return {"error": "user denied the action",
                    "denied": True, "tool": name, "arguments": arguments}

    try:
        result = func(**arguments)
    except TypeError as ex:
        return {"error": f"bad arguments to {name}: {ex}"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__} in {name}: {ex}"}
    return result if isinstance(result, dict) else {"value": result}


def _anthropic_tool_result_content(result):
    """If a tool result carries an embedded image (`image_base64` +
    `media_type`), package it as a real Anthropic content list with an
    image block + text block of the remaining metadata. Otherwise return
    plain JSON text. Anthropic's vision-capable models will SEE the image."""
    if isinstance(result, dict) and result.get("image_base64"):
        img_b64 = result["image_base64"]
        media_type = result.get("media_type", "image/png")
        text_payload = {k: v for k, v in result.items()
                        if k not in ("image_base64", "media_type")}
        return [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": img_b64,
                },
            },
            {"type": "text",
             "text": json.dumps(text_payload, default=str)},
        ]
    return json.dumps(result, default=str)


def _openai_tool_result_text(result):
    """OpenAI's tool-role messages are text-only — strip any embedded
    base64 image (the model can't decode it as text), keep the metadata."""
    if isinstance(result, dict) and result.get("image_base64"):
        clone = {k: v for k, v in result.items() if k != "image_base64"}
        clone["_note"] = ("image data omitted — OpenAI tool-result channel "
                          "is text-only. Switch to an Anthropic Gateway "
                          "model to see the actual image.")
        return json.dumps(clone, default=str)
    return json.dumps(result, default=str)


# The former regex "hallucination guard" (2026-08-20 incident) has been
# removed. It was post-hoc: it caught SOME fabrications after they
# happened, false-positived on legit replies containing "done" / a
# hostname / "started", and burned iterations. The underlying cause
# was scaffolding — no temperature, no thinking budget, a defensive
# system prompt, and a 10-iteration cap encouraging shortcuts. Loop
# tuning (temperature=0.2, extended thinking, higher max_tokens, cap
# raised to 100) plus a tool-first system prompt make the guard
# unnecessary. The "only claim an action after a verified tool_result"
# rule lives in CORE_RULES, appended to every main and sub-agent prompt.


# ── provider-agnostic tool loop ─────────────────────────────────────────
#
# `ToolRunner` owns the loop shape shared by every Chat protocol we speak:
# iteration accounting, usage-token totals, the hallucination guard, and
# the tool-dispatch → tool_result plumbing. The provider-specific bits
# (API shape, response walking, message formats) are delegated to a
# `_ProviderAdapter`. Adding a new backend is a new adapter, not a new
# loop copy.

# Loop-tuning defaults. Extended thinking is enabled on Anthropic
# models known to support it (see `_supports_thinking`). When thinking
# is on, Anthropic requires temperature=1; the tuned `temperature`
# below applies only when thinking is off.
DEFAULT_MAX_TOKENS = 16384
DEFAULT_TEMPERATURE = 0.2
DEFAULT_THINKING_BUDGET = 8000   # v4.x / 3.7 fixed-budget mode
DEFAULT_THINKING_EFFORT = "high"  # v5+ adaptive mode: "low" | "medium" | "high"


def _supports_thinking(model: str) -> bool:
    """True for Anthropic models known to support extended thinking.
    Modern naming: family before version (sonnet-4+, opus-4+, haiku-4+,
    fable-4+). Legacy 3.7 naming: version before family (claude-3-7-*).
    Case- and separator-insensitive so friendly names ("Claude Opus 4.7"),
    Vertex ids ("claude-opus-4@20250514"), and Bedrock ids
    ("us.anthropic.claude-sonnet-5-v1:0") all resolve correctly."""
    if not model:
        return False
    m = model.lower()
    # Modern: {family}[sep]{version >= 4}. Separator is any of -, _, ., @, /, space.
    if re.search(r"(?:sonnet|opus|haiku|fable)[\s\-_.@/]*[4-9]", m):
        return True
    # Legacy 3.7 (Claude 3.7 Sonnet/Opus/Haiku all support thinking).
    if re.search(r"claude[\s\-_.]*3[\s\-_.]*7[\s\-_.]*(?:sonnet|opus|haiku)", m):
        return True
    return False


def _uses_adaptive_thinking(model: str) -> bool:
    """True for models that need `thinking.type=adaptive` (+ effort):
    every 5.x model and Fable, plus Opus/Sonnet 4.6 and later (4.7 and
    4.8 reject `type=enabled` with a 400). Older thinking-capable models
    (Haiku 4.5, Opus/Sonnet 4.0-4.5, Claude 3.7) still take
    `type=enabled` + `budget_tokens`. Handles friendly names ("Claude
    Opus 4.7"), API ids ("claude-opus-4-7"), dated ids
    ("claude-opus-4-20250514" = 4.0) and Bedrock/Vertex forms."""
    if not model:
        return False
    m = re.search(r"(sonnet|opus|haiku|fable)[\s\-_.@/]*(\d)"
                  r"(?:[\s\-_.](\d{1,2})(?!\d))?", model.lower())
    if not m:
        return False
    family, major = m.group(1), int(m.group(2))
    minor = int(m.group(3)) if m.group(3) else 0
    if family == "fable" or major >= 5:
        return True
    return major == 4 and minor >= 6 and family in ("opus", "sonnet")


class _ProviderAdapter:
    """Provider-specific parts of one agentic turn. Every method is
    called by `ToolRunner.run()` — the loop lives there, not here."""

    def initial_messages(self, system_prompt, history, user_text):
        """Return the starting `messages` list for the API call."""
        raise NotImplementedError

    def call(self, system_prompt, messages):
        """Invoke the API and return the raw response object."""
        raise NotImplementedError

    def extract_usage(self, response) -> dict:
        """Return {'input', 'output', 'cache_read', 'cache_write'} deltas."""
        raise NotImplementedError

    def extract_tool_calls(self, response) -> list:
        """Return the list of provider-native tool_call objects, or []
        if the response is a final answer with no tool use this round."""
        raise NotImplementedError

    def extract_text(self, response) -> str:
        """Return the assistant's text answer for this response."""
        raise NotImplementedError

    def tool_call_name(self, tool_call) -> str: raise NotImplementedError
    def tool_call_args(self, tool_call) -> dict: raise NotImplementedError

    def append_assistant_turn(self, messages, response):
        """Append the assistant turn (with tool_use blocks) to messages."""
        raise NotImplementedError

    def format_tool_result(self, tool_call, result):
        """Format one tool's result as the provider expects it. Either a
        block to be wrapped by `append_tool_results` (Anthropic) or a
        full message dict to be appended directly (OpenAI)."""
        raise NotImplementedError

    def append_tool_results(self, messages, tool_results):
        """Append all this round's tool_result payloads to messages."""
        raise NotImplementedError


class ToolRunner:
    """One agentic turn: send → maybe tool_use → repeat until final text
    or the iteration cap trips. Provider-agnostic; `adapter` supplies the
    API shape. Keeps a running usage total across all internal calls in
    the turn (so tool-heavy turns bill correctly)."""

    def __init__(self, *, adapter, tool_ctx, emit_tool, confirm,
                 max_iterations=None):
        self.adapter = adapter
        self.tool_ctx = tool_ctx
        self.emit_tool = emit_tool
        self.confirm = confirm
        self.max_iterations = (
            MAX_AGENT_ITERATIONS if max_iterations is None else max_iterations)

    def run(self, system_prompt, history, user_text, turn_sink=None):
        """Run one turn. If `turn_sink` is a list, it is extended with
        every message this turn produced — the user message, each
        assistant tool_use turn, each tool_result batch, and the final
        assistant reply — so the caller can keep the tool evidence in
        history instead of only the final prose."""
        adapter = self.adapter
        messages = adapter.initial_messages(system_prompt, history, user_text)
        turn_start = len(messages) - 1  # index of this turn's user message
        totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

        def _flush():
            if turn_sink is not None:
                turn_sink.extend(messages[turn_start:])

        for _ in range(self.max_iterations):
            response = adapter.call(system_prompt, messages)
            for k, v in adapter.extract_usage(response).items():
                totals[k] += v

            tool_calls = adapter.extract_tool_calls(response)
            if not tool_calls:
                adapter.append_assistant_turn(messages, response)
                _flush()
                return adapter.extract_text(response), totals

            # Append the assistant's content (text + tool_use blocks) verbatim,
            # then run each tool and feed results back.
            adapter.append_assistant_turn(messages, response)
            tool_results = []
            for tc in tool_calls:
                name = adapter.tool_call_name(tc)
                args = adapter.tool_call_args(tc)
                self.emit_tool(name, args, None)
                result = _execute_tool(
                    name, args, self.tool_ctx, confirm=self.confirm)
                self.emit_tool(name, args, result)
                tool_results.append(adapter.format_tool_result(tc, result))
            adapter.append_tool_results(messages, tool_results)

        stopped = "(stopped: hit MAX_AGENT_ITERATIONS — too many tool calls)"
        # Close the turn on an assistant message so the recorded history
        # stays a valid alternation for the next request.
        messages.append({"role": "assistant", "content": stopped})
        _flush()
        return stopped, totals


class _AnthropicAdapter(_ProviderAdapter):
    """Anthropic Messages API adapter. Uses tool_use / tool_result blocks
    and packages every tool round's results into a single user turn.

    Enables extended thinking on models that support it — the model
    reasons privately in a `thinking` block before answering, which
    cuts the "shortcut to a fake answer" failure mode where the model
    generates a plausible-looking action claim instead of invoking the
    tool. Thinking blocks arrive in `response.content` and are
    preserved verbatim on follow-up calls (Anthropic requires this)."""

    def __init__(self, client, model, tools, *,
                 max_tokens=DEFAULT_MAX_TOKENS,
                 temperature=DEFAULT_TEMPERATURE,
                 thinking_budget=DEFAULT_THINKING_BUDGET,
                 thinking_effort=DEFAULT_THINKING_EFFORT):
        self.client = client
        self.model = model
        self.tools = tools
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.thinking_budget = (
            thinking_budget if _supports_thinking(model) else 0)
        self.thinking_effort = thinking_effort

    def initial_messages(self, system_prompt, history, user_text):
        return [*history, {"role": "user", "content": user_text}]

    def call(self, system_prompt, messages):
        params = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [{
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }],
            "tools": self.tools,
            "messages": _with_cache_breakpoint(messages),
        }
        if self.thinking_budget > 0:
            # Two thinking API shapes coexist in the Anthropic model
            # lineup:
            #   * ≤4.5, 3.7 → `{"type":"enabled","budget_tokens":N}` —
            #     caller sets the budget.
            #   * 4.6+, 5+ → `{"type":"adaptive"}` + `output_config.effort`
            #     — the model decides its own budget based on task
            #     complexity. Sonnet 5 hard-rejects the older shape.
            if _uses_adaptive_thinking(self.model):
                params["thinking"] = {"type": "adaptive"}
                params["output_config"] = {"effort": self.thinking_effort}
            else:
                params["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": self.thinking_budget,
                }
        # Never pass `temperature` to Anthropic. Newer Vertex-hosted models
        # (and the Argonne argoapi that forwards to them) reject any
        # explicit temperature outright ("temperature is deprecated for
        # this model"), and models with thinking enabled require exactly
        # 1.0 anyway. On older models we lose the low-temp benefit — but
        # the tool-first system prompt does the same job of keeping the
        # model from sampling creatively when it should be calling tools.
        # `self.temperature` is retained on the instance so the OpenAI
        # adapter (which does accept temperature) can share the default.
        return self.client.messages.create(**params)

    def extract_usage(self, response):
        u = response.usage
        return {
            "input":       getattr(u, "input_tokens", 0) or 0,
            "output":      getattr(u, "output_tokens", 0) or 0,
            "cache_read":  getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
        }

    def extract_tool_calls(self, response):
        if response.stop_reason != "tool_use":
            return []
        return [b for b in response.content
                if getattr(b, "type", None) == "tool_use"]

    def extract_text(self, response):
        # Thinking blocks are filtered out here — they're the model's
        # private reasoning and never rendered to the user.
        return "".join(
            b.text for b in response.content
            if getattr(b, "type", None) == "text"
        ).strip()

    def tool_call_name(self, tool_call): return tool_call.name
    def tool_call_args(self, tool_call): return tool_call.input

    def append_assistant_turn(self, messages, response):
        # `response.content` may contain thinking blocks alongside text /
        # tool_use — we keep it verbatim because Anthropic requires the
        # thinking blocks (with signatures) to be echoed back for
        # subsequent turns to work when extended thinking is enabled.
        messages.append({"role": "assistant", "content": response.content})

    def format_tool_result(self, tool_call, result):
        return {
            "type": "tool_result",
            "tool_use_id": tool_call.id,
            "content": _anthropic_tool_result_content(result),
        }

    def append_tool_results(self, messages, tool_results):
        messages.append({"role": "user", "content": tool_results})


class _OpenAIAdapter(_ProviderAdapter):
    """OpenAI Chat Completions adapter. Emits one `role: tool` message per
    tool call and preserves the model's `tool_calls` array on the
    assistant turn so the follow-up references match.

    No extended-thinking equivalent — OpenAI's o1/o3 use `reasoning_effort`
    on a different endpoint, so the tuning here is just temperature and
    a higher output cap."""

    def __init__(self, client, model, tools, *,
                 max_tokens=DEFAULT_MAX_TOKENS,
                 temperature=DEFAULT_TEMPERATURE):
        self.client = client
        self.model = model
        self.tools = tools
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._last_msg = None  # cache to avoid re-walking .choices[0]

    def initial_messages(self, system_prompt, history, user_text):
        return [
            {"role": "system", "content": system_prompt},
            *history,
            {"role": "user", "content": user_text},
        ]

    def call(self, system_prompt, messages):
        response = self.client.chat.completions.create(
            model=self.model, messages=messages, tools=self.tools,
            max_tokens=self.max_tokens, temperature=self.temperature,
        )
        self._last_msg = response.choices[0].message
        return response

    def extract_usage(self, response):
        u = response.usage
        cd = getattr(u, "prompt_tokens_details", None)
        return {
            "input":       getattr(u, "prompt_tokens", 0) or 0,
            "output":      getattr(u, "completion_tokens", 0) or 0,
            "cache_read":  (getattr(cd, "cached_tokens", 0) or 0) if cd else 0,
            "cache_write": 0,
        }

    def extract_tool_calls(self, response):
        return list(self._last_msg.tool_calls or [])

    def extract_text(self, response):
        return (self._last_msg.content or "").strip()

    def tool_call_name(self, tool_call): return tool_call.function.name

    def tool_call_args(self, tool_call):
        try:
            return json.loads(tool_call.function.arguments or "{}")
        except Exception:
            return {}

    def append_assistant_turn(self, messages, response):
        msg = self._last_msg
        entry = {"role": "assistant", "content": msg.content}
        # Final replies carry no tool_calls; an empty list is rejected
        # by some OpenAI-compatible servers, so omit the key entirely.
        if msg.tool_calls:
            entry["tool_calls"] = [{
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            } for tc in msg.tool_calls]
        messages.append(entry)

    def format_tool_result(self, tool_call, result):
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": _openai_tool_result_text(result),
        }

    def append_tool_results(self, messages, tool_results):
        messages.extend(tool_results)


# ── history: keep the tool evidence across turns ────────────────────────
#
# Each turn is stored as the full message sequence it produced (user
# text → assistant tool_use → tool_result → … → final assistant), not
# just the final prose. Without the tool_results the model on the next
# turn only sees its own past claims ("moved ZP X to 1.0") with no
# record of what actually happened — so it could neither recall values
# nor tell a real action from a stated one.

_HISTORY_TOOL_RESULT_MAX_CHARS = 4000   # per tool_result kept in history
_HISTORY_MAX_CHARS = 200_000            # whole-history budget (~50K tokens)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[{len(text) - limit} chars truncated in history]"


def _compact_tool_result_content(content):
    """Shrink a tool_result payload for later turns: images are dropped
    (they would be re-sent on every request) and long text is cut."""
    if isinstance(content, str):
        return _truncate(content, _HISTORY_TOOL_RESULT_MAX_CHARS)
    if isinstance(content, list):
        out = []
        for blk in content:
            btype = blk.get("type") if isinstance(blk, dict) else None
            if btype == "image":
                out.append({"type": "text", "text": "[image omitted from history]"})
            elif btype == "text":
                out.append({"type": "text", "text": _truncate(
                    blk.get("text", ""), _HISTORY_TOOL_RESULT_MAX_CHARS)})
            else:
                out.append(blk)
        return out
    return content


def _block_to_dict(blk):
    """Anthropic content block (SDK object or dict) → plain dict, or None
    to drop it. Thinking blocks are only needed inside the live tool
    loop, so later turns don't carry them."""
    if isinstance(blk, dict):
        get = blk.get
    else:
        def get(key, default=None):
            return getattr(blk, key, default)
    btype = get("type")
    if btype == "text":
        text = get("text") or ""
        return {"type": "text", "text": text} if text.strip() else None
    if btype == "tool_use":
        return {"type": "tool_use", "id": get("id"),
                "name": get("name"), "input": get("input") or {}}
    if btype == "tool_result":
        out = {"type": "tool_result", "tool_use_id": get("tool_use_id"),
               "content": _compact_tool_result_content(get("content"))}
        if get("is_error"):
            out["is_error"] = True
        return out
    return None


def _to_history_message(msg: dict) -> dict:
    """One message from a finished turn → JSON-safe, compacted dict."""
    role, content = msg.get("role"), msg.get("content")
    if role == "tool":  # OpenAI tool result
        return {"role": "tool", "tool_call_id": msg.get("tool_call_id"),
                "content": _truncate(str(content or ""),
                                     _HISTORY_TOOL_RESULT_MAX_CHARS)}
    if content is None or isinstance(content, str):
        out = {"role": role,
               "content": content if msg.get("tool_calls") else (content or "")}
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        return out
    blocks = [b for b in (_block_to_dict(x) for x in content) if b is not None]
    return {"role": role,
            "content": blocks or [{"type": "text", "text": "(no text)"}]}


def _is_turn_start(msg: dict) -> bool:
    """A turn starts at a plain-text user message (tool_result batches
    are user-role too, but carry a list)."""
    return msg.get("role") == "user" and isinstance(msg.get("content"), str)


def _trim_history(history: list, max_turns: int,
                  max_chars: int = _HISTORY_MAX_CHARS) -> list:
    """Keep the newest whole turns within both limits. Cuts only at turn
    starts, so a tool_use is never separated from its tool_result. The
    newest turn is always kept."""
    starts = [i for i, m in enumerate(history) if _is_turn_start(m)]
    if not starts:
        return []
    sizes = [len(json.dumps(m, default=str)) for m in history]
    ends = starts[1:] + [len(history)]
    keep_from, total, turns = starts[-1], 0, 0
    for s, e in reversed(list(zip(starts, ends))):
        seg = sum(sizes[s:e])
        if turns and (turns >= max_turns or total + seg > max_chars):
            break
        total += seg
        turns += 1
        keep_from = s
    return history[keep_from:]


def _flatten_history(history: list) -> list:
    """Reduce history to plain user/assistant text pairs — valid for any
    protocol. Used when the active protocol differs from the one the
    history was recorded with."""
    out: list[dict] = []
    for m in history:
        if _is_turn_start(m):
            if out and out[-1]["role"] == "user":
                out.append({"role": "assistant", "content": "(no text reply)"})
            out.append({"role": "user", "content": m["content"]})
        elif m.get("role") == "assistant" and out:
            c = m.get("content")
            text = c if isinstance(c, str) else "".join(
                b.get("text", "") for b in (c or [])
                if isinstance(b, dict) and b.get("type") == "text")
            if not (text or "").strip():
                continue
            if out[-1]["role"] == "assistant":
                out[-1]["content"] += "\n" + text
            else:
                out.append({"role": "assistant", "content": text})
    while out and out[-1]["role"] == "user":
        out.pop()
    return out


def _with_cache_breakpoint(messages: list) -> list:
    """Return a copy of `messages` with a prompt-cache breakpoint on the
    last block, so the growing conversation is cached between the many
    requests of a tool-heavy turn. Never mutates the caller's list, so
    breakpoints don't accumulate past the API's limit of four."""
    if not messages or not isinstance(messages[-1], dict):
        return messages
    last = messages[-1]
    content = last.get("content")
    marker = {"type": "ephemeral"}
    if isinstance(content, str) and content:
        new_content = [{"type": "text", "text": content, "cache_control": marker}]
    elif (isinstance(content, list) and content and isinstance(content[-1], dict)
          and content[-1].get("type") in ("text", "tool_result", "image")):
        new_content = [*content[:-1], {**content[-1], "cache_control": marker}]
    else:
        return messages
    return [*messages[:-1], {**last, "content": new_content}]


# ── chat: Anthropic protocol ────────────────────────────────────────────

def _chat_anthropic(base_url, api_key, model, system_prompt,
                    history, user_text, emit_tool, confirm, tool_ctx,
                    max_iterations=None, turn_sink=None):
    """Agentic loop on the Anthropic Messages API. `emit_tool` is a callback
    `(name, arguments, result_or_None) -> None` invoked once at call-start
    (result=None) and once at completion. `turn_sink`, if a list, receives
    every message this turn produced (user, tool_use, tool_result, final)."""
    import anthropic
    client = anthropic.Anthropic(base_url=base_url, api_key=api_key,
                                 timeout=60.0, max_retries=2)
    tools = tool_ctx.get("tool_specs_anthropic", []) or []
    adapter = _AnthropicAdapter(client, model, tools)
    runner = ToolRunner(adapter=adapter, tool_ctx=tool_ctx,
                        emit_tool=emit_tool, confirm=confirm,
                        max_iterations=max_iterations)
    return runner.run(system_prompt, history, user_text, turn_sink=turn_sink)


# ── chat: OpenAI protocol ───────────────────────────────────────────────

def _chat_openai(base_url, api_key, model, system_prompt,
                 history, user_text, emit_tool, confirm, tool_ctx,
                 max_iterations=None, turn_sink=None):
    """Agentic loop on OpenAI Chat Completions.

    ``api_key`` may be empty when talking to a local OpenAI-compatible
    server (Ollama, llama.cpp, vLLM, LM Studio). We substitute a
    sentinel so the openai client instantiates; the local server
    ignores it. Cloud gateways still see whatever real key was given."""
    from openai import OpenAI
    client = OpenAI(base_url=base_url, api_key=_resolve_api_key(api_key),
                    timeout=60.0, max_retries=2)
    tools = tool_ctx.get("tool_specs_openai", []) or []
    adapter = _OpenAIAdapter(client, model, tools)
    runner = ToolRunner(adapter=adapter, tool_ctx=tool_ctx,
                        emit_tool=emit_tool, confirm=confirm,
                        max_iterations=max_iterations)
    return runner.run(system_prompt, history, user_text, turn_sink=turn_sink)


def build_agent_config() -> Optional[dict]:
    """Read persisted config + beamline tool context. Returns None if
    URL/key/model missing. Called at SEND time (chat panel, Slack bot) so config edits (in
    AgentDialog) and beamline changes are picked up on the very
    next message."""
    s = load_settings() or {}
    url = (s.get("base_url") or "").strip()
    key = (s.get("api_key") or "").strip()
    model = (s.get("model") or "").strip()
    # `key` is optional now — local OpenAI-compatible runners
    # (Ollama, llama.cpp, vLLM, LM Studio) don't need one, and
    # `_chat_openai` substitutes a sentinel when it's blank.
    # `url` and `model` are still required — without them we
    # have no server to talk to and no model to select.
    if not (url and model):
        return None
    tool_ctx = _load_tool_context()
    name = (s.get("agent_name") or DEFAULT_AGENT_NAME).strip() or DEFAULT_AGENT_NAME
    addendum = tool_ctx.get("system_prompt_addendum", "") or ""
    prompt = (
        (s.get("system_prompt") or SYSTEM_PROMPT_DEFAULT)
        .replace("{name}",     name)
        .replace("{beamline}", _active_beamline())
    )
    if "{beamline_addendum}" in prompt:
        prompt = prompt.replace("{beamline_addendum}", addendum)
    elif addendum:
        # A saved custom prompt without the placeholder used to drop
        # the beamline rules (IOC handling, PV cheat sheet, …) entirely.
        prompt = prompt.rstrip() + "\n\n" + addendum
    prompt = prompt.rstrip() + "\n\n" + CORE_RULES
    return {
        "protocol":      s.get("protocol", PROTOCOL_ANTHROPIC),
        "url":           url,
        "key":           key,
        "model":         model,
        "system_prompt": prompt,
        "agent_name":    name,
        "beamline":      _active_beamline(),
        "tool_ctx":      tool_ctx,
    }


# ── worker thread ───────────────────────────────────────────────────────

class _ChatWorker(QtCore.QThread):
    """Throwaway worker — one chat turn per instance. Emits tool_event for
    every tool call so the dialog can render it live."""

    done = pyqtSignal(str, dict, object)    # (assistant_text, usage, turn_messages)
    error = pyqtSignal(str)
    tool_event = pyqtSignal(str, dict, object)  # (name, args, result-or-None)

    def __init__(self, protocol, base_url, api_key, model,
                 system_prompt, history, user_text,
                 tool_ctx, confirm_helper=None, gui_action_helper=None):
        super().__init__()
        self.protocol = protocol
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self.history = history
        self.user_text = user_text
        self.tool_ctx = tool_ctx or dict(_EMPTY_TOOL_CONTEXT)
        self.confirm_helper = confirm_helper
        # Kept as `self._gui_action_helper` so the run() code that
        # reads it doesn't need refactoring; also matches the widget
        # attribute name to keep grep-ability.
        self._gui_action_helper = gui_action_helper

    def _emit_tool(self, name, args, result):
        self.tool_event.emit(name, dict(args), result)

    def _confirm(self, title, message) -> bool:
        """Block this worker thread, ask the GUI thread for Yes/No."""
        if self.confirm_helper is None:
            return False
        result = QtCore.QMetaObject.invokeMethod(
            self.confirm_helper, "ask",
            QtCore.Qt.BlockingQueuedConnection,
            QtCore.Q_RETURN_ARG(bool),
            QtCore.Q_ARG(str, title),
            QtCore.Q_ARG(str, message),
        )
        return bool(result)

    def run(self):
        # Publish parent config into the module-local threadlocal so
        # tools invoked from within this loop (notably `spawn_subagent`
        # and `view_hdf5_file`) can reuse the same LLM endpoint + reach
        # the parent's emit_tool + confirm + GUI-action helpers.
        # Cleared in `finally` so nested workers on the same thread
        # don't inherit stale values.
        from .subagents import WORKER_CTX
        WORKER_CTX.protocol   = self.protocol
        WORKER_CTX.base_url   = self.base_url
        WORKER_CTX.api_key    = self.api_key
        WORKER_CTX.model      = self.model
        WORKER_CTX.tool_ctx   = self.tool_ctx
        WORKER_CTX.emit_tool  = self._emit_tool
        WORKER_CTX.confirm    = self._confirm
        WORKER_CTX.gui_action = self._gui_action_helper
        try:
            turn: list = []
            if self.protocol == PROTOCOL_ANTHROPIC:
                text, usage = _chat_anthropic(
                    self.base_url, self.api_key, self.model,
                    self.system_prompt, self.history, self.user_text,
                    self._emit_tool, self._confirm, self.tool_ctx,
                    turn_sink=turn,
                )
            elif self.protocol == PROTOCOL_OPENAI:
                text, usage = _chat_openai(
                    self.base_url, self.api_key, self.model,
                    self.system_prompt, self.history, self.user_text,
                    self._emit_tool, self._confirm, self.tool_ctx,
                    turn_sink=turn,
                )
            else:
                self.error.emit(f"unknown protocol: {self.protocol!r}")
                return
            self.done.emit(text, usage, turn)
        except ImportError as ex:
            self.error.emit(f"SDK not installed: {ex}")
        except Exception as ex:
            self.error.emit(f"{type(ex).__name__}: {ex}")
        finally:
            for attr in ("protocol", "base_url", "api_key", "model",
                         "tool_ctx", "emit_tool", "confirm", "gui_action"):
                if hasattr(WORKER_CTX, attr):
                    delattr(WORKER_CTX, attr)


# ── helpers for listing models ──────────────────────────────────────────

def _list_models(protocol, base_url, api_key, *, timeout=10.0):
    if protocol == PROTOCOL_ANTHROPIC:
        import anthropic
        client = anthropic.Anthropic(base_url=base_url, api_key=api_key,
                                     timeout=timeout, max_retries=0)
        return [m.id for m in client.models.list()]
    elif protocol == PROTOCOL_OPENAI:
        from openai import OpenAI
        client = OpenAI(base_url=base_url, api_key=_resolve_api_key(api_key),
                        timeout=timeout, max_retries=0)
        return [m.id for m in client.models.list().data]
    raise ValueError(f"unknown protocol: {protocol!r}")


# ── dialog ──────────────────────────────────────────────────────────────

# ── shared chat surface (used by both the popup and the bottom dock) ──

class AgentChatWidget(QtWidgets.QWidget):
    # Widget-level signals that outside listeners (e.g. AgentConsoleDialog)
    # can connect to. The internal `_ChatWorker` re-emits into these each
    # turn so consumers get a stable, per-widget wire regardless of which
    # per-turn worker is doing the actual work.
    tool_event   = pyqtSignal(str, dict, object)  # (name, args, result_or_None)
    user_sent    = pyqtSignal(str)                # (raw user text)
    assistant_replied = pyqtSignal(str, dict)     # (assistant text, usage dict)
    error_raised = pyqtSignal(str)                # (error message)
    """Just the chat surface — transcript, input, send / clear buttons,
    tool-toggle, status line. NO gateway / URL / key / model config here.

    Config comes from `load_settings()` at SEND time, not
    constructor. That means edits made in the full `AgentDialog` popup
    are picked up by the dock on the very next message — no signal
    plumbing between the two clients.

    If config is missing at send time, the widget shows a "not
    configured" line + a Configure… link that opens the full
    `AgentDialog` popup."""

    def __init__(self, parent=None, persist_id: Optional[str] = None):
        """`persist_id` — if given, the chat's transcript + history are
        saved to `~/.pystream/agent_history_<persist_id>.json` and
        restored on next construction. The dock passes `"dock"` so
        conversations survive pystream restarts; the popup passes
        nothing so it starts fresh each open."""
        super().__init__(parent)
        self._history: list[dict] = []
        # Protocol the structured history was recorded in (tool_use blocks
        # differ between Anthropic and OpenAI). None = plain text only,
        # which every protocol accepts.
        self._history_protocol: Optional[str] = None
        # Concurrent turns — Send button stays enabled; each Send spawns
        # a new _ChatWorker onto its own QThread. We track live workers
        # in a set so they stay owned (Qt would otherwise garbage-
        # collect them mid-run) and so we can display an "N in flight"
        # count. Multiple workers append to `_history` on completion,
        # in COMPLETION order (not send order) — accepted trade-off for
        # not blocking the user on a long tool loop.
        self._workers: set = set()
        self._persist_id = persist_id
        # Lives on the GUI thread; workers route confirmation prompts
        # through it. Parenting to `self` keeps its lifetime tied to
        # the widget.
        self._confirm_helper = _ConfirmHelper(self)
        # GUI action bridge — lets tool functions ask the GUI thread
        # to open the embedded HDF5 viewer for a file path.
        self._gui_action_helper = _GuiActionHelper(self)
        self._build_ui()
        self._restore_history()

        # Publish this widget's state to the shared agents registry so
        # it shows up in the Agents panel. One publisher per widget
        # instance — the dock's Röntgen and the popup's Röntgen appear
        # as two rows if both are open. Long-lived; not a `with`.
        try:
            from .status import AgentStatusPublisher
            display_name = (load_settings().get("agent_name")
                            or DEFAULT_AGENT_NAME)
            suffix = f" ({persist_id})" if persist_id else ""
            self._status_pub = AgentStatusPublisher(
                name=f"{display_name}{suffix}",
                kind="main",
                ttl_s=120,   # generous — a long tool loop still counts as alive
                linger_s=0,  # widget is long-lived; don't linger on close
            )
            self._status_pub.idle("waiting for message")
            # Belt + suspenders on top of the module-level atexit hook:
            # Qt tears down widgets via aboutToQuit BEFORE the atexit
            # phase runs, so wire the cleanup there too. A clean-exit
            # publisher writes state=done and prevents the amber
            # "stale" cards from accumulating across restarts.
            qapp = QtWidgets.QApplication.instance()
            if qapp is not None:
                qapp.aboutToQuit.connect(self._on_app_quit)
        except Exception:
            self._status_pub = None

    # ── History persistence ─────────────────────────────────────────
    _HISTORY_MAX_TURNS = 100   # whole turns; size is also capped by _HISTORY_MAX_CHARS

    def _history_path(self) -> Optional[str]:
        if not self._persist_id:
            return None
        return os.path.join(PYSTREAM_HOME,
                            f"agent_history_{self._persist_id}.json")

    def _restore_history(self):
        """Read saved (transcript, history) if persistence is enabled.
        Silent on missing / corrupt files — we start fresh in that case.
        After restore, scroll the transcript to the BOTTOM so the user
        sees the latest message on launch — the previous behaviour left
        the cursor at the top of a long history, which is disorienting."""
        path = self._history_path()
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path) as f:
                data = json.load(f)
            self._history = list(data.get("history") or [])
            self._history_protocol = data.get("history_protocol")
            html = data.get("transcript_html") or ""
            if html:
                self.transcript.setHtml(html)
                n_turns = sum(1 for m in self._history if _is_turn_start(m))
                self.status_label.setText(
                    f"restored {n_turns} turn(s) from previous session")
                self._scroll_transcript_to_bottom()
        except Exception:
            self._history = []
            self._history_protocol = None

    def _scroll_transcript_to_bottom(self) -> None:
        """Force the transcript view to the last message. Called after
        restore + after every append. Uses `singleShot(0, …)` so the
        scroll happens AFTER Qt lays out the freshly-set HTML (setting
        HTML doesn't itself trigger a layout pass synchronously — a
        direct scroll here would land at wherever the layout WAS)."""
        def _pin():
            sb = self.transcript.verticalScrollBar()
            sb.setValue(sb.maximum())
            # Also nudge the text cursor to the end so keyboard nav
            # (Ctrl+End is redundant, but visual cursor position sits
            # at the last character rather than the top).
            cur = self.transcript.textCursor()
            cur.movePosition(QtGui.QTextCursor.End)
            self.transcript.setTextCursor(cur)
        QtCore.QTimer.singleShot(0, _pin)

    def _save_history(self):
        """Persist current transcript + history. Called after every
        successful assistant reply. Cap to _HISTORY_MAX_TURNS so files
        don't grow unbounded."""
        path = self._history_path()
        if not path:
            return
        try:
            os.makedirs(PYSTREAM_HOME, exist_ok=True)
            trimmed = _trim_history(self._history, self._HISTORY_MAX_TURNS)
            with open(path, "w") as f:
                json.dump({
                    "history":          trimmed,
                    "history_protocol": self._history_protocol,
                    "transcript_html":  self.transcript.toHtml(),
                }, f, indent=2, default=str)
        except Exception:
            pass

    def _build_ui(self):
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)

        # Chat transcript
        self.transcript = QtWidgets.QTextBrowser()
        self.transcript.setOpenExternalLinks(True)
        self.transcript.setStyleSheet(
            "QTextBrowser { background-color: #1e1e1e; color: #e0e0e0; "
            "font-family: 'DejaVu Sans Mono', monospace; font-size: 10pt; }"
        )
        lay.addWidget(self.transcript, stretch=1)

        # Input row
        irow = QtWidgets.QHBoxLayout()
        self.input_edit = QtWidgets.QLineEdit()
        self.input_edit.setPlaceholderText("Type a question and press Enter…")
        self.input_edit.returnPressed.connect(self._on_send)
        irow.addWidget(self.input_edit)
        self.send_btn = QtWidgets.QPushButton("Send")
        self.send_btn.clicked.connect(self._on_send)
        irow.addWidget(self.send_btn)
        self.clear_btn = QtWidgets.QPushButton("Clear")
        self.clear_btn.setToolTip("Clear conversation history")
        self.clear_btn.clicked.connect(self._on_clear)
        irow.addWidget(self.clear_btn)
        # Settings button — opens the full AgentDialog popup where the
        # gateway URL / API key / model / system prompt live. Reuses
        # pystream's singleton instance if one is already open, so both
        # entry points (this button + the toolbar "AI") share one dialog.
        self.settings_btn = QtWidgets.QPushButton("⚙ Settings")
        self.settings_btn.setToolTip(
            "Open the full AI Agent dialog to configure the gateway "
            "URL, API key, model, and system prompt.")
        self.settings_btn.clicked.connect(self._on_settings_click)
        irow.addWidget(self.settings_btn)
        lay.addLayout(irow)

        # Tool-verbosity toggle
        self.show_tools_chk = QtWidgets.QCheckBox("Show tool calls")
        self.show_tools_chk.setChecked(False)
        self.show_tools_chk.setToolTip(
            "Toggle whether each tool the agent calls is shown in the "
            "transcript. Off = clean conversation. On = full audit trail.")
        lay.addWidget(self.show_tools_chk)

        # Status line
        self.status_label = QtWidgets.QLabel("")
        self.status_label.setStyleSheet("color: #888; font-size: 9pt;")
        lay.addWidget(self.status_label)

    # ── chat flow ────────────────────────────────────────────────────
    def _load_config(self) -> Optional[dict]:
        return build_agent_config()

    def _on_send(self):
        text = self.input_edit.text().strip()
        if not text:
            return
        cfg = self._load_config()
        if cfg is None:
            self._append_transcript("error",
                "Not configured. Open the AI Agent popup "
                "(Tools ▾ → AI) and set Gateway URL, API key, and model.")
            self.status_label.setText("not configured")
            return

        self._append_transcript("user", text)
        self.user_sent.emit(text)
        self.input_edit.clear()
        # Send stays enabled — user can queue more messages while this
        # one is running. Each Send spawns its own worker on its own
        # QThread; they run in parallel.

        # Snapshot history AT SEND TIME. If a previous turn is still
        # running, its future response isn't in this snapshot — accepted
        # trade-off for allowing parallelism. Structured history recorded
        # under another protocol is flattened to text so it stays valid.
        protocol = cfg["protocol"]
        history = self._history
        if self._history_protocol not in (None, protocol):
            history = _flatten_history(history)
        history = _trim_history(history, self._HISTORY_MAX_TURNS)

        worker = _ChatWorker(
            protocol=protocol,
            base_url=cfg["url"], api_key=cfg["key"], model=cfg["model"],
            system_prompt=cfg["system_prompt"],
            history=list(history),
            user_text=text,
            tool_ctx=cfg["tool_ctx"],
            confirm_helper=self._confirm_helper,
            gui_action_helper=self._gui_action_helper,
        )
        # Bind the user_text into the completion callback so multiple
        # concurrent workers each append their OWN user message to
        # history (not whatever _pending_user_text happens to be).
        worker.tool_event.connect(self._on_tool_event)
        worker.done.connect(
            lambda a_text, usage, turn, u=text, p=protocol:
                self._on_worker_done(u, a_text, usage, turn, p))
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(
            lambda w=worker: self._on_worker_finished(w))
        self._workers.add(worker)
        worker.start()

        self.status_label.setText(
            f"…thinking ({len(self._workers)} in flight)")

        # Publish "thinking" so the Agents panel shows this widget as
        # active. Every tool call bumps the activity line further
        # inside _on_tool_event.
        if self._status_pub is not None:
            n = len(self._workers)
            suffix = f" [{n} in flight]" if n > 1 else ""
            self._status_pub.activity(
                f"thinking: {text[:60]}" + ("…" if len(text) > 60 else "") + suffix)

    def _on_tool_event(self, name, args, result):
        # Publish to the Agents panel regardless of the transcript
        # verbosity toggle — the panel wants to know what tool is
        # running even when the chat is set to compact mode.
        if self._status_pub is not None:
            phase = "calling" if result is None else "got result from"
            self._status_pub.activity(f"{phase} tool: {name}")
        # Forward to any external listeners (Agent Console window etc.).
        # Unconditional — the console is a separate surface and does its
        # own filtering; the transcript's show_tools checkbox is only
        # about the in-chat display.
        try:
            self.tool_event.emit(name, dict(args) if args else {}, result)
        except Exception:
            pass
        if not self.show_tools_chk.isChecked():
            return
        if result is None:
            self._append_tool_call(name, args)
        else:
            self._append_tool_result(name, result)

    def _on_worker_done(self, user_text, assistant_text, usage,
                        turn_msgs=None, protocol=None):
        # `user_text` is bound at Send time via lambda closure so the
        # right user turn is paired with the right assistant turn even
        # with multiple workers running in parallel and finishing out
        # of order. Each turn's messages form a self-contained block
        # (user → tool_use/tool_result pairs → final reply), so blocks
        # from parallel workers can be appended in completion order.
        try:
            entries = [_to_history_message(m) for m in (turn_msgs or [])]
        except Exception:
            entries = []
        if not entries or not _is_turn_start(entries[0]):
            entries = [{"role": "user", "content": user_text},
                       {"role": "assistant", "content": assistant_text}]
        if protocol and self._history_protocol not in (None, protocol):
            self._history = _flatten_history(self._history)
        if protocol:
            self._history_protocol = protocol
        self._history.extend(entries)
        self._history = _trim_history(self._history, self._HISTORY_MAX_TURNS)
        self._append_transcript("assistant", assistant_text)
        try:
            self.assistant_replied.emit(assistant_text, dict(usage) if usage else {})
        except Exception:
            pass
        # Persist so a pystream restart resumes this conversation.
        self._save_history()
        cr = usage.get("cache_read", 0)
        cw = usage.get("cache_write", 0)
        cache_str = ""
        if cr:
            cache_str = f", cache hit {cr}"
        elif cw:
            cache_str = f", cache write {cw}"
        self.status_label.setText(
            f"in {usage.get('input', 0)}{cache_str}, "
            f"out {usage.get('output', 0)} tokens"
        )

    def _on_worker_error(self, msg):
        self._append_transcript("error", msg)
        self.status_label.setText("error")
        try:
            self.error_raised.emit(msg)
        except Exception:
            pass
        if self._status_pub is not None:
            self._status_pub.error(msg[:120])

    def _on_worker_finished(self, worker=None):
        # Discard finished worker so Qt can GC it. Update the status
        # label with the remaining in-flight count.
        if worker is not None:
            self._workers.discard(worker)
        n = len(self._workers)
        if n:
            self.status_label.setText(f"…thinking ({n} in flight)")
            if self._status_pub is not None:
                self._status_pub.activity(f"{n} turn(s) in flight")
        else:
            if self._status_pub is not None:
                self._status_pub.idle("waiting for message")

    def _on_app_quit(self):
        """Called from QApplication.aboutToQuit — mark the record done
        so the next launch doesn't see a stale amber card."""
        pub = getattr(self, "_status_pub", None)
        if pub is not None and not pub._closed:
            try:
                pub.finish("pystream closed")
            except Exception:
                pass

    def _on_clear(self):
        self._history = []
        self._history_protocol = None
        self.transcript.clear()
        self.status_label.setText("history cleared")
        # Wipe the persisted file too, so the next launch starts fresh.
        path = self._history_path()
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass

    # ── transcript rendering ─────────────────────────────────────────
    def _append_transcript(self, role, text):
        text_html = self._escape(text).replace("\n", "<br>")
        if role == "user":
            html = f"<p><b style='color:#7fbf7f;'>You:</b> {text_html}</p>"
        elif role == "assistant":
            name = self._escape(self._agent_name())
            html = f"<p><b style='color:#88aaee;'>{name}:</b> {text_html}</p>"
        else:
            html = f"<p><b style='color:#e07070;'>Error:</b> {text_html}</p>"
        self.transcript.append(html)

    def _agent_name(self) -> str:
        """Read the current display name from settings. Empty → default."""
        s = load_settings() or {}
        n = (s.get("agent_name") or "").strip()
        return n or DEFAULT_AGENT_NAME

    def _append_tool_call(self, name, args):
        try:
            args_str = json.dumps(args, default=str)
        except Exception:
            args_str = repr(args)
        self.transcript.append(
            f"<p style='color:#aaa; margin-left: 12px;'>"
            f"⏵ <b>{self._escape(name)}</b>({self._escape(args_str)})</p>"
        )

    def _append_tool_result(self, name, result):
        display = result
        if isinstance(result, dict) and result.get("image_base64"):
            display = {k: v for k, v in result.items() if k != "image_base64"}
            display["_image"] = (
                f"<{display.get('media_type', 'image')}, "
                f"{display.get('png_kb', '?')} KB, embedded for vision>"
            )
        try:
            res_str = json.dumps(display, default=str)
        except Exception:
            res_str = repr(display)
        if len(res_str) > 600:
            res_str = res_str[:600] + " …"
        is_error = isinstance(result, dict) and "error" in result
        color = "#e07070" if is_error else "#777"
        self.transcript.append(
            f"<p style='color:{color}; margin-left: 24px;'>"
            f"  ↳ {self._escape(res_str)}</p>"
        )

    @staticmethod
    def _escape(text):
        return (str(text).replace("&", "&amp;")
                          .replace("<", "&lt;")
                          .replace(">", "&gt;"))

    def wait_for_worker(self, timeout_ms: int = 2000):
        """For clean shutdown from the enclosing dialog / dock. Waits for
        every in-flight turn (turns run in parallel, one worker each)."""
        for worker in list(self._workers):
            if worker.isRunning():
                worker.wait(timeout_ms)

    def _on_settings_click(self):
        """Open the full AgentDialog (settings + chat popup). Uses
        pystream's singleton instance if one exists (created by the
        toolbar "AI" button), so both entry points share one dialog
        and one persistent config state."""
        # If this widget IS already inside an AgentDialog (i.e. the
        # popup — not the bottom dock), just make sure the dialog is
        # visible/focused instead of opening a second copy.
        top = self.window()
        if isinstance(top, AgentDialog):
            top.raise_()
            top.activateWindow()
            return

        # Find the pystream main window (typically our top-level).
        main_window = top
        attr = 'agentdialog_instance'
        inst = getattr(main_window, attr, None)
        if inst is None or not isinstance(inst, AgentDialog):
            inst = AgentDialog(parent=main_window)
            try:
                setattr(main_window, attr, inst)
            except Exception:
                pass
        inst.show()
        inst.raise_()
        inst.activateWindow()


# ── build the bottom-dock wrapper — used by pystream's main window ────

def build_agent_panel(parent_window, persist_id: str = "dock") -> QtWidgets.QWidget:
    """Return an AgentChatWidget suitable for insertion into pystream's
    central vertical splitter as a bottom panel.

    `persist_id` — history file suffix. Default "dock" saves to
    ~/.pystream/agent_history_dock.json. Pass a different id if a caller
    needs a distinct conversation.

    No QDockWidget — the widget is a regular child of the splitter, so
    the user gets a resize handle above it and can drag to change its
    height. No floating, no title-bar drag, no accidental undocking.
    Hide/show via the View menu."""
    w = AgentChatWidget(parent_window, persist_id=persist_id)
    # Lowish minimum so the panel can shrink to a compact strip,
    # but not so low that content disappears entirely.
    w.setMinimumHeight(80)
    # Preferred size policy on both axes so the splitter can hand it
    # more or less space as the user drags the handle. Without an
    # explicit Expanding vertical policy, some Qt styles let the
    # widget refuse to grow past its sizeHint.
    w.setSizePolicy(QtWidgets.QSizePolicy.Expanding,
                    QtWidgets.QSizePolicy.Expanding)
    return w


# ── full popup dialog: settings above + shared chat widget below ──────

class AgentDialog(QtWidgets.QDialog):
    """Chat + gateway/URL/key/model settings. Singleton — open once,
    settings persist across sessions. The chat surface is the same
    `AgentChatWidget` embedded in the bottom dock."""

    BUTTON_TEXT = "AI"
    GROUP       = "Tools"
    HANDLER_TYPE = "singleton"

    def __init__(self, parent=None, logger: Optional[logging.Logger] = None):
        super().__init__(parent)
        self.logger = logger
        self.setWindowTitle("AI Agent")
        self.resize(720, 640)

        self._build_ui()
        self._restore_settings()
        # Knowledge-base bootstrap is beamline-specific — done by
        # bl32ID.start_background_services on pystream launch, not here.

    # ── UI ──────────────────────────────────────────────────────────────
    def _build_ui(self):
        lay = QtWidgets.QVBoxLayout(self)

        setup = QtWidgets.QGroupBox("Gateway")
        sl = QtWidgets.QFormLayout()

        # Backend preset — cloud vs. locally-hosted. The wire protocol
        # is derived from the backend (local rides PROTOCOL_OPENAI
        # because every popular local runner exposes an OpenAI-compat
        # endpoint). Power users can still override the raw Protocol
        # below.
        self.backend_combo = QtWidgets.QComboBox()
        for bid, label, _proto, _placeholder, _needs_key in BACKEND_PRESETS:
            self.backend_combo.addItem(label, bid)
        self.backend_combo.setToolTip(
            "Cloud API or a locally-hosted model. Local — OpenAI-"
            "compatible works with Ollama, llama.cpp, vLLM, LM Studio "
            "and other runners that expose a /v1 endpoint; the API-"
            "key field can be left blank for those.")
        self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        sl.addRow("Backend:", self.backend_combo)

        self.protocol_combo = QtWidgets.QComboBox()
        self.protocol_combo.addItem("Anthropic Messages API", PROTOCOL_ANTHROPIC)
        self.protocol_combo.addItem("OpenAI Chat Completions", PROTOCOL_OPENAI)
        self.protocol_combo.currentIndexChanged.connect(self._on_protocol_changed)
        sl.addRow("Protocol:", self.protocol_combo)

        # Agent's display name — shown as the transcript prefix and
        # substituted into every `{name}` placeholder in the system
        # prompt. Default is DEFAULT_AGENT_NAME (Röntgen). Free-form.
        self.name_edit = QtWidgets.QLineEdit()
        self.name_edit.setPlaceholderText(DEFAULT_AGENT_NAME)
        self.name_edit.setToolTip(
            f"Agent's display name. Default '{DEFAULT_AGENT_NAME}'. "
            "Shows up as the transcript prefix and replaces every "
            "{name} placeholder in the system prompt.")
        sl.addRow("Agent name:", self.name_edit)

        self.url_edit = QtWidgets.QLineEdit()
        sl.addRow("Base URL:", self.url_edit)

        self.key_edit = QtWidgets.QLineEdit()
        self.key_edit.setEchoMode(QtWidgets.QLineEdit.Password)
        self.key_edit.setToolTip(
            "Saved locally in ~/.pystream_bl32ID_settings.json "
            "(user-only file; not in any git repo)."
        )
        sl.addRow("API key:", self.key_edit)

        row = QtWidgets.QHBoxLayout()
        self.connect_btn = QtWidgets.QPushButton("Connect / refresh models")
        self.connect_btn.clicked.connect(self._refresh_models)
        row.addWidget(self.connect_btn)
        self.conn_status = QtWidgets.QLabel("not connected")
        self.conn_status.setStyleSheet("color: #888;")
        row.addWidget(self.conn_status)
        row.addStretch()
        rw = QtWidgets.QWidget()
        rw.setLayout(row)
        sl.addRow("", rw)

        self.model_combo = QtWidgets.QComboBox()
        self.model_combo.setEditable(True)
        sl.addRow("Model:", self.model_combo)
        setup.setLayout(sl)
        lay.addWidget(setup)

        # System prompt (collapsible)
        sys_box = QtWidgets.QGroupBox("System prompt (click to expand)")
        sys_box.setCheckable(True)
        sys_box.setChecked(False)
        svl = QtWidgets.QVBoxLayout()
        self.system_edit = QtWidgets.QTextEdit()
        self.system_edit.setPlainText(SYSTEM_PROMPT_DEFAULT)
        self.system_edit.setMaximumHeight(160)
        svl.addWidget(self.system_edit)
        reset_row = QtWidgets.QHBoxLayout()
        reset_row.addStretch()
        self.reset_prompt_btn = QtWidgets.QPushButton("Reset to default")
        self.reset_prompt_btn.setToolTip(
            "Replace the saved system prompt with the current built-in "
            "default. Use this after a code update changes the default "
            "guidance.")
        self.reset_prompt_btn.clicked.connect(
            lambda: self.system_edit.setPlainText(SYSTEM_PROMPT_DEFAULT))
        reset_row.addWidget(self.reset_prompt_btn)
        svl.addLayout(reset_row)
        sys_box.setLayout(svl)
        self.system_edit.setVisible(False)
        self.reset_prompt_btn.setVisible(False)
        sys_box.toggled.connect(self.system_edit.setVisible)
        sys_box.toggled.connect(self.reset_prompt_btn.setVisible)
        lay.addWidget(sys_box)

        # Shared chat surface — same widget class the bottom dock uses.
        # Persist config edits so the dock (which re-reads settings at
        # send-time) picks up any changes made here.
        self.chat = AgentChatWidget(self)
        lay.addWidget(self.chat, stretch=1)

        # Initial placeholder / label setup — always driven by the
        # Backend combobox (which itself defaults to Anthropic (cloud)
        # until _restore_settings picks the saved backend).
        self._on_backend_changed()

    def _on_protocol_changed(self):
        # Called when the user tweaks the Protocol combobox directly
        # (independent of the Backend preset). Only refresh the URL
        # placeholder to match the raw protocol; leave the Backend
        # combobox alone so the user's explicit choice isn't reset.
        proto = self._current_protocol()
        if proto == PROTOCOL_ANTHROPIC:
            self.url_edit.setPlaceholderText(
                "https://gateway.example.com (Anthropic Messages — no /v1)"
            )
        else:
            self.url_edit.setPlaceholderText(
                "https://gateway.example.com/v1 (OpenAI)"
            )

    def _current_backend(self) -> str:
        """Backend id currently selected in the Backend combobox."""
        return self.backend_combo.currentData() or BACKEND_ANTHROPIC

    def _on_backend_changed(self):
        """Update Protocol + URL placeholder + API-key hint from the
        selected preset. Does NOT clear whatever the user has already
        typed — placeholders are cosmetic; existing text stays."""
        bid = self._current_backend()
        preset = next((p for p in BACKEND_PRESETS if p[0] == bid), None)
        if preset is None:
            return
        _, _label, proto, placeholder, needs_key = preset

        # Sync the Protocol combo to the backend's protocol without
        # letting _on_protocol_changed re-clobber the URL placeholder
        # we're about to set.
        idx = self.protocol_combo.findData(proto)
        if idx >= 0 and self.protocol_combo.currentIndex() != idx:
            self.protocol_combo.blockSignals(True)
            self.protocol_combo.setCurrentIndex(idx)
            self.protocol_combo.blockSignals(False)

        self.url_edit.setPlaceholderText(placeholder)

        if needs_key:
            self.key_edit.setPlaceholderText("required for cloud gateway")
            self.key_edit.setToolTip(
                "Cloud API key. Saved locally in "
                "~/.pystream/agent_settings.json (user-only file; not "
                "in any git repo).")
        else:
            self.key_edit.setPlaceholderText(
                "leave blank for local runners; a sentinel is sent "
                "automatically")
            self.key_edit.setToolTip(
                "Local runners (Ollama, llama.cpp, vLLM, LM Studio) "
                "ignore the API key. If your runner does require one, "
                "enter it here — otherwise leave blank.")

    def _current_protocol(self) -> str:
        return self.protocol_combo.currentData() or PROTOCOL_ANTHROPIC

    # ── connection / models ─────────────────────────────────────────────
    def _refresh_models(self):
        url = self.url_edit.text().strip()
        key = self.key_edit.text().strip()
        if not url:
            self._set_conn_status("set URL first", error=True)
            return
        # Key is optional for local backends (`_list_models` will
        # substitute a sentinel via `_resolve_api_key`). For the two
        # cloud backends, warn but don't block — the server itself
        # will 401 and the user will see the error inline.
        proto = self._current_protocol()
        self._set_conn_status("connecting…", error=False)
        QtWidgets.QApplication.processEvents()
        try:
            ids = _list_models(proto, url, key)
        except ImportError as ex:
            self._set_conn_status(f"SDK missing: {ex}", error=True)
            return
        except Exception as ex:
            self._set_conn_status(f"{type(ex).__name__}: {ex}", error=True)
            return
        if not ids:
            self._set_conn_status("connected, but no models exposed", error=True)
            return
        prev = self.model_combo.currentText().strip()
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for mid in sorted(ids):
            self.model_combo.addItem(mid)
        if prev and prev in ids:
            self.model_combo.setCurrentText(prev)
        self.model_combo.blockSignals(False)
        self._set_conn_status(f"connected — {len(ids)} models", error=False)
        self._persist_settings()

    def _set_conn_status(self, text, *, error):
        self.conn_status.setText(text)
        self.conn_status.setStyleSheet(
            "color: #c66;" if error else "color: #6a6;"
        )

    # ── settings ────────────────────────────────────────────────────────
    def _restore_settings(self):
        s = load_settings()
        if not s:
            return
        # Backend first — it drives placeholders + key hint via
        # _on_backend_changed. Silence the signal while we set it so
        # user text isn't overwritten by placeholder logic before
        # url_edit / key_edit get populated below.
        backend = _backend_from_settings(s)
        bidx = self.backend_combo.findData(backend)
        if bidx >= 0:
            self.backend_combo.blockSignals(True)
            self.backend_combo.setCurrentIndex(bidx)
            self.backend_combo.blockSignals(False)
        proto = s.get("protocol", PROTOCOL_ANTHROPIC)
        idx = self.protocol_combo.findData(proto)
        if idx >= 0:
            self.protocol_combo.setCurrentIndex(idx)
        self.name_edit.setText(s.get("agent_name", ""))
        self.url_edit.setText(s.get("base_url", ""))
        self.key_edit.setText(s.get("api_key", ""))
        # Now that url/key are populated, sync the cosmetic bits
        # (placeholders + key hint) to the restored backend.
        self._on_backend_changed()
        sp = s.get("system_prompt")
        if sp:
            self.system_edit.setPlainText(sp)
        last_model = s.get("model")
        if last_model:
            self.model_combo.addItem(last_model)
            self.model_combo.setCurrentText(last_model)
        self.chat.show_tools_chk.setChecked(bool(s.get("show_tool_calls", False)))

    def _persist_settings(self):
        # An unedited default is saved as "" so the agent keeps using the
        # CURRENT default prompt; saving the text would freeze a snapshot
        # that silently misses later improvements.
        prompt = self.system_edit.toPlainText()
        if prompt.strip() == SYSTEM_PROMPT_DEFAULT.strip():
            prompt = ""
        save_settings({
            "backend": self._current_backend(),
            "protocol": self._current_protocol(),
            "agent_name": self.name_edit.text().strip(),
            "base_url": self.url_edit.text(),
            "api_key": self.key_edit.text(),
            "system_prompt": prompt,
            "model": self.model_combo.currentText(),
            "show_tool_calls": self.chat.show_tools_chk.isChecked(),
        })

    # ── knowledge-base bootstrap ────────────────────────────────────────

    def closeEvent(self, event):
        self._persist_settings()
        # Chat's worker is owned by AgentChatWidget now.
        self.chat.wait_for_worker(2000)
        super().closeEvent(event)
