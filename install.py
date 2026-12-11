"""Install the shared skill into the current user's Codex profile."""

import argparse
import os
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SKILL_FILES = (
    "SKILL.md",
    "README.md",
    "agents/openai.yaml",
    "references/operations.md",
    "scripts/ledger.py",
    "scripts/mailbox_worker.py",
)


def install(destination, update=False):
    destination = Path(destination)
    for relative in SKILL_FILES:
        if not (ROOT / relative).is_file():
            raise SystemExit(f"Incomplete release: {relative} is missing")
    if destination.exists() and not update:
        raise SystemExit(
            f"Already installed at {destination}. Use --update to replace the skill files."
        )
    if destination.is_symlink() or any(
        (destination / rel).is_symlink()
        for rel in (*SKILL_FILES, "scripts", "agents", "references")
    ):
        raise SystemExit(
            "Choose a skill installation directory without symbolic links."
        )
    for relative in SKILL_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != (ROOT / relative).resolve():
            shutil.copy2(ROOT / relative, target)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update",
        action="store_true",
        help="Refresh files from this release in an existing installation",
    )
    args = parser.parse_args()
    codex_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    print(
        f"Installed prospecting-agent at {install(codex_dir / 'skills' / 'prospecting-agent', args.update)}"
    )
