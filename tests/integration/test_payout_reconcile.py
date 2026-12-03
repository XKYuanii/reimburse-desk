from concurrent.futures import ThreadPoolExecutor
import sqlite3

from test_progress import get, progress
from test_v21b_bundling import payment


def call(api, action, body, status=200):
    reply = api.request("POST","/api/reconcile/payout/"+action,body=body)
    assert reply.status==status, reply.data
    return reply.json()


def item(api, name, amount=None):
    path = api.expense(name, amount or 0)
    if amount is not None:
        api.attach(path, api.add(name+".png",payment(amount)))
    return path


def confirmation(query, preview, plan=0):
    return {**query,"idempotency_key":"payout-example-01", "snapshot":[
        {k:r[k] for k in ("id","progress","amount_cents","state_version","amount_version")}
        for r in preview["candidates"]+preview["skipped"]],
        "matched_ids":preview["result"]["plans"][plan]["matched_ids"]}


def test_scope_fallback_skipped_and_selection(api):
    known=item(api,"甲",100)
    unknown=item(api,"乙")
    legacy=item(api,"丙",200)
    assert api.request("PUT",legacy+"/seal",body={"sealed":True}).status==200
    query={"received_amount_cents":100}
    rev=get(api,"/api/sync-state")["revision"]
    p=call(api,"preview",query)
    assert p["fallback"] and p["scope"]=="unreimbursed" and p["total_cents"]==100 and p["skipped_count"]==1
    assert get(api,"/api/sync-state")["revision"]==rev
    progress(api,"submitted",get(api,unknown))
    p=call(api,"preview",query)
    assert not p["fallback"] and p["scope"]=="submitted" and p["result"]["kind"]=="empty"
    assert p["skipped"][0]["reason"]=="提交时金额待核对"
    p=call(api,"preview",{**query,"scope":"selected","selected_ids":[get(api,known)["id"],get(api,legacy)["id"]]})
    assert len(p["candidates"])==1 and p["skipped_count"]==0


def test_stale_unmatched_item_or_new_member_blocks_entire_confirmation(api):
    one=item(api,"甲",100)
    two=item(api,"乙",200)
    q={"received_amount_cents":100}
    change=confirmation(q,call(api,"preview",q))
    progress(api,"submitted",get(api,two))
    call(api,"confirm",change,409)
    assert get(api,one)["progress"]=="unsubmitted"
    q["scope"]="unreimbursed"
    change=confirmation(q,call(api,"preview",q))
    item(api,"新事项",300)
    call(api,"confirm",change,409)
    assert get(api,one)["progress"]=="unsubmitted"


def test_difference_ack_concurrent_idempotence_and_optional_return(api,tmp_path):
    a=item(api,"甲",1000)
    b=item(api,"乙",2000)
    c=item(api,"丙",3000)
    progress(api,"submitted",get(api,b),get(api,c))
    q={"received_amount_cents":1005,"scope":"unreimbursed"}
    p=call(api,"preview",q)
    assert p["result"]["kind"]=="approximate"
    payload={**confirmation(q,p),"return_ids":[get(api,b)["id"]]}
    call(api,"confirm",payload,422)
    payload["confirm_difference"]=True
    with ThreadPoolExecutor(2) as pool:
        receipts=list(pool.map(lambda _:call(api,"confirm",payload),range(2)))
    assert receipts[0]==receipts[1] and receipts[0]["difference_cents"]==5
    paid=get(api,a)
    assert paid["progress"]=="reimbursed" and paid["submitted_at"] is None and paid["submitted_amount_cents"]==1000
    assert get(api,b)["progress"]=="unsubmitted" and get(api,c)["progress"]=="submitted"
    assert paid["id"] not in [i["id"] for i in call(api,"preview",q)["candidates"]]
    call(api,"confirm",{**payload,"return_ids":[]},409)
    with sqlite3.connect(tmp_path/"data/reimburse.sqlite3") as db:
        assert db.execute("SELECT received_amount_cents,difference_cents FROM payout_reconciliations").fetchall()==[(1005,5)]


def test_stale_amount_on_unmatched_submitted_row(api,tmp_path):
    a=item(api,"甲",100)
    b=item(api,"乙",200)
    progress(api,"submitted",get(api,a),get(api,b))
    q={"received_amount_cents":100}
    change=confirmation(q,call(api,"preview",q))
    # Simulate a concurrent amount-version change without a progress transition.
    with sqlite3.connect(tmp_path/"data/reimburse.sqlite3") as db:
        db.execute("UPDATE expenses SET amount_version=amount_version+1 WHERE id=?",(get(api,b)["id"],))
    call(api,"confirm",change,409)
    assert get(api,a)["progress"]=="submitted"


def test_unmatched_submissions_remain_submitted_by_default(api):
    first=item(api,"纸张",400)
    second=item(api,"装订",600)
    progress(api,"submitted",get(api,first),get(api,second))
    q={"received_amount_cents":400}
    change=confirmation(q,call(api,"preview",q))
    call(api,"confirm",change)
    assert get(api,first)["progress"]=="reimbursed"
    assert get(api,second)["progress"]=="submitted"
