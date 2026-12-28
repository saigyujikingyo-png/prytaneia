"""Synthetic collection-to-Office-Git rehearsal. No model, transport or real identity."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
import sqlite3
import unittest

from central import Rejected
import office_archive as archive
import office_collection as deliveries
import office_collection_review as review
import office_library as library
from office_authority import Office, Offline
from office_collection_review_schema import check
from office_files import sha
from office_storage import backup
from qa_team_vault import _new
from qa_workweek import OP, apply
from test_team_office import action, collect

JB = "lib-jb"
PRK = "lib-prk"
A = "产品编号：SYN-80\n客户：甲\n保质期：12个月\n状态：已批准\n生效日期：2026-01-01".encode()
B = "产品编号：SYN-80\n客户：乙\n保质期：18个月\n状态：已批准\n生效日期：2026-01-01".encode()
OLD = "产品编号：SYN-80\n客户：甲\n保质期：18个月\n状态：已作废\n修订日期：2026-12-27".encode()


def nonce():
    return uuid4().hex


class Review(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Office(self.root / "live", Offline(), workers=0)
        self.addCleanup(lambda: self.app.stop())
        _new(self.app, {"test": True})

    def restart(self):
        self.app.stop()
        self.app = Office(self.root / "live", Offline(), workers=0)

    def intake(self, actor, op, upload=None, **args):
        return deliveries.handle(self.app, actor, dict(op="intake." + op, **args), upload)

    def receive(self, files, actor="viewer", project=JB, skip=()):
        batch = nonce()
        route = self.intake(actor, "projects")["projects"][0]["route"]
        self.intake(actor, "begin", project=project, id=batch, route=route, note="", purpose="",
                    current="", files=[dict(path=name, size=len(data), digest=sha(data))
                                       for name, data in files])
        for pos, (_, data) in enumerate(files):
            if pos not in skip:
                self.send(batch, pos, data, actor, project)
        return batch

    def send(self, batch, position, data, actor="viewer", project=JB):
        return self.intake(actor, "put", BytesIO(data), project=project, id=batch, position=position,
                           offset=0, digest=sha(data))["item"]

    def withdraw(self, batch, position=0):
        return self.intake("viewer", "withdraw", project=JB, id=batch, position=position,
                           nonce=nonce(), reason="合成误交件")["items"][position]

    def request(self, op, actor="qa", **args):
        return review.handle(self.app, actor, dict(op="collection." + op, **args))

    def freeze(self):
        plan = self.request("planCut", project=JB)
        args = dict(project=JB, pin=plan["pin"], nonce=nonce())
        result = self.request("freeze", **args)
        self.assertEqual(result, self.request("freeze", **args))
        self.cut = result["cut"]
        return result

    def page(self, op="snapshot", actor="qa"):
        return self.request(op, actor, cut=self.cut, cursor=0)

    def clean(self, seq=0, previous=None, hint=None):
        args = dict(cut=self.cut, seq=seq, previous=previous, nonce=nonce(), hint=hint)
        reply = self.request("clean", **args)
        self.assertEqual(reply, self.request("clean", **args))
        return reply

    def organize(self, candidate, seq=0, *, customer="甲", title=None, prior=None, decision="none"):
        return self.request(
            "organize", cut=self.cut, seq=seq, previous=candidate["pin"], nonce=nonce(),
            answer="customer", decision=decision, resolution="按客户、批准记录和有效日期核对",
            category="spec", title=title or "合成规格 " + customer, location="L3",
            effective="2026-01-01", doc=prior and prior["doc"], parent=prior and prior["version"],
            scope=dict(product="SYN-80", customer=customer, region="境内", purpose="规格依据"),
        )

    def confirm(self, proposal, seq=0, actor="clerk", approve=True):
        return self.request("confirm", actor, cut=self.cut, seq=seq, previous=proposal["pin"],
                            nonce=nonce(), approve=approve, reason="按业务适用范围核实")

    def shelf(self, who, intent):
        preview = library.preview(self.app, None, who, "desk", intent)
        result = library.commit(self.app, None, who, "desk", nonce(), preview["pin"], intent)
        return result["entries"][0]

    def submit(self, confirmation, *, customer="甲", title=None, prior=None):
        return self.shelf("qa", collect(
            title or "合成规格 " + customer, dict(collection=confirmation["pin"]),
            doc=prior and prior["doc"], parent=prior and prior["version"],
        ))

    def process(self, seq=0, **kwargs):
        organized = self.organize(self.clean(seq), seq, **kwargs)
        return self.submit(self.confirm(organized, seq), **kwargs)

    def verify(self):
        return review.rehearse(self.app, "qa", self.cut, self.root / ("backup-" + nonce()),
                                self.root / ("fenced-" + nonce()))

    def activate(self, verification, actor="clerk"):
        return self.request("activate", actor, cut=self.cut, pin=verification["inventory"],
                            evidence=verification["pin"], nonce=nonce(), reason="已核对本批例外")

    def retire(self, actor):
        current = self.app.staff.current(OP, actor)
        del current["revision"]
        old = current.copy()
        current.update(active=False, projects=[], teams=[], sources=[], retain=[])
        apply(self.app, [current], nonce())
        return old

    def test_human_disagrees_with_hint_and_independent_gate(self):
        self.receive([("最终版.txt", A), ("较新/最终版.txt", OLD)])
        self.freeze()
        hint = dict(location="L3", category="quality", title="错误证书", version="误判断为旧版",
                    conflict="不适用", question="旧版？")
        candidate = self.clean(hint=hint)
        with self.assertRaises(Rejected):
            self.organize(candidate, decision="adopt")
        organized = self.organize(candidate, decision="reject")
        proposals = self.page("proposals", "clerk")["entries"]
        self.assertEqual(proposals[0]["pin"], organized["pin"])
        self.assertNotIn("path", proposals[0])
        self.assertNotIn("hint", proposals[0])
        with self.assertRaises(Rejected):
            self.submit(organized)
        for actor in ("viewer", "qa", "planner", "buyer"):
            with self.assertRaises(Rejected):
                self.confirm(organized, actor=actor)
        signed = self.confirm(organized)
        with self.assertRaises(Rejected):
            self.submit(signed, title="篡改")
        draft = self.submit(signed)
        self.assertEqual(self.app.workspace("qa"), [])
        for actor in ("clerk", "qa", "viewer", "lead"):
            with self.assertRaises(Rejected):
                self.shelf(actor, action("review", draft))
        self.shelf("planner", action("review", draft))
        with self.assertRaises(Rejected):
            self.shelf("planner", action("publish", draft))
        with self.assertRaises(Rejected):
            self.app.publish("planner", draft["doc"], draft["version"], None, nonce())
        self.assertEqual(library.board(self.app, "viewer")["entries"], [])
        self.assertEqual(self.page("baseline")["entries"][0]["basis"], review.GAP)
        recovery = self.verify()
        for actor in ("qa", "planner", "viewer", "buyer"):
            with self.assertRaises(Rejected):
                self.activate(recovery, actor)
        self.activate(recovery)
        self.assertEqual(library.board(self.app, "viewer")["entries"], [])
        official = self.shelf("planner", action("publish", draft))
        self.assertEqual(self.app.read("viewer", draft["doc"]), A)
        visible = library.board(self.app, "viewer")["entries"][0]
        self.assertEqual(visible["scope"]["customer"], "甲")
        self.assertNotIn("confirmedBy", visible)
        baseline = self.page("baseline")["entries"]
        self.assertEqual(baseline[0]["version"], official["version"])
        self.assertEqual(baseline[0]["confirmedBy"], "clerk")
        self.assertEqual(baseline[0]["reviewer"], "planner")
        self.assertEqual(baseline[1]["basis"], review.GAP)
        self.restart()
        self.assertEqual(self.page("baseline")["entries"], baseline)

    def test_immutable_cut_rechecks_and_late_missing_source(self):
        batch = self.receive([("一/版本.txt", A), ("二/版本.txt", B), ("缺件.txt", A),
                              ("误交.txt", B), ("隔离.txt", b"\0")], skip=(2,))
        self.withdraw(batch, 3)
        preview = self.request("planCut", project=JB)
        self.receive([("别名.txt", A)], "engineer")
        self.receive([("不公开.txt", A)], "manager", PRK)
        with self.assertRaises(Rejected):
            self.request("freeze", project=JB, pin=preview["pin"], nonce=nonce())
        initial = self.freeze()
        self.assertEqual(initial["mode"], "initial")
        self.assertEqual(initial["counts"], dict(missing=1, received=3, quarantined=1, withdrawn=1))
        page = self.page()["entries"]
        self.assertTrue(page[0]["conflict"])
        self.assertEqual(page[0]["copies"], 2)
        self.assertEqual(page[5]["owner"], "engineer")
        for actor in ("viewer", "engineer", "planner", "clerk", "editor", "buyer", "manager"):
            with self.assertRaises(Rejected):
                self.page(actor=actor)
        self.send(batch, 2, A)
        self.assertEqual(self.page()["entries"][2]["state"], "missing")
        self.assertEqual(self.page()["entries"][2]["currentState"], "received")
        for seq in (2, 3, 4):
            with self.assertRaises(Rejected):
                self.request("candidate", cut=self.cut, seq=seq)
        increment = self.freeze()
        self.assertEqual((increment["mode"], increment["total"]), ("increment", 1))
        self.assertEqual(self.page()["entries"][0]["path"], "缺件.txt")
        self.assertEqual(archive.overview(self.app, "qa", JB)["state"], "new")
        check(self.app.db)
        self.restart()
        self.assertEqual(self.page()["entries"][0]["path"], "缺件.txt")
        with self.assertRaises(sqlite3.IntegrityError), self.app.db:
            self.app.db.execute("UPDATE collection_sources SET state='missing'")
        with self.app.tx():
            self.app.event("intake-review-clean", "stray", "qa")
        with self.assertRaisesRegex(ValueError, "Missing collection review history"):
            backup(self.app, self.root / "bad")

    def test_different_customers_and_newer_revoked_copy(self):
        self.receive([("最终版.txt", OLD), ("目录1/规范.txt", A), ("目录2/规范.txt", B)])
        self.freeze()
        expired, first, second = [self.clean(i) for i in range(3)]
        self.assertEqual(self.request("candidate", cut=self.cut, seq=0)["evidence"]["status"],
                         "historical")
        with self.assertRaises(Rejected):
            self.organize(expired)
        self.request("resolve", cut=self.cut, selection=[dict(seq=0, previous=expired["pin"])],
                     answer="obsolete", reason="明确已作废，即使文件时间较新", nonce=nonce())
        compare = self.request("compare", cut=self.cut, seq=1, other=2)
        self.assertIn("different_scope", compare["comparison"]["flags"])
        with self.assertRaises(Rejected):
            self.organize(second, 2, customer="甲")
        drafts = []
        for i, candidate, customer in ((1, first, "甲"), (2, second, "乙")):
            organized = self.organize(candidate, i, customer=customer)
            draft = self.submit(self.confirm(organized, i), customer=customer)
            self.shelf("planner", action("review", draft))
            drafts.append(draft)
        self.activate(self.verify())
        for draft in drafts:
            self.shelf("planner", action("publish", draft))
        self.assertEqual([self.app.read("viewer", d["doc"]) for d in drafts], [A, B])
        self.assertEqual(self.page("baseline")["counts"], dict(official=2, obsolete=1))
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 4)

    def test_same_content_one_reviewed_document_two_sources(self):
        self.receive([("来自甲.txt", A)])
        self.receive([("同内容别名.txt", A)], "engineer")
        self.freeze()
        first, second = self.process(), self.process(1)
        self.assertEqual(first["version"], second["version"])
        self.assertEqual(second["action"], "identical")
        self.shelf("planner", action("review", first))
        self.activate(self.verify())
        self.shelf("planner", action("publish", first))
        baseline = self.page("baseline")
        self.assertEqual(baseline["paths"], 2)
        self.assertEqual(baseline["unique"], 1)
        self.assertEqual({r["sender"] for r in baseline["entries"]}, {"viewer", "engineer"})
        self.assertEqual(len({r["version"] for r in baseline["entries"]}), 1)
        self.assertEqual(len(library.board(self.app, "viewer")["entries"]), 1)
        check(self.app.db)

    def test_restart_cache_compare_translation_and_drop(self):
        common = "\n地区：境内\n用途：规格依据\n批准编号：SYN-NO".encode()
        primary = A + common
        translated = (
            "Product: SYN-80\nCustomer: 甲\nShelf life: 18 months\nStatus: approved"
            "\nEffective date: 2026-01-01\nRegion: 境内\nPurpose: 规格依据"
            "\nApproval: SYN-NO\nTranslation of: zh"
        ).encode()
        self.receive([("保质期.txt", primary), ("副本.txt", primary), ("EN.txt", translated)])
        self.freeze()
        import office_collection_evidence as extract
        with patch.object(extract, "inspect", wraps=extract.inspect) as called:
            self.assertEqual(len(review.clean_batch(self.app, "qa", self.cut)["entries"]), 3)
            self.assertEqual(called.call_count, 2)
            self.restart()
            self.assertFalse(review.clean_batch(self.app, "qa", self.cut)["entries"])
            self.assertEqual(called.call_count, 2)
        report = review.groups(self.app, "qa", self.cut)
        self.assertEqual(report["counts"]["unique_content"], 2)
        self.assertEqual(report["counts"]["questions"], 1)
        self.assertEqual(report["questions"][0]["reason"], "translation_mismatch")
        different = self.request("compare", cut=self.cut, seq=0, other=2)
        self.assertIn("translation_mismatch", different["comparison"]["flags"])
        self.assertEqual(different["comparison"]["conflicts"][0]["field"], "shelf_life")
        self.assertEqual(self.page("baseline")["counts"], dict(clean=3))
        self.assertEqual(library.board(self.app, "viewer")["entries"], [])
        discard = self.request("discard", cut=self.cut, seq=2, previous=different["right"],
                               reason="核实翻译", nonce=nonce())
        self.assertFalse(review.groups(self.app, "qa", self.cut)["questions"])
        self.assertNotEqual(self.clean(2, discard["pin"])["pin"], different["right"])

    def test_existing_first_delivery_uses_normal_increment_and_parent(self):
        records = [dict(path="最初.txt", size=len(A), digest=sha(A))]
        initial = archive.preview(self.app, "qa", JB, records)
        first = archive.begin(self.app, "qa", JB, records, initial["pin"], nonce())
        arc = self.app, "qa", first["id"], initial["pin"]
        archive.receive(*arc, sha(A), BytesIO(A))
        sealed = archive.seal(*arc, nonce())
        self.receive([("整理.txt", A)])
        initial_cut = self.freeze()
        self.assertEqual(initial_cut["mode"], "increment")
        draft = self.process()
        self.shelf("planner", action("review", draft))
        published = self.shelf("planner", action("publish", draft))
        self.assertEqual(self.app.read("viewer", draft["doc"]), A)
        revised = A.replace(b"12", b"18")
        self.receive([("整理.txt", revised)])
        update = self.freeze()
        self.assertNotEqual(update["cut"], initial_cut["cut"])
        self.assertEqual(self.app.read("viewer", draft["doc"]), A)
        amendment = self.process(prior=published)
        self.assertEqual(amendment["doc"], published["doc"])
        self.assertEqual(amendment["action"], "revision")
        self.assertEqual(self.app.read("viewer", draft["doc"]), A)
        self.shelf("planner", action("review", amendment))
        self.shelf("planner", action("publish", amendment))
        self.assertEqual(self.app.read("viewer", draft["doc"]), revised)
        self.assertEqual(self.app.read("viewer", draft["doc"], published["version"]), A)
        self.assertEqual(archive.status(*arc), sealed)
        self.assertEqual(self.app.one("SELECT count(*) FROM archive_batches")[0], 1)
        check(self.app.db)

    def test_withdrawal_or_correction_fences_processing_and_review(self):
        batch = self.receive([("一.txt", A), ("二.txt", B), ("三.txt", A)])
        self.freeze()
        staged = self.clean()
        self.withdraw(batch)
        with self.assertRaises(Rejected):
            self.organize(staged)
        with self.assertRaises(Rejected):
            self.request("candidate", cut=self.cut, seq=0)
        confirmation = self.confirm(self.organize(self.clean(1), 1, customer="乙"), 1)
        intent = collect("合成规格 乙", dict(collection=confirmation["pin"]))
        preview = library.preview(self.app, None, "qa", "desk", intent)
        self.withdraw(batch, 1)
        with self.assertRaises(Rejected):
            library.commit(self.app, None, "qa", "desk", nonce(), preview["pin"], intent)
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 0)
        draft = self.process(2)
        self.shelf("planner", action("review", draft))
        rehearsal = self.verify()
        self.assertTrue(self.withdraw(batch, 2)["correction"])
        with self.assertRaises(Rejected):
            self.activate(rehearsal)
        self.assertEqual(self.page("baseline")["counts"], dict(withdrawn=2, correction=1))
        with self.assertRaises(Rejected):
            self.shelf("planner", action("publish", draft))
        self.shelf("planner", action("return", draft, "请核实来源"))
        self.assertEqual(library.board(self.app, "viewer")["entries"], [])

    def test_role_change_even_rejoin_invalidates_old_business_approval(self):
        self.receive([("规范.txt", A)])
        self.freeze()
        submitted = self.confirm(self.organize(self.clean()))
        former = self.retire("clerk")
        with self.assertRaises(Rejected):
            self.page("proposals", "clerk")
        with self.assertRaises(Rejected):
            self.submit(submitted)
        apply(self.app, [former], nonce())
        with self.assertRaises(Rejected):
            self.submit(submitted)
        renewed = self.clean(previous=submitted["pin"])
        draft = self.submit(self.confirm(self.organize(renewed)))
        self.shelf("planner", action("review", draft))
        self.activate(self.verify())
        previous = self.retire("planner")
        apply(self.app, [previous], nonce())
        with self.assertRaises(Rejected):
            self.shelf("planner", action("publish", draft))
        self.assertEqual(self.page("baseline")["counts"], dict(blocked=1))
        self.assertFalse(library.board(self.app, "viewer")["entries"])

    def test_no_authority_from_hints_and_no_public_or_merge_route(self):
        self.receive([("规范.txt", A)])
        self.freeze()
        invalid = dict(location="R99C1", category="spec", title="不实建议", version="最新版",
                       conflict="", question="")
        with self.assertRaises(Rejected):
            self.clean(hint=invalid)
        proposal = self.organize(self.clean())
        negative = self.confirm(proposal, approve=False)
        with self.assertRaises(Rejected):
            self.submit(negative)
        with self.assertRaises(Rejected):
            self.confirm(proposal)
        signed = self.confirm(self.organize(self.clean(previous=negative["pin"])))
        source = dict(collection=signed["pin"])
        for category in ("public", "delivery", "collaboration", "quality"):
            with self.assertRaises(Rejected):
                self.shelf("qa", collect("合成规格 甲", source, category=category))
        with self.assertRaises(Rejected):
            self.shelf("editor", collect("合成规格 甲", source, project=PRK))
        with self.assertRaises(Rejected):
            self.shelf("clerk", collect("合成规格 甲", source))
        with self.assertRaises(Rejected):
            self.shelf("qa", collect("合成规格 甲", dict(source, approved=True)))
        self.assertFalse(self.app.one("SELECT * FROM docs"))

    def test_integrity_and_unavailable_storage_prevent_false_filing(self):
        self.receive([("规范.txt", A)])
        self.freeze()
        pending = self.confirm(self.organize(self.clean()))
        original = self.app.collection_store(JB).path(sha(A))
        original.write_bytes(b"bad")
        with self.assertRaises(Rejected):
            self.submit(pending)
        with self.assertRaises(ValueError):
            self.verify()
        original.write_bytes(A)
        self.app.store.limit = 1
        with self.assertRaises(Rejected) as problem:
            self.submit(pending)
        self.assertEqual(problem.exception.status, 507)
        self.assertFalse(self.app.one("SELECT * FROM docs"))
        self.assertEqual(self.page()["entries"][0]["currentState"], "received")
        self.assertEqual(self.app.collection_store(JB).read(sha(A)), A)

    def test_business_answer_is_evidence_not_authority(self):
        common = "\n地区：境内\n用途：规格依据\n批准编号：SYN-42".encode()
        self.receive([("A.txt", A + common), ("B.txt", A.replace(b"12", b"18") + common)])
        self.freeze()
        a, b = self.clean(), self.clean(1)
        selection = [dict(seq=i, previous=r["pin"]) for i, r in enumerate((a, b))]
        self.request("resolve", cut=self.cut, selection=selection, answer="refer",
                     reason="请核实保质期差异", nonce=nonce())
        questions = self.page("proposals", "clerk")["entries"]
        self.assertEqual(len(questions), 1)
        question = questions[0]
        difference = question["differences"]["conflicts"][0]
        self.assertEqual(difference["field"], "shelf_life")
        self.assertEqual({x["value"] for group in difference["alternatives"] for x in group},
                         {"12个月", "18个月"})
        self.assertNotIn("path", question)
        args = dict(cut=self.cut, seq=0, previous=question["pin"], answer="choose",
                    selected=[dict(seq=1, customer="")], reason="已核对修订记录", nonce=nonce())
        for actor in ("qa", "planner", "buyer", "viewer"):
            with self.assertRaises(Rejected):
                self.request("answer", actor, **args)
        results = self.request("answer", "clerk", **args)["entries"]
        self.assertFalse(self.page("proposals", "clerk")["entries"])
        self.assertEqual(self.page("baseline")["counts"], dict(not_selected=1, selected=1))
        with self.assertRaises(Rejected):
            self.submit(results[1])
        with self.assertRaises(Rejected):
            self.organize(results[0])
        self.assertFalse(self.app.one("SELECT * FROM docs"))
        proposal = self.request(
            "organize", cut=self.cut, seq=1, previous=results[1]["pin"], nonce=nonce(),
            answer="choose", decision="none", resolution="采用岗位核对结论，保质期18个月",
            category="spec", title="合成规格 甲", location="L3",
            effective="2026-01-01", doc=None, parent=None,
            scope=dict(product="SYN-80", customer="甲", region="境内", purpose="规格依据"),
        )
        draft = self.submit(self.confirm(proposal, 1))
        self.shelf("planner", action("review", draft))
        self.activate(self.verify())
        self.shelf("planner", action("publish", draft))
        self.assertEqual(self.app.read("viewer", draft["doc"]), A.replace(b"12", b"18") + common)

    def test_referral_stops_after_either_source_is_withdrawn(self):
        batch = self.receive([("A.txt", A), ("B.txt", B)])
        self.freeze()
        selection = [dict(seq=i, previous=self.clean(i)["pin"]) for i in (0, 1)]
        self.request("resolve", cut=self.cut, selection=selection, answer="refer",
                     reason="核实客户范围", nonce=nonce())
        q = self.page("proposals", "clerk")["entries"][0]
        self.withdraw(batch, 1)
        self.assertFalse(self.page("proposals", "clerk")["entries"])
        with self.assertRaises(Rejected):
            self.request("answer", "clerk", cut=self.cut, seq=0, previous=q["pin"],
                         answer="obsolete", selected=[], reason="均已作废", nonce=nonce())
        self.assertEqual(self.page("baseline")["counts"], dict(refer=1, withdrawn=1))

    def test_supplement_keeps_frozen_manifest_decision_and_publication_history(self):
        self.receive([("原件.txt", A)])
        initial = self.freeze()
        first = self.process()
        self.shelf("planner", action("review", first))
        self.activate(self.verify())
        old = self.shelf("planner", action("publish", first))
        frozen = self.page("baseline")
        self.assertEqual(frozen["atActivation"][0]["state"], "reviewed")
        self.assertEqual(library.board(self.app, "qa")["entries"][0]["collection"]["cut"], self.cut)
        self.receive([("原件.txt", A.replace(b"12", b"18"))])
        self.assertEqual(self.freeze()["mode"], "increment")
        new = self.process(prior=old)
        self.shelf("planner", action("review", new))
        self.shelf("planner", action("publish", new))
        self.assertEqual(self.page("baseline")["counts"], {"official": 1})
        self.cut = initial["cut"]
        history = self.page("baseline")
        self.assertEqual(history["counts"], {"history": 1})
        self.assertEqual(history["entries"][0]["issuedVersion"], old["version"])
        self.assertEqual(history["atActivation"], frozen["atActivation"])
        self.assertEqual(history["assessedPin"], frozen["assessedPin"])
        self.assertEqual(history["evidence"], frozen["evidence"])
        self.assertEqual(self.page()["entries"][0]["digest"], sha(A))
        self.restart()
        self.assertEqual(self.page("baseline"), history)

    def test_independent_approval_for_customer_specific_parallel_choices(self):
        self.receive([("甲.txt", A), ("乙.txt", B)])
        self.freeze()
        selection = [dict(seq=i, previous=self.clean(i)["pin"]) for i in (0, 1)]
        self.request("resolve", cut=self.cut, selection=selection, answer="refer",
                     reason="各客户的规格是否应分开？", nonce=nonce())
        q = self.page("proposals", "clerk")["entries"][0]
        args = dict(cut=self.cut, seq=0, previous=q["pin"], answer="customer",
                    selected=[dict(seq=0, customer="甲"), dict(seq=1, customer="甲")],
                    reason="根据各自客户记录", nonce=nonce())
        with self.assertRaises(Rejected):
            self.request("answer", "clerk", **args)
        args["selected"][1]["customer"] = "乙"
        separate = self.request("answer", "clerk", **args)["entries"]
        for i, customer in enumerate(("甲", "乙")):
            proposal = self.organize(separate[i], i, customer=customer)
            self.assertEqual(proposal["step"], "organize")
        self.assertEqual(len(self.page("proposals", "clerk")["entries"]), 2)
        self.assertEqual(library.board(self.app, "viewer")["entries"], [])

    def test_revoke_while_processing_and_changed_inspection_policy(self):
        batch = self.receive([("合成.txt", A), ("隔离.txt", b"z" * 5000)])
        self.freeze()
        import office_collection_evidence as extract
        inspect = extract.inspect

        def during_extraction(*args):
            report = inspect(*args)
            self.withdraw(batch)
            return report

        with patch.object(extract, "inspect", during_extraction):
            with self.assertRaises(Rejected):
                self.clean()
        self.assertFalse(self.app.one("SELECT * FROM collection_steps"))
        blocked = self.clean(1)
        self.assertEqual(self.page("baseline")["counts"], dict(quarantined=1, withdrawn=1))
        with self.assertRaises(Rejected):
            self.organize(blocked, 1)
        with patch.object(extract, "PARSER_VERSION", "synthetic-new-parser"):
            self.assertEqual(len(review.clean_batch(self.app, "qa", self.cut)["entries"]), 1)

    def test_interruption_replay_and_source_integrity_through_publication(self):
        self.receive([("规范.txt", A)])
        self.freeze()
        signed = self.confirm(self.organize(self.clean()))
        intent = collect("合成规格 甲", dict(collection=signed["pin"]))
        plan = library.preview(self.app, None, "qa", "desk", intent)
        args = None, "qa", "desk", nonce(), plan["pin"], intent

        def fault_at(target):
            def fail(when):
                if when == target:
                    raise RuntimeError("synthetic-interruption")
            return patch.object(self.app, "fault", fail)

        with fault_at("before_commit"), self.assertRaises(RuntimeError):
            library.commit(self.app, *args)
        self.assertEqual(self.page()["entries"][0]["currentState"], "received")
        self.assertFalse(self.app.store.path(sha(A)).exists())
        with fault_at("after_commit"), self.assertRaises(RuntimeError):
            library.commit(self.app, *args)
        self.restart()
        ack = library.receipt(self.app, "qa", args[3], args[4])
        self.assertEqual(ack, library.commit(self.app, *args))
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 1)
        draft = ack["entries"][0]
        self.shelf("planner", action("review", draft))
        self.activate(self.verify())
        self.app.collection_store(JB).path(sha(A)).write_bytes(b"tampered")
        with self.assertRaises(Rejected):
            self.shelf("planner", action("publish", draft))
        self.assertFalse(library.board(self.app, "viewer")["entries"])

    def test_review_checks_do_not_reserve_generic_draft_source_prefixes(self):
        doc = self.app.create("qa", JB, "独立普通草稿", nonce())["doc"]
        self.app.draft("qa", doc, BytesIO(b"other"), None, "collection:other", nonce())
        check(self.app.db)
        self.restart()

    def test_offline_two_staff_four_batches_partial_release(self):
        metadata = "\n地区：境内\n用途：规格依据\n批准编号：SYN-001".encode()
        primary = A + metadata
        translated = (
            "Product: SYN-80\nCustomer: 甲\nShelf life: 18 months\nStatus: approved"
            "\nEffective date: 2026-01-01\nRegion: 境内\nPurpose: 规格依据"
            "\nApproval: SYN-001\nTranslation of: zh"
        ).encode()
        with patch.object(self.app.engine, "generate", side_effect=AssertionError("model call")) as model:
            self.receive([("甲/规格.txt", primary), ("较新/规格.txt", OLD)])
            self.receive([("乙/规格.txt", B + metadata), ("附件.txt", b"\0")], "engineer")
            self.receive([("译文.txt", translated)])
            self.receive([("副本.txt", primary)], "engineer")
            frozen = self.freeze()
            self.assertEqual(frozen["total"], 6)
            self.assertEqual(frozen["counts"], dict(received=5, quarantined=1))
            review.clean_batch(self.app, "qa", self.cut)
            report = review.groups(self.app, "qa", self.cut)
            self.assertEqual(report["counts"], dict(
                paths=5, unique_content=4, candidates=4, groups=3, quarantined=0, questions=1,
            ))
            page = self.page()["entries"]
            for seq, answer in ((1, "obsolete"), (4, "unclear")):
                self.request("resolve", cut=self.cut, answer=answer,
                             selection=[dict(seq=seq, previous=page[seq]["last"])],
                             reason="核对状态与译文数值", nonce=nonce())
            drafts = []
            for seq, customer in ((0, "甲"), (2, "乙")):
                current = self.request("candidate", cut=self.cut, seq=seq)
                proposal = self.organize(current, seq, customer=customer)
                draft = self.submit(self.confirm(proposal, seq), customer=customer)
                self.shelf("planner", action("review", draft))
                drafts.append(draft)
            self.assertNotEqual(drafts[0]["doc"], drafts[1]["doc"])
            self.activate(self.verify())
            self.assertFalse(library.board(self.app, "viewer")["entries"])
            for draft in drafts:
                self.shelf("planner", action("publish", draft))
            self.assertEqual([self.app.read("viewer", r["doc"]) for r in drafts],
                             [primary, B + metadata])
            self.assertEqual(self.page("baseline")["counts"], dict(
                official=2, obsolete=1, quarantined=1, unclear=1, clean=1,
            ))
            model.assert_not_called()
