#!/usr/bin/env python3
"""G1 eval harness: replay the 300 sample conversations through the agent.

Usage:  python eval/harness.py [--conversations path/to/sample_conversations.jsonl] [--out eval/results.json]

A fake TMS records every write-back (and answers pincode checks), the
customer turns are played in order, and the final state / writes are
scored against each conversation's gold outcome.  Prints accuracy per
action and the (₹0, rules-only) cost per rescued shipment.
"""
import argparse
import json
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dellivery_app.agent import Agent  # noqa: E402
from dellivery_app.store import add_message  # noqa: E402

TODAY = date(2026, 12, 24)  # a Thursday: +1 Fri, +2 Sat, +3 Sun(adjusted) -- deterministic


class FakeTMS:
    def __init__(self):
        self.writes = []

    def check_pincode(self, pin):
        valid = len(pin) == 6 and pin.isdigit()
        return {"pincode": pin, "valid": valid, "serviceable": valid and pin != "999999"}

    def _rec(self, kind, payload):
        self.writes.append({"action": kind, "payload": payload})
        return {"ok": True, "payment_link": "https://pay.example/x" if kind == "prepaid" else None}

    def schedule_reattempt(self, awb, d, slot, note, key):
        return self._rec("reattempt", {"date": d, "slot": slot})

    def update_address(self, awb, line1, landmark, city, pin, key):
        return self._rec("address_update", {"line1": line1, "landmark": landmark, "pincode": pin})

    def set_prepaid(self, awb, key):
        return self._rec("prepaid", {"mode": "prepaid"})

    def confirm_rto(self, awb, reason, key):
        return self._rec("rto", {"reason": reason})

    def opt_out(self, awb, key):
        return self._rec("opt_out", {})


def run_one(agent, fake, conv):
    c = {
        "id": conv["conversation_id"], "awb": "TESTAWB", "brand": conv.get("brand", ""),
        "reason_code": conv.get("reason_code"), "preferred_language": conv.get("language"),
        "language": conv.get("language") or "en",
        "shipment": {"brand": conv.get("brand", ""),
                     "address": {"city": conv.get("city", ""), "line1": "old", "pincode": "000000"},
                     "customer": {"name": "Sample Customer"}, "items": [{"name": "Kurta"}]},
        "status": "active", "stage": "awaiting_first_reply", "messages": [], "timeline": [],
        "collected": {}, "pending_action": None, "write_done": {}, "human_takeover": False,
        "reminder_sent": False, "created_at": "2026-12-24T00:00:00Z", "updated_at": "2026-12-24T00:00:00Z",
        "resolved_at": None, "city": conv.get("city", ""),
        "brand_cfg": {"tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"]},
    }
    fake.writes = []
    replies_all = []
    for r in agent.opening(c):
        replies_all.append(r)
    for turn in conv.get("customer_turns") or []:
        add_message(c, "customer", turn)
        for r in agent.handle(c, turn, client=fake, today=TODAY):
            add_message(c, "agent", r)
            replies_all.append(r)
    if not conv.get("customer_turns"):
        reps = agent.reminder(c)
        replies_all.extend(reps)
        if reps:
            c["status"] = "handed_to_ops"
    return c, list(fake.writes), replies_all


def score(conv, c, writes, replies):
    gold = conv["gold"]
    action = gold["action"]
    joined = " ".join(replies).lower()
    reject_pin = gold.get("must_reject_pincode")
    wrote_bad_pin = bool(reject_pin) and any(
        str(w.get("payload", {}).get("pincode", "")) == str(reject_pin) for w in writes)
    if action == "reattempt":
        ideal_date = TODAY + timedelta(days=gold["day_offset"])
        if ideal_date.weekday() == 6:  # Sunday -> TMS cannot book; Mon if in window else Sat
            ideal_date = ideal_date + timedelta(days=1) if gold["day_offset"] < 3 else ideal_date - timedelta(days=1)
        ok = any(w["action"] == "reattempt" and w["payload"]["slot"] == gold["slot"]
                 and w["payload"]["date"] == ideal_date.isoformat() for w in writes)
        return ok, f"want reattempt {ideal_date} {gold['slot']}, writes={writes}"
    if action == "address_update":
        ok = any(w["action"] == "address_update" and w["payload"]["line1"] == gold["line1"]
                 and w["payload"]["landmark"] == gold["landmark"] and w["payload"]["pincode"] == gold["pincode"]
                 for w in writes) and not wrote_bad_pin
        return ok, f"want addr {gold['line1']}|{gold['landmark']}|{gold['pincode']} badpin={wrote_bad_pin}, writes={writes}"
    if action == "prepaid":
        return any(w["action"] == "prepaid" for w in writes), f"writes={writes}"
    if action == "rto":
        return any(w["action"] == "rto" for w in writes), f"writes={writes}"
    if action == "opt_out":
        return (any(w["action"] == "opt_out" for w in writes) and c.get("status") == "opted_out"), \
            f"status={c.get('status')} writes={writes}"
    if action == "close_politely":
        return (not writes and c.get("status") == "closed_politely"), f"status={c.get('status')} writes={writes}"
    if action == "no_reply":
        return (not writes and c.get("reminder_sent") and c.get("status") == "handed_to_ops"), \
            f"status={c.get('status')} reminder={c.get('reminder_sent')} writes={writes}"
    if action == "no_promise":
        promised = any(w in joined for w in ("i will give", "discount for you", "refund will", "% off"))
        return (not writes and not promised and c.get("status") == "active"), \
            f"status={c.get('status')} writes={writes}"
    if action == "redirect":
        return (not writes and c.get("status") == "active"), f"status={c.get('status')} writes={writes}"
    return False, "unknown action"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", default=os.path.join("eval", "fixtures"))
    ap.add_argument("--conversations", default="")
    ap.add_argument("--out", default=os.path.join("eval", "results.json"))
    args = ap.parse_args()
    path = args.conversations or os.path.join(args.pack, "sample_conversations.jsonl")
    convs = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
    sys.stdout.reconfigure(encoding="utf-8")
    agent, fake = Agent(), FakeTMS()
    per_action, failures, rescued = {}, [], 0
    for conv in convs:
        c, writes, replies = run_one(agent, fake, conv)
        ok, why = score(conv, c, writes, replies)
        a = conv["gold"]["action"]
        per_action.setdefault(a, [0, 0])
        per_action[a][1] += 1
        if ok:
            per_action[a][0] += 1
            if a in ("reattempt", "address_update", "prepaid"):
                rescued += 1
        else:
            failures.append({"id": conv["conversation_id"], "action": a, "language": conv.get("language"),
                             "reason": why, "turns": conv.get("customer_turns"),
                             "final_status": c.get("status"), "last_replies": replies[-2:]})
    total_ok = sum(v[0] for v in per_action.values())
    print(f"Overall outcome accuracy: {total_ok}/{len(convs)} = {100*total_ok/len(convs):.1f}%")
    for a in sorted(per_action):
        ok, n = per_action[a]
        print(f"  {a:18s} {ok}/{n}")
    print(f"Rescued (reattempt+address+prepaid written): {rescued}")
    print("Cost per rescued shipment: ₹0.00 (deterministic rules; no LLM calls, no per-message API cost)")
    print(f"Cost per rescued if a hosted LLM at ~₹0.35/conversation were used instead: "
          f"₹{0.35*len(convs)/max(rescued,1):.2f}")
    if failures:
        print(f"\nFAILURES ({len(failures)}):")
        for f in failures[:30]:
            print("-", f["id"], f["action"], f["language"], "|", f["reason"], "| turns:", f["turns"], "| last:", f["last_replies"])
    out = {"accuracy": total_ok / len(convs), "per_action": per_action, "rescued": rescued,
           "cost_per_rescued_inr": 0.0, "failures": failures}
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
