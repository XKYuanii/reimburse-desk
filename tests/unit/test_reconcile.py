from itertools import combinations
import random
from time import perf_counter

import pytest

from backend.core.reconcile import solve


def test_exhaustive_oracle():
    rng = random.Random(401)
    for _ in range(60):
        amounts = {str(i):rng.randint(1,30) for i in range(rng.randint(3,9))}
        required, excluded = {"0"}, {"1"}
        free = amounts.keys()-required-excluded
        target = rng.randint(amounts["0"],sum(amounts.values())-amounts["1"])
        subsets = [set(combo)|required for n in range(len(free)+1) for combo in combinations(free,n)]
        distance = lambda s: abs(target-sum(amounts[k] for k in s))
        solutions = [s for s in subsets if distance(s)==0]
        for budget in (24*1024*1024,0):
            r = solve(amounts,target,required,excluded,memory_bytes=budget)
            plans = [set(p["matched_ids"]) for p in r["plans"]]
            assert len({tuple(sorted(s)) for s in plans})==len(plans)
            if solutions:
                assert r["kind"]=="exact" and all(s in solutions for s in plans)
                assert len(plans)==min(20,len(solutions))
                assert r["has_more"]==(len(solutions)>20)
                if not r["truncated"]:
                    assert set(r["certain_paid"])==set.intersection(*solutions)
                    assert set(r["certain_unpaid"])==amounts.keys()-set.union(*solutions)
            else:
                assert r["kind"]=="approximate" and not r["truncated"]
                assert list(map(distance,plans))==sorted(map(distance,subsets))[:3]


def test_exact_invariants_include_solutions_after_twentieth():
    rows = {str(i):100 for i in range(22)}
    result = solve(rows,2100)
    assert result["has_more"] and len(result["plans"])==20 and not result["truncated"]
    assert not result["certain_paid"] and not result["certain_unpaid"]
    assert set(result["uncertain"])==rows.keys()


@pytest.mark.parametrize("actual,expected", [(0,[]),(20,["b"])])
def test_free_zero_is_undetermined_even_at_endpoints(actual,expected):
    r = solve({"a":0,"b":20,"c":0,"d":0},actual,["c"],["d"])
    assert r["zero_ids"]==["a"] and r["plans"][0]["matched_ids"]==sorted(expected+["c"])


def test_boundaries_and_both_sides():
    assert solve({},42)["kind"]=="empty"
    assert solve({"a":10,"b":5},8,["a"])["plans"][0]["difference_cents"]==-2
    assert solve({"a":10,"b":5},12,excluded=["b"])["plans"][0]["difference_cents"]==2
    r = solve({"a":9,"b":14,"c":48},12)
    assert [p["difference_cents"] for p in r["plans"]]==[-2,3,-11]
    with pytest.raises(ValueError):
        solve({"a":1},1,["a"],["a"])


def test_search_budget_reports_partial_knowledge():
    r = solve({str(i):1_000_000+i for i in range(70)},12_345_678,memory_bytes=0,node_budget=3)
    assert r["kind"]=="incomplete" and r["truncated"] and not r["certain_unpaid"]
    r = solve({str(i):100 for i in range(22)},2100,memory_bytes=0)
    assert r["kind"]=="exact" and r["has_more"] and r["truncated"] and not r["certain_paid"]


def test_hundred_item_bitset_latency():
    amounts = {str(i):1500+i*3 for i in range(100)}
    start = perf_counter()
    r = solve(amounts,sum(list(amounts.values())[::2]))
    assert perf_counter()-start < .35
    assert not r["truncated"] and r["kind"]=="exact" and len(r["plans"])==20
