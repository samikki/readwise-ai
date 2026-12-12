#!/usr/bin/env python3
"""Sync taste_profile.md from an external source.

Copies the file specified by [profile] source in config.toml to taste_profile.md.
Useful when you maintain your taste profile in another tool (e.g. Obsidian)
and want to keep the local copy up to date.

YAML frontmatter and Obsidian comments (%% ... %%) are stripped, so notes to
yourself in the source file never reach the prompt sent to the model.

    python sync_profile.py
"""

import re
import sys
from pathlib import Path

from readwise_ai.config import TASTE_PROFILE_SOURCE

_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_OBSIDIAN_COMMENT = re.compile(r"%%.*?%%", re.DOTALL)


def clean_profile(text: str) -> str:
    """Remove YAML frontmatter and Obsidian %% comments from profile text."""
    text = _FRONTMATTER.sub("", text, count=1)
    text = _OBSIDIAN_COMMENT.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def main() -> None:
    src = Path(TASTE_PROFILE_SOURCE)
    dst = Path("taste_profile.md")

    if not src.exists():
        print(f"Source not found: {src}", file=sys.stderr)
        sys.exit(1)

    dst.write_text(clean_profile(src.read_text(encoding="utf-8")), encoding="utf-8")
    print(f"Synced: {src} → {dst}")


if __name__ == "__main__":
    main()
