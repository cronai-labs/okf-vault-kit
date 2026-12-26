"""kitlayout — rename a vault's folders between the numbered and the plain names (#113).

`plan` works out which folders to rename and what has to be rewritten because of it, and touches nothing;
kitupgrade makes the change as one transaction. Rewritten is what has a syntax that says "this is a path
in the vault": links, embeds, search and view filters, canvases, Obsidian's own settings, the kit config.
Everything else that names an old folder (prose, other tools' files, scripts) is listed with file and line
and left alone: the kit cannot know what it means there.

A `_` folder is a tool's own (VaultOre keeps its runs in `_vaultore`): it is neither rewritten nor listed.

Only the kit's two names for a role are exchanged. A folder with a name of the user's own stays.
"""
from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path

import kitlib
import kitupgrade
from kitupgrade import Change, Plan, Refused, State, Step

TARGETS = ("plain", "numbered")
OBSIDIAN = ("app.json", "bookmarks.json", "daily-notes.json", "templates.json")
_FENCE = re.compile(r"^(?P<mark>`{3,}|~{3,})[ \t]*(?P<lang>[\w-]*)[^\n]*\n(?P<body>.*?)(?:^(?P=mark)[`~]*[ \t]*$|\Z)", re.DOTALL | re.MULTILINE)
_SPAN = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)
_QUERIES = {"query", "dataview", "tasks", "base", "bases"}      # fenced blocks Obsidian runs, whose paths are live
# What stands before a path in a search, a query, a view or Obsidian's settings. Needed for the plain names only.
_PATH = (r"\bpath:\s*[\"']?|\b(?:path|folder)[ \t]+(?:does not include|includes?)[ \t]+[\"']?|\binFolder\(\s*[\"']"
         r"|\bfile\.(?:folder|path)\s*(?:[=!]=?|,)\s*[\"']"
         r"|\"(?:path|file|folder|template|newFileFolderPath|attachmentFolderPath)\"\s*:\s*\"")
_FROM = re.compile(r"\bFROM\b.*?(?=\b(?:WHERE|SORT|GROUP|FLATTEN|LIMIT)\b|\Z)", re.DOTALL | re.IGNORECASE)    # Dataview's folders
_IGNORED = re.compile(r"\"userIgnoreFilters\"\s*:\s*\[[^\]]*\]")
_INLINE = re.compile(r"(\]\()(<[^<>\n]*>|[^)\s]+)")
_DEFINITION = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]+)(<[^<>\n]*>|\S+)", re.MULTILINE)
_WIKI = re.compile(r"(\[\[)([^\]|#\n]+)")
_LISTED = {".md", ".yml", ".yaml", ".json", ".jsonld", ".base", ".canvas", ".csv", ".tsv", ".txt", ".toml", ".ini", ".cfg",
           ".py", ".sh", ".zsh", ".ps1", ".js", ".ts", ".css", ".bean", ".beancount"}
_BIG = 2_000_000
_ODD = (f"{kitlib.CONFIG_REL} is written in a form the kit cannot rewrite safely; nothing was written. Put `layout:` on a line of its "
        "own, with one `role: folder` on each line below it, and run this again")
_SCHEDULED = re.compile(r"\A---\n(?=.*^ore:\s*true\b)(?=.*^schedule:)", re.DOTALL | re.MULTILINE)


def renames(root: Path, to: str) -> tuple[dict[str, str], list[str]]:
    """({folder now: folder then}, notes) for the roles that have the kit's other name today."""
    layout = kitlib.vault_layout(root)
    moves, notes = {}, []
    for role, numbered in kitlib.ROLES.items():
        old, new = (numbered, role) if to == "plain" else (role, numbered)
        if old == new or not (root / layout[role]).is_dir():
            continue
        if layout[role] == old:
            moves[old] = new
        elif layout[role] != new:
            notes.append(f"kept: {layout[role]} is your own name for the {role} folder")
    for old, new in moves.items():
        kitupgrade._path(root, old)                  # refuses a link
        if kitlib._present(root / new):
            raise Refused(f"{new} exists already, so {old} cannot be renamed to it; move it away or merge the two first")
    return moves, notes


# ---------------------------------------------------------------- rewriting

def _first(moves: dict[str, str]) -> str:
    return "|".join(re.escape(k) for k in moves)


def _words(moves: dict[str, str]) -> bool:
    """Are the names to replace plain ones? `people` is also a word, a tag or a property; `05-people` is only a folder."""
    return not any(name[0].isdigit() for name in moves)


def _where_a_path_is_meant(text: str, moves: dict[str, str]) -> str:
    return re.sub(rf"({_PATH})({_first(moves)})(?=[/\"'\s)\],]|$)", lambda m: m.group(1) + moves[m.group(2)], text, flags=re.MULTILINE)


def in_query(text: str, moves: dict[str, str]) -> str:
    """A search, a filter or a query: each old name that starts a path."""
    if not _words(moves):
        return re.sub(rf"(?<![\w/.-])({_first(moves)})(?=[/\"'\s)\],]|$)", lambda m: moves[m.group(1)], text, flags=re.MULTILINE)
    return _FROM.sub(lambda f: _quoted(f.group(0), moves), _where_a_path_is_meant(text, moves))


def in_strings(text: str, moves: dict[str, str]) -> str:
    """JSON, .base and .canvas files: quoted strings that are a path from the vault's root."""
    if not _words(moves):
        return _quoted(text, moves)
    return _IGNORED.sub(lambda m: _quoted(m.group(0), moves), _where_a_path_is_meant(text, moves))


def _quoted(text: str, moves: dict[str, str]) -> str:
    return re.sub(rf"([\"'])({_first(moves)})(?=/|\1)", lambda m: m.group(1) + moves[m.group(2)], text)


def _in_rules(text: str, moves: dict[str, str]) -> str:
    """The entries of the config's `confidentiality:` block, without its comments."""
    entry = re.compile(rf"(?<![\w/.*-])({_first(moves)})(?=[/\"'\s\],]|$)")
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if re.match(r"[^\s#]", line):
            inside = re.match(r"confidentiality\s*:", line) is not None
        if inside:
            at = m.start() if (m := re.search(r"(?:^|\s)#", line)) else len(line)
            line = entry.sub(lambda m: moves[m.group(1)], line[:at]) + line[at:]
        out.append(line)
    return "".join(out)


def _destination(raw: str, folder: list[str], moves: dict[str, str]) -> str:
    """A link's destination as written, from a note in `folder` (its place before the renames)."""
    dest = raw[1:-1] if raw.startswith("<") else raw
    if kitlib.local_link(raw) is None:
        return raw
    path, sep, rest = dest.partition("#")
    here = [] if path.startswith("/") else list(folder)
    parts = path.split("/")
    for i, part in enumerate(parts):
        name = urllib.parse.unquote(part)
        if name in ("", "."):
            continue
        if name == "..":
            if not here:
                return raw                           # out of the vault, and not back in by a name we know
            here.pop()
            continue
        if not here and name in moves:
            parts[i] = moves[name]
        here.append(name)
    new = "/".join(parts) + sep + rest
    return f"<{new}>" if raw.startswith("<") else new


def in_note(text: str, rel: str, moves: dict[str, str]) -> str:
    """A note: its links and embeds, and the searches in it. Other code, fenced or not, stays as it is."""
    folder = rel.split("/")[:-1]

    def links(prose: str) -> str:
        prose = _INLINE.sub(lambda m: m.group(1) + _destination(m.group(2), folder, moves), prose)
        prose = _DEFINITION.sub(lambda m: m.group(1) + _destination(m.group(2), folder, moves), prose)
        return _WIKI.sub(lambda m: m.group(1) + re.sub(rf"^(/?)({_first(moves)})(?=/)", lambda n: n.group(1) + moves[n.group(2)], m.group(2)), prose)

    def outside_spans(prose: str) -> str:
        out, at = [], 0
        for m in _SPAN.finditer(prose):
            out += [links(prose[at:m.start()]), m.group(0)]
            at = m.end()
        return "".join([*out, links(prose[at:])])
    out, at = [], 0
    for m in _FENCE.finditer(text):
        out.append(outside_spans(text[at:m.start()]))
        out.append(in_query(m.group(0), moves) if m.group("lang").lower() in _QUERIES else m.group(0))
        at = m.end()
    return "".join([*out, outside_spans(text[at:])])


def in_config(text: str, moves: dict[str, str], layout: dict[str, str]) -> str:
    """The kit config: its confidentiality rules, and the `layout:` block set to `layout`. Comments and
    everything else stay. `plan` proves the result by reading it back."""
    text = (_in_rules if _words(moves) else in_query)(text, moves)
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    start = next((i for i, ln in enumerate(lines) if re.match(r"layout\s*:", ln)), None)
    if start is None:
        head = [f"# which folder is which (docs/tools.md){eol}", f"layout:{eol}"]
        return "".join([*lines, *head, *(f"  {role}: {name}{eol}" for role, name in layout.items())])
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"[^\s#]", lines[i])), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    left = dict(layout)
    indent = "  "
    for i in range(start + 1, end):
        if m := re.match(r"(\s+)([a-z_]+)(\s*:\s*)([^\s#]+|\"[^\"]*\"|'[^']*')", lines[i]):
            indent = m.group(1)
            if m.group(2) in left:
                lines[i] = m.group(1) + m.group(2) + m.group(3) + left.pop(m.group(2)) + lines[i][m.end():]
    return "".join([*lines[:end], *(f"{indent}{role}: {name}{eol}" for role, name in left.items()), *lines[end:]])


# ---------------------------------------------------------------- the plan

def _rewritten(rel: str, text: str, moves: dict[str, str]) -> str:
    suffix = os.path.splitext(rel)[1].lower()
    if rel.startswith(".obsidian/"):
        return in_strings(text, moves) if rel.removeprefix(".obsidian/") in OBSIDIAN else text
    if suffix == ".md":
        return in_note(text, rel, moves)
    return in_strings(text, moves) if suffix in (".base", ".canvas") else text


def moved(rel: str, moves: dict[str, str]) -> str:
    first, sep, rest = rel.partition("/")
    return moves.get(first, first) + sep + rest if sep else rel


def _files(root: Path):
    """Every text file the renames may concern, vault-relative. Not git's, not the kit's machine state."""
    for folder, names, files in os.walk(root):
        rel = Path(folder).relative_to(root)
        top = rel == Path(".")
        names[:] = sorted(n for n in names if not n.startswith("_") and n not in (".git", "node_modules", ".trash", ".venv", "__pycache__") and not (top and n == ".kit")
                          and not (Path(folder) / n).is_symlink())
        for n in sorted(files):
            p = Path(folder) / n
            if p.suffix.lower() in _LISTED and not p.is_symlink() and p.stat().st_size <= _BIG:
                yield (rel / n).as_posix() if not top else n


def plan(root: Path, to: str) -> tuple[Plan | None, list[str], list[tuple[str, int, str]]]:
    """(plan or None, notes, what is left) for `layout --to`. Reads only. Raises Refused.

    What is left: (file as it is called afterwards, line, text) of each old name that is not rewritten.
    """
    root = Path(root).resolve()
    if broken := kitlib.confidentiality_config_error(root):
        raise Refused(f"{broken} — fix it first: the kit would not know which confidential folders to rename")
    moves, notes = renames(root, to)
    if not moves:
        return None, notes, []
    step = Step(f"folders-{to}")
    left: list[tuple[str, int, str]] = []
    names = _first(moves)
    old_name = re.compile(rf"(?<![\w-])(?:{names})/|([\"'])(?:{names})\1" if _words(moves) else rf"(?<![\w-])(?:{names})(?![\w-])")
    for rel in _files(root):
        if rel in (kitlib.CONFIG_REL, kitlib.LOCK_REL):
            continue
        before = kitupgrade.read_state(root, rel)
        try:
            text = (before.data or b"").decode("utf-8")
        except UnicodeDecodeError:
            notes.append(f"not looked at: {rel} is not UTF-8")
            continue
        private = any(kitlib.is_private_dir(p) and p != ".obsidian" for p in rel.split("/")[:-1])
        new = text if private else _rewritten(rel, text, moves)
        if new != text:
            step.changes.append(Change(moved(rel, moves), before, State(new.encode("utf-8"), before.mode)))
        if rel.partition("/")[0] in moves and _SCHEDULED.search(text.replace("\r\n", "\n").partition("\n---\n")[0]):
            notes.append(f"{moved(rel, moves)}: a scheduled VaultOre workflow; approve it again after the rename, or it does not run")
        if "/plugins/" not in rel or rel.endswith("/data.json"):
            left += [(moved(rel, moves), n, line.strip()) for n, line in enumerate(new.splitlines(), 1) if old_name.search(line)]
    step.changes.append(_config(root, moves))
    names = ", ".join(f"{a} → {b}" for a, b in moves.items())
    step.lines += [(f"renamed {len(moves)} folder(s): {names}", f"would rename {len(moves)} folder(s): {names}"),
                   (f"rewrote the paths in {len(step.changes)} file(s)", f"would rewrite the paths in {len(step.changes)} file(s)")]
    lock = kitupgrade.read_state(root, kitlib.LOCK_REL)
    number = max(kitlib.LAYOUT_SCHEMA, kitlib.vault_schema(root).number or 0)
    return Plan([step], number, lock, moves=list(moves.items())), notes, left


def _config(root: Path, moves: dict[str, str]) -> Change:
    before = kitupgrade.read_state(root, kitlib.CONFIG_REL)
    text = (before.data or b"").decode("utf-8")
    policy, old = kitlib.confidentiality_policy(root), kitlib.vault_layout(root)
    layout = {role: moves[old[role]] for role in kitlib.ROLES if old[role] in moves}
    wanted = {role: moved(path, moves) if "/" in path else moves.get(path, path) for role, path in policy.layout} | layout
    new = in_config(text, moves, {r: wanted[r] for r in wanted if r in layout or dict(policy.layout).get(r) != wanted[r]})
    try:
        got = kitlib.parse_confidentiality(kitlib.yaml.safe_load(new), kitlib.CONFIG_REL)
    except (kitlib.PolicyConfigError, kitlib.yaml.YAMLError) as exc:
        raise Refused(_ODD) from exc
    if dict(got.layout) != wanted:
        raise Refused(_ODD)
    return Change(kitlib.CONFIG_REL, before, State(new.encode("utf-8"), before.mode))
