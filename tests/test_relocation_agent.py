import copy
import http.client
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Thread

from app.access import Actor
from app.db import Store
from app.domain.contracts import POLICY, QUERY, RECORDS, OTHER_POLICY
from app.domain.relocation import recommend
from app.domain.workflow import apply
from app.errors import Conflict, Forbidden
from app.http_api import create_server
from app.inventory import rows_at_head
from tests.support import CatalogCase, PUBLISHER, VIEWER

ROOT = Path(__file__).resolve().parents[1]
BLACKOUT = {"shop": "west-oven", "start": 1015, "end": 1080, "reason": "停电"}
VIEW_TOKEN = "reloc-viewer-token-local-00000000001"
PUBLISH_TOKEN = "reloc-publisher-token-local-000000002"


def slot(identity, shop, category, x, y, start, end, capacity, bookings=()):
    return {"id": identity, "shop": shop, "category": category, "x_km": x, "y_km": y,
            "start": start, "end": end, "capacity": capacity, "bookings": list(bookings)}


def blackout_policy(shop="A", start=1000, end=1200):
    return {**POLICY, "blackouts": [{"shop": shop, "start": start, "end": end, "reason": "停电"}]}


def merge_changes(result, records):
    catalog = {row["id"]: row for row in records}
    for row in result.get("changes", []):
        catalog[row["id"]] = row
    return list(catalog.values())


def bookings_of(records, window_id):
    return next(row["bookings"] for row in records if row["id"] == window_id)


class RelocationDomainTests(unittest.TestCase):
    def test_seed_blackout_recommends_nearest_matching_window(self):
        plan = apply("recommend_relocations", {"minute": 985}, RECORDS, OTHER_POLICY, {})["response"]
        self.assertEqual(plan["status"], "recommended")
        self.assertEqual(plan["affected_tickets"], 1)
        self.assertEqual(plan["moved_tickets"], 1)
        self.assertEqual(plan["kept_tickets"], 0)
        move = plan["moves"][0]
        self.assertEqual(
            (move["ticket"], move["quantity"], move["from"], move["to"]),
            ("HN-18", 2, "MP-01", "MP-02"),
        )
        self.assertEqual(move["category"], "bread")
        self.assertEqual(move["distance_km"], 0.762)
        self.assertEqual(move["start_delta_minutes"], 10)
        self.assertEqual(plan["total_distance_km"], 0.762)
        # MP-04 is another reachable bread window but strictly farther.
        self.assertNotEqual(move["to"], "MP-04")
        self.assertTrue(plan["plan_id"].startswith("RP-"))
        self.assertEqual(len(plan["decision_digest"]), 64)

    def test_recommendation_is_read_only_and_respects_batch_capacity(self):
        before = copy.deepcopy(RECORDS)
        plan = recommend(RECORDS, OTHER_POLICY, now=985)
        self.assertEqual(RECORDS, before)
        by_id = {row["id"]: row for row in RECORDS}
        load = {}
        for move in plan["moves"]:
            load[move["to"]] = load.get(move["to"], 0) + move["quantity"]
        for window_id, units in load.items():
            free = by_id[window_id]["capacity"] - sum(
                b["quantity"] for b in by_id[window_id]["bookings"])
            self.assertLessEqual(units, free)
        # Planning twice yields the identical, deterministic decision.
        self.assertEqual(recommend(RECORDS, OTHER_POLICY, now=985)["decision_digest"],
                         plan["decision_digest"])

    def test_max_moved_count_takes_precedence_over_distance(self):
        # Greedy nearest-first would put O1 on T1 and strand O2; the exact
        # optimum places O2 on T1 (distance 0) and O1 on T2 (distance 1).
        records = [
            slot("S1", "A", "bread", 0.0, 0.0, 1020, 1060, 2, [{"ticket": "O1", "quantity": 1}]),
            slot("S2", "A", "bread", 5.0, 0.0, 1020, 1060, 2, [{"ticket": "O2", "quantity": 1}]),
            slot("T1", "B", "bread", 5.0, 0.0, 1020, 1060, 1),
            slot("T2", "B", "bread", 0.0, 1.0, 1020, 1060, 1),
        ]
        plan = apply("recommend_relocations", {"max_extra_km": 6}, records,
                     blackout_policy(), {})["response"]
        self.assertEqual(plan["moved_tickets"], 2)
        self.assertEqual([(m["ticket"], m["to"]) for m in plan["moves"]],
                         [("O1", "T2"), ("O2", "T1")])
        self.assertEqual(plan["total_distance_km"], 1.0)
        self.assertEqual(plan["kept"], [])

    def test_minimizes_total_distance_among_max_cardinality_plans(self):
        records = [
            slot("S1", "A", "bread", 0.0, 0.0, 1020, 1060, 2, [{"ticket": "A", "quantity": 1}]),
            slot("S2", "A", "bread", 0.0, 2.0, 1020, 1060, 2, [{"ticket": "B", "quantity": 1}]),
            slot("T1", "B", "bread", 0.5, 0.0, 1020, 1060, 5),
            slot("T2", "B", "bread", 0.5, 2.0, 1020, 1060, 5),
        ]
        plan = apply("recommend_relocations", {}, records, blackout_policy(), {})["response"]
        self.assertEqual([(m["ticket"], m["to"]) for m in plan["moves"]],
                         [("A", "T1"), ("B", "T2")])
        self.assertEqual(plan["total_distance_km"], 1.0)

    def test_whole_order_moves_together_and_unserved_keeps_original(self):
        records = [
            slot("S1", "A", "bread", 0.0, 0.0, 1020, 1060, 5,
                 [{"ticket": "BIG", "quantity": 3}]),
            slot("S2", "A", "pastry", 0.0, 0.0, 1020, 1060, 5,
                 [{"ticket": "NONE", "quantity": 1}]),
            slot("T-SMALL", "B", "bread", 1.0, 0.0, 1020, 1060, 2),
            slot("T-BIG", "B", "bread", 2.0, 0.0, 1020, 1060, 5),
            slot("TP-FAR", "B", "pastry", 10.0, 0.0, 1020, 1060, 5),
        ]
        plan = apply("recommend_relocations", {}, records, blackout_policy(), {})["response"]
        self.assertEqual([(m["ticket"], m["to"], m["quantity"]) for m in plan["moves"]],
                         [("BIG", "T-BIG", 3)])
        self.assertEqual([(k["ticket"], k["from"], k["reason"]) for k in plan["kept"]],
                         [("NONE", "S2", "no_feasible_window")])
        # Confirming moves only the feasible whole order; NONE stays put.
        done = apply("confirm_relocations", {"plan": plan}, records, blackout_policy(), {})
        merged = merge_changes(done, records)
        self.assertEqual(bookings_of(merged, "S1"), [])
        self.assertEqual(bookings_of(merged, "T-BIG"), [{"ticket": "BIG", "quantity": 3}])
        self.assertEqual(bookings_of(merged, "T-SMALL"), [])
        self.assertEqual(bookings_of(merged, "S2"), [{"ticket": "NONE", "quantity": 1}])
        self.assertEqual(bookings_of(merged, "TP-FAR"), [])

    def test_original_category_distance_and_time_limits_are_enforced(self):
        def run(case_records, payload=None, policy=None):
            return apply("recommend_relocations", payload or {}, case_records,
                         policy or blackout_policy(), {})["response"]

        category = [
            slot("S1", "A", "bread", 0, 0, 1020, 1060, 5, [{"ticket": "C", "quantity": 1}]),
            slot("T1", "B", "pastry", 0.2, 0, 1020, 1060, 5),
        ]
        plan = run(category)
        self.assertEqual(plan["moves"], [])
        self.assertEqual(plan["kept"][0]["reason"], "no_feasible_window")

        too_far = [
            slot("S1", "A", "bread", 0, 0, 1020, 1060, 5, [{"ticket": "D", "quantity": 1}]),
            slot("T1", "B", "bread", 0.5, 0, 1020, 1060, 5),
        ]
        plan = run(too_far, {"max_extra_km": 0.1})
        self.assertEqual(plan["moves"], [])

        too_late = [
            slot("S1", "A", "bread", 0, 0, 1020, 1060, 5, [{"ticket": "T", "quantity": 1}]),
            slot("T1", "B", "bread", 0.5, 0, 1200, 1240, 5),
        ]
        plan = run(too_late)
        self.assertEqual(plan["moves"], [])

        destination_closed = [
            slot("S1", "A", "bread", 0, 0, 1020, 1060, 5, [{"ticket": "K", "quantity": 1}]),
            slot("T1", "A", "bread", 0.5, 0, 1100, 1140, 5),
        ]
        plan = run(destination_closed)
        self.assertEqual(plan["moves"], [])

        ended = [
            slot("S1", "A", "bread", 0, 0, 1020, 1060, 5, [{"ticket": "E", "quantity": 1}]),
            slot("T1", "B", "bread", 0.5, 0, 1020, 1060, 5),
        ]
        plan = run(ended, {"minute": 1060})
        self.assertEqual(plan["moves"], [])

    def test_confirm_conserves_units_and_ticket_and_retry_does_not_remigrate(self):
        plan = apply("recommend_relocations", {"minute": 985}, RECORDS, OTHER_POLICY, {})["response"]
        done = apply("confirm_relocations", {"plan": plan, "minute": 985},
                      RECORDS, OTHER_POLICY, {})
        self.assertEqual(done["response"]["status"], "confirmed")
        self.assertEqual(done["response"]["moved_tickets"], 1)
        merged = merge_changes(done, RECORDS)
        self.assertEqual(bookings_of(merged, "MP-01"), [])
        self.assertEqual(bookings_of(merged, "MP-02"), [{"ticket": "HN-18", "quantity": 2}])
        # Original fixture records are never mutated by the pure domain call.
        self.assertEqual(bookings_of(RECORDS, "MP-01"), [{"ticket": "HN-18", "quantity": 2}])

        retry = apply("confirm_relocations", {"plan": plan, "minute": 985},
                      merged, OTHER_POLICY, {})
        self.assertEqual(retry["response"]["status"], "already_confirmed")
        self.assertEqual(retry["response"]["already_applied"], 1)
        self.assertNotIn("changes", retry)

        # Replaying against the migrated state keeps totals conserved.
        total_units = sum(b["quantity"] for row in merged for b in row["bookings"])
        self.assertEqual(total_units, 2)

    def test_stale_plan_is_rejected_with_fresh_recommendation(self):
        plan = apply("recommend_relocations", {"minute": 985}, RECORDS, OTHER_POLICY, {})["response"]
        records = copy.deepcopy(RECORDS)
        # A new reservation fills MP-02's four units before confirmation.
        records[1]["bookings"] = [{"ticket": "ZZ-NEW", "quantity": 4}]
        with self.assertRaises(Conflict) as caught:
            apply("confirm_relocations", {"plan": plan, "minute": 985},
                  records, OTHER_POLICY, {})
        self.assertEqual(caught.exception.details["reason"], "recommendation_changed")
        fresh = caught.exception.details["plan"]
        self.assertEqual([(m["ticket"], m["to"]) for m in fresh["moves"]],
                         [("HN-18", "MP-04")])
        # The operator re-confirms the fresh plan and the batch still fits.
        done = apply("confirm_relocations", {"plan": fresh, "minute": 985},
                     records, OTHER_POLICY, {})
        merged = merge_changes(done, records)
        self.assertEqual(bookings_of(merged, "MP-04"), [{"ticket": "HN-18", "quantity": 2}])
        self.assertLessEqual(sum(b["quantity"] for b in bookings_of(merged, "MP-04")), 5)

    def test_empty_plan_confirms_as_noop(self):
        plan = apply("recommend_relocations", {}, RECORDS, POLICY, {})["response"]
        self.assertEqual(plan["affected_tickets"], 0)
        done = apply("confirm_relocations", {"plan": plan}, RECORDS, POLICY, {})
        self.assertEqual(done["response"]["status"], "confirmed")
        self.assertEqual(done["response"]["moved_tickets"], 0)
        self.assertNotIn("changes", done)

    def test_command_aliases_and_universal_entry_point(self):
        for command in ("plan_relocations", "recommend_transfers", "recommend_alternatives",
                        "plan_batch_transfer"):
            plan = apply(command, {}, RECORDS, OTHER_POLICY, {})["response"]
            self.assertEqual(plan["moves"][0]["to"], "MP-02", command)
        universal = apply("batch_relocation", {"action": "recommend"},
                          RECORDS, OTHER_POLICY, {})["response"]
        self.assertEqual(universal["moves"][0]["ticket"], "HN-18")
        plan = universal
        for command in ("confirm_transfers", "confirm_batch_transfer", "apply_relocation_plan"):
            done = apply(command, {"plan": plan}, RECORDS, OTHER_POLICY, {})
            self.assertEqual(done["response"]["status"], "confirmed", command)
            merged = merge_changes(done, RECORDS)
            self.assertEqual(bookings_of(merged, "MP-02"),
                             [{"ticket": "HN-18", "quantity": 2}])

    def test_invalid_inputs_are_structured_value_errors(self):
        with self.assertRaises(ValueError):
            apply("recommend_relocations", {"max_extra_km": 99}, RECORDS, OTHER_POLICY, {})
        with self.assertRaises(ValueError):
            apply("recommend_relocations", {"max_extra_km": True}, RECORDS, OTHER_POLICY, {})
        with self.assertRaises(ValueError):
            apply("confirm_relocations", {}, RECORDS, OTHER_POLICY, {})
        with self.assertRaises(ValueError):
            apply("batch_relocation", {"action": "explode"}, RECORDS, OTHER_POLICY, {})
        with self.assertRaises(ValueError):
            apply("totally_unknown_command", {}, RECORDS, POLICY, {})

    def test_function_style_api_and_digest_tamper_rejection(self):
        from app.domain.relocation import (
            apply_confirmed_plan,
            recommend_alternative_windows,
            recommend_batch,
        )
        plan = recommend_batch(RECORDS, OTHER_POLICY, now=985)
        self.assertEqual(plan["moves"][0]["to"], "MP-02")
        self.assertEqual(
            recommend_alternative_windows(RECORDS, OTHER_POLICY, now=985)["decision_digest"],
            plan["decision_digest"])
        done = apply_confirmed_plan(plan, RECORDS, OTHER_POLICY)
        merged = merge_changes(done, RECORDS)
        self.assertEqual(bookings_of(merged, "MP-02"), [{"ticket": "HN-18", "quantity": 2}])

        tampered = copy.deepcopy(plan)
        tampered["moves"][0]["to"] = "MP-04"
        with self.assertRaisesRegex(ValueError, "decision digest"):
            apply_confirmed_plan(tampered, RECORDS, OTHER_POLICY)


class RelocationServiceTests(CatalogCase):
    def blackout(self, key="blackout-key", actor=PUBLISHER):
        generation = self.seed()
        body = {"command": "blackout_shop", "payload": BLACKOUT, "expected_generation": generation}
        out = self.edit("operate", body, key, actor)
        return generation, out["generation"]

    def relocation_plan(self, expected_generation, key="rec-key", actor=PUBLISHER, payload=None):
        body = {"command": "recommend_relocations",
                "payload": payload if payload is not None else {"minute": 985},
                "expected_generation": expected_generation}
        return self.edit("operate", body, key, actor)

    def stored_rows(self):
        with Store(self.database).transaction() as db:
            return [body for _, _, body in rows_at_head(db)]

    def test_full_flow_search_sees_pre_and_post_batch_capacity(self):
        _, blackout_generation = self.blackout()
        rec = self.relocation_plan(blackout_generation)
        plan = rec["response"]
        self.assertEqual(rec["generation"], blackout_generation)
        self.assertEqual(plan["moves"][0]["to"], "MP-02")

        viewer = Actor("reloc-viewer", "viewer")
        before = self.catalog.search(viewer, {**QUERY, "minute": 985})
        mp02_before = next(item for item in before["items"] if item["id"] == "MP-02")
        self.assertEqual(mp02_before["pickup_units"], 4)

        confirm_body = {"command": "confirm_relocations",
                        "payload": {"plan": plan, "minute": 985},
                        "expected_generation": blackout_generation}
        done = self.edit("operate", confirm_body, "confirm-key")
        self.assertEqual(done["response"]["status"], "confirmed")
        self.assertEqual(done["generation"], blackout_generation + 1)

        after = self.catalog.search(viewer, {**QUERY, "minute": 985})
        mp02_after = next(item for item in after["items"] if item["id"] == "MP-02")
        self.assertEqual(mp02_after["pickup_units"], 2)

        by_id = {row["id"]: row for row in self.stored_rows()}
        self.assertEqual(by_id["MP-01"]["bookings"], [])
        self.assertEqual(by_id["MP-02"]["bookings"], [{"ticket": "HN-18", "quantity": 2}])

        actions = [event["action"] for event in self.catalog.events(PUBLISHER)]
        self.assertEqual(actions.count("operate"), 3)

    def test_viewer_can_recommend_but_cannot_confirm(self):
        _, blackout_generation = self.blackout()
        rec = self.catalog.edit(
            VIEWER, "operate",
            {"command": "recommend_relocations", "payload": {},
             "expected_generation": blackout_generation},
            "viewer-rec-key")
        self.assertEqual(rec["response"]["moved_tickets"], 1)
        with self.assertRaises(Forbidden):
            self.catalog.edit(
                VIEWER, "operate",
                {"command": "confirm_relocations", "payload": {"plan": rec["response"]},
                 "expected_generation": blackout_generation},
                "viewer-confirm-key")

    def test_same_confirm_key_retry_replays_one_migration(self):
        _, blackout_generation = self.blackout()
        plan = self.relocation_plan(blackout_generation, "rec-key")["response"]
        body = {"command": "confirm_relocations",
                "payload": {"plan": plan, "minute": 985},
                "expected_generation": blackout_generation}
        first = self.edit("operate", body, "shared-confirm-key")
        second = self.edit("operate", body, "shared-confirm-key")
        self.assertEqual(first, second)
        by_id = {row["id"]: row for row in self.stored_rows()}
        self.assertEqual(by_id["MP-01"]["bookings"], [])
        self.assertEqual(by_id["MP-02"]["bookings"], [{"ticket": "HN-18", "quantity": 2}])
        actions = [event["action"] for event in self.catalog.events(PUBLISHER)]
        self.assertEqual(actions.count("operate"), 3)

    def test_concurrent_reserve_and_confirm_never_overbook(self):
        _, blackout_generation = self.blackout()
        plan = self.relocation_plan(blackout_generation, "rec-key")["response"]
        gate = Barrier(2)

        def confirm():
            gate.wait(timeout=5)
            try:
                out = self.edit("operate", {
                    "command": "confirm_relocations",
                    "payload": {"plan": plan, "minute": 985},
                    "expected_generation": blackout_generation}, "race-confirm-key")
                return ("ok", out["generation"])
            except Conflict as error:
                return ("conflict", str(error))

        def reserve():
            gate.wait(timeout=5)
            try:
                out = self.edit("operate", {
                    "command": "reserve_pickup",
                    "payload": {"id": "MP-02", "ticket": "RACE-1", "quantity": 4, "minute": 985},
                    "expected_generation": blackout_generation}, "race-reserve-key")
                return ("ok", out["generation"])
            except Conflict as error:
                return ("conflict", str(error))

        with ThreadPoolExecutor(max_workers=2) as pool:
            confirm_future = pool.submit(confirm)
            reserve_future = pool.submit(reserve)
            outcomes = [confirm_future.result(timeout=20), reserve_future.result(timeout=20)]
        self.assertEqual(sorted(kind for kind, _ in outcomes), ["conflict", "ok"])

        rows = self.stored_rows()
        tickets = []
        for row in rows:
            used = sum(booking["quantity"] for booking in row["bookings"])
            self.assertLessEqual(used, row["capacity"], f"{row['id']} overbooked")
            tickets.extend(booking["ticket"] for booking in row["bookings"])
        self.assertEqual(len(tickets), len(set(tickets)))
        self.assertIn("HN-18", tickets)
        self.assertEqual(self.catalog.status()["generation"], blackout_generation + 1)

    def test_concurrent_identical_confirm_retries_share_one_migration(self):
        _, blackout_generation = self.blackout()
        plan = self.relocation_plan(blackout_generation, "rec-key")["response"]
        body = {"command": "confirm_relocations",
                "payload": {"plan": plan, "minute": 985},
                "expected_generation": blackout_generation}
        workers = 4
        gate = Barrier(workers)

        def retry(_):
            gate.wait(timeout=5)
            return self.edit("operate", body, "concurrent-confirm-key")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(retry, range(workers)))
        self.assertEqual(results, [results[0]] * workers)
        by_id = {row["id"]: row for row in self.stored_rows()}
        self.assertEqual(by_id["MP-01"]["bookings"], [])
        self.assertEqual(by_id["MP-02"]["bookings"], [{"ticket": "HN-18", "quantity": 2}])


class RelocationHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER,
                  PUBLISH_TOKEN: Actor("http-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, path, token=None, body=None, key=None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request("POST", path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def operate(self, command, payload, expected, token, key):
        return self.request("/v1/operate", token,
                            {"command": command, "payload": payload,
                             "expected_generation": expected}, key)

    def test_http_recommend_confirm_auth_and_retry(self):
        status, body = self.operate("blackout_shop", BLACKOUT, self.generation,
                                    PUBLISH_TOKEN, "http-blackout")
        self.assertEqual(status, 200, body)
        blackout_generation = body["generation"]
        self.assertEqual(blackout_generation, self.generation + 1)

        status, body = self.operate("recommend_relocations", {"minute": 985},
                                    blackout_generation, VIEW_TOKEN, "http-rec")
        self.assertEqual(status, 200, body)
        plan = body["response"]
        self.assertEqual(plan["moves"][0]["to"], "MP-02")

        status, body = self.operate("confirm_relocations", {"plan": plan, "minute": 985},
                                    blackout_generation, VIEW_TOKEN, "http-viewer-confirm")
        self.assertEqual(status, 403)
        self.assertIn("error", body)

        confirm_body_payload = {"plan": plan, "minute": 985}
        status, body = self.operate("confirm_relocations", confirm_body_payload,
                                    blackout_generation, PUBLISH_TOKEN, "http-confirm")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["response"]["status"], "confirmed")
        self.assertEqual(body["generation"], blackout_generation + 1)

        # Timeout-style retry with the same key and content replays the result.
        status, retry_body = self.operate("confirm_relocations", confirm_body_payload,
                                          blackout_generation, PUBLISH_TOKEN, "http-confirm")
        self.assertEqual(status, 200, retry_body)
        self.assertEqual(retry_body, body)


class RelocationCliTests(CatalogCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            cwd=str(ROOT), capture_output=True, text=True, timeout=15)

    def stored_rows(self):
        with Store(self.database).transaction() as db:
            return [body for _, _, body in rows_at_head(db)]

    def test_cli_relocation_recommend_and_confirm(self):
        self.seed()
        blackout = self.run_cli("operate", str(ROOT / "examples" / "operation.json"),
                               "--key", "cli-blackout-relocation")
        self.assertEqual(blackout.returncode, 0, blackout.stderr)
        blackout_out = json.loads(blackout.stdout)
        self.assertEqual(blackout_out["generation"], 2)

        rec_path = self.database.parent / "relocation-rec.json"
        rec_path.write_text(json.dumps({
            "command": "recommend_relocations",
            "payload": {"minute": 985},
            "expected_generation": 2,
        }), encoding="utf-8")
        recommended = self.run_cli("operate", str(rec_path), "--key", "cli-rec-relocation")
        self.assertEqual(recommended.returncode, 0, recommended.stderr)
        plan = json.loads(recommended.stdout)["response"]
        self.assertEqual(plan["moves"][0]["to"], "MP-02")

        confirm_path = self.database.parent / "relocation-confirm.json"
        confirm_path.write_text(json.dumps({
            "command": "confirm_relocations",
            "payload": {"plan": plan, "minute": 985},
            "expected_generation": 2,
        }), encoding="utf-8")
        confirmed = self.run_cli("operate", str(confirm_path), "--key", "cli-confirm-relocation")
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        out = json.loads(confirmed.stdout)
        self.assertEqual(out["response"]["status"], "confirmed")
        self.assertEqual(out["generation"], 3)

        by_id = {row["id"]: row for row in self.stored_rows()}
        self.assertEqual(by_id["MP-02"]["bookings"], [{"ticket": "HN-18", "quantity": 2}])


if __name__ == "__main__":
    unittest.main()
