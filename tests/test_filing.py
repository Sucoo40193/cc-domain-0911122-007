import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from lab.portal import serving
from receivables.primitives import BookError
from receivables.service import Workbench


def browser_available():
    if shutil.which("node") is None:
        return False
    try:
        probe = subprocess.run(
            [
                "node",
                "-e",
                "const {chromium}=require('playwright');"
                "console.log(chromium.executablePath())",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return False
    return probe.returncode == 0 and Path(probe.stdout.strip()).is_file()


BROWSER = browser_available()


def post_invoice(work, ident, party="customer-a", currency="CNY", amount="100.00",
                 issued="2026-09-01", due="2026-10-01"):
    work.ledger.post(dict(id=ident, kind="invoice", party=party, currency=currency,
                          amount=amount, issued=issued, due=due,
                          reference="REF-" + ident))


def post_payment(work, ident, party="customer-a", currency="CNY", amount="10.00",
                 issued="2026-10-05"):
    work.ledger.post(dict(id=ident, kind="payment", party=party, currency=currency,
                          amount=amount, issued=issued, reference="PAY-" + ident))


def seed_customer_a(work):
    post_invoice(work, "a1", amount="120.50")
    post_invoice(work, "a2", currency="USD", amount="80.25")
    post_invoice(work, "a3", currency="JPY", amount="1500")
    post_invoice(work, "a4", amount="60.00")
    post_invoice(work, "a5", amount="10.25")
    work.disputes.open("disp-a4", "a4", "10.00", "2026-10-20", "客户对扣款存在异议")
    return work.statements.freeze("stmt-a", "customer-a", "2026-10-31")


def seed_customer_b(work):
    post_invoice(work, "b1", party="customer-b", amount="200.00")
    post_invoice(work, "b2", party="customer-b", currency="USD", amount="45.50")
    post_invoice(work, "b3", party="customer-b", amount="5.00")
    return work.statements.freeze("stmt-b", "customer-b", "2026-10-31")


class FilingCase(unittest.TestCase):
    def setUp(self):
        self.w = Workbench()
        self.addCleanup(self.w.close)
        self.w.ledger.register_party("customer-a", "客户甲")
        self.w.ledger.register_party("customer-b", "客户乙")

    def test_prepare_builds_application_from_frozen_statement(self):
        statement = seed_customer_a(self.w)
        filing = self.w.filings.prepare("f1", "stmt-a")
        application = filing["application"]
        self.assertEqual(filing["state"], "prepared")
        self.assertEqual(application["party"], "customer-a")
        self.assertEqual(application["cutoff"], "2026-10-31")
        self.assertEqual(application["source_digest"], statement["digest"])
        self.assertTrue(filing["request_id"].startswith("cf-"))
        rows = {row["key"]: row for row in application["rows"]}
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows["a3"]["amount"], "1500")
        self.assertFalse(rows["a1"]["difference"])
        self.assertEqual(rows["a1"]["reason"], "")
        self.assertTrue(rows["a4"]["difference"])
        self.assertIn("异议", rows["a4"]["reason"])
        self.assertEqual(
            filing["totals"], {"CNY": "190.75", "JPY": "1500", "USD": "80.25"}
        )
        self.assertEqual(len(filing["digest"]), 64)
        self.assertEqual(filing["basis"]["statement_digest"], statement["digest"])
        self.assertTrue(filing["basis"]["ledger_drift"]["unchanged"])

    def test_prepare_is_idempotent_and_rejects_conflicts(self):
        seed_customer_a(self.w)
        seed_customer_b(self.w)
        first = self.w.filings.prepare("f1", "stmt-a")
        again = self.w.filings.prepare("f1", "stmt-a")
        self.assertEqual(first["digest"], again["digest"])
        self.assertEqual(len(again["events"]), len(first["events"]))
        with self.assertRaises(BookError):
            self.w.filings.prepare("f1", "stmt-b")
        explicit = self.w.filings.prepare("f2", "stmt-a", request_id="req-fixed-1")
        self.assertEqual(explicit["request_id"], "req-fixed-1")

    def test_prepare_requires_open_rows_and_portal_party(self):
        empty = self.w.statements.freeze("stmt-empty", "customer-b", "2026-10-31")
        self.assertEqual(empty["aging"]["invoices"], [])
        with self.assertRaises(BookError) as caught:
            self.w.filings.prepare("f1", "stmt-empty")
        self.assertEqual(caught.exception.code, "input")
        self.w.ledger.register_party("factory", "合成仪器厂")
        post_invoice(self.w, "x1", party="factory")
        self.w.statements.freeze("stmt-factory", "factory", "2026-10-31")
        with self.assertRaises(BookError):
            self.w.filings.prepare("f2", "stmt-factory")

    def test_confirm_binds_reviewed_digest(self):
        seed_customer_a(self.w)
        filing = self.w.filings.prepare("f1", "stmt-a")
        with self.assertRaises(BookError) as caught:
            self.w.filings.confirm("f1", "0" * 64, "operator")
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(self.w.filings.get("f1")["state"], "prepared")
        with self.assertRaises(BookError) as caught:
            self.w.filings.run("f1", "http://127.0.0.1:1")
        self.assertEqual(caught.exception.code, "state")
        confirmed = self.w.filings.confirm("f1", filing["digest"], "operator")
        self.assertEqual(confirmed["state"], "confirmed")
        self.assertEqual(confirmed["operator"], "operator")
        self.assertEqual(
            self.w.filings.confirm("f1", filing["digest"], "operator")["state"],
            "confirmed",
        )
        with self.assertRaises(BookError):
            self.w.filings.confirm("f1", filing["digest"], "other-operator")

    def test_frozen_input_ignores_later_allocations(self):
        post_invoice(self.w, "a1", amount="100.00")
        post_payment(self.w, "p1", amount="60.00")
        self.w.statements.freeze("stmt-a", "customer-a", "2026-10-31")
        filing = self.w.filings.prepare("f1", "stmt-a")
        self.assertEqual(filing["application"]["rows"][0]["amount"], "100.00")
        self.w.ledger.allocate("alloc-1", "p1", "a1", "60.00", "2026-10-20")
        replay = self.w.filings.prepare("f1", "stmt-a")
        self.assertEqual(replay["digest"], filing["digest"])
        view = self.w.filings.get("f1")
        self.assertEqual(view["application"]["rows"][0]["amount"], "100.00")
        drift = view["basis"]["ledger_drift"]
        self.assertFalse(drift["unchanged"])
        self.assertIn("另开运行", drift["note"])

    def test_dispatch_exposes_filing_actions(self):
        seed_customer_a(self.w)
        prepared = self.w.dispatch(
            {"action": "filing.prepare",
             "arguments": {"filing_id": "f1", "statement_id": "stmt-a"}}
        )
        self.assertEqual(prepared["state"], "prepared")
        view = self.w.dispatch(
            {"action": "filing.get", "arguments": {"filing_id": "f1"}}
        )
        self.assertEqual(view["id"], "f1")
        with self.assertRaises(BookError):
            self.w.dispatch({"action": "filing.run", "arguments": {"wrong": 1}})


@unittest.skipUnless(BROWSER, "需要 node、playwright 与 Chromium")
class BrowserFilingCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.w = Workbench(root / "book.sqlite3")
        self.addCleanup(self.w.close)
        self.url, self.portal = self.enterContext(serving(root / "portal.sqlite3"))
        self.evidence = str(root / "evidence")
        self.w.ledger.register_party("customer-a", "客户甲")
        self.w.ledger.register_party("customer-b", "客户乙")

    def receipts_count(self):
        with sqlite3.connect(self.portal.path) as con:
            return con.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]

    def observations(self, filing_id):
        path = Path(self.evidence) / filing_id / "observations.json"
        return json.loads(path.read_text("utf-8"))

    def evidence_files(self, filing_id, pattern):
        return sorted((Path(self.evidence) / filing_id).glob(pattern))

    def prepare_confirmed(self, filing_id, statement_id, **kwargs):
        filing = self.w.filings.prepare(filing_id, statement_id, **kwargs)
        self.w.filings.confirm(filing_id, filing["digest"], "operator")
        return filing

    def test_run_files_full_flow_with_pagination_and_conditional_fields(self):
        seed_customer_a(self.w)
        filing = self.prepare_confirmed("fa", "stmt-a")
        post_payment(self.w, "p1", amount="30.00")
        self.w.ledger.allocate("alloc-1", "p1", "a1", "30.00", "2026-10-20")
        filed = self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(filed["state"], "filed")
        self.assertTrue(filed["receipt"].startswith("receipt-"))
        self.assertEqual(filed["receipt_digest"], filing["digest"])
        self.assertTrue(filed["statement_association_verified"])
        self.assertEqual(self.receipts_count(), 1)
        # 运行证据：逐页截图、观察记录，且第三页的明细确实填过。
        self.assertGreaterEqual(len(self.evidence_files("fa", "*.png")), 4)
        steps = [entry["step"] for entry in self.observations("fa")]
        self.assertIn(("row_filled"), steps)
        filled = [e for e in self.observations("fa") if e["step"] == "row_filled"]
        self.assertEqual([e["index"] for e in filled], [0, 1, 2, 3, 4])
        self.assertFalse(filed["basis"]["ledger_drift"]["unchanged"])
        self.assertIn("另开运行", filed["basis"]["ledger_drift"]["note"])
        # 重复运行幂等：不产生第二份函证。
        again = self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(again["receipt"], filed["receipt"])
        self.assertEqual(self.receipts_count(), 1)

    def test_login_expiry_recovers_and_continues(self):
        seed_customer_a(self.w)
        self.prepare_confirmed("fa", "stmt-a")
        filed = self.w.filings.run(
            "fa", self.url, self.evidence,
            drill_faults={"expire_sessions_before_submit": True},
        )
        self.assertEqual(filed["state"], "filed")
        steps = [entry["step"] for entry in self.observations("fa")]
        self.assertIn("session_expired", steps)
        self.assertGreaterEqual(steps.count("login"), 2)
        self.assertEqual(self.receipts_count(), 1)

    def test_dropped_response_is_verified_by_query_not_resubmission(self):
        seed_customer_a(self.w)
        filing = self.prepare_confirmed("fa", "stmt-a")
        self.portal.drop_next = True
        pending = self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(pending["state"], "pending_verification")
        self.assertIsNone(pending["receipt"])
        with self.assertRaises(BookError) as caught:
            self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(caught.exception.code, "state")
        self.assertEqual(self.receipts_count(), 1)
        filed = self.w.filings.query("fa", self.url, self.evidence)
        self.assertEqual(filed["state"], "filed")
        self.assertEqual(filed["receipt_digest"], filing["digest"])
        self.assertTrue(filed["statement_association_verified"])
        self.assertEqual(self.receipts_count(), 1)
        again = self.w.filings.resume("fa", self.url, self.evidence)
        self.assertEqual(again["receipt"], filed["receipt"])
        self.assertEqual(self.receipts_count(), 1)

    def test_receipt_of_another_application_halts(self):
        seed_customer_a(self.w)
        self.portal.save(
            {
                "request_id": "req-shared",
                "party": "customer-a",
                "cutoff": "2026-10-31",
                "source_digest": "0" * 64,
                "rows": [
                    {"key": "other", "currency": "CNY", "amount": "1.00",
                     "difference": False, "reason": ""}
                ],
            }
        )
        self.prepare_confirmed("fa", "stmt-a", request_id="req-shared")
        rejected = self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(rejected["state"], "failed")
        halted = self.w.filings.query("fa", self.url, self.evidence)
        self.assertEqual(halted["state"], "halted")
        self.assertIsNone(halted["receipt"])
        self.assertFalse(halted["statement_association_verified"])
        with self.assertRaises(BookError) as caught:
            self.w.filings.run("fa", self.url, self.evidence)
        self.assertEqual(caught.exception.code, "state")

    def test_two_customers_have_isolated_state_and_receipts(self):
        seed_customer_a(self.w)
        seed_customer_b(self.w)
        self.prepare_confirmed("fa", "stmt-a")
        self.prepare_confirmed("fb", "stmt-b")
        filed_a = self.w.filings.run("fa", self.url, self.evidence)
        filed_b = self.w.filings.run("fb", self.url, self.evidence)
        self.assertEqual(filed_a["state"], "filed")
        self.assertEqual(filed_b["state"], "filed")
        self.assertNotEqual(filed_a["receipt"], filed_b["receipt"])
        self.assertEqual(self.receipts_count(), 2)
        self.assertTrue((Path(self.evidence) / "fa").is_dir())
        self.assertTrue((Path(self.evidence) / "fb").is_dir())
        self.assertTrue(self.w.filings.get("fa")["statement_association_verified"])
        self.assertTrue(self.w.filings.get("fb")["statement_association_verified"])

    def test_resume_continues_from_confirmed_and_pending_states(self):
        seed_customer_a(self.w)
        seed_customer_b(self.w)
        self.prepare_confirmed("fa", "stmt-a")
        self.prepare_confirmed("fb", "stmt-b")
        filed_a = self.w.filings.resume("fa", self.url, self.evidence)
        self.assertEqual(filed_a["state"], "filed")
        self.portal.drop_next = True
        pending = self.w.filings.run("fb", self.url, self.evidence)
        self.assertEqual(pending["state"], "pending_verification")
        filed_b = self.w.filings.resume("fb", self.url, self.evidence)
        self.assertEqual(filed_b["state"], "filed")
        self.assertNotEqual(filed_a["receipt"], filed_b["receipt"])
        self.assertEqual(self.receipts_count(), 2)
