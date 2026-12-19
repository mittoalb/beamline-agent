# beamline-agent

AI-agent chat + sub-agent dispatch + status monitor + image viewers for
APS beamline tools. Currently hosted in-process by
[pystream](https://github.com/mittoalb/pystream) — pluggable into any
Qt app via the `HostContext` protocol.

## What's inside

- **Chat panel** — the pystream "AI Agent" dock; talks to Anthropic or
  OpenAI, with tool-use loop + parallel turns + persistent history.
- **Sub-agent dispatch** — `spawn_subagent(kind, task)` delegates to
  specialists (reconstruction, physicist, chemist, beamline_operator).
- **Agents panel** — live tree of every AI agent process running on the
  beamline (main + spawned sub-agents + cross-machine workers).
- **Console** — wire trace of every tool call + result, with an
  in-flight timer for long-running work.
- **Image viewer** — agent-only PNG/TIFF/NPY viewer (no toolbar
  button; the agent calls `view_image(path)`).
- **HDF5 viewer helper** — same for `.h5` files (via the host).
- **Task recorder** — captures motor sequences + detector frames so
  the agent can replay them later.
- **Learned-note store** — `save_learned_note` writes to the
  package's git checkout so notes propagate on `git pull`.
- **Instruction docs** (`context_docs/*.md`) ship inside the package
  and auto-deploy to `~/.pystream/docs/` on first launch.
- **Machine status** *(optional, needs [lamn](https://github.com/mittoalb/lamn))*
  — `machine_status`: online/offline, CPU / memory / GPU load and disk
  space of the beamline and analysis computers. See
  [Machine status](#machine-status-optional).
- **Local model helper** *(optional, `[full]`)* — `ask_local_model`
  hands simple reading jobs (long logs, text) to a local Ollama model to
  save cloud tokens, plus the `gemma` / `local-chat` console chat. See
  [Local model](#local-model-optional).

## Install

```bash
pip install .            # standard (includes the EPICS packages the tools need)
pip install .[full]      # standard + local model
```

| Extra | Adds | Enables |
|---|---|---|
| `slack` | slack_bolt | `beamline-agent-slack`, the Slack status bot |
| `local` | ollama | `ask_local_model` helper, `gemma` / `local-chat` commands |
| `full` | ollama | standard + local model (same as `local`) |
| `dev` | pytest, pytest-qt | tests |

Every optional feature is used only if it is installed **and** what it
needs is actually there (e.g. a reachable model); otherwise it simply does
not appear and the agent works as before. Use `pip install -e .` for a
development checkout.

## Use from pystream (the current primary host)

pystream lists `beamline-agent` as an optional dep. Install both and the
"AI Agent" dock, `👥 Agents`, `📜 Console`, and `🎥 Task Rec` buttons
appear in pystream automatically. Don't install `beamline-agent` and
pystream keeps working — just without those buttons.

## Use from another Qt app

```python
from beamline_agent import mount, HostContext

class MyApp(QMainWindow):
    def __init__(self):
        super().__init__()
        ...  # your normal main window setup
        host = HostContext(
            main_window       = self,
            live_frame        = lambda: self.get_current_frame(),
            frame_signal      = self.new_frame,          # pyqtSignal(np.ndarray)
            open_hdf5_viewer  = self._open_hdf5,
            open_plugin       = self._open_my_plugin,
            active_beamline   = "bl32ID",
        )
        mount(host)   # adds the chat dock + toolbar buttons to `self`
```

The `HostContext` protocol lets the agent use whatever the host offers
and gracefully degrade for anything absent (a host that doesn't provide
`live_frame` just won't have the live-image tool in the catalog).

## Which tool packages the agent sees — `~/.pystream/agent_packages.json`

At chat startup the agent reads `~/.pystream/agent_packages.json`, a
plain user-editable list of Python package names. For each entry the
agent tries to `import` it, then probes for what the package offers by
convention:

- **`<pkg>.data_dir()`** returns a directory → the tree is recursively
  mirrored into `~/.pystream/procedures/`. (Pattern used by
  [beamlines-procedures](https://github.com/mittoalb/beamlines-procedures).)
- **`AGENTS.md`** at the package's repo root → copied to
  `~/.pystream/docs/<pkg>_AGENTS.md` so the agent can `read_file` it
  via a predictable path.

Packages not installed on this host are **skipped silently** — a
superset list is safe. Nothing about which packages to look at is
hardcoded inside beamline-agent; this file is the single source of
truth. To add or remove a package, edit the file — no code change.

**First launch** writes an empty template to
`~/.pystream/agent_packages.json` with just an explanatory `_comment`
and `"packages": []`. The user fills in the list.

**An example config** ships inside the package at
[`src/beamline_agent/examples/agent_packages.json`](src/beamline_agent/examples/agent_packages.json)
with the common APS beamline packages already listed
(`pystream`, `bl_gui`, `xanes_gui`, `tomogui`, `beamlines_procedures`).

Copy it into place with:

```bash
python -c "from beamline_agent.context import copy_example_agent_packages; copy_example_agent_packages()"
```

or manually:

```bash
python -c "import beamline_agent, os; print(os.path.join(os.path.dirname(beamline_agent.__file__), 'examples', 'agent_packages.json'))" \
  | xargs -I {} cp {} ~/.pystream/agent_packages.json
```

Then edit `~/.pystream/agent_packages.json` to keep only the packages
you have installed. Restart pystream — the new set of tools + procedures
is discovered on next chat.

## Local model (optional)

Install with `pip install .[full]` (or `.[local]`). A local model then
works **for** the agent: the agent passes it file paths or text and a
precise question ("list the ERROR lines and the final status") and gets
back only the short answer, so those files never go to the cloud model.
The agent keeps all judgement and decisions. Small local models such as
gemma3 cannot call tools, so they are never the agent itself — to run the
agent entirely on a local model see
[context_docs/local_models.md](src/beamline_agent/context_docs/local_models.md).

**Where the model is**

- An Ollama server on the same machine is found automatically.
- A model on another machine (typically the GPU host) is configured in
  `~/.pystream/local_model.json`:

  ```json
  {"host": "gpuhost", "port": 11434, "model": "gemma3:27b",
   "dir": "/path/to/ollama",
   "read_roots": ["/data", "~/logs"]}
  ```

  Other machines reach it through an ssh tunnel (localhost:port+1 →
  host:port) opened on demand; key-based ssh to the host is required.
  If the server is down and `dir` holds an `ollama_ctl.sh`, it is started
  with `ollama_ctl.sh start`. `"enabled": false` turns the feature off.

**Safety**: the helper reads only files under `read_roots` (default
`~/logs`, `~/.pystream`), text only, and refuses anything that looks like
a credential — it is also offered over Slack, where `read_file` is not.
If the model stops answering, the tool is hidden for 5 minutes and the
agent does the work itself.

**Console chat**

```bash
gemma                               # interactive; /bye or Ctrl-D quits
gemma "question"                    # one answer
cat run.log | gemma "list the errors"
gemma -m llama3.1:8b                # another installed model
```

In the chat: `/clear` forgets the conversation, `/models` lists models,
`/model NAME` switches, Ctrl-C stops an answer. `local-chat` is the same
command under a model-neutral name.

## Machine status (optional)

When the [lamn](https://github.com/mittoalb/lamn) package is installed
(`pip install .` in its checkout) and a lamn server is reachable, the agent
gets a read-only `machine_status` tool: every monitored computer with
online/offline state, CPU %, memory %, GPU model and load, and disk space per
mount, plus an "attention" list (offline machines, disks at 90% or more).
`machine_status(host="tomo3")` gives one machine in detail.

The server address comes from lamn: `server_url` in `~/.lamn_config.json`
or `$LAMN_URL` (default `http://127.0.0.1:8000`). Without lamn, or while its
server is down, the tool is not offered.

