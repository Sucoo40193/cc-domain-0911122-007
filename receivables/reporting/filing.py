"""客户函证门户填报：冻结对账 → 浏览器填报 → 回执关联。

每次运行绑定客户、截止日与冻结数据摘要，操作者查看待填内容后确认开始。
提交结果不明时进入待核实，必须经门户查询页核对原申请号；只有确认不存在
且仍允许提交时才重试。回执摘要与冻结内容不一致，或回执属于另一申请时停住。
"""
import json
import subprocess
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from ..primitives import (
    BookError,
    canonical,
    decode,
    display,
    error,
    identifier,
    integer,
)

DDL = """
CREATE TABLE IF NOT EXISTS filing_runs(id TEXT PRIMARY KEY,statement TEXT NOT NULL,
 request_id TEXT NOT NULL,party TEXT NOT NULL,cutoff TEXT NOT NULL,source_digest TEXT NOT NULL,
 payload TEXT NOT NULL,digest TEXT NOT NULL,totals TEXT NOT NULL,basis TEXT NOT NULL,
 state TEXT NOT NULL,operator TEXT,receipt TEXT,receipt_digest TEXT,revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS filing_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 filing TEXT NOT NULL,kind TEXT NOT NULL,at TEXT NOT NULL,payload TEXT NOT NULL);
"""

# 本地合成门户的契约见 docs/来源协议.md。
PORTAL_PARTIES = ("customer-a", "customer-b")
PORTAL_DIGITS = {"CNY": 2, "USD": 2, "JPY": 0}
DRIVER = Path(__file__).resolve().parents[2] / "lab" / "portal-filler.cjs"
REASON_LIMIT = 500
DRILL_FAULTS = {"expire_sessions_before_submit"}


def portal_digest(application):
    """与门户服务端一致的申请摘要：sha256(排序键紧凑 JSON 的 UTF-8)。"""
    raw = json.dumps(
        application, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256(raw.encode()).hexdigest()


class PortalFilings:
    def __init__(self, database, statements):
        self.db = database
        self.statements = statements
        self.db.connection.executescript(DDL)

    # ---------- 内部工具 ----------

    def _row(self, filing_id):
        row = self.db.one("SELECT * FROM filing_runs WHERE id=?", (filing_id,))
        if row is None:
            error("missing", "portal filing not found")
        return row

    def _event(self, filing_id, kind, payload):
        at = datetime.now(timezone.utc).isoformat()
        self.db.connection.execute(
            "INSERT INTO filing_events(filing,kind,at,payload) VALUES(?,?,?,?)",
            (filing_id, kind, at, canonical(payload)),
        )

    def _transition(self, filing_id, state, **fields):
        sets = ["state=?", "revision=revision+1"]
        args = [state]
        for key, value in fields.items():
            sets.append(key + "=?")
            args.append(value)
        args.append(filing_id)
        self.db.connection.execute(
            "UPDATE filing_runs SET " + ",".join(sets) + " WHERE id=?", args
        )

    def _halt(self, filing_id, reason, detail):
        self._transition(filing_id, "halted")
        self._event(filing_id, "halted", {"reason": reason, "detail": detail})
        self.db.audit("filing_halted", filing_id, {"reason": reason})

    def _drift(self, row):
        compare = self.statements.compare(row["statement"])
        return {
            "unchanged": compare["unchanged"],
            "invoice_changes": len(compare["invoice_changes"]),
            "unapplied_changed": compare["unapplied_changed"],
            "note": (
                "账务与冻结口径一致"
                if compare["unchanged"]
                else "冻结后账务已变动，本次仍按已确认的冻结输入填报；新数据需另开运行"
            ),
        }

    @staticmethod
    def _portal_url(portal_url):
        parts = urlsplit(portal_url if isinstance(portal_url, str) else "")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            error("input", "portal url must be absolute http(s)")
        if parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            error("input", "confirmation portal automation is loopback only")
        return parts.scheme + "://" + parts.netloc

    @staticmethod
    def _evidence_dir(evidence_dir, filing_id):
        root = Path(evidence_dir) if evidence_dir else Path("var") / "filing-evidence"
        target = root / filing_id
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    # ---------- 待填内容 ----------

    def _application(self, statement, request_id):
        cutoff = statement["cutoff"]
        reasons = {}
        for row in self.db.rows(
            "SELECT invoice,reason FROM disputes WHERE opened<=? "
            "AND (closed IS NULL OR closed>?) ORDER BY opened,id",
            (cutoff, cutoff),
        ):
            text = row["reason"].strip()
            if text:
                reasons.setdefault(row["invoice"], []).append(text)
        rows = []
        for invoice in statement["aging"]["invoices"]:
            disputed = invoice["disputed_minor"] > 0
            reason = "；".join(reasons.get(invoice["id"], []))
            if disputed and not reason:
                reason = "冻结对账争议金额 %s %s，详见账务争议记录" % (
                    display(invoice["disputed_minor"], invoice["currency"]),
                    invoice["currency"],
                )
            rows.append(
                {
                    "key": invoice["id"],
                    "currency": invoice["currency"],
                    "amount": invoice["open"],
                    "difference": disputed,
                    "reason": reason[:REASON_LIMIT] if disputed else "",
                }
            )
        return {
            "request_id": request_id,
            "party": statement["party"]["id"],
            "cutoff": cutoff,
            "source_digest": statement["digest"],
            "rows": rows,
        }

    @staticmethod
    def _validate(application):
        if application["party"] not in PORTAL_PARTIES:
            error(
                "input",
                "party is not served by the local confirmation portal",
                party=application["party"],
            )
        if not application["rows"]:
            error("input", "frozen statement has no open rows to file")
        seen = set()
        for row in application["rows"]:
            if row["key"] in seen:
                error("input", "duplicate portal row", key=row["key"])
            seen.add(row["key"])
            digits = PORTAL_DIGITS.get(row["currency"])
            if digits is None:
                error(
                    "input",
                    "currency is not accepted by the portal",
                    currency=row["currency"],
                )
            try:
                value = Decimal(row["amount"])
            except InvalidOperation:
                error("input", "invalid portal amount", amount=row["amount"])
            if not value.is_finite() or value < 0 or value.as_tuple().exponent < -digits:
                error("precision", "amount exceeds portal currency precision")
            if row["difference"] and not row["reason"].strip():
                error("input", "difference reason is required", key=row["key"])

    @staticmethod
    def _totals(rows):
        sums = {}
        for row in rows:
            minor = int(Decimal(row["amount"]) * 10 ** PORTAL_DIGITS[row["currency"]])
            sums[row["currency"]] = sums.get(row["currency"], 0) + minor
        return {code: display(sums[code], code) for code in sorted(sums)}

    # ---------- 入口 ----------

    def prepare(self, filing_id, statement_id, request_id=None):
        identifier(filing_id)
        statement = self.statements.get(statement_id)
        if request_id is None:
            request_id = "cf-" + statement["digest"][:28]
        identifier(request_id)
        application = self._application(statement, request_id)
        self._validate(application)
        totals = self._totals(application["rows"])
        content = portal_digest(application)
        basis = {
            "mode": "frozen_statement",
            "statement": statement_id,
            "statement_digest": statement["digest"],
            "party": statement["party"]["id"],
            "cutoff": statement["cutoff"],
            "note": "按冻结对账数据填报；冻结后账务变动不改变已确认输入，新数据需另开运行",
        }
        with self.db.transaction():
            old = self.db.one("SELECT * FROM filing_runs WHERE id=?", (filing_id,))
            if old:
                if old["digest"] != content or old["statement"] != statement_id:
                    error("conflict", "filing identity differs")
                return self.get(filing_id)
            self.db.connection.execute(
                "INSERT INTO filing_runs VALUES(?,?,?,?,?,?,?,?,?,?,'prepared',NULL,NULL,NULL,1)",
                (
                    filing_id,
                    statement_id,
                    request_id,
                    statement["party"]["id"],
                    statement["cutoff"],
                    statement["digest"],
                    canonical(application),
                    content,
                    canonical(totals),
                    canonical(basis),
                ),
            )
            self._event(
                filing_id, "prepared", {"application": application, "totals": totals}
            )
            self.db.audit(
                "filing_prepared",
                filing_id,
                {
                    "statement": statement_id,
                    "request_id": request_id,
                    "digest": content,
                },
            )
        return self.get(filing_id)

    def confirm(self, filing_id, expected_digest, operator):
        identifier(operator)
        if not isinstance(expected_digest, str) or len(expected_digest) != 64:
            error("input", "expected digest must be the reviewed filing digest")
        with self.db.transaction():
            row = self._row(filing_id)
            if (
                row["state"] == "confirmed"
                and row["digest"] == expected_digest
                and row["operator"] == operator
            ):
                return self.get(filing_id)
            if row["state"] != "prepared":
                error("state", "filing is not awaiting operator confirmation")
            if row["digest"] != expected_digest:
                error("conflict", "filing content changed since operator review")
            self._transition(filing_id, "confirmed", operator=operator)
            self._event(
                filing_id, "confirmed", {"operator": operator, "digest": expected_digest}
            )
            self.db.audit(
                "filing_confirmed",
                filing_id,
                {"operator": operator, "digest": expected_digest},
            )
        return self.get(filing_id)

    def run(
        self,
        filing_id,
        portal_url,
        evidence_dir=None,
        timeout_seconds=180,
        drill_faults=None,
    ):
        integer(timeout_seconds, 10, 3600)
        row = self._row(filing_id)
        if row["state"] == "filed":
            return self.get(filing_id)
        if row["state"] == "pending_verification":
            error(
                "state",
                "submission outcome unknown; query the portal for the original "
                "request before any retry",
            )
        if row["state"] == "halted":
            error("state", "filing is halted and needs manual handling")
        if row["state"] == "prepared":
            error("state", "operator confirmation is required before running")
        job = {
            "mode": "submit",
            "url": self._portal_url(portal_url),
            "application": decode(row["payload"]),
            "expected_totals": decode(row["totals"]),
            "expected_digest": row["digest"],
            "evidence_dir": self._evidence_dir(evidence_dir, filing_id),
        }
        if drill_faults:
            unknown = set(drill_faults) - DRILL_FAULTS
            if unknown:
                error("input", "unknown drill fault", faults=sorted(unknown))
            job["faults"] = {
                key: True for key in sorted(DRILL_FAULTS) if drill_faults.get(key)
            }
        drift = self._drift(row)
        try:
            result = self._execute(job, timeout_seconds)
        except BookError as exc:
            if exc.code == "browser" and exc.details.get("started"):
                # 浏览器可能已点击提交但结果不明：按待核实处理，绝不直接重试。
                with self.db.transaction():
                    self._transition(filing_id, "pending_verification")
                    self._event(
                        filing_id,
                        "driver_failed_unknown",
                        {"error": exc.as_dict(), "drift": drift},
                    )
                    self.db.audit(
                        "filing_submit_unknown",
                        filing_id,
                        {"request_id": row["request_id"], "cause": "driver"},
                    )
                return self.get(filing_id)
            raise
        outcome = result.get("outcome")
        with self.db.transaction():
            self._event(filing_id, "browser_submit", {"result": result, "drift": drift})
            if outcome == "submitted":
                receipt = result.get("receipt") or ""
                returned = result.get("digest") or ""
                if not receipt.startswith("receipt-") or returned != row["digest"]:
                    self._halt(
                        filing_id,
                        "portal receipt differs from the filed frozen content",
                        {"receipt": receipt, "returned_digest": returned},
                    )
                else:
                    self._transition(
                        filing_id, "filed", receipt=receipt, receipt_digest=returned
                    )
                    self._event(
                        filing_id,
                        "receipt_bound",
                        {"receipt": receipt, "digest": returned, "via": "submit"},
                    )
                    self.db.audit(
                        "filing_receipt_bound",
                        filing_id,
                        {
                            "statement": row["statement"],
                            "statement_digest": row["source_digest"],
                            "receipt": receipt,
                            "receipt_digest": returned,
                            "via": "submit",
                        },
                    )
            elif outcome == "unknown":
                self._transition(filing_id, "pending_verification")
                self._event(
                    filing_id,
                    "submit_outcome_unknown",
                    {"result_text": result.get("result_text"), "drift": drift},
                )
                self.db.audit(
                    "filing_submit_unknown",
                    filing_id,
                    {"request_id": row["request_id"]},
                )
            elif outcome in ("rejected", "review_failed", "preview_mismatch", "totals_mismatch"):
                self._transition(filing_id, "failed")
                self._event(
                    filing_id,
                    "submit_failed",
                    {"outcome": outcome, "result": result, "drift": drift},
                )
                self.db.audit("filing_failed", filing_id, {"outcome": outcome})
            else:
                error("browser", "portal driver returned unknown outcome", outcome=outcome)
        return self.get(filing_id)

    def query(self, filing_id, portal_url, evidence_dir=None, timeout_seconds=120):
        integer(timeout_seconds, 10, 3600)
        row = self._row(filing_id)
        if row["state"] == "prepared":
            error("state", "nothing has been submitted for this filing")
        job = {
            "mode": "lookup",
            "url": self._portal_url(portal_url),
            "request_id": row["request_id"],
            "evidence_dir": self._evidence_dir(evidence_dir, filing_id),
        }
        result = self._execute(job, timeout_seconds)
        lookup = result.get("lookup")
        if result.get("outcome") != "lookup" or not isinstance(lookup, dict):
            error("browser", "portal driver returned malformed lookup")
        with self.db.transaction():
            self._event(filing_id, "portal_lookup", lookup)
            if lookup.get("exists"):
                receipt = lookup.get("receipt") or ""
                returned = lookup.get("digest")
                if returned != row["digest"] or lookup.get("payload") != decode(
                    row["payload"]
                ):
                    self._halt(
                        filing_id,
                        "portal receipt belongs to another application",
                        {
                            "request_id": row["request_id"],
                            "returned_digest": returned,
                        },
                    )
                elif row["state"] == "filed" and row["receipt"] == receipt:
                    pass  # 重复核对：回执未变，事件已记录。
                else:
                    self._transition(
                        filing_id, "filed", receipt=receipt, receipt_digest=returned
                    )
                    self._event(
                        filing_id,
                        "receipt_bound",
                        {"receipt": receipt, "digest": returned, "via": "portal_query"},
                    )
                    self.db.audit(
                        "filing_receipt_bound",
                        filing_id,
                        {
                            "statement": row["statement"],
                            "statement_digest": row["source_digest"],
                            "receipt": receipt,
                            "receipt_digest": returned,
                            "via": "portal_query",
                        },
                    )
            elif lookup.get("can_submit"):
                # 门户确认原申请不存在且仍允许提交，才回到可重试状态。
                if row["state"] == "pending_verification":
                    self._transition(filing_id, "confirmed")
                self._event(
                    filing_id, "absence_verified", {"request_id": row["request_id"]}
                )
                self.db.audit(
                    "filing_absence_verified",
                    filing_id,
                    {"request_id": row["request_id"]},
                )
            else:
                self._halt(
                    filing_id,
                    "portal has no receipt and denies submission",
                    lookup,
                )
        return self.get(filing_id)

    def resume(self, filing_id, portal_url, evidence_dir=None, timeout_seconds=180):
        row = self._row(filing_id)
        if row["state"] == "filed":
            return self.get(filing_id)
        if row["state"] == "pending_verification":
            return self.query(filing_id, portal_url, evidence_dir, timeout_seconds)
        if row["state"] in ("confirmed", "failed"):
            return self.run(filing_id, portal_url, evidence_dir, timeout_seconds)
        if row["state"] == "prepared":
            error("state", "operator confirmation is required before running")
        error("state", "filing is halted and needs manual handling")

    def get(self, filing_id):
        row = self._row(filing_id)
        statement = self.statements.get(row["statement"])
        basis = decode(row["basis"])
        basis["ledger_drift"] = self._drift(row)
        events = [
            {
                "sequence": event["sequence"],
                "kind": event["kind"],
                "at": event["at"],
                "payload": decode(event["payload"]),
            }
            for event in self.db.rows(
                "SELECT * FROM filing_events WHERE filing=? ORDER BY sequence",
                (filing_id,),
            )
        ]
        bound = (
            row["state"] == "filed"
            and row["receipt"] is not None
            and row["receipt_digest"] == row["digest"]
            and statement["digest"] == row["source_digest"]
        )
        return {
            "id": row["id"],
            "statement": row["statement"],
            "request_id": row["request_id"],
            "party": row["party"],
            "cutoff": row["cutoff"],
            "source_digest": row["source_digest"],
            "digest": row["digest"],
            "state": row["state"],
            "operator": row["operator"],
            "receipt": row["receipt"],
            "receipt_digest": row["receipt_digest"],
            "application": decode(row["payload"]),
            "totals": decode(row["totals"]),
            "basis": basis,
            "events": events,
            "statement_association_verified": bound,
        }

    # ---------- 浏览器驱动 ----------

    def _execute(self, job, timeout_seconds):
        if not DRIVER.is_file():
            error("browser", "portal driver is missing", driver=str(DRIVER))
        evidence = Path(job["evidence_dir"])
        sequence = len(list(evidence.glob("*-job.json"))) + 1
        stem = "%s-%d" % (job["mode"], sequence)
        job_path = evidence / (stem + "-job.json")
        job_path.write_text(json.dumps(job, ensure_ascii=False, indent=1), "utf-8")
        try:
            proc = subprocess.run(
                ["node", str(DRIVER), str(job_path)],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except FileNotFoundError:
            error("browser", "node runtime is required for portal automation")
        except subprocess.TimeoutExpired:
            error(
                "browser",
                "portal driver timed out",
                started=True,
                timeout=timeout_seconds,
            )
        (evidence / (stem + "-stdout.txt")).write_text(proc.stdout or "", "utf-8")
        (evidence / (stem + "-stderr.txt")).write_text(proc.stderr or "", "utf-8")
        if proc.returncode != 0:
            error(
                "browser",
                "portal driver failed",
                started=True,
                stderr=(proc.stderr or "")[-1500:],
            )
        try:
            return json.loads(proc.stdout)
        except ValueError:
            error(
                "browser",
                "portal driver returned malformed output",
                started=True,
                output=(proc.stdout or "")[-1500:],
            )
