"""Адаптер событий.

Единый формат события (ТЗ §3.1) и независимые выходы:
  - BitrixOutput  — пишет нарушение в смарт-процесс «НАРУШЕНИЯ» (активен);
  - PridecoinOutput — начисление антикоинов/коинов в ПРАЙДКОЙН (заглушка,
    включается, когда у ПРАЙДКОЙНа появится API — см. ТЗ §4).

Новый выход добавляется классом с методом send(event, **extra) и регистрацией
в Dispatcher; остальной код не меняется.
"""

import json
import os

from bitrix import Bitrix

_CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "bitrix_ids.json")


def make_event(date: str, workshop: str, violation_type: str, amount: int,
               employee_id: int | None = None, comment: str = "",
               rule_item: str = "", sign: str = "-",
               source: str = "morning_round", scope: str = "person") -> dict:
    return {
        "date": date,
        "workshop": workshop,
        "employee_id": employee_id,
        "violation_type": violation_type,
        "amount": amount,           # для scope=workshop — сумма КАЖДОМУ сотруднику цеха
        "sign": sign,
        "comment": comment,
        "rule_item": rule_item,
        "photo_ids": [],
        "source": source,
        "scope": scope,             # person | workshop (коллективная ответственность)
    }


class BitrixOutput:
    def __init__(self, bx: Bitrix | None = None):
        self.bx = bx or Bitrix()
        with open(_CFG_PATH) as f:
            self.cfg = json.load(f)

    def send(self, event: dict, photos: list[dict] | None = None,
             employee_name: str = "", violation_label: str = "") -> dict:
        """photos: [{"name": "x.jpg", "data": "<base64>"}, ...]"""
        f = self.cfg["fields"]
        whole_shop = event.get("scope") == "workshop"
        title_who = "весь цех" if whole_shop else (employee_name or "—")
        fields = {
            "title": f"{violation_label or event['violation_type']} · {title_who} · {event['date']}",
            f["date"]: event["date"],
            f["workshop"]: self.cfg["workshop_enum"][event["workshop"]],
            f["violation"]: self.cfg["violation_enum"][event["violation_type"]],
            f["anticoins"]: event["amount"],
            f["comment"]: event["comment"],
            f["rule_item"]: event.get("rule_item", ""),
            f["source"]: event["source"],
            "stageId": self.cfg["stages"]["recorded"],
        }
        if whole_shop:
            fields[f["whole_shop"]] = "Y"
        elif event.get("employee_id"):
            fields[f["employee"]] = event["employee_id"]
        if photos:
            # формат множественного файлового поля: список пар [имя, base64]
            fields[f["photo"]] = [[p["name"], p["data"]] for p in photos]
        item = self.bx.call("crm.item.add", {
            "entityTypeId": self.cfg["entityTypeId"],
            "fields": fields,
        })["result"]["item"]
        return {"bitrix_id": item["id"]}


class PridecoinOutput:
    """Антикоины в ПРАЙДКОЙН через POST /api/operations (praidcoin_server.py).

    Включается QC_PRIDECOIN=1 (+ PRAIDCOIN_API_URL/TOKEN в .env).
    QC_PRIDECOIN_LATE: off — опоздания не шлём (по умолчанию, до решения);
    ladder — шлём без суммы, их «лестница» считает сама; fixed — наша сумма.
    Идемпотентность: clientOpId = qc-<id записи Битрикса>-<bitrixId сотрудника>,
    повторная отправка не создаёт дублей (проверяется на их стороне).
    """

    def __init__(self):
        self.url = os.environ.get("PRAIDCOIN_API_URL", "").rstrip("/")
        self.token = os.environ.get("PRAIDCOIN_API_TOKEN", "")
        self.enabled = os.environ.get("QC_PRIDECOIN", "") == "1" and bool(self.url and self.token)
        self.late_mode = os.environ.get("QC_PRIDECOIN_LATE", "off")

    def _post(self, payload: dict) -> dict:
        import urllib.request
        req = urllib.request.Request(
            self.url + "/api/operations",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send(self, event: dict, bitrix_id: int | None = None,
             roster_ids: list[int] | None = None, violation_label: str = "") -> dict:
        if event["violation_type"] == "LATE" and self.late_mode == "off":
            return {"status": "skipped", "sent": 0,
                    "skipped": "опоздания в ПРАЙДКОЙН выключены (QC_PRIDECOIN_LATE=off)"}
        targets = roster_ids if event.get("scope") == "workshop" else [event.get("employee_id")]
        targets = [t for t in targets if t]
        if not targets:
            return {"status": "error", "sent": 0,
                    "errors": ["не к кому применить (нет сотрудника/состава цеха)"]}
        reason = f"{violation_label or event['violation_type']} · {event.get('rule_item', '')} · утренний обход {event['date']}"
        if event.get("comment"):
            reason += f" · {event['comment'][:120]}"
        ops, errors, notification_errors = [], [], []
        for emp in targets:
            payload = {
                "type": "late",
                "employeeBitrixId": str(emp),
                "reason": reason[:500],
                "actor": "QC demo" if os.environ.get("DEMO_MODE", "1") == "1" else "Утренний обход",
                "clientOpId": f"qc-{bitrix_id}-{emp}",
            }
            if event["violation_type"] == "LATE" and self.late_mode == "ladder":
                payload["ladder"] = True
                payload["amount"] = 0  # сумму назначает их лестница
            else:
                payload["ladder"] = False
                payload["amount"] = event["amount"]
            try:
                reply = self._post(payload)
                ops.append(reply)
                notification = reply.get("notification") or {}
                if notification.get("status") == "error":
                    notification_errors.append(
                        f"{emp}: {notification.get('error', 'ошибка уведомления')}"
                    )
            except Exception as e:
                errors.append(f"{emp}: {e}")
        problems = errors or notification_errors
        out = {"status": "ok" if not problems else ("partial" if ops else "error"),
               "sent": len(ops), "operations": ops}
        if errors:
            out["errors"] = errors
        if notification_errors:
            out["notification_errors"] = notification_errors
        return out

    def award(self, bitrix_user_id: int, amount: int, reason: str, client_op_id: str) -> dict:
        """Плюс-коины (зеркальная механика: чистый цех и т.п.)."""
        return self._post({
            "type": "award",
            "employeeBitrixId": str(bitrix_user_id),
            "amount": amount,
            "reason": reason[:500],
            "actor": "QC demo" if os.environ.get("DEMO_MODE", "1") == "1" else "Утренний обход",
            "clientOpId": client_op_id,
        })


class Dispatcher:
    def __init__(self):
        self.bitrix = BitrixOutput()
        self.pridecoin = PridecoinOutput()

    def dispatch(self, event: dict, photos: list | None = None, employee_name: str = "",
                 violation_label: str = "", roster_ids: list[int] | None = None) -> dict:
        result = {"bitrix": self.bitrix.send(
            event, photos=photos, employee_name=employee_name, violation_label=violation_label)}
        if self.pridecoin.enabled:
            try:
                result["pridecoin"] = self.pridecoin.send(
                    event, bitrix_id=result["bitrix"]["bitrix_id"],
                    roster_ids=roster_ids, violation_label=violation_label)
            except Exception as e:  # сбой ПРАЙДКОЙНа не должен ронять обход
                result["pridecoin"] = {"status": "error", "sent": 0,
                                       "error": str(e)}
        else:
            result["pridecoin"] = {"status": "disabled", "sent": 0}
        return result
