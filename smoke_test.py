"""HTTP 端到端冒烟测试：认证与 RBAC、多租户、发票上传算税、HITL、SSE、幂等提交。

用法：
    1. 先启动服务：.venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8000
    2. 再运行：    .venv\\Scripts\\python.exe smoke_test.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000"
ROOT = Path(__file__).resolve().parent
SAMPLES = ROOT / "data" / "samples"
RESULTS: list[tuple[bool, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((bool(cond), name, detail))
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail else ""))


async def login(client: httpx.AsyncClient, username: str, password: str) -> dict:
    r = await client.post("/api/auth/login", json={"username": username, "password": password})
    r.raise_for_status()
    return r.json()


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def chat(client: httpx.AsyncClient, token: str, message: str, **extra) -> dict:
    r = await client.post("/api/chat", headers=auth(token), json={"message": message, **extra}, timeout=120)
    r.raise_for_status()
    return r.json()


async def approve(client: httpx.AsyncClient, token: str, thread_id: str, decision: str, comment: str = "") -> httpx.Response:
    return await client.post(
        f"/api/threads/{thread_id}/approve",
        headers=auth(token),
        json={"decision": decision, "comment": comment},
        timeout=120,
    )


async def upload(client: httpx.AsyncClient, token: str, enterprise_id: str, filename: str, raw: bytes, period: str | None = None) -> httpx.Response:
    data = {"enterprise_id": enterprise_id}
    if period:
        data["period"] = period
    return await client.post(
        "/api/invoices/upload",
        headers=auth(token),
        data=data,
        files={"file": (filename, raw, "application/octet-stream")},
        timeout=60,
    )


async def clear_invoices(client: httpx.AsyncClient, token: str, enterprise_id: str, period: str) -> httpx.Response:
    return await client.delete("/api/invoices", headers=auth(token), params={"enterprise_id": enterprise_id, "period": period})


async def standalone_calc(client: httpx.AsyncClient, token: str, filename: str, raw: bytes, **fields) -> httpx.Response:
    data = {k: v for k, v in fields.items() if v is not None}
    return await client.post(
        "/api/invoices/calculate",
        headers=auth(token),
        data=data,
        files={"file": (filename, raw, "application/octet-stream")},
        timeout=60,
    )


async def sse_listener(client: httpx.AsyncClient, token: str, events: list[dict], ready: asyncio.Event) -> None:
    try:
        async with client.stream("GET", "/api/events", params={"token": token}, timeout=None) as resp:
            event_name = "message"
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    event_name = line[7:].strip()
                elif line.startswith("data: "):
                    try:
                        data = json.loads(line[6:])
                    except json.JSONDecodeError:
                        data = {}
                    events.append({"event": event_name, "data": data})
                    if event_name == "hello":
                        ready.set()
    except (httpx.ReadError, asyncio.CancelledError):
        pass


async def main() -> int:
    async with httpx.AsyncClient(base_url=BASE, trust_env=False) as client:
        # ------------------------------------------------------------------ 0. 页面与基础
        r = await client.get("/")
        check("首页可访问", r.status_code == 200 and "慧税通" in r.text, f"status={r.status_code} bytes={len(r.content)}")
        js = await client.get("/static/app.js")
        css = await client.get("/static/styles.css")
        check("前端静态资源可访问", js.status_code == 200 and css.status_code == 200, f"js={len(js.content)} css={len(css.content)}")

        health = (await client.get("/api/health")).json()
        check("健康检查：28 节点", health.get("status") == "ok" and health.get("total_nodes") == 28, str(health))
        meta = (await client.get("/api/meta")).json()
        roles = meta.get("roles", {})
        check("元信息：图结构/技能目录/角色目录可用",
              len(meta.get("skills", [])) >= 4 and meta.get("pipeline", {}).get("total_nodes") == 28
              and "supervisor" in roles and "tax_accountant" in roles,
              f"roles={ {k: v.get('permissions') for k, v in roles.items()} }")

        # ------------------------------------------------------------------ 1. 鉴权与角色
        check("错误密码返回 401", (await client.post("/api/auth/login", json={"username": "acme", "password": "wrong"})).status_code == 401)
        check("未带 Token 访问 /api/me 返回 401", (await client.get("/api/me")).status_code == 401)

        acme = await login(client, "acme", "demo123")
        sup = await login(client, "acme_sup", "demo123")
        beta = await login(client, "beta", "demo123")
        beta_sup = await login(client, "beta_sup", "demo123")
        t_acme, t_sup, t_beta, t_bsup = acme["access_token"], sup["access_token"], beta["access_token"], beta_sup["access_token"]

        acme_perms = acme["user"]["permissions"]
        sup_perms = sup["user"]["permissions"]
        check("角色权限：会计可算税/传发票但无审批权限",
              acme["user"]["role"] == "tax_accountant" and "tax:operate" in acme_perms and "invoice:manage" in acme_perms
              and "approval:decide" not in acme_perms and acme["user"]["role_label"] == "会计",
              f"perms={acme_perms}")
        check("角色权限：主管拥有全部权限（含审批）",
              sup["user"]["role"] == "supervisor" and {"tax:operate", "invoice:manage", "thread:view", "approval:decide"} <= set(sup_perms)
              and sup["user"]["role_label"] == "主管",
              f"perms={sup_perms}")
        me = (await client.get("/api/me", headers=auth(t_acme))).json()
        check("acme 登录并看到本租户 2 家企业", len(me["enterprises"]) == 2, f"enterprises={[e['name'] for e in me['enterprises']]}")

        # 清理上一次可能遗留的上传发票，保证可重复运行
        for eid in ("ent_acme_001", "ent_acme_002"):
            await clear_invoices(client, t_sup, eid, "2026Q3")

        # ------------------------------------------------------------------ 2. SSE
        events: list[dict] = []
        ready = asyncio.Event()
        sse_task = asyncio.create_task(sse_listener(client, t_sup, events, ready))
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
        except asyncio.TimeoutError:
            check("SSE 连接建立（hello 事件）", False, "5 秒内未收到 hello")
        else:
            check("SSE 连接建立（hello 事件）", True)

        # ------------------------------------------------------------------ 3. 正常企业：会计发起 → 停审批 → 会计审批被拒 → 主管审批通过
        prompt_normal = "帮我算一下申税示例科技这季度的增值税和企业所得税，没问题就直接生成申报表。"
        r1 = await chat(client, t_acme, prompt_normal)
        tid1 = r1["thread_id"]
        check("正常企业：会计发起后进入人工审批挂起", r1.get("status") == "waiting_approval" and bool(r1.get("interrupt")),
              f"status={r1.get('status')}")
        pay1 = r1.get("interrupt") or {}
        check("正常企业：风险等级 low/medium 且未回退", pay1.get("risk_level") in ("low", "medium") and pay1.get("calc_round") == 1,
              f"risk={pay1.get('risk_level')} score={pay1.get('risk_score')} round={pay1.get('calc_round')}")
        check("正常企业：审批载荷含税费摘要", "tax_summary" in pay1 and pay1.get("tax_summary", {}).get("total_tax", 0) > 0,
              str(pay1.get("tax_summary")))
        thread1 = (await client.get(f"/api/threads/{tid1}", headers=auth(t_acme))).json()
        started_nodes = {e["node"] for e in thread1["events"] if e["type"] == "node_start"}
        ended_nodes = {e["node"] for e in thread1["events"] if e["type"] == "node_end"}
        check("正常企业：挂起前已完成算税/申报/风控（含并发算税与勾稽）",
              {"calc_vat", "calc_cit", "calc_surtax", "verify_calc", "fill_vat_return", "fill_cit_return",
               "reconcile_returns", "package_returns", "risk_decision"} <= ended_nodes,
              f"node_end 数={len(ended_nodes)}")
        check("正常企业：审批挂起时未提前提交（approval_gate 有 start 无 end，无 submit_filing）",
              "approval_gate" in started_nodes and "approval_gate" not in ended_nodes and "submit_filing" not in started_nodes,
              f"started={len(started_nodes)} ended={len(ended_nodes)}")

        forb = await approve(client, t_acme, tid1, "approve", "会计想自己批一下")
        after_forb = (await client.get(f"/api/threads/{tid1}", headers=auth(t_acme))).json()["thread"]
        check("权限拦截：会计调用审批接口返回 403，线程仍待审批",
              forb.status_code == 403 and "审批" in forb.json().get("detail", "") and "会计" in forb.json().get("detail", "") and after_forb["status"] == "waiting_approval",
              f"status={forb.status_code} detail={forb.json().get('detail')}")

        appr1 = (await approve(client, t_sup, tid1, "approve", "数据核对无误")).json()
        sub1 = appr1.get("response", {}).get("submission", {})
        check("正常企业：主管审批后提交成功并记录审批角色",
              appr1.get("status") == "completed" and bool(sub1.get("receipt_no"))
              and appr1.get("response", {}).get("approval", {}).get("approver_role") == "supervisor",
              f"status={appr1.get('status')} receipt={sub1.get('receipt_no')} approver_role={appr1.get('response', {}).get('approval', {}).get('approver_role')}")
        again = await approve(client, t_sup, tid1, "approve", "重复点一下")
        check("已结束线程重复审批返回 409", again.status_code == 409, f"status={again.status_code}")

        # ------------------------------------------------------------------ 4. 幂等提交
        r1b = await chat(client, t_acme, prompt_normal)
        appr1b = (await approve(client, t_sup, r1b["thread_id"], "approve", "再次审批")).json()
        sub1b = appr1b.get("response", {}).get("submission", {})
        check("幂等提交：重复审批复用原回执不重复报税",
              sub1b.get("receipt_no") == sub1.get("receipt_no") and sub1b.get("idempotent_replay") is True,
              f"receipt={sub1b.get('receipt_no')} replay={sub1b.get('idempotent_replay')}")

        # ------------------------------------------------------------------ 5. 低税负企业：自动回退重算
        prompt_low = "帮我算一下沪盈这季度的增值税和企业所得税，没问题就直接生成申报表。"
        r2 = await chat(client, t_acme, prompt_low)
        pay2 = r2.get("interrupt") or {}
        check("低税负企业：触发风控并挂起", r2.get("status") == "waiting_approval", f"status={r2.get('status')}")
        check("低税负企业：自动回退重算至少一轮", (pay2.get("calc_round") or 1) >= 2 and len(pay2.get("loopback_history") or []) >= 1,
              f"round={pay2.get('calc_round')} loopbacks={[(x.get('reason'), x.get('action_label')) for x in pay2.get('loopback_history', [])]}")
        check("低税负企业：风控回退触发项为税负率告警，整改后风险解除并转人工",
              any("VAT" in str(code).upper() for code in (pay2.get("loopback_history") or [{}])[0].get("triggered_by", []))
              and pay2.get("risk_level") in ("low", "medium") and bool(pay2.get("recheck_applied")),
              f"risk_after={pay2.get('risk_level')} recheck={[(x.get('flag'), x.get('amount')) for x in pay2.get('recheck_applied', [])]}")
        appr2 = (await approve(client, t_sup, r2["thread_id"], "approve", "已核实业务真实性")).json()
        check("低税负企业：主管审批后仍可提交", appr2.get("status") == "completed" and bool(appr2.get("response", {}).get("submission", {}).get("receipt_no")),
              f"status={appr2.get('status')}")

        # ------------------------------------------------------------------ 6. 驳回：不调用提交
        r3 = await chat(client, t_acme, prompt_low)
        rej = (await approve(client, t_sup, r3["thread_id"], "reject", "进项发票需补充说明")).json()
        t3 = (await client.get(f"/api/threads/{r3['thread_id']}", headers=auth(t_sup))).json()
        submit_started = any(e["node"] == "submit_filing" and e["type"] == "node_start" for e in t3["events"])
        check("驳回：状态 rejected 且未调用提交接口",
              rej.get("status") == "rejected" and not submit_started and not (rej.get("response", {}).get("submission") or {}).get("receipt_no"),
              f"status={rej.get('status')} submit_started={submit_started}")

        # ------------------------------------------------------------------ 7. 政策问答
        r4 = await chat(client, t_acme, "业务招待费的进项税额可以抵扣吗？")
        qa = r4.get("response", {}).get("qa", {})
        check("政策问答：抽取式回答并带引用",
              r4.get("response", {}).get("type") == "tax_qa" and qa.get("grounded") and "POL-003" in [c["id"] for c in qa.get("citations", [])],
              f"citations={[c['id'] for c in qa.get('citations', [])]}")
        r4b = await chat(client, t_acme, "六税两费减半政策执行到什么时候")
        qa_b = r4b.get("response", {}).get("qa", {})
        check("政策问答：六税两费引用 POL-002", "POL-002" in [c["id"] for c in qa_b.get("citations", [])] and "2027年12月31日" in qa_b.get("answer", ""),
              f"citations={[c['id'] for c in qa_b.get('citations', [])]}")
        r5 = await chat(client, t_acme, "今天天气怎么样，适合去爬山吗")
        qa5 = r5.get("response", {}).get("qa", {})
        check("政策问答：无依据时不编造，返回兜底提示",
              r5.get("response", {}).get("type") == "tax_qa" and not qa5.get("grounded") and "未检索到" in qa5.get("answer", ""),
              f"answer={qa5.get('answer', '')[:40]}")

        # ------------------------------------------------------------------ 8. 仅测算
        r6 = await chat(client, t_acme, "只算增值税，不用生成申报表，帮我算一下申税示例科技这季度的税")
        resp6 = r6.get("response", {})
        t6 = (await client.get(f"/api/threads/{r6['thread_id']}", headers=auth(t_acme))).json()
        filing_ran = any(e["node"] == "prepare_returns" and e["type"] == "node_start" for e in t6["events"])
        check("仅测算：走 calculate 且不生成申报表、不挂起",
              resp6.get("type") == "calculation" and r6.get("status") == "completed" and not filing_ran,
              f"intent={resp6.get('intent', {}).get('code')} type={resp6.get('type')} filing_ran={filing_ran}")

        # ------------------------------------------------------------------ 9. 上游降级：beta
        r7 = await chat(client, t_beta, "帮我算一下杭城小铺这季度的增值税和企业所得税，没问题就直接生成申报表。")
        check("beta 会计发起后挂起", r7.get("status") == "waiting_approval", f"status={r7.get('status')}")
        appr7 = (await approve(client, t_bsup, r7["thread_id"], "approve", "同意")).json()
        resp7 = appr7.get("response", {})
        ds7 = resp7.get("data_sources", {})
        check("上游降级：beta 企业走缓存快照继续完成",
              resp7.get("metrics", {}).get("data_degrade_level", 0) >= 2,
              f"degrade={resp7.get('metrics', {}).get('data_degrade_level')} erp={ds7.get('erp', {}).get('degrade_label')} inv={ds7.get('invoice', {}).get('degrade_label')}")

        # ------------------------------------------------------------------ 10. 多租户隔离
        r8 = await chat(client, t_beta, prompt_normal)
        resp8 = r8.get("response") or {}
        blob8 = json.dumps(resp8, ensure_ascii=False)
        cands8 = resp8.get("candidates") or []
        leaked = (
            "91310000MA1DEMO01X" in blob8
            or "ent_acme_001" in blob8
            or any(c.get("id", "").startswith("ent_acme") or c.get("tenant_id") == "tenant_acme" for c in cands8)
            or (resp8.get("enterprise") or {}).get("id") not in (None, "ent_beta_001")
        )
        check("跨租户隔离：beta 查不到 acme 企业（只提示澄清，候选仅限本租户）",
              not leaked and resp8.get("type") == "clarification",
              f"status={r8.get('status')} type={resp8.get('type')} candidates={[c.get('id') for c in cands8]}")
        check("跨租户隔离：beta 读不到 acme 线程",
              (await client.get(f"/api/threads/{tid1}", headers=auth(t_beta))).status_code == 404)
        check("跨租户隔离：beta 主管不能审批 acme 线程",
              (await approve(client, t_bsup, r3["thread_id"], "approve", "越权审批")).status_code in (404, 409))
        check("跨租户隔离：不能给其他租户企业上传发票",
              (await upload(client, t_acme, "ent_beta_001", "x.json", (SAMPLES / "invoices_申税示例_2026Q3.json").read_bytes())).status_code == 404)

        # ------------------------------------------------------------------ 11. 发票上传 + 按发票算税申报
        sample_json = SAMPLES / "invoices_申税示例_2026Q3.json"
        sample_csv = SAMPLES / "invoices_沪盈_2026Q3.csv"

        bad = {"invoices": [{"发票号码": "BAD-1", "购买方": "申税示例科技有限公司", "购买方纳税人识别号": "91310000MA1DEMO01X",
                             "销售方": "某供应商", "不含税金额": 1000, "税率": "13%", "税额": 999}]}
        rb = await upload(client, t_acme, "ent_acme_001", "bad.json", json.dumps(bad, ensure_ascii=False).encode("utf-8"))
        check("上传校验：税额与金额×税率不一致返回 422",
              rb.status_code == 422 and "不一致" in rb.json().get("detail", ""), f"status={rb.status_code} detail={rb.json().get('detail')}")

        rp = await upload(client, t_acme, "ent_acme_001", "invoice.pdf", b"%PDF-1.4 fake")
        check("上传校验：PDF 等不支持格式返回 415 并说明仅支持 JSON/CSV",
              rp.status_code == 415 and "JSON" in rp.json().get("detail", "") and "CSV" in rp.json().get("detail", ""),
              f"status={rp.status_code} detail={rp.json().get('detail', '')[:60]}")

        wrong_ent = {"invoices": [{"发票号码": "WRONG-1", "购买方": "申税示例科技有限公司", "购买方纳税人识别号": "91310000MA1DEMO01X",
                                   "销售方": "某供应商", "不含税金额": 1000, "税率": "13%", "税额": 130}]}
        rw = await upload(client, t_acme, "ent_acme_002", "wrong_ent.json", json.dumps(wrong_ent, ensure_ascii=False).encode("utf-8"))
        check("上传校验：发票购销方不是所选企业返回 422",
              rw.status_code == 422 and "无法判断" in rw.json().get("detail", ""), f"status={rw.status_code} detail={rw.json().get('detail', '')[:70]}")

        ru = await upload(client, t_acme, "ent_acme_001", sample_json.name, sample_json.read_bytes())
        uj = ru.json() if ru.status_code == 201 else {}
        check("发票上传：会计可上传 JSON 样例（4 张，销项 2 / 进项 2）",
              ru.status_code == 201 and uj.get("this_upload", {}).get("inserted") == 4
              and uj.get("summary", {}).get("output_tax_total") == 199000 and uj.get("summary", {}).get("input_tax_claimed") == 58000,
              f"status={ru.status_code} this={uj.get('this_upload')} summary={ {k: uj.get('summary', {}).get(k) for k in ('output_tax_total', 'input_tax_claimed')} }")

        ru2 = await upload(client, t_acme, "ent_acme_001", sample_json.name, sample_json.read_bytes())
        uj2 = ru2.json() if ru2.status_code == 201 else {}
        check("发票上传：重复上传自动去重（inserted=0, duplicates=4）",
              ru2.status_code == 201 and uj2.get("this_upload", {}).get("inserted") == 0 and uj2.get("this_upload", {}).get("duplicates") == 4,
              f"this={uj2.get('this_upload')}")

        rcsv = await upload(client, t_acme, "ent_acme_002", sample_csv.name, sample_csv.read_bytes())
        cj = rcsv.json() if rcsv.status_code == 201 else {}
        check("发票上传：CSV 样例识别业务招待进项 12,000（沪盈）",
              rcsv.status_code == 201 and cj.get("this_upload", {}).get("inserted") == 6
              and cj.get("summary", {}).get("entertainment_input_tax") == 12000,
              f"status={rcsv.status_code} summary={ {k: cj.get('summary', {}).get(k) for k in ('invoice_count', 'entertainment_input_tax', 'input_tax_claimed')} }")

        lst = (await client.get("/api/invoices", headers=auth(t_acme), params={"enterprise_id": "ent_acme_001"})).json()
        check("发票清单接口：返回 4 张上传发票与汇总",
              lst.get("summary", {}).get("invoice_count") == 4 and len(lst.get("invoices", [])) == 4,
              f"count={lst.get('summary', {}).get('invoice_count')} uploads={len(lst.get('uploads', []))}")

        # 11.1 按上传发票做「仅测算」：完全采用上传发票，不调用上游发票系统
        rcalc = await chat(client, t_acme, "只算增值税，不用生成申报表，帮我算一下申税示例科技这季度的税")
        rc = rcalc.get("response", {})
        vat_c = rc.get("vat_result", {})
        inv_src = rc.get("data_sources", {}).get("invoice", {})
        check("按上传发票计算：仅测算直接采用上传发票（销项 199,000 / 进项 58,000 / 应纳 141,000）",
              vat_c.get("output_tax_total") == 199000 and vat_c.get("input_tax_claimed") == 58000 and vat_c.get("vat_payable") == 141000,
              f"output={vat_c.get('output_tax_total')} input={vat_c.get('input_tax_claimed')} payable={vat_c.get('vat_payable')}")
        check("按上传发票计算：数据来源标记为上传发票导入，且税费合计 176,412",
              inv_src.get("source_used") == "uploaded" and inv_src.get("degrade_label") == "上传发票导入"
              and inv_src.get("degrade_level") == 0 and rc.get("tax_summary", {}).get("total_tax") == 176412,
              f"source={inv_src.get('source_used')} label={inv_src.get('degrade_label')} total={rc.get('tax_summary', {}).get('total_tax')}")

        # 11.2 按上传发票生成申报表：申税示例（上传数据低风险，主管审批后提交）
        rfill = await chat(client, t_acme, prompt_normal)
        payf = rfill.get("interrupt") or {}
        filing_f = payf.get("filing", {})
        vat_rows = {row["line"]: row["amount"] for row in filing_f.get("vat_return_rows", [])}
        check("按上传发票生成申报表：增值税申报表第 2 行销项税额 = 199,000，勾稽 8/8 通过，风险低",
              rfill.get("status") == "waiting_approval" and vat_rows.get("2") == 199000 and vat_rows.get("1") == 2500000
              and filing_f.get("reconciliation", {}).get("passed") == 8 and payf.get("risk_level") == "low",
              f"line1={vat_rows.get('1')} line2={vat_rows.get('2')} recon={filing_f.get('reconciliation')} risk={payf.get('risk_level')}")
        apprf = (await approve(client, t_sup, rfill["thread_id"], "approve", "上传发票已核对，同意申报")).json()
        rf = apprf.get("response", {})
        check("按上传发票申报：主管审批后提交成功，申报表与回执一致",
              apprf.get("status") == "completed" and rf.get("vat_return", {}).get("output_tax") == 199000
              and rf.get("tax_summary", {}).get("total_tax") == 176412 and bool(rf.get("submission", {}).get("receipt_no")),
              f"status={apprf.get('status')} output_tax={rf.get('vat_return', {}).get('output_tax')} receipt={rf.get('submission', {}).get('receipt_no')}")

        # 11.3 沪盈 CSV 上传：业务招待进项触发回退重算
        rfill2 = await chat(client, t_acme, prompt_low)
        payf2 = rfill2.get("interrupt") or {}
        lb2 = (payf2.get("loopback_history") or [{}])[0]
        check("按上传发票风控：沪盈上传票中的业务招待进项 12,000 触发回退转出重算",
              rfill2.get("status") == "waiting_approval" and payf2.get("calc_round") == 2
              and "INPUT_TRANSFER_OUT_MISSING" in lb2.get("triggered_by", [])
              and payf2.get("recheck_applied", [{}])[0].get("amount") == 12000,
              f"round={payf2.get('calc_round')} triggered_by={lb2.get('triggered_by')} recheck={[(x.get('flag'), x.get('amount')) for x in payf2.get('recheck_applied', [])]}")
        check("按上传发票风控：重算后应纳增值税 66,000（销项 260,000 − 进项 194,000）",
              payf2.get("tax_summary", {}).get("vat_payable") == 66000 and payf2.get("tax_summary", {}).get("output_tax_total") == 260000,
              f"vat={payf2.get('tax_summary', {}).get('vat_payable')} output={payf2.get('tax_summary', {}).get('output_tax_total')}")
        apprf2 = (await approve(client, t_sup, rfill2["thread_id"], "approve", "同意")).json()
        check("按上传发票申报：沪盈上传票流程审批通过", apprf2.get("status") == "completed" and bool(apprf2.get("response", {}).get("submission", {}).get("receipt_no")),
              f"status={apprf2.get('status')}")

        # 11.4 只上传一个方向：覆盖上游同方向，另一方向仍取上游
        await clear_invoices(client, t_acme, "ent_acme_001", "2026Q3")
        only_input = {"invoices": [
            {"invoice_no": "PART-IN-1", "buyer_tax_id": "91310000MA1DEMO01X", "seller": "部分上传供应商",
             "item": "采购办公设备", "amount": 100000, "rate": 0.13, "tax": 13000},
        ]}
        rpart = await upload(client, t_acme, "ent_acme_001", "only_input.json", json.dumps(only_input, ensure_ascii=False).encode("utf-8"))
        rcalc2 = await chat(client, t_acme, "只算增值税，不用生成申报表，帮我算一下申税示例科技这季度的税")
        rc2 = rcalc2.get("response", {})
        vat2 = rc2.get("vat_result", {})
        src2 = rc2.get("data_sources", {}).get("invoice", {})
        check("仅上传进项：销项取上游（178,000）＋进项取上传（13,000），应纳增值税 165,000",
              rpart.status_code == 201 and vat2.get("output_tax_total") == 178000 and vat2.get("input_tax_claimed") == 13000
              and vat2.get("vat_payable") == 165000 and str(src2.get("source_used", "")).startswith("uploaded+"),
              f"upload={rpart.status_code} output={vat2.get('output_tax_total')} input={vat2.get('input_tax_claimed')} payable={vat2.get('vat_payable')} source={src2.get('source_used')}")

        # 11.5 清除上传发票 → 恢复上游数据
        d1 = await clear_invoices(client, t_acme, "ent_acme_001", "2026Q3")
        d2 = await clear_invoices(client, t_acme, "ent_acme_002", "2026Q3")
        rcalc3 = await chat(client, t_acme, "只算增值税，不用生成申报表，帮我算一下申税示例科技这季度的税")
        rc3 = rcalc3.get("response", {})
        check("清除上传发票：恢复上游发票数据（应纳增值税回到 91,000）",
              d1.json().get("deleted_invoices", 0) >= 1 and d2.json().get("deleted_invoices", 0) == 6
              and rc3.get("vat_result", {}).get("vat_payable") == 91000
              and rc3.get("data_sources", {}).get("invoice", {}).get("source_used") == "primary",
              f"deleted=({d1.json().get('deleted_invoices')},{d2.json().get('deleted_invoices')}) payable={rc3.get('vat_result', {}).get('vat_payable')} source={rc3.get('data_sources', {}).get('invoice', {}).get('source_used')}")

        # ------------------------------------------------------------------ 11.6 独立测算：不绑定预设企业
        rsj = await standalone_calc(client, t_acme, sample_json.name, sample_json.read_bytes())
        sj = rsj.json() if rsj.status_code == 200 else {}
        ss = sj.get("summary", {})
        check("独立测算：不选企业上传 JSON，自动识别开票主体并按发票算税（增值税 141,000，附加标准 16,920）",
              rsj.status_code == 200 and sj.get("mode") == "standalone" and "enterprise_id" not in sj
              and sj.get("identity", {}).get("mode") == "auto_detected"
              and ss.get("invoice_count") == 4 and ss.get("output_tax_total") == 199000
              and ss.get("input_tax_claimed") == 58000 and ss.get("vat_payable") == 141000
              and ss.get("surtax_total") == 16920 and ss.get("total_tax_payable") == 157920,
              f"status={rsj.status_code} identity={sj.get('identity')} summary={ {k: ss.get(k) for k in ('output_tax_total', 'input_tax_claimed', 'vat_payable', 'surtax_total', 'total_tax_payable')} }")
        check("独立测算：企业所得税明确标注仅凭发票无法计算",
              sj.get("cit", {}).get("calculable") is False and "利润表" in sj.get("cit", {}).get("reason", "")
              and ss.get("cit_payable") is None,
              f"cit={sj.get('cit')}")

        rsc = await standalone_calc(client, t_acme, sample_csv.name, sample_csv.read_bytes(), small_low_profit="true", period="2026Q3")
        scj = rsc.json() if rsc.status_code == 200 else {}
        scs = scj.get("summary", {})
        check("独立测算：不选企业上传沪盈 CSV，招待进项 12,000 自动转出，增值税 66,000，减半附加 3,960",
              rsc.status_code == 200 and scj.get("identity", {}).get("mode") == "auto_detected"
              and scj.get("identity", {}).get("name") == "沪盈低税负商贸有限公司"
              and scs.get("entertainment_input_tax") == 12000 and scs.get("input_transfer_out") == 12000
              and scs.get("vat_payable") == 66000 and scs.get("surtax_total") == 3960
              and scs.get("total_tax_payable") == 69960 and scs.get("small_low_profit_applied") is True,
              f"status={rsc.status_code} identity={scj.get('identity')} summary={ {k: scs.get(k) for k in ('input_transfer_out', 'vat_payable', 'surtax_total', 'total_tax_payable')} }")

        no_dir = {"invoices": [{"invoice_no": "ANY-001", "item": "咨询服务", "amount": 10000, "rate": "6%", "tax": 600}]}
        rnd = await standalone_calc(client, t_acme, "no_direction.json", json.dumps(no_dir, ensure_ascii=False).encode("utf-8"))
        check("独立测算：无主体信息且无方向时返回 422 并要求补充方向，不猜测",
              rnd.status_code == 422 and "无法判断" in rnd.json().get("detail", ""),
              f"status={rnd.status_code} detail={rnd.json().get('detail', '')[:80]}")

        rdd = await standalone_calc(client, t_acme, "no_direction.json", json.dumps(no_dir, ensure_ascii=False).encode("utf-8"),
                                    default_direction="output")
        dd = rdd.json().get("summary", {}) if rdd.status_code == 200 else {}
        check("独立测算：任意发票选择“全部按销项”即可算税（销项 600，增值税 600，附加 72）",
              rdd.status_code == 200 and dd.get("output_count") == 1 and dd.get("output_tax_total") == 600
              and dd.get("vat_payable") == 600 and dd.get("surtax_total") == 72 and dd.get("total_tax_payable") == 672,
              f"status={rdd.status_code} summary={ {k: dd.get(k) for k in ('output_tax_total', 'vat_payable', 'surtax_total', 'total_tax_payable')} }")

        custom = {"invoices": [{
            "发票号码": "MY-0001", "购买方": "客户张三", "销售方": "我自己的一家小公司",
            "项目名称": "设计服务", "分类": "服务", "不含税金额": 20000, "税率": "6%", "税额": 1200,
        }]}
        rcu = await standalone_calc(client, t_acme, "my_company.json", json.dumps(custom, ensure_ascii=False).encode("utf-8"),
                                    self_name="我自己的一家小公司")
        cu = rcu.json().get("summary", {}) if rcu.status_code == 200 else {}
        check("独立测算：支持预设之外的公司（填写本企业名称即可判定为销项并算税）",
              rcu.status_code == 200 and rcu.json().get("identity", {}).get("mode") == "provided"
              and cu.get("output_count") == 1 and cu.get("vat_payable") == 1200,
              f"status={rcu.status_code} identity={rcu.json().get('identity')} summary={ {k: cu.get(k) for k in ('output_count', 'vat_payable')} }")

        lst_after = (await client.get("/api/invoices", headers=auth(t_acme), params={"enterprise_id": "ent_acme_001"})).json()
        check("独立测算：不写入企业上传发票数据（企业清单仍为空）",
              lst_after.get("summary", {}).get("invoice_count") == 0 and not lst_after.get("uploads"),
              f"count={lst_after.get('summary', {}).get('invoice_count')} uploads={len(lst_after.get('uploads', []))}")

        # ------------------------------------------------------------------ 12. 通知与 SSE
        notifs = (await client.get("/api/notifications", headers=auth(t_acme))).json()
        notifs_other = await client.get("/api/notifications", headers=auth(t_beta))
        check("审批待办通知落库且按租户隔离（beta 看不到 acme 通知）",
              len(notifs.get("notifications", [])) >= 1 and notifs_other.status_code == 200
              and all(n.get("tenant_id", "tenant_beta") == "tenant_beta" for n in notifs_other.json().get("notifications", [])),
              f"acme={len(notifs.get('notifications', []))} beta={len(notifs_other.json().get('notifications', []))}")
        await asyncio.sleep(0.5)
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        sse_types = {e["event"] for e in events}
        node_events = [e for e in events if e["event"] in ("node_start", "node_end")]
        check("SSE：实时推送节点事件与审批事件",
              "approval_required" in sse_types and "thread_completed" in sse_types and "thread_rejected" in sse_types and len(node_events) > 0,
              f"types={sorted(sse_types)} node_events={len(node_events)}")

    failed = [r for r in RESULTS if not r[0]]
    print(f"\n共 {len(RESULTS)} 项检查，通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
