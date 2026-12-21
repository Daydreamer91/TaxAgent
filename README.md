# 慧税通 · 多 Agent 税务申报 Demo

按《项目介绍（新）》中的「慧税通」多 Agent 平台需求搭建的可运行 Demo：FastAPI + JWT 多租户入口 → LangGraph 28 节点状态图（Orchestrator + Calculate / Filing / Audit / TaxQA 四张子图）→ 人工审批挂起（`interrupt()`）与跨请求恢复 → 幂等提交。两个单 Agent 项目（慧记账 / 慧对账）按需求未实现。

> **重要**：演示用合成数据。企业、纳税人识别号、金额、行业基准均为虚构，算税为简化口径，不会向任何真实税务机关提交数据，也不构成税务意见。

---

## 1. 怎么跑

环境：Windows + Python 3.12（项目目录内已带 `.venv`，依赖见 `requirements.txt`）。

```bat
:: 方式 A：双击
start.bat

:: 方式 B：命令行
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

浏览器打开 <http://127.0.0.1:8000>。

如果要在别的机器上重建环境：

```bat
D:\Annaconda\python.exe -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> 路径说明：项目实际在 `D:\TaxAgent`，而不是工作空间 `D:\1devlop\TaxAgent`。原因是当前账号对 `D:\1devlop\TaxAgent` 只有 `ReadAndExecute` 权限（owner 为 Administrators，`icacls /grant` 也被拒绝），写不进去。要挪过去，把这个目录整体拷进工作空间即可，代码内全部用相对 `ROOT_DIR` 的路径，不写死盘符。

---

## 2. 角色权限与演示账号

### 角色权限（`app/rbac.py`，后端强校验）

| 角色 | 标识 | 算税 / 生成申报表 | 上传 / 查看 / 清除发票 | 查看任务与通知 | 审批（同意 / 驳回） |
|---|---|:---:|:---:|:---:|:---:|
| 主管 | `supervisor` | ✅ | ✅ | ✅ | ✅ |
| 会计 | `tax_accountant` | ✅ | ✅ | ✅ | ❌ 403 |

- 审批接口 `POST /api/threads/{id}/approve` 挂 `require_permission("approval:decide")`：会计调用直接 **403**（`需要「审批申报（同意 / 驳回）」权限，当前角色为「会计」`），线程保持 `waiting_approval` 不动。
- 登录响应与 `/api/me` 返回 `role / role_label / permissions`，前端据此渲染：会计算法看不到审批按钮，审批卡只显示「等待主管审批」；主管看到「同意申报 / 驳回」按钮。
- 审批记录落盘 `approver / approver_username / approver_role`，对话与 SSE 事件均带「审批人 + 角色」。
- 未知角色一律按「会计」处理（最小权限），不会误放审批权。

### 演示账号（密码统一 `demo123`）

| 账号 | 角色 | 租户 | 可见企业 | 用途 |
|---|---|---|---|---|
| `acme` | 会计 | 上海慧税代账一部（演示） | 申税示例科技、沪盈低税负商贸 | 发起算税/申报、上传发票（不能审批） |
| `acme_sup` | **主管** | 上海慧税代账一部（演示） | 同上 | 复核并审批 acme 发起的任务 |
| `beta` | 会计 | 杭州慧税代账二部（演示） | 杭城小铺商贸 | 缓存降级、跨租户隔离 |
| `beta_sup` | **主管** | 杭州慧税代账二部（演示） | 杭城小铺商贸 | 审批 beta 租户任务 |

登录页有账号快捷按钮（主管两个按钮由前端动态补上）。前端右上角会显示 `租户 · 账号 · 角色`。

### 推荐演示脚本（2026Q3 合成数据）

1. **正常链路（会计发起 → 主管审批 → 提交）**
   `acme` 登录，输入：`帮我算一下申税示例科技这季度的增值税和企业所得税，没问题就直接生成申报表。`
   预期：任务停在「待审批」，页面只显示「等待主管审批 · 当前角色：会计 · 无审批权限」（审批接口也会 403）。
   退出换 `acme_sup` 登录，打开该待审批任务 → 点「同意申报」→ 状态 completed，拿到受理回执 `SB-2026Q3-…`，审批记录里审批角色为 supervisor。再次对同企业同数据审批会复用同一回执（幂等重放），不会重复报税。
2. **风控回退重算（条件边 loopback）**
   `acme`：`帮我算一下沪盈这季度的增值税和企业所得税，没问题就直接生成申报表。`
   预期：首轮增值税税负率 0.20% 低于预警 0.70%，触发 `VAT_BURDEN_LOW / INPUT_TRANSFER_OUT_MISSING / HISTORY_BURDEN_DROP` → 自动回退 Calculate，对业务招待类进项 12,000 元作转出并重算（`calc_round=2`）→ 风险解除后转人工。由 `acme_sup` 审批。
3. **驳回（不调用提交接口）**
   同上提示词发起沪盈任务，`acme_sup` 在审批卡点「驳回」并填原因。
   预期：状态 `rejected`，`submit_filing` 节点没有执行记录，也没有回执。
4. **上传发票 → 按发票算税申报**
   见下一节「发票上传」。
5. **政策问答（混合检索 + 可溯源引用）**
   - `业务招待费的进项税额可以抵扣吗？` → 引用 `POL-003`
   - `六税两费减半政策执行到什么时候` → 引用 `POL-002`（含 2027-12-31 期限）
   - `今天天气怎么样` → 返回「知识库中未检索到…」，不编造
6. **仅测算，不出表（否定意图）**
   `只算增值税，不用生成申报表，帮我算一下申税示例科技这季度的税`
   预期：intent=`calculate`，类型 `calculation`，不进入 Filing 子图、不挂起。
7. **上游降级 + 跨租户隔离**
   用 `beta` 登录：
   - `帮我算一下杭城小铺这季度的增值税和企业所得税，没问题就直接生成申报表。` → ERP/发票主源、备用源均失败，走「缓存快照」降级（`data_degrade_level=2`），仍挂起等待 `beta_sup` 审批。
   - `帮我算一下申税示例科技这季度的增值税和企业所得税…` → 只提示澄清，候选企业仅限本租户；`/api/threads/{acme的thread}` 返回 404。

---

## 3. 发票上传与按发票算税

### 3.1 接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/api/invoices/upload` | 会计 / 主管 | `multipart/form-data`：`file`（.json / .csv，必填）、`enterprise_id`（必填）、`period`（可选，默认企业税款所属期）。返回 201 + 批次结果 + 该企业最新汇总 |
| POST | `/api/invoices/calculate` | 会计 / 主管 | **不绑定企业**：`file`（必填）+ 可选 `period` / `self_tax_id` / `self_name` / `default_direction` / `small_low_profit`。只按本次上传发票返回测算结果，不写入任何企业数据 |
| GET | `/api/invoices?enterprise_id=…&period=…` | 会计 / 主管 | 查看已上传发票明细、汇总、上传批次 |
| DELETE | `/api/invoices?enterprise_id=…&period=…` | 会计 / 主管 | 清除该企业该期间的上传发票，算税恢复走上游发票系统 |

```bash
# 1) 登录拿 token
curl -s -X POST http://127.0.0.1:8000/api/auth/login -H "Content-Type: application/json" \
  -d '{"username":"acme","password":"demo123"}'

# 2) 上传发票（会计即可）
curl -s -X POST http://127.0.0.1:8000/api/invoices/upload \
  -H "Authorization: Bearer <TOKEN>" \
  -F "enterprise_id=ent_acme_001" -F "period=2026Q3" \
  -F "file=@data/samples/invoices_申税示例_2026Q3.json"

# 3) 发起算税/申报（带企业名称，例如：“根据我上传的发票内容，计算申税示例科技这季度的税并生成申报表”）
# 4) 主管登录后审批：POST /api/threads/{thread_id}/approve  {"decision":"approve","comment":"…"}

# 5) 清除上传发票
curl -s -X DELETE "http://127.0.0.1:8000/api/invoices?enterprise_id=ent_acme_001&period=2026Q3" \
  -H "Authorization: Bearer <TOKEN>"

# 6) 独立测算（不绑定任何预设企业）：只需登录后上传任意发票文件
curl -s -X POST http://127.0.0.1:8000/api/invoices/calculate \
  -H "Authorization: Bearer <TOKEN>" \
  -F "file=@data/samples/invoices_申税示例_2026Q3.json"
```

前端右下角有「＋ 上传发票 / 独立测算」悬浮按钮，弹窗顶部两个页签：
- **按企业上传（进入算税 / 申报）**：选企业/期间 → 选文件 → 上传并校验 → 查看汇总与明细 → 可一键清除。
- **独立测算（不选企业，只算发票税额）**：不选企业，直接选文件 → 开始独立测算 → 看税额结果与发票明细。

### 3.2 独立测算：不用预设企业，只算上传发票的税额

之前的上传接口必须选一家租户内企业（申税示例 / 沪盈 / 杭城小铺），用于把上传发票接入该企业的算税申报流程。独立测算接口 `POST /api/invoices/calculate` 不需要 `enterprise_id`，也不要求发票属于这三家企业：

- **不落库**：不写入 `uploaded_invoices` / `invoice_uploads`，不影响任何企业已有的上传发票、算税与申报数据。
- **方向判定优先级**：发票自带的 `direction / 进销项` → 填写的本企业税号/名称匹配 → 批次默认方向 `default_direction=output|input` → 仍无法判断则返回 422，明确要求补充，不猜方向。
- **自动识别主体**：未填写本企业信息时，仅当同一税号（或名称）在一批发票中同时作为购买方和销售方出现且唯一，才自动识别为本企业。两张样例都能自动识别：JSON 按税号 `91310000MA1DEMO01X`，CSV 按名称「沪盈低税负商贸有限公司」。
- **计算口径**：
  - 销项税额、可抵扣进项税额（`是否可抵扣=否` 不参与抵扣）；
  - 业务招待类可抵扣进项自动作进项转出（不再等风控回退）；
  - 应纳增值税 = 销项税额 −（已抵扣进项税额 − 进项转出）；结果为负时结转留抵；
  - 附加税费 = 应纳增值税 ×（城建税 7% + 教育费附加 3% + 地方教育附加 2%）；可选 `small_low_profit=true` 按小型微利减半（6%）；
  - 未提供上期留抵（按 0）和营业收入（不计算税负率）。
- **企业所得税明确不计算**：返回 `cit.calculable=false`，因为仅凭发票拿不到营业收入、成本费用和优惠资格；不编造企业所得税税额。
- **返回字段**：`summary`（张数、销项/进项金额与税额、转出、应纳增值税、附加税费、增值税及附加合计）、`vat`、`surtax`（applied / standard / reduced）、`cit`、`invoices` 明细、`identity`（主体识别方式）、`assumptions`（口径说明）。

样例独立测算结果：

| 文件 | 识别方式 | 销项税额 | 进项税额 | 招待转出 | 应纳增值税 | 附加（标准 / 减半） | 增值税及附加合计（标准 / 减半） |
|---|---|---:|---:|---:|---:|---:|---:|
| `invoices_申税示例_2026Q3.json` | 税号自动识别 | 199,000 | 58,000 | 0 | 141,000 | 16,920 / 8,460 | 157,920 / 149,460 |
| `invoices_沪盈_2026Q3.csv` | 名称自动识别 | 260,000 | 206,000（可抵扣） | 12,000 | 66,000 | 7,920 / 3,960 | 73,920 / 69,960 |

任意公司的发票也能算：例如一张没有购销方税号、没有 `direction` 的发票，请求加 `default_direction=output` 即可按销项测算；或填写 `self_name=你自己的公司名` / `self_tax_id=你的税号`，接口会据此判断购销方方向。

### 3.3 应用规则（上传发票如何进入算税）

- `fetch_invoice` 节点优先读取 `uploaded_invoices` 表：
  - **销项、进项都上传**：完全按上传发票计算，`source_used="uploaded"`、`degrade_label="上传发票导入"`、`degrade_level=0`，不再调用上游发票系统。
  - **只上传一个方向**：覆盖上游同方向发票，另一方向仍取上游明细（`source_used="uploaded+<上游来源>"`，如 `uploaded+primary` / `uploaded+cache`）；若上游只返回汇总兜底数据无法合并，会明确报错要求同时上传两个方向。
  - **没有上传**：沿用原来的上游四级降级逻辑。
- 后续的增值税、附加税费、企业所得税、申报表草稿、表间勾稽、风控评分全部使用这份发票数据；审批与提交链路不变（必须主管审批）。
- 去重键：`(tenant_id, enterprise_id, period, invoice_no, direction)`，重复上传自动跳过并计数。
- 校验（任一不过整批拒绝，422 并指出第几张发票）：
  - 发票号码、不含税金额、税率、税额必填；`|税额 − 不含税金额×税率| ≤ 0.02`；
  - 销项/进项：可由 `direction / 进销项` 指定，或根据购销方名称/纳税人识别号自动判断（**我方是销售方 = 销项，我方是购买方 = 进项**）；购销方都不是当前企业 → 拒绝；方向与购销方矛盾 → 拒绝；
  - 分类可填中文或英文（`货物/服务/业务招待/…`），不填时按项目名称推断（含「餐饮/招待/娱乐」→ 业务招待，会参与进项转出风控）；
  - 文件限制：≤ 2MB，单次 ≤ 1000 张。

### 3.4 文件格式与样例

支持字段名（中英文均可，大小写不敏感）：`发票号码 / invoice_no`、`发票类型`、`开票日期`、`进销项 / direction`、`购买方 / 销售方`、`购买方纳税人识别号 / 销售方纳税人识别号`、`项目名称`、`分类`、`不含税金额`、`税率`（`"13%"` 或 `0.13` 或 `13`）、`税额`、`是否可抵扣`。税率支持带 `%` 字符串。

- JSON：发票数组、`{"invoices":[...]}` 或单张对象。
- CSV：首行表头，逗号分隔，UTF-8 / GBK 均可。
- **不支持 PDF / OFD / 图片版式发票**（需要 OCR 或版式解析服务，演示未接入），上传此类文件返回 415 并说明。

样例文件在 `data/samples/`：

| 文件 | 适用企业 | 内容 | 预期效果 |
|---|---|---|---|
| `invoices_申税示例_2026Q3.json` | 申税示例科技（`ent_acme_001`） | 销项 2 张（1,800,000@6% + 700,000@13%，合计不含税 2,500,000 = ERP 营业收入）＋ 进项 2 张（58,000 税额） | 销项税 199,000、进项 58,000、应纳增值税 141,000、附加 8,460、企业所得税 26,952、合计 **176,412**；风险 low，勾稽 8/8，可走「仅测算」或「申报表 → 主管审批 → 提交」 |
| `invoices_沪盈_2026Q3.csv` | 沪盈低税负商贸（`ent_acme_002`） | 销项 2 张 2,000,000@13%；进项 4 张含业务招待 200,000@6%（税 12,000） | 风险命中 `INPUT_TRANSFER_OUT_MISSING` → 自动回退重算（转出 12,000）→ 应纳增值税 66,000 → 风险解除后等主管审批 |

> 说明：企业所得税的营业收入取 ERP 财务数据（`revenue`），上传的销项发票用于增值税与税负率，并与 ERP 收入做表间勾稽（REC-02 / CALC-05）。样例 1 的销项金额特意与 ERP 收入一致以保证勾稽通过；若上传销项合计与 ERP 收入不一致，会如实报勾稽不通过 / 收入与销项不匹配风险。

---

## 4. 架构与 28 个节点

| 子图 | 节点数 | 节点 |
|---|---|---|
| Orchestrator | 4 | `load_memory`（三层记忆 + 租户校验）→ `classify_intent`（轻量意图模型）→ `plan_route` → `compose_response` |
| Calculate | 8 | `load_skill_packs`（Agent Skills 渐进式披露）→ `fetch_erp`、`fetch_invoice`（httpx 异步 + 四级降级；优先取上传发票）→ `merge_data` → **`Send` 并发** `calc_vat` / `calc_cit` → `calc_surtax`（汇合）→ `verify_calc` |
| Filing | 5 | `prepare_returns` → `fill_vat_return`、`fill_cit_return` → `reconcile_returns`（8 项勾稽）→ `package_returns`（校验和） |
| Audit | 6 | `audit_plan` → `retrieve_policy`（FastMCP 只读工具 + 混合检索）→ `check_metrics` → `risk_decision`（条件边：回退 Calculate / 转人工）→ `approval_gate`（`interrupt()`）→ `submit_filing`（幂等键） |
| TaxQA | 5 | `retrieve_knowledge` → `rerank_docs` → `compose_answer` → `verify_grounding` → `attach_citations` |

持久化与隔离：
- 业务库 `data/business.db`（SQLite）：`threads` 主键为 `(tenant_id, thread_id)`，`run_events`、`notifications`、`submissions`、`uploaded_invoices`、`invoice_uploads` 均带 `tenant_id`；提交幂等键 = `sha256(tenant_id|enterprise_id|tax_period|package_checksum)`。
- Checkpoint `data/checkpoints.db`（`AsyncSqliteSaver`），线程 ID 加租户前缀 `tenant_id::thread_id`。
- SSE `/api/events` 按租户订阅，节点事件同时落库。
- 跨天恢复：`interrupt()` 挂起后状态在 checkpoint 里，次日由主管调 `POST /api/threads/{id}/approve` 用 `Command(resume=…)` 续跑（同一个 `data/` 目录重启服务后仍可恢复）。
- 老库升级：启动时 `ensure_fixture_users()` 会把 fixtures 中新增的账号（如 `acme_sup`）补进已有库，不重置已有密码。

---

## 5. 诚实标注（演示替身 vs 生产形态）

| 项目介绍里的组件 | 本 Demo 的实现 | 生产可替换为 |
|---|---|---|
| 发票来源 / 发票采集 | 上传结构化 JSON/CSV + 校验入库，算税优先使用；另有 `httpx.MockTransport` 模拟上游发票系统 | 对接税控/电子发票平台（OFD/XML 解析或 OCR）、真实上传与查验接口 |
| Milvus 向量库 | 本地 256 维字符 n-gram 哈希向量 + 余弦相似度（接口形态一致） | Milvus collection，`vector_search()` 内部换实现 |
| 轻量 BERT 意图模型（约 145MB） | 字符 n-gram 哈希 + 多项逻辑回归 + INT8 权重量化，`data/intent_classifier.json` 约 8.3KB，测试集准确率 0.974 | INT8 轻量 BERT / 蒸馏模型，保持 `predict()` 接口 |
| Cross-Encoder 重排 | RRF + 词项覆盖 + 标题/标签命中的确定性特征重排 | bge-reranker 等 |
| PostgreSQL | SQLite（单机演示） | 换 DSN，schema 保持多租户字段；`TAXAGENT_CHECKPOINT_BACKEND=postgres` 预留了切换口 |
| 真实 ERP / 发票接口 | `httpx.MockTransport` 模拟主源、备用源、超时、503；四级降级：主源重试 → 备用源 → 缓存快照 → 关键字兜底 | 换真实 base_url / 认证 |
| FastMCP 远程服务 | 同进程内存 transport 挂载 4 个只读工具（`search_policy_knowledge`、`get_industry_benchmark`、`get_enterprise_profile`、`get_historical_filings`） | 独立进程 + HTTP/SSE transport，工具代码可原样搬 |
| LLM 生成政策答案 | 抽取式：知识库句子 IDF 打分 + 引用，不调用任何模型 | 接 LLM 时保留「无依据即兜底」的 grounding 校验 |
| 税务申报税局接口 | 本地模拟受理并生成回执 | 替换 `SubmissionService` 的提交实现 |

知识库 `data/policies.json` 的 10 条政策为公开政策要点的人工精简改写（演示摘要），`_disclaimer` 已写在文件里；`data/fixtures.json` 顶部也有合成数据声明；`data/samples/` 两张样例发票为虚构数据。

---

## 6. 主要接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/api/auth/login` | 公开 | 登录，返回 JWT + 角色 + 权限列表 |
| GET | `/api/me`、`/api/enterprises` | 登录 | 当前用户（含角色/权限）+ 本租户企业 |
| POST | `/api/chat` | 会计 / 主管 | 发起任务；返回 `completed / waiting_approval / needs_clarification`，挂起时带 `interrupt` 载荷 |
| POST | `/api/threads/{id}/approve` | **仅主管** | `{"decision":"approve"\|"reject","comment":"…"}`，`Command(resume=…)` 恢复；会计 403 |
| GET | `/api/threads`、`/api/threads/{id}` | 会计 / 主管（本租户） | 任务列表 / 详情（含节点事件） |
| GET | `/api/threads/{id}/events` | 登录（本租户） | 该任务全部事件 |
| GET | `/api/notifications` | 登录（本租户） | 待审批通知（次日待办） |
| POST/GET/DELETE | `/api/invoices/upload`、`/api/invoices` | 会计 / 主管（本租户） | 上传 / 查看 / 清除上传发票（绑定企业，进入算税申报） |
| POST | `/api/invoices/calculate` | 会计 / 主管 | 不绑定企业，上传任意 JSON / CSV 发票直接测算税额（不写库） |
| GET | `/api/events?token=…` | 登录 | SSE 实时事件（按租户隔离） |
| GET | `/api/meta`、`/api/skills`、`/api/health` | 公开 | 图结构、角色目录、技能目录、健康检查 |

---

## 7. 验证

```bat
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
.venv\Scripts\python.exe smoke_test.py
```

`smoke_test.py` 在真实 HTTP 服务上跑 59 项检查，当前 **59/59 通过**，覆盖：

- 登录/401、角色权限（会计无 `approval:decide`，主管全权限）、会计审批 403 且线程不动、重复审批 409；
- 正常链路挂起与主管提交、审批角色落盘、幂等重放复用回执、低税负回退与整改、驳回不提交；
- 政策问答有/无依据、否定申报的仅测算、缓存降级；
- 跨租户四类隔离（读企业 / 读线程 / 越权审批 / 跨租户上传发票）；
- 发票上传：422 税额不一致、415 不支持格式、422 购销方不对、JSON/CSV 样例导入、重复上传去重、清单接口；
- 按上传发票计算：仅测算（199,000 / 58,000 / 141,000，合计 176,412，来源 `uploaded`）、申报表第 2 行 199,000 且勾稽 8/8、主管审批提交；沪盈 CSV 上传触发招待进项 12,000 转出回退、重算后增值税 66,000；仅上传进项时 `uploaded+primary` 合并；清除后恢复上游（应纳 91,000，来源 `primary`）；
- 独立测算：不选企业上传 JSON/CSV 自动识别主体、招待进项自动转出、附加税标准/减半、企业所得税明确不可计算、缺方向返回 422 不猜、任意公司通过 `default_direction` 或 `self_name` 可算、不写入企业上传发票表。

开发期的底层探针脚本 `_probe*.py`、`_run_dev*.py` 保留在根目录，用于直接驱动图做 LangGraph 机制验证（`Send`、`interrupt`、`Command(resume=…)`），不属于运行时依赖，可删。

---

## 8. 已知边界

- 发票上传只接受结构化 JSON / CSV，**不解析 PDF / OFD / 图片版式发票**；字段映射与校验规则见第 3 节，生产可替换 `parse_invoice_file()` 接入 OCR/版式解析。
- 独立测算（`POST /api/invoices/calculate`）只算发票能支撑的税种：**增值税及附加税费**；企业所得税需利润表/成本费用/资格信息，接口明确返回不可计算，不会用发票去硬凑利润或所得税。独立测算也不写入申报数据、不产生待审批任务。
- 上传发票完全覆盖同方向上游发票（或仅覆盖上传的那个方向），不做逐张勾选合并；上传后如需回到上游数据，调 DELETE 清除即可。
- 前端本轮改动（角色提示、主管快捷登录、发票上传弹窗）做了 JS 语法与静态检查，**没有在真实浏览器里点击回归**；后端所有接口已由 `smoke_test.py` 实测。
- 政策问答是抽取式，问得太泛（例如「增值税是什么」）会抽到相关政策的片段而不是教科书式定义；这是不接 LLM 的取舍，宁可不答也不编。
- 算税为简化口径（一般纳税人增值税、附加税费、小型微利企业所得税预缴），未覆盖全部税种与地方口径。
- 首次启动或删掉 `data/business.db`、`data/checkpoints.db` 会回到干净初始状态（合成数据与 4 个演示账号自动重建）。

---

## 9. GitHub 发布与 Docker 部署

已补齐以下部署文件：

| 文件 | 作用 |
|---|---|
| `.gitignore` | 忽略 `.venv`、`.env`、日志、本地 SQLite 库、IDE 配置等，避免把运行数据推到 GitHub |
| `.dockerignore` | 缩小构建上下文，避免把虚拟环境、本地数据库和开发探针打进镜像 |
| `Dockerfile` | Python 3.12-slim 镜像；非 root 运行；依赖层缓存；健康检查；单 worker 启动 |
| `docker-compose.yml` | 一条命令构建并启动；端口映射；JWT 密钥注入；运行数据挂命名卷 |
| `.env.example` | 环境变量模板，复制为 `.env` 后填写 |

### 9.1 发布到 GitHub

```bat
cd /d D:\TaxAgent
git init
git add .
git status
:: 确认待提交列表里没有 .venv / .env / data\business.db / data\checkpoints.db / _uvicorn.log
git commit -m "feat: 慧税通多 Agent 税务申报 Demo"
git branch -M main
git remote add origin https://github.com/<你的账号>/<仓库名>.git
git push -u origin main
```

公开发布前还需要注意：

- **选许可证**：仓库目前没有 `LICENSE`，公开前按需要补 MIT / Apache-2.0 等。
- **别提交真实数据**：仓库里的企业、税号、金额、发票全部是合成数据；上传真实发票前先确认仓库是私有还是公开。
- **修改演示账号/密码**：`demo123` 仅用于本地演示；公开部署时至少改密码，或把服务放在登录/内网网关之后。
- **CI 可选**：可以加 GitHub Actions，在 Ubuntu + Python 3.12 上安装 `requirements.txt`，启动服务后跑 `smoke_test.py`。

### 9.2 Docker 运行

```bat
cd /d D:\TaxAgent
copy .env.example .env
:: 编辑 .env，把 TAXAGENT_JWT_SECRET 换成随机长字符串
docker compose up -d --build
docker compose ps
docker compose logs -f
```

打开 <http://127.0.0.1:8000>。健康检查：

```bat
curl http://127.0.0.1:8000/api/health
```

说明：

- 容器内运行数据目录是 `/app/storage`，包含 `business.db`、`checkpoints.db`、`intent_classifier.json`，挂载到命名卷 `taxagent_storage`；`docker compose down` 不会删数据，`docker compose down -v` 才会清空。
- 首次启动没有旧库时，会用 `data/fixtures.json` 自动建库并生成 4 个演示账号。
- 镜像默认只起 **1 个 worker**：SSE 事件总线在进程内、checkpoint 用本地 SQLite，多 worker 会导致事件流和审批续跑不一致；要横向扩容需换 Redis 事件总线 + Postgres checkpoint。
- 生产环境建议放在 Nginx / Caddy 等 HTTPS 反向代理后面，不要直接把 8000 端口裸奔到公网；本 Demo 没有限流、风控验证码、密码找回等生产能力。
- `.env` 已被 `.gitignore` 忽略；不要把真实密钥写进 `docker-compose.yml` 或提交到仓库。
