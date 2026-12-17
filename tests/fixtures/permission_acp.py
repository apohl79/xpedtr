import json
import sys


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


prompt_id = None
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        send({"id": message["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif message.get("method") == "session/new":
        send({"id": message["id"], "result": {"sessionId": "session-1"}})
    elif message.get("method") == "session/prompt":
        prompt_id = message["id"]
        send({
            "id": "request-1",
            "method": "session/request_permission",
            "params": {
                "sessionId": "session-1",
                "toolCall": {
                    "toolCallId": "call-1",
                    "_meta": {"claudeCode": {"toolName": "WebFetch"}},
                    "rawInput": {"url": "https://example.test/"},
                },
                "options": [
                    {"optionId": "yes", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "no", "name": "Reject", "kind": "reject_once"},
                ],
            },
        })
    elif message.get("id") == "request-1":
        send({
            "method": "session/update",
            "params": {
                "sessionId": "session-1",
                "update": {"sessionUpdate": "fixture", "permission": message["result"]["outcome"]},
            },
        })
        send({"id": prompt_id, "result": {"stopReason": "end_turn"}})
