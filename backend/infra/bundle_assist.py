"""Local evidence and consent boundary for on-demand text grouping."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
import json

from backend.core.bundler import (by_role, duplicate_payment_warnings, group_plans, order_numbers,
                                  payment_groups, transaction_fingerprint, transaction_payment, transport_evidence)
from backend.core.matcher import completeness, in_invoice_window, invoice_index, merchant_key, reference_pair
from backend.core.models import ExpenseItem
from . import bundles
from .db import source_from_row
from .ocr.llm_vision import VisionError


# Only constants from these vocabularies may leave the device. An arbitrary model
# number in an OCR title is indistinguishable from a name, invoice or order ID.
PLATFORMS = ("微信", "支付宝", "京东", "淘宝", "天猫", "拼多多", "美团", "滴滴", "高德")
PRODUCTS = ("打印纸", "墨盒", "硒鼓", "文件夹", "收纳盒", "支架", "电池", "数据线", "打印",
            "复印", "装订", "办公用品", "实验耗材", "交通", "车费", "充值", "A4", "A3")
REASONS = {"amount": "金额关联", "merchant": "商户关联", "category": "品类关联",
           "date": "日期关联", "invoice_total": "多笔实付与票面接近"}


def fingerprint(value):
    return sha256(repr(value).encode()).hexdigest()


def rejected_materials(db, groups):
    excluded = {digest for pair in bundles.rejections(db) for digest in pair}
    excluded.update(r[0] for r in db.execute("SELECT sha256 FROM bundle_group_members_rejected"))
    legacy = {r[0] for r in db.execute("""SELECT group_key FROM bundle_group_rejections
              EXCEPT SELECT group_key FROM bundle_group_members_rejected""")}
    if legacy:
        # Earlier versions kept only a group hash. Recover every matching set,
        # including alternatives for an ambiguous invoice.
        def recover(kind, parts):
            key = bundles.Proposal(kind, parts).group_key()
            if key in legacy:
                excluded.update(f.sha256 for t in parts for f in t.files)
                legacy.remove(key)

        def visit(parts):
            recover("multi_order", parts)
            return False

        for kind, parts, _ in group_plans(groups, include_order_group=visit):
            recover(kind, parts)
        if legacy:
            # An edit removed the evidence needed to identify a historic refusal.
            excluded.update(f.sha256 for t in groups for f in t.files)
    return excluded


@dataclass
class Candidates:
    transactions: dict
    versions: dict
    owner_sizes: dict
    ignored: set
    transport: set

    @classmethod
    def read(cls, db):
        groups = bundles.transactions(db)
        excluded = rejected_materials(db, groups)
        excluded.update(r[0] for r in db.execute("SELECT sha256 FROM attachments GROUP BY sha256 HAVING count(*)>1"))
        excluded.update(r[0] for r in db.execute("SELECT sha256 FROM recognition_jobs WHERE status IN ('queued','running')"))
        covered = {t for _, t, _ in bundles.covered_payments(db)}
        warned = duplicate_payment_warnings(groups)
        conflicts = {n for n, r in invoice_index(source_from_row(row) for row in db.execute(
            "SELECT * FROM sources WHERE role='invoice'")).items() if r["conflict"]}
        owners = defaultdict(list)
        for t in groups:
            owners[t.expense_id].append(t)
        protected = bundles.protected_owners(db) | bundles.shared_files(db).keys()
        selected, versions, transport = {}, {}, set()
        for row in db.execute("SELECT * FROM expenses WHERE NOT sealed ORDER BY id"):
            if row["id"] in protected:
                continue
            parts = owners[row["id"]]
            files = [f for t in parts for f in t.files]
            if row["category"] == "transport" or transport_evidence(files):
                transport.add(row["id"])
            if len(parts) > 1 and any(f.role == "itinerary" for f in files):
                continue
            if not files or any(f.sha256 in excluded or f.status != "parsed" or f.role_review_required
                                or f.role == "other" or f.payment_exceptions for f in files):
                continue
            if any(t.id in warned or t.id in covered or t.allocations for t in parts):
                continue
            status = completeness(ExpenseItem(**dict(row)), files, conflicts)
            if status["conflicts"] or not (set(status["missing"]) & {"payment", "detail", "invoice", "itinerary", "invoice_coverage"}
                                           or not status["payment_confirmed"] and not any(f.role == "payment" for f in files)):
                continue
            if any(f.role == "payment" and not f.valid_paid_amount or f.role == "invoice" and not f.invoice for f in files):
                continue
            owner_version = fingerprint((tuple(row), [transaction_fingerprint(t) for t in parts]))
            for t in parts:
                selected[t.id] = t
                versions[t.id] = owner_version
        ignored = set(map(tuple, db.execute("SELECT expense_id,sha256 FROM ignored_candidates")))
        return cls(selected, versions, {owner: len(parts) for owner, parts in owners.items()}, ignored, transport)

    def projection(self):
        aliases, rows, merchants = {}, [], {}
        for index, tx in enumerate(self.transactions.values(), 1):
            alias = f"T{index}"
            aliases[alias] = tx.id
            names = sorted({key for f in tx.files if (key := merchant_key(f.merchant))})
            titles = " ".join(f.item_title or "" for f in tx.files)
            platforms = " ".join(f.provider or "" for f in tx.files) + " " + titles
            summary = tx.summary()
            rows.append(dict(id=alias, roles=summary["roles"], paid_cents=summary["paid_cents"],
                             invoice_cents=summary["invoice_cents"],
                             detail_cents=sorted({f.amount_cents for f in by_role(tx, "detail") if f.amount_cents is not None}),
                             dates=sorted({d.isoformat() for f in tx.files for d in
                                           (f.event_date, f.invoice.issue_date if f.invoice else None) if d}),
                             merchants=[merchants.setdefault(key, f"M{len(merchants)+1}") for key in names],
                             platforms=[word for word in PLATFORMS if word in platforms],
                             products=[word for word in PRODUCTS if word in titles]))
        return aliases, json.dumps(rows, ensure_ascii=False, separators=(",", ":"))

    def validate(self, reply, aliases):
        invalid = "大模型归集响应未通过本地校验，请核对本地建议或重新分析"
        if not isinstance(reply, dict) or reply.keys() != {"groups"} or not isinstance(reply["groups"], list):
            raise VisionError(invalid)
        accepted = {}
        for group in reply["groups"]:
            if not isinstance(group, dict) or group.keys() != {"kind", "ids", "reason"}:
                continue
            kind, ids, reason = group["kind"], group["ids"], group["reason"]
            if (kind not in ("bind", "multi_invoice") or not isinstance(reason, str) or reason not in REASONS
                    or not isinstance(ids, list) or not all(isinstance(i, str) and i in aliases for i in ids)):
                continue
            plan = self.proposal(kind, [aliases[i] for i in ids], reason)
            if plan:
                accepted.setdefault(plan.key, group)
        if reply["groups"] and not accepted:
            raise VisionError(invalid)
        return list(accepted.values())

    def proposal(self, kind, ids, reason):
        if len(ids) < 2 or len(ids) != len(set(ids)) or not all(i in self.transactions for i in ids):
            return None
        parts = [self.transactions[i] for i in sorted(ids)]
        if any((a.expense_id, h) in self.ignored for a in parts for b in parts if a.expense_id != b.expense_id for h in b.hashes):
            return None
        files = [f for t in parts for f in t.files]
        pays = [f for f in files if f.role == "payment"]
        bills = invoice_index(files)
        if any(b["conflict"] for b in bills.values()):
            return None
        paid, warnings = transaction_payment(files, {})
        if warnings or paid is not None and paid > 999_999_999_999:
            return None
        face = sum(b["amount_cents"] for b in bills.values()) if bills else None
        delta = face - paid if face is not None and paid is not None else None
        if len({f.sha256 for f in files if f.role == "itinerary"}) > 1:
            return None
        if kind == "bind":
            if len(parts) != 2:
                return None
            a, b = parts
            roles = lambda t: {f.role for f in t.files}
            orders = lambda t: {key for label, key in t.keys if label == "order"}
            if roles(a) & roles(b) or (orders(a) and orders(b) and orders(a).isdisjoint(orders(b))):
                return None
            pairs = [(x, y) for x in a.files for y in b.files]
            if not any(reference_pair(x, y) is not None for x, y in pairs) and not a.keys & b.keys:
                return None
            if delta is not None and not 0 <= delta <= min(100, face // 20):
                return None
        else:
            if any(self.owner_sizes[t.expense_id] != 1 for t in parts):
                return None
            pay_parts = [t for t in parts if by_role(t, "payment")]
            if len(pay_parts) < 2 or len(list(payment_groups(pays))) != len(pay_parts):
                return None
            # A common debit/order across two transactions can never fund two rows.
            if any(a.keys & b.keys for a, b in combinations(pay_parts, 2)):
                return None
            if kind == "multi_invoice" and all(t.expense_id not in self.transport for t in parts):
                invoices = [f for f in files if f.role == "invoice"]
                if (len(invoices) != 1 or delta is None or not 0 <= delta <= min(500, face // 20)
                        or any(f.role == "itinerary" for f in files)
                        or not all(in_invoice_window(p.event_date, invoices[0]) for p in pays)):
                    return None
            else:
                return None
        info = dict(source="llm", evidence=[REASONS[reason]], missing=[], paid_cents=paid, invoice_cents=face)
        if delta is not None:
            info["delta_cents"] = delta
        elif kind == "bind" and paid is not None:
            amounts = {f.amount_cents for f in files if f.role == "detail" and f.amount_cents is not None}
            if len(amounts) == 1:
                info["delta_cents"] = amounts.pop() - paid
        key = fingerprint(("llm", kind, [(t.id, self.versions[t.id]) for t in parts]))
        return bundles.Proposal(kind, parts, key, info)
