"""SQLite operations on the transaction graph. Callers own the write transaction."""
from collections import defaultdict
from hashlib import sha256
from itertools import combinations, product
from dataclasses import dataclass, field
from uuid import uuid4
import json

from backend.core.bundler import (Transaction, by_role, candidate_pairs, denied, duplicate_payment_warnings,
                                  group_plans, order_numbers, pair_evidence, payment_groups, relation, statement_for, strong_keys, transaction_fingerprint)
from backend.core.matcher import completeness, invoice_index, reference_pair, trip_matches
from backend.core.models import ExpenseItem
from .db import expense, source, source_from_row


class StateConflict(Exception):
    pass


def editable(db, item_id):
    item = expense(db, item_id)
    if item.progress != "unsubmitted":
        raise StateConflict("事项已提交或已报销，请先撤回进度")
    if item.sealed:
        raise StateConflict("事项已封板，请先解封")
    return item


def transactions(db, item_id=None, *, by_hash=None):
    by_tx = defaultdict(list)
    allocations = defaultdict(dict)
    params = (item_id,) if item_id is not None else ()
    where = "WHERE t.expense_id=? " if item_id is not None else ""
    if by_hash is not None:
        rows = db.execute(
            "SELECT t.id,t.expense_id,t.legacy,a.sha256,a.allocation_cents FROM transactions t "
            "JOIN attachments a ON a.transaction_id=t.id AND a.expense_id=t.expense_id "
            + where + "ORDER BY t.id,a.sha256",
            params,
        )
        for row in rows:
            sha = row["sha256"]
            f = by_hash[sha]
            by_tx[row["id"], row["expense_id"], row["legacy"]].append(f)
            if row["allocation_cents"] is not None:
                allocations[row["id"]][sha] = row["allocation_cents"]
    else:
        rows = db.execute(
            "SELECT t.id,t.expense_id,t.legacy,a.allocation_cents,s.role,s.parse_json FROM transactions t "
            "JOIN attachments a ON a.transaction_id=t.id AND a.expense_id=t.expense_id "
            "JOIN sources s USING(sha256) "
            + where + "ORDER BY t.id,s.sha256",
            params,
        )
        for row in rows:
            f = source_from_row(row)
            by_tx[row["id"], row["expense_id"], row["legacy"]].append(f)
            if row["allocation_cents"] is not None:
                allocations[row["id"]][f.sha256] = row["allocation_cents"]
    return [Transaction(key, owner, tuple(files), allocations[key], bool(legacy))
            for (key, owner, legacy), files in by_tx.items()]


def separate_payment(t, incoming):
    if incoming.role != "payment":
        return False
    orders = order_numbers(incoming)
    payments = [f for f in t.files if f.role == "payment"]
    if any(key[0] == "payment" for key in strong_keys(incoming) & t.keys):
        return False
    if orders and any(orders & order_numbers(f) for f in payments):
        return False
    if orders and any(order_numbers(f) for f in payments):
        return True
    if not payments and orders and t.keys and not (strong_keys(incoming) & t.keys):
        return any(k == "order" for k, _ in t.keys)
    return any((f.valid_paid_amount is not None and incoming.valid_paid_amount is not None
                and f.valid_paid_amount != incoming.valid_paid_amount)
               or (f.event_date and incoming.event_date and f.event_date != incoming.event_date)
               for f in payments)


# None is a real attachment scope. Only NEW_TRANSACTION creates a transaction.
NEW_TRANSACTION = object()
SUPPORTING = {"detail", "invoice", "itinerary"}


def attachment_target(groups, incoming):
    eligible = [t for t in groups if not separate_payment(t, incoming)]
    matches = [t for t in eligible if strong_keys(incoming) & t.keys]
    if len(matches) == 1:
        return matches[0].id
    payments = [t for t in eligible if by_role(t, "payment")]
    if incoming.role in SUPPORTING and len(payments) > 1:
        if not matches and order_numbers(incoming) and all(
                any(order_numbers(f) for f in by_role(t, "payment")) for t in payments):
            return NEW_TRANSACTION
        if not matches and not order_numbers(incoming):
            by_amount = [t for t in payments if any(reference_pair(f, incoming) is not None
                         for f in by_role(t, "payment"))]
            if len(by_amount) == 1 and not any(fact.get("field") in ("statement_row", "multiple_order_numbers", "trip_row")
                                               for fact in incoming.extracted_facts):
                return by_amount[0].id
        return None
    if len(groups) == 1 and eligible:
        return eligible[0].id
    if incoming.role != "payment" and not matches:
        missing = [t for t in groups if all(f.role != incoming.role for f in t.files)]
        if len(missing) == 1 and not strong_keys(incoming):
            return missing[0].id
    return NEW_TRANSACTION


def choose_transaction(db, item, record):
    current = transactions(db, item.id)
    tx = attachment_target(current, record)
    if tx is NEW_TRANSACTION:
        used = db.execute("SELECT 1 FROM transactions WHERE id=?", (item.id,)).fetchone()
        tx = uuid4().hex if current or used else item.id
        db.execute("INSERT INTO transactions VALUES (?,?,?)", (tx, item.id, not item.auto_created and not current))
    return tx


def attach(db, item_id, digest, allocation=None, *, replace=False):
    item = editable(db, item_id)
    exists = db.execute("SELECT transaction_id FROM attachments WHERE expense_id=? AND sha256=?",
                        (item_id, digest)).fetchone()
    if exists:
        if replace:
            db.execute("UPDATE attachments SET allocation_cents=? WHERE expense_id=? AND sha256=?",
                       (allocation, item_id, digest))
        return
    tx = choose_transaction(db, item, source(db, digest))
    db.execute("INSERT INTO attachments(expense_id,sha256,allocation_cents,transaction_id) VALUES (?,?,?,?)",
               (item_id, digest, allocation, tx))


def rejections(db):
    return set(map(tuple, db.execute("SELECT left_sha,right_sha FROM bundle_rejections")))


def reject(db, left, right, decision):
    pairs = {tuple(sorted(pair)) for pair in product(left, right) if pair[0] != pair[1]}
    db.executemany("INSERT OR IGNORE INTO bundle_rejections VALUES (?,?,?)",
                   [(a, b, decision) for a, b in pairs])


@dataclass
class Proposal:
    kind: str
    parts: list
    key: str = ""
    info: dict = field(default_factory=dict)
    sides: tuple = ((), ())

    def card(self):
        members = [t.summary() for t in self.parts]
        return dict(id=self.key, kind=self.kind, members=members, left=members[0], right=members[-1],
                    payment_count=len(payment_groups(f for t in self.parts for f in t.files)),
                    left_transactions=[t.summary() for t in self.sides[0]],
                    right_transactions=[t.summary() for t in self.sides[1]], **self.info)

    def group_key(self):
        # Additional supporting screenshots must not revive a declined set of orders.
        keys = {(f.role, f.invoice.invoice_no if f.invoice else f.sha256) for t in self.parts for f in t.files
                if f.role in ("payment", "invoice", "itinerary")}
        kind = "multi_order" if self.kind == "multi_invoice" else self.kind
        return sha256(repr((kind, sorted(keys))).encode()).hexdigest()


def covered_payments(db):
    return db.execute("""SELECT DISTINCT p.expense_id,p.transaction_id,p.sha256 FROM attachments p
                         JOIN sources ps ON ps.sha256=p.sha256 AND ps.role='payment'
                         JOIN attachments i ON i.expense_id=p.expense_id
                         JOIN sources bill ON bill.sha256=i.sha256 AND bill.role='invoice'
                         WHERE i.transaction_id IS NULL OR (i.transaction_id=p.transaction_id AND EXISTS
                         (SELECT 1 FROM bundle_coverage c WHERE c.payment_sha=p.sha256 AND c.invoice_sha=i.sha256))""")


def shared_files(db):
    result = defaultdict(list)
    for row in db.execute("""SELECT a.expense_id,s.* FROM attachments a JOIN sources s USING(sha256)
                             WHERE transaction_id IS NULL ORDER BY a.rowid"""):
        result[row["expense_id"]].append(source_from_row(row))
    return result


def migrate_group_scopes(db):
    # V17 stored group originals under the first payment. Only change ownership
    # when the saved coverage links and the original evidence identify the group.
    rows = db.execute("""SELECT i.expense_id,i.sha256,i.transaction_id,p.sha256,p.transaction_id
                         FROM bundle_coverage c JOIN attachments p ON p.sha256=c.payment_sha
                         JOIN attachments i ON i.sha256=c.invoice_sha AND i.expense_id=p.expense_id
                         JOIN sources bill ON bill.sha256=i.sha256 AND bill.role='invoice'
                         JOIN sources pay ON pay.sha256=p.sha256 AND pay.role='payment'""")
    coverage = defaultdict(list)
    for owner, bill, tx, digest, debit_tx in rows:
        coverage[owner, bill, tx].append((debit_tx, digest))
    for (owner, bill, tx), links in coverage.items():
        if len({debit_tx for debit_tx, _ in links}) < 2:
            continue
        payments = [(k, source(db, h)) for k, h in links]
        shared = [bill]
        for row in db.execute("""SELECT s.* FROM attachments JOIN sources s USING(sha256)
                                 WHERE expense_id=? AND transaction_id=? AND role IN ('detail','itinerary')""",
                              (owner, tx)):
            f = source_from_row(row)
            if (f.role == "detail" and not order_numbers(f) and statement_for(f, payments)
                    or f.role == "itinerary" and set(trip_matches(f, payments)) == {k for k, _ in payments}):
                shared.append(f.sha256)
        db.executemany("UPDATE attachments SET transaction_id=NULL WHERE expense_id=? AND sha256=?",
                       [(owner, h) for h in shared])
    prune(db)


def material_status(item, files, conflicts, copies, covered, scopes):
    payments = {f.sha256 for f in files if f.role == "payment"}
    status = completeness(item, files, conflicts, copies, trip_confirmed=bool(payments) and payments <= covered)
    roles = defaultdict(set)
    for f in files:
        if not f.role_review_required:
            roles[scopes[f.sha256]].add(f.role)
    required = {"detail", "invoice", "payment"} if item.category == "general" else {"invoice", "itinerary"}
    missing = {r for tx in set(scopes.values()) if tx is not None for r in required - roles[tx] - roles[None]}
    if missing:
        status.update(light="red", materials_complete=False, missing=sorted(missing.union(status["missing"])))
    return status


def protected_owners(db, *, conflicts=None, by_hash=None):
    files = defaultdict(list)
    copies = defaultdict(set)
    scopes = defaultdict(dict)
    covered = defaultdict(set)
    for owner, _, digest in covered_payments(db):
        covered[owner].add(digest)
    if by_hash is not None:
        for row in db.execute("SELECT expense_id,transaction_id,copy_hash,sha256 FROM attachments"):
            owner = row["expense_id"]
            sha = row["sha256"]
            files[owner].append(by_hash[sha])
            scopes[owner][sha] = row["transaction_id"]
            if row["copy_hash"]:
                copies[owner].add(sha)
    else:
        for row in db.execute("SELECT expense_id,transaction_id,copy_hash,s.sha256,s.role,s.parse_json FROM attachments JOIN sources s USING(sha256)"):
            owner = row["expense_id"]
            files[owner].append(source_from_row(row))
            scopes[owner][row["sha256"]] = row["transaction_id"]
            if row["copy_hash"]:
                copies[owner].add(row["sha256"])
    if conflicts is None:
        conflicts = {n for n, r in invoice_index(source_from_row(row) for row in db.execute(
            "SELECT role, parse_json FROM sources WHERE role='invoice'")).items() if r["conflict"]}
    protected = set()
    for row in db.execute("SELECT * FROM expenses"):
        item = ExpenseItem(**dict(row))
        if item.sealed:
            protected.add(item.id)
            continue
        status = material_status(item, files[item.id], conflicts, copies[item.id], covered[item.id], scopes[item.id])
        if status["light"] == "green" or (status.get("trip_reconciled") and not status["conflicts"]
                and not item.payment_warning and set(status["missing"]) <= {"reason", "itinerary_copy"}):
            protected.add(item.id)
    return protected


def check_cross_owner(db, item_id, digest):
    others = {r[0] for r in db.execute("SELECT expense_id FROM attachments WHERE sha256=? AND expense_id!=?",
                                        (digest, item_id))}
    if others and others & protected_owners(db):
        raise StateConflict("材料所属事项已齐套或已锁定，请刷新材料列表")


def proposals(db, *, automatic=False):
    groups = transactions(db)
    warned = duplicate_payment_warnings(groups)
    items = {r["id"]: r for r in db.execute("SELECT * FROM expenses WHERE NOT sealed")}
    blocked = rejections(db)
    shared = {r[0] for r in db.execute("SELECT sha256 FROM attachments GROUP BY sha256 HAVING count(*)>1")}
    conflicts = {n for n, rec in invoice_index(source_from_row(r) for r in db.execute(
        "SELECT role, parse_json FROM sources WHERE role='invoice'")).items() if rec["conflict"]}
    owners = defaultdict(list)
    for t in groups:
        owners[t.expense_id].append(t)
    unsafe = {t.expense_id for t in groups if t.hashes & shared or t.allocations
              or any(f.invoice and f.invoice.invoice_no in conflicts for f in t.files)}
    complete = protected_owners(db, conflicts=conflicts)
    scoped = shared_files(db)
    groups = [t for t in groups if t.expense_id in items and t.expense_id not in unsafe]
    members = {owner: set().union(*(t.hashes for t in ts)) for owner, ts in owners.items()}
    trips = {owner: {f.sha256 for t in ts for f in by_role(t, "itinerary")} for owner, ts in owners.items()}
    for owner, files in scoped.items():
        members.setdefault(owner, set()).update(f.sha256 for f in files)
        trips.setdefault(owner, set()).update(f.sha256 for f in files if f.role == "itinerary")
    pending = db.execute("""SELECT 1 FROM recognition_jobs WHERE status IN ('queued','running') LIMIT 1""").fetchone()

    snapshots = {} if automatic else {owner: (tuple(items[owner]), tuple(transaction_fingerprint(t) for t in ts),
                                             tuple(f.source_json(diagnostics=False) for f in scoped.get(owner, ())))
                                      for owner, ts in owners.items() if owner in items}

    def key_for(kind, parts):
        return sha256(repr((kind, [(t.id, snapshots[t.expense_id]) for t in parts])).encode()).hexdigest()

    ignored = set(map(tuple, db.execute("SELECT expense_id,sha256 FROM ignored_candidates")))

    def allowed(parts):
        if len(set().union(*(trips[t.expense_id] for t in parts))) > 1:
            return False
        if any((a.expense_id, h) in ignored for a in parts for b in parts
               if a.expense_id != b.expense_id for h in members[b.expense_id]):
            return False
        return all(not denied(members[a.expense_id], members[b.expense_id], blocked)
                   for a, b in combinations(parts, 2) if a.expense_id != b.expense_id)

    covered = {tx for _, tx, _ in covered_payments(db)}
    pairs = []
    counts = defaultdict(int)
    for a, b in candidate_pairs(groups, strong_only=bool(automatic and pending)):
        if not allowed((a, b)):
            continue
        kind = relation(a, b, blocked)
        if a.expense_id in complete or b.expense_id in complete:
            host, incoming = (a, b) if a.expense_id in complete else (b, a)
            # A later installment can arrive after the first payment, invoice and detail.
            # Only the explicit order and payment identifiers may reopen this auto draft.
            if (kind != "strong" or incoming.expense_id in complete or not items[host.expense_id]["auto_created"]
                    or items[host.expense_id]["amount_locked"] or trips[host.expense_id]
                    or len(owners[host.expense_id]) != 1 or len(incoming.files) != 1
                    or not incoming.files[0].valid_paid_amount or not incoming.files[0].payment_no
                    or not any(p.payment_no and order_numbers(p) & order_numbers(incoming.files[0])
                               for p in by_role(host, "payment"))):
                continue
        if a.expense_id in scoped or b.expense_id in scoped:
            host, incoming = (a, b) if a.expense_id in scoped else (b, a)
            if (kind != "strong" or incoming.expense_id in scoped or len(owners[incoming.expense_id]) != 1
                    or len(incoming.files) != 1 or not by_role(host, "payment")
                    or attachment_target(owners[host.expense_id], incoming.files[0]) != host.id):
                continue
        if not kind:
            continue
        if kind == "strong":
            if automatic:
                if a.expense_id == b.expense_id or any(items[t.expense_id]["auto_created"] for t in (a, b)):
                    yield Proposal("strong", [a, b])
            else:
                yield Proposal("bind", [a, b], key_for("bind", [a, b]), dict(evidence=["共同订单号或票号"], missing=[]))
            continue
        if a.id in warned or b.id in warned:
            continue
        if (a.id in covered and by_role(b, "invoice")) or (b.id in covered and by_role(a, "invoice")):
            continue
        info = pair_evidence(a, b)
        invoice = bool(by_role(a, "invoice") or by_role(b, "invoice"))
        slots = [(a.id, invoice), (b.id, invoice)]
        for slot in slots:
            counts[slot] += 1
        pairs.append((kind, a, b, info, slots))
    if automatic and pending:
        return
    # A complete group takes precedence over weaker pairwise suggestions involving its members.
    reserved = set()
    eligible = [t for t in groups if t.expense_id not in complete and t.expense_id not in scoped and len(owners[t.expense_id]) == 1 and t.id not in warned
                and all(f.status == "parsed" and not f.role_review_required for f in t.files)]
    refused = {r[0] for r in db.execute("SELECT group_key FROM bundle_group_rejections")}
    standalone = {t.id for t in eligible if items[t.expense_id]["auto_created"] and not any(
        items[t.expense_id][f] for f in ("title_locked", "amount_locked", "category_locked", "reason_locked", "expense_date_locked"))}
    def include_order_group(parts):
        return allowed(parts) and Proposal("multi_order", parts).group_key() not in refused

    transport = {key for key, item in items.items() if item["category"] == "transport"}
    # Revisit a previously confirmed statement/itinerary when its invoice arrives.
    # Include every existing debit in the proposal and show its shared original once.
    existing = {}
    for owner, shared_docs in scoped.items():
        if (owner not in items or owner in complete or owner in unsafe or len(shared_docs) != 1
                or shared_docs[0].role not in ("detail", "itinerary") or shared_docs[0].status != "parsed"
                or shared_docs[0].role_review_required or shared_docs[0].sha256 in shared
                or not all(t.id not in warned and by_role(t, "payment") and not by_role(t, "invoice") for t in owners[owner])):
            continue
        support = Transaction("shared-" + owner, owner, tuple(shared_docs))
        existing[owner] = {support.id, *(t.id for t in owners[owner])}
        eligible.extend([*owners[owner], support])
        standalone.add(support.id)
    plans = list(group_plans(eligible, standalone, include_order_group, transport))
    trip_options = defaultdict(set)
    for kind, parts, _ in plans:
        if kind == "trip" and allowed(parts):
            sheet = next(f.sha256 for t in parts for f in by_role(t, "itinerary"))
            for t in parts:
                if by_role(t, "payment"):
                    trip_options[t.id].add(sheet)
    ambiguous_trips = {key for key, sheets in trip_options.items() if len(sheets) > 1}
    for kind, parts, info in plans:
        if kind == "trip" and any(t.id in ambiguous_trips for t in parts):
            reserved.update(t.id for t in parts)
            continue
        resident = {t.expense_id for t in parts if t.expense_id in existing}
        if resident and (len(resident) != 1 or not any(by_role(t, "invoice") for t in parts)
                         or not existing[next(iter(resident))] <= {t.id for t in parts}
                         or any(by_role(t, "payment") for t in parts if t.expense_id not in resident)):
            continue
        proposal = Proposal(kind, parts, info=info)
        if all(t.id in covered for t in parts) or not allowed(parts) or proposal.group_key() in refused:
            continue
        reserved.update(t.id for t in parts)
        if not automatic:
            proposal.key = key_for(kind, parts)
            yield proposal
    for kind, a, b, info, slots in sorted(pairs, key=lambda row: bool(by_role(row[1], "invoice") or by_role(row[2], "invoice"))):
        if a.id in reserved or b.id in reserved:
            continue
        verified = info.pop("verified")
        unique = all(counts[slot] == 1 for slot in slots)
        info["evidence" if unique else "missing"].append("双向唯一候选" if unique else "存在其他候选")
        if automatic:
            if (verified and unique and any(by_role(t, "payment") for t in (a, b))
                    and any(items[t.expense_id]["auto_created"] for t in (a, b))):
                yield Proposal("verified", [a, b])
        else:
            yield Proposal(kind, [a, b], key_for(kind, [a, b]), info)


def confirm_group(db, plan):
    payments = [t for t in plan.parts if by_role(t, "payment")]
    owners = [editable(db, owner) for owner in dict.fromkeys(t.expense_id for t in plan.parts)]
    # Prefer the existing user-edited item when only one participant carries manual fields.
    owners.sort(key=lambda i: (i.auto_created, not (i.title_locked or i.amount_locked or i.category_locked or i.reason_locked or i.expense_date_locked)))
    target = merge_items(db, [item.id for item in owners])
    invoices = [f for t in plan.parts for f in by_role(t, "invoice")]
    db.executemany("INSERT OR IGNORE INTO bundle_coverage VALUES (?,?)",
                   [(p.sha256, bill.sha256) for t in payments for p in by_role(t, "payment") for bill in invoices])
    for t in plan.parts:
        for f in t.files:
            if len(payments) > 1 and (f.role in ("invoice", "itinerary") or t not in payments and f.role == "detail" and not order_numbers(f)):
                tx = None  # This confirmed plan explicitly covers the selected debits.
            elif t not in payments:
                tx = attachment_target(payments, f)
                if tx is NEW_TRANSACTION:
                    tx = t.id
            else:
                continue
            db.execute("UPDATE attachments SET transaction_id=? WHERE expense_id=? AND sha256=?",
                       (tx, target, f.sha256))
    prune(db)
    return target


def merge_items(db, ids):
    """First item survives explicit merges. Invalidate only copies with a different reason/category."""
    target, *others = [editable(db, i) for i in ids]
    if db.execute("""SELECT count(DISTINCT sha256) FROM attachments JOIN sources USING(sha256)
                     WHERE role='itinerary' AND expense_id IN (SELECT value FROM json_each(?))""",
                  (json.dumps(ids),)).fetchone()[0] > 1:
        raise StateConflict("所选事项含不同行程单，请按每份行程单分别归集")
    for item in others:
        if item.id == target.id:
            raise ValueError("请选择不同事项")
        # One attachment per original per expense. Fold both sets of supporting
        # evidence into the surviving payment transaction before removing its duplicate.
        overlaps = db.execute("""SELECT a.sha256 FROM attachments a JOIN attachments b USING(sha256)
                              JOIN sources s USING(sha256) WHERE a.expense_id=? AND b.expense_id=?
                              AND s.role='payment'""", (item.id, target.id)).fetchall()
        for (digest,) in overlaps:
            owners = dict(db.execute("SELECT expense_id,transaction_id FROM attachments WHERE sha256=?", (digest,)))
            db.execute("UPDATE attachments SET transaction_id=? WHERE transaction_id=?",
                       (owners[target.id], owners[item.id]))
        links = db.execute("SELECT * FROM attachments WHERE expense_id=?", (item.id,)).fetchall()
        for row in links:
            existing = db.execute("SELECT * FROM attachments WHERE expense_id=? AND sha256=?",
                                  (target.id, row["sha256"])).fetchone()
            if existing:
                amounts = (row["allocation_cents"], existing["allocation_cents"])
                allocation = sum(amounts) if None not in amounts else None
                db.execute("UPDATE attachments SET allocation_cents=? WHERE expense_id=? AND sha256=?",
                           (allocation, target.id, row["sha256"]))
                db.execute("DELETE FROM attachments WHERE expense_id=? AND sha256=?", (item.id, row["sha256"]))
            else:
                db.execute("UPDATE attachments SET expense_id=? WHERE expense_id=? AND sha256=?",
                           (target.id, item.id, row["sha256"]))
                if (target.reason, target.category) != (item.reason, item.category):
                    db.execute("UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=? AND sha256=?",
                               (target.id, row["sha256"]))
        db.execute("UPDATE transactions SET expense_id=? WHERE expense_id=?", (target.id, item.id))
        db.execute("UPDATE captures SET expense_id=? WHERE expense_id=?", (target.id, item.id))
        db.execute("DELETE FROM expenses WHERE id=?", (item.id,))
    prune(db)
    return target.id


def prune(db):
    db.execute("DELETE FROM transactions WHERE NOT EXISTS (SELECT 1 FROM attachments WHERE transaction_id=transactions.id)")


def bind(db, a, b, *, automatic=False):
    items = [expense(db, t.expense_id) for t in (a, b)]
    # Keep the established multi-transaction item; an incoming singleton may fold into it.
    counts = {i.id: db.execute("SELECT count(*) FROM transactions WHERE expense_id=?", (i.id,)).fetchone()[0]
              for i in items}
    fields = ("title", "category", "reason", "amount", "expense_date")
    def locked(item):
        return {field for field in fields if getattr(item, field + "_locked")}
    items.sort(key=lambda i: (i.auto_created, -counts[i.id], -len(locked(i)), i.id))
    target, other = items
    if target.id != other.id:
        if counts[other.id] > 1:
            if automatic:
                return None
            moved = next(t for t in (a, b) if t.expense_id == other.id)
            db.execute("UPDATE transactions SET expense_id=? WHERE id=?", (target.id, moved.id))
            db.execute("""UPDATE attachments SET expense_id=?,copy_hash=NULL,copy_mode=NULL
                          WHERE transaction_id=?""", (target.id, moved.id))
            db.executemany("UPDATE captures SET expense_id=? WHERE expense_id=? AND sha256=?",
                           [(target.id,other.id,sha) for sha in moved.hashes])
        else:
            for field in locked(other) if automatic else ():
                attr = "manual_amount_cents" if field == "amount" else field
                if field in locked(target) and getattr(target, attr) != getattr(other, attr):
                    return None
            if automatic:
                for field in locked(other) - locked(target):
                    if field == "amount":
                        db.execute("""UPDATE expenses SET amount_locked=1,manual_amount_cents=?,
                                   lock_evidence=? WHERE id=?""",
                                   (other.manual_amount_cents,other.lock_evidence,target.id))
                    else:
                        db.execute(f"UPDATE expenses SET {field}=?,{field}_locked=1 WHERE id=?",
                                   (getattr(other,field),target.id))
                        if field in ("reason", "category"):
                            db.execute("UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=?",
                                       (target.id,))
            merge_items(db, [target.id, other.id])
    keep, remove = sorted((a.id, b.id))
    db.execute("UPDATE attachments SET transaction_id=? WHERE transaction_id=?", (keep, remove))
    db.execute("DELETE FROM transactions WHERE id=?", (remove,))
    return target.id

