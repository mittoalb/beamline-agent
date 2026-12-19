"""Read-only Slack bot for beamline status.

Ask from Slack what the beamline is doing — is a scan running, which
one, how far along, where the data is going, is there beam, is the
camera acquiring — and get an answer from the same agent (same model
settings and beamline prompt as pystream's AI Agent dock), restricted
to READ-ONLY tools. It cannot move motors, write PVs, start/stop
scans or IOCs, run shell commands or read arbitrary files.

Run (on any beamline host; pystream doesn't need to be open):

    python -m beamline_agent.slack_bridge

Slack setup (once): create an app at api.slack.com/apps →
  * Socket Mode: ON → app-level token with `connections:write` (xapp-…)
  * OAuth scopes (bot): app_mentions:read, chat:write, im:history,
    im:read, im:write, files:write, channels:history (+ groups:history
    for private channels)
  * Event subscriptions (bot events): app_mention, message.im
  * Install to workspace → bot token (xoxb-…); /invite the bot to a channel

Config: ~/.pystream/slack_bridge.json (chmod 600 — it holds tokens)
  Optional "slack_proxy" (or env SLACK_PROXY), e.g. "http://127.0.0.1:3128",
  for hosts that reach Slack only through a proxy. Applies to Slack only.

    {
      "bot_token": "xoxb-…",          # or env SLACK_BOT_TOKEN
      "app_token": "xapp-…",          # or env SLACK_APP_TOKEN
      "allowed_users":    ["U012ABC"],   # Slack member IDs; [] = anyone
      "allowed_channels": ["C034DEF"]    # channel IDs; [] = any (DMs ok)
    }

Usage in Slack: DM the bot, or @mention it in a channel.
  `status`           → one-shot snapshot (no LLM call, ~2 s)
  anything else      → read-only agent answer, in a thread

IOC control (opt-in): list Slack member IDs in "ioc_admins" and those users
can send `start|stop|restart <ioc>`. The bot asks for `confirm` (same user,
same thread, within 60 s) before acting. This is parsed here, not by the
model, so nothing the model reads can trigger it. Empty/missing = disabled.

Reconstruction (opt-in, same safeguards): `recon <file|folder>` starts a
background reconstruction through the beamline's `start_reconstruction`
tool after `confirm`, and posts the result (plus a middle slice for single
files) when the job ends. Allowed users: "recon_admins" (defaults to
"ioc_admins").
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

LOGGER = logging.getLogger("beamline_agent.slack_bridge")

CONFIG_FILE = os.path.expanduser("~/.pystream/slack_bridge.json")

# The ONLY tools the Slack agent can see or run. Anything else is
# hidden from the model and refused if called. Deliberately absent:
# bash (can run anything), read_file (could post API keys/tokens),
# caput, ioc_action, tomoscan_start/abort, GUI/viewer tools,
# spawn_subagent, save_learned_note.
READ_ONLY_TOOLS = frozenset({
    # status
    "beamline_snapshot", "list_running_scans", "list_running_programs",
    "tomoscan_status", "ioc_status", "list_iocs",
    # PVs / motors / detector
    "read_pv", "read_motor", "check_pv_health", "check_motor_health",
    "resolve_pv", "list_pv_aliases",
    "check_detector_stream", "get_detector_image_stats",
    "view_detector_image",
    # data on disk
    "list_recent_scans", "read_scan_metadata",
    # machine / network status pages
    "list_status_pages", "fetch_url", "ping", "tcp_check", "dns_lookup",
    # docs
    "list_docs", "read_doc", "search_docs",
    # acquired data / reconstructions (read-only)
    "count_acquired_data", "view_reconstruction", "reconstruction_status",
    "plan_reconstruction", "reconstruction_job_status",
    "list_reconstruction_jobs",
    # B-hutch vacuum gauge (webcam OCR)
    "read_b_hutch_pressure",
    # disk space (fixed df on allow-listed paths/hosts)
    "disk_usage",
    # conda envs + catalog of named commands (only recipes flagged readonly
    # can run without the manager; run_command is manager-only below)
    "list_conda_envs", "list_conda_packages", "list_catalog_commands",
    "run_info_command", "command_job_status",
    # sample-plane pixel size (bl_gui PV, microns)
    "read_pixel_size",
    # Google Slides link of a data set (tomolog upload log)
    "find_slides_link",
    # tomogui records: COR, settings, reconstruction state
    "tomogui_info",
    # whole-experiment reconstruction: planning and progress (read-only)
    "plan_experiment_reconstruction", "experiment_progress",
    # APS Data Management via dmagic: proposal, users, ESAFs, DM experiments, DAQs
    "dm_query",
    # local gemma3 helper: digests logs/text to save cloud tokens (paths limited)
    "ask_local_model",
    # computer status (lamn): online, CPU/memory/GPU load, disk space
    "machine_status",
})

# Extra tools for the bot manager only. Every call is held until the manager
# replies `confirm` in the thread (see _confirm_in_slack): the model cannot
# approve its own action. Deliberately absent: bash, read_file, subagents,
# GUI tools, learned notes.
MANAGER_WRITE_TOOLS = frozenset({
    "caput", "tomoscan_start", "tomoscan_abort", "ioc_action",
    "start_reconstruction", "schedule_job", "cancel_job", "run_command",
    "run_qgmax", "start_experiment_reconstruction", "set_rotation_center",
    "dm_manage",
})

MANAGER_PROMPT = """
# BOT MANAGER MODE (overrides the read-only text above for write tools)

The person writing is the authorised bot manager, and you may use the write
tools: caput (motors, PVs), tomoscan_start, tomoscan_abort, ioc_action,
start_reconstruction, schedule_job, cancel_job, start_experiment_reconstruction (whole experiment: always plan first), set_rotation_center, run_qgmax (one QGMax
alignment cycle), run_command (named catalog
commands: data conversion, rendering; call list_catalog_commands first, never
invent commands). Before any of them runs, the
manager is asked in Slack to reply `confirm`; you cannot skip that.

- Propose ONE action at a time. Say exactly what: PV or motor, target value,
  and the current value you read first. If the request is ambiguous (which
  motor, which value, which units) ask before calling a write tool.
- After a move, read the position back and report the readback, not the
  request. If the confirmation is declined or times out, stop and say so.
- Never chain several writes without waiting for each result.
- If the manager has switched auto-confirm on, your writes run immediately
  with no question asked, so be stricter: one action at a time, read the
  current value first, check the readback after.
- Shell commands, file reads and GUI actions are not available over Slack.
"""

SLACK_PROMPT = """
# SLACK, READ-ONLY (overrides anything above about acting)

You are answering over Slack, for someone who is probably NOT at the
beamline. You can only LOOK: your tools are read-only. You cannot move
motors, write PVs, start/stop scans or IOCs, run shell commands or open
GUIs. If asked to do any of that, say it has to be done from the
beamline (pystream's AI Agent or the GUIs) — don't pretend.

For any status question ("is a scan running", "what's happening",
"is there beam", "is data being saved") call beamline_snapshot FIRST,
then drill down. pystream and XANES scans publish to
list_running_scans; TomoScan scans are read from tomoscan_status.

Only when a specific person must act (approve, fix, decide), tag them with a
Slack mention: the bot manager is {MANAGER_MENTION}. Do not tag anyone for
plain answers, and never tag people just to be polite.
Data sets need no full path: tools and the `slices`/`recon` commands accept a
file name, a scan number ("190") or "latest", and find it under the data root
(newest experiment first). Never ask the user for a path; pass what they said.
Reconstruction jobs started with `recon` are watched automatically: the bot
itself posts in the same thread when the job finishes or fails (with a
middle slice for single files). Never tell the user to ping you to check
later or that you cannot monitor it. For "how is it going" call
list_reconstruction_jobs and report only: state, host/GPU, minutes elapsed.
Do not quote output folders from logs; the final result of a single file
is shown with view_reconstruction after the job is done.

You can answer "how much data was acquired" (count_acquired_data), show a
reconstructed slice (view_reconstruction) and report reconstruction
progress. You cannot START a reconstruction or restart an IOC: tell the
user that an authorised user sends `recon <file or folder>` or
`restart|start|stop <ioc>` in this chat and then replies `confirm`.

Answer in Slack mrkdwn: *bold* (single asterisks), `code`, short
bullet lists. No markdown tables, no # headings. Keep it short.
"""

_HISTORY_TURNS = 10


def _load_bridge_config() -> dict:
    cfg = {}
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f) or {}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as ex:
        sys.exit(f"cannot read {CONFIG_FILE}: {ex}")
    cfg["bot_token"] = os.environ.get("SLACK_BOT_TOKEN") or cfg.get("bot_token")
    cfg["app_token"] = os.environ.get("SLACK_APP_TOKEN") or cfg.get("app_token")
    if not (cfg["bot_token"] and cfg["app_token"]):
        sys.exit(f"Slack tokens missing — set bot_token/app_token in "
                 f"{CONFIG_FILE} or SLACK_BOT_TOKEN/SLACK_APP_TOKEN.")
    cfg["allowed_users"] = set(cfg.get("allowed_users") or [])
    cfg["allowed_channels"] = set(cfg.get("allowed_channels") or [])
    cfg["ioc_admins"] = set(cfg.get("ioc_admins") or [])
    cfg["recon_admins"] = set(cfg.get("recon_admins") or cfg["ioc_admins"])
    cfg["bot_manager"] = set(cfg.get("bot_manager") or [])
    # HTTP proxy for the Slack connections ONLY (the model API must not use
    # it). Env https_proxy is deliberately not used for that reason.
    cfg["slack_proxy"] = os.environ.get("SLACK_PROXY") or cfg.get("slack_proxy")
    return cfg


def _read_only_tool_ctx(tool_ctx: dict, extra_write=frozenset()) -> dict:
    """Filter a full tool context down to READ_ONLY_TOOLS (plus, for the bot
    manager, `extra_write` tools that are confirmed one by one)."""
    allowed = READ_ONLY_TOOLS | set(extra_write)
    ctx = dict(tool_ctx)
    ctx["tool_specs_anthropic"] = [
        t for t in tool_ctx.get("tool_specs_anthropic", [])
        if t.get("name") in allowed]
    ctx["tool_specs_openai"] = [
        t for t in tool_ctx.get("tool_specs_openai", [])
        if (t.get("function") or {}).get("name") in allowed]
    full_get = tool_ctx.get("get_tool") or (lambda _n: None)

    def get_tool(name):
        if name not in allowed:
            return lambda **_kw: {"error": f"{name} is not available over "
                                           "Slack."}
        return full_get(name)
    ctx["get_tool"] = get_tool
    ctx["write_tools"] = set(extra_write)
    ctx["confirm_all_writes"] = True     # no caput bypass list over Slack
    ctx["is_destructive"] = lambda _cmd: True
    return ctx


def _unslack(text: str) -> str:
    """Undo Slack's message formatting so commands see what the user typed:
    `<http://a.h5|a.h5>` -> a.h5, `<url>` -> url, &amp; -> &, and the
    backticks / bold / italic markers people wrap paths in."""
    t = re.sub(r"<([^<>|]+)\|([^<>]+)>", r"\2", text or "")
    t = re.sub(r"<([^<>]+)>", lambda m: re.sub(r"^(?:https?|mailto|tel):(?://)?", "", m.group(1)), t)
    t = html.unescape(t)
    return t.replace("`", "").replace("*", "").strip()


def _status_snapshot_text() -> str:
    """The active beamline's one-shot status text (no LLM)."""
    from .chat import _active_beamline_module
    mod = _active_beamline_module()
    hook = getattr(mod, "provide_agent_context", None) if mod else None
    ctx = (hook() or {}) if callable(hook) else {}
    fn = ctx.get("status_snapshot_text")
    if not callable(fn):
        return "This beamline doesn't provide a status snapshot — ask a question instead."
    return fn()


def _md_to_slack(text: str) -> str:
    """Light conversion of the model's markdown to Slack mrkdwn."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", text, flags=re.M)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", text)
    return text


class SlackBridge:
    def __init__(self, cfg: dict):
        from slack_bolt import App
        self.cfg = cfg
        from slack_sdk import WebClient
        proxy = cfg.get("slack_proxy")
        self.app = App(token=cfg["bot_token"],
                       client=WebClient(token=cfg["bot_token"], proxy=proxy)
                       if proxy else None)
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.history: dict[str, list] = {}     # thread key → messages
        self.history_proto: dict[str, str] = {}
        self.lock = threading.Lock()
        self._watchers = 0   # reconstruction watcher threads alive (restart would drop them)
        self.model_choice = self._load_model_choice()  # chosen via `llm <name>`; None = settings default
        self._models_cache = (0.0, [])
        self.pending_ioc: dict = {}   # (channel, thread) → pending IOC action
        self.pending_tool: dict = {}  # (channel, thread) → model write awaiting confirm
        self.auto_confirm_until = 0.0  # monotonic deadline; 0 = off (never persisted)
        self.bot_user = self.app.client.auth_test()["user_id"]
        self.app.event("app_mention")(self._on_mention)
        self.app.event("message")(self._on_message)
        self.app.action(re.compile(r"^sl_"))(self._on_slice_action)

    # ── access control ─────────────────────────────────────────────

    def _allowed(self, event: dict) -> bool:
        user, chan = event.get("user"), event.get("channel", "")
        if self.cfg["allowed_users"] and user not in self.cfg["allowed_users"]:
            return False
        is_dm = event.get("channel_type") == "im" or chan.startswith("D")
        if (self.cfg["allowed_channels"] and not is_dm
                and chan not in self.cfg["allowed_channels"]):
            return False
        return True

    # ── events ─────────────────────────────────────────────────────

    def _on_mention(self, event, say):
        self._handle(event)

    def _on_message(self, event, say):
        # Only DMs here; channel messages arrive via app_mention.
        if event.get("channel_type") != "im":
            return
        if event.get("bot_id") or event.get("subtype"):
            return
        self._handle(event)

    def _handle(self, event: dict):
        if not self._allowed(event):
            LOGGER.info("ignored message from user=%s channel=%s",
                        event.get("user"), event.get("channel"))
            return
        text = re.sub(rf"<@{self.bot_user}>", "", event.get("text") or "").strip()
        if not text:
            return
        channel = event["channel"]
        thread = event.get("thread_ts") or event["ts"]
        self.pool.submit(self._answer, channel, thread, text, event.get("user"))

    # ── answering ──────────────────────────────────────────────────

    # ── slice viewer (buttons + dropdown, read-only) ───────────────

    def _slice_png(self, path, idx):
        res = self._tool("view_reconstruction")(path=path, slice=str(idx),
                                                max_dim=900)
        if res.get("error"):
            raise RuntimeError(res["error"])
        import base64
        return base64.b64decode(res["image_base64"])

    def _slice_upload(self, png, name):
        """Upload privately (no channel post) and return the file id once
        Slack can use it in an image block."""
        up = self.app.client.files_upload_v2(
            content=png, filename=f"{name}_{time.strftime('%H%M%S')}.png",
            title=name)
        return up["file"]["id"]

    def _slice_blocks(self, fid, path, idx, n):
        name = os.path.basename(path.rstrip("/")) or path
        last = n - 1

        def btn(label, to, aid):
            to = max(0, min(last, to))
            return {"type": "button", "text": {"type": "plain_text", "text": label},
                    "action_id": aid, "value": json.dumps({"p": path, "i": to, "n": n})}

        step = max(1, n // 80)
        picks = sorted({min(last, k * max(1, n // 90)) for k in range(91)} | {idx, last})
        opts = [{"text": {"type": "plain_text", "text": f"slice {k}"},
                 "value": str(k)} for k in picks[:100]]
        sel = {"type": "static_select", "action_id": "sl_jump",
               "placeholder": {"type": "plain_text", "text": "Jump to slice"},
               "options": opts}
        cur = next((o for o in opts if int(o["value"]) == idx), None)
        if cur:
            sel["initial_option"] = cur
        return [
            {"type": "section", "text": {"type": "mrkdwn",
             "text": f"*{name}*  slice *{idx}* / {last}"}},
            {"type": "image", "slack_file": {"id": fid},
             "alt_text": f"slice {idx} of {name}"},
            {"type": "actions", "elements": [
                btn("⏪ -%d" % (10 * step), idx - 10 * step, "sl_b1"),
                btn("◀ -%d" % step, idx - step, "sl_b2"),
                btn("%d ▶" % step, idx + step, "sl_b3"),
                btn("%d ⏩" % (10 * step), idx + 10 * step, "sl_b4"),
                sel,
                {"type": "button", "text": {"type": "plain_text", "text": "✖ Close"},
                 "action_id": "sl_close", "value": "x"}]},
        ]

    def _slice_viewer_start(self, channel, thread, user, target):
        if not self._allowed({"user": user, "channel": channel}):
            return
        cnt = self._tool("reconstruction_slice_count")
        if cnt is None or self._tool("view_reconstruction") is None:
            self._post(channel, thread, "Slice viewer is not available on this beamline.")
            return
        c = cnt(path=target)
        if c.get("error"):
            self._post(channel, thread, f":x: {c['error']}")
            return
        n, idx = c["n_slices"], c["n_slices"] // 2
        msg = self._post(channel, thread, "Rendering slice %d …" % idx)
        try:
            fid = self._slice_upload(self._slice_png(target, idx), "slice")
            blocks = self._slice_blocks(fid, target, idx, n)
            for attempt in range(5):     # file may need a moment to be usable
                try:
                    self.app.client.chat_update(
                        channel=channel, ts=msg["ts"], blocks=blocks,
                        text=f"slice {idx} of {target}")
                    return
                except Exception as ex:
                    if attempt == 4:
                        raise
                    time.sleep(1.5)
        except Exception as ex:
            LOGGER.exception("slice viewer start failed")
            self.app.client.chat_update(channel=channel, ts=msg["ts"],
                                        text=f":x: could not render: {ex}")

    def _on_slice_action(self, ack, body, action):
        ack()
        user = (body.get("user") or {}).get("id")
        chan = (body.get("channel") or {}).get("id", "")
        msg = body.get("message") or {}
        if not self._allowed({"user": user, "channel": chan}):
            return
        self.pool.submit(self._slice_action_work, chan, msg, user, action)

    def _slice_action_work(self, chan, msg, user, action):
        ts = msg.get("ts")
        old = None
        for b in msg.get("blocks", []):
            if b.get("type") == "image":
                old = (b.get("slack_file") or {}).get("id")
        try:
            if action["action_id"] == "sl_close":
                self.app.client.chat_delete(channel=chan, ts=ts)
            else:
                d = None
                for b in msg.get("blocks", []):
                    for el in b.get("elements", []) if b.get("type") == "actions" else []:
                        if el.get("type") == "button" and el.get("action_id") != "sl_close":
                            d = json.loads(el["value"])
                            break
                if action["action_id"] == "sl_jump":
                    idx = int(action["selected_option"]["value"])
                else:
                    idx = int(json.loads(action["value"])["i"])
                if d is None:
                    raise RuntimeError("viewer state lost, run `slices <path>` again")
                path, n = d["p"], int(d["n"])
                fid = self._slice_upload(self._slice_png(path, idx), "slice")
                blocks = self._slice_blocks(fid, path, idx, n)
                for attempt in range(5):
                    try:
                        self.app.client.chat_update(channel=chan, ts=ts, blocks=blocks,
                                                    text=f"slice {idx} of {path}")
                        break
                    except Exception:
                        if attempt == 4:
                            raise
                        time.sleep(1.5)
            if old:    # keep the workspace tidy: drop the slice just replaced
                try:
                    self.app.client.files_delete(file=old)
                except Exception as ex:
                    LOGGER.info("could not delete old slice file: %s", ex)
        except Exception as ex:
            LOGGER.warning("slice action failed: %s", ex)
            try:
                self.app.client.chat_postMessage(channel=chan, thread_ts=ts,
                                                 text=f":x: {ex}")
            except Exception:
                pass

    @staticmethod
    def _tag(user) -> str:
        """Slack mention that notifies `user` (empty when unknown)."""
        return f"<@{user}> " if user else ""

    def _managers_tag(self) -> str:
        return " ".join(f"<@{u}>" for u in self.cfg["bot_manager"])

    def _post(self, channel, thread, text):
        return self.app.client.chat_postMessage(
            channel=channel, thread_ts=thread, text=text[:39000],
            unfurl_links=False)

    def _answer(self, channel: str, thread: str, text: str, user=None):
        try:
            if self._try_ioc_command(channel, thread, text, user):
                return
            if text.lower().strip(" ?!.") in ("status", "st", "s"):
                self._post(channel, thread, _status_snapshot_text())
                return
            self._agent_answer(channel, thread, text, user)
        except Exception as ex:
            LOGGER.exception("answer failed")
            try:
                self._post(channel, thread, f"⚠️ {type(ex).__name__}: {ex}")
            except Exception:
                pass

    # ── IOC control (admins only, explicit confirmation) ───────────

    _IOC_CMD = re.compile(r"^(start|stop|restart)\s+(\S+)$", re.I)
    _RECON_CMD = re.compile(r"^recon(?:struct(?:ion)?)?\s+(\S+)$", re.I)
    _CONFIRM_S = 60
    _RESTART_CMD = re.compile(
        r"^(?:restart|reload|reboot)\s+(?:the\s+)?(?:bot|claudio|yourself)(\s+force)?$", re.I)
    _LLM_LIST = re.compile(r"^(?:llms?|models?|llm\s+list|models?\s+list)$", re.I)
    _LLM_SET = re.compile(r"^(?:llm\s+|model\s+(?:use|set|switch)(?:\s+to)?\s+)(.+)$", re.I)
    _SLICES_CMD = re.compile(
        r"^(?:(?:show|open|browse|scroll|view)\s+)?(?:me\s+)?(?:the\s+)?"
        r"(?:slices|slider|slides?|browse|scroll)\s+(?:of\s+|for\s+|in\s+|through\s+)?"
        r"(?:dataset\s+|scan\s+|file\s+)?(\S+)$", re.I)

    def _tool(self, name):
        from .chat import build_agent_config
        cfg = build_agent_config()
        if cfg is None:
            return None
        return cfg["tool_ctx"]["get_tool"](name)

    def _try_ioc_command(self, channel, thread, text, user) -> bool:
        """Handle `start|stop|restart <ioc>`, `recon <path>` and the
        `confirm`/`cancel` reply. Returns True when the message was consumed
        here (never reaches the model)."""
        clean = _unslack(text).strip(" ?!.")
        words = clean.lower()
        key = (channel, thread)
        m_ioc = self._IOC_CMD.match(clean)
        m_rec = self._RECON_CMD.match(clean)
        m_sl = self._SLICES_CMD.match(clean)
        m_rs = self._RESTART_CMD.match(clean)
        if self._LLM_LIST.match(clean):
            return self._model_command(channel, thread, user, None)
        m_llm = self._LLM_SET.match(clean)
        if m_llm:
            return self._model_command(channel, thread, user, m_llm.group(1).strip())
        if m_rs:
            return self._ask_restart(channel, thread, key, user, bool(m_rs.group(1)))
        if m_sl:
            self._slice_viewer_start(channel, thread, user, m_sl.group(1))
            return True
        is_reply = words in ("confirm", "yes", "cancel", "no")
        m_auto = self._AUTO_CMD.match(clean)
        if m_auto:
            return self._auto_command(channel, thread, user, m_auto)
        tp = self.pending_tool.get(key)
        if is_reply and tp is not None:
            if tp["user"] != user:
                return False
            tp["approved"] = words in ("confirm", "yes")
            tp["event"].set()
            return True
        if not (m_ioc or m_rec or (is_reply and key in self.pending_ioc)):
            return False

        if m_ioc or m_rec:
            admins = self.cfg["ioc_admins"] if m_ioc else self.cfg["recon_admins"]
            if user not in admins:
                self._post(channel, thread,
                           f"That action is not enabled for your account. "
                           f"{self._managers_tag()} {self._tag(user)}asked for "
                           f"`{clean}`; it needs your action.".replace("  ", " "))
                return True
            if m_ioc:
                return self._ask_ioc(channel, thread, key, user,
                                     m_ioc.group(1).lower(), m_ioc.group(2))
            return self._ask_recon(channel, thread, key, user, m_rec.group(1))

        pend = self.pending_ioc.get(key)
        if pend["user"] != user:
            return False
        del self.pending_ioc[key]
        if words in ("cancel", "no"):
            self._post(channel, thread, "Cancelled.")
            return True
        if time.monotonic() > pend["expires"]:
            self._post(channel, thread, f"{self._tag(user)}Confirmation expired, send the command again.")
            return True
        if pend["kind"] == "recon":
            return self._run_recon(channel, thread, user, pend)
        if pend["kind"] == "restart":
            return self._run_restart(channel, thread, user, pend)
        return self._run_ioc(channel, thread, user, pend)

    # ── model selection (Argo gateway serves Claude, GPT and Gemini) ─

    _MODEL_STATE = os.path.expanduser("~/.pystream/slack_bridge_state.json")

    def _load_model_choice(self):
        try:
            with open(self._MODEL_STATE) as f:
                return json.load(f).get("model") or None
        except (OSError, ValueError):
            return None

    def _save_model_choice(self):
        try:
            with open(self._MODEL_STATE, "w") as f:
                json.dump({"model": self.model_choice}, f)
        except OSError as ex:
            LOGGER.warning("could not save model choice: %s", ex)

    def _available_models(self, cfg):
        """[(id, provider)] from the gateway's /v1/models (cached 10 min)."""
        ts, cached = self._models_cache
        if cached and time.monotonic() - ts < 600:
            return cached
        import httpx
        k = cfg["key"]
        r = httpx.get(cfg["url"].rstrip("/") + "/v1/models", timeout=20,
                      headers={"x-api-key": k, "Authorization": f"Bearer {k}",
                               "anthropic-version": "2023-06-01"})
        r.raise_for_status()
        models = [(m["id"], m.get("owned_by", "")) for m in r.json().get("data", [])
                  if "embedding" not in m["id"].lower()]
        self._models_cache = (time.monotonic(), models)
        return models

    def _apply_model(self, cfg):
        """Switch cfg to the model picked with `llm <name>` (Claude through the
        Anthropic protocol, GPT / Gemini through the OpenAI one, same URL+key)."""
        if not self.model_choice:
            return
        try:
            provider = dict(self._available_models(cfg)).get(self.model_choice)
        except Exception as ex:
            LOGGER.warning("model list unavailable, using the default: %s", ex)
            return
        if provider is None:
            return
        cfg["model"] = self.model_choice
        if provider == "anthropic":
            cfg["protocol"] = "anthropic"
        else:
            cfg["protocol"] = "openai"
            if not cfg["url"].rstrip("/").endswith("/v1"):
                cfg["url"] = cfg["url"].rstrip("/") + "/v1"

    def _model_command(self, channel, thread, user, arg):
        from .chat import build_agent_config
        cfg = build_agent_config()
        if cfg is None:
            self._post(channel, thread, "AI agent not configured.")
            return True
        try:
            models = self._available_models(cfg)
        except Exception as ex:
            self._post(channel, thread, f":x: could not list models: {type(ex).__name__}: {ex}")
            return True
        cur = self.model_choice or f"{cfg['model']} (default)"
        if arg is None or arg.lower() in ("list", "?"):
            groups = {}
            for mid, prov in models:
                groups.setdefault(prov or "other", []).append(mid)
            lines = [f"*Current model:* {cur}",
                     "Switch (bot manager): `llm <name>`, back to default: `llm default`", ""]
            lines += [f"*{p}*: " + ", ".join(v) for p, v in groups.items()]
            self._post(channel, thread, "\n".join(lines))
            return True
        if user not in self.cfg["bot_manager"]:
            self._post(channel, thread, f"Only the bot manager can switch models. "
                       f"{self._managers_tag()} {self._tag(user)}asked for `{arg}`.".replace("  ", " "))
            return True
        if arg.lower() in ("default", "reset"):
            self.model_choice = None
            self._save_model_choice()
            self._post(channel, thread, f":white_check_mark: Back to the default model: *{cfg['model']}*.")
            return True
        norm = lambda t: re.sub(r"[^a-z0-9.]", "", t.lower())
        want = norm(arg)
        exact = [m for m, _p in models if norm(m) == want]
        part = exact or [m for m, _p in models if want and want in norm(m)]
        if len(part) != 1:
            self._post(channel, thread,
                       (f"`{arg}` matches several models: " + ", ".join(part[:12]) if part
                        else f"No model called `{arg}`. Send `llm` to see the list."))
            return True
        self.model_choice = part[0]
        self._save_model_choice()
        LOGGER.warning("model switched to %s by %s", part[0], user)
        self._post(channel, thread,
                   f":white_check_mark: Now answering with *{part[0]}* "
                   f"({dict(models)[part[0]]}). Tool use is verified for Claude; "
                   "if answers get worse, `llm default` goes back.")
        return True

    # ── self-restart (bot manager only) ────────────────────────────

    def _ask_restart(self, channel, thread, key, user, force):
        if user not in self.cfg["bot_manager"]:
            self._post(channel, thread,
                       f"Only the bot manager can restart me. {self._managers_tag()} "
                       f"{self._tag(user)}asked for a restart.".replace("  ", " "))
            return True
        busy = self._watchers
        if busy and not force:
            self._post(channel, thread,
                       f"{self._tag(user)}:no_entry: {busy} reconstruction job(s) are being "
                       "watched; a restart would lose their completion messages. "
                       "Wait, or say `restart bot force`.")
            return True
        self.pending_ioc[key] = {"kind": "restart", "user": user,
                                 "expires": time.monotonic() + self._CONFIRM_S}
        if self._auto_active(user):
            self._post(channel, thread, ":zap: auto-confirmed: restart the bot")
            return self._run_restart(channel, thread, user, self.pending_ioc.pop(key))
        self._post(channel, thread,
                   f"{self._tag(user)}:warning: Restart the bot (reloads the installed code and "
                   f"config)? Reply `confirm` within {self._CONFIRM_S} s, or `cancel`.")
        return True

    def _run_restart(self, channel, thread, user, pend):
        LOGGER.warning("bot RESTART confirmed by %s", user)
        self._post(channel, thread, ":arrows_counterclockwise: Restarting… back in a few seconds.")
        os.environ["BOT_RESTART_NOTIFY"] = f"{channel}|{thread}|{user}"
        for h in logging.getLogger().handlers:
            try:
                h.flush()
            except Exception:
                pass
        time.sleep(1.0)
        # Same pid, same log file and environment (proxy settings), new code.
        os.execv(sys.executable, [sys.executable, "-m", "beamline_agent.slack_bridge"])

    def _ask_ioc(self, channel, thread, key, user, action, name):
        list_iocs = self._tool("list_iocs")
        if list_iocs is None:
            self._post(channel, thread, "AI agent not configured; can't reach IOC tools.")
            return True
        known = list_iocs().get("iocs", [])
        match = next((i for i in known
                      if i.lower() in (name.lower(), "ioc" + name.lower())), None)
        if match is None:
            self._post(channel, thread,
                       f"Unknown IOC `{name}`. Known: " + ", ".join(f"`{i}`" for i in known))
            return True
        self.pending_ioc[key] = {"kind": "ioc", "user": user, "action": action,
                                 "ioc": match,
                                 "expires": time.monotonic() + self._CONFIRM_S}
        if self._auto_active(user):
            LOGGER.warning("IOC %s %s AUTO-CONFIRMED (%s)", action, match, user)
            self._post(channel, thread, f":zap: auto-confirmed: *{action}* `{match}`")
            return self._run_ioc(channel, thread, user, self.pending_ioc.pop(key))
        LOGGER.info("IOC %s %s requested by %s, awaiting confirm", action, match, user)
        self._post(channel, thread,
                   f"{self._tag(user)}:warning: *{action}* `{match}`? Reply `confirm` within "
                   f"{self._CONFIRM_S} s, or `cancel`.")
        return True

    def _run_ioc(self, channel, thread, user, pend):
        LOGGER.warning("IOC %s %s CONFIRMED by %s", pend["action"], pend["ioc"], user)
        self._post(channel, thread, f"Running *{pend['action']}* `{pend['ioc']}` …")
        res = self._tool("ioc_action")(ioc_name=pend["ioc"], action=pend["action"])
        LOGGER.warning("IOC %s %s result: %s", pend["action"], pend["ioc"], res)
        ok = bool(res.get("success"))
        detail = res.get("error") or res.get("reason") or res.get("note") or res.get("status") or ""
        self._post(channel, thread,
                   f"{':white_check_mark:' if ok else ':x:'} {pend['action']} "
                   f"`{pend['ioc']}`: {'done' if ok else 'failed'} {detail}".rstrip())
        return True

    def _ask_recon(self, channel, thread, key, user, target):
        plan_t = self._tool("plan_reconstruction")
        if plan_t is None or self._tool("start_reconstruction") is None:
            self._post(channel, thread, "Reconstruction tools are not available on this beamline.")
            return True
        plan = plan_t(path=target)
        if plan.get("error"):
            LOGGER.warning("recon request refused (%s): target=%r", plan["error"], target)
            self._post(channel, thread, f":x: {plan['error']}")
            return True
        self.pending_ioc[key] = {"kind": "recon", "user": user, "path": plan["path"],
                                 "expires": time.monotonic() + self._CONFIRM_S}
        if self._auto_active(user):
            LOGGER.warning("recon %s AUTO-CONFIRMED (%s)", plan["path"], user)
            self._post(channel, thread, f":zap: auto-confirmed: reconstruct `{plan['path']}`")
            return self._run_recon(channel, thread, user, self.pending_ioc.pop(key))
        LOGGER.info("recon %s requested by %s, awaiting confirm", plan["path"], user)
        self._post(channel, thread,
                   f"{self._tag(user)}:warning: Reconstruct `{plan['path']}`?\n"
                   f"{plan.get('summary', '')} on the least busy GPU of tomo2/tomo3. "
                   f"Reply `confirm` within {self._CONFIRM_S} s, or `cancel`.")
        return True

    def _run_recon(self, channel, thread, user, pend):
        LOGGER.warning("recon %s CONFIRMED by %s", pend["path"], user)
        res = self._tool("start_reconstruction")(path=pend["path"])
        LOGGER.warning("recon %s start result: %s", pend["path"], res)
        if not res.get("success"):
            self._post(channel, thread, f"{self._tag(user)}:x: Could not start: {res.get('error', res)}")
            return True
        self._announce_jobs(channel, thread, user, res)
        return True

    def _announce_jobs(self, channel, thread, user, res):
        """Say what started and watch every job (one per GPU for an experiment)."""
        jobs = res.get("jobs") or [res]
        if len(jobs) > 1 or res.get("n_files"):
            lines = [f"• `{j['job_id']}` on *{j['host']}* GPU {j['gpu']}"
                     + (f" ({j['n_files']} files)" if j.get("n_files") else "") for j in jobs]
            self._post(channel, thread, ":rocket: Started " + str(len(jobs)) + " job(s) for "
                       f"{res.get('n_files', '?')} file(s):\n" + "\n".join(lines)
                       + "\nI'll post here as each one finishes.")
        else:
            self._post(channel, thread,
                       f":rocket: Started job `{res['job_id']}` ({res['kind']}) on "
                       f"*{res['host']}* GPU {res['gpu']}. I'll post here when it finishes.")
        for j in jobs:
            threading.Thread(target=self._watch_recon, args=(channel, thread, j, user),
                             daemon=True).start()

    def _watch_recon(self, channel, thread, job, user=None):
        """Poll the job and report back when it ends (a few minutes to hours)."""
        self._watchers += 1
        try:
            self._watch_recon_inner(channel, thread, job, user)
        finally:
            self._watchers -= 1

    def _watch_recon_inner(self, channel, thread, job, user=None):
        status = self._tool("reconstruction_job_status")
        deadline = time.monotonic() + 6 * 3600
        unknown = 0
        while time.monotonic() < deadline:
            time.sleep(30)
            try:
                st = status(job_id=job["job_id"])
            except Exception:
                continue
            state = st.get("state")
            unknown = unknown + 1 if state == "unknown" else 0
            if state in ("done", "failed") or unknown >= 3:
                break
        else:
            self._post(channel, thread, f"{self._tag(user)}:hourglass: Job `{job['job_id']}` is still running after 6 h.")
            return
        mins = st.get("elapsed_min")
        if state == "done":
            self._post(channel, thread,
                       f"{self._tag(user)}:white_check_mark: Reconstruction `{job['job_id']}` finished "
                       f"in {mins} min on {job['host']}.")
            if job["kind"] == "ai-full":
                try:
                    img = self._tool("view_reconstruction")(path=job["path"])
                    if img.get("image_base64"):
                        import base64
                        self.app.client.files_upload_v2(
                            channel=channel, thread_ts=thread,
                            content=base64.b64decode(img["image_base64"]),
                            filename=f"recon_{job['job_id']}.png",
                            title=f"middle slice, {os.path.basename(job['path'])}")
                except Exception as ex:
                    LOGGER.warning("recon image upload failed: %s", ex)
        else:
            tail = (st.get("log_tail") or "")[-500:]
            self._post(channel, thread,
                       f"{self._tag(user)}:x: Reconstruction `{job['job_id']}` {state} after {mins} min "
                       f"(host {job['host']}).\n```{tail}```")
        if job.get("experiment"):
            try:
                pr = self._tool("experiment_progress")(experiment=job["experiment"])
                if not pr.get("error"):
                    self._post(channel, thread,
                               f":bar_chart: {os.path.basename(pr['experiment'])}: "
                               f"{pr['n_done']}/{pr['n_files']} reconstructed ({pr['percent']}%).")
            except Exception:
                pass

    _AUTO_CMD = re.compile(
        r"^auto[- ]?confirm\s+(on|off|status)(?:\s+(\d+)\s*(?:min|m)?)?$", re.I)
    _AUTO_DEFAULT_MIN, _AUTO_MAX_MIN = 60, 480

    def _auto_active(self, user) -> bool:
        return (user in self.cfg["bot_manager"]
                and time.monotonic() < self.auto_confirm_until)

    def _auto_command(self, channel, thread, user, m) -> bool:
        """`autoconfirm on [minutes] | off | status`, manager only. Parsed here
        (never by the model), off by default, never persisted, expires."""
        if user not in self.cfg["bot_manager"]:
            self._post(channel, thread, "That action is not enabled for your account.")
            return True
        what = m.group(1).lower()
        if what == "on":
            mins = min(int(m.group(2) or self._AUTO_DEFAULT_MIN), self._AUTO_MAX_MIN)
            self.auto_confirm_until = time.monotonic() + mins * 60
            LOGGER.warning("AUTO-CONFIRM ON for %d min by %s", mins, user)
            self._post(channel, thread,
                       f":rotating_light: *Auto-confirm is ON for {mins} min.* Your writes "
                       "(motors, PVs, scans, IOCs, reconstructions) will run WITHOUT asking. "
                       "Send `autoconfirm off` to stop. It also resets when the bot restarts.")
        elif what == "off":
            self.auto_confirm_until = 0.0
            LOGGER.warning("AUTO-CONFIRM OFF by %s", user)
            self._post(channel, thread, ":lock: Auto-confirm is OFF. Every write asks for `confirm`.")
        else:
            left = self.auto_confirm_until - time.monotonic()
            self._post(channel, thread,
                       f":rotating_light: Auto-confirm is ON, {int(left // 60) + 1} min left."
                       if left > 0 else ":lock: Auto-confirm is OFF.")
        return True

    def _confirm_in_slack(self, channel, thread, user, message) -> bool:
        """Confirmation callback for the manager's write tools: post what is
        about to happen and block until `confirm`/`cancel` from that user."""
        key = (channel, thread)
        if self._auto_active(user):
            LOGGER.warning("manager write AUTO-CONFIRMED (%s): %s", user,
                           " ".join(message.split())[:300])
            self._post(channel, thread, f":zap: auto-confirmed:\n```{message.strip()}```")
            return True
        pend = {"user": user, "event": threading.Event(), "approved": False}
        self.pending_tool[key] = pend
        LOGGER.warning("manager write awaiting confirm (%s): %s", user,
                       " ".join(message.split())[:300])
        self._post(channel, thread,
                   f"{self._tag(user)}:warning: *Confirm?*\n```{message.strip()}```\n"
                   f"Reply `confirm` within {self._CONFIRM_S} s, or `cancel`.")
        pend["event"].wait(self._CONFIRM_S)
        self.pending_tool.pop(key, None)
        if pend["approved"]:
            LOGGER.warning("manager write CONFIRMED by %s", user)
        else:
            LOGGER.warning("manager write NOT confirmed (%s)",
                           "timeout" if not pend["event"].is_set() else "cancelled")
            if not pend["event"].is_set():
                self._post(channel, thread, f"{self._tag(user)}Confirmation timed out; nothing was done.")
        return pend["approved"]

    def _agent_answer(self, channel: str, thread: str, text: str, user=None):
        from .chat import (build_agent_config, _chat_anthropic, _chat_openai,
                           _trim_history, _flatten_history, _to_history_message,
                           _is_turn_start,
                           PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI)
        from .subagents import WORKER_CTX

        cfg = build_agent_config()
        if cfg is None:
            self._post(channel, thread, "AI agent not configured (model / URL "
                       "missing in ~/.pystream/agent_settings.json).")
            return
        self._apply_model(cfg)
        manager = bool(user) and user in self.cfg["bot_manager"]
        tool_ctx = _read_only_tool_ctx(
            cfg["tool_ctx"], MANAGER_WRITE_TOOLS if manager else frozenset())
        mgr = " ".join(f"<@{u}>" for u in self.cfg["bot_manager"]) or "(none configured)"
        system = (cfg["system_prompt"].rstrip() + "\n\n"
                  + SLACK_PROMPT.replace("{MANAGER_MENTION}", mgr))
        if manager:
            system += "\n" + MANAGER_PROMPT
        confirm_cb = ((lambda _title, msg: self._confirm_in_slack(channel, thread, user, msg))
                      if manager else (lambda *_a: False))
        proto = cfg["protocol"]
        key = f"{channel}:{thread}"
        with self.lock:
            hist = list(self.history.get(key, []))
            if self.history_proto.get(key) not in (None, proto):
                hist = _flatten_history(hist)
        hist = _trim_history(hist, _HISTORY_TURNS)

        thinking = self._post(channel, thread, "_looking…_")
        images: list = []
        last_edit = [0.0]

        def emit_tool(name, args, result):
            if result is None:
                now = time.monotonic()
                if now - last_edit[0] > 1.5:      # Slack rate limits
                    last_edit[0] = now
                    try:
                        self.app.client.chat_update(
                            channel=channel, ts=thinking["ts"],
                            text=f"_looking… ({name})_")
                    except Exception:
                        pass
            elif isinstance(result, dict) and result.get("image_base64"):
                images.append((name, result["image_base64"]))
            if (name in ("start_experiment_reconstruction", "start_reconstruction")
                    and isinstance(result, dict) and result.get("success")):
                # model-started jobs are watched too (completion posts in this thread)
                for j in (result.get("jobs") or [result]):
                    threading.Thread(target=self._watch_recon, daemon=True,
                                     args=(channel, thread, j, user)).start()

        WORKER_CTX.emit_tool = emit_tool
        WORKER_CTX.confirm = lambda *_a: False   # sub-agents never get write access
        turn: list = []
        try:
            fn = _chat_anthropic if proto == PROTOCOL_ANTHROPIC else _chat_openai
            if proto not in (PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI):
                raise ValueError(f"unknown protocol {proto!r}")
            answer, _usage = fn(cfg["url"], cfg["key"], cfg["model"], system,
                                hist, text, emit_tool, confirm_cb,
                                tool_ctx, turn_sink=turn)
        finally:
            for attr in ("emit_tool", "confirm"):
                if hasattr(WORKER_CTX, attr):
                    delattr(WORKER_CTX, attr)

        try:
            entries = [_to_history_message(m) for m in turn]
        except Exception:
            entries = []
        if not entries or not _is_turn_start(entries[0]):
            entries = [{"role": "user", "content": text},
                       {"role": "assistant", "content": answer or ""}]
        with self.lock:
            old = self.history.get(key, [])
            if self.history_proto.get(key) not in (None, proto):
                old = _flatten_history(old)
            self.history[key] = _trim_history(old + entries, _HISTORY_TURNS)
            self.history_proto[key] = proto

        self.app.client.chat_update(channel=channel, ts=thinking["ts"],
                                    text=_md_to_slack(answer or "(no answer)")[:39000])
        for name, b64 in images[:3]:
            import base64
            try:
                self.app.client.files_upload_v2(
                    channel=channel, thread_ts=thread,
                    content=base64.b64decode(b64),
                    filename=f"{name}_{time.strftime('%H%M%S')}.png",
                    title=name.replace("_", " "))
            except Exception as ex:
                LOGGER.warning("image upload failed: %s", ex)

    def run(self):
        from slack_bolt.adapter.socket_mode import SocketModeHandler
        LOGGER.info("Slack bridge connected as %s (read-only, %d tools; IOC admins: %d, recon admins: %d, manager: %d)",
                    self.bot_user, len(READ_ONLY_TOOLS), len(self.cfg["ioc_admins"]),
                    len(self.cfg["recon_admins"]), len(self.cfg["bot_manager"]))
        note = os.environ.pop("BOT_RESTART_NOTIFY", "")
        if note.count("|") == 2:
            ch, th, usr = note.split("|")
            try:
                self._post(ch, th, f"{self._tag(usr)}:white_check_mark: Back online "
                                   f"({len(READ_ONLY_TOOLS)} read tools).")
            except Exception as ex:
                LOGGER.warning("restart notice failed: %s", ex)
        SocketModeHandler(self.app, self.cfg["app_token"],
                          proxy=self.cfg.get("slack_proxy")).start()


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        import slack_bolt  # noqa: F401
    except ImportError:
        sys.exit("slack_bolt not installed: pip install 'beamline-agent[slack]'")
    SlackBridge(_load_bridge_config()).run()


if __name__ == "__main__":
    main()
