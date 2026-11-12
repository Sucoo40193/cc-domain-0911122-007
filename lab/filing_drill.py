"""真实浏览器演练：冻结对账 → 门户填报 → 故障恢复 → 回执关联。

演练内容：条件字段（差异必填说明）、明细分页、登录过期恢复、提交后响应丢失。
业务填报与查询只通过门户页面完成；/control 仅用于注入演练故障。
运行：python3 -m lab.filing_drill
"""
import json
import tempfile
import urllib.request
from pathlib import Path

from receivables.primitives import BookError
from receivables.service import Workbench
from .portal import serving

EVIDENCE_ROOT = Path("var") / "filing-drill-evidence"


def control(url, **flags):
    request = urllib.request.Request(
        url + "/control",
        data=json.dumps(flags).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def show(title, payload):
    print("== " + title, flush=True)
    print(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True), flush=True)


def post(work, ident, kind, party, currency, amount, issued, due=None):
    row = dict(id=ident, kind=kind, party=party, currency=currency,
               amount=amount, issued=issued, reference="DRILL-" + ident)
    if due:
        row["due"] = due
    work.ledger.post(row)


def main():
    with tempfile.TemporaryDirectory() as folder:
        book = Path(folder) / "book.sqlite3"
        with Workbench(book) as work, serving(Path(folder) / "portal.sqlite3") as (url, portal):
            work.ledger.register_party("customer-a", "客户甲")
            work.ledger.register_party("customer-b", "客户乙")
            for ident, currency, amount in [
                ("a-inv-1", "CNY", "120.50"),
                ("a-inv-2", "USD", "80.25"),
                ("a-inv-3", "JPY", "1500"),
                ("a-inv-4", "CNY", "60.00"),
                ("a-inv-5", "CNY", "10.25"),
            ]:
                post(work, ident, "invoice", "customer-a", currency, amount,
                     "2026-09-01", "2026-10-01")
            for ident, currency, amount in [
                ("b-inv-1", "CNY", "200.00"),
                ("b-inv-2", "USD", "45.50"),
                ("b-inv-3", "CNY", "5.00"),
            ]:
                post(work, ident, "invoice", "customer-b", currency, amount,
                     "2026-09-01", "2026-10-01")
            work.disputes.open("disp-a4", "a-inv-4", "10.00", "2026-10-20",
                               "客户对扣款存在异议")
            work.statements.freeze("stmt-a", "customer-a", "2026-10-31")
            work.statements.freeze("stmt-b", "customer-b", "2026-10-31")
            evidence = str(EVIDENCE_ROOT)

            print("== 客户甲：分页、条件字段、登录过期恢复", flush=True)
            filing = work.filings.prepare("drill-a", "stmt-a")
            show("待填内容（操作者查看后确认开始）", filing["application"])
            work.filings.confirm("drill-a", filing["digest"], "operator")
            # 冻结后账务出现新分配：已确认的冻结输入保持原样。
            post(work, "a-pay-1", "payment", "customer-a", "CNY", "30.00", "2026-10-05")
            work.ledger.allocate("alloc-a1", "a-pay-1", "a-inv-1", "30.00", "2026-10-20")
            filed_a = work.filings.run(
                "drill-a", url, evidence,
                drill_faults={"expire_sessions_before_submit": True},
            )
            show("填报结果（登录过期已重新登录继续）", {
                "state": filed_a["state"],
                "receipt": filed_a["receipt"],
                "receipt_digest": filed_a["receipt_digest"],
                "口径": filed_a["basis"]["ledger_drift"],
            })
            assert filed_a["state"] == "filed"

            print("== 客户乙：提交后响应丢失，按待核实处理", flush=True)
            filing_b = work.filings.prepare("drill-b", "stmt-b")
            work.filings.confirm("drill-b", filing_b["digest"], "operator")
            control(url, drop_next=True)
            pending = work.filings.run("drill-b", url, evidence)
            show("提交结果不明，进入待核实", {"state": pending["state"]})
            assert pending["state"] == "pending_verification"
            try:
                work.filings.run("drill-b", url, evidence)
            except BookError as exc:
                print("结果不明时禁止直接重复提交：", exc, flush=True)
            else:
                raise AssertionError("pending_verification 状态下不应允许直接重跑")
            verified = work.filings.resume("drill-b", url, evidence)
            show("经门户查询页核对原申请号后关联回执", {
                "state": verified["state"],
                "receipt": verified["receipt"],
            })
            assert verified["state"] == "filed"

            print("== 查询入口复核客户甲回执", flush=True)
            rechecked = work.filings.query("drill-a", url, evidence)
            assert rechecked["state"] == "filed"

            print("== 回执与冻结对账数据的关联", flush=True)
            for filing_id in ("drill-a", "drill-b"):
                view = work.filings.get(filing_id)
                show(filing_id, {
                    "statement": view["statement"],
                    "statement_digest": view["source_digest"],
                    "receipt": view["receipt"],
                    "receipt_digest": view["receipt_digest"],
                    "statement_association_verified": view["statement_association_verified"],
                })
                assert view["statement_association_verified"]
            receipts = {
                "drill-a": portal.lookup(filed_a["request_id"]),
                "drill-b": portal.lookup(verified["request_id"]),
            }
            assert all(item["exists"] for item in receipts.values())
            assert filed_a["receipt"] != verified["receipt"]
            files = sorted(p.name for p in Path(evidence).rglob("*") if p.is_file())
            show("运行证据", {"目录": evidence, "文件数": len(files), "样例": files[:6]})
            print("演练完成：回执已关联到冻结对账数据，无重复函证。", flush=True)


if __name__ == "__main__":
    main()
