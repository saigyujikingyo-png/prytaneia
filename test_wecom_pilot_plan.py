"""Validate the offline WeCom pilot plan, without starting a bot or a host."""

import json
from collections import Counter
from pathlib import Path
import unittest


PLAN = Path(__file__).parent / "docs" / "prytaneia" / "wecom-pilot.synthetic.json"


class PilotPlan(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = json.loads(PLAN.read_text(encoding="utf-8"))
        cls.rows = cls.plan["cases"]
        cls.index = {row["id"]: row["expected"] for row in cls.rows}

    def test_offline_plan(self):
        self.assertEqual(self.plan["version"], 1)
        self.assertEqual(self.plan["mode"], "offline_synthetic_only")
        self.assertEqual(self.plan["count_unit"], "outbound_message_attempt")
        self.assertEqual(len(self.index), len(self.rows))
        self.assertEqual(Counter(k.split(".")[0] for k in self.index),
                         dict(channel=6, identity=6, reply=6, desk=6, central=6, recovery=6))

    def test_complete_scenarios(self):
        for row in self.rows:
            with self.subTest(case=row["id"]):
                self.assertRegex(row["id"], r"^[a-z]+\.[a-z_]+$")
                self.assertIsInstance(row["steps"], list)
                self.assertTrue(row["steps"])
                for line in row["steps"] + [row["expected"]["check"]]:
                    self.assertIsInstance(line, str)
                    self.assertTrue(line.strip())
                for key in ("replies", "notices"):
                    count = row["expected"][key]
                    self.assertIs(type(count), int)
                    self.assertGreaterEqual(count, 0)
                    self.assertLessEqual(count, 1 if key == "notices" else 2)

    def test_isolation_contract(self):
        for key, spec in self.index.items():
            if key.startswith("identity.") or key in {
                "central.shadow", "central.no_route", "central.rebind",
                "central.handoff", "desk.revoke", "desk.replace", "channel.stop",
            }:
                self.assertEqual((spec["replies"], spec["notices"]), (0, 0), key)
            if not key.startswith(("central.", "recovery.")):
                self.assertEqual(spec["notices"], 0, key)

    def test_replay_and_shutdown_contract(self):
        for key in ("reply.replay", "reply.reply_lost", "reply.wrong_ack"):
            self.assertEqual(self.index[key]["replies"], 1)
        for key in ("lost", "limit", "ack_race", "kill", "restore"):
            self.assertEqual(self.index["recovery." + key]["notices"], 1)
        self.assertEqual(self.index["recovery.crash"]["notices"], 0)
        self.assertEqual(self.index["recovery.kill"]["replies"], 1)


if __name__ == "__main__":
    unittest.main()
