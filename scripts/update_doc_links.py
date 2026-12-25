"""Repair line numbers in documentation links after the code has moved.

Links look like [`some code`](../path/file.py#L12). Each one is pointed at the line that
contains `some code`, choosing the nearest if there are several.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
LINK = re.compile(r"\[`([^`]+)`\]\(([^)\s#]+)#L(\d+)\)")


def main() -> int:
    missing = 0
    for document in (ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))):

        def repair(match: re.Match[str], folder: Path = document.parent) -> str:
            nonlocal missing
            snippet, target, old = match[1], match[2], int(match[3])
            path = folder / target
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            found = [number for number, line in enumerate(lines, 1) if snippet in line]
            if not found:
                missing += 1
                print(f"{target}: nothing contains {snippet!r}; edit this link by hand")
                return match[0]
            nearest = min(found, key=lambda number: abs(number - old))
            return f"[`{snippet}`]({target}#L{nearest})"

        before = document.read_text(encoding="utf-8")
        after = LINK.sub(repair, before)
        if after != before:
            document.write_text(after, encoding="utf-8", newline="\n")
            print(f"updated {document.relative_to(ROOT)}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
