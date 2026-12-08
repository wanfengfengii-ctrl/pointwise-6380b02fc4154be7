import json
from copy import deepcopy
from http.client import RemoteDisconnected

from app.listening.runtime import running_service
from tests.support import RadioCase


class _CatalogueCase(RadioCase):
    programme = "river-hour"
    withdrawal_id = "remove-a"

    def start_service(self):
        self.server = running_service(
            self.data_dir, checkpoint=self.controls.checkpoint, drop_reply=self.drop_reply,
        )
        self.port = self.server.__enter__()

    def drop_reply(self, route, body, status, data):
        if route == "/catalogue/changes":
            drop = self.controls.drop_reply(route, {"request_id": body.get("batch_id")}, status, data)
            if drop:
                self.dropped_batch = deepcopy(data)
            return drop
        return self.controls.drop_reply(route, body, status, data)

    def edition_inputs(self):
        a = self.intake("A", b"ABCD")
        b = self.intake("B", b"DEFG")
        a_clip = {"source_id": a, "start": 1, "end": 3}
        b_clip = {"source_id": b, "start": 1, "end": 3}
        solo = self.call("/proof", clips=[b_clip])["proof_id"]
        mixed = self.call("/proof", clips=[a_clip, b_clip])["proof_id"]
        return a, solo, mixed

    def publish_edition(self, proof_id):
        return self.call("/publish", programme=self.programme, proof_id=proof_id)["revision_id"]

    def remove(self, source_id, stop_after=None):
        body = {"request_id": self.withdrawal_id, "source_id": source_id}
        if stop_after is not None:
            self.controls.defer_once(stop_after, self.withdrawal_id)
            self.assert_pending("/withdraw", **body)
            return None
        return self.call("/withdraw", **body)

    def listed(self):
        return [item["revision_id"] for item in self.call("/catalogue")["items"]]


class CatalogueV1Tests(_CatalogueCase):
    def test_hidden_then_replaced(self):
        a, solo, mixed = self.edition_inputs()
        r1 = self.publish_edition(solo)
        self.assertEqual(self.listed(), [r1])
        r2 = self.publish_edition(mixed)
        self.assertEqual(self.listed(), [r2])
        self.remove(a, "after_withdraw_reserve")
        self.assertEqual(self.listed(), [])
        self.assertTrue(self.call("/source-status", source_id=a)["payload_present"])
        self.restart()
        self.assertEqual(self.listed(), [])
        r3 = self.publish_edition(solo)
        done = self.remove(a)
        self.assertTrue(done["receipt"]["cleared"])
        self.assertEqual(self.listed(), [r3])

    def test_clear_pending_then_public_confirmation(self):
        a, _, mixed = self.edition_inputs()
        self.publish_edition(mixed)
        self.remove(a, "after_withdraw_reserve")
        self.remove(a, "after_source_clear")
        self.assertFalse(self.call("/source-status", source_id=a)["payload_present"])
        self.assertEqual(self.listed(), [])
        self.assert_pending("/lookup", kind="withdraw", request_id=self.withdrawal_id)
        self.restart()
        done = self.remove(a)
        self.assertEqual(self.remove(a), done)
        self.assertEqual(self.call("/lookup", kind="withdraw", request_id=self.withdrawal_id), done)


class CatalogueDeliveryTests(_CatalogueCase):
    def snapshot(self, receiver_id):
        return self.call("/catalogue/snapshot", receiver_id=receiver_id)

    def changes(self, receiver_id, batch_id, expected_status=200):
        return self.call("/catalogue/changes", expected_status, receiver_id=receiver_id, batch_id=batch_id)

    def ack(self, receiver_id, batch_id, expected_status=200):
        return self.call("/catalogue/ack", expected_status, receiver_id=receiver_id, batch_id=batch_id)

    def assert_sequence(self, batch, *expected):
        self.assertEqual(
            [(item["programme"], item["action"], item["revision_id"]) for item in batch["changes"]],
            [(self.programme, action, revision) for action, revision in expected],
        )

    def test_snapshot_between_hide_and_replace(self):
        a, solo, mixed = self.edition_inputs()
        r1 = self.publish_edition(solo)
        first = self.snapshot("desk")
        self.assertEqual([item["revision_id"] for item in first["items"]], [r1])
        self.assert_sequence(self.changes("desk", "all"))
        r2 = self.publish_edition(mixed)
        self.remove(a, "after_withdraw_reserve")
        self.restart()
        hidden = self.snapshot("new-desk")
        self.assertEqual(hidden["items"], [])
        r3 = self.publish_edition(solo)
        self.remove(a)
        all_changes = self.changes("desk", "all")
        self.assert_sequence(all_changes, ("replace", r2), ("hide", r2), ("replace", r3))
        self.assertEqual(self.ack("desk", "all")["to_cursor"], all_changes["to_cursor"])
        self.assertEqual(self.snapshot("desk"), first)
        self.assertEqual(self.snapshot("new-desk"), hidden)
        new_changes = self.changes("new-desk", "following")
        self.assert_sequence(new_changes, ("replace", r3))
        self.assertEqual(self.listed(), [r3])
        print(json.dumps({"from_r1": all_changes, "from_hidden": new_changes}, ensure_ascii=False))

    def test_lost_batch_and_later_down(self):
        a, _, mixed = self.edition_inputs()
        self.changes("missing", "unused", 404)
        self.snapshot("desk")
        r2 = self.publish_edition(mixed)
        self.assert_sequence(self.changes("desk", "first"), ("publish", r2))
        self.ack("desk", "first")
        self.remove(a, "after_withdraw_reserve")
        hidden = self.snapshot("observer")
        self.assertEqual(hidden["items"], [])
        self.controls.drop_once("/catalogue/changes", "lost")
        with self.assertRaises(RemoteDisconnected):
            self.changes("desk", "lost")
        lost = self.dropped_batch
        self.assert_sequence(lost, ("hide", r2))
        self.remove(a, "after_source_clear")
        self.assertFalse(self.call("/source-status", source_id=a)["payload_present"])
        during_clear = self.changes("observer", "public-down")
        self.assert_sequence(during_clear)
        self.assertEqual(during_clear["to_cursor"], hidden["cursor"])
        self.remove(a)
        self.restart()
        self.remove(a)
        self.assertEqual(self.changes("desk", "lost"), lost)
        self.changes("desk", "later", 409)
        self.ack("observer", "lost", 409)
        self.ack("desk", "unknown", 404)
        self.assertEqual(self.ack("desk", "lost")["to_cursor"], lost["to_cursor"])
        later = self.changes("desk", "later")
        self.assert_sequence(later, ("down", r2))
        self.assert_sequence(self.changes("observer", "public-down"), ("down", r2))
        self.assertEqual(self.ack("desk", "later")["to_cursor"], later["to_cursor"])
        self.assertEqual(self.ack("desk", "lost")["to_cursor"], lost["to_cursor"])
        self.assert_sequence(self.changes("desk", "after-down"))
        print(json.dumps({"replayed_hide": lost, "later_down": later}, ensure_ascii=False))
