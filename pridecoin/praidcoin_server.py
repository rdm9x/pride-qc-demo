from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("PRAIDCOIN_STATE_FILE", ROOT / "praidcoin-state.json"))
UPLOAD_DIR = ROOT / "uploads" / "receipts"
HOST = "0.0.0.0"
PORT = 8080
MAX_RECEIPT_SIZE = 10 * 1024 * 1024
RECEIPT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}
BITRIX_APPROVER_IDS = tuple(filter(None, os.environ.get("BITRIX_APPROVER_IDS", "").split(",")))
CONFIG_FILE = Path(os.environ.get("PRAIDCOIN_CONFIG_FILE", ROOT / "praidcoin-sync.config.json"))
DEMO_MODE = os.environ.get("PRAIDCOIN_DEMO", "1") == "1"
LATE_LADDER = [150, 250, 500, 500, 500]
SYSTEM_ACTOR_NAME = "Demo system"
TERMINAL_STATUSES = {"approved", "declined", "voided"}


def now_ms():
    return int(time.time() * 1000)


def uid():
    return uuid4().hex


def week_key(ts=None):
    try:
        value = int(ts or now_ms()) / 1000
    except Exception:
        value = time.time()
    d = time.localtime(value)
    monday = time.mktime(
        (d.tm_year, d.tm_mon, d.tm_mday - ((d.tm_wday + 6) % 7), 0, 0, 0, d.tm_wday, d.tm_yday, d.tm_isdst)
    )
    return time.strftime("%Y-%m-%d", time.localtime(monday))


def default_state():
    seed_file = os.environ.get("PRAIDCOIN_SEED_FILE", "")
    if seed_file and Path(seed_file).exists():
        try:
            data = json.loads(Path(seed_file).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"employees": [], "operations": [], "deductions": [], "customAwardRules": []}


def read_state():
    if not STATE_FILE.exists():
        return default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return default_state()
    if not isinstance(data, dict):
        return default_state()
    data.setdefault("employees", [])
    data.setdefault("operations", [])
    data.setdefault("deductions", [])
    data.setdefault("customAwardRules", [])
    if not isinstance(data["employees"], list):
        data["employees"] = []
    if not isinstance(data["operations"], list):
        data["operations"] = []
    if not isinstance(data["deductions"], list):
        data["deductions"] = []
    if not isinstance(data["customAwardRules"], list):
        data["customAwardRules"] = []
    return data


def write_state(data):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def merge_by_id(current_items, incoming_items, terminal_statuses=False):
    result = []
    by_id = {}
    for item in current_items:
        if isinstance(item, dict) and item.get("id"):
            copied = dict(item)
            by_id[str(copied["id"])] = copied
            result.append(copied)
    for item in incoming_items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        key = str(item["id"])
        existing = by_id.get(key)
        if existing is None:
            copied = dict(item)
            by_id[key] = copied
            result.append(copied)
            continue
        if terminal_statuses:
            current_status = str(existing.get("status", ""))
            incoming_status = str(item.get("status", ""))
            if current_status == "voided":
                continue
            if current_status in TERMINAL_STATUSES and incoming_status == "requested":
                continue
            if current_status in TERMINAL_STATUSES and incoming_status in TERMINAL_STATUSES and current_status != incoming_status:
                continue
        existing.update(item)
    return result


def merge_state(current, incoming):
    merged = dict(current)
    for key, value in incoming.items():
        if key in ("operations", "customAwardRules", "deductions"):
            continue
        merged[key] = value
    merged["operations"] = merge_by_id(
        current.get("operations", []), incoming.get("operations", []), terminal_statuses=True
    )
    merged["customAwardRules"] = merge_by_id(
        current.get("customAwardRules", []), incoming.get("customAwardRules", [])
    )
    merged["deductions"] = merge_by_id(current.get("deductions", []), incoming.get("deductions", []))
    return merged


def employee_by_bitrix_id(state, bitrix_id):
    needle = str(bitrix_id or "").strip()
    if not needle:
        return None
    for emp in state.get("employees", []):
        if str(emp.get("bitrixId", "")).strip() == needle and emp.get("active") is not False:
            return emp
    return None


def employee_by_id(state, employee_id):
    needle = str(employee_id or "").strip()
    if not needle:
        return None
    for emp in state.get("employees", []):
        if str(emp.get("id", "")).strip() == needle and emp.get("active") is not False:
            return emp
    return None


def balance_of(state, employee_id):
    total = 0
    for op in state.get("operations", []):
        if str(op.get("employeeId", "")) != str(employee_id):
            continue
        if op.get("status") == "voided":
            continue
        amount = int(float(op.get("amount") or 0))
        if op.get("type") in ("award", "hunt_reward"):
            total += amount
        elif op.get("type") in ("late", "buy"):
            total -= amount
    return total


def next_late_amount(state, employee_id):
    current_week = week_key()
    count = 0
    for op in state.get("operations", []):
        if (op.get("type") == "late"
                and op.get("status") != "voided"
                and op.get("ladder", True) is not False
                and str(op.get("employeeId", "")) == str(employee_id)):
            if week_key(op.get("ts")) == current_week:
                count += 1
    return LATE_LADDER[min(count, len(LATE_LADDER) - 1)]


def actor_name(actor):
    if str(actor or "").strip().lower() in ("system", "demo"):
        return SYSTEM_ACTOR_NAME
    return str(actor or "").strip()[:120] or SYSTEM_ACTOR_NAME


def normalized_name(value):
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


class PraidCoinHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        path = getattr(self, "path", "")
        self.send_header("Cache-Control", "no-store" if path.startswith("/api/") else "no-cache")
        super().end_headers()

    def route_page(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self.path = "/index.html"
            return True
        if path in ("/bitrix-dashboard", "/bitrix-dashboard/"):
            self.path = "/index.html"
            return True
        if path in ("/hunt", "/hunt/", "/hunt-tv", "/hunt-tv/"):
            self.path = "/index.html"
            return True
        if path in ("/admin", "/admin/"):
            self.path = "/admin.html"
            return True
        if path in ("/leaders", "/leaders/"):
            self.path = "/leaders.html"
            return True
        if path in ("/rop-slide", "/rop-slide/"):
            self.path = "/rop-slide.html"
            return True
        if path in ("/animation-lab", "/animation-lab/"):
            self.path = "/animation-lab.html"
            return True
        return False

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self.send_json({"ok": True, "demo": DEMO_MODE})
            return
        if path == "/api/state":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(read_state(), ensure_ascii=False, indent=2).encode("utf-8"))
            return
        if path == "/api/requests":
            self.list_requests()
            return
        self.route_page()
        super().do_GET()

    def do_HEAD(self):
        self.route_page()
        super().do_HEAD()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/receipt":
            self.save_receipt()
            return
        if path == "/api/award-request-notify":
            self.notify_award_request()
            return
        if path == "/api/award-requests":
            self.create_award_request()
            return
        if path == "/api/operations":
            self.add_operation()
            return
        void_match = re.fullmatch(r"/api/operations/([^/]+)/void", path)
        if void_match:
            self.void_operation(urllib.parse.unquote(void_match.group(1)))
            return
        request_match = re.fullmatch(r"/api/requests/([^/]+)/(approve|decline)", path)
        if request_match:
            self.resolve_request(request_match.group(1), request_match.group(2))
            return
        if path != "/api/state":
            if self.route_page():
                self.command = "GET"
                super().do_GET()
                return
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data.get("employees"), list) or not isinstance(data.get("operations"), list):
                raise ValueError("bad state shape")
        except Exception:
            self.send_error(400, "Invalid state")
            return
        state = merge_state(read_state(), data)
        write_state(state)
        self.send_json({"ok": True})

    def send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_api_error(self, status, message):
        self.send_json({"ok": False, "error": message}, status=status)

    def api_token(self):
        token = os.environ.get("PRAIDCOIN_API_TOKEN", "").strip()
        if token:
            return token
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                token = str(data.get("apiToken", "")).strip()
                if token:
                    return token
            except Exception:
                return ""
        return ""

    def require_api_token(self):
        token = self.api_token()
        header = self.headers.get("Authorization", "")
        if not token or not header.startswith("Bearer "):
            self.send_api_error(401, "Unauthorized")
            return False
        if not secrets.compare_digest(header[7:].strip(), token):
            self.send_api_error(401, "Unauthorized")
            return False
        return True

    def read_json_body(self, max_size=65536):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > max_size:
            raise ValueError("invalid body length")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def read_optional_json_body(self, max_size=65536):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1:
            return {}
        if length > max_size:
            raise ValueError("invalid body length")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def public_request(self, op):
        emp = employee_by_id(read_state(), op.get("employeeId"))
        requested_by = employee_by_id(read_state(), op.get("requestedBy"))
        payload = {
            "id": op.get("id"),
            "type": op.get("type"),
            "status": op.get("status"),
            "employeeId": op.get("employeeId"),
            "employeeBitrixId": str(emp.get("bitrixId", "")) if emp else "",
            "employeeName": emp.get("name", "") if emp else "",
            "requestedBy": op.get("requestedBy"),
            "requestedByBitrixId": str(requested_by.get("bitrixId", "")) if requested_by else "",
            "requestedByName": requested_by.get("name", "") if requested_by else op.get("requestedByName", ""),
            "amount": op.get("amount"),
            "comment": op.get("comment", ""),
            "ts": op.get("ts"),
        }
        if op.get("type") == "award_request":
            payload["ruleTitle"] = op.get("ruleTitle", "")
            payload["ruleId"] = op.get("ruleId", "")
        if op.get("type") == "store_request":
            payload["itemName"] = op.get("itemName", "")
            payload["itemId"] = op.get("itemId", "")
        return payload

    def list_requests(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        status = query.get("status", ["requested"])[0]
        state = read_state()
        requests = [
            self.public_request(op)
            for op in state.get("operations", [])
            if op.get("type") in ("award_request", "store_request")
            and (not status or op.get("status") == status)
        ]
        requests.sort(key=lambda item: int(item.get("ts") or 0), reverse=True)
        self.send_json(requests)

    def find_operation_by_client_id(self, state, client_op_id):
        if not client_op_id:
            return None
        needle = str(client_op_id)
        for op in state.get("operations", []):
            if str(op.get("clientOpId", "")) == needle or str(op.get("clientRequestId", "")) == needle:
                return op
        return None

    def notify_deduction(self, state, op, employee):
        """Send one Bitrix direct message for a debit operation, once per marker."""
        if op.get("type") not in ("late", "buy"):
            return {"status": "skipped", "reason": "not_a_deduction"}
        if op.get("status") == "voided":
            return {"status": "skipped", "reason": "operation_voided"}
        previous = op.get("bitrixNotification") or {}
        if previous.get("status") == "sent":
            return {"status": "already_sent", "id": previous.get("id")}
        bitrix_user_id = str(employee.get("bitrixId", "")).strip()
        if not bitrix_user_id:
            return {"status": "error", "error": "Notification recipient missing"}
        balance = balance_of(state, employee.get("id"))
        reason = str(op.get("reason") or "Списание ПРАЙДКОЙН").strip()
        message = (
            "[B]ПРАЙДКОЙН: списание[/B]\n"
            f"Списано: −{int(op.get('amount') or 0)} коинов\n"
            f"Причина: {reason}\n"
            f"Новый баланс: {balance} коинов"
        )
        if DEMO_MODE:
            marker = {
                "status": "sent",
                "id": "demo-notification-" + str(op.get("id", "")),
                "channel": "demo",
                "at": now_ms(),
            }
            op["bitrixNotification"] = marker
            write_state(state)
            return marker
        webhook = self.bitrix_webhook_url()
        if not webhook:
            return {"status": "error", "error": "Bitrix webhook missing"}
        payload = urllib.parse.urlencode({
            "DIALOG_ID": bitrix_user_id,
            "MESSAGE": message,
        }).encode("utf-8")
        try:
            raw = urllib.request.urlopen(
                webhook + "im.message.add.json", data=payload, timeout=10
            ).read()
            response = json.loads(raw.decode("utf-8"))
            if response.get("error"):
                raise RuntimeError(response.get("error_description") or response["error"])
        except Exception as exc:
            return {"status": "error", "error": str(exc)[:300]}
        marker = {
            "status": "sent",
            "id": response.get("result"),
            "channel": "im.message.add",
            "at": now_ms(),
        }
        op["bitrixNotification"] = marker
        write_state(state)
        return marker

    def send_award_request_notification(self, employee, requester, rule, amount, comment=""):
        webhook = self.bitrix_webhook_url()
        if not (webhook and employee and requester and rule and amount > 0):
            return
        message = (
            "[B]Новая заявка на начисление PrideCoin[/B]\n"
            f"Кому: {employee}\n"
            f"Кто предложил: {requester}\n"
            f"Основание: {rule}\n"
            f"Сумма: +{amount} коинов"
        )
        if comment:
            message += f"\nКомментарий: {comment}"
        message += "\n\nОткройте PrideCoin и проверьте блок заявок."
        for user_id in BITRIX_APPROVER_IDS:
            payload = urllib.parse.urlencode({"DIALOG_ID": user_id, "MESSAGE": message}).encode("utf-8")
            try:
                urllib.request.urlopen(webhook + "im.message.add.json", data=payload, timeout=5).read()
            except Exception:
                pass

    def create_award_request(self):
        if not self.require_api_token():
            return
        try:
            data = self.read_json_body()
        except Exception:
            self.send_api_error(400, "Invalid award request")
            return
        client_request_id = str(
            data.get("clientRequestId") or data.get("clientOpId") or ""
        ).strip()[:160]
        state = read_state()
        existing = self.find_operation_by_client_id(state, client_request_id)
        if existing:
            self.send_json({"ok": True, "requestId": existing.get("id"), "duplicate": True})
            return
        emp = employee_by_bitrix_id(state, data.get("employeeBitrixId"))
        if not emp:
            self.send_api_error(404, "Employee not found")
            return
        amount = int(float(data.get("amount") or 0))
        if amount < 1:
            self.send_api_error(422, "Amount must be positive")
            return
        rule_title = str(data.get("ruleTitle") or data.get("reason") or "Автоматическая заявка из Bitrix").strip()[:180]
        rule_id = str(data.get("ruleId") or "bitrix_auto").strip()[:80]
        requester_name = str(data.get("requesterName") or "Bitrix робот").strip()[:120]
        requester_bitrix_id = str(data.get("requesterBitrixId") or "").strip()[:40]
        comment = str(data.get("comment") or "").strip()[:500]
        source_url = str(data.get("sourceUrl") or data.get("url") or "").strip()[:500]
        if source_url:
            comment = f"{comment}\nИсточник: {source_url}".strip()
        op = {
            "id": uid(),
            "type": "award_request",
            "status": "requested",
            "source": "bitrix",
            "employeeId": emp.get("id"),
            "ruleId": rule_id,
            "ruleTitle": rule_title,
            "amount": amount,
            "comment": comment,
            "reason": f"Заявка на начисление: {rule_title}",
            "requestedBy": "",
            "requestedByName": requester_name,
            "requestedByBitrixId": requester_bitrix_id,
            "by": requester_name,
            "ts": now_ms(),
        }
        if client_request_id:
            op["clientRequestId"] = client_request_id
        state["operations"].append(op)
        write_state(state)
        self.send_award_request_notification(emp.get("name", ""), requester_name, rule_title, amount, comment)
        self.send_json({"ok": True, "requestId": op["id"], "duplicate": False})

    def add_operation(self):
        if not self.require_api_token():
            return
        try:
            data = self.read_json_body()
        except Exception:
            self.send_api_error(400, "Invalid operation")
            return
        client_op_id = str(data.get("clientOpId", "")).strip()[:160]
        op_type = str(data.get("type", "")).strip()
        amount = int(float(data.get("amount") or 0))
        reason = str(data.get("reason", "")).strip()[:500]
        by = actor_name(data.get("actor"))
        state = read_state()
        existing = self.find_operation_by_client_id(state, client_op_id)
        if existing:
            existing_emp = employee_by_id(state, existing.get("employeeId"))
            notification = self.notify_deduction(state, existing, existing_emp) \
                if existing_emp else {"status": "error", "error": "Employee not found"}
            self.send_json(
                {"ok": True, "operationId": existing.get("id"),
                 "newBalance": balance_of(state, existing.get("employeeId")),
                 "duplicate": True, "notification": notification}
            )
            return
        emp = employee_by_bitrix_id(state, data.get("employeeBitrixId"))
        if not emp:
            self.send_api_error(404, "Employee not found")
            return
        if op_type not in ("award", "late", "buy"):
            self.send_api_error(422, "Unsupported operation type")
            return
        if op_type == "late":
            use_ladder = data.get("ladder", True) is not False
            if use_ladder:
                ladder_amount = next_late_amount(state, emp.get("id"))
                if amount and amount != ladder_amount:
                    self.send_api_error(422, f"Late amount must be {ladder_amount}")
                    return
                amount = ladder_amount
            elif amount < 1:
                self.send_api_error(422, "Amount must be positive")
                return
        elif amount < 1:
            self.send_api_error(422, "Amount must be positive")
            return
        if op_type == "buy" and balance_of(state, emp.get("id")) < amount:
            self.send_api_error(422, "Insufficient balance")
            return
        op = {
            "id": uid(),
            "type": op_type,
            "employeeId": emp.get("id"),
            "amount": amount,
            "reason": reason or ("Антикоин за опоздание" if op_type == "late" else "Операция PrideCoin"),
            "by": by,
            "source": "system" if by == SYSTEM_ACTOR_NAME else "api",
            "ts": now_ms(),
        }
        if client_op_id:
            op["clientOpId"] = client_op_id
        if op_type == "late":
            op["ladder"] = use_ladder
        state["operations"].append(op)
        write_state(state)
        notification = self.notify_deduction(state, op, emp)
        self.send_json({"ok": True, "operationId": op["id"],
                        "newBalance": balance_of(state, emp.get("id")),
                        "duplicate": False, "notification": notification})

    def void_operation(self, operation_ref):
        """Audit-preserving, idempotent cancellation of one debit operation."""
        if not self.require_api_token():
            return
        try:
            data = self.read_optional_json_body()
        except Exception:
            self.send_api_error(400, "Invalid void request")
            return
        state = read_state()
        operation_ref = str(operation_ref or "").strip()
        op = next(
            (
                item for item in state.get("operations", [])
                if str(item.get("id", "")) == operation_ref
                or str(item.get("clientOpId", "")) == operation_ref
            ),
            None,
        )
        if not op:
            self.send_api_error(404, "Operation not found")
            return
        if op.get("type") not in ("late", "buy"):
            self.send_api_error(409, "Only debit operations can be voided")
            return
        employee_id = op.get("employeeId")
        if op.get("status") == "voided":
            self.send_json({
                "ok": True,
                "operationId": op.get("id"),
                "clientOpId": op.get("clientOpId"),
                "status": "voided",
                "duplicate": True,
                "newBalance": balance_of(state, employee_id),
            })
            return
        op["status"] = "voided"
        op["voidedAt"] = now_ms()
        op["voidedBy"] = actor_name(data.get("actor"))
        op["voidReason"] = str(data.get("reason") or "Операция аннулирована").strip()[:500]
        write_state(state)
        self.send_json({
            "ok": True,
            "operationId": op.get("id"),
            "clientOpId": op.get("clientOpId"),
            "status": "voided",
            "duplicate": False,
            "newBalance": balance_of(state, employee_id),
        })

    def resolve_request(self, request_id, action):
        if not self.require_api_token():
            return
        try:
            data = self.read_optional_json_body()
        except Exception:
            self.send_api_error(400, "Invalid request body")
            return
        state = read_state()
        req = next(
            (
                op
                for op in state.get("operations", [])
                if str(op.get("id", "")) == str(request_id)
                and op.get("type") in ("award_request", "store_request")
            ),
            None,
        )
        if not req:
            self.send_api_error(404, "Request not found")
            return
        if req.get("status") != "requested":
            self.send_api_error(409, "Request already resolved")
            return
        by = actor_name(data.get("actor"))
        if action == "decline":
            req["status"] = "declined"
            req["declinedBy"] = by
            req["declinedAt"] = now_ms()
            comment = str(data.get("comment", "")).strip()[:500]
            if comment:
                req["declineComment"] = comment
            write_state(state)
            self.send_json({"ok": True, "request": self.public_request(req)})
            return
        if req.get("type") == "award_request":
            created = self.approve_award_request(state, req, by)
        else:
            created = self.approve_store_request(state, req, by)
        if isinstance(created, tuple):
            status, message = created
            self.send_api_error(status, message)
            return
        write_state(state)
        self.send_json({"ok": True, "request": self.public_request(req), "createdOperationId": created.get("id")})

    def approve_award_request(self, state, req, by):
        amount = int(float(req.get("amount") or 0))
        if amount < 1:
            return (422, "Award amount must be positive")
        title = str(req.get("ruleTitle") or "Коин за пользу").strip()
        comment = str(req.get("comment") or "").strip()
        req["status"] = "approved"
        req["approvedBy"] = by
        req["approvedAt"] = now_ms()
        if req.get("customRuleProposal"):
            rules = state.setdefault("customAwardRules", [])
            if not any(normalized_name(rule.get("title")) == normalized_name(title) for rule in rules if isinstance(rule, dict)):
                rules.append(
                    {
                        "id": "custom_" + uid(),
                        "category": "Одобренные привилегии",
                        "title": title,
                        "amount": amount,
                        "desc": "Одобренный руководителем вариант начисления. Можно использовать повторно.",
                        "createdBy": req.get("requestedByName") or req.get("by") or "Сотрудник",
                        "createdAt": now_ms(),
                    }
                )
        op = {
            "id": uid(),
            "type": "award",
            "employeeId": req.get("employeeId"),
            "amount": amount,
            "reason": f"{title}: {comment}" if comment else title,
            "by": by,
            "source": "system" if by == SYSTEM_ACTOR_NAME else "api",
            "sourceRequestId": req.get("id"),
            "ts": now_ms(),
        }
        state["operations"].append(op)
        return op

    def approve_store_request(self, state, req, by):
        emp = employee_by_id(state, req.get("employeeId"))
        if not emp:
            return (404, "Employee not found")
        amount = int(float(req.get("amount") or 0))
        if amount < 1:
            return (422, "Store amount must be positive")
        if balance_of(state, emp.get("id")) < amount:
            return (422, "Insufficient balance")
        req["status"] = "approved"
        req["approvedBy"] = by
        req["approvedAt"] = now_ms()
        item = req.get("itemName") or req.get("reason") or "награда"
        op = {
            "id": uid(),
            "type": "buy",
            "employeeId": req.get("employeeId"),
            "amount": amount,
            "reason": f"Покупка в магазине: {item}",
            "itemId": req.get("itemId"),
            "itemName": req.get("itemName"),
            "itemCategory": req.get("itemCategory"),
            "by": by,
            "source": "system" if by == SYSTEM_ACTOR_NAME else "api",
            "sourceRequestId": req.get("id"),
            "ts": now_ms(),
        }
        state["operations"].append(op)
        return op

    def bitrix_webhook_url(self):
        url = os.environ.get("BITRIX_WEBHOOK_URL", "").strip()
        if url:
            return url.rstrip("/") + "/"
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                url = str(data.get("notificationWebhookUrl")
                          or data.get("webhookUrl", "")).strip()
                if url:
                    return url.rstrip("/") + "/"
            except Exception:
                return ""
        return ""

    def notify_award_request(self):
        try:
            data = self.read_json_body()
            employee = str(data.get("employeeName", "")).strip()[:120]
            requester = str(data.get("requesterName", "")).strip()[:120]
            rule = str(data.get("ruleTitle", "")).strip()[:180]
            amount = int(data.get("amount", 0))
            comment = str(data.get("comment", "")).strip()[:500]
        except Exception:
            self.send_error(400, "Invalid award request")
            return
        self.send_award_request_notification(employee, requester, rule, amount, comment)
        response = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def save_receipt(self):
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].lower()
        extension = RECEIPT_TYPES.get(content_type)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not extension or length < 1 or length > MAX_RECEIPT_SIZE:
            self.send_error(400, "Invalid receipt document")
            return
        raw = self.rfile.read(length)
        if len(raw) != length:
            self.send_error(400, "Incomplete receipt document")
            return
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid4().hex}{extension}"
        if not re.fullmatch(r"[a-f0-9]{32}\.(jpg|png|webp|pdf)", filename):
            self.send_error(400, "Invalid receipt filename")
            return
        (UPLOAD_DIR / filename).write_bytes(raw)
        payload = json.dumps(
            {"ok": True, "url": f"/uploads/receipts/{filename}"},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), PraidCoinHandler).serve_forever()
