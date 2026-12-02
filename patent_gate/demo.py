"""在临时目录内演示合成设计专利案件的跨窗口交接。"""

import hashlib
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory

from .contracts import Problem
from .service import Service
from .storage import Database


def local_fixture():
    factories = {
        "sample-factory": ("新轮样品厂", "enterprise"),
        "joint-demo-factory": ("联办合成厂", "enterprise"),
        "sample-agency": ("样式事务所", "agency"),
        "sample-center": ("模拟预审中心", "service"),
        "sample-court": ("模拟审务站", "service"),
    }
    participants = (
        ("factory-owner", "sample-factory", "样品厂负责人", "controller"),
        ("joint-demo-owner", "joint-demo-factory", "联办厂负责人", "controller"),
        ("agency-agent", "sample-agency", "受托代理员", "agent"),
        ("center-clerk", "sample-center", "快维中心经办人", "clerk"),
        ("court-clerk", "sample-court", "审务站经办人", "clerk"),
        ("factory-audit", "sample-factory", "样品厂审计员", "auditor"),
    )
    windows = (
        ("file-window", "sample-center", "预审窗口", "precheck"),
        ("mediation-window", "sample-center", "调解窗口", "mediation"),
        ("court-window", "sample-court", "审务转交窗口", "court_referral"),
    )
    passwords = {person[0]: secrets.token_urlsafe(24) for person in participants}
    return {
        "version": 1,
        "organisations": [
            {"id": key, "label": name, "kind": kind} for key, (name, kind) in factories.items()
        ],
        "people": [
            {"id": person, "organisation": org, "label": name, "role": role,
             "password": passwords[person]}
            for person, org, name, role in participants
        ],
        "desks": [
            {"id": desk, "organisation": org, "label": name, "region": "sample-county",
             "action": action}
            for desk, org, name, action in windows
        ],
    }, passwords


def verified(service, principal, password):
    session = service.signin({"person": principal, "password": password})
    token = session["session_token"]
    service.recheck(token, {"password": password})
    return token


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_scenario(service, passwords):
    owner = verified(service, "factory-owner", passwords["factory-owner"])
    agent = verified(service, "agency-agent", passwords["agency-agent"])
    center = verified(service, "center-clerk", passwords["center-clerk"])
    court = verified(service, "court-clerk", passwords["court-clerk"])
    auditor = service.signin({
        "person": "factory-audit", "password": passwords["factory-audit"],
    })["session_token"]
    case = service.open_case(owner, {
        "id": "design-sample", "title": "合成车架外观图样", "region": "sample-county",
        "document_digest": hashlib.sha256("车架草图一".encode()).hexdigest(),
    })
    grant = service.offer_delegation(owner, case["id"], {
        "id": "design-mandate", "agent": "agency-agent",
        "scopes": ["precheck", "mediation", "court_referral"], "expires_at": service.now() + 900,
    })
    service.accept_delegation(agent, grant["id"], {})
    outcomes = []
    stages = (
        ("file-window", center, "accepted"),
        ("mediation-window", center, "mediated"),
        ("court-window", court, "referred"),
    )
    for index, (desk, clerk, phase) in enumerate(stages, 1):
        ticket = service.issue(agent, {
            "request_id": f"submit-{index}", "case_id": case["id"], "revision": case["revision"],
            "desk": desk, "delegation": grant["id"],
        })
        confirmation = {"confirmation_id": f"confirm-{index}", "handoff_token": ticket["handoff_token"]}
        receipt = service.redeem(clerk, desk, confirmation)
        require(receipt == service.redeem(clerk, desk, confirmation), "重试返回了不同回执")
        require(receipt["resulting_phase"] == phase, "办件阶段未正确推进")
        case = service.look_up_case(owner, case["id"], {})
        require(case["revision"] == receipt["resulting_revision"], "回执和案件版本不一致")
        outcomes.append(receipt)
    service.revoke_delegation(owner, grant["id"], {"reason": "模拟案件已交接"})
    try:
        service.look_up_case(agent, case["id"], {})
    except Problem as exc:
        if exc.status != 404:
            raise
    else:
        raise RuntimeError("撤权后仍能查询当前案件")
    company_receipts = service.receipt_index(auditor, {"case": case["id"]})["items"]
    historical_receipts = service.receipt_index(agent, {"case": case["id"]})["items"]
    chain = service.inspect()["audit"]
    require(company_receipts == outcomes, "企业审计员未取得完整回执")
    require(historical_receipts == outcomes, "撤销授权后经办历史未保留")
    require(chain["valid"], "审计链完整性检查失败")
    joint = run_joint_scenario(service, passwords)
    return {
        "case": case, "receipts": outcomes, "delegation_state": "revoked",
        "registry_audit": chain, "joint": joint,
    }


def run_joint_scenario(service, passwords):
    """两家合成企业的两件外观案件经联合范围确认后一次性审务转交。"""
    owner_a = verified(service, "factory-owner", passwords["factory-owner"])
    owner_b = verified(service, "joint-demo-owner", passwords["joint-demo-owner"])
    agent = verified(service, "agency-agent", passwords["agency-agent"])
    center = verified(service, "center-clerk", passwords["center-clerk"])
    court = verified(service, "court-clerk", passwords["court-clerk"])

    mediated = []
    for case_id, owner in (("joint-design-a", owner_a), ("joint-design-b", owner_b)):
        service.open_case(owner, {
            "id": case_id, "title": f"同一争议联合外观 {case_id}",
            "region": "sample-county",
            "document_digest": hashlib.sha256(f"joint-drawing-{case_id}".encode()).hexdigest(),
        })
        pre = service.issue(owner, {
            "request_id": f"joint-pre-{case_id}", "case_id": case_id, "revision": 1,
            "desk": "file-window",
        })
        service.redeem(center, "file-window", {
            "confirmation_id": f"joint-pre-confirm-{case_id}",
            "handoff_token": pre["handoff_token"],
        })
        med = service.issue(owner, {
            "request_id": f"joint-med-{case_id}", "case_id": case_id, "revision": 2,
            "desk": "mediation-window",
        })
        service.redeem(center, "mediation-window", {
            "confirmation_id": f"joint-med-confirm-{case_id}",
            "handoff_token": med["handoff_token"],
        })
        mediated.append(service.look_up_case(owner, case_id, {}))

    grant_a = service.offer_delegation(owner_a, "joint-design-a", {
        "id": "joint-mandate-a", "agent": "agency-agent",
        "scopes": ["court_referral"], "expires_at": service.now() + 900,
    })
    service.accept_delegation(agent, grant_a["id"], {})
    grant_b = service.offer_delegation(owner_b, "joint-design-b", {
        "id": "joint-mandate-b", "agent": "agency-agent",
        "scopes": ["court_referral"], "expires_at": service.now() + 900,
    })
    service.accept_delegation(agent, grant_b["id"], {})

    scope = service.joint_open_scope(agent, {
        "request_id": "joint-demo-scope", "desk": "court-window",
        "items": [
            {"case_id": "joint-design-a", "revision": mediated[0]["revision"],
             "delegation": grant_a["id"]},
            {"case_id": "joint-design-b", "revision": mediated[1]["revision"],
             "delegation": grant_b["id"]},
        ],
    })
    service.joint_consent(owner_a, scope["id"], {})
    service.joint_consent(owner_b, scope["id"], {})
    issued = service.joint_issue(agent, {
        "request_id": "joint-demo-issue", "scope_id": scope["id"],
    })
    confirmation = {"confirmation_id": "joint-demo-confirm-1",
                    "joint_token": issued["joint_token"]}
    result = service.joint_redeem(court, "court-window", confirmation)
    replay = service.joint_redeem(court, "court-window", confirmation)
    require(replay == result, "联合确认重试未返回同一批原回执")
    require(len(result["receipts"]) == 2, "联合办理应产生两件合法收件事实")
    require(all(r["resulting_phase"] == "referred" for r in result["receipts"]),
            "联合案件未同时进入审务转交阶段")
    company_a = service.receipt_index(owner_a, {"case": "joint-design-a"})["items"]
    company_b = service.receipt_index(owner_b, {"case": "joint-design-b"})["items"]
    require([r["case_id"] for r in company_a if r["action"] == "court_referral"]
            == ["joint-design-a"], "甲企业看到了不属于本企业的联合回执")
    require([r["case_id"] for r in company_b if r["action"] == "court_referral"]
            == ["joint-design-b"], "乙企业看到了不属于本企业的联合回执")
    evidence = service.joint_confirmation_view(
        court, "court-window", "joint-demo-confirm-1", {})
    require(evidence["receipts"] == result["receipts"], "窗口整体证据与兑付结果不一致")
    require(service.inspect()["audit"]["valid"], "联合演示后审计链校验失败")
    return {
        "scope_id": scope["id"], "joint_id": issued["joint"]["id"],
        "confirmation_id": "joint-demo-confirm-1",
        "receipt_sequences": [r["sequence"] for r in result["receipts"]],
        "retry_returns_original": True,
        "enterprise_isolation": ["joint-design-a", "joint-design-b"],
    }


def run():
    """演示所需数据库和身份材料仅在本次临时目录内产生。"""
    with TemporaryDirectory(prefix="patent-gate-") as directory:
        database = Database(Path(directory) / "demo.sqlite3")
        database.initialize()
        service = Service(database, secrets.token_bytes(32))
        roster, passwords = local_fixture()
        service.roster(roster)
        return run_scenario(service, passwords)
