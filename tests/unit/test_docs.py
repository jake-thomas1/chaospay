"""Links in the documentation must keep pointing at the code they describe."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
DOCUMENTS = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_links_match_the_code(document: Path) -> None:
    text = document.read_text(encoding="utf-8")
    problems = []
    # A link's own text can contain brackets, as in `"refund": (`, so match those links first.
    exact = re.findall(r"\[`([^`]+)`\]\(([^)\s#]+)#L(\d+)\)", text)
    for snippet, target, number in exact:
        path = (document.parent / target).resolve()
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        line = lines[int(number) - 1] if int(number) <= len(lines) else ""
        if snippet not in line:
            problems.append(f"{target}#L{number} does not contain {snippet!r}")
    for _, target in _LINK.findall(text):
        path_part = target.partition("#")[0]
        if "://" in target or not path_part:
            continue
        if not (document.parent / path_part).exists():
            problems.append(f"{target} does not exist")
    hint = "run: uv run python scripts/update_doc_links.py"
    assert not problems, "\n".join([*problems, hint])
    if document.name == "LEARN.md":
        assert len(exact) > 40  # the pattern above really found them


def test_the_learning_guide_is_complete() -> None:
    text = (ROOT / "docs" / "LEARN.md").read_text(encoding="utf-8")
    changes, questions = text.split("\n## 4. ")[1].split("\n## 5. ")
    assert re.findall(r"^\*\*(\d+)\.", changes, re.M) == [str(n) for n in range(1, 11)]
    assert re.findall(r"^\*\*(\d+)\.", questions, re.M) == [str(n) for n in range(1, 31)]
