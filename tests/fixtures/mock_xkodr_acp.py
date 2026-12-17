import json
import os
import sys


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


pending = None
session = "mock-session"
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method and os.environ.get("MOCK_ACP_LOG"):
        with open(os.environ["MOCK_ACP_LOG"], "a") as log:
            log.write(method + "\n")
    if method == "initialize":
        send({"id": message["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True, "mcpCapabilities": {"http": True}},
        }})
    elif method in ("session/new", "session/load"):
        params = message["params"]
        send({"method": "session/update", "params": {
            "sessionId": session,
            "update": {"sessionUpdate": "fixture", "setup": params, "secret_present": "XPEDTR_TEST_SECRET" in os.environ},
        }})
        send({"id": message["id"], "result": {"sessionId": session} if method == "session/new" else {}})
    elif method == "session/prompt":
        if os.environ.get("MOCK_ACP_PROMPT_LOG"):
            with open(os.environ["MOCK_ACP_PROMPT_LOG"], "a") as log:
                log.write(json.dumps(message["params"]["prompt"][0]["text"]) + "\n")
        if pending is not None:
            send({"id": message["id"], "error": {"code": -32000, "message": "concurrent prompt"}})
            continue
        pending = message
        send({"id": "permission-1", "method": "session/request_permission", "params": {
            "sessionId": session,
            "toolCall": {"toolCallId": "fixture-call"},
            "options": [
                {"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                {"optionId": "no", "name": "Reject", "kind": "reject_once"},
            ],
        }})
    elif message.get("id") == "permission-1" and pending is not None:
        send({"method": "session/update", "params": {
            "sessionId": session,
            "update": {
                "sessionUpdate": "fixture",
                "prompt": pending["params"]["prompt"][0]["text"],
                "permission": message["result"]["outcome"],
            },
        }})
        send({"id": pending["id"], "result": {"stopReason": "end_turn"}})
        pending = None
