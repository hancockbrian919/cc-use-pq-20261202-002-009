"""审务转交联合办理：范围确认、签发、原子接收、隔离查询与重叠冲突。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from threading import Barrier, Thread

from patent_gate import desk_client
from patent_gate.contracts import Problem, stable_json
from patent_gate.http import Server
from support import NEXT_DOC, Scenario


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


JOINT_ROSTER = {
    "version": 1,
    "organisations": [
        {"id": "joint-plant-a", "label": "联轮甲外观厂", "kind": "enterprise"},
        {"id": "joint-plant-b", "label": "联轮乙外观厂", "kind": "enterprise"},
        {"id": "joint-agency", "label": "联办代理事务所", "kind": "agency"},
        {"id": "joint-station", "label": "联办审务站", "kind": "service"},
    ],
    "people": [
        {"id": "joint-owner-a", "organisation": "joint-plant-a", "role": "controller",
         "label": "甲厂负责人", "password": "joint-owner-a-passphrase-001"},
        {"id": "joint-owner-b", "organisation": "joint-plant-b", "role": "controller",
         "label": "乙厂负责人", "password": "joint-owner-b-passphrase-002"},
        {"id": "joint-agent", "organisation": "joint-agency", "role": "agent",
         "label": "联办代理员", "password": "joint-agent-passphrase-003"},
        {"id": "joint-clerk", "organisation": "joint-station", "role": "clerk",
         "label": "联办窗口经办人", "password": "joint-clerk-passphrase-004"},
        {"id": "joint-clerk-2", "organisation": "joint-station", "role": "clerk",
         "label": "联办窗口第二经办人", "password": "joint-clerk2-passphrase-005"},
        {"id": "joint-audit", "organisation": "joint-plant-a", "role": "auditor",
         "label": "甲厂审计员", "password": "joint-audit-passphrase-006"},
    ],
    "desks": [
        {"id": "joint-file-window", "organisation": "joint-station", "label": "联办预审窗口",
         "region": "joint-county", "action": "precheck"},
        {"id": "joint-mediation-window", "organisation": "joint-station", "label": "联办调解窗口",
         "region": "joint-county", "action": "mediation"},
        {"id": "joint-court-window", "organisation": "joint-station", "label": "联办审务转交窗口",
         "region": "joint-county", "action": "court_referral"},
    ],
}
JOINT_PASSWORDS = {person["id"]: person["password"] for person in JOINT_ROSTER["people"]}
REGION = "joint-county"
COURT_DESK = "joint-court-window"


class JointScenario(Scenario):
    def setUp(self):
        super().setUp()
        self.service.roster(JOINT_ROSTER)
        self.passwords.update(JOINT_PASSWORDS)

    # -- 合成业务装配 -------------------------------------------------------

    def mediated_case(self, owner, case_id, clerk, *, doc=None):
        """登记案件并经既有预审、调解两阶段推进到 mediated（可办审务转交）。"""
        document = doc or digest(f"joint-material-{case_id}")
        self.service.open_case(owner, {
            "id": case_id, "title": f"合成联办外观 {case_id}",
            "region": REGION, "document_digest": document,
        })
        pre = self.service.issue(owner, {
            "request_id": f"pre-request-{case_id}", "case_id": case_id,
            "revision": 1, "desk": "joint-file-window",
        })
        self.service.redeem(clerk, "joint-file-window", {
            "confirmation_id": f"pre-confirm-{case_id}", "handoff_token": pre["handoff_token"],
        })
        med = self.service.issue(owner, {
            "request_id": f"med-request-{case_id}", "case_id": case_id,
            "revision": 2, "desk": "joint-mediation-window",
        })
        self.service.redeem(clerk, "joint-mediation-window", {
            "confirmation_id": f"med-confirm-{case_id}", "handoff_token": med["handoff_token"],
        })
        return self.service.look_up_case(owner, case_id, {})

    def court_grant(self, owner, case_id, agent, grant_id, *, scopes=("court_referral",)):
        self.service.offer_delegation(owner, case_id, {
            "id": grant_id, "agent": "joint-agent", "scopes": list(scopes),
            "expires_at": self.clock() + 3600,
        })
        self.service.accept_delegation(agent, grant_id, {})
        return grant_id

    def open_joint(self, actor, items, *, request="joint-scope-request", desk=COURT_DESK):
        return self.service.joint_open_scope(actor, {
            "request_id": request, "desk": desk, "items": items,
        })

    def consent(self, owner, scope_id):
        return self.service.joint_consent(owner, scope_id, {})

    def issue_joint(self, actor, scope_id, *, request="joint-issue-request"):
        return self.service.joint_issue(actor, {"request_id": request, "scope_id": scope_id})

    def receive_joint(self, clerk, issued, *, confirmation="joint-confirm-1", desk=COURT_DESK):
        return self.service.joint_redeem(clerk, desk, {
            "confirmation_id": confirmation, "joint_token": issued["joint_token"],
        })

    def court_receipts(self, token, case_id=None):
        query = {"action": "court_referral", "limit": 100}
        if case_id:
            query["case"] = case_id
        return self.service.receipt_index(token, query)["items"]

    def joint_confirmation_rows(self):
        with self.db.transaction() as cx:
            return [dict(row) for row in cx.execute(
                "SELECT desk, confirmation_id, joint, clerk, receipt_sequences FROM joint_confirmations",
            ).fetchall()]


class JointContract(JointScenario):
    def test_single_enterprise_controller_runs_joint_and_original_receipts_still_work(self):
        owner = self.signin("joint-owner-a")
        clerk = self.signin("joint-clerk")
        first = self.mediated_case(owner, "jcase-a1", clerk)
        second = self.mediated_case(owner, "jcase-a2", clerk)
        scope = self.open_joint(owner, [
            {"case_id": "jcase-a1", "revision": first["revision"]},
            {"case_id": "jcase-a2", "revision": second["revision"]},
        ], request="scope-single")
        self.assertEqual(scope["enterprise_count"], 1)
        # 发起人即该企业负责人，拥有完整视图；其条目全部属于本企业。
        self.assertEqual(scope["viewer_scope"], "full")
        self.consent(owner, scope["id"])
        issued = self.issue_joint(owner, scope["id"], request="issue-single")
        self.assertEqual(issued["joint"]["state"], "issued")
        # 同会话同请求编号重试签发得到同一联合凭证与同一响应结构。
        reissued = self.issue_joint(owner, scope["id"], request="issue-single")
        self.assertEqual(reissued, issued)
        result = self.receive_joint(clerk, issued, confirmation="confirm-single-1")
        self.assertEqual({r["case_id"] for r in result["receipts"]}, {"jcase-a1", "jcase-a2"})
        for receipt in result["receipts"]:
            self.assertEqual(receipt["action"], "court_referral")
            self.assertEqual((receipt["accepted_revision"], receipt["resulting_revision"]), (3, 4))
            self.assertEqual(receipt["resulting_phase"], "referred")
            self.assertEqual(receipt["enterprise"], "joint-plant-a")
        self.assertEqual(
            self.service.look_up_case(owner, "jcase-a1", {})["phase"], "referred",
        )
        self.assertEqual(
            self.service.look_up_case(owner, "jcase-a2", {})["phase"], "referred",
        )
        # 原有接口仍可按案件单独查询各自回执，且与联合返回的冻结回执完全一致。
        for receipt in result["receipts"]:
            self.assertEqual(self.service.receipt(owner, receipt["sequence"], {}), receipt)
        indexed = self.court_receipts(owner)
        self.assertEqual({r["case_id"] for r in indexed}, {"jcase-a1", "jcase-a2"})
        # 联办确认号重试返回同一批原结果，不产生重复收件事实。
        retry = self.receive_joint(clerk, issued, confirmation="confirm-single-1")
        self.assertEqual(retry, result)
        self.assertEqual(len(self.court_receipts(owner, "jcase-a1")), 1)
        # 窗口可按确认号查到这次整体证据。
        evidence = self.service.joint_confirmation_view(
            clerk, COURT_DESK, "confirm-single-1", {})
        self.assertEqual(evidence["receipts"], result["receipts"])
        self.assertEqual(evidence["evidence_digest"], result["evidence_digest"])
        self.assertEqual(len(self.joint_confirmation_rows()), 1)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_multi_enterprise_agent_needs_each_grant_and_views_are_isolated(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        audit_a = self.signin("joint-audit")
        case_a = self.mediated_case(owner_a, "jcase-a1", clerk)
        case_b = self.mediated_case(owner_b, "jcase-b1", clerk)
        grant_a = self.court_grant(owner_a, "jcase-a1", agent, "grant-a1")
        grant_b = self.court_grant(owner_b, "jcase-b1", agent, "grant-b1")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-a1", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-b1", "revision": case_b["revision"], "delegation": grant_b},
        ], request="scope-multi")
        self.assertEqual(scope["viewer_scope"], "full")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        issued = self.issue_joint(agent, scope["id"], request="issue-multi")
        result = self.receive_joint(clerk, issued, confirmation="confirm-multi-1")
        by_case = {r["case_id"]: r for r in result["receipts"]}
        self.assertEqual(set(by_case), {"jcase-a1", "jcase-b1"})
        self.assertEqual(by_case["jcase-a1"]["delegation"], grant_a)
        self.assertEqual(by_case["jcase-b1"]["delegation"], grant_b)

        # 各企业只能通过联合结果看到自己的案件与回执。
        view_a = self.service.joint_status(owner_a, issued["joint"]["id"], {})
        view_b = self.service.joint_status(owner_b, issued["joint"]["id"], {})
        self.assertEqual([r["case_id"] for r in view_a["receipts"]], ["jcase-a1"])
        self.assertEqual([item["case_id"] for item in view_a["scope"]["items"]], ["jcase-a1"])
        self.assertEqual([c["enterprise"] for c in view_a["scope"]["consents"]], ["joint-plant-a"])
        self.assertEqual([r["case_id"] for r in view_b["receipts"]], ["jcase-b1"])
        leaked_a = stable_json(view_a)
        self.assertNotIn("jcase-b1", leaked_a)
        self.assertNotIn(digest("joint-material-jcase-b1"), leaked_a)
        leaked_audit = stable_json(self.service.audit_index(audit_a, {"limit": 100})["items"])
        self.assertNotIn("jcase-b1", leaked_audit)

        # 代理员作为两案的签发主体能看到本人形成的全部回执；窗口看到整体证据。
        self.assertEqual(
            {r["case_id"] for r in self.court_receipts(agent)}, {"jcase-a1", "jcase-b1"},
        )
        evidence = self.service.joint_confirmation_view(clerk, COURT_DESK, "confirm-multi-1", {})
        self.assertEqual(len(evidence["receipts"]), 2)
        self.assertEqual(
            {item["case_id"] for item in evidence["scope"]["items"]},
            {"jcase-a1", "jcase-b1"},
        )
        # 范围清单按身份过滤；无关企业与外机构窗口看不到该范围。
        list_a = self.service.joint_scope_index(owner_a, {})["items"]
        self.assertEqual([item["id"] for item in list_a], [scope["id"]])
        self.assertEqual(list_a[0]["viewer_consent"], "confirmed")
        outsider = self.signin("another-owner")
        self.assertEqual(self.service.joint_scope_index(outsider, {})["items"], [])
        self.error("not_found", self.service.joint_scope_status, outsider, scope["id"], {})
        other_clerk = self.signin("another-clerk")
        self.error(
            "not_found", self.service.joint_confirmation_view,
            other_clerk, COURT_DESK, "confirm-multi-1", {},
        )
        # 同一确认号被另一经办人使用即冲突；原经办人重试仍得原结果。
        clerk_two = self.signin("joint-clerk-2")
        self.error(
            "confirmation_conflict", self.receive_joint,
            clerk_two, issued, confirmation="confirm-multi-1",
        )
        self.assertEqual(self.receive_joint(clerk, issued, confirmation="confirm-multi-1"), result)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_each_case_requires_its_own_court_authority(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        case_a = self.mediated_case(owner_a, "jcase-auth-a", clerk)
        case_b = self.mediated_case(owner_b, "jcase-auth-b", clerk)
        case_pre = self.mediated_case(owner_a, "jcase-auth-pre", clerk)
        grant_a = self.court_grant(owner_a, "jcase-auth-a", agent, "grant-auth-a")
        # 只有甲案授权：乙案条目不得借用甲案授权。
        self.error("forbidden", self.open_joint, agent, [
            {"case_id": "jcase-auth-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-auth-b", "revision": case_b["revision"], "delegation": grant_a},
        ], request="scope-cross-grant")
        # 代理员对乙案完全没有授权，也不能省略授权。
        self.error("forbidden", self.open_joint, agent, [
            {"case_id": "jcase-auth-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-auth-b", "revision": case_b["revision"]},
        ], request="scope-no-grant")
        # 授权范围只覆盖预审时不能用于审务转交联合。
        pre_grant = self.court_grant(
            owner_a, "jcase-auth-pre", agent, "grant-pre-only", scopes=("precheck",),
        )
        self.error("forbidden", self.open_joint, agent, [
            {"case_id": "jcase-auth-pre", "revision": case_pre["revision"], "delegation": pre_grant},
            {"case_id": "jcase-auth-b", "revision": case_b["revision"]},
        ], request="scope-scope-mismatch")
        # 甲厂负责人不能凭本企业身份办理乙厂案件。
        self.error("forbidden", self.open_joint, owner_a, [
            {"case_id": "jcase-auth-a", "revision": case_a["revision"]},
            {"case_id": "jcase-auth-b", "revision": case_b["revision"]},
        ], request="scope-controller-cross")
        # 乙厂单独授予乙案 court_referral 后，同一代理员分别持权即可成范围。
        grant_b = self.court_grant(owner_b, "jcase-auth-b", agent, "grant-auth-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-auth-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-auth-b", "revision": case_b["revision"], "delegation": grant_b},
        ], request="scope-proper")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        issued = self.issue_joint(agent, scope["id"], request="issue-proper")
        result = self.receive_joint(clerk, issued, confirmation="confirm-auth-ok")
        self.assertEqual(len(result["receipts"]), 2)

    def test_revision_change_after_issue_fails_whole_joint_without_partial_progress(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        case_a = self.mediated_case(owner_a, "jcase-rev-a", clerk)
        case_b = self.mediated_case(owner_b, "jcase-rev-b", clerk)
        grant_a = self.court_grant(owner_a, "jcase-rev-a", agent, "grant-rev-a")
        grant_b = self.court_grant(owner_b, "jcase-rev-b", agent, "grant-rev-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-rev-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-rev-b", "revision": case_b["revision"], "delegation": grant_b},
        ], request="scope-rev")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        issued = self.issue_joint(agent, scope["id"], request="issue-rev")

        # 甲厂换版：企业确认绑定的是 revision 3，案件现在为 revision 4。
        revised = self.service.revise_case(owner_a, "jcase-rev-a", {
            "revision": 3, "document_digest": NEXT_DOC,
        })
        self.assertEqual(revised["revision"], 4)
        error = self.error(
            "joint_scope_blocked", self.receive_joint, clerk, issued,
            confirmation="confirm-rev-fail",
        )
        codes = {blocker["code"] for blocker in error.details["blockers"]}
        self.assertIn("stale_revision", codes)
        self.assertIn("joint_material_changed", codes)
        a_blocker = next(
            b for b in error.details["blockers"]
            if b["code"] == "joint_material_changed" and b["case_id"] == "jcase-rev-a"
        )
        self.assertEqual(a_blocker["current_revision"], 4)
        self.assertEqual(a_blocker["bound_revision"], 3)

        # 无任何部分推进：两案仍在 mediated，没有联合确认与审务回执。
        self.assertEqual(self.service.look_up_case(owner_a, "jcase-rev-a", {})["phase"], "mediated")
        self.assertEqual(self.service.look_up_case(owner_b, "jcase-rev-b", {})["phase"], "mediated")
        self.assertEqual(self.court_receipts(owner_a), [])
        self.assertEqual(self.court_receipts(owner_b), [])
        self.assertEqual(self.joint_confirmation_rows(), [])
        status = self.service.joint_status(agent, issued["joint"]["id"], {})
        self.assertEqual(status["joint"]["state"], "blocked")
        self.assertTrue(status["joint"]["blockers"])

        # 修正路径：按新版本重建范围并重新确认、签发，整组完整受理。
        new_scope = self.open_joint(agent, [
            {"case_id": "jcase-rev-a", "revision": 4, "delegation": grant_a},
            {"case_id": "jcase-rev-b", "revision": 3, "delegation": grant_b},
        ], request="scope-rev-fixed")
        self.consent(owner_a, new_scope["id"])
        self.consent(owner_b, new_scope["id"])
        new_issued = self.issue_joint(agent, new_scope["id"], request="issue-rev-fixed")
        result = self.receive_joint(clerk, new_issued, confirmation="confirm-rev-fixed")
        self.assertEqual({r["case_id"] for r in result["receipts"]},
                         {"jcase-rev-a", "jcase-rev-b"})
        by_case = {r["case_id"]: r for r in result["receipts"]}
        self.assertEqual(by_case["jcase-rev-a"]["resulting_revision"], 5)
        self.assertEqual(by_case["jcase-rev-b"]["resulting_revision"], 4)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_withdrawal_after_issue_aborts_joint_but_keeps_independent_handling(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        case_a = self.mediated_case(owner_a, "jcase-wd-a", clerk)
        case_b = self.mediated_case(owner_b, "jcase-wd-b", clerk)
        grant_a = self.court_grant(owner_a, "jcase-wd-a", agent, "grant-wd-a")
        grant_b = self.court_grant(owner_b, "jcase-wd-b", agent, "grant-wd-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-wd-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-wd-b", "revision": case_b["revision"], "delegation": grant_b},
        ], request="scope-wd")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        issued = self.issue_joint(agent, scope["id"], request="issue-wd")

        withdrawn = self.service.joint_withdraw(owner_b, scope["id"], {"reason": "合成企业撤回参与"})
        own_consent = next(c for c in withdrawn["consents"] if c["enterprise"] == "joint-plant-b")
        self.assertEqual(own_consent["state"], "withdrawn")
        status = self.service.joint_status(agent, issued["joint"]["id"], {})
        self.assertEqual(status["joint"]["state"], "canceled")
        self.assertIn("joint_consent_withdrawn", status["joint"]["reason"])
        self.error("joint_consent_withdrawn", self.receive_joint, clerk, issued,
                   confirmation="confirm-wd-fail")
        self.assertEqual(self.court_receipts(owner_a), [])
        self.assertEqual(self.court_receipts(owner_b), [])
        self.assertEqual(self.service.look_up_case(owner_b, "jcase-wd-b", {})["phase"], "mediated")

        # 撤回不影响各自案件的独立办理权：乙厂负责人直接走原单案接口完成审务转交。
        solo = self.service.issue(owner_b, {
            "request_id": "solo-wd-b", "case_id": "jcase-wd-b",
            "revision": 3, "desk": COURT_DESK,
        })
        receipt_b = self.service.redeem(clerk, COURT_DESK, {
            "confirmation_id": "solo-wd-b-confirm", "handoff_token": solo["handoff_token"],
        })
        self.assertEqual(receipt_b["resulting_phase"], "referred")
        b_court = self.service.receipt_index(
            owner_b, {"case": "jcase-wd-b", "action": "court_referral"},
        )["items"]
        self.assertEqual(b_court, [receipt_b])
        # 甲厂同样可以独立办理。
        solo_a = self.service.issue(owner_a, {
            "request_id": "solo-wd-a", "case_id": "jcase-wd-a",
            "revision": 3, "desk": COURT_DESK,
        })
        receipt_a = self.service.redeem(clerk, COURT_DESK, {
            "confirmation_id": "solo-wd-a-confirm", "handoff_token": solo_a["handoff_token"],
        })
        self.assertEqual(receipt_a["resulting_phase"], "referred")
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_decline_blocks_issuance_and_independent_path_remains_open(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        case_a = self.mediated_case(owner_a, "jcase-dc-a", clerk)
        case_b = self.mediated_case(owner_b, "jcase-dc-b", clerk)
        grant_a = self.court_grant(owner_a, "jcase-dc-a", agent, "grant-dc-a")
        grant_b = self.court_grant(owner_b, "jcase-dc-b", agent, "grant-dc-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-dc-a", "revision": case_a["revision"], "delegation": grant_a},
            {"case_id": "jcase-dc-b", "revision": case_b["revision"], "delegation": grant_b},
        ], request="scope-dc")
        self.consent(owner_a, scope["id"])
        declined = self.service.joint_decline(owner_b, scope["id"], {"reason": "合成企业拒绝参与"})
        self.assertEqual(declined["consents"][0]["state"], "declined")
        error = self.error("joint_scope_blocked", self.issue_joint, agent, scope["id"],
                           request="issue-dc")
        self.assertEqual(error.details["blockers"][0]["code"], "joint_consent_declined")
        # 拒绝后不能再补确认。
        self.error("joint_consent_declined", self.consent, owner_b, scope["id"])
        # 乙案仍可独立办理。
        solo = self.service.issue(owner_b, {
            "request_id": "solo-dc-b", "case_id": "jcase-dc-b",
            "revision": 3, "desk": COURT_DESK,
        })
        receipt = self.service.redeem(clerk, COURT_DESK, {
            "confirmation_id": "solo-dc-b-confirm", "handoff_token": solo["handoff_token"],
        })
        self.assertEqual(receipt["resulting_phase"], "referred")

    def test_overlapping_joints_sequentially_only_one_fully_accepted(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        a1 = self.mediated_case(owner_a, "jcase-ov-a1", clerk)
        a2 = self.mediated_case(owner_a, "jcase-ov-a2", clerk)
        b1 = self.mediated_case(owner_b, "jcase-ov-b1", clerk)
        ga1 = self.court_grant(owner_a, "jcase-ov-a1", agent, "grant-ov-a1")
        ga2 = self.court_grant(owner_a, "jcase-ov-a2", agent, "grant-ov-a2")
        gb1 = self.court_grant(owner_b, "jcase-ov-b1", agent, "grant-ov-b1")
        scope_one = self.open_joint(agent, [
            {"case_id": "jcase-ov-a1", "revision": a1["revision"], "delegation": ga1},
            {"case_id": "jcase-ov-b1", "revision": b1["revision"], "delegation": gb1},
        ], request="scope-ov-one")
        scope_two = self.open_joint(agent, [
            {"case_id": "jcase-ov-b1", "revision": b1["revision"], "delegation": gb1},
            {"case_id": "jcase-ov-a2", "revision": a2["revision"], "delegation": ga2},
        ], request="scope-ov-two")
        for owner, scope in ((owner_a, scope_one), (owner_b, scope_one),
                             (owner_a, scope_two), (owner_b, scope_two)):
            self.consent(owner, scope["id"])
        joint_one = self.issue_joint(agent, scope_one["id"], request="issue-ov-one")
        joint_two = self.issue_joint(agent, scope_two["id"], request="issue-ov-two")

        first = self.receive_joint(clerk, joint_one, confirmation="confirm-ov-one")
        self.assertEqual({r["case_id"] for r in first["receipts"]},
                         {"jcase-ov-a1", "jcase-ov-b1"})
        error = self.error("joint_scope_blocked", self.receive_joint, clerk, joint_two,
                           confirmation="confirm-ov-two")
        blocked_cases = {b["case_id"] for b in error.details["blockers"]}
        self.assertIn("jcase-ov-b1", blocked_cases)
        # 落败联合不得推进其独有案件；共享案件只有一份收件事实。
        self.assertEqual(self.service.look_up_case(owner_a, "jcase-ov-a2", {})["phase"], "mediated")
        self.assertEqual(self.court_receipts(owner_a, "jcase-ov-a2"), [])
        self.assertEqual(len(self.court_receipts(owner_b, "jcase-ov-b1")), 1)
        self.assertEqual(len(self.joint_confirmation_rows()), 1)
        self.error("not_found", self.service.joint_confirmation_view,
                   clerk, COURT_DESK, "confirm-ov-two", {})
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_concurrent_overlapping_joints_serialize_to_one_result(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        a1 = self.mediated_case(owner_a, "jcase-race-a1", clerk)
        a2 = self.mediated_case(owner_a, "jcase-race-a2", clerk)
        b1 = self.mediated_case(owner_b, "jcase-race-b1", clerk)
        ga1 = self.court_grant(owner_a, "jcase-race-a1", agent, "grant-race-a1")
        ga2 = self.court_grant(owner_a, "jcase-race-a2", agent, "grant-race-a2")
        gb1 = self.court_grant(owner_b, "jcase-race-b1", agent, "grant-race-b1")
        scope_one = self.open_joint(agent, [
            {"case_id": "jcase-race-a1", "revision": a1["revision"], "delegation": ga1},
            {"case_id": "jcase-race-b1", "revision": b1["revision"], "delegation": gb1},
        ], request="scope-race-one")
        scope_two = self.open_joint(agent, [
            {"case_id": "jcase-race-b1", "revision": b1["revision"], "delegation": gb1},
            {"case_id": "jcase-race-a2", "revision": a2["revision"], "delegation": ga2},
        ], request="scope-race-two")
        for owner, scope in ((owner_a, scope_one), (owner_b, scope_one),
                             (owner_a, scope_two), (owner_b, scope_two)):
            self.consent(owner, scope["id"])
        joint_one = self.issue_joint(agent, scope_one["id"], request="issue-race-one")
        joint_two = self.issue_joint(agent, scope_two["id"], request="issue-race-two")
        ready = Barrier(2)

        def attempt(index):
            ready.wait(timeout=5)
            issued = joint_one if index == 0 else joint_two
            confirmation = f"confirm-race-{index}"
            try:
                return ("ok", self.receive_joint(clerk, issued, confirmation=confirmation))
            except Problem as exc:
                return ("error", exc.code, exc.details)

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(attempt, (0, 1)))
        successes = [outcome for outcome in outcomes if outcome[0] == "ok"]
        failures = [outcome for outcome in outcomes if outcome[0] == "error"]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][1], "joint_scope_blocked")
        self.assertEqual(len(self.joint_confirmation_rows()), 1)
        winner_cases = {r["case_id"] for r in successes[0][1]["receipts"]}
        self.assertEqual(len(self.court_receipts(owner_a)) + len(self.court_receipts(owner_b)), 2)
        # 落败方独有案件保持调解阶段，绝无部分推进。
        if winner_cases == {"jcase-race-a1", "jcase-race-b1"}:
            self.assertEqual(
                self.service.look_up_case(owner_a, "jcase-race-a2", {})["phase"], "mediated",
            )
        else:
            self.assertEqual(
                self.service.look_up_case(owner_a, "jcase-race-a1", {})["phase"], "mediated",
            )
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_joint_meets_independent_confirmation_either_order_is_atomic(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        a1 = self.mediated_case(owner_a, "jcase-solo-a", clerk)
        b1 = self.mediated_case(owner_b, "jcase-solo-b", clerk)
        ga = self.court_grant(owner_a, "jcase-solo-a", agent, "grant-solo-a")
        gb = self.court_grant(owner_b, "jcase-solo-b", agent, "grant-solo-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-solo-a", "revision": a1["revision"], "delegation": ga},
            {"case_id": "jcase-solo-b", "revision": b1["revision"], "delegation": gb},
        ], request="scope-solo-meet")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        joint = self.issue_joint(agent, scope["id"], request="issue-solo-meet")

        # 独立的单案审务转交先被窗口完整受理（甲案）。
        solo = self.service.issue(owner_a, {
            "request_id": "solo-meet-a", "case_id": "jcase-solo-a",
            "revision": 3, "desk": COURT_DESK,
        })
        solo_receipt = self.service.redeem(clerk, COURT_DESK, {
            "confirmation_id": "solo-meet-a-confirm", "handoff_token": solo["handoff_token"],
        })
        self.assertEqual(solo_receipt["resulting_phase"], "referred")
        # 联合确认整体失败：乙案不得被连带推进。
        self.error("joint_scope_blocked", self.receive_joint, clerk, joint,
                   confirmation="confirm-meet-joint-fail")
        self.assertEqual(self.service.look_up_case(owner_b, "jcase-solo-b", {})["phase"],
                         "mediated")
        self.assertEqual(self.court_receipts(owner_b), [])
        self.assertEqual(len(self.joint_confirmation_rows()), 0)
        # 原有接口仍能查到先形成的独立回执。
        self.assertEqual(self.service.receipt(owner_a, solo_receipt["sequence"], {}),
                         solo_receipt)

    def test_joint_wins_then_overlapping_independent_confirmation_is_rejected(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        a1 = self.mediated_case(owner_a, "jcase-win-a", clerk)
        b1 = self.mediated_case(owner_b, "jcase-win-b", clerk)
        ga = self.court_grant(owner_a, "jcase-win-a", agent, "grant-win-a")
        gb = self.court_grant(owner_b, "jcase-win-b", agent, "grant-win-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-win-a", "revision": a1["revision"], "delegation": ga},
            {"case_id": "jcase-win-b", "revision": b1["revision"], "delegation": gb},
        ], request="scope-joint-wins")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        joint = self.issue_joint(agent, scope["id"], request="issue-joint-wins")

        # 与联合范围重叠的另一笔合法单案申请在联合兑付前已签发（此时两案仍在 mediated）。
        solo = self.service.issue(owner_a, {
            "request_id": "solo-win-a", "case_id": "jcase-win-a",
            "revision": 3, "desk": COURT_DESK,
        })
        # 联合先完整受理：两案同时进入 referred。
        joint_result = self.receive_joint(clerk, joint, confirmation="confirm-joint-wins")
        self.assertEqual(len(joint_result["receipts"]), 2)
        # 重叠的独立申请随后确认失败，且不产生第二份甲案回执。
        self.error("case_closed", self.service.redeem, clerk, COURT_DESK, {
            "confirmation_id": "solo-win-a-confirm", "handoff_token": solo["handoff_token"],
        })
        self.assertEqual(len(self.court_receipts(owner_a, "jcase-win-a")), 1)
        self.assertEqual(len(self.court_receipts(owner_b, "jcase-win-b")), 1)
        # 联办确认号重试仍返回原结果。
        self.assertEqual(
            self.receive_joint(clerk, joint, confirmation="confirm-joint-wins"), joint_result,
        )
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_retry_returns_original_result_after_enterprise_leaves_relationship(self):
        owner_a = self.signin("joint-owner-a")
        owner_b = self.signin("joint-owner-b")
        agent = self.signin("joint-agent")
        clerk = self.signin("joint-clerk")
        a1 = self.mediated_case(owner_a, "jcase-leave-a", clerk)
        b1 = self.mediated_case(owner_b, "jcase-leave-b", clerk)
        grant_a = self.court_grant(owner_a, "jcase-leave-a", agent, "grant-leave-a")
        grant_b = self.court_grant(owner_b, "jcase-leave-b", agent, "grant-leave-b")
        scope = self.open_joint(agent, [
            {"case_id": "jcase-leave-a", "revision": a1["revision"], "delegation": grant_a},
            {"case_id": "jcase-leave-b", "revision": b1["revision"], "delegation": grant_b},
        ], request="scope-leave")
        self.consent(owner_a, scope["id"])
        self.consent(owner_b, scope["id"])
        issued = self.issue_joint(agent, scope["id"], request="issue-leave")
        result = self.receive_joint(clerk, issued, confirmation="confirm-leave-1")
        receipt_b = next(r for r in result["receipts"] if r["case_id"] == "jcase-leave-b")

        # 事后撤权、暂停乙企业（离开关系）均不影响已冻结的联合确认。
        self.service.revoke_delegation(owner_a, grant_a, {"reason": "联办完成后撤权"})
        suspended = self.service.activation("organisation", "joint-plant-b", False)
        self.assertEqual(suspended["canceled_joints"], 0)
        retry = self.receive_joint(clerk, issued, confirmation="confirm-leave-1")
        self.assertEqual(retry, result)
        evidence = self.service.joint_confirmation_view(
            clerk, COURT_DESK, "confirm-leave-1", {})
        self.assertEqual(evidence["receipts"], result["receipts"])

        # 企业恢复后，其新会话仍可经原有接口查到本企业回执。
        self.service.activation("organisation", "joint-plant-b", True)
        owner_b_again = self.signin("joint-owner-b")
        self.assertEqual(self.service.receipt(owner_b_again, receipt_b["sequence"], {}), receipt_b)
        self.assertTrue(self.service.inspect()["audit"]["valid"])


class JointWireContract(JointScenario):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.service)
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.worker.start()
        self.addCleanup(self.finish_server)
        self.client = desk_client.Client(self.server.server_port)

    def finish_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=2)

    def connect_as(self, principal):
        signed = self.client.call("POST", "/v1/session",
                                  data={"person": principal, "password": self.passwords[principal]})
        session = desk_client.SessionFile(signed["session_token"], principal,
                                         signed["expires_at"], self.server.server_port)
        self.client.call("POST", "/v1/session/recheck", session=session,
                         data={"password": self.passwords[principal]})
        return session

    def wire(self, method, url, *, token=None, body=None):
        import http.client
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, url, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
        finally:
            connection.close()

    def advance_over_http(self, owner, clerk, case_id, revision, desk, request_id, confirm_id):
        ticket = self.client.call("POST", "/v1/handoffs", session=owner, data={
            "request_id": request_id, "case_id": case_id, "revision": revision, "desk": desk,
        })
        return self.client.call("POST", f"/v1/desks/{desk}/receive", session=clerk, data={
            "confirmation_id": confirm_id, "handoff_token": ticket["handoff_token"],
        })

    def test_http_joint_roundtrip_and_original_receipt_endpoint(self):
        owner = self.connect_as("joint-owner-a")
        clerk = self.connect_as("joint-clerk")
        self.client.call("POST", "/v1/cases", session=owner, data={
            "id": "wire-jcase-1", "title": "网线联办样件一", "region": REGION,
            "document_digest": digest("wire-jcase-1"),
        })
        self.client.call("POST", "/v1/cases", session=owner, data={
            "id": "wire-jcase-2", "title": "网线联办样件二", "region": REGION,
            "document_digest": digest("wire-jcase-2"),
        })
        self.advance_over_http(owner, clerk, "wire-jcase-1", 1, "joint-file-window",
                                "wire-pre-1", "wire-pre-confirm-1")
        self.advance_over_http(owner, clerk, "wire-jcase-1", 2, "joint-mediation-window",
                                "wire-med-1", "wire-med-confirm-1")
        self.advance_over_http(owner, clerk, "wire-jcase-2", 1, "joint-file-window",
                                "wire-pre-2", "wire-pre-confirm-2")
        self.advance_over_http(owner, clerk, "wire-jcase-2", 2, "joint-mediation-window",
                                "wire-med-2", "wire-med-confirm-2")
        scope = self.client.call("POST", "/v1/joint/scopes", session=owner, data={
            "request_id": "wire-scope-1", "desk": COURT_DESK,
            "items": [
                {"case_id": "wire-jcase-1", "revision": 3},
                {"case_id": "wire-jcase-2", "revision": 3},
            ],
        })
        self.assertEqual(scope["items"][0]["current_revision"], 3)
        self.client.call("POST", f"/v1/joint/scopes/{scope['id']}/consent", session=owner, data={})
        issued = self.client.call("POST", "/v1/joint/handoffs", session=owner, data={
            "request_id": "wire-issue-1", "scope_id": scope["id"],
        })
        result = self.client.call(
            "POST", f"/v1/desks/{COURT_DESK}/joint-receive", session=clerk,
            data={"confirmation_id": "wire-confirm-1", "joint_token": issued["joint_token"]},
        )
        self.assertEqual(len(result["receipts"]), 2)
        first_sequence = result["receipts"][0]["sequence"]
        fetched = self.client.call("GET", f"/v1/receipts/{first_sequence}", session=owner)
        self.assertEqual(fetched, result["receipts"][0])
        evidence = self.client.call(
            "GET", f"/v1/desks/{COURT_DESK}/joint-confirmations/wire-confirm-1", session=clerk,
        )
        self.assertEqual(evidence["receipts"], result["receipts"])
        retry = self.client.call(
            "POST", f"/v1/desks/{COURT_DESK}/joint-receive", session=clerk,
            data={"confirmation_id": "wire-confirm-1", "joint_token": issued["joint_token"]},
        )
        self.assertEqual(retry, result)
        scopes = self.client.call("GET", "/v1/joint/scopes?limit=10", session=owner)
        self.assertIn(scope["id"], [item["id"] for item in scopes["items"]])

    def test_http_blocked_joint_returns_structured_correction_details(self):
        owner = self.connect_as("joint-owner-a")
        clerk = self.connect_as("joint-clerk")
        self.client.call("POST", "/v1/cases", session=owner, data={
            "id": "wire-block-1", "title": "换版联办一", "region": REGION,
            "document_digest": digest("wire-block-1"),
        })
        self.client.call("POST", "/v1/cases", session=owner, data={
            "id": "wire-block-2", "title": "换版联办二", "region": REGION,
            "document_digest": digest("wire-block-2"),
        })
        for case_id in ("wire-block-1", "wire-block-2"):
            self.advance_over_http(owner, clerk, case_id, 1, "joint-file-window",
                                    f"wire-b-pre-{case_id}", f"wire-b-pre-c-{case_id}")
            self.advance_over_http(owner, clerk, case_id, 2, "joint-mediation-window",
                                    f"wire-b-med-{case_id}", f"wire-b-med-c-{case_id}")
        scope = self.client.call("POST", "/v1/joint/scopes", session=owner, data={
            "request_id": "wire-block-scope", "desk": COURT_DESK,
            "items": [
                {"case_id": "wire-block-1", "revision": 3},
                {"case_id": "wire-block-2", "revision": 3},
            ],
        })
        self.client.call("POST", f"/v1/joint/scopes/{scope['id']}/consent", session=owner, data={})
        issued = self.client.call("POST", "/v1/joint/handoffs", session=owner, data={
            "request_id": "wire-block-issue", "scope_id": scope["id"],
        })
        self.client.call("POST", "/v1/cases/wire-block-1/material", session=owner, data={
            "revision": 3, "document_digest": NEXT_DOC,
        })
        body = json.dumps({
            "confirmation_id": "wire-block-confirm", "joint_token": issued["joint_token"],
        }).encode()
        status, response = self.wire(
            "POST", f"/v1/desks/{COURT_DESK}/joint-receive", token=clerk.token, body=body,
        )
        self.assertEqual(status, 409)
        self.assertEqual(response["error"]["code"], "joint_scope_blocked")
        codes = {b["code"] for b in response["error"]["details"]["blockers"]}
        self.assertIn("stale_revision", codes)
        self.assertIn("joint_material_changed", codes)

    def test_desk_client_joint_issue_and_receive_cli_roundtrip(self):
        owner_token = self.signin("joint-owner-a")
        clerk_token = self.signin("joint-clerk")
        case_one = self.mediated_case(owner_token, "cli-jcase-1", clerk_token)
        case_two = self.mediated_case(owner_token, "cli-jcase-2", clerk_token)
        scope = self.open_joint(owner_token, [
            {"case_id": "cli-jcase-1", "revision": case_one["revision"]},
            {"case_id": "cli-jcase-2", "revision": case_two["revision"]},
        ], request="cli-scope")
        self.consent(owner_token, scope["id"])

        owner_session = self.connect_as("joint-owner-a")
        clerk_session = self.connect_as("joint-clerk")
        owner_path = self.root / "joint-owner.session"
        clerk_path = self.root / "joint-clerk.session"
        desk_client.save_session(owner_path, owner_session)
        desk_client.save_session(clerk_path, clerk_session)
        payload = self.root / "joint-issue.json"
        joint_file = self.root / "joint.handoff"
        payload.write_text(json.dumps({
            "request_id": "cli-issue", "scope_id": scope["id"],
        }))
        parse = desk_client.parser().parse_args

        def command(session_path, *operation):
            return parse(["--port", str(self.server.server_port), "--session", str(session_path),
                          *operation])

        issued_preview = desk_client.run(command(
            owner_path, "joint-issue", str(payload), str(joint_file)))
        self.assertNotIn("joint_token", issued_preview)
        self.assertEqual(joint_file.stat().st_mode & 0o777, 0o600)
        received = desk_client.run(command(
            clerk_path, "joint-receive", COURT_DESK, "cli-confirm-1", str(joint_file)))
        self.assertEqual(len(received["receipts"]), 2)
        self.assertNotIn("joint_token", received)
        evidence = desk_client.run(command(
            clerk_path, "joint-confirmation", COURT_DESK, "cli-confirm-1"))
        self.assertEqual(evidence["receipts"], received["receipts"])
        os.chmod(joint_file, 0o644)
        self.error("unsafe_handoff_file", desk_client.token_file, joint_file)
