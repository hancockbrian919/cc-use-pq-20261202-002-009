# 快维案件身份交接台

企业负责人登记案件和材料摘要，可以直接办理，也可以向指定代理员发出限时授权。代理员核验自己的口令并接受授权后，才能按选定的服务范围签发交接凭证。窗口经办人重新核验口令后在凭证指定窗口确认。案件状态、凭证的兑付结果、冻结回执与审计事件在同一事务内写入。材料正文由提交方线下保管，服务只接收 SHA-256 摘要。

系统内的预审、调解、审务转交是合成场景采用的办理顺序。服务运行在本机回环地址，信任本机登记员及数据库所在主机的文件权限。Python 3.11 以上及其 SQLite 3.35 以上可运行，无须安装第三方包。

## 启动与维护

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q patent_gate tests
python3 -m patent_gate demo
python3 -m patent_gate init
python3 -m patent_gate create-key
python3 -m patent_gate serve
```

演示会生成一组临时的企业、代理机构和受理窗口，完成三个阶段的交接并输出案件、回执及审计校验结果；其中还包含两家合成企业的两件外观案件经联合范围确认、分别授权、联合签发与一次窗口确认的完整联办流程（输出 `joint` 段，含联办回执序号与重试一致性）。本机服务默认监听 `127.0.0.1:8053`。通过主命令的 `--db` 和 `--key` 为不同实例指定独立路径。签发密钥须与数据库分开保管，回执包核对和签发请求重试均使用生成时的同一密钥。

登记员可用 `import-roster` 导入权限为 `0600` 的本地 JSON 文件。文件含 `version`（值为 1）、`organisations`、`people`、`desks`，三个集合均为数组。机构项使用 `id`、`label` 和 `kind`。人员项使用 `id`、`label`、`organisation`、`role` 和初始 `password`，文件导入后交由登记员按本机凭据流程处理。窗口项使用 `id`、`label`、`organisation`、`region` 和 `action`。一份名册任何一项失败会整体回滚。

| 机构种类 | 可登记的岗位 |
| --- | --- |
| 企业 `enterprise` | 负责人 `controller`、审计员 `auditor` |
| 代理机构 `agency` | 负责人、代理员 `agent`、审计员 |
| 服务机构 `service` | 负责人、窗口经办人 `clerk`、审计员 |

同一服务机构的有效经办人可在本机构有效窗口确认。窗口按地区与办理种类登记。种类为预审 `precheck`、调解 `mediation` 和审务转交 `court_referral`。标识为 3 至 64 位小写字符，首位为英文字母，其余允许英文字母、数字、下划线和连字符。接口时间使用 UTC Unix 秒。期限采用左闭右开区间。

登记员可通过 `activation` 暂停或启用机构、人员、窗口。暂停机构或窗口会永久取消相关的在途凭证，重新启用后需重新签发。停用人员和重置口令会使旧会话和绑定它的凭证失效。用 `session-history` 查看身份历史，用 `cleanup` 移除过期的认证失败计数，用 `inspect` 离线检查审计链。审计链可识别断链和单条内容变动，其信任边界为本机登记主机和安全保存的历史副本。

## 办理规则

- 会话有效期为一小时。授权确认、关键凭证操作和回执导出要求本会话在最近三分钟内核验口令。连续核验失败会暂时冻结同一身份的核验，窗口确认及签发操作使用已认证的各自会话。
- 授权针对一个案件、一个实名代理员及明确的办理种类，最长三十天。企业负责人撤权后，代理员失去对当前案件的查询和办理权，仍能查看此前本人办理的冻结回执。
- 新签发的单次凭证有效期上限十分钟，还受签发会话与代理授权期限约束。凭证绑定签发人和会话、材料版本、窗口及办理种类。开始下一阶段、材料更新或主动结案都会使旧版本凭证无法兑付。
- 同一人可以在原会话内按原请求编号重试签发。请求内容必须相同。若已用、过期或失效，重试只返回状态。窗口在相同经办身份、窗口、确认编号和凭证下重试，会取得同一冻结回执。
- 回执记录当时的提交主体、经办主体、受理材料与阶段前后版本。企业和窗口机构的负责人或审计员按各自机构边界查看，代理员和窗口经办人只能查看本人形成的回执。机构的审计可见范围也按事发时的业务参与机构固定。
- 同一争议的若干外观案件可在审务转交 `court_referral` 窗口一次联合办理。联合范围由申请方列出案件与各自材料版本；范围内每一家企业都须由本机构已核验口令（最近三分钟内复核）的负责人会话逐案确认，确认绑定各案当时的版本与摘要。申请办理人必须对范围内**每一案**都具备审务转交权限：范围全属同一企业时该企业负责人可直接办理；涉及多家企业时，承办代理员须分别持有每家企业就对应案件授予且覆盖 `court_referral` 的有效授权，一案的身份或授权不能用于其余案件。
- 企业可以拒绝参与联合范围，也可以在窗口联合确认前撤回本企业的同意；撤回会终止在途的联合凭证及其全部分凭证，但不影响相应案件走原有单案接口独立办理。联合凭证签发后，任一案换版、已被其他申请办完、授权被撤或任一企业撤回同意，窗口联合确认都会在同一事务内整体失败，并返回含逐案阻断明细（`error.details.blockers`）的 `joint_scope_blocked`，不产生任何部分推进。
- 窗口接收联合凭证时以一个联办确认号完成整组确认：全部案件同时进入 `referred`，并各自写入既有回执（仍可用 `GET /v1/receipts` 与 `GET /v1/receipts/{序号}` 按原有权限单独查询）。同一窗口、同一经办身份、同一联办确认号与同一联合凭证的重试返回同一批冻结回执；即使此后企业暂停、授权撤销或人员关系变化，已完成的联合结果与整体证据不变。与联合待确认范围重叠的另一笔合法申请（单案或另一组联合）在同一写事务内串行核对，只有能够完整受理的一笔形成结果，落败方整体回滚。
- 联合结果按机构边界隔离：窗口机构可按确认号查到这一次确认的全部证据；各涉案企业只能看到本企业案件的条目、同意状态与回执，申请方（发起人）与窗口可见完整范围；无关机构对联合范围与确认返回 404。

## HTTP 接口

请求和响应使用 UTF-8 JSON。会话凭据通过 `Authorization` 请求头的 Bearer 方式提供。身份成功结果位于 `data`，拒绝位于 `error` 并包含稳定错误代码与说明。需要正文的操作统一使用 POST 和 `application/json`。

| 方法与路径 | 业务参数 |
| --- | --- |
| POST `/v1/session` | `person`、`password` |
| GET `/v1/session`，GET `/v1/sessions` | 当前会话、本人活动会话 |
| POST `/v1/session/recheck`，`/v1/session/signout` | 口令复核使用 `password`，离开使用空对象 |
| POST `/v1/sessions/retire`，`/v1/session/password` | 本人会话 `id`，或 `current_password` 与 `new_password` |
| GET `/v1/desks` | 地区 `region` |
| POST `/v1/cases` | `id`、`title`、`region`、`document_digest` |
| GET `/v1/cases/{案件}` | 查看有权访问的案件 |
| POST `/v1/cases/{案件}/material`，`/v1/cases/{案件}/close` | 当前 `revision`，更新材料另传 `document_digest` |
| GET `/v1/work/enterprise`，`/v1/work/agency`，`/v1/work/desks` | 分页 `after`、`limit`，案件清单可筛 `phase` |
| POST `/v1/cases/{案件}/delegations` | `id`、`agent`、`scopes`、`expires_at` |
| GET `/v1/cases/{案件}/delegations`，`/v1/delegations/inbox` | 查看案件授权或待确认邀请，待确认支持 `after`、`limit` |
| POST `/v1/delegations/{授权}/accept`，`/v1/delegations/{授权}/revoke` | 确认用空对象，撤销需传 `reason` |
| POST `/v1/handoffs` | `request_id`、`case_id`、`desk`、`revision`，受托人另传 `delegation` |
| GET `/v1/handoffs/{凭证}`，POST `/v1/handoffs/{凭证}/cancel` | 查询或主动取消，取消使用空对象 |
| POST `/v1/desks/{窗口}/receive` | `confirmation_id`、`handoff_token` |
| POST `/v1/joint/scopes` | `request_id`、`desk`、`items:[{case_id, revision, delegation?}]`（2 至 20 件，仅审务转交窗口） |
| GET `/v1/joint/scopes` | 分页 `after`（范围编号游标）、`limit`；按身份返回本人发起、本企业涉案或本窗口机构相关的范围 |
| GET `/v1/joint/scopes/{范围}` | 范围、逐案条目与各企业同意状态（按查看者机构边界过滤） |
| POST `/v1/joint/scopes/{范围}/consent` | 空对象；企业负责人核验口令后确认本企业全部涉案案件并绑定当时版本 |
| POST `/v1/joint/scopes/{范围}/decline` | `reason`；企业拒绝参与 |
| POST `/v1/joint/scopes/{范围}/withdraw` | `reason`；窗口确认前撤回本企业同意并终止在途联合凭证 |
| POST `/v1/joint/handoffs` | `request_id`、`scope_id`；逐案权限与版本全部通过后签发联合凭证，返回 `joint_token` |
| GET `/v1/joint/handoffs/{联合凭证}` | 联合状态、阻断明细、范围视图与按机构边界过滤的回执 |
| POST `/v1/desks/{窗口}/joint-receive` | `confirmation_id`、`joint_token`；整组原子兑付，返回 `receipts` 数组；同确认号重试返回原结果 |
| GET `/v1/desks/{窗口}/joint-confirmations/{确认编号}` | 窗口按联办确认号查询本次确认的整体证据（全部回执） |
| GET `/v1/receipts`，GET `/v1/receipts/{回执编号}` | 可见回执支持 `after`、`limit`、`case` 和 `action` |
| POST `/v1/receipts/export` | `start`、`end`，可选 `case`、`action` |
| GET `/v1/audit` | 机构审计事件的 `after`、`limit` |

分页返回 `items` 和 `next_after`。导出的回执包使用左闭右开的时间范围，最长 31 天，每份最多 250 条。范围过大会返回明确拒绝，以便缩短时间或按案件导出。在本机用原签发密钥运行 `verify-bundle` 验证回执包签名。

## 窗口终端

运行 `python3 -m patent_gate.desk_client --help` 查看可用命令。客户端可登录、重新核验口令、登记案件、签发和接收凭证，以及查询身份和回执。为每个操作者选择独立的会话文件。口令由终端交互输入。签发结果中的凭证写入独占文件，标准输出只显示凭证状态。若会话或凭证文件已存在，客户端会保留该文件并要求选择新的路径。

联合办理同样走终端客户端：企业负责人可用 `joint-open`（载荷文件含范围与逐案版本/授权）发起范围、`joint-consent`/`joint-decline`/`joint-withdraw` 表达确认或退出；申请办理人用 `joint-issue` 把联合凭证写入独占文件；窗口经办人用 `joint-receive <窗口> <联办确认号> <联合凭证文件>` 一次确认整组案件，并用 `joint-confirmation <窗口> <确认号>` 查阅整体证据、`joint-status <联合凭证>` 查阅状态与可见回执、`joint-scopes` 分页查阅相关范围。

## 备份和恢复

`backup` 可将活动数据库备份至新的本机文件，`verify-backup` 核对数据库结构、引用、审计链和文件摘要。恢复从归档文件生成新的数据库文件，保留案件与冻结回执，同时作废归档中所有旧会话、待确认或已生效的代理授权及在途凭证。人员身份须经登记员重新核对、重置口令及启用，企业须重新授予所需代理权。原快照仍可独立核验。
