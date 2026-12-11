# Prospecting Agent for Codex

Give Codex a catalog, product brief or website, tell it which selling points you can substantiate, and name your target market. It proposes buying situations, finds evidence, looks for the right contacts through your Treg account, and writes an email sequence for each qualified company. You review the sources, recipient, wording and schedule in Codex before authorizing a send.

## Install

1. Extract the download. Open the `prospecting-agent` folder in Codex, or install it for all your local Codex chats by running `python install.py` in that folder. Python 3.10 or later is required. On macOS or Linux the command may be `python3 install.py`.
2. Start a new Codex chat and enter **Use $prospecting-agent to start my first campaign.** Supply your product, USPs, market, and the name and company to use in your signature. Codex asks for anything missing. Your existing Codex sign-in powers research and writing.
3. When you want contact enrichment, connect your own Treg account. Ask Codex to connect the official Treg MCP server or run `codex mcp add treg --url https://treg.to/mcp/` and finish sign-in. If already registered, use `codex mcp login treg` only when authentication needs refreshing. Set your own Treg spending limit. [Treg](https://treg.to/)
4. When you want delivery, choose your eligible business inbox. Ask Codex to connect it and check its read and send capabilities. An optional TLS IMAP/SMTP transport is included for compatible mailboxes. Mailbox requirements and configuration are in [the operating guide](references/operations.md).

## Use in chat

- **Find companies for these two buying situations.** The agent saves observed evidence and flags what it still needs to qualify.
- **Show me the next three drafts.** Review the source, contact, exact sequence and cadence. You can edit individual steps, approve the opener only, or approve the displayed sequence.
- Each first email introduces your company and explains a verified USP that matters to the recipient. Follow-ups can focus on the new topic. Every English email has 80–180 words of main copy, a greeting, and a sign-off with your name and company.
- **Give me three ways to write to this buyer.** Compare alternative openers for the same recipient and choose one. You can also give Codex a couple of emails you've written so it can pick up your tone.
- **Show me why each email is worth sending.** See the buyer decision, the seller capability and terms that make it relevant, and the evidence behind each angle. Codex checks the sequence for repeated requests and compares drafts across companies for repeated pitches.
- **Run this every weekday at 9 in my time zone.** Codex Desktop can create a recurring check-in for your campaign. It resumes from its checkpoint and sends only messages you already approved. Local execution depends on your Codex scheduling environment and mailbox access.
- **Pause outbound for this campaign.** Research can continue. Ask to stop all campaign work to pause both.

Each installation starts empty. Campaigns, lookups, approvals, replies and send history stay in your local user data directory. Treg and inbox access are connected under your own account. Distribute the release ZIP to share the agent. Keep your database and account credentials private. On a shared computer use separate OS accounts for independent users.

The download includes readable source and a fixture-based test suite. From the extracted folder run `python -m unittest discover -s tests -v`.
