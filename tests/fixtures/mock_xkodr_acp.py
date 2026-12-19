import json
import os
import sys
from pathlib import Path
from urllib.request import Request, urlopen


def check_board(server, text):
    if not text.startswith('Xpedtr connection check only.'):
        return False
    token_file = Path(server['args'][-1])
    port = json.loads((token_file.parents[2] / 'daemon.json').read_text())['port']
    args, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
    request = Request(f'http://127.0.0.1:{port}/mcp/', data=json.dumps({
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'factory.context', 'arguments': args},
    }).encode(), headers={'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                          'Authorization': 'Bearer ' + token_file.read_text().strip()})
    with urlopen(request, timeout=5) as response:
        assert not json.load(response)['result'].get('isError')
    return True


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
        servers = params["mcpServers"]
        send({"method": "session/update", "params": {
            "sessionId": session,
            "update": {"sessionUpdate": "fixture", "setup": params, "secret_present": "XPEDTR_TEST_SECRET" in os.environ},
        }})
        send({"id": message["id"], "result": {"sessionId": session} if method == "session/new" else {}})
    elif method == "session/prompt":
        if message["params"]["prompt"][0]["text"].startswith("Xpedtr connection check only."):
            check_board(servers[0], message["params"]["prompt"][0]["text"])
            send({"id": message["id"], "result": {"stopReason": "end_turn"}})
            continue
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
