#!/usr/bin/python3
"""A stand-in agent CLI: reads its prompt as the real one would get it and answers in the
real one's output format. The prompt says what to do: "sleep N" waits N seconds first,
"exit N" fails with code N; anything else answers at once."""
import json
import os
import sys
import time

cli = os.path.basename(sys.argv[0])
args = sys.argv[1:]
prompt = args[args.index("-p") + 1] if cli == "claude" else args[-1]
words = prompt.split()
if words[:1] == ["sleep"]:
    time.sleep(int(words[1]))
if words[:1] == ["exit"]:
    print("stand-in failing as asked", file=sys.stderr)
    sys.exit(int(words[1]))
answer = f"stand-in {cli}: uid {os.getuid()}, cwd {os.getcwd()}, home {os.environ.get('HOME')}, prompt {prompt!r}"
if cli == "codex":
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": answer}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
else:
    print(json.dumps({"type": "result", "result": answer, "is_error": False}))
