"""No SQL computes on a column an encrypted project stores sealed (E1
contract, Revision 1, choice 1b): a function, a concatenation, LIKE, an
ordering or a comparison with a parameter would run on ciphertext and
silently give a wrong answer. Each known exception is listed with why."""

import ast
import re
from pathlib import Path

COLS = (
    r"(?:\w+\.)?(?:name|title|draft|system_prompt|system_prompt_name|summary|forked_from_title"
    r"|content|reasoning|tool_calls|tool_summary)"
)
FUNCS = (
    r"(?:substr|substring|length|lower|upper|trim|ltrim|rtrim|instr|max|min|group_concat"
    r"|replace|coalesce|ifnull|json_\w+|hex|printf|format|unicode|glob|like)"
)
PATTERNS = [
    re.compile(rf"\b{FUNCS}\s*\(\s*{COLS}\b", re.IGNORECASE),
    re.compile(rf"\b{COLS}\s*\|\|", re.IGNORECASE),
    re.compile(rf"\|\|\s*{COLS}\b", re.IGNORECASE),
    re.compile(rf"\b{COLS}\s+(?:NOT\s+)?(?:LIKE|GLOB)\b", re.IGNORECASE),
    re.compile(
        rf"\b(?:WHERE|AND|OR|ON)\s+{COLS}\s*(?:=|<>|!=|<|>|IS)\s*(?:\?|:\w+)", re.IGNORECASE
    ),
    re.compile(rf"ORDER BY[^\"']*\b{COLS}\b", re.IGNORECASE),
]
SQL = re.compile(r"\b(SELECT|UPDATE|INSERT|DELETE|WHERE|ORDER BY)\b")
ALLOWED = {
    # prompts.name: never sealed.
    ("bungalow/routes/admin.py", "ORDER BY name"),
    ("bungalow/routes/prompts.py", "ORDER BY name"),
    # The drafts' compare-and-sets compare the stored value as stored (codec.raw).
    ("bungalow/turnrun.py", "AND draft = ?"),
    ("bungalow/routes/conversations.py", "AND draft IS ?"),
    # A name sealed before 032 is rewritten plain only if still that same blob.
    ("bungalow/routes/projects.py", "AND name = ?"),
}
ROOT = Path(__file__).resolve().parent.parent


def sql_strings(path: Path) -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if SQL.search(text):
            out.append((node.lineno, text))
    return out


def test_no_sql_computes_on_a_sealed_column() -> None:
    found = set()
    for path in sorted((ROOT / "bungalow").rglob("*.py")):
        relative = str(path.relative_to(ROOT))
        for line, text in sql_strings(path):
            for pattern in PATTERNS:
                for match in pattern.finditer(text):
                    found.add((relative, match.group(0), line))
    unexpected = sorted(hit for hit in found if hit[:2] not in ALLOWED)
    assert not unexpected, f"SQL on a sealed column: {unexpected}"
    assert {hit[:2] for hit in found} == ALLOWED, "an allowed exception is gone: drop it"


def test_the_scan_sees_what_it_should() -> None:
    for sample in (
        "SELECT length(reasoning) FROM messages",
        "UPDATE conversations SET draft = :content || char(10) || draft",
        "SELECT * FROM conversations WHERE title LIKE ?",
        "SELECT * FROM messages WHERE content = ?",
        "SELECT * FROM conversations ORDER BY title",
        "SELECT json_extract(tool_calls, '$[0]') FROM messages",
    ):
        assert any(p.search(sample) for p in PATTERNS), sample
