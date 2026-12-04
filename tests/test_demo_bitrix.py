import json
import os
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "qc" / "backend"))
os.environ["DEMO_MODE"] = "1"

import bitrix


class DemoBitrixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bitrix.DEMO_FILE = Path(self.tmp.name) / "state.json"
        self.client = bitrix.Bitrix()

    def tearDown(self):
        self.tmp.cleanup()

    def test_users_and_incidents_are_file_backed(self):
        users = self.client.call_all("user.get")
        self.assertEqual(len(users), 3)
        result = self.client.call("crm.item.add", {"fields": {
            "title": "Demo incident", "demoDate": "2030-01-04",
        }})
        self.assertEqual(result["result"]["item"]["id"], 1)
        rows = self.client.call_all("crm.item.list", {
            "filter": {">=demoDate": "2030-01-04", "<=demoDate": "2030-01-04T23:59:59"}
        })
        self.assertEqual([row["title"] for row in rows], ["Demo incident"])
        persisted = json.loads(bitrix.DEMO_FILE.read_text())
        self.assertEqual(len(persisted["items"]), 1)


if __name__ == "__main__":
    unittest.main()
