import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ledger
import mailbox_worker as worker


OPENER = (
    "I’m writing from Foldwell Packaging about the insert in your holiday set. "
    "We make paperboard inserts, and our flat blanks start at 300 units per design. "
    "Your brief calls for six hundred identical sets, so a single insert design would meet "
    "that minimum. The flat version arrives ready for your team to fold at the packing table. "
    "The space around the candle matters here because whoever packs the box needs to pick it "
    "up again without disturbing either refill. Would a layout showing that clearance help "
    "your team choose where the candle sits?"
)
FOLLOWUP = (
    "One detail about the carton you have already ordered is worth checking before the tray "
    "layout is fixed. The dimensions on a carton invoice can refer to the outside of the box. "
    "The useful measurements for an insert are the inside length and width with the carton "
    "folded, plus the available depth under the lid. If the candle has a lid that extends "
    "past the glass, measure across that as well. With those figures, the drawing can show "
    "whether there is room for someone to lift the candle out at the packing table."
)


def signed_body(copy, greeting="Hi Taylor,"):
    return f"{greeting}\n\n{copy}\n\nBest regards,\nAlex Chen\nFoldwell Packaging"


class Box:
    sender = "seller@supplier.example"

    def __init__(self):
        self.messages = {}
        self.event = None
        self.timeout_after_accept = False

    def receipt(self, payload):
        return self.messages.get(payload["token"])

    def scan(self, row, known, since):
        return self.event

    def deliver(self, payload, previous):
        msg = worker.make_message(payload, previous)
        self.messages[payload["token"]] = str(msg["Message-ID"])
        if self.timeout_after_accept:
            raise TimeoutError("simulated timeout")
        return str(msg["Message-ID"])


class Prospecting(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        self.config = {
            "product": "Custom inserts",
            "market": "US",
            "seller_facts": [
                "Approved drawing A",
                "Flat blanks start at 300 units per design.",
            ],
            "situations": ["Packaging request"],
            "sender": Box.sender,
            "sender_name": "Alex Chen",
            "company_name": "Foldwell Packaging",
            "mailbox_provider": "Business mail",
            "transport": "imap_smtp",
            "sending_permitted": True,
            "budget_micro": 100,
            "per_company_micro": 60,
        }
        self.call("campaign", campaign="pilot", config=self.config)
        self.facts = {
            "company": "Example Buyer",
            "situation": "Packaging request",
            "observed": "Invites insert proposals",
            "source": "https://buyer.example/rfq",
            "deadline": None,
            "signal": "direct",
            "route": "invited_email",
            "unknown": "order volume",
            "relevance": "requests custom inserts",
        }
        self.lid = self.signal()["lead"]
        self.contact = {
            "name": "Taylor Example",
            "email": "buyer@buyer.example",
            "role": "Packaging buyer",
            "rationale": "owns sourcing",
            "provider": "treg/dropleads",
            "employment_source": "buyer.example/team",
            "verification": "deliverable",
            "verified_on": ledger.now().date().isoformat(),
        }
        self.messages = [
            {
                "day": 0,
                "subject": "Your insert brief",
                "body": signed_body(OPENER),
                "usp": {
                    "fact": 1,
                    "excerpt": "our flat blanks start at 300 units per design",
                },
            },
            {
                "day": 3,
                "subject": "Insert dimensions",
                "body": signed_body(FOLLOWUP),
            },
        ]
        self.box = Box()

    def call(self, action, **kwargs):
        return ledger.transact(self.db, action, kwargs)

    def signal(self, **changes):
        return self.call(
            "signal",
            campaign="pilot",
            domain="buyer.example",
            facts=self.facts | changes,
        )

    def draft(self):
        return self.call(
            "draft", lead=self.lid, contact=self.contact, messages=self.messages
        )

    def approve(self, steps=2):
        return self.call(
            "approve", lead=self.lid, version=self.draft()["version"], steps=steps
        )

    def claim(self, db=None):
        return ledger.transact(
            db or self.db,
            "claim",
            {
                "lead": self.lid,
                "mailbox": {
                    "sender": Box.sender,
                    "revision": ledger.lead(db or self.db, self.lid)["revision"],
                    "recipient": self.contact["email"],
                    "checked_at": ledger.stamp(),
                    "clear": True,
                },
            },
        )

    def test_exact_draft_and_approval_invalidation(self):
        first = self.draft()
        self.assertFalse(self.call("status")["due"])
        self.approve()
        self.messages[0]["body"] = signed_body(
            OPENER.replace("where the candle sits", "the final tray layout")
        )
        second = self.draft()
        self.assertNotEqual(first["version"], second["version"])
        with self.assertRaises(ValueError):
            self.call("approve", lead=self.lid, version=first["version"], steps=2)
        self.assertFalse(self.call("status")["due"])

    def test_opener_only_and_cadence(self):
        self.approve(1)
        worker.tick(self.db, self.box)
        self.assertEqual(len(self.box.messages), 1)
        self.assertEqual(self.call("card", lead=self.lid)["state"], "review")
        self.approve(2)
        self.assertFalse(self.call("status")["due"])
        with patch.object(ledger, "now", return_value=ledger.now() + timedelta(days=4)):
            result = worker.tick(self.db, self.box)
        self.assertEqual(result[0]["sent_step"], 2)
        self.assertEqual(len(self.box.messages), 2)
        self.assertEqual(self.call("card", lead=self.lid)["state"], "complete")

    def test_real_smtp_message_matches_review(self):
        self.approve()
        p = self.claim()
        msg = worker.make_message(p)
        self.assertEqual(str(msg["Subject"]), self.messages[0]["subject"])
        self.assertEqual(str(msg["To"]), self.contact["email"])
        self.assertEqual(msg.get_content().strip(), self.messages[0]["body"])

    def test_named_links_preserve_copy_and_destinations_need_approval(self):
        body = signed_body(
            OPENER + "\n\nYour A & B set.\n\nThe fold guide shows the <tabs>."
        )
        guide = {
            "text": "fold guide",
            "url": "https://seller.example/guide?rev=1&lang=en",
        }
        self.messages[0].update(body=body, format="linked_text", links=[guide])
        version = self.approve()["version"]
        guide["url"] = "https://seller.example/guide?rev=2&lang=en"
        self.assertNotEqual(self.draft()["version"], version)
        self.assertFalse(self.call("status")["due"])
        self.approve()
        msg = worker.make_message(self.claim())
        self.assertEqual(msg.get_body(("plain",)).get_content().rstrip("\r\n"), body)
        html = msg.get_body(("html",)).get_content()
        self.assertIn(
            '<a href="https://seller.example/guide?rev=2&amp;lang=en">fold guide</a>',
            html,
        )
        self.assertIn("Your A &amp; B set.", html)
        self.assertIn("&lt;tabs&gt;", html)

    def test_invalid_link_never_reaches_review(self):
        self.messages[0].update(body="the guide and the guide", format="linked_text")
        for phrase, target in [
            ("the guide", "https://seller.example/guide"),
            ("missing", "https://seller.example/guide"),
            ("and", "javascript:void(0)"),
        ]:
            self.messages[0]["links"] = [{"text": phrase, "url": target}]
            with self.assertRaises(ValueError):
                self.draft()
        self.assertIsNone(self.call("card", lead=self.lid)["draft"])

    def test_missing_sender_details_are_requested_before_drafting(self):
        for field in ("sender_name", "company_name"):
            with self.subTest(field=field):
                config = self.config.copy()
                del config[field]
                self.call("campaign", campaign="pilot", config=config)
                with self.assertRaisesRegex(ValueError, "Ask the user"):
                    self.draft()
        self.assertIsNone(self.call("card", lead=self.lid)["draft"])

    def test_each_step_requires_greeting_and_signed_closing(self):
        for step, text in enumerate((OPENER, FOLLOWUP)):
            for body in (
                text,
                signed_body(text).replace("Hi Taylor,", "An update"),
                signed_body(text).replace("Best regards,\n", ""),
                signed_body(text).replace("Alex Chen\n", ""),
                signed_body(text).removesuffix("\nFoldwell Packaging"),
            ):
                with self.subTest(step=step, body=body[:20]):
                    self.messages[step]["body"] = body
                    with self.assertRaises(ValueError):
                        self.draft()
            self.messages[step]["body"] = signed_body(text)
        self.assertEqual(self.draft()["state"], "review")

    def test_company_and_sourced_usp_required_only_in_opener_prose(self):
        self.messages[0]["body"] = signed_body(
            OPENER.replace("Foldwell Packaging", "our team")
        )
        with self.assertRaisesRegex(ValueError, "Introduce the seller"):
            self.draft()
        self.messages[0]["body"] = signed_body(OPENER)
        usp = self.messages[0].pop("usp")
        with self.assertRaisesRegex(ValueError, "USP"):
            self.draft()
        self.messages[0]["usp"] = usp | {"fact": 9}
        with self.assertRaisesRegex(ValueError, "USP"):
            self.draft()
        self.messages[0]["usp"] = usp | {"excerpt": "an absent claim"}
        with self.assertRaisesRegex(ValueError, "USP"):
            self.draft()
        self.messages[0]["usp"] = usp
        self.assertEqual(self.draft()["state"], "review")

    def test_word_boundaries_ignore_greeting_signature_and_footer(self):
        footer = "\n\n" + ("footer " * 40).strip()
        for length in (79, 80, 180, 181):
            with self.subTest(length=length):
                self.messages[1]["body"] = (
                    signed_body(" ".join(["word"] * length)) + footer
                )
                if 80 <= length <= 180:
                    self.draft()
                else:
                    with self.assertRaisesRegex(ValueError, "80"):
                        self.draft()

    def test_localized_greeting_and_chinese_copy(self):
        self.call(
            "campaign",
            campaign="pilot",
            config=self.config | {"email_language": "zh-CN"},
        )
        self.contact["greeting"] = "Taylor，您好！"
        for length in (79, 80):
            self.messages[1]["body"] = signed_body(
                "文" * length + "。", greeting=self.contact["greeting"]
            )
            if length == 79:
                with self.assertRaisesRegex(ValueError, "80"):
                    self.draft()
            else:
                self.draft()

    def test_legacy_unsent_copy_is_held_and_sent_history_can_be_preserved(self):
        self.approve()
        old_messages = [
            {"day": 0, "subject": "Your brief", "body": "An earlier opener."},
            {"day": 3, "subject": "An update", "body": "An earlier follow-up."},
        ]
        self.db.execute(
            "UPDATE lead SET draft=? WHERE id=?",
            (ledger.encode(old_messages), self.lid),
        )
        self.assertFalse(self.call("status")["due"])
        with self.assertRaises(ValueError):
            self.claim()
        # Represent an opener already sent by a previous release.
        payload = {
            "sender": Box.sender,
            "to": self.contact["email"],
            "message": old_messages[0],
        }
        self.db.execute(
            "INSERT INTO delivery VALUES(?,?,?,?,?,?,?)",
            (
                "legacy",
                self.lid,
                0,
                ledger.encode(payload),
                ledger.stamp(),
                ledger.stamp(),
                "receipt",
            ),
        )
        self.messages[0] = old_messages[0]
        self.assertEqual(self.draft()["draft"][0], old_messages[0])
        self.assertEqual(self.approve(2)["approved"], 2)

    def test_ambiguous_accepted_send_reconciles_after_restart(self):
        self.approve()
        self.box.timeout_after_accept = True
        with self.assertRaises(TimeoutError):
            worker.tick(self.db, self.box)
        self.assertEqual(len(self.call("status")["unreconciled"]), 1)
        reopened = ledger.connect(self.path)
        try:
            worker.tick(reopened, self.box)
        finally:
            reopened.close()
        self.assertFalse(self.call("status")["unreconciled"])
        self.assertEqual(len(self.box.messages), 1)

    def test_uncertain_without_receipt_stays_held(self):
        self.approve()
        p = self.claim()
        worker.tick(self.db, self.box)
        self.assertFalse(self.box.messages)
        with self.assertRaises(ValueError):
            self.call(
                "release",
                token=p["token"],
                confirmed_never_sent=False,
                evidence="No receipt",
            )
        self.call(
            "release",
            token=p["token"],
            confirmed_never_sent=True,
            evidence="Controlled provider rejection before SMTP DATA",
        )
        self.assertFalse(self.call("status")["due"])
        self.assertEqual(self.call("card", lead=self.lid)["state"], "review")

    def test_double_claim_parallel(self):
        self.approve()

        def take(_):
            conn = ledger.connect(self.path)
            try:
                self.claim(conn)
                return True
            except ValueError:
                return False
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(take, range(2))), [False, True])

    def test_contact_and_signal_eligibility(self):
        for change in (
            {"signal": "fit_only"},
            {"route": "portal"},
            {"deadline": "2000-01-01"},
        ):
            self.signal(**change)
            with self.assertRaises(ValueError):
                self.draft()
        self.facts["observed"] = "Updated invitation for insert proposals"
        self.signal()
        for changes in (
            {"verification": "catch_all"},
            {"verified_on": "2020-01-01"},
            {"email": "t@elsewhere.example"},
        ):
            with self.assertRaises(ValueError):
                self.call(
                    "draft",
                    lead=self.lid,
                    contact=self.contact | changes,
                    messages=self.messages,
                )

    def test_gmail_and_exclusions(self):
        self.signal(route="business_email", signal="indirect")
        self.config["mailbox_provider"] = "Google Workspace"
        self.call("campaign", campaign="pilot", config=self.config)
        with self.assertRaisesRegex(ValueError, "Gmail"):
            self.approve()
        self.config["exclude"] = ["buyer.example"]
        self.call("campaign", campaign="pilot", config=self.config)
        with self.assertRaisesRegex(ValueError, "Excluded"):
            self.signal()

    def test_duplicate_discovery_and_budget_retry(self):
        self.assertFalse(self.signal()["new_evidence"])
        req = {
            "key": "first-person",
            "lead": self.lid,
            "endpoint": "dropleads.people.email.find",
            "ceiling_micro": 45,
        }
        self.assertTrue(self.call("reserve", **req)["call_allowed"])
        self.assertFalse(self.call("reserve", **req)["call_allowed"])
        with self.assertRaisesRegex(ValueError, "budget"):
            self.call("reserve", **(req | {"key": "second", "ceiling_micro": 16}))
        self.call(
            "settle",
            key="first-person",
            actual_micro=40,
            receipt="test-receipt",
            result={"role": "Buyer"},
        )
        self.assertIn("Buyer", self.call("card", lead=self.lid)["lookups"][0]["result"])
        self.assertTrue(
            self.call("reserve", **(req | {"key": "second", "ceiling_micro": 20}))[
                "call_allowed"
            ]
        )

    def test_pause_and_verified_mailbox(self):
        self.approve()
        self.call("pause", campaign="pilot", paused=True)
        self.assertFalse(self.call("status")["due"])
        self.call("pause", campaign="pilot", paused=False)
        with self.assertRaises(ValueError):
            self.call(
                "claim",
                lead=self.lid,
                mailbox={
                    "sender": "other@other.example",
                    "checked_at": ledger.stamp(),
                    "clear": True,
                },
            )
        self.config["daily_send_limit"] = 0
        self.call("campaign", campaign="pilot", config=self.config)
        self.approve()
        self.assertFalse(self.call("status")["due"])

    def test_reply_and_cross_campaign_suppression(self):
        self.approve()
        self.box.event = "opt_out"
        worker.tick(self.db, self.box)
        self.assertFalse(self.box.messages)
        self.call("campaign", campaign="second", config=self.config)
        self.lid = self.call(
            "signal", campaign="second", domain="buyer.example", facts=self.facts
        )["lead"]
        with self.assertRaisesRegex(ValueError, "Suppressed"):
            self.approve()

    def test_inbound_classification(self):
        def fixture(text, subject="Re: offer"):
            msg = EmailMessage()
            msg["From"] = self.contact["email"]
            msg["Subject"] = subject
            msg.set_content(text)
            return worker.inbound_event(msg, self.contact["email"], "buyer.example")

        self.assertEqual(fixture("Please remove me."), "opt_out")
        self.assertEqual(
            fixture("Yes, send it.\n> Reply unsubscribe for removal."), "reply"
        )
        self.assertEqual(fixture("Back Friday", "Out of office"), "out_of_office")

    def test_existing_conversation_blocks_later_campaign(self):
        self.call(
            "event", email=self.contact["email"], domain="buyer.example", reason="reply"
        )
        self.call("campaign", campaign="later", config=self.config)
        self.lid = self.call(
            "signal", campaign="later", domain="buyer.example", facts=self.facts
        )["lead"]
        with self.assertRaisesRegex(ValueError, "existing conversation"):
            self.approve()

    def test_dsn_matches_original_recipient(self):
        raw = (
            b"From: postmaster@mx.example\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: multipart/report; boundary=test\r\n\r\n--test\r\n"
            b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.example\r\n\r\n"
            b"Final-Recipient: rfc822; buyer@buyer.example\r\nAction: failed\r\n"
            b"Status: 5.1.1\r\n\r\n--test--\r\n"
        )
        parsed = worker.message_from_bytes(raw, policy=worker.email.policy.default)
        self.assertEqual(
            worker.inbound_event(parsed, self.contact["email"], "buyer.example"),
            "hard_bounce",
        )

    def test_edited_sent_step_rejected(self):
        self.approve()
        worker.tick(self.db, self.box)
        self.messages[0]["subject"] = "Changed after sending"
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.draft()


if __name__ == "__main__":
    unittest.main()
