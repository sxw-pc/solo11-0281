import json
from pathlib import Path
import tempfile
import unittest

import cloudcourt
from cloudcourt.store import connect, many, one, replay
from cloudcourt.thaw_audit import audit

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
BASE = (("pool", "pool"), ("session", "session"), ("handoff", "plan"),
        ("thaw", "fence"), ("pool", "released"), ("handoff", "ready"))


class ThawAuditTest(unittest.TestCase):
    def test_fenced_gateway_can_be_restored_without_reviving_a_return(self):
        with tempfile.TemporaryDirectory() as folder:
            cases = audit(Path(folder) / "isolated")
            self.assertEqual(cases["restore"]["owner"]["gateway"], "source")
            self.assertEqual(cases["continue"]["owner"]["gateway"], "target")
            auto = cases["auto"]["trace"]
            manual = cases["restore"]["trace"]
            self.assertEqual(auto["auto"], manual["manual"])
            for stage in ("renew", "old-probe", "loan-probes", "late-target"):
                self.assertEqual(auto[stage], manual[stage])
            self.assertTrue(cases["restore"]["cold_replay"]["verified"])
            self.assertTrue(cases["auto"]["cold_replay"]["verified"])


class AutoThawTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite"
        self.db = connect(str(self.path))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def fixture(self, module, name):
        rows = json.loads((FIXTURES / f"thaw-{name}.json").read_text(encoding="utf-8"))
        return [cloudcourt.MODULES[module].run(self.db, row) for row in rows]

    def base(self, release=True):
        for module, name in BASE:
            if name == "released" and not release:
                continue
            self.fixture(module, name)

    def auto_restore(self, event_id="auto-thaw", at=16, plan="plan"):
        return cloudcourt.thaw.run(self.db, {"event_id": event_id, "op": "restore",
                                             "plan": plan, "at": at})

    def test_auto_restore_needs_no_block_status_and_restores_service(self):
        self.base()
        result = self.auto_restore()
        self.assertEqual(result, {"decision": "source_active", "gateway": "source",
                                  "blocks": {"expired": "draining", "retained": "loaned",
                                             "returned": "released", "stable": "guaranteed"}})
        self.assertEqual(one(self.db, "SELECT gateway,generation,status FROM egress_ips"),
                         {"gateway": "source", "generation": 1, "status": "active"})
        self.assertEqual(self.fixture("session", "renew"), [{"decision": "mapping_renewed"}])
        self.assertEqual(self.fixture("pool", "old-probe"), [{"decision": "spare_reserved"}])
        self.assertEqual(self.fixture("session", "loan-probes"),
                         [{"decision": "mapping_active", "outside_port": 45004},
                          {"decision": "mapping_denied"}])
        # The ready receipt stays in the audit trail but its plan can no longer promote.
        self.assertEqual(one(self.db, "SELECT status FROM transfer_receipts WHERE id='ready'")["status"],
                         "accepted")
        self.assertEqual(self.fixture("handoff", "late-target"), [{"decision": "promote_denied"}])
        self.assertEqual(one(self.db, "SELECT gateway,generation,status FROM egress_ips")["gateway"], "source")

    def test_continue_then_restore_is_refused_without_state_change(self):
        self.base()
        self.assertEqual(self.fixture("handoff", "forward"),
                         [{"decision": "new_gateway_active", "generation": 2}])
        before = many(self.db, "SELECT id,status FROM port_blocks ORDER BY id")
        self.assertEqual(self.auto_restore(event_id="late-restore"),
                         {"decision": "thaw_denied", "reason": "owner-moved"})
        self.assertEqual(one(self.db, "SELECT gateway,generation,status FROM egress_ips"),
                         {"gateway": "target", "generation": 2, "status": "active"})
        self.assertEqual(many(self.db, "SELECT id,status FROM port_blocks ORDER BY id"), before)
        self.assertEqual(self.fixture("session", "renew"), [{"decision": "renew_denied"}])
        # A promoted handoff keeps serving new sessions on its target generation.
        self.assertEqual(self.fixture("pool", "new-target"), [{"decision": "block_reserved", "ports": 1}])
        self.assertEqual(self.fixture("session", "new-session"),
                         [{"decision": "mapping_active", "outside_port": 45003}])

    def test_restore_before_and_after_real_release_differ(self):
        # After the native release landed the block stays released; restoring it
        # would revive a returned block, so the snapshot must not be replayed.
        self.base(release=True)
        after = self.auto_restore(event_id="after")["blocks"]
        self.assertEqual(after["returned"], "released")
        self.assertEqual(after["stable"], "guaranteed")
        self.assertEqual(after["retained"], "loaned")
        self.assertEqual(after["expired"], "draining")

        self.db.close()
        self.db = connect(str(Path(self.tmp.name) / "before.sqlite"))
        self.base(release=False)
        # Fencing drained the un-released loan; nothing has released it yet.
        self.assertEqual(one(self.db, "SELECT status FROM port_blocks WHERE id='returned'")["status"], "draining")
        before = self.auto_restore(event_id="before")["blocks"]
        self.assertEqual(before["returned"], "loaned")
        self.assertEqual(one(self.db, "SELECT status FROM port_blocks WHERE id='returned'")["status"], "loaned")
        self.assertEqual(before["stable"], "guaranteed")
        self.assertEqual(before["retained"], "loaned")
        self.assertEqual(before["expired"], "draining")
        # The un-released block cannot be re-spared; expired loan still rejects.
        self.assertEqual(self.fixture("pool", "old-probe"), [{"decision": "spare_denied"}])
        self.assertEqual(self.fixture("session", "loan-probes"),
                         [{"decision": "mapping_active", "outside_port": 45004},
                          {"decision": "mapping_denied"}])

    def test_snapshot_replay_revives_returned_block_while_auto_does_not(self):
        self.base()
        self.assertEqual(self.fixture("thaw", "snapshot")[0]["blocks"]["returned"], "loaned")
        self.assertEqual(self.fixture("pool", "old-probe"), [{"decision": "spare_denied"}])

    def test_duplicate_event_and_late_plan_events_keep_ownership(self):
        self.base()
        first = self.auto_restore()
        count = one(self.db, "SELECT COUNT(*) n FROM events")["n"]
        # Same event resent is idempotent; identical result, no second mutation.
        self.assertEqual(self.auto_restore(), first)
        self.assertEqual(one(self.db, "SELECT COUNT(*) n FROM events")["n"], count)
        # A fresh retraction attempt against the now-active owner is refused.
        self.assertEqual(self.auto_restore(event_id="auto-again"),
                         {"decision": "thaw_denied", "reason": "owner-moved"})
        # Late and duplicate original handoff events cannot reclaim the plan.
        self.assertEqual(self.fixture("handoff", "late-target"), [{"decision": "promote_denied"}])
        replay_ready = cloudcourt.handoff.run(self.db, json.loads(
            (FIXTURES / "thaw-ready.json").read_text(encoding="utf-8"))[0])
        self.assertEqual(replay_ready, {"decision": "target_ready"})  # replay of stored event id
        self.assertEqual(one(self.db, "SELECT gateway,generation,status FROM egress_ips"),
                         {"gateway": "source", "generation": 1, "status": "active"})
        self.assertEqual(self.fixture("session", "renew"), [{"decision": "mapping_renewed"}])
        self.assertTrue(replay(str(self.path))["verified"])

    def test_cold_replay_matches_after_auto_restore(self):
        self.base()
        self.auto_restore()
        self.fixture("session", "renew")
        self.fixture("pool", "old-probe")
        self.fixture("session", "loan-probes")
        self.fixture("handoff", "late-target")
        check = replay(str(self.path))
        self.assertTrue(check["verified"], check["mismatch"])

    def test_cli_registers_thaw_and_runs_auto_fixture(self):
        from cloudcourt.__main__ import main
        import contextlib
        import io
        import sys
        db = str(Path(self.tmp.name) / "cli.sqlite")
        argv = sys.argv
        try:
            for module, name in BASE:
                sys.argv = ["cloudcourt", module, "--db", db,
                            "--fixture", str(FIXTURES / f"thaw-{name}.json")]
                with contextlib.redirect_stdout(io.StringIO()):
                    main()
            sys.argv = ["cloudcourt", "thaw", "--db", db,
                        "--fixture", str(FIXTURES / "thaw-auto.json")]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main()
        finally:
            sys.argv = argv
        self.assertEqual(json.loads(out.getvalue())[0]["decision"], "source_active")
