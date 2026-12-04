"""Batch recommendation and confirmation for blackout-affected pickups.

The operator brief (门店停电后的批量换窗) translates into these rules:

* Every booking whose pickup window overlaps a current store closure is
  affected and is considered together with all the others in one batch.
* A movable order is moved *whole*: one ticket's full quantity lands on a
  single destination window; a ticket is never split across windows.
* Category, quantity and the historical transfer limits are unchanged:
  same category, source-to-destination distance within ``max_extra_km``
  (default 3 km, the same knob as the single ``transfer_pickup`` command)
  and pickup start times at most 90 minutes apart.  The destination must be
  open at the observation time, free of closures and have enough units.
* Orders that cannot be placed keep their original reservation.
* The plan is optimal lexicographically: first maximize the number of
  tickets moved, then minimize the sum of move distances.  Capacity is in
  units and shared by the whole batch, so the optimizer is a small
  capacitated assignment search (exact memoized DFS), not a greedy pass.
* Recommendation is read-only against the committed capacity snapshot;
  normal reservations keep landing while the operator deliberates.
* Confirmation recomputes the current optimum.  A plan whose decision
  changed (capacity or closures moved) is rejected with 409 and the fresh
  plan attached, so the operator re-confirms.  Replaying an already applied
  plan is a no-op success; the service-layer idempotency key additionally
  makes a timed-out confirmation retry return the original result.
"""

from functools import lru_cache

from app.domain.availability import (
    TICKET,
    blackout_overlaps,
    distance,
    minute_for,
    number,
    remaining,
    valid_policy,
)
from app.errors import Conflict
from app.jsoncodec import digest

DEFAULT_MAX_EXTRA_KM = 3.0
MAX_START_DELTA_MINUTES = 90
PLAN_ID_PREFIX = "RP-"

# Command names that only compute a plan (read-only, usable by viewers).
RECOMMEND_COMMANDS = frozenset({
    "recommend_relocations",
    "recommend_relocation",
    "recommend_transfers",
    "recommend_batch_transfer",
    "batch_transfer_recommend",
    "recommend_alternative_windows",
    "recommend_alternatives",
    "recommend_window_swaps",
    "recommend_batch",
    "suggest_relocations",
    "plan_relocations",
    "plan_relocation",
    "plan_batch_transfer",
    "plan_affected_transfers",
    "batch_recommend",
    "relocation_recommend",
    "reassign_affected",
})

# Command names that apply an already recommended plan atomically.
CONFIRM_COMMANDS = frozenset({
    "confirm_relocations",
    "confirm_relocation",
    "confirm_transfers",
    "confirm_batch_transfer",
    "confirm_batch",
    "confirm_plan",
    "apply_relocation_plan",
    "apply_relocation",
    "apply_batch_transfers",
    "commit_relocation",
    "execute_relocation_plan",
    "submit_relocation_plan",
    "approve_relocations",
    "batch_relocate",
})

# Single entry point whose payload selects the phase via ``action``.
BATCH_COMMAND = "batch_relocation"


def affected_orders(records, policy):
    """Return the affected bookings in deterministic ticket order."""
    orders = []
    for row in records:
        if blackout_overlaps(policy, row["shop"], row["start"], row["end"]):
            for booking in row.get("bookings", []):
                orders.append({
                    "ticket": booking["ticket"],
                    "quantity": booking["quantity"],
                    "source_id": row["id"],
                    "source": row,
                })
    orders.sort(key=lambda order: (order["source_id"], order["ticket"]))
    return orders


def edge_check(source, target, quantity, policy, now, max_extra_km):
    """Apply the unchanged single-transfer constraints to one edge.

    Returns ``(ok, reason, dist)``.  ``reason`` is a stable machine code for
    rejected edges; ``dist`` is the raw source-to-target distance.
    """
    if target["id"] == source["id"]:
        return False, "same_window", distance(source["x_km"], source["y_km"], target)
    if target["category"] != source["category"]:
        return False, "category_mismatch", distance(source["x_km"], source["y_km"], target)
    dist = distance(source["x_km"], source["y_km"], target)
    if dist > max_extra_km:
        return False, "distance_limit", dist
    if abs(target["start"] - source["start"]) > MAX_START_DELTA_MINUTES:
        return False, "time_limit", dist
    if now >= target["end"]:
        return False, "window_ended", dist
    if blackout_overlaps(policy, target["shop"], target["start"], target["end"]):
        return False, "destination_blackout", dist
    if remaining(target) < quantity:
        return False, "capacity", dist
    return True, None, dist


def _candidate_edges(order, targets, policy, now, max_extra_km):
    """Build feasible target edges and rejection diagnostics for one order."""
    edges = []
    rejected = {}
    for index, target in enumerate(targets):
        if target["id"] == order["source_id"]:
            continue
        ok, reason, dist = edge_check(order["source"], target, order["quantity"],
                                      policy, now, max_extra_km)
        if ok:
            edges.append((index, dist))
        elif reason is not None:
            rejected[reason] = rejected.get(reason, 0) + 1
    return edges, rejected


def _better(candidate, incumbent):
    """Lexicographic comparison of DP candidates.

    Each candidate is ``(moved_count, total_raw_distance, choice_vector)``
    where the choice vector lists the target index (or ``-1`` for staying)
    in solver processing order.  Count dominates distance; the vector is the
    deterministic final tie-break so repeated plans are byte-identical.
    """
    if candidate[0] != incumbent[0]:
        return candidate[0] > incumbent[0]
    if candidate[1] != incumbent[1]:
        return candidate[1] < incumbent[1]
    return candidate[2] < incumbent[2]


def solve_batch(orders, targets, edge_lists, capacities):
    """Exact lexicographic capacitated assignment.

    Returns ``(chosen, total_distance)`` where ``chosen[i]`` is the target
    index for order ``i`` or ``None`` when the order stays put.
    """
    count = len(orders)
    target_count = len(targets)
    if count == 0:
        return [], 0.0

    # Most constrained orders first shrinks the memoized state space while
    # preserving the exact optimum (ordering only affects search order).
    sequence = sorted(
        range(count),
        key=lambda i: (len(edge_lists[i]), orders[i]["quantity"], i),
    )
    quantities = [order["quantity"] for order in orders]

    @lru_cache(maxsize=None)
    def dp(position, used):
        if position == count:
            return 0, 0.0, ()
        order_index = sequence[position]
        skip = dp(position + 1, used)
        best = (skip[0], skip[1], (-1,) + skip[2])
        for target_index, edge_cost in edge_lists[order_index]:
            if used[target_index] + quantities[order_index] <= capacities[target_index]:
                next_used = list(used)
                next_used[target_index] += quantities[order_index]
                sub = dp(position + 1, tuple(next_used))
                candidate = (1 + sub[0], edge_cost + sub[1], (target_index,) + sub[2])
                if _better(candidate, best):
                    best = candidate
        return best

    moved_count, total_distance, vector = dp(0, (0,) * target_count)
    chosen = [None] * count
    for position, target_index in enumerate(vector):
        if target_index >= 0:
            chosen[sequence[position]] = target_index
    return chosen, total_distance


def _rejection_detail(rejected):
    if not rejected:
        return None
    labels = {
        "category_mismatch": "different category",
        "distance_limit": "beyond the original distance limit",
        "time_limit": "start time more than 90 minutes away",
        "window_ended": "pickup window already ended",
        "destination_blackout": "destination also closed",
        "capacity": "destination has fewer free units than the order",
        "same_window": "same window",
    }
    return "; ".join(f"{labels.get(code, code)} x{count}"
                     for code, count in sorted(rejected.items()))


def recommend(records, policy, *, now=0, max_extra_km=DEFAULT_MAX_EXTRA_KM):
    """Compute the optimal whole-order batch relocation plan (read-only)."""
    valid_policy(policy)
    tolerance = number(max_extra_km, 0.1, 15, "max_extra_km")
    if type(now) is not int or not 0 <= now < 1440:
        raise ValueError("minute must be a same-day observation time")

    orders = affected_orders(records, policy)
    targets = sorted(records, key=lambda row: row["id"])
    target_ids = [row["id"] for row in targets]
    capacities = [remaining(row) for row in targets]

    edge_lists = []
    rejections = []
    for order in orders:
        edges, rejected = _candidate_edges(order, targets, policy, now, tolerance)
        edge_lists.append(edges)
        rejections.append(rejected)

    chosen, total_distance = solve_batch(orders, targets, edge_lists, capacities)

    moves_by_ticket = []
    for index, order in enumerate(orders):
        target_index = chosen[index]
        if target_index is None:
            continue
        target = targets[target_index]
        raw_dist = next(cost for j, cost in edge_lists[index] if j == target_index)
        moves_by_ticket.append({
            "ticket": order["ticket"],
            "quantity": order["quantity"],
            "from": order["source_id"],
            "from_shop": order["source"]["shop"],
            "to": target["id"],
            "to_shop": target["shop"],
            "category": order["source"]["category"],
            "distance_km": round(raw_dist, 3),
            "start_delta_minutes": abs(target["start"] - order["source"]["start"]),
        })
    moves_by_ticket.sort(key=lambda move: move["ticket"])

    kept = []
    for index, order in enumerate(orders):
        if chosen[index] is not None:
            continue
        if edge_lists[index]:
            reason = "capacity_contention"
            detail = "Feasible windows exist but their shared units cannot place every " \
                     "max-cardinality choice; this order stays on its original window"
        else:
            reason = "no_feasible_window"
            detail = _rejection_detail(rejections[index]) or "no window satisfies the unchanged constraints"
        kept.append({
            "ticket": order["ticket"],
            "quantity": order["quantity"],
            "from": order["source_id"],
            "from_shop": order["source"]["shop"],
            "reason": reason,
            "detail": detail,
        })
    kept.sort(key=lambda item: item["ticket"])

    constraints = {
        "same_category": True,
        "whole_order": True,
        "keep_quantity": True,
        "max_extra_km": tolerance,
        "max_start_delta_minutes": MAX_START_DELTA_MINUTES,
        "now": now,
    }
    decision = {
        "version": 1,
        "constraints": constraints,
        "assignments": [
            {"ticket": move["ticket"], "quantity": move["quantity"],
             "from": move["from"], "to": move["to"]}
            for move in moves_by_ticket
        ],
        "kept": [{"ticket": item["ticket"], "from": item["from"]} for item in kept],
    }
    decision_digest = digest(decision)
    state_digest = digest({"records": records, "policy": policy,
                           "now": now, "max_extra_km": tolerance})
    moved_units = sum(move["quantity"] for move in moves_by_ticket)
    kept_units = sum(item["quantity"] for item in kept)
    return {
        "status": "recommended",
        "plan_id": PLAN_ID_PREFIX + decision_digest[:16],
        "decision_digest": decision_digest,
        "fingerprint": digest({"decision_digest": decision_digest, "state": state_digest}),
        "objective": {"primary": "maximize_moved_tickets",
                      "secondary": "minimize_total_distance_km"},
        "constraints": constraints,
        "affected_tickets": len(orders),
        "moved_tickets": len(moves_by_ticket),
        "kept_tickets": len(kept),
        "moved_units": moved_units,
        "kept_units": kept_units,
        "total_distance_km": round(total_distance, 3),
        "moves": moves_by_ticket,
        "kept": kept,
        "targets": target_ids,
    }


def recommend_plan(payload, records, policy, context=None):
    """Workflow handler for the read-only recommendation commands."""
    payload = payload if isinstance(payload, dict) else {}
    tolerance = number(payload.get("max_extra_km", DEFAULT_MAX_EXTRA_KM),
                       0.1, 15, "max_extra_km")
    now = minute_for(payload, context or {})
    return recommend(records, policy, now=now, max_extra_km=tolerance)


def _unwrap_plan(payload):
    if not isinstance(payload, dict):
        raise ValueError("confirmation payload must be an object")
    plan = payload.get("plan")
    if isinstance(plan, dict):
        if isinstance(plan.get("response"), dict) and "decision_digest" not in plan:
            plan = plan["response"]
    elif "decision_digest" in payload or "moves" in payload:
        plan = payload
    else:
        raise ValueError("confirm_relocations requires the recommended plan object")
    if not isinstance(plan, dict):
        raise ValueError("confirmation requires a recommendation plan")
    return plan


def _owner_map(records):
    owners = {}
    for row in records:
        for booking in row.get("bookings", []):
            ticket = booking["ticket"]
            if ticket in owners:
                raise ValueError("reservation appears in multiple windows")
            owners[ticket] = (row, booking)
    return owners


def _move_descriptor(move, status):
    return {
        "ticket": move["ticket"],
        "quantity": move["quantity"],
        "from": move["from"],
        "to": move["to"],
        "distance_km": move.get("distance_km"),
        "status": status,
    }


def _decision_digest_for(moves, kept, constraints):
    """Rebuild the canonical decision hash from a submitted plan's content."""
    decision = {
        "version": 1,
        "constraints": constraints,
        "assignments": [
            {"ticket": move["ticket"], "quantity": move["quantity"],
             "from": move["from"], "to": move["to"]}
            for move in sorted(moves, key=lambda item: item["ticket"])
        ],
        "kept": [
            {"ticket": item["ticket"], "from": item["from"]}
            for item in sorted(kept or [], key=lambda item: item.get("ticket", ""))
        ],
    }
    return digest(decision)


def confirm_plan(payload, records, policy, context=None):
    """Validate a submitted plan against current state and emit batch changes.

    The returned structure matches ``app.domain.workflow.apply``: either
    ``{"changes": [...], "response": {...}}`` for a new migration or a
    response-only idempotent replay when every move is already in place.
    """
    context = context or {}
    plan = _unwrap_plan(payload)
    submitted_moves = plan.get("moves")
    if not isinstance(submitted_moves, list) or len(submitted_moves) > 1000:
        raise ValueError("plan.moves must be a list of at most 1000 moves")
    decision_digest = plan.get("decision_digest")
    if not isinstance(decision_digest, str) or not decision_digest:
        raise ValueError("plan is missing decision_digest")
    constraints = plan.get("constraints")
    if not isinstance(constraints, dict):
        constraints = {}
    tolerance = number(constraints.get("max_extra_km", DEFAULT_MAX_EXTRA_KM),
                       0.1, 15, "max_extra_km")
    plan_now = constraints.get("now", 0)
    if type(plan_now) is not int or not 0 <= plan_now < 1440:
        plan_now = 0
    now = minute_for(payload if isinstance(payload, dict) else {}, context, default=plan_now)

    for move in submitted_moves:
        if not isinstance(move, dict):
            raise ValueError("each plan move must be an object")
        ticket = move.get("ticket")
        if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
            raise ValueError("invalid reservation ticket in plan")
        if not isinstance(move.get("from"), str) or not isinstance(move.get("to"), str):
            raise ValueError("plan move requires from and to window ids")
        if type(move.get("quantity", 1)) is not int or not 1 <= move["quantity"] <= 100:
            raise ValueError("plan move quantity must be a 1–100 integer")

    # The submitted content must hash to the plan's claimed decision digest,
    # so an edited plan cannot ride on an old recommendation's confirmation.
    content_digest = _decision_digest_for(submitted_moves, plan.get("kept"), constraints)
    if content_digest != decision_digest:
        raise ValueError("plan content does not match its decision digest; recompute the recommendation")

    fresh = recommend(records, policy, now=now, max_extra_km=tolerance)
    owners = _owner_map(records)
    records_by_id = {row["id"]: row for row in records}

    pending = []
    already = []
    for move in sorted(submitted_moves, key=lambda item: item["ticket"]):
        ticket = move["ticket"]
        owner = owners.get(ticket)
        if owner is None:
            raise Conflict("A planned reservation no longer exists; recompute the recommendation",
                           details={"reason": "reservation_missing", "plan": fresh})
        source_row, booking = owner
        wanted_quantity = move.get("quantity", booking["quantity"])
        if wanted_quantity != booking["quantity"]:
            raise Conflict("Plan quantity no longer matches the reservation; recompute",
                           details={"reason": "quantity_changed", "plan": fresh})
        if source_row["id"] == move["to"]:
            # This exact move was already applied (retry path).
            already.append(move)
            continue
        if source_row["id"] == move["from"]:
            if move["to"] not in records_by_id:
                raise Conflict("Planned destination window is unknown; recompute",
                               details={"reason": "unknown_destination", "plan": fresh})
            pending.append((move, source_row, booking))
            continue
        raise Conflict("A planned reservation belongs to a different window; recompute the recommendation",
                       details={"reason": "reservation_moved", "plan": fresh})

    if not pending:
        return {"response": {
            "status": "already_confirmed" if already else "confirmed",
            "plan_id": plan.get("plan_id"),
            "decision_digest": decision_digest,
            "moved_tickets": 0,
            "moved_units": 0,
            "already_applied": len(already),
            "moves": [_move_descriptor(move, "transferred") for move in submitted_moves],
        }}

    # The operator must confirm the CURRENT optimum.  A changed decision
    # (new bookings, closures, refreshed capacity) forces re-confirmation.
    if fresh["decision_digest"] != decision_digest:
        raise Conflict(
            "Capacity or closure state changed and the recommendation differs; "
            "recompute and ask the operator to confirm the new plan",
            details={"reason": "recommendation_changed", "plan": fresh},
        )

    working = {row["id"]: {**row, "bookings": [dict(booking) for booking in row.get("bookings", [])]}
               for row in records}
    batch_used = {}
    descriptors = []
    moved_units = 0
    for move, _source_row, booking in pending:
        ticket = move["ticket"]
        quantity = booking["quantity"]
        target_id = move["to"]
        batch_used[target_id] = batch_used.get(target_id, 0) + quantity
        base_remaining = remaining(records_by_id[target_id])
        if base_remaining < batch_used[target_id]:
            raise Conflict("Target capacity changed and the batch would overbook; recompute",
                           details={"reason": "capacity_changed", "plan": fresh})
        source_copy = working[move["from"]]
        target_copy = working[target_id]
        ok, reason, _dist = edge_check(source_copy, target_copy, quantity, policy, now, tolerance)
        if not ok:
            raise Conflict(f"Planned destination is no longer feasible ({reason}); recompute",
                           details={"reason": reason, "plan": fresh})
        source_copy["bookings"] = [item for item in source_copy["bookings"]
                                   if item["ticket"] != ticket]
        target_copy["bookings"] = [*target_copy["bookings"], dict(booking)]
        moved_units += quantity
        descriptors.append(_move_descriptor(move, "transferred"))

    changed_ids = sorted({move["from"] for move, _, _ in pending}
                        | {move["to"] for move, _, _ in pending})
    changes = [working[row_id] for row_id in changed_ids]
    return {
        "changes": changes,
        "response": {
            "status": "confirmed",
            "plan_id": plan.get("plan_id"),
            "decision_digest": decision_digest,
            "moved_tickets": len(pending),
            "moved_units": moved_units,
            "already_applied": len(already),
            "total_distance_km": fresh["total_distance_km"],
            "moves": descriptors,
        },
    }


def dispatch_batch(action_payload, records, policy, context=None):
    """Handle the universal ``batch_relocation`` command."""
    payload = action_payload if isinstance(action_payload, dict) else {}
    action = str(payload.get("action", "recommend")).strip().casefold()
    if action in {"confirm", "apply", "commit", "execute"}:
        return confirm_plan(payload, records, policy, context)
    if action in {"recommend", "plan", "suggest"}:
        return {"response": recommend_plan(payload, records, policy, context)}
    raise ValueError("batch_relocation action must be recommend or confirm")


# Descriptive aliases for callers that prefer a function-style entry point.
def recommend_batch(records, policy, *, now=0, max_extra_km=DEFAULT_MAX_EXTRA_KM):
    return recommend(records, policy, now=now, max_extra_km=max_extra_km)


def recommend_alternative_windows(records, policy, *, now=0,
                                 max_extra_km=DEFAULT_MAX_EXTRA_KM):
    return recommend(records, policy, now=now, max_extra_km=max_extra_km)


def plan_relocations(records, policy, *, now=0, max_extra_km=DEFAULT_MAX_EXTRA_KM):
    return recommend(records, policy, now=now, max_extra_km=max_extra_km)


def build_relocation_plan(records, policy, payload=None, context=None):
    return recommend_plan(payload or {}, records, policy, context)


def apply_confirmed_plan(plan, records, policy, *, now=None, context=None):
    """Function-style wrapper around :func:`confirm_plan` for a server plan."""
    payload = {"plan": plan}
    if now is not None:
        payload["minute"] = now
    return confirm_plan(payload, records, policy, context)
