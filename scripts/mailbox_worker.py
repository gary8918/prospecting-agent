"""Optional IMAP/SMTP transport for a compatible business inbox. One bounded pass."""

import argparse
import email.policy
import imaplib
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses
from time import time

import ledger as store


def addresses(msg, header):
    return [v.lower() for _, v in getaddresses(msg.get_all(header, []))]


def inbound_event(msg, target, host):
    subject = str(msg.get("Subject", "")).lower()
    senders = addresses(msg, "From")
    for part in msg.walk():
        if part.get_content_type() == "message/delivery-status":
            for item in part.get_payload():
                rcpt = (
                    str(item.get("Final-Recipient", "")).split(";")[-1].strip().lower()
                )
                if rcpt == target:
                    code = str(item.get("Status", ""))
                    if code.startswith("5") or item.get("Action") == "failed":
                        return "hard_bounce"
                    return "out_of_office"  # temporary delivery issue; hold for review
    if target not in senders:
        if any(
            "@" in s and store.host_matches(s.split("@")[-1], [host]) for s in senders
        ):
            return "manual_conversation"
        return None
    if str(msg.get("Auto-Submitted", "")).lower() == "auto-replied" or re.search(
        r"out of (the )?office|automatic reply", subject
    ):
        return "out_of_office"
    part = msg.get_body(preferencelist=("plain",))
    body = part.get_content() if part else ""
    first = re.split(
        r"(?im)^\s*(?:>|On .{1,180}wrote:|From:|-----Original Message-----)", body
    )[0].strip()
    if re.search(
        r"(?i)\b(unsubscribe|opt[ -]out|remove me|stop (?:emailing|contacting)|do not (?:email|contact))\b",
        first + " " + subject,
    ):
        return "opt_out"
    return "reply"


def make_message(payload, previous_id=None):
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"], msg["To"] = payload["sender"], payload["to"]
    msg["Subject"] = payload["message"]["subject"]
    msg["Date"] = format_datetime(store.now())
    msg["Message-ID"] = message_id(payload)
    if previous_id:
        msg["In-Reply-To"] = previous_id
        msg["References"] = previous_id
    msg.set_content(payload["message"]["body"])
    html_body = store.linked_html(payload["message"])
    if html_body is not None:
        msg.add_alternative(html_body, subtype="html")
    return msg


def message_id(payload):
    return "<prospect." + payload["token"] + "@" + payload["sender"].split("@")[1] + ">"


class Mailbox:
    def __init__(self):
        self.sender = store.email(os.environ["PROSPECT_MAIL_ADDRESS"])
        self.username = os.environ.get("PROSPECT_MAIL_USER", self.sender)
        self.password = os.environ["PROSPECT_MAIL_PASSWORD"]
        self.sent_folder = os.environ["PROSPECT_SENT_FOLDER"]
        self.smtp_host = os.environ["PROSPECT_SMTP_HOST"]
        self.imap_host = os.environ["PROSPECT_IMAP_HOST"]
        self.imap = imaplib.IMAP4_SSL(
            self.imap_host,
            int(os.environ.get("PROSPECT_IMAP_PORT", "993")),
            ssl_context=ssl.create_default_context(),
            timeout=30,
        )
        self.imap.login(self.username, self.password)

    def select(self, folder):
        status, _ = self.imap.select(
            '"' + folder.replace('"', '\\"') + '"', readonly=True
        )
        store.check(status == "OK", "Mailbox folder unavailable")

    def search(self, *criteria):
        status, result = self.imap.uid("SEARCH", None, *criteria)
        store.check(
            status == "OK" and result and result[0] is not None, "Mailbox search failed"
        )
        return result[0].split()

    def message(self, uid):
        status, parts = self.imap.uid("FETCH", uid, "(BODY.PEEK[])")
        store.check(
            status == "OK" and parts and isinstance(parts[0], tuple),
            "Could not read mailbox item",
        )
        return message_from_bytes(parts[0][1], policy=email.policy.default)

    def receipt(self, payload):
        self.select(self.sent_folder)
        msg_id = message_id(payload)
        return msg_id if self.search("HEADER", "Message-ID", msg_id) else None

    def scan(self, row, known_ids, since):
        contact = json.loads(row["contact"])
        address, host = contact["email"], row["domain"]
        # Use locale-independent month names as required by IMAP SEARCH.
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        start = f"{since.day:02}-{months[since.month - 1]}-{since.year}"
        self.select("INBOX")
        candidates = set(self.search("SINCE", start, "FROM", host))
        candidates.update(self.search("SINCE", start, "TEXT", '"' + address + '"'))
        events = set()
        for uid in candidates:
            event = inbound_event(self.message(uid), address, host)
            if event:
                events.add(event)
        self.select(self.sent_folder)
        for uid in self.search("SINCE", start, "TO", host):
            msg = self.message(uid)
            if str(msg.get("Message-ID", "")).strip() in known_ids:
                continue
            if any(
                "@" in a and store.host_matches(a.split("@")[-1], [host])
                for a in addresses(msg, "To") + addresses(msg, "Cc")
            ):
                events.add("manual_conversation")
        return next(
            (
                e
                for e in (
                    "opt_out",
                    "hard_bounce",
                    "reply",
                    "manual_conversation",
                    "out_of_office",
                )
                if e in events
            ),
            None,
        )

    def deliver(self, payload, previous):
        msg = make_message(payload, previous)
        with smtplib.SMTP_SSL(
            self.smtp_host,
            int(os.environ.get("PROSPECT_SMTP_PORT", "465")),
            context=ssl.create_default_context(),
            timeout=30,
        ) as smtp:
            smtp.login(self.username, self.password)
            refused = smtp.send_message(msg)
            store.check(not refused, "SMTP refused recipient")
        if not self.receipt(payload):
            status, _ = self.imap.append(
                '"' + self.sent_folder.replace('"', '\\"') + '"',
                None,
                imaplib.Time2Internaldate(time()),
                msg.as_bytes(),
            )
            store.check(
                status == "OK", "SMTP accepted; Sent Items copy needs reconciliation"
            )
        return str(msg["Message-ID"])

    def close(self):
        self.imap.logout()


def tick(db, box):
    results = []
    rows = db.execute(
        """SELECT l.* FROM lead l JOIN campaign c ON c.id=l.campaign
        WHERE l.contact IS NOT NULL AND json_extract(c.config,'$.sender')=?
        AND json_extract(c.config,'$.transport')='imap_smtp' ORDER BY l.id""",
        (box.sender,),
    ).fetchall()
    for row in rows:
        attempts = db.execute(
            "SELECT * FROM delivery WHERE lead=? ORDER BY step", (row["id"],)
        ).fetchall()
        for a in attempts:
            if not a["sent"]:
                receipt = box.receipt(json.loads(a["payload"]))
                if receipt:
                    store.transact(
                        db, "sent", {"token": a["token"], "receipt": receipt}
                    )
                else:
                    results.append(
                        {
                            "lead": row["id"],
                            "held": "Uncertain send; inspect Sent Items",
                        }
                    )
        if row["state"] not in {"approved", "complete", "review", "watch"}:
            continue
        since = store.now().date() - timedelta(days=30)
        if attempts:
            since = min(since, store.date.fromisoformat(attempts[0]["claimed"][:10]))
        known = {message_id(json.loads(a["payload"])) for a in attempts}
        event = box.scan(row, known, since)
        if event:
            if row["reason"] != event:
                store.transact(
                    db,
                    "event",
                    {
                        "email": json.loads(row["contact"])["email"],
                        "domain": row["domain"],
                        "reason": event,
                    },
                )
                results.append({"lead": row["id"], "event": event})
            continue
        if row["state"] != "approved":
            continue
        # Enforce Gmail transport policy even when the configured provider label is wrong.
        if any(
            h.lower().endswith((".gmail.com", ".googlemail.com"))
            for h in (getattr(box, "imap_host", ""), getattr(box, "smtp_host", ""))
        ):
            if json.loads(row["facts"])["route"] != "invited_email":
                results.append(
                    {"lead": row["id"], "held": "Gmail transport requires invitation"}
                )
                continue
        try:
            payload = store.transact(
                db,
                "claim",
                {
                    "lead": row["id"],
                    "mailbox": {
                        "sender": box.sender,
                        "revision": row["revision"],
                        "recipient": json.loads(row["contact"])["email"],
                        "checked_at": store.stamp(),
                        "clear": True,
                    },
                },
            )
        except ValueError as exc:
            results.append({"lead": row["id"], "held": str(exc)})
            continue
        previous = message_id(json.loads(attempts[-1]["payload"])) if attempts else None
        receipt = box.deliver(payload, previous)
        store.transact(db, "sent", {"token": payload["token"], "receipt": receipt})
        results.append({"lead": row["id"], "sent_step": payload["step"] + 1})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=store.DEFAULT_DB)
    args = parser.parse_args()
    try:
        db = store.connect(args.db)
        box = Mailbox()
        try:
            print(json.dumps(tick(db, box), indent=2))
        finally:
            box.close()
            db.close()
    except KeyError as exc:
        sys.exit(f"Mailbox setting missing: {exc.args[0]}")
    except (OSError, ValueError, imaplib.IMAP4.error, smtplib.SMTPException) as exc:
        sys.exit(
            f"Mailbox pass held ({type(exc).__name__}). Check connection and unresolved sends before retrying."
        )


if __name__ == "__main__":
    main()
