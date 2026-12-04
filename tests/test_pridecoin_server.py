"""Offline contract test for a patched copy of praidcoin_server.py.

Usage: PRAIDCOIN_SERVER_PY=/path/to/praidcoin_server.py python3 test_praidcoin_ladder_false.py
No HTTP requests or state-file writes are made.
"""

import importlib.util
import json
import os
from pathlib import Path
import urllib.parse
import unittest


SERVER_PATH = os.environ.get(
    "PRAIDCOIN_SERVER_PY",
    str(Path(__file__).resolve().parents[1] / "pridecoin" / "praidcoin_server.py"),
)
spec = importlib.util.spec_from_file_location("praidcoin_server_test", SERVER_PATH)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class HandlerStub:
    def __init__(self, payload, state):
        self.payload = payload
        self.state = state
        self.reply = None
        self.error = None

    def require_api_token(self):
        return True

    def read_json_body(self):
        return self.payload

    def read_optional_json_body(self):
        return self.payload

    def send_json(self, payload, status=200):
        self.reply = (status, payload)

    def send_api_error(self, status, message):
        self.error = (status, message)

    def find_operation_by_client_id(self, state, client_op_id):
        return server.PraidCoinHandler.find_operation_by_client_id(
            self, state, client_op_id
        )

    def bitrix_webhook_url(self):
        return "https://example.invalid/rest/"

    def notify_deduction(self, state, op, employee):
        return server.PraidCoinHandler.notify_deduction(self, state, op, employee)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class LadderFalseContractTest(unittest.TestCase):
    def setUp(self):
        server.DEMO_MODE = False
        self.state = {
            "employees": [{"id": "e1", "bitrixId": "900001", "active": True}],
            "operations": [], "deductions": [], "customAwardRules": [],
        }
        server.read_state = lambda: self.state
        server.write_state = lambda value: None
        self.notify_calls = []
        server.urllib.request.urlopen = lambda *args, **kwargs: (
            self.notify_calls.append((args, kwargs)) or FakeResponse({"result": 9001})
        )

    def call(self, payload):
        handler = HandlerStub(payload, self.state)
        server.PraidCoinHandler.add_operation(handler)
        return handler

    def void(self, operation_ref, payload=None):
        handler = HandlerStub(payload or {}, self.state)
        server.PraidCoinHandler.void_operation(handler, operation_ref)
        return handler

    def test_ladder_false_uses_fixed_amount_and_does_not_advance_ladder(self):
        h = self.call({"type": "late", "ladder": False, "amount": 100,
                       "employeeBitrixId": "900001", "clientOpId": "qc-demo-1"})
        self.assertIsNone(h.error)
        self.assertEqual(self.state["operations"][0]["amount"], 100)
        self.assertIs(self.state["operations"][0]["ladder"], False)
        self.assertEqual(h.reply[1]["notification"]["status"], "sent")
        self.assertEqual(h.reply[1]["notification"]["channel"], "im.message.add")
        args, kwargs = self.notify_calls[0]
        self.assertTrue(args[0].endswith("im.message.add.json"))
        payload = urllib.parse.parse_qs(kwargs["data"].decode("utf-8"))
        self.assertEqual(payload["DIALOG_ID"], ["900001"])
        self.assertNotIn("USER_ID", payload)
        self.assertEqual(server.next_late_amount(self.state, "e1"), 150)

    def test_missing_ladder_flag_keeps_existing_ladder(self):
        h = self.call({"type": "late", "amount": 0,
                       "employeeBitrixId": "900001", "clientOpId": "demo-legacy-late"})
        self.assertIsNone(h.error)
        self.assertEqual(self.state["operations"][0]["amount"], 150)
        self.assertIs(self.state["operations"][0]["ladder"], True)
        self.assertEqual(server.next_late_amount(self.state, "e1"), 250)

    def test_fixed_operation_is_idempotent(self):
        payload = {"type": "late", "ladder": False, "amount": 100,
                   "employeeBitrixId": "900001", "clientOpId": "qc-demo-1"}
        self.call(payload)
        second = self.call(payload)
        self.assertIsNone(second.error)
        self.assertEqual(len(self.state["operations"]), 1)
        self.assertEqual(len(self.notify_calls), 1)
        self.assertTrue(second.reply[1]["duplicate"])
        self.assertEqual(second.reply[1]["notification"]["status"], "already_sent")

    def test_notification_failure_does_not_roll_back_operation(self):
        def fail(*args, **kwargs):
            raise OSError("Demo notification unavailable")
        server.urllib.request.urlopen = fail
        h = self.call({"type": "late", "ladder": False, "amount": 100,
                       "employeeBitrixId": "900001", "clientOpId": "qc-demo-2"})
        self.assertEqual(len(self.state["operations"]), 1)
        self.assertEqual(h.reply[1]["notification"]["status"], "error")
        self.assertEqual(h.reply[1]["newBalance"], -100)

    def test_demo_notification_is_local_and_idempotent(self):
        server.DEMO_MODE = True
        h = self.call({"type": "late", "ladder": False, "amount": 100,
                       "employeeBitrixId": "900001", "clientOpId": "demo-stub"})
        self.assertEqual(h.reply[1]["notification"]["channel"], "demo")
        self.assertEqual(len(self.notify_calls), 0)
        duplicate = self.call({"type": "late", "ladder": False, "amount": 100,
                               "employeeBitrixId": "900001", "clientOpId": "demo-stub"})
        self.assertTrue(duplicate.reply[1]["duplicate"])
        self.assertEqual(duplicate.reply[1]["notification"]["status"], "already_sent")

    def test_void_preserves_audit_and_restores_balance(self):
        created = self.call({"type": "late", "ladder": False, "amount": 100,
                             "employeeBitrixId": "900001", "clientOpId": "qc-demo-2"})
        operation_id = created.reply[1]["operationId"]
        voided = self.void(operation_id, {"actor": "lev", "reason": "Пробный обход"})
        self.assertFalse(voided.reply[1]["duplicate"])
        self.assertEqual(voided.reply[1]["newBalance"], 0)
        self.assertEqual(len(self.state["operations"]), 1)
        self.assertEqual(self.state["operations"][0]["status"], "voided")
        self.assertEqual(self.state["operations"][0]["voidReason"], "Пробный обход")

    def test_void_is_idempotent_and_duplicate_operation_does_not_notify(self):
        self.call({"type": "late", "ladder": False, "amount": 100,
                   "employeeBitrixId": "900001", "clientOpId": "qc-demo-2"})
        first = self.void("qc-demo-2")
        voided_at = self.state["operations"][0]["voidedAt"]
        second = self.void("qc-demo-2")
        duplicate_add = self.call({"type": "late", "ladder": False, "amount": 100,
                                   "employeeBitrixId": "900001", "clientOpId": "qc-demo-2"})
        self.assertFalse(first.reply[1]["duplicate"])
        self.assertTrue(second.reply[1]["duplicate"])
        self.assertEqual(self.state["operations"][0]["voidedAt"], voided_at)
        self.assertEqual(duplicate_add.reply[1]["notification"],
                         {"status": "skipped", "reason": "operation_voided"})
        self.assertEqual(len(self.notify_calls), 1)

    def test_voided_ladder_operation_does_not_advance_ladder(self):
        self.call({"type": "late", "amount": 150,
                   "employeeBitrixId": "900001", "clientOpId": "late-1"})
        self.assertEqual(server.next_late_amount(self.state, "e1"), 250)
        self.void("late-1")
        self.assertEqual(server.next_late_amount(self.state, "e1"), 150)

    def test_award_cannot_be_voided_by_debit_endpoint(self):
        self.state["operations"].append({
            "id": "award-1", "type": "award", "employeeId": "e1", "amount": 500,
        })
        h = self.void("award-1")
        self.assertEqual(h.error, (409, "Only debit operations can be voided"))
        self.assertNotIn("status", self.state["operations"][0])

    def test_state_merge_cannot_reactivate_voided_operation(self):
        current = {"operations": [{
            "id": "late-1", "type": "late", "employeeId": "e1", "amount": 150,
            "status": "voided", "voidedAt": 123,
        }], "employees": [], "deductions": [], "customAwardRules": []}
        incoming = {"operations": [{
            "id": "late-1", "type": "late", "employeeId": "e1", "amount": 150,
            "status": "active",
        }], "employees": [], "deductions": [], "customAwardRules": []}
        merged = server.merge_state(current, incoming)
        self.assertEqual(merged["operations"][0]["status"], "voided")
        self.assertEqual(merged["operations"][0]["voidedAt"], 123)


if __name__ == "__main__":
    unittest.main()
