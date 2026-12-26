"""kitlayout — rename a vault's folders between the numbered and the plain names (#113).

`plan` works out which folders to rename and what has to be rewritten because of it, and touches nothing;
kitupgrade makes the change as one transaction. Rewritten is what has a syntax that says "this is a path
in the vault": links, embeds, search and view filters, canvases, Obsidian's own settings, the kit config.
Everything else that names an old folder (prose, other tools' files, scripts) is listed with file and line
and left alone: the kit cannot know what it means there.

A rule that hides something (the config's confidentiality rules, `.gitignore`, `.gitattributes`) is not left
to the user to notice: one that names an old folder in a way the kit cannot follow stops the whole thing,
also when no file matches it yet.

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
from kitupgrade import Change, Names, Plan, Refused, State, Step

TARGETS = ("plain", "numbered")
OBSIDIAN = ("app.json", "bookmarks.json", "daily-notes.json", "templates.json")
# A closed fence, also in a callout or a list. What `validate` calls a link in code or not is close to this, not the same.
_FENCE = re.compile(r"^[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?P<mark>`{3,}(?=[^`\n]*\n)|~{3,})[ \t]*(?P<lang>[\w-]*)[^\n]*\n.*?"
                    r"^[ \t>]*(?P=mark)[`~]*[ \t\r]*$", re.DOTALL | re.MULTILINE)
_SPAN = re.compile(r"(`+)(?!`)[^\n]+?(?<!`)\1(?!`)")
_QUERIES = {"query", "dataview", "tasks", "base", "bases"}      # fenced blocks Obsidian runs, whose paths are live
# What stands before a path in a search, a query, a view or Obsidian's settings.
_BEFORE_QUOTED = (r"\bpath:\s*|\b(?:path|folder)[ \t]+(?:does not include|includes?)[ \t]+|\binFolder\(\s*"
                  r"|\bfile\.(?:folder|path)(?:\s*(?:[=!]=?|,)\s*|\.(?:startsWith|contains)\(\s*)"
                  r"|\"(?:path|file|folder|template|newFileFolderPath|attachmentFolderPath)\"\s*:\s*")
_FROM = re.compile(r"\bFROM\b.*?(?=\b(?:WHERE|SORT|GROUP|FLATTEN|LIMIT)\b|\Z)", re.DOTALL | re.IGNORECASE)    # Dataview's folders
_IGNORED = re.compile(r"\"userIgnoreFilters\"\s*:\s*\[[^\]]*\]")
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
            moves[old] = new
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
    return _FROM.sub(lambda f: _quoted(f.group(0), moves), _where_a_path_is_meant(text, moves))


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
    entry = re.compile(rf"((?:^\s*(?:-\s+)?|[\[,]\s*)[\"']?(?:\./)*)({_first(names)})(?=[/\\]|[\"']?\s*(?:[\],#]|$))")
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if re.match(r"[^\s#]", line):
            inside = re.match(r"confidentiality\s*:", line) is not None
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
    for m in _FENCE.finditer(text):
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

def _like(segment: str, name: str) -> bool:
    return fnmatch.fnmatchcase(name.casefold(), segment.casefold())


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


def in_git_rules(text: str, moves: dict[str, str], attributes: bool = False) -> str:
    """The vault's own `.gitignore` or `.gitattributes`. A pattern for one place is changed; one that holds at any
    depth stays, for the folders further down, and gets a line for the new name after it."""
    lines = text.splitlines(keepends=True)
    known, out = {ln.strip() for ln in lines}, []
    for line in lines:
        out.append(line)
        if (span := _pattern(line, attributes)) is None:
            continue
        head, pattern, tail = line[:span[0]], line[span[0]:span[1]], line[span[1]:]
        if m := re.match(rf"(/?)({_first(moves)})(?=/|$)", pattern):
            rest = pattern[m.end():]
            if m.group(1) or rest.strip("/"):
                out[-1] = head + m.group(1) + moves[m.group(2)] + rest + tail
            elif not known & {head + slash + moves[m.group(2)] + rest + tail.rstrip() for slash in ("", "/")}:
                eol = "\r\n" if line.endswith("\r\n") else "\n"
                out[-1] = line if line.endswith("\n") else line + eol
                out.append(head + "/" + moves[m.group(2)] + rest + (tail if tail.endswith("\n") else tail + eol))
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
        if own:
            before = kitupgrade.read_state(root, path.name)
            text = in_git_rules(text, moves, attributes)
            changes.append(Change(path.name, before, State(text.encode("utf-8"), before.mode)))
        down = root.relative_to(folder).parts
        rules = {tuple(line[span[0]:span[1]].strip("/").split("/")) for line in text.splitlines() if (span := _pattern(line, attributes))}

        def at(rule: tuple[str, ...], down: tuple[str, ...] = down) -> list[int]:
            if len(rule) == 1 or "**" in rule[:-1]:
                return _at_the_root(rule) if not down else list(range(len(rule)))
            return [len(down)] if len(rule) > len(down) and all(_like(s, d) for s, d in zip(rule, down, strict=False)) else []
        if lost := _not_followed(rules, moves, at):
            where = path.name if own else path.as_posix()
            raise Refused(f"the rule {'/'.join(lost)} in {where} holds for a folder's old name and not for its new one, so git would "
                          "treat what is in it differently. Nothing was written; add the same rule for the new name, then run this again")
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
    out = list(text)
    for a, b, size in difflib.SequenceMatcher(None, wrote, text, autojunk=False).get_matching_blocks():
        out[b:b + size] = was[a:a + size]
    names = Names((new, old) for old, new in moves)
    if change.rel in (".gitignore", ".gitattributes"):
        return "".join(out).encode("utf-8")
    return _rewritten(change.rel, "".join(out), names).encode("utf-8")


def _files(root: Path, moves: Names):
    """Every file the renames may concern, vault-relative. Not git's, not the kit's machine state.
    Raises Refused for a link in the vault that goes through a folder's old name, and would lead nowhere."""
    for folder, names, files in os.walk(root):
        rel = Path(folder).relative_to(root)
        top = rel == Path(".")
        names[:] = sorted(n for n in names if not n.startswith("_") and n not in (".git", "node_modules", ".trash", ".venv", "__pycache__") and not (top and n == ".kit"))
        for n in [*names, *sorted(files)]:
            p = Path(folder) / n
            name = n if top else (rel / n).as_posix()
            if p.is_symlink():
                to = os.path.normpath(Path(folder) / os.readlink(p))
                for target in (Path(to), Path(os.path.realpath(to))):
                    if root in target.parents and target.relative_to(root).parts[0] in moves:
                        raise Refused(f"{name} is a link into {target.relative_to(root).parts[0]}, and would lead nowhere after the rename; "
                                      "replace it with what it points to, or remove it and make it again afterwards")
            elif n in files and p.is_file() and p.suffix.lower() not in _NOT_TEXT:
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
    config = _config(root, moves)
    step.changes += [config, *_git_rules(root, moves)]
    ours = {c.rel: c.after.data for c in step.changes}

    def name(rel: str) -> str:
        return moves.then(rel) if show_confidential or kitlib.confidential_floor(root, rel) is False else "a confidential file"
    for rel in _files(root, moves):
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
        new = text if private or rel in ours else _rewritten(rel, text, moves)
        if new != text:
            before = kitupgrade.read_state(root, rel)
            if before.data != data:
                raise Refused(f"{name(rel)} changed while this ran; nothing was written. Run it again")
            step.changes.append(Change(moves.then(rel), before, State(new.encode("utf-8"), before.mode)))
        if rel.partition("/")[0] in moves and suffix == ".md" and _SCHEDULED.search(text.replace("\r\n", "\n").partition("\n---\n")[0]):
            notes.append(f"{name(rel)}: a scheduled VaultOre workflow; approve it again after the rename, or it does not run")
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
    lock = kitupgrade.read_state(root, kitlib.LOCK_REL)
    number = max(kitlib.LAYOUT_SCHEMA, kitlib.vault_schema(root).number or 0)
    return Plan([step], number, lock, moves=list(moves.items())), notes, left


def _config(root: Path, moves: Names) -> Change:
    before = kitupgrade.read_state(root, kitlib.CONFIG_REL)
    text = (before.data or b"").decode("utf-8")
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
    return Change(kitlib.CONFIG_REL, before, State(new.encode("utf-8"), before.mode))


def _same_rules(root: Path, was: kitlib.ConfidentialityPolicy, got: kitlib.ConfidentialityPolicy, moves: Names) -> None:
    """Refused unless every confidentiality rule holds for the new names what it held for the old ones."""
    names = Names((old.casefold(), new.casefold()) for old, new in moves.items())
    rule = None
    for before, after in ((was.folders, got.folders), (was.paths, got.paths), (was.open_folders, got.open_folders)):
        rule = rule or next(iter({names.then(r) for r in before} ^ set(after)), None)
        rule = rule or "/".join(_not_followed({tuple(r.split("/")) for r in after}, names, _at_the_root) or ())
    if rule:
        raise Refused(f"the rule {rule} in {kitlib.CONFIG_REL} names a folder in a way the kit cannot follow: what it covers would be "
                      "confidential before and not after, or the other way round. Nothing was written; add the same rule with the new name, then run this again")
    if opened := set(was.open_folders) & set(names.values()):
        raise Refused(f"{kitlib.CONFIG_REL} has {min(opened)} as an open folder already, so what is renamed to it would be opened. "
                      "Nothing was written; remove that entry first")
    for name in moves:
        trash = root / ".trash" / name
        for folder, _dirs, files in os.walk(trash):
            for n in files:
                rel = (Path(folder) / n).relative_to(root).as_posix()
                if was.covers(rel) and not got.covers(rel):
                    raise Refused(f".trash/{name} holds deleted notes that are confidential by the folder they came from. Nothing was written; "
                                  f"empty the trash, or rename it to .trash/{moves[name]}, then run this again")
