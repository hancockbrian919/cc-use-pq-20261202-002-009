"""同一争议的多件外观案件在审务转交窗口的联合办理。

联合办理把若干已处于调解完成阶段的案件纳入同一份联合范围：
各案企业由本机构已核验口令的负责人确认并绑定当时材料版本；
申请办理人必须对范围内每一案都具备 court_referral 权限
（同企业可由负责人直接办理，跨企业必须由分别获权的代理员承办）。
窗口一次联合确认在同一事务内推进全部案件并逐案写入既有回执，
任一案件不满足条件则整体回滚，不产生任何部分推进。
"""

import base64
import hashlib
import hmac
import json
import secrets

from . import audit, cases, delegations, identity, receipts
from .contracts import (
    Actor, Problem, conflict, denied, exact_object, fingerprint, identifier,
    integer, label, missing, opaque, reject, stable_json,
)

ACTION = "court_referral"
JOINT_TTL = 600
JOINT_MAX_CASES = 20
# 内部分凭证回执使用的确认号后缀含该字符；客户端确认号只允许小写标识字符，
# 因而不会与窗口逐案确认编号或其他流程的确认编号发生唯一约束冲突。
LEG_CONFIRMATION_MARKER = "~leg"


def joint_token_for(key, joint_id):
    signature = hmac.digest(
        key, f"patent-gate/joint-handoff/v1/{joint_id}".encode("ascii"), "sha256",
    )
    return base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")


def get_scope(cx, scope_id):
    row = cx.execute("SELECT * FROM joint_scopes WHERE id = ?", (scope_id,)).fetchone()
    if row is None:
        missing("联合范围")
    return row


def get_joint(cx, joint_id):
    row = cx.execute("SELECT * FROM joint_handoffs WHERE id = ?", (joint_id,)).fetchone()
    if row is None:
        missing("联合交接凭证")
    return row


def joint_public(joint):
    return {
        key: joint[key] for key in (
            "id", "scope", "request_id", "desk", "desk_organisation", "action",
            "state", "confirmation_id", "issued_at", "expires_at", "changed_at",
            "cancel_reason",
        )
    }


def joint_audience(cx, joint):
    """联合事件的受众固定为窗口机构、签发人所属机构和全部涉案企业。"""
    orgs = {joint["desk_organisation"]}
    issuer = cx.execute("SELECT organisation FROM people WHERE id = ?", (joint["actor"],)).fetchone()
    if issuer is not None:
        orgs.add(issuer["organisation"])
    rows = cx.execute(
        """SELECT DISTINCT c.enterprise FROM joint_scope_items i
           JOIN cases c ON c.id = i.case_id WHERE i.scope = ?""",
        (joint["scope"],),
    ).fetchall()
    orgs.update(row["enterprise"] for row in rows)
    return tuple(sorted(orgs))


def blocker(code, message, **extra):
    result = {"code": code, "message": message}
    result.update({key: value for key, value in extra.items() if value is not None})
    return result


def blocked(blockers):
    raise Problem(
        "joint_scope_blocked",
        "联合范围存在无法完整受理的事项，请按逐案明细修正后重新发起",
        409, {"blockers": blockers},
    )


# ---------------------------------------------------------------------------
# 联合范围确认
# ---------------------------------------------------------------------------

def parse_items(data):
    raw_items = data["items"]
    if not isinstance(raw_items, list) or not 2 <= len(raw_items) <= JOINT_MAX_CASES:
        reject("invalid_joint_items", f"联合范围须包含 2 至 {JOINT_MAX_CASES} 件案件")
    items = []
    seen = set()
    for position, raw in enumerate(raw_items):
        exact_object(raw, required=("case_id", "revision"), optional=("delegation",))
        case_id = identifier(raw["case_id"], "案件")
        revision = integer(raw["revision"], "材料版本", low=1, high=2**63 - 1)
        delegation_id = identifier(raw["delegation"], "授权") if "delegation" in raw else None
        if case_id in seen:
            reject("invalid_joint_items", "联合范围中的案件不得重复")
        seen.add(case_id)
        items.append({
            "position": position, "case_id": case_id, "revision": revision,
            "delegation": delegation_id,
        })
    return items


def command_for(desk_id, items):
    return fingerprint({
        "desk": desk_id,
        "items": [
            {"case_id": item["case_id"], "revision": item["revision"],
             "delegation": item["delegation"]}
            for item in items
        ],
    })


def validate_request(cx, now, actor, desk, items):
    """发起范围时的结构与权限预检；完整有效性在签发和窗口兑付时再次核对。"""
    if desk["action"] != ACTION:
        conflict("joint_action_mismatch", "联合办理仅适用于审务转交窗口")
    for item in items:
        case = cases.get_case(cx, item["case_id"])
        delegations.authorise(cx, now, actor, case, ACTION, item["delegation"])
        cases.editable(case, item["revision"])
        cases.target_phase(case, desk)


def scope_item_view(row):
    return {
        "position": row["position"], "case_id": row["case_id"],
        "enterprise": row["enterprise"], "title": row["title"], "phase": row["phase"],
        "revision": row["revision"], "delegation": row["delegation"],
        "current_revision": row["current_revision"],
        "current_digest": row["current_digest"], "closed_at": row["closed_at"],
    }


def consent_view(row, bindings=None):
    return {
        "enterprise": row["enterprise"], "state": row["state"],
        "controller": row["controller"], "reason": row["reason"],
        "confirmed_at": row["confirmed_at"], "changed_at": row["changed_at"],
        "bindings": bindings or [],
    }


def scope_view(cx, now, actor, scope):
    participant = {
        row["enterprise"]
        for row in cx.execute(
            """SELECT DISTINCT c.enterprise FROM joint_scope_items i
               JOIN cases c ON c.id = i.case_id WHERE i.scope = ?""",
            (scope["id"],),
        ).fetchall()
    }
    creator_side = scope["actor"] == actor.person
    window_side = (
        actor.organisation == scope["desk_organisation"]
        and actor.role in {"clerk", "controller", "auditor"}
    )
    enterprise_side = actor.role in {"controller", "auditor"} and actor.organisation in participant
    full = creator_side or window_side
    if not full and not enterprise_side:
        return None
    rows = cx.execute(
        """SELECT i.position, i.case_id, i.revision, i.delegation,
                  c.enterprise, c.title, c.phase, c.closed_at,
                  c.revision AS current_revision, c.document_digest AS current_digest
           FROM joint_scope_items i JOIN cases c ON c.id = i.case_id
           WHERE i.scope = ? ORDER BY i.position""",
        (scope["id"],),
    ).fetchall()
    items = [scope_item_view(row) for row in rows]
    consent_rows = cx.execute(
        "SELECT * FROM joint_consents WHERE scope = ? ORDER BY enterprise", (scope["id"],),
    ).fetchall()
    consents = []
    for row in consent_rows:
        bindings = [dict(binding) for binding in cx.execute(
            """SELECT case_id, case_revision AS revision, document_digest
               FROM joint_consent_items WHERE scope = ? AND enterprise = ? ORDER BY case_id""",
            (scope["id"], row["enterprise"]),
        ).fetchall()]
        if full or row["enterprise"] == actor.organisation:
            consents.append(consent_view(row, bindings))
    if not full:
        items = [item for item in items if item["enterprise"] == actor.organisation]
    return {
        "id": scope["id"], "request_id": scope["request_id"],
        "desk": scope["desk"], "desk_organisation": scope["desk_organisation"],
        "action": scope["action"], "state": scope["state"],
        "created_at": scope["created_at"], "changed_at": scope["changed_at"],
        "enterprise_count": len(participant),
        "viewer_scope": "full" if full else "enterprise",
        "items": items, "consents": consents,
    }


def scope_status(cx, now, actor, scope_id):
    scope = get_scope(cx, identifier(scope_id, "联合范围"))
    view = scope_view(cx, now, actor, scope)
    if view is None:
        missing("联合范围")
    joints = cx.execute(
        "SELECT * FROM joint_handoffs WHERE scope = ? ORDER BY issued_at, id", (scope["id"],),
    ).fetchall()
    include_blockers = view["viewer_scope"] == "full"
    view["joints"] = [joint_presentation(cx, now, row, include_blockers=include_blockers) for row in joints]
    return view


def scope_index(cx, now, actor, after, limit):
    conditions = ["j.id > ?"]
    parameters = [after]
    if actor.role == "agent":
        conditions.append("j.actor = ?")
        parameters.append(actor.person)
    elif actor.role == "clerk":
        conditions.append("j.desk_organisation = ?")
        parameters.append(actor.organisation)
    else:
        org = identity.organisation(cx, actor.organisation)
        if org["kind"] == "enterprise":
            conditions.append(
                "EXISTS (SELECT 1 FROM joint_scope_items i JOIN cases c ON c.id = i.case_id "
                "WHERE i.scope = j.id AND c.enterprise = ?)"
            )
            parameters.append(actor.organisation)
        elif org["kind"] == "service":
            conditions.append("j.desk_organisation = ?")
            parameters.append(actor.organisation)
        else:
            conditions.append("j.actor IN (SELECT id FROM people WHERE organisation = ?)")
            parameters.append(actor.organisation)
    where = " AND ".join(conditions)
    # 注意：SELECT 列表中的 viewer_consent 子查询占位符在 SQL 文本中先于 WHERE 占位符，
    # 位置参数须按 SQL 文本出现顺序绑定。
    rows = cx.execute(
        f"""SELECT j.*,
                   (SELECT COUNT(*) FROM joint_scope_items WHERE scope = j.id) AS item_count,
                   (SELECT COUNT(*) FROM joint_consents WHERE scope = j.id AND state = 'confirmed')
                       AS consented_count,
                   (SELECT state FROM joint_consents WHERE scope = j.id AND enterprise = ?)
                       AS viewer_consent
            FROM joint_scopes j WHERE {where} ORDER BY j.id LIMIT ?""",
        (actor.organisation, *parameters, limit + 1),
    ).fetchall()
    entries = [{
        "id": row["id"], "request_id": row["request_id"], "desk": row["desk"],
        "action": row["action"], "state": row["state"],
        "item_count": row["item_count"], "consented_count": row["consented_count"],
        "viewer_consent": row["viewer_consent"],
        "created_at": row["created_at"], "changed_at": row["changed_at"],
    } for row in rows[:limit]]
    return {"items": entries, "next_after": entries[-1]["id"] if len(rows) > limit else None}


def open_scope(cx, now, actor, data):
    exact_object(data, required=("request_id", "desk", "items"))
    request_id = identifier(data["request_id"], "请求编号")
    desk_id = identifier(data["desk"], "窗口")
    items = parse_items(data)
    command = command_for(desk_id, items)
    prior = cx.execute(
        "SELECT * FROM joint_scopes WHERE actor = ? AND request_id = ?",
        (actor.person, request_id),
    ).fetchone()
    if prior is not None:
        if prior["command_digest"] != command:
            conflict("request_conflict", "请求编号已用于其他联合范围")
        if prior["session_id"] != actor.session:
            conflict("session_changed", "原会话与本次会话不同，请使用新的请求编号")
        return scope_view(cx, now, actor, prior)
    session = identity.require_recent_proof(cx, actor, now)
    desk = cases.get_desk(cx, desk_id)
    validate_request(cx, now, actor, desk, items)
    scope_id = f"jsc_{secrets.token_hex(16)}"
    cx.execute(
        """INSERT INTO joint_scopes (
               id, request_id, command_digest, actor, session_id, person_epoch, desk,
               desk_organisation, action, state, created_at, changed_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
        (scope_id, request_id, command, actor.person, actor.session, session["epoch"],
         desk_id, desk["organisation"], ACTION, now, now),
    )
    for item in items:
        cx.execute(
            """INSERT INTO joint_scope_items (scope, position, case_id, revision, delegation)
               VALUES (?, ?, ?, ?, ?)""",
            (scope_id, item["position"], item["case_id"], item["revision"], item["delegation"]),
        )
    audit.append(
        cx, now, actor.person, "joint_scope_opened", scope_id,
        audience=(actor.organisation,),
        payload={"request_id": request_id, "desk": desk_id,
                 "cases": [item["case_id"] for item in items], "item_count": len(items)},
    )
    return scope_view(cx, now, actor, get_scope(cx, scope_id))


def own_items_for_enterprise(cx, scope, enterprise):
    return cx.execute(
        """SELECT i.*, c.enterprise, c.revision AS current_revision,
                  c.document_digest AS current_digest
           FROM joint_scope_items i JOIN cases c ON c.id = i.case_id
           WHERE i.scope = ? AND c.enterprise = ? ORDER BY i.position""",
        (scope["id"], enterprise),
    ).fetchall()


def consent_audience(cx, scope, enterprise):
    creator = cx.execute("SELECT organisation FROM people WHERE id = ?", (scope["actor"],)).fetchone()
    orgs = {enterprise}
    if creator is not None:
        orgs.add(creator["organisation"])
    return tuple(sorted(orgs))


def record_bindings(cx, scope_id, enterprise, rows):
    cx.execute(
        "DELETE FROM joint_consent_items WHERE scope = ? AND enterprise = ?",
        (scope_id, enterprise),
    )
    cx.executemany(
        """INSERT INTO joint_consent_items (scope, enterprise, case_id, case_revision, document_digest)
           VALUES (?, ?, ?, ?, ?)""",
        ((scope_id, enterprise, row["case_id"], row["current_revision"], row["current_digest"])
         for row in rows),
    )


def consent(cx, now, actor, scope_id, data):
    exact_object(data)
    scope = get_scope(cx, identifier(scope_id, "联合范围"))
    identity.require_recent_proof(cx, actor, now)
    if actor.role != "controller":
        denied("只有企业负责人可以确认本企业的联合范围")
    rows = own_items_for_enterprise(cx, scope, actor.organisation)
    if not rows:
        missing("联合范围")
    existing = cx.execute(
        "SELECT * FROM joint_consents WHERE scope = ? AND enterprise = ?",
        (scope["id"], actor.organisation),
    ).fetchone()
    if existing is not None and existing["state"] == "declined":
        conflict(
            "joint_consent_declined",
            "本企业已拒绝参与该联合范围；请由申请办理人调整范围后重新发起",
        )
    session = identity.session_state(cx, actor.session)
    bindings = [
        {"case_id": row["case_id"], "revision": row["current_revision"],
         "document_digest": row["current_digest"]}
        for row in rows
    ]
    digest = fingerprint(bindings)
    if existing is None:
        cx.execute(
            """INSERT INTO joint_consents (
                   scope, enterprise, controller, session_id, person_epoch, state,
                   bindings_digest, confirmed_at, changed_at
               ) VALUES (?, ?, ?, ?, ?, 'confirmed', ?, ?, ?)""",
            (scope["id"], actor.organisation, actor.person, actor.session, session["epoch"],
             digest, now, now),
        )
    else:
        # 撤回后重新确认：按案件当前材料版本重新绑定。
        cx.execute(
            """UPDATE joint_consents SET controller = ?, session_id = ?, person_epoch = ?,
                   state = 'confirmed', bindings_digest = ?, reason = NULL,
                   confirmed_at = ?, changed_at = ?
               WHERE scope = ? AND enterprise = ?""",
            (actor.person, actor.session, session["epoch"], digest, now, now,
             scope["id"], actor.organisation),
        )
    record_bindings(cx, scope["id"], actor.organisation, rows)
    cx.execute("UPDATE joint_scopes SET changed_at = ? WHERE id = ?", (now, scope["id"]))
    audit.append(
        cx, now, actor.person, "joint_consent_confirmed", scope["id"],
        audience=consent_audience(cx, scope, actor.organisation),
        payload={"enterprise": actor.organisation, "cases": [row["case_id"] for row in rows],
                 "bindings_digest": digest},
    )
    return scope_view(cx, now, actor, get_scope(cx, scope["id"]))


def decline(cx, now, actor, scope_id, data):
    exact_object(data, required=("reason",))
    reason = label(data["reason"], "拒绝原因", 240)
    scope = get_scope(cx, identifier(scope_id, "联合范围"))
    identity.require_recent_proof(cx, actor, now)
    if actor.role != "controller":
        denied("只有企业负责人可以代表企业拒绝联合范围")
    rows = own_items_for_enterprise(cx, scope, actor.organisation)
    if not rows:
        missing("联合范围")
    existing = cx.execute(
        "SELECT * FROM joint_consents WHERE scope = ? AND enterprise = ?",
        (scope["id"], actor.organisation),
    ).fetchone()
    if existing is not None and existing["state"] == "declined":
        return scope_view(cx, now, actor, scope)
    digest = fingerprint([
        {"case_id": row["case_id"], "revision": row["current_revision"]} for row in rows
    ])
    if existing is None:
        cx.execute(
            """INSERT INTO joint_consents (
                   scope, enterprise, controller, session_id, person_epoch, state,
                   bindings_digest, reason, confirmed_at, changed_at
               ) VALUES (?, ?, ?, ?, ?, 'declined', ?, ?, ?, ?)""",
            (scope["id"], actor.organisation, actor.person, actor.session,
             identity.session_state(cx, actor.session)["epoch"], digest, reason, now, now),
        )
    else:
        cx.execute(
            """UPDATE joint_consents SET state = 'declined', reason = ?, changed_at = ?
               WHERE scope = ? AND enterprise = ?""",
            (reason, now, scope["id"], actor.organisation),
        )
    cx.execute("UPDATE joint_scopes SET changed_at = ? WHERE id = ?", (now, scope["id"]))
    audit.append(
        cx, now, actor.person, "joint_consent_declined", scope["id"],
        audience=consent_audience(cx, scope, actor.organisation),
        payload={"enterprise": actor.organisation, "reason": reason,
                 "cases": [row["case_id"] for row in rows]},
    )
    return scope_view(cx, now, actor, get_scope(cx, scope["id"]))


def cancel_joint(cx, now, joint, actor, reason, *, audience=None):
    cx.execute(
        "UPDATE joint_handoffs SET state = 'canceled', changed_at = ?, cancel_reason = ? "
        "WHERE id = ? AND state = 'issued'",
        (now, reason, joint["id"]),
    )
    cx.execute(
        "UPDATE handoffs SET state = 'canceled', changed_at = ?, cancel_reason = ? "
        "WHERE joint_id = ? AND state = 'issued'",
        (now, reason, joint["id"]),
    )
    audit.append(
        cx, now, actor, "joint_canceled", joint["id"],
        audience=tuple(audience or joint_audience(cx, joint)),
        payload={"reason": reason, "scope": joint["scope"], "desk": joint["desk"]},
    )


def withdraw(cx, now, actor, scope_id, data):
    exact_object(data, required=("reason",))
    reason = label(data["reason"], "撤回原因", 240)
    scope = get_scope(cx, identifier(scope_id, "联合范围"))
    identity.require_recent_proof(cx, actor, now)
    if actor.role != "controller":
        denied("只有企业负责人可以撤回本企业的联合同意")
    rows = own_items_for_enterprise(cx, scope, actor.organisation)
    if not rows:
        missing("联合范围")
    existing = cx.execute(
        "SELECT * FROM joint_consents WHERE scope = ? AND enterprise = ?",
        (scope["id"], actor.organisation),
    ).fetchone()
    if existing is None or existing["state"] != "confirmed":
        conflict("joint_consent_not_confirmed", "本企业当前没有有效的联合同意，无须撤回")
    consumed = cx.execute(
        "SELECT 1 FROM joint_handoffs WHERE scope = ? AND state = 'consumed' LIMIT 1",
        (scope["id"],),
    ).fetchone()
    if consumed is not None:
        conflict("joint_already_received", "联合交接已在窗口确认完成，同意不可撤回")
    for joint in cx.execute(
        "SELECT * FROM joint_handoffs WHERE scope = ? AND state = 'issued' ORDER BY issued_at",
        (scope["id"],),
    ).fetchall():
        audience = tuple(
            set(consent_audience(cx, scope, actor.organisation)) | {joint["desk_organisation"]},
        )
        cancel_joint(
            cx, now, joint, actor.person, f"joint_consent_withdrawn:{actor.organisation}",
            audience=audience,
        )
    cx.execute(
        "UPDATE joint_consents SET state = 'withdrawn', reason = ?, changed_at = ? "
        "WHERE scope = ? AND enterprise = ?",
        (reason, now, scope["id"], actor.organisation),
    )
    cx.execute("UPDATE joint_scopes SET changed_at = ? WHERE id = ?", (now, scope["id"]))
    audit.append(
        cx, now, actor.person, "joint_consent_withdrawn", scope["id"],
        audience=consent_audience(cx, scope, actor.organisation),
        payload={"enterprise": actor.organisation, "reason": reason,
                 "cases": [row["case_id"] for row in rows]},
    )
    return scope_view(cx, now, actor, get_scope(cx, scope["id"]))


# ---------------------------------------------------------------------------
# 逐案有效性核对与原子兑付
# ---------------------------------------------------------------------------

def evaluate_scope(cx, now, scope, actor):
    """核对范围内每一案；汇总全部阻断明细，任一不满足即整体拒绝。"""
    items = cx.execute(
        "SELECT * FROM joint_scope_items WHERE scope = ? ORDER BY position", (scope["id"],),
    ).fetchall()
    blockers_list = []
    plan = []
    for item in items:
        item_blockers = []
        try:
            case = cases.get_case(cx, item["case_id"])
        except Problem as exc:
            blockers_list.append(blocker(
                exc.code, exc.message, case_id=item["case_id"],
                enterprise=_case_enterprise(cx, item["case_id"]),
            ))
            continue
        enterprise_id = case["enterprise"]
        desk = cases.get_desk(cx, scope["desk"])
        next_phase = None
        try:
            next_phase = cases.target_phase(case, desk)
        except Problem as exc:
            item_blockers.append(blocker(exc.code, exc.message, case_id=case["id"],
                                         enterprise=enterprise_id))
        try:
            cases.editable(case, item["revision"])
        except Problem as exc:
            item_blockers.append(blocker(exc.code, exc.message, case_id=case["id"],
                                         enterprise=enterprise_id))
        consent = cx.execute(
            "SELECT * FROM joint_consents WHERE scope = ? AND enterprise = ?",
            (scope["id"], enterprise_id),
        ).fetchone()
        if consent is None:
            item_blockers.append(blocker(
                "joint_consent_missing", "该企业尚未通过负责人会话确认联合范围",
                case_id=case["id"], enterprise=enterprise_id,
            ))
        elif consent["state"] == "declined":
            item_blockers.append(blocker(
                "joint_consent_declined", "该企业已拒绝参与联合交接",
                case_id=case["id"], enterprise=enterprise_id, reason=consent["reason"],
            ))
        elif consent["state"] == "withdrawn":
            item_blockers.append(blocker(
                "joint_consent_withdrawn", "该企业已在窗口确认前撤回联合同意",
                case_id=case["id"], enterprise=enterprise_id, reason=consent["reason"],
            ))
        else:
            binding = cx.execute(
                "SELECT * FROM joint_consent_items WHERE scope = ? AND case_id = ?",
                (scope["id"], case["id"]),
            ).fetchone()
            if (binding is None or binding["case_revision"] != case["revision"]
                    or binding["document_digest"] != case["document_digest"]):
                item_blockers.append(blocker(
                    "joint_material_changed", "企业确认绑定的材料版本已失效（案件换版）",
                    case_id=case["id"], enterprise=enterprise_id,
                    bound_revision=binding["case_revision"] if binding else None,
                    current_revision=case["revision"],
                ))
        if not identity.organisation(cx, enterprise_id)["active"]:
            item_blockers.append(blocker(
                "enterprise_unavailable", "涉案企业已暂停服务",
                case_id=case["id"], enterprise=enterprise_id,
            ))
        try:
            grant = delegations.authorise(
                cx, now, actor, case, ACTION, item["delegation"],
            )
        except Problem as exc:
            item_blockers.append(blocker(
                "joint_authority_unavailable",
                f"办理人对该案的审务转交权限不成立：{exc.message}",
                case_id=case["id"], enterprise=enterprise_id,
                delegation=item["delegation"],
            ))
            grant = None
        blockers_list.extend(item_blockers)
        if not item_blockers:
            plan.append({"item": item, "case": case, "desk": desk,
                         "next_phase": next_phase, "grant": grant})
    if blockers_list:
        blocked(blockers_list)
    return plan


def _case_enterprise(cx, case_id):
    row = cx.execute("SELECT enterprise FROM cases WHERE id = ?", (case_id,)).fetchone()
    return row["enterprise"] if row else None


def issuer_actor(cx, joint):
    source = identity.session_state(cx, joint["session_id"])
    actor = Actor(source["person"], source["organisation"], source["role"], source["id"])
    return actor, source


def joint_presentation(cx, now, joint, *, include_blockers=True):
    state = joint["state"]
    reason = joint["cancel_reason"]
    blockers_list = None
    if state == "issued":
        state, reason, blockers_list = effective_state(cx, now, joint)
    result = joint_public(joint)
    result["state"] = state
    result["reason"] = reason
    if include_blockers and blockers_list:
        result["blockers"] = blockers_list
    return result


def effective_state(cx, now, joint):
    if not joint["issued_at"] <= now < joint["expires_at"]:
        return "expired", "joint_expired", None
    source = identity.session_state(cx, joint["session_id"])
    if not identity.session_valid(source, now) or source["epoch"] != joint["person_epoch"]:
        return "invalid", "issuer_identity_changed", None
    scope = get_scope(cx, joint["scope"])
    actor = Actor(source["person"], source["organisation"], source["role"], source["id"])
    try:
        evaluate_scope(cx, now, scope, actor)
    except Problem as exc:
        if exc.code == "joint_scope_blocked":
            return "blocked", exc.code, exc.details["blockers"]
        return "invalid", exc.code, None
    return "issued", None, None


def replay_issue(cx, now, actor, prior, command, key):
    if prior["command_digest"] != command:
        conflict("request_conflict", "请求编号已用于其他联合签发")
    if prior["session_id"] != actor.session:
        conflict("session_changed", "原会话与本次会话不同，请使用新的请求编号")
    view = joint_status_view(cx, now, actor, prior)
    if view["joint"]["state"] == "issued":
        token = joint_token_for(key, prior["id"])
        if not hmac.compare_digest(identity.secret_digest(token), prior["secret_digest"]):
            conflict("joint_key_changed", "签发配置不匹配，请联系登记人员")
        view["joint_token"] = token
    return view


def issue(cx, now, actor, data, key):
    exact_object(data, required=("request_id", "scope_id"))
    request_id = identifier(data["request_id"], "请求编号")
    scope_id = identifier(data["scope_id"], "联合范围")
    command = fingerprint({"scope_id": scope_id})
    prior = cx.execute(
        "SELECT * FROM joint_handoffs WHERE actor = ? AND request_id = ?",
        (actor.person, request_id),
    ).fetchone()
    if prior is not None:
        return replay_issue(cx, now, actor, prior, command, key)
    session = identity.require_recent_proof(cx, actor, now)
    scope = get_scope(cx, scope_id)
    if scope["actor"] != actor.person:
        missing("联合范围")
    plan = evaluate_scope(cx, now, scope, actor)
    bounds = [now + JOINT_TTL, session["expires_at"]]
    for prep in plan:
        if prep["grant"] is not None:
            bounds.append(prep["grant"]["expires_at"])
    expires_at = min(bounds)
    if expires_at <= now:
        conflict("joint_expired", "联合交接凭证的有效期限不足")
    joint_id = f"jnt_{secrets.token_hex(16)}"
    token = joint_token_for(key, joint_id)
    cx.execute(
        """INSERT INTO joint_handoffs (
               id, scope, request_id, command_digest, actor, session_id, person_epoch,
               desk, desk_organisation, action, secret_digest, state,
               issued_at, expires_at, changed_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?, ?)""",
        (joint_id, scope["id"], request_id, command, actor.person, actor.session,
         session["epoch"], scope["desk"], scope["desk_organisation"], ACTION,
         identity.secret_digest(token), now, expires_at, now),
    )
    for position, prep in enumerate(plan):
        item = prep["item"]
        case = prep["case"]
        leg_id = f"hnd_{secrets.token_hex(16)}"
        leg_secret = secrets.token_urlsafe(32)
        leg_command = fingerprint({
            "joint": joint_id, "case_id": case["id"], "revision": item["revision"],
            "desk": scope["desk"], "delegation": item["delegation"],
        })
        cx.execute(
            """INSERT INTO handoffs (
                   id, request_id, command_digest, actor, session_id, person_epoch, case_id,
                   case_revision, desk, desk_organisation, action, delegation, joint_id,
                   document_digest, secret_digest, state, issued_at, expires_at, changed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?, ?)""",
            (leg_id, f"{request_id}-j{position + 1}", leg_command, actor.person,
             actor.session, session["epoch"], case["id"], item["revision"], scope["desk"],
             scope["desk_organisation"], ACTION, item["delegation"], joint_id,
             case["document_digest"], identity.secret_digest(leg_secret), now, expires_at, now),
        )
        audit.append(
            cx, now, actor.person, "handoff_issued", leg_id, case=case["id"],
            audience=(case["enterprise"], actor.organisation),
            payload={"joint": joint_id, "desk": scope["desk"], "revision": item["revision"],
                     "expires_at": expires_at, "delegation": item["delegation"]},
        )
    cx.execute("UPDATE joint_scopes SET state = 'issued', changed_at = ? WHERE id = ?",
               (now, scope["id"]))
    joint = get_joint(cx, joint_id)
    audit.append(
        cx, now, actor.person, "joint_issued", joint_id,
        audience=joint_audience(cx, joint),
        payload={"scope": scope["id"], "request_id": request_id, "desk": scope["desk"],
                 "case_count": len(plan), "expires_at": expires_at},
    )
    view = joint_status_view(cx, now, actor, joint)
    view["joint_token"] = token
    return view


# ---------------------------------------------------------------------------
# 窗口接收与重试
# ---------------------------------------------------------------------------

def confirmation_result(cx, conf):
    joint = get_joint(cx, conf["joint"])
    sequences = json.loads(conf["receipt_sequences"])
    receipt_items = [
        receipts.display(cx.execute(
            "SELECT * FROM receipts WHERE sequence = ?", (sequence,),
        ).fetchone())
        for sequence in sequences
    ]
    return {
        "joint": joint_public(joint),
        "confirmation": conf["id"],
        "confirmation_id": conf["confirmation_id"],
        "desk": conf["desk"],
        "clerk": conf["clerk"],
        "clerk_organisation": conf["clerk_organisation"],
        "received_at": conf["received_at"],
        "evidence_digest": conf["evidence_digest"],
        "receipts": receipt_items,
    }


def confirmation_view(cx, now, actor, desk_id, confirmation_id):
    desk = cases.get_desk(cx, identifier(desk_id, "窗口"))
    if actor.organisation != desk["organisation"] or actor.role not in {"clerk", "controller", "auditor"}:
        missing("联合确认")
    conf = cx.execute(
        "SELECT * FROM joint_confirmations WHERE desk = ? AND confirmation_id = ?",
        (desk["id"], identifier(confirmation_id, "确认编号")),
    ).fetchone()
    if conf is None:
        missing("联合确认")
    result = confirmation_result(cx, conf)
    result["scope"] = scope_view(cx, now, actor, get_scope(cx, get_joint(cx, conf["joint"])["scope"]))
    return result


def redeem(cx, now, clerk, desk_id, data):
    exact_object(data, required=("confirmation_id", "joint_token"))
    desk_id = identifier(desk_id, "窗口")
    desk = cases.get_desk(cx, desk_id)
    if clerk.role != "clerk" or clerk.organisation != desk["organisation"]:
        denied("当前人员无权在该窗口确认联合交接")
    confirmation = identifier(data["confirmation_id"], "确认编号")
    token = data["joint_token"]
    if not opaque(token):
        missing("可受理的联合交接凭证")
    hashed = identity.secret_digest(token)
    command_digest = hashlib.sha256(
        f"joint-confirm/v1/{hashed}".encode("ascii"),
    ).hexdigest()
    prior = cx.execute(
        "SELECT * FROM joint_confirmations WHERE desk = ? AND confirmation_id = ?",
        (desk_id, confirmation),
    ).fetchone()
    if prior is not None:
        if prior["confirmation_digest"] != command_digest or prior["clerk"] != clerk.person:
            conflict("confirmation_conflict", "确认编号已用于其他联合确认")
        return confirmation_result(cx, prior)
    identity.require_recent_proof(cx, clerk, now)
    joint = cx.execute(
        "SELECT * FROM joint_handoffs WHERE secret_digest = ? AND desk = ?",
        (hashed, desk_id),
    ).fetchone()
    if joint is None:
        missing("可受理的联合交接凭证")
    if joint["state"] != "issued":
        if (joint["cancel_reason"] or "").startswith("joint_consent_withdrawn"):
            conflict("joint_consent_withdrawn", "有企业已撤回联合同意，整次联合交接已终止")
        conflict("joint_unavailable", "联合交接凭证已终止")
    if not joint["issued_at"] <= now < joint["expires_at"]:
        conflict("joint_expired", "联合交接凭证已过期")
    source = identity.session_state(cx, joint["session_id"])
    if not identity.session_valid(source, now) or source["epoch"] != joint["person_epoch"]:
        conflict("issuer_identity_changed", "签发时的办理身份已失效")
    scope = get_scope(cx, joint["scope"])
    issuer = Actor(source["person"], source["organisation"], source["role"], source["id"])
    # 任一案件不满足条件都会抛出聚合错误，本事务随后整体回滚。
    plan = evaluate_scope(cx, now, scope, issuer)

    conf_id = f"jcf_{secrets.token_hex(16)}"
    sequences = []
    recorded = []
    for position, prep in enumerate(plan):
        case = prep["case"]
        next_phase = prep["next_phase"]
        revision = cases.advance(cx, now, case, next_phase)
        leg_row = cx.execute(
            """SELECT h.* FROM handoffs h
               JOIN joint_scope_items i ON i.scope = ? AND i.case_id = h.case_id
               WHERE h.joint_id = ? AND i.position = ? LIMIT 1""",
            (scope["id"], joint["id"], prep["item"]["position"]),
        ).fetchone()
        if leg_row is None:
            conflict("joint_unavailable", "联合凭证缺少案件分凭证")
        changed = cx.execute(
            "UPDATE handoffs SET state = 'consumed', changed_at = ? WHERE id = ? AND state = 'issued'",
            (now, leg_row["id"]),
        )
        if changed.rowcount != 1:
            conflict("joint_unavailable", "联合凭证的案件分凭证已终止")
        leg_confirmation = f"{confirmation}{LEG_CONFIRMATION_MARKER}{position + 1}"
        leg_command = hashlib.sha256(
            f"joint-confirm-leg/v1/{hashed}/{confirmation}/{case['id']}".encode("ascii"),
        ).hexdigest()
        receipt = receipts.record(
            cx, now, clerk, source, leg_row, case, revision, next_phase,
            leg_confirmation, leg_command,
        )
        sequences.append(receipt["sequence"])
        recorded.append((prep, receipt, leg_row))

    evidence = fingerprint({
        "joint_id": joint["id"], "confirmation_id": confirmation,
        "clerk": clerk.person,
        "receipts": [
            {"sequence": receipt["sequence"], "case_id": receipt["case_id"],
             "accepted_revision": receipt["accepted_revision"],
             "resulting_revision": receipt["resulting_revision"],
             "document_digest": receipt["document_digest"]}
            for _, receipt, _ in recorded
        ],
    })
    cx.execute(
        """INSERT INTO joint_confirmations (
               id, joint, desk, confirmation_id, confirmation_digest, clerk,
               clerk_organisation, receipt_sequences, evidence_digest, received_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (conf_id, joint["id"], desk_id, confirmation, command_digest, clerk.person,
         clerk.organisation, stable_json(sequences), evidence, now),
    )
    cx.execute(
        "UPDATE joint_handoffs SET state = 'consumed', confirmation_id = ?, changed_at = ? "
        "WHERE id = ? AND state = 'issued'",
        (confirmation, now, joint["id"]),
    )
    cx.execute("UPDATE joint_scopes SET state = 'consumed', changed_at = ? WHERE id = ?",
               (now, scope["id"]))
    for prep, receipt, leg_row in recorded:
        case = prep["case"]
        audit.append(
            cx, now, clerk.person, "handoff_received", leg_row["id"],
            case=case["id"],
            audience=(case["enterprise"], source["organisation"], clerk.organisation),
            payload={"sequence": receipt["sequence"], "desk": desk_id, "joint": joint["id"],
                     "prior_phase": case["phase"], "resulting_phase": prep["next_phase"],
                     "revision": receipt["resulting_revision"]},
        )
    audit.append(
        cx, now, clerk.person, "joint_received", joint["id"],
        audience=joint_audience(cx, joint),
        payload={"confirmation_id": confirmation, "desk": desk_id,
                 "receipt_count": len(recorded), "joint": joint["id"]},
    )
    conf = cx.execute("SELECT * FROM joint_confirmations WHERE id = ?", (conf_id,)).fetchone()
    return confirmation_result(cx, conf)


def joint_status_view(cx, now, actor, joint):
    scope = get_scope(cx, joint["scope"])
    is_creator = joint["actor"] == actor.person
    is_window = (
        actor.organisation == joint["desk_organisation"]
        and actor.role in {"clerk", "controller", "auditor"}
    )
    participant = {
        row["enterprise"]
        for row in cx.execute(
            """SELECT DISTINCT c.enterprise FROM joint_scope_items i
               JOIN cases c ON c.id = i.case_id WHERE i.scope = ?""",
            (scope["id"],),
        ).fetchall()
    }
    is_enterprise = actor.role in {"controller", "auditor"} and actor.organisation in participant
    if not (is_creator or is_window or is_enterprise):
        missing("联合交接凭证")
    full = is_creator or is_window
    presentation = joint_presentation(cx, now, joint, include_blockers=full)
    if not full and isinstance(presentation.get("reason"), str):
        # 撤回原因可能携带其他涉案企业编号；企业视图只保留与本企业相关的细节。
        reason = presentation["reason"]
        if reason.startswith("joint_consent_withdrawn:"):
            withdrawn_org = reason.split(":", 1)[1]
            if withdrawn_org != actor.organisation:
                presentation["reason"] = "joint_consent_withdrawn"
    scope_view_value = scope_view(cx, now, actor, scope)
    receipt_items = []
    confirmation_summary = None
    conf = cx.execute("SELECT * FROM joint_confirmations WHERE joint = ?", (joint["id"],)).fetchone()
    if conf is not None:
        result = confirmation_result(cx, conf)
        receipt_items = result["receipts"]
        if not full:
            receipt_items = [item for item in receipt_items if item["enterprise"] == actor.organisation]
        confirmation_summary = {
            "id": conf["id"], "confirmation_id": conf["confirmation_id"],
            "clerk": conf["clerk"], "received_at": conf["received_at"],
            "evidence_digest": conf["evidence_digest"],
        }
    return {
        "joint": presentation,
        "scope": scope_view_value,
        "confirmation": confirmation_summary,
        "receipts": receipt_items,
    }


def joint_status(cx, now, actor, joint_id):
    joint = get_joint(cx, identifier(joint_id, "联合交接凭证"))
    return joint_status_view(cx, now, actor, joint)


# ---------------------------------------------------------------------------
# 登记维护：机构或窗口暂停时取消在途联合凭证
# ---------------------------------------------------------------------------

def cancel_for_closure(cx, now, *, org=None, desk=None):
    if (org is None) == (desk is None):
        raise ValueError("必须指定一个暂停范围")
    if org is not None:
        reason = "organisation_closed"
        rows = cx.execute(
            """SELECT DISTINCT j.* FROM joint_handoffs j
               WHERE j.state = 'issued' AND j.expires_at > ? AND (
                   j.desk_organisation = ?
                   OR j.actor IN (SELECT id FROM people WHERE organisation = ?)
                   OR EXISTS (
                       SELECT 1 FROM joint_scope_items i JOIN cases c ON c.id = i.case_id
                       WHERE i.scope = j.scope AND c.enterprise = ?
                   )
               ) ORDER BY j.id""",
            (now, org, org, org),
        ).fetchall()
    else:
        reason = "desk_closed"
        rows = cx.execute(
            "SELECT * FROM joint_handoffs WHERE state = 'issued' AND expires_at > ? AND desk = ? "
            "ORDER BY id",
            (now, desk),
        ).fetchall()
    for joint in rows:
        cancel_joint(cx, now, joint, "registry", reason)
    return len(rows)
