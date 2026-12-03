"""Integer subset sums for one payout. Each bit s represents reachable sum s."""
from itertools import islice
from math import gcd
from time import monotonic


def _fits(count, limit, budget):
    # Include prefix rows, temporaries and Python's 30-bit integer digits.
    return (count + 8) * (40 + 4 * (limit // 30 + 1)) <= budget


def _prefix(values, limit):
    mask = (1 << (limit + 1)) - 1
    rows = [1]
    for v in values:
        last = rows[-1]
        rows.append(last | ((last << v) & mask) if v <= limit else last)
    return rows


def _paths(rows, values, target):
    stack = [(len(values), target, 0)]
    while stack:
        i, remaining, bits = stack.pop()
        if not remaining:
            yield bits
            continue
        i -= 1
        reachable = rows[i]
        v = values[i]
        if remaining >= v and (reachable >> (remaining-v)) & 1:
            stack.append((i, remaining-v, bits | (1 << i)))
        if (reachable >> remaining) & 1:
            stack.append((i, remaining, bits))


def _exact(rows, values, target):
    # Reverse bit r means the suffix can complete prefix sum r to target.
    reverse = 1 << target
    always = never = 0
    for i in reversed(range(len(values))):
        include = reverse >> values[i]
        if not rows[i] & reverse:
            always |= 1 << i
        if not rows[i] & include:
            never |= 1 << i
        reverse |= include
    paths = list(islice(_paths(rows, values, target), 21))
    return paths[:20], len(paths)>20, always, never


def _nearby(rows, values, target, scale):
    floor = target // scale
    reachable = rows[-1]
    lower = reachable & ((1 << (floor + 1)) - 1)
    higher = reachable >> (floor + 1)
    sums = []
    for _ in range(3):
        if lower:
            s = lower.bit_length() - 1
            sums.append(s)
            lower ^= 1 << s
        if higher:
            bit = higher & -higher
            sums.append(floor + bit.bit_length())
            higher ^= bit
    paths = []
    for s in sorted(sums, key=lambda x: (abs(target - x*scale), x)):
        paths.extend(islice(_paths(rows, values, s), 3-len(paths)))
        if len(paths)==3:
            break
    return paths


def _bounded(values, target, budget, seconds):
    suffix = [0]*(len(values)+1)
    for i in reversed(range(len(values))):
        suffix[i] = suffix[i+1] + values[i]
    stack = [(0, 0, 0)]
    end = monotonic()+seconds
    exact, nearest = [], []
    full = (1 << len(values))-1
    always, union, nodes = full, 0, 0
    truncated = more = False
    while stack:
        if nodes >= budget or (nodes % 128 == 0 and monotonic() >= end):
            truncated = True
            break
        i, amount, bits = stack.pop()
        nodes += 1
        distance = max(0, amount-target, target-amount-suffix[i])
        if (exact and distance) or (len(nearest)==3 and distance>nearest[-1][0]):
            continue
        if amount == target or i == len(values):
            if amount == target:
                always &= bits
                union |= bits
                if len(exact)==20:
                    more = truncated = True
                    break
                exact.append(bits)
            else:
                nearest.append((abs(amount-target), amount, bits))
                nearest.sort()
                del nearest[3:]
            continue
        with_item = (i+1, amount+values[i], bits | (1<<i))
        without = (i+1, amount, bits)
        stack.extend((without,with_item) if amount+values[i]<=target else (with_item,without))
    return exact or [bits for _,_,bits in nearest], bool(exact), more, truncated, always, full ^ union


def solve(amounts: dict[str,int], received: int, required=(), excluded=(), *,
          memory_bytes=24*1024*1024, node_budget=80_000, time_budget=.10):
    required, excluded = set(required), set(excluded)
    if required & excluded or (required | excluded) - amounts.keys():
        raise ValueError("必含或排除事项不在当前范围内，或约束相互冲突")
    if any(type(v) is not int or v<0 for v in (received,*amounts.values())):
        raise ValueError("金额须为非负整数分")
    free = [(k,v) for k,v in amounts.items() if k not in required and k not in excluded]
    zero = [k for k,v in free if not v]
    positive = sorted(((k,v) for k,v in free if v), key=lambda p:-p[1])
    keys = [k for k,_ in positive]
    values = [v for _,v in positive]
    base = sum(amounts[k] for k in required)
    total = sum(values)
    goal = received-base
    full = (1 << len(values))-1
    result = dict(kind='empty', plans=[], has_more=False, truncated=False, certain_paid=[], certain_unpaid=[],
                  uncertain=[], zero_ids=zero, minimum_cents=base, maximum_cents=base+total)
    if not amounts:
        return result
    exact = 0 <= goal <= total
    truncated = more = complement = False
    always = never = 0
    if goal <= 0 or goal >= total:
        paths = [full if goal>=total else 0]
        always, never = paths[0], full ^ paths[0]
        kind = 'below_minimum' if goal<0 else 'above_maximum' if goal>total else 'exact'
    else:
        complement = goal > total-goal
        target = min(goal, total-goal)
        scale = gcd(*values)
        scaled = [v//scale for v in values]
        floor = target//scale
        rows = None
        if target%scale==0 and _fits(len(values), floor, memory_bytes):
            rows = _prefix(scaled,floor)
        if rows and (rows[-1] >> floor) & 1:
            paths, more, always, never = _exact(rows,scaled,floor)
        else:
            del rows
            if _fits(len(values), sum(scaled), memory_bytes):
                rows = _prefix(scaled,sum(scaled))
                paths = _nearby(rows,scaled,target,scale)
                exact = False
            else:
                paths, exact, more, truncated, always, never = _bounded(values,target,node_budget,time_budget)
        kind = 'exact' if exact else 'incomplete' if truncated else 'approximate'

    def ids(bits):
        return [k for i,k in enumerate(keys) if bits & (1<<i)]
    for bits in paths:
        matched = sorted(required.union(ids(full ^ bits if complement else bits)))
        amount = sum(amounts[k] for k in matched)
        result['plans'].append(dict(matched_ids=matched, amount_cents=amount, difference_cents=received-amount))
    if complement:
        always, never = never, always
    if not exact or truncated:
        always = never = 0
    result.update(kind=kind, has_more=more, truncated=truncated, certain_paid=sorted(required.union(ids(always))),
                  certain_unpaid=sorted(excluded.union(ids(never))), uncertain=ids(full ^ (always|never)))
    return result
