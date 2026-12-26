"""kitlayout — rename a vault's folders between the numbered and the plain names (#113).

`plan` works out which folders to rename and what has to be rewritten because of it, and touches nothing;
kitupgrade makes the change as one transaction. Rewritten is what has a syntax that says "this is a path
in the vault": links, embeds, search and view filters, canvases, Obsidian's own settings, the kit config.
Everything else that names an old folder (prose, other tools' files, scripts) is listed with file and line
and left alone: the kit cannot know what it means there.

A rule that hides something (the config's confidentiality rules, `.gitignore`, `.gitattributes`) is not left
to the user to notice: one that names an old folder in a way the kit cannot follow stops the whole thing,
also when no file matches it yet. git's rules are never replaced: a rule for an old name gets the same one for
the new name beside it, and both stay, also after an undo or a repair. So a run that was killed, another computer where git
left files behind in the old folder, and a folder that goes back are all covered by the same two lines.

A `_` folder is a tool's own (VaultOre keeps its runs in `_vaultore`): it is neither rewritten nor listed.

Only the kit's two names for a role are exchanged. A folder with a name of the user's own stays.
"""
from __future__ import annotations

import contextlib
import difflib
import fnmatch
import json
import os
import re
import urllib.parse
from pathlib import Path

import kitlib
import kitupgrade
from kitupgrade import GIT_FILES, Change, Names, Plan, Refused, State, Step

TARGETS = ("plain", "numbered")
OBSIDIAN = ("app.json", "bookmarks.json", "daily-notes.json", "templates.json")
_SPAN = re.compile(r"(`+)(?!`)[^\n]+?(?<!`)\1(?!`)")
_QUERIES = {"query", "dataview", "tasks", "base", "bases"}      # fenced blocks Obsidian runs, whose paths are live
# What stands before a path in a search, a query, a view or Obsidian's settings.
_BEFORE_QUOTED = (r"\bpath:\s*|\b(?:path|folder)[ \t]+(?:does not include|includes?)[ \t]+|\binFolder\(\s*"
                  r"|\bfile\.(?:folder|path)(?:\s*(?:[=!]=?|,)\s*|\.(?:startsWith|contains)\(\s*)"
                  r"|\"(?:path|file|folder|template|newFileFolderPath|attachmentFolderPath)\"\s*:\s*")
# Dataview's folders: FROM and the folders, tags and links after it. A string is taken whole, so one with the word in it is none.
_FROM = re.compile(r'"(?:[^"\\\n]|\\.)*"|(?<![\w.])FROM(?=[\s(])(?:\n[ \t>]*|\s|[()!-]|\b(?:and|or|outgoing)\b|#[\w/-]+|\[\[[^\]\n]*\]\]|"[^"\n]*")+', re.IGNORECASE)
_IGNORED = re.compile(r'"userIgnoreFilters"\s*:\s*\[(?:"(?:[^"\\]|\\.)*"|[^\]"])*\]')
_INLINE = re.compile(r"(\]\()(<[^<>\n]*>|[^)\s]+)")
_DEFINITION = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]+)(<[^<>\n]*>|\S+)", re.MULTILINE)
_WIKI = re.compile(r"(\[\[)([^\]|#\n]+)")
_REWRITTEN = {".md", ".base", ".canvas"}
_TEXT = {".yml", ".yaml", ".json", ".jsonld", ".csv", ".tsv", ".txt", ".toml", ".ini", ".cfg", ".py", ".sh", ".js", ".ts", ".html"}
_NOT_TEXT = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".tif", ".tiff", ".mp3", ".m4a", ".wav", ".mp4", ".mov", ".zip",
             ".gz", ".docx", ".xlsx", ".pptx", ".sqlite", ".db", ".woff", ".woff2", ".ttf"}
_BIG = 2_000_000                 # for a file that would only be listed
_ODD = (f"{kitlib.CONFIG_REL} is written in a form the kit cannot rewrite safely; nothing was written. Put `layout:` on a line of its "
        "own, with one `role: folder` on each line below it, and run this again")
_SCHEDULED = re.compile(r"\A---\n(?=.*^ore:\s*true\b)(?=.*^schedule:)", re.DOTALL | re.MULTILINE)


def renames(root: Path, to: str) -> tuple[Names, list[str]]:
    """({folder now: folder then}, notes) for the roles that have the kit's other name today."""
    layout = kitlib.vault_layout(root)
    moves, notes = {}, []
    for role, numbered in kitlib.ROLES.items():
        old, new = (numbered, role) if to == "plain" else (role, numbered)
        if old == new or not (root / layout[role]).is_dir():
            continue
        if layout[role] == old:
            on_disk = [p.name for p in root.iterdir() if p.name.casefold() == old.casefold()]
            moves[old if old in on_disk or not on_disk else on_disk[0]] = new      # as it is spelt, for the way back
        elif layout[role] != new:
            notes.append(f"kept: {layout[role]} is your own name for the {role} folder")
    for old, new in moves.items():
        kitupgrade._path(root, old)                  # refuses a link
        if kitlib._present(root / new):
            raise Refused(f"{new} exists already, so {old} cannot be renamed to it; move it away or merge the two first")
    return Names(moves, root), notes


# ---------------------------------------------------------------- rewriting

def _first(moves: dict[str, str]) -> str:
    return f"(?{'i' if getattr(moves, 'anycase', False) else ''}:{'|'.join(re.escape(k) for k in moves)})"


def _words(moves: dict[str, str]) -> bool:
    """Are the names to replace plain ones? `people` is also a word, a tag or a property; `05-people` is only a folder."""
    return not any(name[0].isdigit() for name in moves)


def _where_a_path_is_meant(text: str, moves: dict[str, str]) -> str:
    name = _first(moves)
    for before, after in ((rf"(?:{_BEFORE_QUOTED})\\?[\"']", r"/|\\?[\"']"), (r"\bpath:", r"[/\s)\]\"'\\]|$"),
                          (r"\b(?:path|folder)[ \t]+(?:does not include|includes?)[ \t]+", r"/|\s*$"),
                          (r"\[\[|\bhasLink\(\s*\\?[\"']", "/")):
        text = re.sub(rf"({before})({name})(?={after})", lambda m: m.group(1) + moves[m.group(2)], text, flags=re.MULTILINE)
    return text


def in_query(text: str, moves: dict[str, str]) -> str:
    """A search, a filter or a query: each old name that starts a path."""
    name = _first(moves)
    if not _words(moves):
        return re.sub(rf"(?<=[\"'])({name})(?=/|\\?[\"'])|(?<![\w/.#\"'-])({name})(?=[/\"'\s)\],\\]|$)",
                      lambda m: moves[m.group(0)], text, flags=re.MULTILINE)
    return _FROM.sub(lambda f: f.group(0) if f.group(0)[0] == '"' else _quoted(f.group(0), moves), _where_a_path_is_meant(text, moves))


def in_strings(text: str, moves: dict[str, str]) -> str:
    """Obsidian's settings and .base files: strings that are a path from the vault's root, and searches in them."""
    text = _where_a_path_is_meant(text, moves)
    return _IGNORED.sub(lambda m: _quoted(m.group(0), moves), text) if _words(moves) else _quoted(text, moves)


def in_canvas(text: str, moves: dict[str, str]) -> str:
    """A canvas: the files on it, and the wikilinks on its cards. The rest of a card is prose."""
    return re.sub(rf"(\"file\"\s*:\s*\"|\[\[)({_first(moves)})(?=/)", lambda m: m.group(1) + moves[m.group(2)], text)


def _quoted(text: str, moves: dict[str, str]) -> str:
    return re.sub(rf"([\"'])({_first(moves)})(?=/|\\?\1)", lambda m: m.group(1) + moves[m.group(2)], text)


def _in_rules(text: str, moves: dict[str, str]) -> str:
    """The entries of the config's `confidentiality:` block, without its comments. In any case, as the rules are judged."""
    names = Names(moves)
    names.anycase = True
    entry = re.compile(rf"((?:^\s*(?:-\s+)?|[\[,]\s*)(?:[\"']\s*)?(?:\./)*)({_first(names)})(?=[/\\]|[\"']?\s*(?:[\],#]|$))")
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if re.match(r"[^\s#]", line):
            inside = re.match(r"[\"']?confidentiality[\"']?\s*:", line) is not None
        if inside:
            at = m.start() if (m := re.search(r"(?:^|\s)#", line)) else len(line)
            line = entry.sub(lambda m: m.group(1) + names[m.group(2)], line[:at]) + line[at:]
        out.append(line)
    return "".join(out)


def _destination(raw: str, folder: list[str], moves: dict[str, str]) -> str:
    """A link's destination as written, from a note in `folder` (its place before the renames)."""
    dest = raw[1:-1] if raw.startswith("<") else raw
    if kitlib.local_link(raw) is None:
        return raw
    path, sep, rest = dest.partition("#")
    new = _walked(path, folder, moves) + sep + rest
    return f"<{new}>" if raw.startswith("<") else new


def _walked(path: str, folder: list[str], moves: dict[str, str]) -> str:
    """A relative path, or one from the root with a `/` in front, with the renamed folder it goes through."""
    here = [] if path.startswith("/") else list(folder)
    parts = path.split("/")
    for i, part in enumerate(parts):
        name = urllib.parse.unquote(part)
        if name in ("", "."):
            continue
        if name == "..":
            if not here:
                return path                          # out of the vault, and not back in by a name we know
            here.pop()
            continue
        if not here and name in moves:
            parts[i] = moves[name]
        here.append(name)
    return "/".join(parts)


def in_note(text: str, rel: str, moves: dict[str, str]) -> str:
    """A note: its links and embeds, and the searches in it. Other code, fenced or not, stays as it is."""
    folder = rel.split("/")[:-1]

    def links(prose: str) -> str:
        prose = _INLINE.sub(lambda m: m.group(1) + _destination(m.group(2), folder, moves), prose)
        prose = _DEFINITION.sub(lambda m: m.group(1) + _destination(m.group(2), folder, moves), prose)
        return _WIKI.sub(lambda m: m.group(1) + wiki(m.group(2)), prose)

    def wiki(path: str) -> str:
        if path.startswith(("./", "../")):
            return _walked(path, folder, moves)
        return re.sub(rf"^(/?)({_first(moves)})(?=/)", lambda n: n.group(1) + moves[n.group(2)], path)

    def outside_spans(prose: str) -> str:
        out, at = [], 0
        for m in _SPAN.finditer(prose):
            out += [links(prose[at:m.start()]), m.group(0)]
            at = m.end()
        return "".join([*out, links(prose[at:])])
    out, at = [], 0
    for m in kitlib.CODE_BLOCK_RE.finditer(text):
        out.append(outside_spans(text[at:m.start()]))
        out.append(in_query(m.group(0), moves) if m.group("lang").lower() in _QUERIES else m.group(0))
        at = m.end()
    return "".join([*out, outside_spans(text[at:])])


def in_config(text: str, moves: dict[str, str], layout: dict[str, str]) -> str:
    """The kit config: its confidentiality rules, and the `layout:` block set to `layout`. Comments and
    everything else stay. `plan` proves the result by reading it back."""
    text = _in_rules(text, moves)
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
        if m := re.match(r"(\s+)([a-z_]+)(\s*:\s*)(\"[^\"]*\"|'[^']*'|[^\s#\"'].*?)(?=\s+#|\s*$)", lines[i]):
            indent = m.group(1)
            if m.group(2) in left:
                lines[i] = m.group(1) + m.group(2) + m.group(3) + _scalar(left.pop(m.group(2))) + lines[i][m.end():]
    return "".join([*lines[:end], *(f"{indent}{role}: {_scalar(name)}{eol}" for role, name in left.items()), *lines[end:]])


def _scalar(name: str) -> str:
    """A path as a YAML value: as it is when that is plainly a string, else quoted."""
    return name if re.fullmatch(r"[\w-]*[A-Za-z][\w./-]*", name) else json.dumps(name, ensure_ascii=False)


# ---------------------------------------------------------------- rules that hide something

class _Unclear(Exception):
    """A pattern git may read in another way than this module does."""


_SET = re.compile(r"\[[!^]?\]?(?:\[:\w+:\]|[^\]])*\]")


def _like(segment: str, name: str, fold: bool = True) -> bool:
    """Does this part of a pattern hold for a folder called `name`? Raises _Unclear when it might, and git knows better:
    escapes, classes and negated sets are not worked out here."""
    if "\\" in segment or "[" in re.sub(r"\[[\w-]+\]", "", segment):
        segment = _SET.sub("?", re.sub(r"\\(.)", r"\1", segment)).replace("[", "?")
        if fnmatch.fnmatchcase(name.casefold(), segment.casefold()):
            raise _Unclear
        return False
    return fnmatch.fnmatchcase(name.casefold(), segment.casefold()) if fold else fnmatch.fnmatchcase(name, segment)


def _not_followed(rules: set[tuple[str, ...]], moves: dict[str, str], at) -> tuple[str, ...] | None:
    """A rule (its path segments) that holds for a folder's old name and has no counterpart for the new one.

    Judged on the rule, not on today's files: a pattern that no file matches yet is a promise as well.
    `at(rule)`: the positions in it that can be a folder at the vault's root."""
    folded = {tuple(s.casefold() for s in rule) for rule in rules}
    for rule in sorted(rules):
        for i in at(rule):
            for old, new in moves.items():
                if _like(rule[i], old) and not _like(rule[i], new) and tuple(s.casefold() for s in (*rule[:i], new, *rule[i + 1:])) not in folded:
                    return rule
    return None


def _at_the_root(rule: tuple[str, ...]) -> list[int]:
    return [i for i in range(len(rule)) if all(s == "**" for s in rule[:i])]


def _pattern(line: str, attributes: bool) -> tuple[int, int] | None:
    """Where the pattern is in a line of `.gitignore` or `.gitattributes`, without its `!`."""
    m = re.match(r'[ \t]*("(?:[^"\\]|\\.)*"|(?!\[attr\])[^\s"#]\S*)' if attributes else r"!?([^#\s](?:.*\S)?)", line)
    if m is None:
        return None
    a, b = m.span(1)
    return (a + 1, b - 1) if attributes and line[a] == '"' else (a, b)


def _leads(pattern: list[str], down: tuple[str, ...]) -> bool:
    if not pattern:
        return not down
    if pattern[0] == "**":
        return any(_leads(pattern[1:], down[k:]) for k in range(len(down) + 1))
    return bool(down) and _like(pattern[0], down[0]) and _leads(pattern[1:], down[1:])


def _places(pattern: str, down: tuple[str, ...]) -> tuple[list[str], list[int]]:
    """(the parts of a pattern, those that can be a folder at the vault's root), the vault being `down` from the rule's file."""
    parts = pattern.strip("/").split("/")
    return parts, [i for i in range(len(parts)) if _leads(parts[:i], down)] if "/" in pattern.rstrip("/") else [0]


def _says(line: str, name: str, attributes: bool, down: tuple[str, ...] = (), fold: bool = True) -> list[tuple[bool, str, str]]:
    """What a line says about a folder `name` at the vault's root: (negated, its attributes, what it covers in there), for
    each part of it that can be that folder. Two names git treats alike get the same answer."""
    if (span := _pattern(line, attributes)) is None:
        return []
    pattern = line[span[0]:span[1]]
    parts, places = _places(pattern, down)
    negated, says = line.startswith("!") and not attributes, " ".join(line[span[1]:].strip('"').split()) if attributes else ""
    return [(negated, says, "/".join(parts[i + 1:]) + ("/" if pattern.endswith("/") and i + 1 < len(parts) else ""))
            for i in places if _like(parts[i], name, fold)]


def _treated_differently(lines: list[str], moves: dict[str, str], attributes: bool, down: tuple[str, ...] = (), fold: bool = True) -> str | None:
    """The first line of these that holds for one name of a folder and not in the same way for the other. `fold`: as git reads
    them where upper and lower case are the same."""
    for old, new in moves.items():
        one, other = ([(said, ln) for ln in lines for said in _says(ln, name, attributes, down, fold)] for name in (old, new))
        if attributes or any(said[0] for said, _ in one + other):       # then the last one that matches counts
            a, b = ([said for said in reversed(dict.fromkeys(s for s, _ in reversed(x)))] for x in (one, other))
        else:
            a, b = {said for said, _ in one}, {said for said, _ in other}
        if a != b:
            alone = [ln for said, ln in one if said not in b] + [ln for said, ln in other if said not in a]
            return (alone or [ln for _, ln in one])[0].strip()
    return None


def in_git_rules(text: str, moves: dict[str, str], attributes: bool = False) -> str:
    """The vault's own `.gitignore` or `.gitattributes`: a line that names an old folder gets the same one for the new
    name after it, unless there is one. No line goes."""
    lines = text.splitlines(keepends=True)
    known = {new: {said for ln in lines for said in _says(ln, new, attributes, fold=False)} for new in moves.values()}
    out: list[str] = []
    for line in lines:
        out.append(line)
        if (span := _pattern(line, attributes)) is None:
            continue
        head, pattern, tail = line[:span[0]], line[span[0]:span[1]], line[span[1]:]
        parts, places = _places(pattern, ())
        for i in places:
            if parts[i] not in moves:
                continue
            new, rest = moves[parts[i]], "/".join(parts[i + 1:])
            eol = "\r\n" if line.endswith("\r\n") else "\n"
            root = "/" if i or pattern.startswith("/") or not rest else ""
            twin = head + root + new + ("/" + rest if rest else "") + ("/" if pattern.endswith("/") else "") + tail.rstrip("\r\n") + eol
            if not known[new].issuperset(said := _says(twin, new, attributes, fold=False)):
                known[new].update(said)
                if not out[-1].endswith("\n"):
                    out[-1] += eol
                out.append(twin)
    return "".join(out)


def _git_folders(root: Path) -> tuple[Path | None, Path | None]:
    """(the top of the git checkout the vault is in, the folder with git's own `info/`), or None for either."""
    for top in (root, *root.parents):
        git = top / ".git"
        if git.is_dir():
            return top, git
        if git.is_file():                              # a worktree: its `.git` names the real folder, which names the shared one
            with contextlib.suppress(OSError, UnicodeDecodeError):
                own = top / git.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
                common = own / "commondir"
                return top, own / common.read_text(encoding="utf-8").strip() if common.is_file() else own
            return top, None
    return None, None


def _git_rules(root: Path, moves: Names) -> list[Change]:
    """The changes to the vault's own two files. Raises Refused for a rule, there or further up, that would lose a folder."""
    changes = []
    top, git = _git_folders(root)
    places = [(root, name) for name in (".gitignore", ".gitattributes")]
    if top is not None:
        above = [p for p in root.parents if p == top or top in p.parents]
        places += [(p, name) for p in above for name in (".gitignore", ".gitattributes")]
    files = [(folder / name, folder, name == ".gitattributes") for folder, name in places]
    if top is not None and git is None:
        raise Refused(f"{top / '.git'} cannot be read, so the kit cannot tell which rules git has for these folders")
    if git is not None and top is not None:
        files += [(git / "info" / "exclude", top, False), (git / "info" / "attributes", top, True)]
    for path, folder, attributes in files:
        own = folder == root and path.parent == root
        if not path.is_file():
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refused(f"{path.name} cannot be read, so the kit cannot tell whether it keeps one of these folders out of git") from exc
        mark, text = ("\ufeff", text[1:]) if text.startswith("\ufeff") else ("", text)       # git skips it too
        where = path.name if own else path.as_posix()
        try:
            if own:
                before = kitupgrade.read_state(root, path.name)
                text = in_git_rules(text, moves, attributes)
                changes.append(Change(path.name, before, State((mark + text).encode("utf-8"), before.mode)))
            down = root.relative_to(folder).parts
            rule = _treated_differently(text.splitlines(), moves, attributes, down)
            if not rule and not moves.anycase:
                rule = _treated_differently(text.splitlines(), moves, attributes, down, fold=False)
        except _Unclear:
            raise Refused(f"{where} has a rule with a backslash or a set in brackets that may hold for one of these folders, and the kit "
                          "cannot tell. Nothing was written; name the folder plainly there, then run this again") from None
        if rule:
            raise Refused(f"the rule {rule} in {where} holds for one name of a folder and not in the same way for the other, so git would "
                          "treat what is in it differently. Nothing was written; give both names the same rules there, then run this again")
    return changes


# ---------------------------------------------------------------- the plan

def _rewritten(rel: str, text: str, moves: dict[str, str]) -> str:
    suffix = os.path.splitext(rel)[1].lower()
    if rel.startswith(".obsidian/"):
        return in_strings(text, moves) if rel.removeprefix(".obsidian/") in OBSIDIAN else text
    if suffix == ".md":
        return in_note(text, rel, moves)
    return in_canvas(text, moves) if suffix == ".canvas" else in_strings(text, moves) if suffix == ".base" else text


def taken_back(moves: list[tuple[str, str]], change: Change, now: bytes) -> bytes | None:
    """A file this rewrote and someone edited since, with the old paths again and the edits kept; None if that is not
    certain. A line nobody touched becomes what it was; in the others the paths are turned back like any."""
    if change.rel in (kitlib.CONFIG_REL, kitlib.LOCK_REL) or change.before.data is None or change.after.data is None:
        return None
    try:
        was, wrote, text = (d.decode("utf-8").splitlines(keepends=True) for d in (change.before.data, change.after.data, now))
    except UnicodeDecodeError:
        return None
    if len(was) != len(wrote):
        return None
    names = Names((new, old) for old, new in moves)
    out = _rewritten(change.rel, "".join(text), names).splitlines(keepends=True)
    if len(out) != len(text):
        return None
    head = _alike(wrote, text)
    tail = _alike(wrote[head:][::-1], text[head:][::-1])
    out[:head] = was[:head]
    out[len(out) - tail:] = was[len(was) - tail:]
    old, new = wrote[head:len(wrote) - tail], text[head:len(text) - tail]
    # In a long text the lines that repeat are left out, or this takes minutes; they are turned back like an edited one.
    for a, b, size in difflib.SequenceMatcher(None, old, new, autojunk=len(new) > 2000).get_matching_blocks():
        out[head + b:head + b + size] = was[head + a:head + a + size]
    return "".join(out).encode("utf-8")


def _alike(a: list[str], b: list[str]) -> int:
    return next((n for n, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))


def before_undo(root: Path, rec: kitupgrade.Record, back: list[tuple[str, str]]) -> list[Change]:
    """What `plan` checks, for renaming `back` (now, then). Returns the changes to git's rules. Raises Refused."""
    root = Path(root).resolve()
    moves = Names(back, root)
    if not moves:
        return []
    for _ in _files(root, moves, rec.show):
        pass                                              # refuses a link that would lead nowhere
    _proposals(root, moves)
    config = next(c for c in rec.changes if c.rel == kitlib.CONFIG_REL)
    then, wrote = (kitlib.parse_confidentiality(kitlib.yaml.safe_load((s.data or b"").decode("utf-8-sig")), kitlib.CONFIG_REL)
                   for s in (config.before, config.after))
    try:
        now = kitlib.confidentiality_policy(root)
    except kitlib.PolicyConfigError:                      # edited since, and broken: what the kit wrote is the last that is known
        now = wrote
    _trash(root, now, then, moves)
    return _git_rules(root, moves)


def rules_back(root: Path, back: list[tuple[str, str]]) -> list[Change]:
    """For a repair: git's rules with the names the folders go back to."""
    return _git_rules(Path(root).resolve(), Names(back, root))


def _proposals(root: Path, moves: Names) -> None:
    """A write a bridge proposed names its folder, and applied after the rename would make the old one again."""
    waiting = 0
    for p in (root / ".kit/proposals").glob("*.json"):
        if p.name.endswith((".applied.json", ".rejected.json")):
            continue
        try:
            args = json.loads(p.read_text(encoding="utf-8"))["args"]
            targets = [str(args.get(key) or "") for key in ("file", "name")]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue                                      # not one that could be applied
        folded = {name.casefold() for name in moves}
        waiting += any(os.path.normpath(t.strip()).replace("\\", "/").partition("/")[0].casefold() in folded for t in targets if "/" in t)
    if waiting:
        raise Refused(f"{waiting} proposal(s) of a bridge wait to be written into a folder that would be renamed; apply or reject them "
                      "first (`kit.py proposals list`)")


def _files(root: Path, moves: Names, show: bool = False):
    """Every file the renames may concern, vault-relative. Not git's, not the kit's machine state.
    Raises Refused for a link in the vault that goes through a folder's old name, and would lead nowhere."""
    for folder, names, files in os.walk(root):
        rel = Path(folder).relative_to(root)
        top = rel == Path(".")
        tools_own = any(part.startswith("_") for part in rel.parts)      # looked at for links only
        names[:] = sorted(n for n in names if n not in (".git", "node_modules", ".trash", ".venv", "__pycache__") and not (top and n == ".kit"))
        for n in [*names, *sorted(files)]:
            p = Path(folder) / n
            name = n if top else (rel / n).as_posix()
            if p.is_symlink():
                to = os.path.normpath(Path(folder) / os.readlink(p))
                for target in (Path(to), Path(os.path.realpath(to))):
                    if root in target.parents and target.relative_to(root).parts[0] in moves:
                        named = kitupgrade.shown(root, name, list(moves.items()), show) or "a file in a confidential place"
                        raise Refused(f"{named} is a link into {target.relative_to(root).parts[0]}, and would lead nowhere after the rename; "
                                      "replace it with what it points to, or remove it and make it again afterwards")
            elif n == ".git" and not top and rel.parts[0] in moves and p.is_file():
                raise Refused(f"there is a git submodule or worktree in {rel.parts[0]}, which would lose its place; move it with git first")
            elif not tools_own and n in files and p.is_file() and p.suffix.lower() not in _NOT_TEXT:
                yield name


def plan(root: Path, to: str, show_confidential: bool = False) -> tuple[Plan | None, list[str], list[tuple[str, int, str]]]:
    """(plan or None, notes, what is left) for `layout --to`. Reads only. Raises Refused.

    What is left: (file as it is called afterwards, line, text) of each old name that is not rewritten; the
    file is "" and the text empty for a confidential one, unless asked for.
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
    old_name = re.compile(rf"(?<![\w-])(?:{names})/|([\"'])(?:{names})\1" if _words(moves) else rf"(?<![\w-])(?:{names})(?![\w-])", re.IGNORECASE)
    _proposals(root, moves)
    config = _config(root, moves)
    step.changes += [config, *_git_rules(root, moves)]
    ours = {c.rel: c.after.data for c in step.changes}
    was = kitlib.vault_layout(root)
    lock = kitupgrade.read_state(root, kitlib.LOCK_REL)
    become, files = kitupgrade.renamed_own_files(lambda rel: kitupgrade.read_state(root, rel), kitupgrade._lock_data(lock).get("files"),
                                                 was, {role: moves.then(was[role]) for role in kitlib.ROLES})

    def name(rel: str) -> str:
        return "a confidential file (--show-confidential names it)" if kitupgrade.shown(root, rel, list(moves.items()), show_confidential) is None else moves.then(rel)
    for rel in _files(root, moves, show_confidential):
        if rel == kitlib.LOCK_REL:
            continue
        suffix, path = os.path.splitext(rel)[1].lower(), root / rel
        known = suffix in _REWRITTEN or suffix in _TEXT
        try:
            if suffix not in _REWRITTEN and path.stat().st_size > _BIG:
                notes += [f"not looked at: {name(rel)} is larger than 2 MB"] if known else []
                continue
            data = ours.get(rel) or path.read_bytes()
            text = data.decode("utf-8") if b"\0" not in data else None
        except UnicodeDecodeError:
            text = None
        except OSError as exc:
            notes.append(f"not looked at: {name(rel)} cannot be read ({exc.__class__.__name__})")
            continue
        if text is None:
            notes += [f"not looked at: {name(rel)} is not UTF-8"] if known else []
            continue
        private = any(kitlib.is_private_dir(p) and p != ".obsidian" for p in rel.split("/")[:-1])
        new = become[rel].decode("utf-8") if rel in become else text if private or rel in ours else _rewritten(rel, text, moves)
        if new != text:
            before = kitupgrade.read_state(root, rel)
            if before.data != data:
                raise Refused(f"{name(rel)} changed while this ran; nothing was written. Run it again")
            step.changes.append(Change(moves.then(rel), before, State(new.encode("utf-8"), before.mode)))
        if rel.partition("/")[0] in moves and suffix == ".md" and _SCHEDULED.search(text.replace("\r\n", "\n").partition("\n---\n")[0]):
            notes.append(f"{name(rel)}: a scheduled VaultOre workflow; approve it again after the rename, or it does not run")
        if rel in GIT_FILES:                              # both names are meant to be there
            continue
        if "/plugins/" not in rel or rel.endswith("/data.json"):
            lines = [(n, line.strip()) for n, line in enumerate(new.splitlines(), 1) if old_name.search(line)]
            if rel == kitlib.CONFIG_REL and lines:           # its `layout:` block names the folders as they are now
                lines = [(n, ln) for n, ln in lines if ln.startswith("#") or old_name.search(ln.partition(" #")[2])]
            if lines and not show_confidential and kitlib.is_confidential(root, rel):
                left += [("", 0, "")] * len(lines)
            else:
                left += [(moves.then(rel), n, line) for n, line in lines]
    done = [c for c in step.changes if c.before.data != c.after.data]
    listed = ", ".join(f"{a} → {b}" for a, b in moves.items())
    step.lines += [(f"renamed {len(moves)} folder(s): {listed}", f"would rename {len(moves)} folder(s): {listed}"),
                   (f"rewrote the paths in {len(done)} file(s)", f"would rewrite the paths in {len(done)} file(s)")]
    number = max(kitlib.LAYOUT_SCHEMA, kitlib.vault_schema(root).number or 0)
    return Plan([step], number, lock, files or None, list(moves.items())), notes, left


def _config(root: Path, moves: Names) -> Change:
    before = kitupgrade.read_state(root, kitlib.CONFIG_REL)
    text = (before.data or b"").decode("utf-8")
    mark, text = ("\ufeff", text[1:]) if text.startswith("\ufeff") else ("", text)
    policy, old = kitlib.confidentiality_policy(root), kitlib.vault_layout(root)
    layout = {role: moves[old[role]] for role in kitlib.ROLES if old[role] in moves}
    wanted = {role: moves.then(path) for role, path in policy.layout} | layout
    new = in_config(text, moves, {r: wanted[r] for r in wanted if r in layout or dict(policy.layout).get(r) != wanted[r]})
    try:
        got = kitlib.parse_confidentiality(kitlib.yaml.safe_load(new), kitlib.CONFIG_REL)
    except (kitlib.PolicyConfigError, kitlib.yaml.YAMLError) as exc:
        raise Refused(_ODD) from exc
    if dict(got.layout) != wanted:
        raise Refused(_ODD)
    _same_rules(root, policy, got, moves)
    return Change(kitlib.CONFIG_REL, before, State((mark + new).encode("utf-8"), before.mode))


def _same_rules(root: Path, was: kitlib.ConfidentialityPolicy, got: kitlib.ConfidentialityPolicy, moves: Names) -> None:
    """Refused unless every confidentiality rule holds for the new names what it held for the old ones."""
    names = Names((old.casefold(), new.casefold()) for old, new in moves.items())
    rule = None
    for before, after in ((was.folders, got.folders), (was.paths, got.paths), (was.open_folders, got.open_folders)):
        wanted = {names.then(r) for r in before}         # one for the old name may stay beside it
        rule = rule or min((wanted - set(after)) | (set(after) - wanted - set(before)), default=None)
        rule = rule or "/".join(_not_followed({tuple(r.split("/")) for r in after}, names, _at_the_root) or ())
    if rule:
        raise Refused(f"the rule {rule} in {kitlib.CONFIG_REL} names a folder in a way the kit cannot follow: what it covers would be "
                      "confidential before and not after, or the other way round. Nothing was written; add the same rule with the new name, then run this again")
    back = Names((new, old) for old, new in names.items())
    for r in was.open_folders:
        if r.partition("/")[0] in back and was.outside_open(back.then(r) + "/x.md"):
            raise Refused(f"{kitlib.CONFIG_REL} has {r} as an open folder already, so what is renamed to it would be opened. "
                          "Nothing was written; remove that entry first")
    _trash(root, was, got, moves)


def _trash(root: Path, was: kitlib.ConfidentialityPolicy, got: kitlib.ConfidentialityPolicy, moves: Names) -> None:
    """Deleted notes are judged by the folder they came from, whose name their place in the trash keeps."""
    for name in moves:
        for folder, _dirs, files in os.walk(root / ".trash" / name):
            for n in files:
                rel = (Path(folder) / n).relative_to(root).as_posix()
                if was.covers(rel) and not got.covers(rel):
                    raise Refused(f".trash/{name} holds deleted notes that are confidential by the folder they came from. Nothing was written; "
                                  f"empty the trash, or rename it to .trash/{moves[name]}, then run this again")
