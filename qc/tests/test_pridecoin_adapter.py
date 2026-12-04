import os
import sys
import unittest
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from adapter import Dispatcher, PridecoinOutput, make_event


class PridecoinAdapterTest(unittest.TestCase):
    def output(self, late_mode="ladder"):
        out = PridecoinOutput()
        out.enabled = True
        out.late_mode = late_mode
        out.posts = []
        out._post = lambda payload: out.posts.append(payload) or {"ok": True}
        return out

    def test_non_late_violation_requests_fixed_amount(self):
        out = self.output()
        result = out.send(
            make_event("2030-01-04", "AREA_A", "CHECK_FAIL", 100, employee_id=900001),
            bitrix_id=30,
            violation_label="Пункт чек-листа цеха не выполнен",
        )
        self.assertEqual((result["status"], result["sent"]), ("ok", 1))
        self.assertEqual(out.posts[0]["type"], "late")
        self.assertIs(out.posts[0]["ladder"], False)
        self.assertEqual(out.posts[0]["amount"], 100)
        self.assertEqual(out.posts[0]["clientOpId"], "qc-30-900001")

    def test_notification_error_is_reported_without_losing_operation(self):
        out = self.output()
        out._post = lambda payload: {
            "ok": True, "operationId": "op-1", "newBalance": 1900,
            "notification": {"status": "error", "error": "Bitrix unavailable"},
        }
        result = out.send(
            make_event("2030-01-04", "AREA_A", "CHECK_FAIL", 100, employee_id=900001),
            bitrix_id=30,
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(result["notification_errors"]), 1)

    def test_late_violation_keeps_ladder_contract(self):
        out = self.output("ladder")
        result = out.send(
            make_event("2030-01-04", "AREA_A", "LATE", 100, employee_id=900002),
            bitrix_id=40,
        )
        self.assertEqual((result["status"], result["sent"]), ("ok", 1))
        self.assertIs(out.posts[0]["ladder"], True)
        self.assertEqual(out.posts[0]["amount"], 0)

    def test_disabled_channel_is_explicit(self):
        class BitrixStub:
            def send(self, *args, **kwargs):
                return {"bitrix_id": 22}

        class PridecoinStub:
            enabled = False

        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.bitrix = BitrixStub()
        dispatcher.pridecoin = PridecoinStub()
        result = dispatcher.dispatch(
            make_event("2030-01-04", "AREA_A", "CLEAN_FAIL", 100, employee_id=900001)
        )
        self.assertEqual(result["pridecoin"], {"status": "disabled", "sent": 0})


if __name__ == "__main__":
    unittest.main()
