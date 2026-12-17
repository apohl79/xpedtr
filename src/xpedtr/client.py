from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .daemon import home_path


class Client:
    def execute(
        self, operation: str, params: dict[str, Any], *, factory_id: str | None = None
    ) -> Any:
        try:
            runtime = json.loads((home_path() / "daemon.json").read_text())
            port = runtime["port"]
            token = runtime["token"]
            if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str):
                raise ValueError("invalid daemon runtime file")
        except FileNotFoundError as error:
            raise RuntimeError("Xpedtr daemon is not running; start it with 'xpedtr serve'") from error
        except (KeyError, json.JSONDecodeError) as error:
            raise RuntimeError("invalid daemon runtime file") from error
        body = json.dumps({"operation": operation, "params": params, "factory_id": factory_id}).encode()
        request = Request(
            f"http://127.0.0.1:{port}/api/execute",
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=900 if operation == "harness.test" else 30) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                message = json.load(error).get("error", str(error))
            except (ValueError, AttributeError):
                message = str(error)
            raise RuntimeError(message) from error
        except URLError as error:
            raise RuntimeError("cannot connect to Xpedtr daemon; start it with 'xpedtr serve'") from error
