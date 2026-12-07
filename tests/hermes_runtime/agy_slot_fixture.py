"""Slot worker on the real ``agy_slot.operate`` path with an inert ACP agent instead of the CLI.

``<hold dir> start <action> <generation> <fd> <config>`` mirrors ``agy_local_worker.command``:
the namespace, keyring bus and CLI jail are replaced; the slot lock, frame and ACP broker are real.
A prompt containing ``HOLD<dir>`` (and a login) touches ``dir/held`` and waits for a writer
on the FIFO ``dir/release`` before answering, so a test can keep the slot busy.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import traceback

ROOT = Path(__file__).resolve().parents[2]
MODEL = "gemini-4-neon"


def send(row):
    print(json.dumps({"jsonrpc": "2.0", **row}), flush=True)


def receive(method):
    request = json.loads(sys.stdin.readline())
    assert request["method"] == method, request
    return request


def hold(directory):
    (Path(directory) / "held").touch()
    with open(Path(directory) / "release", "rb") as fifo:
        fifo.read()


def agent():
    request = receive("initialize")
    send({"id": request["id"], "result": {"protocolVersion": 1,
          "agentCapabilities": {"mcpCapabilities": {"http": True}}}})
    request = receive("session/new")
    options = [{"id": "model", "currentValue": MODEL, "options": [{"value": MODEL, "name": "Gemini 4 Neon"}]}]
    send({"id": request["id"], "result": {"sessionId": "fixture", "configOptions": options}})
    prompt = receive("session/prompt")
    text = prompt["params"]["prompt"][0]["text"]
    if held := re.search(r"HOLD<([^>]+)>", text):
        hold(held.group(1))
    answer = re.search(r"ANSWER<(\w+)>", text).group(1)
    send({"method": "session/update", "params": {"sessionId": "fixture", "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": answer}}}})
    send({"id": prompt["id"], "result": {"stopReason": "end_turn"}})


def worker(hold_dir, action, generation, descriptor):
    sys.path.insert(0, str(ROOT))
    from hermes_runtime.standalone import agy_slot
    from hermes_runtime.standalone.agy_runtime import LOGIN_COMMAND

    @contextmanager
    def bus(_store, _scratch):
        yield "unix:path=/fixture-bus"

    agy_slot.private_keyring = bus
    # The launcher below sets the agent's whole environment, as the real jail does.
    agy_slot.child_environment = lambda home: {"HOME": str(home), "LANG": "C.UTF-8"}
    agy_slot.agy_acp_worker.acp_settings = lambda _home: None

    def launcher(_home, _workdir, _bus, argv, environment):
        mode = ["login", hold_dir] if tuple(argv) == LOGIN_COMMAND else ["agent"]
        return [sys.executable, "-I", __file__, *mode], environment

    # Like local_namespace: the host passes the slot as a directory descriptor.
    os.fchdir(int(descriptor))
    os.close(int(descriptor))
    try:
        return agy_slot.operate(action, generation, auth=Path(os.getcwd()), launcher=launcher)
    except Exception as error:
        traceback.print_exc()  # reaches the test through the child's stderr
        return agy_slot.exit_status(error)


if __name__ == "__main__":
    if sys.argv[1] == "agent":
        agent()
    elif sys.argv[1] == "login":
        hold(sys.argv[2])
    else:
        hold_dir, start, action, generation, descriptor, _config = sys.argv[1:]
        assert start == "start"
        raise SystemExit(worker(hold_dir, action, generation, descriptor))
