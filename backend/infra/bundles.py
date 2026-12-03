"""SQLite operations on the transaction graph. Callers own the write transaction."""
from collections import defaultdict
from hashlib import sha256
from itertools import product
from uuid import uuid4

from backend.core.bundler import Transaction, candidate_pairs, denied, order_numbers, relation, strong_keys, transaction_fingerprint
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


def transactions(db, item_id=None):
    rows = db.execute("""SELECT t.id,t.expense_id,t.legacy,a.allocation_cents,s.role,s.parse_json FROM transactions t
                       JOIN attachments a ON a.transaction_id=t.id AND a.expense_id=t.expense_id
                       JOIN sources s USING(sha256) """ +
                      ("WHERE t.expense_id=? " if item_id is not None else "") +
                      "ORDER BY t.id,s.sha256", (item_id,) if item_id is not None else ())
    by_tx = defaultdict(list)
    allocations = defaultdict(dict)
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


def attachment_target(groups, incoming):
    eligible = [t for t in groups if not separate_payment(t, incoming)]
    matches = [t for t in eligible if strong_keys(incoming) & t.keys]
    if len(matches) == 1:
        return matches[0].id
    if len(groups) == 1 and eligible:
        return eligible[0].id
    if incoming.role != "payment" and not matches:
        missing = [t for t in groups if all(f.role != incoming.role for f in t.files)]
        if len(missing) == 1 and not strong_keys(incoming):
            return missing[0].id
    return None


def attach(db, item_id, digest, allocation=None, *, replace=False):
    item = editable(db, item_id)
    exists = db.execute("SELECT transaction_id FROM attachments WHERE expense_id=? AND sha256=?",
                        (item_id, digest)).fetchone()
    if exists:
        if replace:
            db.execute("UPDATE attachments SET allocation_cents=? WHERE expense_id=? AND sha256=?",
                       (allocation, item_id, digest))
        return
    current = transactions(db, item_id)
    tx = attachment_target(current, source(db, digest))
    if tx is None:
        used = db.execute("SELECT 1 FROM transactions WHERE id=?", (item_id,)).fetchone()
        tx = uuid4().hex if current or used else item_id
        db.execute("INSERT INTO transactions VALUES (?,?,?)", (tx, item_id, not item.auto_created and not current))
    db.execute("INSERT INTO attachments(expense_id,sha256,allocation_cents,transaction_id) VALUES (?,?,?,?)",
               (item_id, digest, allocation, tx))


def rejections(db):
    return set(map(tuple, db.execute("SELECT left_sha,right_sha FROM bundle_rejections")))


def reject(db, left, right, decision):
    pairs = {tuple(sorted(pair)) for pair in product(left, right) if pair[0] != pair[1]}
    db.executemany("INSERT OR IGNORE INTO bundle_rejections VALUES (?,?,?)",
                   [(a, b, decision) for a, b in pairs])


def proposals(db, *, strong_only=False):
    groups = transactions(db)
    items = {r["id"]: r for r in db.execute("SELECT * FROM expenses WHERE NOT sealed")}
    blocked = rejections(db)
    shared = {r[0] for r in db.execute("SELECT sha256 FROM attachments GROUP BY sha256 HAVING count(*)>1")}
    members = defaultdict(set)
    owners = defaultdict(list)
    for t in groups:
        members[t.expense_id].update(t.hashes)
        owners[t.expense_id].append(t)
    groups = [t for t in groups if t.expense_id in items and not t.hashes & shared]
    snapshots = {} if strong_only else {
        owner: tuple(transaction_fingerprint(t) for t in txs) for owner, txs in owners.items()}
    for a, b in candidate_pairs(groups, strong_only):
        if a.expense_id != b.expense_id and denied(members[a.expense_id], members[b.expense_id], blocked):
            continue
        kind = relation(a, b, blocked)
        if kind == "strong":
            if strong_only:
                if a.expense_id != b.expense_id and not any(items[t.expense_id]["auto_created"] for t in (a, b)):
                    continue
            else:
                kind = "bind"
        elif not kind or strong_only:
            continue
        key = None
        if not strong_only:
            key = sha256(repr((kind, a.id, b.id, snapshots[a.expense_id], snapshots[b.expense_id])).encode()).hexdigest()
        yield key, kind, a, b, owners


def card(key, kind, a, b, owners):
    return dict(id=key, kind=kind, left=a.summary(), right=b.summary(),
                left_transactions=[t.summary() for t in owners[a.expense_id]] if kind == "combine" else [],
                right_transactions=[t.summary() for t in owners[b.expense_id]] if kind == "combine" else [])


def merge_items(db, ids):
    """First item survives explicit merges. Invalidate only copies with a different reason/category."""
    target, *others = [editable(db, i) for i in ids]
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
    fields = ("title", "category", "reason", "amount")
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

