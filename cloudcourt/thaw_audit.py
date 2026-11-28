"""Try rollback, continue and a blind restoration in separate offline databases."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from . import MODULES
from .store import connect, many, replay


ROOT = Path(__file__).resolve().parents[1] / "fixtures"
COMMON = (("pool", "pool"), ("session", "session"), ("handoff", "plan"), ("thaw", "fence"),
          ("pool", "released"), ("handoff", "ready"))
CASES = {
    "restore": (("thaw", "manual"), ("session", "renew"), ("pool", "old-probe"), ("session", "loan-probes"), ("handoff", "late-target")),
    "continue": (("handoff", "forward"), ("session", "renew"), ("pool", "new-target"), ("session", "new-session")),
    "snapshot": (("thaw", "snapshot"), ("session", "renew"), ("pool", "old-probe")),
    "reapply": (("thaw", "reapply"), ("session", "renew")),
    "after-promote": (("handoff", "forward"), ("thaw", "manual"), ("session", "renew")),
}


def run_case(path, stages):
    trace = {}
    with closing(connect(str(path))) as db:
        for module, name in COMMON + stages:
            work = json.loads((ROOT / f"thaw-{name}.json").read_text(encoding="utf-8"))
            trace[name] = [MODULES[module].run(db, row) for row in work]
        owner, = many(db, "SELECT gateway,generation,status FROM egress_ips")
        blocks = many(db, "SELECT id,status FROM port_blocks ORDER BY id")
    cold = replay(str(path))
    assert cold["verified"]
    return {"trace": trace, "owner": owner, "blocks": blocks, "cold_replay": cold}


def audit(folder):
    folder.mkdir()
    cases = {name: run_case(folder / f"{name}.sqlite", stages) for name, stages in CASES.items()}
    restore, forward, snapshot, reapply, moved = (cases[name]["trace"] for name in CASES)
    assert restore["manual"][0]["blocks"] == {"expired": "draining", "returned": "released", "stable": "guaranteed", "retained": "loaned"}
    assert restore["renew"] == [{"decision": "mapping_renewed"}]
    assert restore["old-probe"] == [{"decision": "spare_reserved"}]
    assert restore["loan-probes"] == [{"decision": "mapping_active", "outside_port": 45004},
                                      {"decision": "mapping_denied"}]
    assert restore["late-target"] == [{"decision": "promote_denied"}]
    assert forward["forward"] == [{"decision": "new_gateway_active", "generation": 2}]
    assert forward["renew"] == [{"decision": "renew_denied"}]
    assert forward["new-session"] == [{"decision": "mapping_active", "outside_port": 45003}]
    assert snapshot["snapshot"][0]["blocks"]["returned"] == "loaned"
    assert snapshot["old-probe"] == [{"decision": "spare_denied"}]
    assert reapply["reapply"] == [{"decision": "thaw_denied", "reason": "history-diverged", "event": "released",
                                  "original": {"decision": "block_released"}, "reapplied": {"decision": "release_denied"}}]
    assert cases["reapply"]["owner"] == {"gateway": "source", "generation": 1, "status": "fenced"}
    assert reapply["renew"] == [{"decision": "renew_denied"}]
    assert moved["manual"] == [{"decision": "thaw_denied", "reason": "owner-moved"}]
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(audit(args.output), indent=2))


if __name__ == "__main__":
    main()
