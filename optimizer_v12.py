"""V12 headcount optimizer.

Goal (business owner, 7 Dec 2026): the queue has 5-minute latency and steady
demand, all moderators share one AHT target, so every 5 minutes must have as
many moderators working the queue as possible. Formally, for every 5-minute
slot t of the shift:

    working[t] = own staff on shift[t] + neighbour shift working[t] - own breaks[t]

Objective, in strict priority order:
  1. maximise Z = min_t working[t]                       (the worst 5 minutes)
  2. then minimise slots at Z, Z+1, Z+2 (weights 1000/30/1) (the next-worst)
  3. then soft preferences (HLC overlap placement)         (tie-break only)

Method: column generation. Each moderator's feasible five-break day is found
EXACTLY by a dynamic programme over break orders and 5-minute start times that
enforces every individual rule (entitlements, Meal not first, earliest/final,
min/max inside time incl. shift edges, Meal window unless WB70, fixed WB70,
WB70 first-half option, no two consecutive >=90-minute inside stretches with
the existing strict/neighbor/all WB70 exceptions). The master LP/MIP chooses
how many moderators of each identical profile use each day pattern. The LP
gives a proven ceiling for Z when column generation converges.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import permutations
import math
import time as _time

import numpy as np
import scipy.sparse as sp
from scipy.optimize import Bounds, LinearConstraint, linprog, milp

MODULE_VERSION = "12.11"
STEP = 5
ABS_MIN_INSIDE = 45          # nobody works less than 45 min between breaks, ever
LONG_INSIDE = 90             # an inside stretch >= 90 min is "Long"
LEVEL_WEIGHTS = (1000.0, 30.0, 1.0)
Z_WEIGHT = 10_000_000.0     # must exceed PEAK_WEIGHT x headcount
PREF_PENALTY = 0.01          # < any unit of the headcount objective: tie-break only
# V12.2: after the worst 5 minutes, keep as few people as possible on break at
# the same time (no crowd leaving together). Larger than any level penalty.
PEAK_WEIGHT = 250_000.0
BREAK_TYPES = ("Short", "Meal", "WB20", "WB70")


@dataclass(frozen=True)
class Profile:
    """Everything that decides which five-break days are allowed for one person.

    All times are minutes from the person's own shift start, multiples of 5.
    """
    total: int
    counts: tuple                 # (("Short",3),("Meal",1),("WB20",1),("WB70",0))
    durations: tuple              # (("Short",15),("Meal",30),("WB20",20),("WB70",70))
    earliest: int
    final: int
    meal_start: int
    meal_end: int
    min_inside: int
    max_inside: int
    fixed_wb70: int | None
    allow_wb70_second_half: bool
    first_pref: tuple | None = None   # soft: first break should START in [lo, hi]
    last_pref: tuple | None = None    # soft: last break should lie within [lo, hi]
    long_mode: str = "strict"         # strict | neighbor | all (fixed WB70 only)
    # V12.4: a non-fixed WB70 must lie fully inside this window (minutes from
    # shift start), e.g. the Meal window for non-HLC PUs. None = anywhere.
    wb70_window: tuple | None = None


def _orders(counts):
    items = []
    for b_type in BREAK_TYPES:
        items.extend([b_type] * counts.get(b_type, 0))
    return sorted({o for o in permutations(items) if o and o[0] != "Meal"})


def _exc(order, gap, mode):
    """Is inside-gap `gap` (0 = shift start→break 0, len(order) = last break→end)
    exempt from the no-two-consecutive-Long rule?"""
    if mode == "all":
        return True
    if mode == "neighbor":
        before = order[gap - 1] if gap > 0 else None
        after = order[gap] if gap < len(order) else None
        return before == "WB70" or after == "WB70"
    return False


def best_pattern(p: Profile, slot_cost=None, offset=0):
    """Cheapest feasible day for profile `p`.

    slot_cost: per-5-minute-slot cost on the plan timeline (None = feasibility
    only). offset: index of the person's shift start on that timeline.
    Returns (cost, {"Order": tuple, "Starts": tuple}) or None if infeasible.
    """
    counts, dur = dict(p.counts), dict(p.durations)
    L = p.total // STEP
    meal_exception = counts.get("WB70", 0) > 0
    if slot_cost is None:
        prefix = None
    else:
        prefix = np.concatenate([[0.0], np.cumsum(np.asarray(slot_cost, dtype=float))])
    min_i, max_i = p.min_inside // STEP, p.max_inside // STEP
    final_s = p.final // STEP

    def start_costs(b_type):
        """cost[s] for a break of b_type starting at slot s (inf if never allowed)."""
        d = dur[b_type] // STEP
        cost = np.full(L + 1, np.inf)
        hi = min(final_s, L) - d
        if hi < 0:
            return cost
        s = np.arange(0, hi + 1)
        if prefix is None:
            vals = np.zeros(len(s))
        else:
            a = offset + s
            vals = prefix[a + d] - prefix[a]
        ok = np.ones(len(s), dtype=bool)
        if b_type == "WB70" and p.fixed_wb70 is not None:
            ok &= (s * STEP == p.fixed_wb70)
        elif b_type == "WB70" and not p.allow_wb70_second_half:
            latest = int(math.floor((p.total / 2.0 - dur["WB70"]) / STEP))
            ok &= s <= latest
        if b_type == "WB70" and p.fixed_wb70 is None and p.wb70_window is not None:
            ok &= (s * STEP >= p.wb70_window[0]) & (s * STEP + dur["WB70"] <= p.wb70_window[1])
        if b_type == "Meal" and not meal_exception:
            ok &= (s * STEP >= p.meal_start) & (s * STEP + dur["Meal"] <= p.meal_end)
        cost[s[ok]] = vals[ok]
        return cost

    base_cost = {t: start_costs(t) for t in BREAK_TYPES if counts.get(t, 0)}
    first_pen = np.zeros(L + 1)
    if p.first_pref is not None:
        s = np.arange(L + 1) * STEP
        first_pen = np.where((s >= p.first_pref[0]) & (s <= p.first_pref[1]), 0.0, PREF_PENALTY)

    best = None
    for order in _orders(counts):
        n = len(order)
        # val[f][e]: best cost with the last placed break ending at slot e and
        # the inside gap BEFORE it being Long (f=1) or not (f=0).
        val = None
        backs = []
        for pos, b_type in enumerate(order):
            d = dur[b_type] // STEP
            c = base_cost[b_type].copy()
            if pos == 0:
                c = c + first_pen
            if pos == n - 1 and p.last_pref is not None:
                s = np.arange(L + 1) * STEP
                c = c + np.where((s >= p.last_pref[0]) & (s + dur[b_type] <= p.last_pref[1]), 0.0, PREF_PENALTY)
            new = [np.full(L + 1, np.inf), np.full(L + 1, np.inf)]
            back_e = [np.full(L + 1, -1, dtype=int), np.full(L + 1, -1, dtype=int)]
            back_f = [np.full(L + 1, -1, dtype=int), np.full(L + 1, -1, dtype=int)]
            if pos == 0:
                lo = int(math.ceil(max(p.earliest, p.min_inside) / STEP))
                for s in range(lo, max_i + 1):
                    if s + d > L or not np.isfinite(c[s]):
                        continue
                    f = int(s * STEP >= LONG_INSIDE)
                    if c[s] < new[f][s + d]:
                        new[f][s + d] = c[s]
                        back_e[f][s + d] = -1
                        back_f[f][s + d] = -1
            else:
                exempt = _exc(order, pos - 1, p.long_mode) or _exc(order, pos, p.long_mode)
                for f_prev in (0, 1):
                    prev = val[f_prev]
                    if not np.isfinite(prev).any():
                        continue
                    for g in range(min_i, max_i + 1):
                        g_long = int(g * STEP >= LONG_INSIDE)
                        if f_prev and g_long and not exempt:
                            continue
                        span = L + 1 - g - d            # number of e_prev values with end inside shift
                        if span <= 0:
                            continue
                        cand = prev[:span] + c[g:g + span]
                        tgt = slice(g + d, g + d + span)
                        better = cand < new[g_long][tgt]
                        if better.any():
                            idx = np.nonzero(better)[0]
                            new[g_long][g + d + idx] = cand[idx]
                            back_e[g_long][g + d + idx] = idx
                            back_f[g_long][g + d + idx] = f_prev
            val = new
            backs.append((back_e, back_f, d))
        # Close the day: last inside stretch to shift end.
        exempt_last = _exc(order, n - 1, p.long_mode) or _exc(order, n, p.long_mode)
        for f in (0, 1):
            for e in np.nonzero(np.isfinite(val[f]))[0]:
                fin = (L - e) * STEP
                if not (p.min_inside <= fin <= p.max_inside) or e * STEP > p.final:
                    continue
                if f and fin >= LONG_INSIDE and not exempt_last:
                    continue
                cost = val[f][e]
                if best is None or cost < best[0] - 1e-12:
                    best = (cost, order, int(e), f, backs)
    if best is None:
        return None
    cost, order, e, f, backs = best
    starts = []
    for pos in range(len(order) - 1, -1, -1):
        back_e, back_f, d = backs[pos]
        starts.append((e - d) * STEP)
        e, f = int(back_e[f][e]), int(back_f[f][e])
    return float(cost), {"Order": tuple(order), "Starts": tuple(reversed(starts))}


def pattern_slots(pattern, durations, offset, T):
    """0/1 vector over the plan timeline: is this person on a break in slot t?"""
    v = np.zeros(T)
    for b_type, start in zip(pattern["Order"], pattern["Starts"]):
        a = offset + start // STEP
        v[a:a + durations[b_type] // STEP] = 1.0
    return v


def _least_long_mode(q):
    for mode in ("strict", "neighbor", "all"):
        candidate = replace(q, long_mode=mode)
        if best_pattern(candidate) is not None:
            return candidate
    return None


def relax_fixed_wb70(p: Profile, shift_floor=ABS_MIN_INSIDE):
    """Smallest relaxation that makes a fixed-WB70 day feasible.

    Business decision (7 Dec 2026): a fixed WB70 is a Team Meeting and never
    moves. If it cannot fit, relax ONLY this person, as little as possible, in
    this order: (1) the secondary Long-inside rule (strict -> neighbor -> all),
    (2) the earliest/final break window, (3) the inside-time limits.
    The minimum inside time never goes below 45 minutes.
    Returns (profile, notes) or (None, reason).
    """
    d70 = dict(p.durations)["WB70"]
    fixed_end = p.fixed_wb70 + d70
    # Impossible by definition: the meeting leaves < 45 min at a shift edge.
    if p.fixed_wb70 < shift_floor:
        return None, (f"it starts {p.fixed_wb70} min after the shift starts; every inside stretch "
                      f"(including the first one) must be at least {shift_floor} min")
    if p.total - fixed_end < shift_floor:
        return None, (f"it ends {p.total - fixed_end} min before the shift ends; every inside stretch "
                      f"(including the last one) must be at least {shift_floor} min")
    q = _least_long_mode(p)
    if q is not None:
        return q, ([] if q.long_mode == "strict" else [f"Long-inside rule relaxed ({q.long_mode}) around the fixed WB70"])
    lo_edge, hi_edge = shift_floor, p.total - shift_floor
    base_e, base_f = min(p.earliest, p.fixed_wb70), max(p.final, fixed_end)

    def window_notes(q):
        notes = []
        if q.earliest != p.earliest:
            notes.append(f"earliest break {p.earliest - q.earliest} min earlier")
        if q.final != p.final:
            notes.append(f"final break limit {q.final - p.final} min later")
        if q.long_mode != "strict":
            notes.append(f"Long-inside rule relaxed ({q.long_mode})")
        return notes

    # (2) window: smallest total widening first (covering the meeting is mandatory).
    max_amount = max(base_e - lo_edge, 0) + max(hi_edge - base_f, 0)
    for amount in range(0, max_amount + STEP, STEP):
        for early in range(0, amount + STEP, STEP):
            e2, f2 = base_e - early, base_f + (amount - early)
            if e2 < lo_edge or f2 > hi_edge:
                continue
            q = _least_long_mode(replace(p, earliest=e2, final=f2))
            if q is not None:
                return q, window_notes(q)
    # (3) inside-time limits with the widest window; never below 45 minutes.
    widest = replace(p, earliest=lo_edge, final=hi_edge)
    for amount in range(STEP, 241, STEP):
        for down in range(0, amount + STEP, STEP):
            up = amount - down
            new_min = p.min_inside - down
            if new_min < shift_floor:
                continue
            q = _least_long_mode(replace(widest, min_inside=new_min, max_inside=p.max_inside + up))
            if q is not None:
                notes = window_notes(q)
                if down:
                    notes.append(f"minimum inside time {p.min_inside}→{new_min} min")
                if up:
                    notes.append(f"maximum inside time {p.max_inside}→{p.max_inside + up} min")
                return q, notes
    return None, "no feasible day even with the widest allowed relaxation (inside time never below 45 min)"


def solve(people, S, E, active, ticket_cap=None, time_limit=20.0, mip_gap=1e-3):
    """Choose one day pattern per person.

    people: list of dicts {profile: Profile, offset: int, ticket: bool}
    S, E:   own staff on shift / neighbour working, per slot (len T)
    active: bool mask of slots that count (own staff on shift)
    ticket_cap: per-slot max ticket moderators on break, or None
    Returns dict with Chosen (person -> pattern), Z, Ceiling, Converged, Status, Iterations, Columns.
    """
    t0 = _time.perf_counter()
    T = len(S)
    S = np.asarray(S, float)
    E = np.asarray(E, float)
    active = np.asarray(active, bool)
    rows_t = np.nonzero(active)[0]
    K = len(LEVEL_WEIGHTS)
    cap = None if ticket_cap is None else np.asarray(ticket_cap, float)

    groups = {}
    for i, person in enumerate(people):
        groups.setdefault((person["profile"], person["offset"], bool(person.get("ticket"))), []).append(i)
    G = []
    for (profile, offset, ticket), members in groups.items():
        G.append({"profile": profile, "offset": offset, "ticket": ticket, "members": members,
                  "durations": dict(profile.durations), "pats": [], "vecs": [], "keys": {}, "pref": []})

    def add_column(g, pattern, pref_cost):
        """Add a column; returns (index, is_new)."""
        key = (pattern["Order"], pattern["Starts"])
        if key in g["keys"]:
            return g["keys"][key], False
        g["keys"][key] = len(g["pats"])
        g["pats"].append(pattern)
        g["vecs"].append(pattern_slots(pattern, g["durations"], g["offset"], T))
        g["pref"].append(pref_cost)
        return g["keys"][key], True

    def pref_of(g, pattern):
        p = g["profile"]
        cost = 0.0
        first_start = pattern["Starts"][0]
        if p.first_pref is not None and not (p.first_pref[0] <= first_start <= p.first_pref[1]):
            cost += PREF_PENALTY
        if p.last_pref is not None:
            last_t, last_s = pattern["Order"][-1], pattern["Starts"][-1]
            if not (last_s >= p.last_pref[0] and last_s + g["durations"][last_t] <= p.last_pref[1]):
                cost += PREF_PENALTY
        return cost

    # --- greedy start: place people one by one where they cost the fewest moderators
    load = np.zeros(T)
    ticket_load = np.zeros(T)
    greedy_choice = {}
    order_idx = sorted(range(len(G)), key=lambda gi: (not G[gi]["ticket"], G[gi]["profile"].fixed_wb70 is None))
    for gi in order_idx:
        g = G[gi]
        for _member in g["members"]:
            working = S + E - load
            ref = np.where(active, working, 1e6)
            # convex marginal penalty: losing a moderator where few work costs most
            marg = np.where(active, (100.0 / np.maximum(ref, 0.5)) ** 3, 0.0)
            marg = marg + 20.0 * load            # V12.2: spread own breaks (fewer at once)
            if g["ticket"] and cap is not None:
                marg = marg + np.where(ticket_load + 1 > cap + 1e-9, 1e9, 0.0)
            found = best_pattern(g["profile"], marg, g["offset"])
            if found is None:
                raise ValueError("A moderator has no feasible break day (should have been caught earlier).")
            pattern = found[1]
            col_index, _ = add_column(g, pattern, pref_of(g, pattern))
            vec = g["vecs"][col_index]
            load += vec
            if g["ticket"]:
                ticket_load += vec
            greedy_choice.setdefault(gi, []).append(col_index)
    greedy_ok = cap is None or not (ticket_load > cap + 1e-9).any()

    def build(integer):
        cols = [(gi, j) for gi, g in enumerate(G) for j in range(len(g["pats"]))]
        n = len(cols)
        A = np.stack([G[gi]["vecs"][j] for gi, j in cols], axis=1) if n else np.zeros((T, 0))
        R = len(rows_t)
        z_idx, d_idx = n, n + 1
        nv = n + 1 + R * K + 1          # last variable: P = peak on break (V12.2)
        c = np.zeros(nv)
        c[nv - 1] = PEAK_WEIGHT
        c[:n] = [G[gi]["pref"][j] for gi, j in cols]
        c[z_idx] = -Z_WEIGHT
        for k, w in enumerate(LEVEL_WEIGHTS):
            c[d_idx + k * R:d_idx + (k + 1) * R] = w
        A_act = sp.csr_matrix(A[rows_t])
        ones = sp.csr_matrix(np.ones((R, 1)))
        blocks = [sp.hstack([A_act, ones, sp.csr_matrix((R, R * K + 1))])]
        rhs = [S[rows_t] + E[rows_t]]
        for k in range(K):
            dblock = sp.lil_matrix((R, R * K))
            for r in range(R):
                dblock[r, k * R + r] = -1.0
            blocks.append(sp.hstack([A_act, ones, dblock.tocsr(), sp.csr_matrix((R, 1))]))
            rhs.append(S[rows_t] + E[rows_t] - (k + 1))
        ticket_rows = None
        if cap is not None and any(g["ticket"] for g in G):
            mask = np.array([1.0 if G[gi]["ticket"] else 0.0 for gi, _ in cols])
            blocks.append(sp.hstack([sp.csr_matrix(A * mask), sp.csr_matrix((T, 1 + R * K + 1))]))
            rhs.append(cap)
            ticket_rows = T
        # Peak rows: load[t] - P <= 0 for every slot.
        blocks.append(sp.hstack([sp.csr_matrix(A), sp.csr_matrix((T, 1 + R * K)), sp.csr_matrix(-np.ones((T, 1)))]))
        rhs.append(np.zeros(T))
        A_ub = sp.vstack(blocks).tocsr()
        b_ub = np.concatenate(rhs)
        A_eq = sp.lil_matrix((len(G), nv))
        for col, (gi, _) in enumerate(cols):
            A_eq[gi, col] = 1.0
        b_eq = np.array([len(g["members"]) for g in G], float)
        return cols, n, c, A_ub, b_ub, A_eq.tocsr(), b_eq, ticket_rows, R

    # --- column generation on the LP relaxation
    iterations, converged, lp_z = 0, False, None
    cg_budget = time_limit * 0.45
    # Valid ceiling for Z even if column generation stops early (Lagrangian
    # bound). For any plan, objective = -Z_WEIGHT*Z + P with 0 <= P <= p_max,
    # because each level deficit d[t,k] <= k+1 at the plan's own Z.
    p_max = (sum(w * (k + 1) for k, w in enumerate(LEVEL_WEIGHTS)) * int(active.sum())
             + PEAK_WEIGHT * len(people) + 2 * PREF_PENALTY * len(people))
    best_bound = None
    while True:
        iterations += 1
        cols, n, c, A_ub, b_ub, A_eq, b_eq, ticket_rows, R = build(False)
        lp = linprog(c, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq,
                     bounds=[(0, None)] * len(c), method="highs")
        if lp.status != 0:
            break
        lp_z = float(lp.x[n])
        y = lp.ineqlin.marginals
        u = np.zeros(T)
        u[rows_t] -= y[:R]
        for k in range(K):
            u[rows_t] -= y[R * (k + 1):R * (k + 2)]
        u_ticket = np.zeros(T)
        if ticket_rows is not None:
            u_ticket = -y[R * (K + 1):R * (K + 1) + T]
        u -= y[-T:]                      # peak rows apply to every slot (V12.2)
        sigma = lp.eqlin.marginals
        added = 0
        lagrangian = float(lp.fun)
        for gi, g in enumerate(G):
            costs = u + (u_ticket if g["ticket"] else 0.0)
            found = best_pattern(g["profile"], costs, g["offset"])
            if found is None:
                continue
            reduced = found[0] - sigma[gi]
            lagrangian += len(g["members"]) * min(0.0, reduced)
            if reduced < -1e-7 and add_column(g, found[1], pref_of(g, found[1]))[1]:
                added += 1
        bound = int(math.floor((p_max - lagrangian) / Z_WEIGHT + 1e-9))
        best_bound = bound if best_bound is None else min(best_bound, bound)
        if not added:
            converged = True
            break
        if iterations >= 200 or _time.perf_counter() - t0 > cg_budget:
            break

    # --- integer master over all generated columns, in two stages:
    # stage 1 maximises the worst 5 minutes only (small model, proven quickly
    # when it reaches the LP ceiling); stage 2 keeps that level fixed and
    # reduces the number of slots at / just above it, then the preferences.
    cols, n, c, A_ub, b_ub, A_eq, b_eq, ticket_rows, R = build(True)
    nv = len(c)
    upper = np.full(nv, np.inf)
    for col, (gi, _) in enumerate(cols):
        upper[col] = len(G[gi]["members"])

    def choice_from(x):
        if x is None:
            return None
        choice = {}
        for col, (gi, j) in enumerate(cols):
            count = int(round(x[col]))
            if count:
                choice.setdefault(gi, []).extend([j] * count)
        ok = all(len(choice.get(gi, [])) == len(g["members"]) for gi, g in enumerate(G))
        return choice if ok else None

    # Stage 1: variables x (n) + Z; rows = Z-rows (+ ticket rows) + one-pattern-per-person.
    keep = np.r_[np.arange(R), np.arange(R * (K + 1), A_ub.shape[0] - T)] if ticket_rows is not None else np.arange(R)
    A1 = A_ub[keep][:, :n + 1]
    c1 = np.zeros(n + 1)
    c1[n] = -1.0
    integ1 = np.ones(n + 1)
    t_left = max(2.0, time_limit - (_time.perf_counter() - t0))
    stage1 = milp(c1, integrality=integ1, bounds=Bounds(np.zeros(n + 1), upper[:n + 1]),
                  constraints=[LinearConstraint(A1, -np.inf, b_ub[keep]), LinearConstraint(A_eq[:, :n + 1], b_eq, b_eq)],
                  options={"time_limit": max(1.5, t_left * 0.45), "mip_rel_gap": 0.0, "disp": False})
    stage1_choice = choice_from(stage1.x)
    candidates = []
    if stage1_choice is not None:
        candidates.append(("milp_optimal" if stage1.success else "milp_time_limit", stage1_choice))
        z1 = int(round(stage1.x[n]))
        # Stage 2: Z fixed at z1; then (V12.2) minimise the peak number of
        # moderators on break at once (P, last variable), then low-level slots.
        lower = np.zeros(nv)
        lower[n] = z1
        upper2 = upper.copy()
        upper2[n] = z1
        c2 = c.copy()
        c2[n] = 0.0
        integ2 = np.zeros(nv)
        integ2[:n] = 1
        integ2[nv - 1] = 1
        t_left = min(8.0, max(1.5, time_limit - (_time.perf_counter() - t0)))
        stage2 = milp(c2, integrality=integ2, bounds=Bounds(lower, upper2),
                      constraints=[LinearConstraint(A_ub, -np.inf, b_ub), LinearConstraint(A_eq, b_eq, b_eq)],
                      options={"time_limit": t_left, "mip_rel_gap": mip_gap, "disp": False})
        stage2_choice = choice_from(stage2.x)
        if stage2_choice is not None:
            status = "milp_optimal" if (stage1.success and stage2.success) else "milp_time_limit"
            candidates.append((status, stage2_choice))

    def evaluate(choice):
        ld = np.zeros(T)
        for gi, js in choice.items():
            for j in js:
                ld += G[gi]["vecs"][j]
        w = S + E - ld
        z = int(round(w[active].min())) if active.any() else 0
        levels = sum(wt * np.maximum(0, z + k + 1 - w[active]).sum() for k, wt in enumerate(LEVEL_WEIGHTS))
        levels += sum(G[gi]["pref"][j] for gi, js in choice.items() for j in js)
        # Strict priority: worst moment, then peak on break, then levels.
        score = (-z, int(round(ld.max())) if T else 0, float(levels))
        tl = np.zeros(T)
        for gi, js in choice.items():
            if G[gi]["ticket"]:
                for j in js:
                    tl += G[gi]["vecs"][j]
        ticket_ok = cap is None or not (tl > cap + 1e-9).any()
        return score, z, ticket_ok

    if greedy_ok:
        candidates.append(("greedy", greedy_choice))
    scored = [(evaluate(ch), status, ch) for status, ch in candidates]
    scored = [item for item in scored if item[0][2]]
    if not scored:
        raise RuntimeError("No Ticket-safe plan found. Uncheck a Ticket Moderator or widen the break rules.")
    (score, z, _), status, choice = min(scored, key=lambda item: item[0][0])
    milp_statuses = [st for st, _ in candidates if st != "greedy"]
    if status == "greedy" and milp_statuses:
        # The MILP ran; its warm-start (greedy) plan simply scored best. Not a fallback.
        status = "milp_optimal" if "milp_optimal" in milp_statuses else "milp_time_limit"
    chosen = {}
    for gi, js in choice.items():
        for member, j in zip(G[gi]["members"], js):
            chosen[member] = G[gi]["pats"][j]
    ceiling = int(math.floor(lp_z + 1e-6)) if (converged and lp_z is not None) else best_bound
    return {"Chosen": chosen, "Z": z, "Ceiling": ceiling, "Converged": converged, "Status": status,
            "Iterations": iterations, "Columns": sum(len(g["pats"]) for g in G),
            "Seconds": round(_time.perf_counter() - t0, 2)}
