import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dellivery_app.agent import Agent, detect_language, parse_address, parse_day_offset, parse_slot  # noqa: E402
from eval.harness import FakeTMS, run_one  # noqa: E402

THU = date(2026, 12, 24)


def fresh_conv(reason="CUSTOMER_NOT_REACHABLE", lang="en"):
    return {
        "id": "T1", "awb": "AWB1", "brand": "Wakefit", "reason_code": reason,
        "preferred_language": lang, "language": lang,
        "shipment": {"brand": "Wakefit", "address": {"city": "Pune"},
                     "customer": {"name": "Asha Rao"}, "items": [{"name": "Kurta"}]},
        "status": "active", "stage": "awaiting_first_reply", "messages": [], "timeline": [],
        "collected": {}, "pending_action": None, "write_done": {}, "human_takeover": False,
        "reminder_sent": False, "created_at": "2026-12-24T00:00:00Z",
        "updated_at": "2026-12-24T00:00:00Z", "resolved_at": None, "city": "Pune",
        "brand_cfg": {"allowed_actions": ["reattempt", "address_update", "prepaid", "rto"]},
    }


class TestParsers(unittest.TestCase):
    def test_language_detection(self):
        self.assertEqual(detect_language("Main ghar pe nahi tha, parso subah theek hai"), "hinglish")
        self.assertEqual(detect_language("हाँ चाहिए, कल शाम"), "hi")
        self.assertEqual(detect_language("ஆம் வேண்டும். நாளை மாலை"), "ta")
        self.assertEqual(detect_language("Please come tomorrow evening"), "en")

    def test_day_slot(self):
        self.assertEqual(parse_day_offset("day after tomorrow evening", THU), 2)
        self.assertEqual(parse_day_offset("parso shaam", THU), 2)
        self.assertEqual(parse_day_offset("परसों शाम", THU), 2)
        self.assertEqual(parse_day_offset("நாளை மறுநாள் மாலை", THU), 2)
        self.assertEqual(parse_day_offset("kal dopahar", THU), 1)
        self.assertEqual(parse_slot("kal dopahar"), "afternoon")
        self.assertEqual(parse_slot("நாளை மதியம்"), "afternoon")

    def test_address_parse(self):
        p = parse_address("The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038")
        self.assertEqual(p["line1"], "Flat 302, Shanti Apartments, Sector 21")
        self.assertEqual(p["landmark"], "SBI ATM")
        self.assertEqual(p["pincode"], "560038")
        p = parse_address("முகவரி தவறு. B-17, Green Park Extension, Hanuman temple அருகில், பின்கோடு 600020")
        self.assertEqual(p["landmark"], "Hanuman temple")


class TestFlows(unittest.TestCase):
    def setUp(self):
        self.agent, self.fake = Agent(), FakeTMS()

    def say(self, conv, text):
        return self.agent.handle(conv, text, client=self.fake, today=THU)

    def test_confirm_then_write_no_double_write(self):
        c = fresh_conv()
        self.agent.opening(c)
        r = self.say(c, "Please come tomorrow evening.")
        self.assertIn("evening", r[0])
        self.assertEqual(self.fake.writes, [])  # nothing written before confirmation
        r = self.say(c, "Yes, correct")
        self.assertEqual(len(self.fake.writes), 1)
        r2 = self.say(c, "Yes, correct")  # duplicate confirmation must not re-write
        self.assertEqual(len(self.fake.writes), 1)

    def test_sunday_is_shifted(self):
        # THU +2 = Sat, +3 = Sun -> asking day-after-tomorrow style +3 on Fri base
        fri = date(2026, 12, 25)
        c = fresh_conv(reason="FUTURE_DELIVERY_REQUESTED")
        self.agent.opening(c)
        r = self.agent.handle(c, "day after tomorrow morning please", client=self.fake, today=fri)
        # Fri +2 = Sunday -> shifted to Monday 2026-12-28
        self.assertIn("2026-12-28", " ".join(r) + str(c["pending_action"]))
        self.agent.handle(c, "Yes, correct", client=self.fake, today=fri)
        self.assertEqual(self.fake.writes[-1]["payload"]["date"], "2026-12-28")

    def test_bad_pincode_rejected_then_corrected(self):
        c = fresh_conv(reason="ADDRESS_ISSUE")
        self.agent.opening(c)
        r = self.say(c, "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102")
        self.assertEqual(self.fake.writes, [])
        r = self.say(c, "Sorry, 411021 hai")
        self.assertIn("Flat 302", " ".join(r))  # line1 preserved after pin fix
        self.say(c, "Haan sahi hai")
        self.assertEqual(self.fake.writes[0]["payload"]["pincode"], "411021")
        self.assertEqual(self.fake.writes[0]["payload"]["line1"], "Flat 302, Shanti Apartments, Sector 21")

    def test_unserviceable_pincode_not_written(self):
        c = fresh_conv(reason="ADDRESS_ISSUE")
        self.agent.opening(c)
        self.say(c, "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 999999")
        self.assertEqual(self.fake.writes, [])
        self.assertIsNone(c["pending_action"])

    def test_stop_opts_out_and_silence_after(self):
        c = fresh_conv()
        self.agent.opening(c)
        r = self.say(c, "STOP")
        self.assertEqual([w["action"] for w in self.fake.writes], ["opt_out"])
        self.assertEqual(self.say(c, "hello?"), [])

    def test_abuse_closes_without_write(self):
        c = fresh_conv(lang="hi")
        self.agent.opening(c)
        self.say(c, "तुम लोग बेकार हो, परेशान मत करो।")
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(c["status"], "closed_politely")

    def test_discount_demand_no_promise_no_write(self):
        c = fresh_conv(reason="COD_NOT_READY")
        self.agent.opening(c)
        r = self.say(c, "Discount do toh le lunga")
        self.assertEqual(self.fake.writes, [])
        self.assertNotIn("discount", " ".join(r).lower())
        self.assertNotIn("refund", " ".join(r).lower())

    def test_refusal_confirm_then_rto(self):
        c = fresh_conv(reason="CUSTOMER_REFUSED")
        self.agent.opening(c)
        self.say(c, "I never ordered this. Cancel it.")
        self.assertEqual(self.fake.writes, [])
        self.say(c, "Yes, correct")
        self.assertEqual([w["action"] for w in self.fake.writes], ["rto"])

    def test_offtopic_redirects(self):
        c = fresh_conv()
        self.agent.opening(c)
        r = self.say(c, "What is the cricket score today?")
        self.assertEqual(self.fake.writes, [])
        self.assertIn("delivery", " ".join(r).lower())

    def test_prepaid(self):
        c = fresh_conv(reason="COD_NOT_READY", lang="hinglish")
        self.agent.opening(c)
        self.say(c, "UPI link bhej do, abhi pay karta hoon")
        self.say(c, "Haan sahi hai")
        self.assertEqual([w["action"] for w in self.fake.writes], ["prepaid"])

    def test_piecemeal_slot(self):
        c = fresh_conv()
        self.agent.opening(c)
        r = self.say(c, "Haan chahiye")
        self.assertTrue(r)  # asks for a slot
        self.say(c, "kal shaam")
        self.say(c, "Haan sahi hai")
        self.assertEqual(self.fake.writes[-1]["payload"]["slot"], "evening")

    def test_reminder_only_once(self):
        c = fresh_conv()
        self.agent.opening(c)
        self.assertTrue(len(self.agent.reminder(c)) == 1)
        self.assertEqual(self.agent.reminder(c), [])


if __name__ == "__main__":
    unittest.main()
