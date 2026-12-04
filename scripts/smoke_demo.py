#!/usr/bin/env python3
"""End-to-end smoke for a running docker compose demo."""

import datetime
import json
import os
import urllib.request

QC = os.environ.get("QC_URL", "http://127.0.0.1:8722")
COIN = os.environ.get("PRAIDCOIN_URL", "http://127.0.0.1:8080")
TOKEN = os.environ.get("PRAIDCOIN_API_TOKEN", "demo-token-change-me")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(url, payload=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with OPENER.open(req, timeout=10) as response:
        return json.load(response)


today = datetime.date.today().isoformat()
assert request(QC + "/api/health") == {"ok": True, "demo": True}
assert request(COIN + "/health") == {"ok": True, "demo": True}
employees = request(QC + "/api/employees")
assert len(employees) == 3
result = request(QC + "/api/round", {
    "date": today,
    "source": "demo_smoke",
    "results": [{
        "workshop": "AREA_A",
        "check_id": "clean",
        "ok": False,
        "violations": [{
            "code": "CLEAN_FAIL",
            "employee_id": 900001,
            "comment": "Демонстрационная проверка",
            "photos": []
        }]
    }]
})
assert result["ok"], result
created = result["created"][0]
coin_reply = created["pridecoin"]["operations"][0]
assert coin_reply["notification"]["status"] == "sent"
client_id = "qc-" + str(created["bitrix_id"]) + "-900001"
duplicate = request(COIN + "/api/operations", {
    "type": "late",
    "ladder": False,
    "amount": 100,
    "employeeBitrixId": "900001",
    "reason": "Демонстрационная проверка",
    "actor": "demo",
    "clientOpId": client_id
}, TOKEN)
assert duplicate["duplicate"] is True
assert duplicate["notification"]["status"] == "already_sent"
state = request(COIN + "/api/state")
matches = [op for op in state["operations"] if op.get("clientOpId") == client_id]
assert len(matches) == 1
stats = request(QC + "/api/stats?date_from=" + today + "&date_to=" + today)
assert stats["total"]["count"] >= 1
print(json.dumps({
    "ok": True,
    "incidentId": created["bitrix_id"],
    "coinOperationId": coin_reply["operationId"],
    "notification": coin_reply["notification"]["status"],
    "duplicate": duplicate["duplicate"],
    "statsCount": stats["total"]["count"]
}, ensure_ascii=False))
