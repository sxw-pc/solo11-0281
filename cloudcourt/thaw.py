"""Exercise local source-gateway rollback from a recorded fence inventory."""
import json

from . import handoff, pool
from .store import act, many, one


SCHEMA = """CREATE TABLE IF NOT EXISTS source_inventory(
    plan TEXT, block TEXT, previous TEXT,
    PRIMARY KEY(plan,block)
);"""


def inventory_and_fence(db, work):
    plan = one(db, "SELECT * FROM drain_plans WHERE id=?", (work["plan"],))
    if not plan:
        return {"decision": "unknown_plan"}
    blocks = many(db, "SELECT id,status FROM port_blocks WHERE ip=? AND generation=? "
                      "AND status IN ('guaranteed','loaned') ORDER BY id", (plan["ip"], plan["old_generation"]))
    result = handoff.handle(db, {**work, "op": "fence"})
    if result["decision"] == "old_gateway_fenced":
        db.executemany("INSERT INTO source_inventory VALUES(?,?,?)",
                       ((plan["id"], block["id"], block["status"]) for block in blocks))
    return result


def apply_thaw(db, plan, work):
    live_ip = one(db, "SELECT * FROM egress_ips WHERE ip=?", (plan["ip"],))
    if plan["status"] != "planned" or live_ip["status"] != "fenced" or live_ip["generation"] != plan["old_generation"]:
        return {"decision": "thaw_denied", "reason": "owner-moved"}
    rows = many(db, "SELECT p.*, i.previous FROM source_inventory i JOIN port_blocks p ON p.id=i.block "
                    "WHERE i.plan=? ORDER BY p.id", (plan["id"],))
    if work["op"] in {"restore-snapshot", "restore-replay"}:
        restoration = {r["id"]: r["previous"] for r in rows}
    else:
        restoration = work["block_status"]
        for row in rows:
            current = row["status"]
            if current == "draining" and row["expires"] > work["at"]:
                allowed = {row["previous"]}
            elif current == "draining":
                allowed = {"draining"}
            else:
                allowed = {current}
            if restoration.get(row["id"]) not in allowed:
                return {"decision": "thaw_denied", "reason": "block-changed", "block": row["id"]}
        if set(restoration) != {row["id"] for row in rows}:
            return {"decision": "thaw_denied", "reason": "unknown-block"}
    db.execute("SAVEPOINT source_thaw")
    db.execute("UPDATE egress_ips SET status='active' WHERE ip=?", (plan["ip"],))
    db.execute("UPDATE drain_plans SET status='retracted' WHERE id=?", (plan["id"],))
    db.execute("UPDATE gateway_epochs SET status='withdrawn' WHERE ip=? AND generation=? AND status='fenced'",
               (plan["ip"], plan["old_generation"]))
    for block, status in restoration.items():
        db.execute("UPDATE port_blocks SET status=? WHERE id=?", (status, block))
    if work["op"] == "restore-replay":
        fence = one(db, "SELECT e.seq FROM events e JOIN gateway_epochs g ON e.event_id=g.id "
                        "WHERE g.ip=? AND g.generation=? ORDER BY e.seq DESC LIMIT 1",
                    (plan["ip"], plan["old_generation"]))
        receipts = many(db, "SELECT event_id,payload,result FROM events WHERE seq>? AND subsystem='pool' "
                            "AND command='release' ORDER BY seq", (fence["seq"],))
        for receipt in receipts:
            prior = json.loads(receipt["result"])
            again = pool.handle(db, json.loads(receipt["payload"]))
            if prior != again:
                db.execute("ROLLBACK TO source_thaw")
                db.execute("RELEASE source_thaw")
                return {"decision": "thaw_denied", "reason": "history-diverged", "event": receipt["event_id"],
                        "original": prior, "reapplied": again}
    db.execute("RELEASE source_thaw")
    return {"decision": "source_active", "gateway": live_ip["gateway"], "blocks": restoration}


def handle(db, work):
    if work["op"] == "inventory-fence":
        return inventory_and_fence(db, work)
    if work["op"] in {"restore-snapshot", "restore-replay", "review-thaw"}:
        plan = one(db, "SELECT * FROM drain_plans WHERE id=?", (work["plan"],))
        if plan:
            return apply_thaw(db, plan, work)
    return {"decision": "unknown_operation"}


def run(db, work):
    return act(db, "thaw", work, handle)
