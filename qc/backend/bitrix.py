"""Small Bitrix REST client with a file-backed demo implementation."""

import json
import os
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

BASE = Path(__file__).resolve().parents[1]
DEMO_MODE = os.environ.get("DEMO_MODE", "1") == "1"
DEMO_FILE = Path(os.environ.get("DEMO_DATA_FILE", BASE / "data" / "demo-bitrix.json"))
DEMO_SEED = BASE / "config" / "demo_seed.json"
_LOCK = threading.Lock()


class BitrixError(Exception):
    pass


def _write_demo(state: dict) -> None:
    DEMO_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DEMO_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DEMO_FILE)


def _read_demo() -> dict:
    if DEMO_FILE.exists():
        return json.loads(DEMO_FILE.read_text(encoding="utf-8"))
    seed = json.loads(DEMO_SEED.read_text(encoding="utf-8"))
    state = {"nextItemId": 1, "nextMessageId": 1, "users": seed["users"],
             "items": [], "messages": []}
    _write_demo(state)
    return state


class Bitrix:
    def __init__(self, webhook_url: str | None = None):
        self.demo = DEMO_MODE
        self.webhook = ""
        if not self.demo:
            value = webhook_url or os.environ.get("BITRIX_WEBHOOK", "")
            if not value:
                raise BitrixError("BITRIX_WEBHOOK is required when DEMO_MODE=0")
            self.webhook = value.rstrip("/") + "/"

    def call(self, method: str, params: dict | None = None) -> dict:
        if self.demo:
            return self._demo_call(method, params or {})
        url = self.webhook + method
        data = json.dumps(params or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 503 and attempt < 2:
                    time.sleep(2)
                    continue
                raise BitrixError(f"HTTP {exc.code} on {method}: {body}") from exc
            except urllib.error.URLError as exc:
                if attempt < 2:
                    time.sleep(2)
                    continue
                raise BitrixError(f"Connection error on {method}: {exc.reason}") from exc
        if "error" in result:
            raise BitrixError(f"{method}: {result['error']}: {result.get('error_description', '')}")
        return result

    def _demo_call(self, method: str, params: dict) -> dict:
        with _LOCK:
            state = _read_demo()
            if method == "crm.item.add":
                item = dict(params.get("fields") or {})
                item["id"] = state["nextItemId"]
                state["nextItemId"] += 1
                state["items"].append(item)
                _write_demo(state)
                return {"result": {"item": item}}
            if method in ("im.message.add", "im.notify.personal.add", "im.notify"):
                message_id = f"demo-message-{state['nextMessageId']}"
                state["nextMessageId"] += 1
                state["messages"].append({"id": message_id, "method": method, "params": params})
                _write_demo(state)
                return {"result": message_id}
        raise BitrixError(f"Demo method is not implemented: {method}")

    def call_all(self, method: str, params: dict | None = None, key: str = "items") -> list:
        if self.demo:
            state = _read_demo()
            if method == "user.get":
                return list(state["users"])
            if method == "crm.item.list":
                filters = (params or {}).get("filter") or {}
                start = next((v for k, v in filters.items() if str(k).startswith(">=")), "")
                end = next((v for k, v in filters.items() if str(k).startswith("<=")), "")
                date_field = next((str(k)[2:] for k in filters if str(k).startswith(">=")), "")
                return [item for item in state["items"]
                        if not date_field or start <= str(item.get(date_field, "")) <= end]
            raise BitrixError(f"Demo list method is not implemented: {method}")

        params = dict(params or {})
        out = []
        start = 0
        while True:
            params["start"] = start
            resp = self.call(method, params)
            items = resp["result"]
            if isinstance(items, dict):
                items = items.get(key, [])
            if not items:
                break
            out.extend(items)
            nxt = resp.get("next")
            if nxt is None:
                break
            start = nxt
            time.sleep(0.3)
        return out
