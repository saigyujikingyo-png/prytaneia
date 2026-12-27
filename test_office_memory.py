"""Exercise synthetic cross-department work through the paired desktop service."""

from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from central import encode
from office_delivery_notes import end_of
from office_memory import parse
from office_workflow import visible, earlier
from qa_team_demo import lose_receipt
from qa_team_lab import TEAM
from qa_team_vault import vault
from test_office_presence import await_signal, observe
from test_office_workflow import day, enact, flow, publish, receipt
from test_team_office import collect, action
from test_team_vault import connected


def source(
    side="销售",
    ref=None,
    shared="SYN-JOB-24",
    task="送样",
    subject="SYN-08",
    order="已安排",
    through=None,
):
    ref = ref or ("SYN-A" if side == "销售" else "SYN-B")
    return "\n".join(
        [
            f"事项编号：{ref}",
            f"部门：{side}",
            f"共同工作号：{shared}",
            f"工作内容：{task}",
            f"对象编码：{subject}",
            f"本部门安排：{order}",
            f"有效至：{through or day(9)}",
        ]
    )


def put(c, side="销售", prior=None, company="lib-jb", who=None, **kw):
    left, right, reviewer = (
        ("qa", "clerk", "planner")
        if company == "lib-jb"
        else ("editor", "buyer", "lead")
    )
    author = who or (left if side == "销售" else right)
    parent = dict(doc=prior["doc"], parent=prior["version"]) if prior else {}
    title = f"演练 · {side} · {kw.get('ref', '记录')}"
    d = c.apply(
        author,
        collect(
            title,
            source(side, **kw),
            project=company,
            category="collaboration",
            **parent,
        ),
    )
    c.apply(reviewer, action("review", d))
    return c.apply(reviewer, action("publish", d))


def records(c, who):
    return flow(c, who).get("memory", {}).get("records", [])


def item(c, who="qa"):
    [row] = records(c, who)
    return row


def choose(row, action, note=None, outcome=None):
    return dict(
        kind="crosscheck",
        target=row["id"],
        revision=row["revision"],
        action=action,
        note=note,
        outcome=outcome,
    )


def act(c, who, step, note=None, outcome=None):
    return enact(c, who, choose(item(c, who), step, note, outcome))


class Memory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "lab"

    def test_only_an_explicit_match_across_independent_departments(self):
        with vault(self.root) as f:
            c = connected(f)
            a = put(c)
            c.publish(source("仓库"), "伪装成部门安排", category="reference")
            put(c, "仓库", ref="SYN-B-2", subject="SYN-8")
            put(c, "仓库", ref="SYN-B-3", shared="SYN-JOB-25")
            put(c, "仓库", ref="SYN-B-4", task="备货")
            put(c, "仓库", company="lib-prk")
            self.assertEqual(records(c, "planner"), [])
            d = c.apply(
                "clerk",
                collect("仓库传来的资料", source("仓库"), category="collaboration"),
            )
            self.assertFalse(records(c, "planner"))
            c.apply("planner", action("review", d))
            self.assertFalse(records(c, "qa"))
            quiet = observe(c, "lead")
            b = c.apply("planner", action("publish", d))
            self.assertEqual(quiet, observe(c, "lead"))
            signal = await_signal(f, "clerk", lambda s: s.matters == 1)
            self.assertEqual(signal.revision, observe(c, "clerk")["revision"])
            row = item(c)
            self.assertEqual(
                (row["state"], row["finding"], row["actions"]),
                ("open", "overlap", ["take"]),
            )
            self.assertEqual({s["doc"] for s in row["sources"]}, {a["doc"], b["doc"]})
            self.assertEqual(row["id"], item(c, "planner")["id"])
            self.assertNotEqual(row["revision"], item(c, "planner")["revision"])
            for actor in set(TEAM) - {"clerk", "qa", "planner"}:
                self.assertFalse(records(c, actor))
            c.plan("viewer", choose(row, "take"), 409)
            c.plan("planner", choose(item(c, "planner"), "take"), 409)
            c.plan("clerk", choose(row, "take"), 409)

    def test_valid_independent_work_then_changed_decision(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            b = put(c, "仓库")
            act(c, "qa", "take")
            self.assertFalse(item(c, "clerk")["actions"])
            c.plan("qa", choose(item(c), "submit", "尚未说明", "aligned"), 409)
            c.plan("qa", choose(item(c), "submit", "    ", "distinct"), 400)
            act(c, "qa", "submit", "两份样品的接收对象不同", "distinct")
            self.assertEqual(item(c, "planner")["actions"], ["confirm", "return"])
            c.plan("qa", choose(item(c), "confirm", "自己确认"), 409)
            act(c, "planner", "return", "请核对样品编号")
            self.assertTrue(item(c)["attention"])
            act(c, "qa", "submit", "分别负责甲组和乙组", "distinct")
            act(c, "planner", "confirm", "已核实各自范围")
            settled = item(c, "clerk")
            self.assertEqual(
                (settled["state"], settled["outcome"], settled["attention"]),
                ("confirmed", "distinct", False),
            )
            self.assertEqual(len(settled["history"]), 5)
            b = put(c, "仓库", b, order="暂缓")
            x = item(c)
            self.assertEqual(
                (x["finding"], x["state"], x["owner"]), ("conflict", "open", None)
            )
            self.assertFalse(any(h["current"] for h in x["history"]))
            act(c, "clerk", "take")
            self.assertEqual(item(c, "clerk")["actions"], ["release"])
            c.plan(
                "clerk", choose(item(c, "clerk"), "submit", "仍然冲突", "aligned"), 409
            )
            put(c, "仓库", b, order="已撤回")
            self.assertIn("submit", item(c, "clerk")["actions"])
            act(c, "clerk", "submit", "仓库安排已经撤回", "aligned")
            act(c, "planner", "confirm", "已按两份最新记录核对")
            self.assertEqual(item(c)["outcome"], "aligned")
            self.assertEqual(
                {h["outcome"] for h in item(c)["history"]},
                {None, "aligned", "distinct"},
            )

    def test_old_preview_races_and_actual_receipt_are_separate(self):
        with vault(self.root) as f:
            c = connected(f)
            a = put(c)
            put(c, "仓库")
            old = c.prepare("qa", choose(item(c), "take"))
            a = put(c, "销售", a, through=day(15))
            c.request("qa", old, 409)
            self.assertEqual(c.request("qa", receipt(old))["state"], "unknown")
            messages = {
                u: c.prepare(u, choose(item(c, u), "take")) for u in ("qa", "clerk")
            }

            def run(person):
                try:
                    return c.request(person, messages[person])["state"]
                except AssertionError as err:
                    self.assertEqual(err.args[0][3], 409)
                    return "conflict"

            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(
                    pool.map(run, messages), ["confirmed", "conflict"]
                )
            owner = item(c)["owner"]
            self.assertEqual(
                c.request(owner, receipt(messages[owner]))["state"], "confirmed"
            )
            self.assertEqual(c.request(owner, messages[owner])["state"], "confirmed")
            self.assertEqual(len(item(c)["history"]), 1)
            act(c, owner, "submit", "分开处理", "distinct")
            confirm = c.prepare(
                "planner", choose(item(c, "planner"), "confirm", "已核对")
            )
            put(c, "销售", a, order="暂缓")
            c.request("planner", confirm, 409)
            self.assertNotIn("confirm", item(c, "planner")["actions"])

    def test_lost_ack_restart_and_no_hidden_history(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            put(c, "采购")
            msg = c.prepare("clerk", choose(item(c, "clerk"), "take", "请核实样品去向"))
            lose_receipt(f)
            with self.assertRaises(
                (IncompleteRead, RemoteDisconnected, ConnectionError)
            ):
                c.request("clerk", msg)
            self.assertEqual(c.request("qa", receipt(msg))["state"], "unknown")
            seen = item(c)
        with vault(self.root, resume=True) as f:
            c = connected(f)
            self.assertEqual(seen, item(c))
            for _ in range(2):
                self.assertEqual(
                    c.request("clerk", receipt(msg)),
                    dict(
                        state="confirmed", kind="crosscheck", id=msg["id"], entries=[]
                    ),
                )
            self.assertEqual(len(item(c)["history"]), 1)
            self.assertNotIn("请核实样品去向", encode(c.home("viewer")))

    def test_overdue_and_day_boundary_stop_decisions_without_reusing_old_approval(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c, through=day(2))
            put(c, "仓库")
            act(c, "qa", "take", "原处理意见")
            due = item(c)["due"]
            with f.a.cv:
                self.assertEqual(earlier(f.a, due + 1), due)

                def read(who):
                    return visible(f.a, who).get("memory", {}).get("records", [])

                with patch.object(f.a, "now", return_value=due):
                    [v] = read("planner")
                    self.assertEqual((v["actions"], v["overdue"]), (["release"], True))
                with patch.object(f.a, "now", return_value=end_of(day(2)) - 1):
                    self.assertEqual(read("qa")[0]["state"], "owned")
                with patch.object(f.a, "now", return_value=end_of(day(2))):
                    for who in ("qa", "planner"):
                        [v] = read(who)
                        self.assertEqual(
                            (v["finding"], v["state"], v["actions"]),
                            ("expired", "verify", []),
                        )
                        self.assertNotIn("原处理意见", encode(v))
                        self.assertNotIn("SYN-B", encode(v))
                    self.assertFalse(read("clerk"))

    def test_expired_delivery_names_the_source_without_treating_an_old_date_as_live(
        self,
    ):
        with vault(self.root) as f:
            c = connected(f)
            publish(c, through=day(0))
            publish(c, "仓库")
            with f.a.cv, patch.object(f.a, "now", return_value=end_of(day(0))):
                row = visible(f.a, "planner")["matters"][0]
                self.assertIn("销售依据有效至 " + day(0), row["question"])
                self.assertTrue(row["attention"])
                self.assertIsNone(row["days"])
                self.assertFalse(row["history"])

    def test_private_uncertainty_ignores_drafts_and_incomplete_sets(self):
        with vault(self.root) as f:
            c = connected(f)
            a = put(c, order="待核实")
            put(c, "仓库")
            self.assertEqual(item(c)["finding"], "verify")
            self.assertNotIn("SYN-B", encode(item(c)))
            self.assertFalse(records(c, "clerk"))
            c.plan("qa", choose(item(c), "take"), 409)
            put(c, prior=a)
            self.assertEqual(item(c)["finding"], "overlap")
            put(c, "生产", ref="SYN-C", order="暂缓")
            self.assertEqual(
                (len(item(c)["sources"]), item(c)["finding"]), (3, "conflict")
            )
            for path, limit in (
                ("office_memory.GROUP_LIMIT", 2),
                ("office_memory.CAP", 2),
                ("office_workflow.BOARD_BYTES", 100),
            ):
                with patch(path, limit):
                    self.assertEqual(
                        flow(c, "qa")["memory"], {"records": [], "limited": True}
                    )
                    self.assertNotIn("memory", flow(c, "viewer"))
            self.assertNotIn("memory", flow(c, "lead"))

    def test_exact_fields_and_way_back_to_original(self):
        for wrong in (
            source() + "\n接手人：我",
            source().replace("部门", "工作内容"),
            source(through="2030-02-30"),
            source(shared=" "),
            source(ref="横跨公司"),
            source(order="立即通过"),
            source(side="指定管理员"),
            source(subject="SYN \n08"),
            source(shared="XX\u202eA"),
            source(task="其他"),
            source().replace("工作内容：", ""),
            source().replace("SYN-08", "N" * 49),
        ):
            with self.assertRaises(ValueError):
                parse(wrong.encode())
        raw = source()
        self.assertEqual(
            parse(raw.encode()), parse(raw.replace("\n", "\r\n").encode("utf-8-sig"))
        )
        with vault(self.root) as f:
            c = connected(f)
            c.plan(
                "qa",
                collect("非法来源", raw + "\n审批：同意", category="collaboration"),
                400,
            )
            c.plan(
                "qa",
                collect("已过期", source(through=day(-1)), category="collaboration"),
                409,
            )
            a = put(c)
            b = c.apply(
                "qa",
                collect("第二份", source(order="已完成"), category="collaboration"),
            )
            c.plan("planner", action("review", b), 409)
            c.plan(
                "qa",
                collect(
                    "演练 · 销售 · 记录",
                    source(ref="SYN-X"),
                    category="collaboration",
                    doc=a["doc"],
                    parent=a["version"],
                ),
                409,
            )
            put(c, "采购", ref="SYN-A", order="暂缓")
            self.assertFalse(records(c, "planner"))

    def test_marker_follows_a_fast_revision_and_old_log_pages_are_pinned(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            b = put(c, "仓库", order="暂缓")
            b = put(c, "仓库", b, order="已撤回")
            self.assertEqual(item(c)["state"], "open")
            for i in range(4):
                act(c, "clerk", "take", str(i))
                act(c, "clerk", "release", "已核实范围，请同事接手")
            row = item(c)
            self.assertTrue(row["more"])
            msg = dict(
                op="memory.history", target=row["id"], revision=row["revision"], page=2
            )
            page = c.request("qa", msg)
            self.assertFalse(page["more"])
            self.assertEqual(len(page["history"]), 2)
            self.assertEqual(page["history"][-1]["note"], "0")
            c.request("planner", msg, 409)
            c.request("viewer", msg, 409)
            for page in (0, -1, 1.1, True, "2", 10001):
                c.request("qa", dict(msg, page=page), 400)
            c.request("qa", dict(msg, actor="planner"), 400)
            put(c, "仓库", b, order="已安排")
            c.request("qa", msg, 409)

    def test_revoke_and_rejoin_discard_confirmation_and_prior_discussion(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            put(c, "质量")
            token = act(c, "qa", "take", "只给本次双方")
            old = item(c)
            other = observe(c, "lead")
            with f.a.tx():
                f.a.db.execute(
                    "DELETE FROM team_members WHERE person='qa' AND team='lib-jb-editor'"
                )
            for who in ("planner", "clerk"):
                self.assertFalse(records(c, who))
            c.request("qa", receipt(token), 409)
            with f.a.tx():
                f.a._join_team(
                    "qa",
                    "lib-jb-editor",
                    f.a.event("membership", "lib-jb-editor", "local-operator"),
                )
            new = item(c)
            self.assertEqual((new["state"], new["history"]), ("open", []))
            self.assertNotEqual(old["revision"], new["revision"])
            c.request("qa", receipt(token), 404)
            self.assertEqual(other, observe(c, "lead"))

    def test_past_example_is_an_authorized_pointer_and_never_preapproves_the_next_decision(
        self,
    ):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            b = put(c, "仓库")
            act(c, "qa", "take")
            act(c, "qa", "submit", "上次分工甲组和乙组", "distinct")
            act(c, "planner", "confirm", "核对了两批样品")
            old = item(c)
            put(c, ref="SYN-X", shared="SYN-25")
            put(c, "仓库", ref="SYN-Y", shared="SYN-25")
            m = flow(c, "clerk")["memory"]
            new = m["records"][0]
            self.assertEqual(m["examples"], {new["id"]: old["id"]})
            self.assertEqual(new["state"], "open")
            self.assertIsNone(new["outcome"])
            self.assertEqual(new["history"], [])
            p = c.plan("clerk", choose(new, "take"))
            self.assertNotIn("上次分工", encode(p))
            self.assertNotIn(old["id"], encode(p))
            self.assertFalse(records(c, "lead"))
            self.assertFalse(records(c, "viewer"))
            put(c, "仓库", b, order="暂缓")
            latest = flow(c, "clerk")["memory"]
            self.assertNotIn("examples", latest)
            after = next(r for r in latest["records"] if r["id"] == new["id"])
            self.assertEqual(after, new)

    def test_three_people_one_case_and_no_overlap_when_same_side_or_same_author(self):
        with vault(self.root) as f:
            c = connected(f)
            put(c)
            put(c, ref="SYN-X", who="clerk")
            self.assertFalse(records(c, "qa"))
            put(c, "采购", who="qa", shared="SYN-SAME", ref="SYN-Y")
            put(c, "质量", who="qa", shared="SYN-SAME", ref="SYN-Z")
            self.assertFalse(records(c, "planner"))
            put(c, "仓库", ref="SYN-Q", order="暂缓")
            row = item(c)
            self.assertEqual(len(row["sources"]), 3)
            self.assertEqual(row["finding"], "conflict")
            self.assertEqual(item(c, "planner")["id"], row["id"])
            # A third side belongs to the same one case. No pairwise alarm fan-out.
            put(c, "质量", ref="SYN-E")
            self.assertEqual(len(item(c)["sources"]), 4)
