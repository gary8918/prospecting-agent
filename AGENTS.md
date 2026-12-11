# Working with this project

For campaign work in Codex, load [the prospecting agent](SKILL.md) and follow its ledger and review workflow. From this folder, `python scripts/ledger.py status` opens the queue. To start, give Codex a product brief, USPs and target market. The same agent can be invoked from another chat as `$prospecting-agent` after installation.

Source files and tests contain no campaign data. The default database is in the current OS user's local application data directory. For an isolated project, set `PROSPECTING_AGENT_DB` to a private path. Run `python -m unittest discover -s tests -v` from this directory to verify the queue and mailbox safeguards using local fixtures.
