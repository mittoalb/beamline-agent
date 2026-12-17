"""Optional local-model features (install with `pip install .[full]`).

  helper  ask_local_model: the agent hands simple reading jobs (logs, long
          text) to a local model to save cloud tokens
  chat    `gemma` / `local-chat`: interactive console chat with the model

Both talk to an Ollama server, on this machine or on a GPU host configured in
~/.pystream/local_model.json (see config.py). Without the extra (no `ollama`
package) nothing here is imported by the agent and the features do not exist.
"""

from importlib.util import find_spec

INSTALLED = find_spec("ollama") is not None
INSTALL_HINT = "local-model features are not installed: pip install 'beamline-agent[full]'"
