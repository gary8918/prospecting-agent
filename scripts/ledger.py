"""Persistent campaign ledger and approval queue for Codex."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit


def private_database():
    if os.environ.get("PROSPECTING_AGENT_DB"):
        return Path(os.environ["PROSPECTING_AGENT_DB"]).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "codex-prospecting-agent" / "prospecting.sqlite3"


DEFAULT_DB = private_database()
STOPS = {"reply", "out_of_office", "opt_out", "hard_bounce", "manual_conversation"}


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat(timespec="seconds")


def encode(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def check(condition, message):
    if not condition:
        raise ValueError(message)


def required(data, key):
    value = data.get(key)
    check(isinstance(value, str) and value.strip(), f"Missing text field: {key}")
    return value.strip()


def count(value, name, minimum=0):
    check(type(value) is int and value >= minimum, f"Invalid integer: {name}")
    return value


def domain(value):
    value = value.strip().lower().removeprefix("www.").rstrip(".")
    check(
        re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", value),
        "Expected company domain",
    )
    return value


def email(value):
    value = value.strip().lower()
    check(
        re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+", value),
        "Invalid single email address",
    )
    domain(value.rsplit("@", 1)[1])
    return value


def url(value):
    parts = urlsplit(value)
    check(
        parts.scheme in {"http", "https"} and parts.hostname and not parts.username,
        "Expected public evidence URL",
    )
    return value


def linked_html(message):
    """Render the approved visible text and named destinations, if requested."""
    if message.get("format") != "linked_text":
        return None
    # Keep the exact whitespace that was displayed at approval.
    body = message["body"]
    links = message.get("links")
    check(
        isinstance(links, list) and links, "Linked copy needs at least one named link"
    )
    spans = []
    for link in links:
        check(isinstance(link, dict), "Invalid link")
        phrase = required(link, "text")
        target = url(required(link, "url"))
        check(not any(c.isspace() or ord(c) < 32 for c in target), "Invalid link URL")
        start = body.find(phrase)
        check(
            start >= 0 and body.find(phrase, start + 1) < 0,
            "Link text must occur exactly once in the body",
        )
        spans.append((start, start + len(phrase), target))
    chunks = []
    pos = 0
    for start, end, target in sorted(spans):
        check(start >= pos, "Overlapping links")
        chunks.append(escape(body[pos:start]))
        chunks.append(
            f'<a href="{escape(target, quote=True)}">{escape(body[start:end])}</a>'
        )
        pos = end
    chunks.append(escape(body[pos:]))
    return (
        "<div>"
        + "".join(chunks).replace("\r\n", "\n").replace("\n", "<br>\n")
        + "</div>"
    )


def host_matches(host, blocked):
    return any(host == item or host.endswith("." + item) for item in blocked)


def one(db, query, args):
    row = db.execute(query, args).fetchone()
    check(row is not None, "Record not found")
    return row


def connect(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20, isolation_level=None)
    if os.name == "posix":
        path.chmod(0o600)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS campaign(
        id TEXT PRIMARY KEY, config TEXT NOT NULL, paused INTEGER DEFAULT 0, checkpoint TEXT DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS lead(
        id INTEGER PRIMARY KEY, campaign TEXT NOT NULL REFERENCES campaign(id), domain TEXT NOT NULL,
        facts TEXT NOT NULL, contact TEXT, draft TEXT, revision INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'research', approved INTEGER DEFAULT 0, approved_at TEXT, reason TEXT,
        UNIQUE(campaign, domain));
    CREATE TABLE IF NOT EXISTS evidence(
        lead INTEGER REFERENCES lead(id), facts TEXT, seen TEXT, UNIQUE(lead,facts));
    CREATE TABLE IF NOT EXISTS spend(
        key TEXT PRIMARY KEY, lead INTEGER REFERENCES lead(id), endpoint TEXT NOT NULL,
        ceiling INTEGER NOT NULL, actual INTEGER, receipt TEXT, created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS delivery(
        token TEXT PRIMARY KEY, lead INTEGER REFERENCES lead(id), step INTEGER NOT NULL,
        payload TEXT NOT NULL, claimed TEXT NOT NULL, sent TEXT, receipt TEXT, UNIQUE(lead,step));
    CREATE TABLE IF NOT EXISTS suppression(email TEXT PRIMARY KEY, reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS company_hold(domain TEXT PRIMARY KEY, reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS lookup_result(key TEXT PRIMARY KEY REFERENCES spend(key), result TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS audit(
        time TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL);
    """)
    return db


def audit(db, action, target, detail):
    db.execute(
        "INSERT INTO audit VALUES(?,?,?,?)",
        (stamp(), action, str(target), encode(detail)),
    )


def campaign(db, cid):
    return one(db, "SELECT * FROM campaign WHERE id=?", (cid,))


def lead(db, lid):
    return one(db, "SELECT * FROM lead WHERE id=?", (lid,))


def record(db, data):
    cid = required(data, "campaign")
    config = data["config"]
    for field in ("product", "market"):
        required(config, field)
    for field in ("seller_facts", "situations"):
        check(
            isinstance(config.get(field), list)
            and all(isinstance(x, str) and x.strip() for x in config[field])
            and config[field],
            f"Provide at least one {field} entry",
        )
    config["exclude"] = sorted({domain(x) for x in config.get("exclude", [])})
    for field, default in (
        ("budget_micro", 0),
        ("per_company_micro", 0),
        ("daily_send_limit", 5),
    ):
        config[field] = count(config.get(field, default), field)
    if config.get("sender"):
        config["sender"] = email(config["sender"])
        required(config, "mailbox_provider")
    raw = encode(config)
    old = db.execute("SELECT config FROM campaign WHERE id=?", (cid,)).fetchone()
    db.execute(
        "INSERT INTO campaign(id,config) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
        (cid, raw),
    )
    if old and raw != old[0]:
        db.execute(
            "UPDATE lead SET approved=0,revision=revision+1,state=CASE WHEN state='approved' THEN 'review' ELSE state END WHERE campaign=?",
            (cid,),
        )
    audit(db, "campaign", cid, config)
    return {"campaign": cid}


def new_signal(db, data):
    cid = required(data, "campaign")
    config = json.loads(campaign(db, cid)["config"])
    host = domain(required(data, "domain"))
    facts = data["facts"]
    for key in ("company", "situation", "observed", "relevance", "unknown", "source"):
        required(facts, key)
    check(
        facts["situation"] in config["situations"],
        "Buying situation is outside campaign scope",
    )
    url(facts["source"])
    check(facts.get("signal") in {"direct", "indirect", "fit_only"}, "Invalid signal")
    check(
        facts.get("route") in {"invited_email", "business_email", "portal", "unknown"},
        "Invalid sourcing route",
    )
    for key in ("event_date", "deadline"):
        if facts.get(key):
            date.fromisoformat(facts[key])
    check(not host_matches(host, config["exclude"]), "Excluded company")
    raw = encode(facts)
    db.execute(
        "INSERT OR IGNORE INTO lead(campaign,domain,facts) VALUES(?,?,?)",
        (cid, host, raw),
    )
    row = one(db, "SELECT * FROM lead WHERE campaign=? AND domain=?", (cid, host))
    added = db.execute(
        "INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (row["id"], raw, stamp())
    ).rowcount
    if added and raw != row["facts"]:
        db.execute(
            """UPDATE lead SET facts=?,revision=revision+1,approved=0,
          state=CASE WHEN state IN ('approved','review','watch') THEN 'research' ELSE state END WHERE id=?""",
            (raw, row["id"]),
        )
    return {"lead": row["id"], "new_evidence": bool(added)}


def eligible_facts(row, config):
    facts = json.loads(row["facts"])
    check(not host_matches(row["domain"], config["exclude"]), "Excluded company")
    check(
        facts["signal"] != "fit_only"
        and facts["route"] in {"invited_email", "business_email"},
        "Signal or sourcing route does not qualify for outreach",
    )
    if facts.get("deadline"):
        check(
            date.fromisoformat(facts["deadline"]) >= now().date(), "Opportunity closed"
        )


def verified(row, contact):
    address = email(required(contact, "email"))
    for field in ("name", "role", "rationale", "provider", "employment_source"):
        required(contact, field)
    check(
        contact["provider"].lower().startswith("treg/"),
        "Expected Treg provider attribution",
    )
    check(
        contact.get("verification") == "deliverable",
        "Only an explicitly deliverable work email qualifies",
    )
    age = (now().date() - date.fromisoformat(required(contact, "verified_on"))).days
    check(0 <= age <= 30, "Refresh email verification")
    check(
        host_matches(address.split("@")[1], [row["domain"]]),
        "Email does not match company domain",
    )
    return address


def validate_email_copy(message, step, config, contact):
    identity = {}
    for field, label in (
        ("sender_name", "sender's name"),
        ("company_name", "seller's company name"),
    ):
        value = config.get(field)
        check(
            isinstance(value, str)
            and value.strip()
            and not re.search(r"[\r\n<>\[\]{}]", value)
            and value.strip().casefold() not in {"unknown", "tbd", "n/a"},
            f"Ask the user for the {label} before drafting",
        )
        identity[field] = value.strip()

    paragraphs = re.split(
        r"\n[ \t]*\n+", required(message, "body").replace("\r\n", "\n")
    )
    greeting = paragraphs[0].strip()
    standard = re.match(
        r"^(?:hi|hello|dear|hey|greetings|good (?:morning|afternoon|evening|day))\b",
        greeting,
        re.I,
    )
    check(
        "\n" not in greeting
        and not re.search(r"[\[\]{}<>]", greeting)
        and (standard or greeting == contact.get("greeting")),
        "Start the body with a greeting on its own line; set contact.greeting for a localized salutation",
    )

    for index, paragraph in enumerate(paragraphs[1:], 1):
        lines = [line.strip() for line in paragraph.splitlines()]
        if (
            len(lines) >= 3
            and lines[1] == identity["sender_name"]
            and identity["company_name"] in lines[2:]
        ):
            break
    else:
        raise ValueError(
            "Include a sign-off, sender name and company name before the footer"
        )

    copy = "\n\n".join(paragraphs[1:index])
    language = (
        config.get("email_language", "en").lower().replace("_", "-").split("-")[0]
    )
    if language in {"zh", "ja"}:
        length = sum(char.isalnum() for char in copy)
    else:
        length = len(re.findall(r"[^\W_]+(?:['’\-][^\W_]+)*", copy))
    check(
        length >= 80,
        f"Main copy needs at least 80 words (Chinese/Japanese: characters); found {length}",
    )
    if language == "en":
        check(length <= 180, f"English main copy exceeds 180 words: {length}")
    if step == 0:
        check(
            identity["company_name"].casefold() in copy.casefold(),
            "Introduce the seller's company in the opener's main copy",
        )
        usp = message.get("usp") or {}
        fact = usp.get("fact") if isinstance(usp, dict) else None
        excerpt = usp.get("excerpt") if isinstance(usp, dict) else None
        check(
            type(fact) is int
            and 0 <= fact < len(config["seller_facts"])
            and isinstance(excerpt, str)
            and excerpt.strip()
            and excerpt.strip() in copy
            and excerpt.strip().casefold() != identity["company_name"].casefold(),
            "Identify the opener's buyer-facing USP excerpt and the supporting seller_facts index",
        )


def review(db, data):
    row = lead(db, data["lead"])
    check(row["state"] not in ("stopped", "rejected"), "Lead is closed")
    config = json.loads(campaign(db, row["campaign"])["config"])
    eligible_facts(row, config)
    contact, messages = data["contact"], data["messages"]
    contact["email"] = verified(row, contact)
    check(
        isinstance(messages, list) and 1 <= len(messages) <= 3,
        "Expected one to three messages",
    )
    last = -1
    for msg in messages:
        day = count(msg.get("day"), "day")
        check(day > last, "Cadence must increase")
        check(
            "\n" not in required(msg, "subject") and "\r" not in msg["subject"],
            "Invalid subject",
        )
        required(msg, "body")
        linked_html(msg)
        last = day
    check(messages[0]["day"] == 0, "Opener must be day zero")
    deliveries = db.execute(
        "SELECT * FROM delivery WHERE lead=?", (row["id"],)
    ).fetchall()
    for attempt in deliveries:
        check(attempt["sent"], "Reconcile pending delivery first")
        step = attempt["step"]
        payload = json.loads(attempt["payload"])
        check(
            step < len(messages)
            and payload["message"] == messages[step]
            and payload["to"] == contact["email"]
            and payload["sender"] == config.get("sender"),
            "Already-sent recipient, sender, and steps are immutable",
        )
    for step in range(len(deliveries), len(messages)):
        validate_email_copy(messages[step], step, config, contact)
    if (
        row["contact"] == encode(contact)
        and row["draft"] == encode(messages)
        and row["state"] in {"review", "approved", "complete"}
    ):
        return card(db, row["id"])
    db.execute(
        "UPDATE lead SET contact=?,draft=?,revision=revision+1,state='review',approved=0 WHERE id=?",
        (encode(contact), encode(messages), row["id"]),
    )
    return card(db, row["id"])


def card(db, lid):
    row = dict(lead(db, lid))
    for key in ("facts", "contact", "draft"):
        row[key] = json.loads(row[key]) if row[key] else None
    cfg = json.loads(campaign(db, row["campaign"])["config"])
    row["sender"] = cfg.get("sender")
    row["seller_facts"] = cfg["seller_facts"]
    row["history"] = [
        dict(a)
        for a in db.execute(
            "SELECT step,claimed,sent,receipt FROM delivery WHERE lead=? ORDER BY step",
            (lid,),
        )
    ]
    row["evidence"] = [
        dict(facts=json.loads(e["facts"]), seen=e["seen"])
        for e in db.execute(
            "SELECT facts,seen FROM evidence WHERE lead=? ORDER BY seen", (lid,)
        )
    ]
    row["lookups"] = [
        dict(r)
        for r in db.execute(
            """SELECT s.key,s.endpoint,s.actual,s.receipt,r.result
        FROM spend s LEFT JOIN lookup_result r ON r.key=s.key WHERE s.lead=? ORDER BY s.created""",
            (lid,),
        )
    ]
    row["version"] = fingerprint(row)
    return row


def fingerprint(row):
    fixed = [
        row[key] for key in ("id", "revision", "sender", "facts", "contact", "draft")
    ]
    return hashlib.sha256(encode(fixed).encode()).hexdigest()[:16]


def eligible(db, row, cfg):
    eligible_facts(row, cfg)
    address = verified(row, json.loads(row["contact"]))
    check(
        cfg.get("sender") and cfg.get("mailbox_provider"), "Configure a sending mailbox"
    )
    check(
        cfg.get("sending_permitted") is True,
        "Campaign sending eligibility has not been confirmed",
    )
    provider = cfg["mailbox_provider"].lower()
    if (
        "gmail" in provider
        or "google" in provider
        or cfg["sender"].split("@")[1] in {"gmail.com", "googlemail.com"}
    ):
        check(
            json.loads(row["facts"])["route"] == "invited_email",
            "Gmail requires an invited route here",
        )
    check(
        not db.execute(
            "SELECT 1 FROM suppression WHERE email=?", (address,)
        ).fetchone(),
        "Suppressed recipient",
    )
    check(
        not db.execute(
            "SELECT 1 FROM company_hold WHERE domain=?", (row["domain"],)
        ).fetchone(),
        "This company has an existing conversation",
    )
    return address


def approve(db, data):
    item = card(db, data["lead"])
    check(
        item["state"] in {"review", "approved"} and item["draft"],
        "No reviewable sequence",
    )
    check(required(data, "version") == item["version"], "Approval version is stale")
    cfg = json.loads(campaign(db, item["campaign"])["config"])
    eligible(db, lead(db, item["id"]), cfg)
    scope = count(data["steps"], "steps", 1)
    check(
        scope <= len(item["draft"]) and scope > len(item["history"]),
        "Approval must cover an unsent step",
    )
    for step in range(len(item["history"]), scope):
        validate_email_copy(item["draft"][step], step, cfg, item["contact"])
    db.execute(
        "UPDATE lead SET approved=?,approved_at=COALESCE(approved_at,?),state='approved' WHERE id=?",
        (scope, stamp(), item["id"]),
    )
    audit(db, "approve", item["id"], {"version": item["version"], "steps": scope})
    return {"approved": scope, "version": item["version"]}


def dispatch(db, row, claim=False, mailbox=None):
    cfgrow = campaign(db, row["campaign"])
    cfg = json.loads(cfgrow["config"])
    check(
        row["state"] == "approved" and not cfgrow["paused"],
        "Sending is paused or unapproved",
    )
    address = eligible(db, row, cfg)
    attempts = db.execute(
        "SELECT * FROM delivery WHERE lead=? ORDER BY step", (row["id"],)
    ).fetchall()
    check(
        all(a["sent"] for a in attempts), "Reconcile uncertain delivery in Sent Items"
    )
    step = len(attempts)
    check(step < row["approved"], "No further approved steps")
    messages = json.loads(row["draft"])
    validate_email_copy(messages[step], step, cfg, json.loads(row["contact"]))
    if attempts:
        gap = messages[step]["day"] - messages[step - 1]["day"]
        check(
            now() >= datetime.fromisoformat(attempts[-1]["sent"]) + timedelta(days=gap),
            "Follow-up not due",
        )
    overlap = db.execute(
        """SELECT 1 FROM delivery d JOIN lead l ON d.lead=l.id
        WHERE l.domain=? AND l.id<>? LIMIT 1""",
        (row["domain"], row["id"]),
    ).fetchone()
    check(
        not overlap, "Other outreach exists for this company; review its conversation"
    )
    volume = db.execute(
        """SELECT count(*) FROM delivery d WHERE substr(d.claimed,1,10)=?
        AND json_extract(d.payload,'$.sender')=?""",
        (now().date().isoformat(), cfg["sender"]),
    ).fetchone()[0]
    check(volume < cfg["daily_send_limit"], "Daily mailbox limit reached")
    payload = {
        "lead": row["id"],
        "step": step,
        "sender": cfg["sender"],
        "to": address,
        "message": messages[step],
        "revision": row["revision"],
        "version": card(db, row["id"])["version"],
    }
    if claim:
        check(
            email(required(mailbox, "sender")) == cfg["sender"],
            "Connected mailbox differs from approved sender",
        )
        check(
            mailbox.get("revision") == row["revision"]
            and mailbox.get("recipient") == address,
            "Refresh mailbox checks for the current recipient and revision",
        )
        checked = datetime.fromisoformat(
            required(mailbox, "checked_at").replace("Z", "+00:00")
        )
        check(
            checked.tzinfo and 0 <= (now() - checked).total_seconds() <= 120,
            "Refresh mailbox immediately before claiming",
        )
        check(mailbox.get("clear") is True, "Mailbox is not clear")
        payload["token"] = uuid.uuid4().hex
        db.execute(
            "INSERT INTO delivery(token,lead,step,payload,claimed) VALUES(?,?,?,?,?)",
            (payload["token"], row["id"], step, encode(payload), stamp()),
        )
    return payload


def confirm(db, data):
    token, receipt = required(data, "token"), required(data, "receipt")
    attempt = one(db, "SELECT * FROM delivery WHERE token=?", (token,))
    if attempt["sent"]:
        check(attempt["receipt"] == receipt, "Conflicting receipt")
        return {"sent": attempt["sent"]}
    db.execute(
        "UPDATE delivery SET sent=?,receipt=? WHERE token=?", (stamp(), receipt, token)
    )
    row = lead(db, attempt["lead"])
    if row["state"] == "approved" and attempt["step"] + 1 >= row["approved"]:
        status = (
            "complete" if row["approved"] == len(json.loads(row["draft"])) else "review"
        )
        db.execute("UPDATE lead SET state=? WHERE id=?", (status, row["id"]))
    audit(db, "sent", row["id"], {"token": token, "receipt": receipt})
    return {"recorded": True}


def release(db, data):
    token = required(data, "token")
    attempt = one(db, "SELECT * FROM delivery WHERE token=?", (token,))
    check(
        not attempt["sent"] and data.get("confirmed_never_sent") is True,
        "Only release a claim positively confirmed never sent",
    )
    evidence = required(data, "evidence")
    db.execute("DELETE FROM delivery WHERE token=?", (token,))
    db.execute(
        """UPDATE lead SET approved=0,revision=revision+1,
        state=CASE WHEN state='approved' THEN 'review' ELSE state END WHERE id=?""",
        (attempt["lead"],),
    )
    audit(
        db,
        "release",
        attempt["lead"],
        {"token": token, "previous_claim": attempt["payload"], "evidence": evidence},
    )
    return {"released": True, "fresh_approval_required": True}


def event(db, data):
    address, reason = email(required(data, "email")), required(data, "reason")
    check(reason in STOPS, "Unknown mailbox event")
    if reason in {"opt_out", "hard_bounce"}:
        db.execute("INSERT OR REPLACE INTO suppression VALUES(?,?)", (address, reason))
    host = domain(data.get("domain") or address.split("@")[1])
    if reason in {"reply", "manual_conversation"}:
        db.execute("INSERT OR REPLACE INTO company_hold VALUES(?,?)", (host, reason))
    state = "watch" if reason == "out_of_office" else "stopped"
    db.execute(
        """UPDATE lead SET approved=0,state=CASE WHEN state IN ('stopped','rejected') THEN state ELSE ? END,
      reason=?,revision=revision+1 WHERE domain=? OR json_extract(contact,'$.email')=?""",
        (state, reason, host, address),
    )
    audit(db, "event", address, reason)
    return {"recorded": reason}


def spend(db, data, settle=False):
    key = required(data, "key")
    if settle:
        row = one(db, "SELECT * FROM spend WHERE key=?", (key,))
        actual = count(data["actual_micro"], "actual_micro")
        receipt = required(data, "receipt")
        check(
            row["actual"] in (None, actual) and row["receipt"] in (None, receipt),
            "Conflicting Treg receipt",
        )
        db.execute(
            "UPDATE spend SET actual=?,receipt=? WHERE key=?", (actual, receipt, key)
        )
        if "result" in data:
            db.execute(
                "INSERT OR IGNORE INTO lookup_result VALUES(?,?)",
                (key, encode(data["result"])),
            )
        return {"charged_micro": actual}
    row = lead(db, data["lead"])
    cfg = json.loads(campaign(db, row["campaign"])["config"])
    eligible_facts(row, cfg)
    check(cfg.get("research_enabled", True), "Campaign research is paused")
    check(row["state"] not in {"stopped", "rejected", "complete"}, "Lead closed")
    ceiling, endpoint = (
        count(data["ceiling_micro"], "ceiling_micro"),
        required(data, "endpoint"),
    )
    existing = db.execute("SELECT * FROM spend WHERE key=?", (key,)).fetchone()
    if existing:
        check(
            (existing["lead"], existing["endpoint"], existing["ceiling"])
            == (row["id"], endpoint, ceiling),
            "Treg key collision",
        )
        return {"call_allowed": False, "reservation": dict(existing)}
    total, subtotal = db.execute(
        """SELECT COALESCE(sum(COALESCE(s.actual,s.ceiling)),0),
        COALESCE(sum(CASE WHEN l.id=? THEN COALESCE(s.actual,s.ceiling) ELSE 0 END),0)
        FROM spend s JOIN lead l ON l.id=s.lead WHERE l.campaign=?""",
        (row["id"], row["campaign"]),
    ).fetchone()
    check(
        total + ceiling <= cfg["budget_micro"]
        and subtotal + ceiling <= cfg["per_company_micro"],
        "Treg budget reached",
    )
    db.execute(
        "INSERT INTO spend VALUES(?,?,?,?,NULL,NULL,?)",
        (key, row["id"], endpoint, ceiling, stamp()),
    )
    return {"call_allowed": True, "max_micro": ceiling}


def run(db, action, data):
    if action == "campaign":
        return record(db, data)
    if action == "signal":
        return new_signal(db, data)
    if action == "draft":
        return review(db, data)
    if action == "card":
        return card(db, data["lead"])
    if action == "approve":
        return approve(db, data)
    if action == "claim":
        return dispatch(db, lead(db, data["lead"]), True, data["mailbox"])
    if action == "sent":
        return confirm(db, data)
    if action == "release":
        return release(db, data)
    if action == "event":
        return event(db, data)
    if action in ("reserve", "settle"):
        return spend(db, data, action == "settle")
    if action == "pause":
        campaign(db, data["campaign"])
        check(type(data["paused"]) is bool, "Expected paused boolean")
        db.execute(
            "UPDATE campaign SET paused=? WHERE id=?",
            (data["paused"], data["campaign"]),
        )
        audit(db, action, data["campaign"], data["paused"])
        return {"paused": data["paused"]}
    if action == "decision":
        row = lead(db, data["lead"])
        state = required(data, "state")
        check(state in {"watch", "rejected", "stopped"}, "Invalid disposition")
        check(
            row["state"] not in {"rejected", "stopped"} or state == row["state"],
            "Lead already closed",
        )
        db.execute(
            "UPDATE lead SET state=?,reason=?,approved=0,revision=revision+1 WHERE id=?",
            (state, required(data, "reason"), row["id"]),
        )
        audit(db, action, row["id"], data)
        return {"state": state}
    if action == "checkpoint":
        campaign(db, data["campaign"])
        db.execute(
            "UPDATE campaign SET checkpoint=? WHERE id=?",
            (encode(data["checkpoint"]), data["campaign"]),
        )
        return {"saved": True}
    if action == "status":
        configs = [
            {
                **dict(c),
                "config": json.loads(c["config"]),
                "checkpoint": json.loads(c["checkpoint"]),
            }
            for c in db.execute("SELECT * FROM campaign ORDER BY id")
        ]
        leads = [
            dict(x)
            for x in db.execute("""SELECT id,campaign,domain,state,reason,revision,approved,
                    json_extract(facts,'$.company') AS company FROM lead ORDER BY id""")
        ]
        pending = [
            dict(x)
            for x in db.execute(
                "SELECT token,lead,step,claimed FROM delivery WHERE sent IS NULL"
            )
        ]
        due, held = [], []
        for row in db.execute("SELECT * FROM lead WHERE state='approved'"):
            try:
                due.append(dispatch(db, row))
            except ValueError as exc:
                held.append({"lead": row["id"], "reason": str(exc)})
        costs = [
            dict(x)
            for x in db.execute("""SELECT l.campaign,sum(coalesce(s.actual,0)) charged_micro,
          sum(CASE WHEN s.actual IS NULL THEN s.ceiling ELSE 0 END) reserved_micro
          FROM spend s JOIN lead l ON s.lead=l.id GROUP BY l.campaign""")
        ]
        return {
            "campaigns": configs,
            "leads": leads,
            "due": due,
            "held": held,
            "unreconciled": pending,
            "spend": costs,
        }
    raise ValueError("Unknown action")


def transact(db, action, data):
    db.execute("BEGIN IMMEDIATE")
    try:
        result = run(db, action, data)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices="status campaign signal draft card approve claim sent release event reserve settle pause decision checkpoint".split(),
    )
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument(
        "--input", help="UTF-8 JSON file; otherwise read JSON from stdin, except status"
    )
    args = parser.parse_args()
    # Let newly installed users inspect an empty queue without creating personal state.
    if args.action == "status" and not Path(args.db).exists():
        print(
            json.dumps(
                {
                    key: []
                    for key in (
                        "campaigns",
                        "leads",
                        "due",
                        "held",
                        "unreconciled",
                        "spend",
                    )
                },
                indent=2,
            )
        )
        return 0
    db = connect(args.db)
    try:
        data = (
            json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
            if args.input
            else (
                {}
                if args.action == "status"
                else json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
            )
        )
        result = transact(db, args.action, data)
        print(json.dumps(result, ensure_ascii=True, indent=2))
    except (ValueError, TypeError, KeyError, sqlite3.Error) as error:
        print(f"Queue: {error}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
