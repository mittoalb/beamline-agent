"""Console chat with the local model: the `gemma` / `local-chat` commands.

    gemma                         interactive chat
    gemma "question"              one answer, then exit
    cat run.log | gemma "list the errors"
    gemma -m llama3.1:8b          another installed model

In the chat: /bye (or Ctrl-D) quits, /clear forgets the conversation,
/model NAME switches model, /models lists them, Ctrl-C stops an answer.
The model runs where config.py says (e.g. on the GPU host, through an ssh
tunnel); the chat itself runs here.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import INSTALLED, INSTALL_HINT


def _stream(cl, model, messages) -> str:
    out = []
    try:
        for chunk in cl.chat(model=model, messages=messages, stream=True):
            piece = chunk.message.content or ""
            out.append(piece)
            sys.stdout.write(piece)
            sys.stdout.flush()
    except KeyboardInterrupt:
        sys.stdout.write("  [stopped]")
    sys.stdout.write("\n")
    return "".join(out)


def main(argv=None) -> int:
    if not INSTALLED:
        print(INSTALL_HINT, file=sys.stderr)
        return 1
    from . import config

    ap = argparse.ArgumentParser(prog=os.path.basename(sys.argv[0]),
                                 description="Chat with the local model.")
    ap.add_argument("-m", "--model", help="model name (default: config / first installed)")
    ap.add_argument("prompt", nargs="*", help="one-shot question (otherwise interactive)")
    a = ap.parse_args(argv)

    c = config.load()
    if c is None:
        print("no local model found: start Ollama here, or set the GPU host in "
              f"{config.CONFIG_FILE}", file=sys.stderr)
        return 1
    url, err = config.base_url(c)
    if err:
        print(err, file=sys.stderr)
        return 1
    cl = config.client(url)
    model = a.model or config.pick_model(c, cl)
    if not model:
        print(f"no model installed on {c['host']}", file=sys.stderr)
        return 1

    piped = "" if sys.stdin.isatty() else sys.stdin.read()
    if a.prompt or piped:
        q = " ".join(a.prompt) or "Summarise this."
        content = q + (f"\n\n--- input ---\n{piped}" if piped else "")
        return 0 if _stream(cl, model, [{"role": "user", "content": content}]) else 1

    try:
        import readline  # noqa: F401  (line editing + history)
    except ImportError:
        pass
    print(f"{model} on {c['host']} - /bye or Ctrl-D to quit, /clear, /model NAME, "
          "/models. The first answer may take ~30 s while the model loads.")
    messages: list = []
    while True:
        try:
            line = input(">>> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("/bye", "/exit", "/quit"):
            return 0
        if line == "/clear":
            messages = []
            print("(conversation cleared)")
            continue
        if line == "/models":
            try:
                for m in cl.list().models:
                    print(("* " if m.model == model else "  ") + m.model)
            except Exception as ex:
                print(f"cannot list models: {ex}")
            continue
        if line.startswith("/model"):
            parts = line.split(maxsplit=1)
            if len(parts) == 2:
                model = parts[1]
            print(f"model: {model}")
            continue
        messages.append({"role": "user", "content": line})
        try:
            reply = _stream(cl, model, messages)
        except Exception as ex:
            print(f"error: {ex}")
            messages.pop()
            continue
        messages.append({"role": "assistant", "content": reply})


if __name__ == "__main__":
    sys.exit(main())
