"""kitlib — shared logic for the OKF Vault Kit.

Pure Python (3.11+) plus PyYAML. Used by `kit.py` (CLI) and by `tests/`.

Responsibilities:
  * frontmatter parsing for Obsidian/OKF markdown notes
  * OKF v0.2 conformance checks (spec: GoogleCloudPlatform/knowledge-catalog, okf/SPEC.md)
  * link and Bases-embed resolution inside a vault
  * deterministic `index.md` generation (OKF §8, progressive disclosure)
"""
from __future__ import annotations

import datetime
import difflib
import hashlib
import importlib.metadata
import json
import os
import posixpath
import re
import stat
import sys
import unicodedata
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

OKF_VERSION = "0.2"


def _kit_version() -> str:
    """The VERSION file is the source of truth in a checkout; a wheel carries only its metadata.

    A flat layout has no package directory to install VERSION into, so from a wheel this returns
    the PEP 440-normalised form of the same number rather than the string in the file.
    """
    version_file = Path(__file__).resolve().parent / "VERSION"
    if version_file.is_file():
        return version_file.read_text(encoding="utf-8").strip()
    try:
        return importlib.metadata.version("okf-vault-kit")
    except importlib.metadata.PackageNotFoundError:
        return "0+unknown"


KIT_VERSION = _kit_version()
RESERVED_FILENAMES = {"index.md", "log.md"}
RAW_ROOT_FILENAMES = {"Inbox.md"}   # raw capture at the bundle root: reserved by basename there, and only there
IGNORED_DIRS = {".obsidian", ".git", ".qmd", ".kit", "node_modules", ".trash"}
PLACEHOLDER_RE = re.compile(r"\{\{[^}]*\}\}")   # core Templates: {{title}}, {{date:YYYY-MM}}, ...

ISO_DATETIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
)
ACTOR = re.compile(r"^(human:\S+|process:\S+|[^/\s]+/[^\s]+)$")
LIFECYCLE = {"draft", "stable", "deprecated"}
SUGGESTED_STATES = {"open", "active", "waiting", "on-hold", "done", "decided", "superseded"}  # suggestion only; not validated
LOG_HEADING = re.compile(r"^## \d{4}-\d{2}-\d{2}\s*$")

FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
EMPTY_FM_RE = re.compile(r"\A---[ \t]*\r?\n---[ \t]*\r?\n?")   # FM_RE needs a line between the fences
FM_KEY_RE = re.compile(r"^([A-Za-z_][\w.-]*)\s*:")
CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
# A closed fence as Markdown means it, also in a callout or a list: it ends with a line of as many marks or more, so one
# of four can show one of three.
CODE_BLOCK_RE = re.compile(r"^[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?P<mark>`{3,}(?=[^`\n]*\n)|~{3,})[ \t]*(?P<lang>[\w-]*)[^\n]*\n.*?"
                           r"^[ \t>]*(?P=mark)[`~]*[ \t\r]*$", re.DOTALL | re.MULTILINE)
CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
# Comments are not rendered, so nothing inside one is a link or a citation: HTML, and Obsidian's own.
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
OBSIDIAN_COMMENT_RE = re.compile(r"%%.*?%%", re.DOTALL)
# A destination is either bare (no spaces, no parenthesis) or CommonMark's `<...>` form, which may
# hold spaces. Group 1 is the destination as written; `link_target` takes the brackets off.
MD_LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\((<[^<>\n]*>|[^)\s]+)(?:\s+\"[^\"]*\")?\)")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((<[^<>\n]*>|[^)\s]+)\)")
# RFC 3986 §3.1: scheme = ALPHA *( ALPHA / DIGIT / "+" / "-" / "." ), compared case-insensitively.
# Two characters at least, on purpose: no registered scheme is one letter, and `C:/notes/x.md` is a
# Windows drive path, a local link that must still be checked.
URI_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]+:", re.IGNORECASE)
WIKILINK_RE = re.compile(r"(?<!\!)\[\[([^\]\|#]+)(?:#[^\]\|]*)?(?:\|[^\]]*)?\]\]")
BASE_EMBED_RE = re.compile(r"!\[\[([^\]#|]+\.base)(?:#([^\]|]+))?(?:\|[^\]]*)?\]\]")
FOOTNOTE_DEF_RE = re.compile(r"^\[\^[^\]]+\]:", re.MULTILINE)
DAY_NOTE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")   # a day note is named for its date, nothing else


def link_target(destination: str) -> str:
    """A Markdown link destination without CommonMark's angle brackets: `<a b.md>` is `a b.md`."""
    d = destination.strip()
    return d[1:-1].strip() if len(d) >= 2 and d[0] == "<" and d[-1] == ">" else d


def is_external_link(target: str) -> bool:
    """True when a link target names a URI scheme (any, in any case), so it points outside the vault.

    The one definition every link reader shares (#114): a list of known schemes reported `tel:`,
    `zotero://`, `sftp://` and `HTTPS://` as broken local links, and it had a copy in four modules.
    """
    return bool(URI_SCHEME_RE.match(link_target(target)))


def local_link(destination: str) -> str | None:
    """The vault path a Markdown link destination names, still percent-encoded and with its anchor.

    None for what is not a file in the vault: a URI with any scheme, and a bare `#anchor` within
    the same note.
    """
    target = link_target(destination)
    if not target or target.startswith("#") or is_external_link(target):
        return None
    return target


# ---------------------------------------------------------------- stdio

def use_utf8_io(stdout: bool = True) -> None:
    """Force UTF-8 on stdin and stderr and, unless told otherwise, stdout.

    A Windows console defaults to a legacy code page, so the first em dash or arrow this
    CLI prints raises UnicodeEncodeError and kills the command half-way through its output,
    and a piped stdin (not a console, so PEP 528 does not cover it) decodes UTF-8 text with
    the ANSI code page, turning umlauts into mojibake before anything can validate them.
    Vault content is UTF-8 by contract; the terminal must not decide otherwise.

    `stdout=False` is for the MCP bridge in stdio mode, where stdout carries JSON-RPC frames
    owned by the SDK rather than text we are allowed to re-encode.
    """
    streams = (sys.stdin, sys.stdout, sys.stderr) if stdout else (sys.stdin, sys.stderr)
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- frontmatter

@dataclass
class Note:
    path: Path
    rel: str
    frontmatter: dict[str, Any] | None  # None = no frontmatter block
    body: str
    fm_error: str | None = None


# What PyYAML's safe constructors raise, instead of a YAMLError, for a value that parses as YAML
# but cannot be built: ValueError (a date that does not exist, `!!int 0x`, `!!float x`), KeyError
# (`!!bool x`), IndexError (`!!int ''`), AttributeError (`!!timestamp x`). Probed across every
# safe tag; nothing else came out.
YAML_CONSTRUCTOR_ERRORS = (ValueError, KeyError, IndexError, AttributeError)


def _constructor_error(exc: Exception) -> str:
    """The finding for a frontmatter value PyYAML could not build; the raw message alone says little."""
    hint = ("a date or time that does not exist? YAML reads an unquoted YYYY-MM-DD as a date; fix it, or quote it"
            if isinstance(exc, ValueError) else
            "a value its explicit YAML tag (`!!bool`, `!!int`, `!!timestamp` …) cannot hold? fix the value, or drop the tag")
    return f"frontmatter cannot be read: {exc.__class__.__name__}: {exc} — {hint}"


def split_frontmatter(text: str) -> tuple[str | None, str]:
    m = FM_RE.match(text)
    if not m:
        return None, text
    return m.group(1), text[m.end():]


def read_text(path: Path) -> str | None:
    """The file's text, or None when the kit cannot read it.

    The rule `load_vault` follows, spelled once for every reader that does not go through it:
    a file we cannot decode is skipped, never fatal. Returning None instead of raising is the
    point — each caller has to say what "skipped" means there (no template, no ontology, a log
    entry that does not get appended), and none of them may leave that decision to a traceback.

    utf-8-sig for the same reason `parse_note` uses it: a byte-order mark is a legacy editor's
    doing, not a decoding failure.
    """
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError):
        return None


def parse_note(path: Path, root: Path) -> Note:
    # utf-8-sig, not utf-8: FM_RE is anchored at the start of the text, so a byte-order mark
    # (PowerShell 5.1, legacy Notepad) would hide the frontmatter of an otherwise valid note.
    text = path.read_text(encoding="utf-8-sig")
    raw, body = split_frontmatter(text)
    rel = path.relative_to(root).as_posix()
    if raw is None:
        return Note(path, rel, None, body)
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:  # pragma: no cover - exercised via tests with bad yaml
        return Note(path, rel, None, body, fm_error=f"YAML error: {exc}")
    except YAML_CONSTRUCTOR_ERRORS as exc:
        # Valid syntax, a value PyYAML cannot build, and its constructors raise plain Python errors
        # rather than a YAMLError: ValueError for an unquoted `2026-02-30` (read as a date), and
        # KeyError, IndexError or AttributeError for an explicit tag on the wrong value (`!!bool x`,
        # `!!int ''`, `!!timestamp x`). Each took every command over the vault down (#114). The note
        # is kept with no frontmatter, as for a YAML error: `validate` names it, and every reader
        # treats it as confidential, because we cannot tell that it is not.
        return Note(path, rel, None, body, fm_error=_constructor_error(exc))
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return Note(path, rel, None, body, fm_error="frontmatter is not a mapping")
    return Note(path, rel, data, body)


def is_private_dir(name: str) -> bool:
    """A directory the kit never reads: one it owns, or any `_`-prefixed name.

    `_`-prefixed folders are tool-private by convention in the Obsidian ecosystem, so nothing
    the kit surfaces — validation, links, index, graph, the MCP bridge — may look inside one.
    """
    return name in IGNORED_DIRS or name.startswith("_")


def is_raw_root(rel: str) -> bool:
    """A raw capture file at the bundle root: exempt from OKF checks and from `index.md`."""
    return rel in RAW_ROOT_FILENAMES


def is_capture(layout: Layout, rel: str) -> bool:
    """A file in the inbox folder that nobody filed yet: any name, any form, no front matter needed (#113). Like the raw
    `Inbox.md` it is exempt from the note checks and not in `index.md`, and no graph or hub takes it for a project or a person.
    Search finds it and its tasks count. The inbox's own README is a note like any other."""
    return layout.holds("inbox", rel) and rel != f"{layout['inbox']}/README.md"


def _visible(rel: Path) -> bool:
    """False for a vault-relative path that sits inside a private directory."""
    return not any(is_private_dir(part) for part in rel.parts[:-1]) and rel.name not in IGNORED_DIRS


def template_folder(root: Path) -> tuple[str | None, str | None]:
    """(folder, error) for core Templates' `folder` setting in .obsidian/templates.json.

    No file, or no folder set: (None, None). Obsidian has no template folder then, and neither
    has the kit. A setting we cannot use: (None, error). Callers exempt nothing then, and
    `check_links` reports the error, so a broken config can never widen an exemption.
    """
    name = ".obsidian/templates.json"
    p = Path(root) / name
    if not p.exists():
        return None, None
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{name}: cannot be read as JSON: {exc}"
    if not isinstance(cfg, dict):
        return None, f"{name}: expected a JSON object, found {type(cfg).__name__}"
    folder = cfg.get("folder")
    if folder in (None, ""):
        return None, None
    if not isinstance(folder, str):
        return None, f"{name}: `folder` must be a string, found {folder!r}"
    rel = PurePosixPath(folder)
    if rel.is_absolute() or Path(folder).is_absolute() or ".." in rel.parts:
        return None, f"{name}: `folder` must be a path inside the vault, found {folder!r}"
    if not (Path(root) / rel).is_dir():
        return None, f"{name}: `folder` {folder!r} is not a folder in this vault"
    return rel.as_posix(), None


def in_template_dir(rel: str, tdir: str | None) -> bool:
    """True for a vault-relative POSIX path inside the template folder `tdir` (None: no folder)."""
    return tdir is not None and (rel == tdir or rel.startswith(tdir + "/"))


def iter_markdown(root: Path, include_templates: bool = True) -> Iterable[Path]:
    root = Path(root)
    tdir = None if include_templates else template_folder(root)[0]
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not is_private_dir(d))
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir.parts and in_template_dir(rel_dir.as_posix(), tdir):
            continue
        for name in sorted(filenames):
            if name.lower().endswith(".md"):
                yield Path(dirpath) / name


def load_vault(root: Path) -> list[Note]:
    """Every note we can decode. A file we cannot is skipped, not fatal.

    One note PowerShell 5.1 wrote (`Out-File` defaults to UTF-16) must not take out `todos`, the
    graph, `validate` and five MCP read tools for the whole vault — the bridge already skips such
    a file per call, and this is the same rule for every other reader. Skipping is only safe if
    somebody says so: `undecodable()` names what was dropped, the CLI warns and `validate`
    reports it as an error, so a skipped file is never silently invisible.
    """
    root = Path(root)
    notes: list[Note] = []
    for p in iter_markdown(root):
        # Only these two: a bad codec name or a YAML bug is ours to fix, not a file to skip past.
        try:
            notes.append(parse_note(p, root))
        except (UnicodeDecodeError, OSError):
            continue
    return notes


def undecodable(root: Path) -> list[str]:
    """Paths, relative to root, of the markdown files every reader skips.

    Makes the same read `parse_note` makes, without the YAML parse, so a caller can name the
    files `load_vault` dropped without paying for a second full load.
    """
    root = Path(root)
    out: list[str] = []
    for p in iter_markdown(root):
        try:
            p.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            out.append(p.relative_to(root).as_posix())
        except OSError:
            continue                      # unreadable for another reason; not an encoding finding
    return out


# ---------------------------------------------------------------- OKF checks

@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked: int = 0
    unit: str = "markdown files"

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        lines = [f"checked {self.checked} {self.unit}"]
        for e in self.errors:
            lines.append(f"ERROR  {e}")
        for w in self.warnings:
            lines.append(f"warn   {w}")
        lines.append("OK" if self.ok else f"FAILED with {len(self.errors)} error(s)")
        return "\n".join(lines)


def _is_iso(value: Any) -> bool:
    """ISO-8601 instant with an explicit offset — as a string, or as the tz-aware datetime YAML parses it into."""
    if isinstance(value, datetime.datetime):
        return value.tzinfo is not None
    return isinstance(value, str) and bool(ISO_DATETIME.match(value))


def _check_actor_event(prefix: str, value: Any, rep: Report, rel: str, is_template: bool) -> None:
    if not isinstance(value, dict):
        rep.errors.append(f"{rel}: {prefix} must be a mapping with `by` (and optional `at`)")
        return
    by = value.get("by")
    if not isinstance(by, str) or not ACTOR.match(by):
        rep.errors.append(f"{rel}: {prefix}.by must follow the actor convention (human:<id>, process:<id>, <producer>/<version>); got {by!r}")
    at = value.get("at")
    if at is not None and not is_template and not _is_iso(at):
        rep.errors.append(f"{rel}: {prefix}.at must be ISO-8601 with an explicit offset (e.g. 2026-09-14T08:00:00+02:00); got {at!r}")


def check_reserved(note: Note, rep: Report) -> None:
    name = note.path.name
    if name == "index.md":
        if note.frontmatter is not None:
            extra = set(note.frontmatter) - {"okf_version"}
            if extra or note.rel != "index.md":
                rep.errors.append(f"{note.rel}: index.md may only carry `okf_version` in frontmatter, and only at the bundle root")
    elif name == "log.md":
        headings = [l for l in note.body.splitlines() if l.startswith("## ")]
        bad = [h for h in headings if not LOG_HEADING.match(h)]
        if bad:
            rep.errors.append(f"{note.rel}: log.md date headings must be `## YYYY-MM-DD`; found {bad[:2]}")
        if note.frontmatter is not None:
            rep.errors.append(f"{note.rel}: log.md must not carry frontmatter")


def check_concept(note: Note, rep: Report, tdir: str | None) -> None:
    rel = note.rel
    is_template = in_template_dir(rel, tdir)
    if note.fm_error:
        rep.errors.append(f"{rel}: {note.fm_error}")
        return
    fm = note.frontmatter
    if fm is None:
        rep.errors.append(f"{rel}: missing YAML frontmatter (OKF §11 requires it on every non-reserved .md)")
        return
    t = fm.get("type")
    if not isinstance(t, str) or not t.strip():
        rep.errors.append(f"{rel}: `type` is required and must be a non-empty string")
    desc = fm.get("description")
    if not is_template and (not isinstance(desc, str) or not desc.strip()):
        rep.warnings.append(f"{rel}: no `description` — views and AI snippets will be empty for this note")
    if "status" in fm and fm["status"] not in LIFECYCLE and fm["status"] is not None:
        rep.errors.append(f"{rel}: `status` is the OKF lifecycle field and must be one of {sorted(LIFECYCLE)}; use `state` for workflow (got {fm['status']!r})")
    if "generated" in fm and fm["generated"] is not None:
        _check_actor_event("generated", fm["generated"], rep, rel, is_template)
    if "verified" in fm and fm["verified"] is not None:
        events = fm["verified"] if isinstance(fm["verified"], list) else [fm["verified"]]
        for ev in events:
            _check_actor_event("verified[]", ev, rep, rel, is_template)
    sa = fm.get("stale_after")
    if sa not in (None, "") and not is_template and not _is_iso(sa):
        rep.errors.append(f"{rel}: `stale_after` must be an ISO-8601 instant with offset; got {sa!r}")
    src = fm.get("sources")
    if src not in (None, []):
        if not isinstance(src, list):
            rep.errors.append(f"{rel}: `sources` must be a list")
        else:
            for i, s in enumerate(src):
                if not isinstance(s, dict) or "resource" not in s:
                    rep.errors.append(f"{rel}: sources[{i}] needs a `resource`")
                elif "last_modified" in s and not _is_iso(s["last_modified"]):
                    rep.errors.append(f"{rel}: sources[{i}].last_modified must be ISO-8601 with offset")
    if "timestamp" in fm:
        rep.warnings.append(f"{rel}: `timestamp` is the OKF v0.1 field — v0.2 uses `generated.at`")


def validate_okf(root: Path) -> Report:
    rep = Report()
    for rel in undecodable(Path(root)):
        rep.errors.append(f"{rel}: not valid UTF-8 — every tool skips it, so the note is invisible to "
                          "search, the graph and todos; re-save it as UTF-8")
    tdir = template_folder(Path(root))[0]   # a broken config is check_links' finding
    daily, layout = daily_notes_folder(Path(root)), vault_layout(root)
    for note in load_vault(Path(root)):
        rep.checked += 1
        if note.path.name in RESERVED_FILENAMES:
            check_reserved(note, rep)
        elif is_capture(layout, note.rel):
            if note.fm_error:                  # its `sensitivity` cannot be read either
                rep.errors.append(f"{note.rel}: {note.fm_error}")
        elif not is_raw_root(note.rel):
            check_concept(note, rep, tdir)
            check_day_note_placement(note, rep, Path(root), daily)
    return rep


def check_day_note_placement(note: Note, rep: Report, root: Path, daily: str) -> None:
    """Warn when a day note sits outside the folder `.obsidian/daily-notes.json` files it in.

    A journal that keeps every day in one folder floods it within a year; the shipped format nests
    days by year and month. Notes made with `Ctrl/Cmd + D` land in the right place, so what this
    catches is a note filed or moved by hand, by a sync tool, or by an agent. A kit rule, not an
    OKF one: a warning, which only `validate --strict` turns into a failure.
    """
    m = DAY_NOTE_NAME_RE.match(note.path.name)
    if not m or not daily:
        return                    # at the vault root a bare date cannot be told apart from any other dated note
    if not note.rel.startswith(f"{daily}/"):
        return
    try:
        day = datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return
    expected = daily_note_path(root, day).relative_to(root).as_posix()
    if note.rel != expected:
        rep.warnings.append(f"{note.rel}: day note outside its year/month folder — the daily-notes config "
                            f"files it at {expected}; move it there so one folder does not collect every day")


# ---------------------------------------------------------------- links

def _strip_unrendered(text: str) -> str:
    """Drop what a reader never sees as a link: code first (a `<!--` in code opens nothing), then comments."""
    text = CODE_FENCE_RE.sub("", CODE_BLOCK_RE.sub("", text))
    text = CODE_SPAN_RE.sub("", text)
    text = HTML_COMMENT_RE.sub("", text)
    return OBSIDIAN_COMMENT_RE.sub("", text)


def _base_views(base_path: Path) -> list[str]:
    data = yaml.safe_load(base_path.read_text(encoding="utf-8-sig")) or {}
    return [v.get("name", "") for v in data.get("views", [])]


def check_links(root: Path) -> Report:
    root = Path(root)
    rep = Report()
    all_files = [p for p in root.rglob("*") if p.is_file() and _visible(p.relative_to(root))]
    by_stem: dict[str, list[Path]] = {}
    by_name: dict[str, list[Path]] = {}
    for p in all_files:
        # lowercased keys: Obsidian resolves wikilinks case-insensitively, and so does kitgraph's Resolver
        by_stem.setdefault(p.stem.lower(), []).append(p)
        by_name.setdefault(p.name.lower(), []).append(p)
    base_views: dict[str, list[str]] = {}
    for p in all_files:
        if p.suffix == ".base":
            try:
                base_views[p.name] = _base_views(p)
            except yaml.YAMLError as exc:
                rep.errors.append(f"{p.relative_to(root).as_posix()}: invalid Bases YAML: {exc}")
            except (UnicodeDecodeError, OSError) as exc:
                rep.errors.append(f"{p.relative_to(root).as_posix()}: cannot be read as UTF-8: {exc}")
    tdir, config_error = template_folder(root)
    if config_error:
        rep.errors.append(config_error)
    layout = vault_layout(root)
    for path in iter_markdown(root):
        rel = path.relative_to(root).as_posix()
        if is_capture(layout, rel):
            continue          # its links are as the outside world wrote them
        raw_text = read_text(path)
        if raw_text is None:
            continue          # validate_okf already reports it; a second finding would only repeat
        text = _strip_unrendered(raw_text)
        rep.checked += 1
        # a placeholder target is filled in when a note is created from the template; any other
        # link in a template must still resolve
        is_template = in_template_dir(rel, tdir)
        for m in list(MD_LINK_RE.finditer(text)) + list(MD_IMAGE_RE.finditer(text)):
            target = local_link(m.group(1))
            if target is None:
                continue
            if is_template and PLACEHOLDER_RE.search(target):
                continue
            target = urllib.parse.unquote(target.split("#", 1)[0])
            if not target:
                continue
            resolved = root / target.lstrip("/") if target.startswith("/") else (path.parent / target).resolve()
            try:
                resolved.stat()
            except (FileNotFoundError, NotADirectoryError):
                rep.errors.append(f"{rel}: broken link -> {target}")
            except OSError as exc:
                # A folder we may not read (permissions, an agent's sandbox) is not a broken link, and
                # before Python 3.14 Path.exists() raised here and took the whole validate run down.
                rep.warnings.append(f"{rel}: link target cannot be checked ({exc.__class__.__name__}) -> {target}")
        for m in WIKILINK_RE.finditer(text):
            target = m.group(1).strip()
            if is_template and PLACEHOLDER_RE.search(target):
                continue
            stem = Path(target).name.lower()
            stem = stem.removesuffix(".md")
            if stem not in by_stem and stem not in by_name:
                rep.errors.append(f"{rel}: broken wikilink [[{target}]]")
        for m in BASE_EMBED_RE.finditer(text):
            base_name = Path(m.group(1).strip()).name
            view = m.group(2)
            if base_name not in base_views:
                rep.errors.append(f"{rel}: embedded base not found: {base_name}")
            elif view and view.strip() not in base_views[base_name]:
                rep.errors.append(f"{rel}: view '{view.strip()}' not in {base_name} (has {base_views[base_name]})")
    return rep


# ---------------------------------------------------------------- index.md

def build_index(root: Path, title: str = "Vault index") -> str:
    """Return the OKF root index.md content (deterministic, sorted).

    Confidential notes are left out entirely and only counted (#52). index.md is an ordinary
    file that agents are told to read first and the bridge serves whole, so a title, path or
    description listed here would undo the bridge's hiding of the note itself. The decision is
    `note_confidential`'s, so a note whose frontmatter cannot be parsed is left out as well.
    A file no reader can open or decode is counted with them: the count tells a reader the index
    is incomplete, and one that skipped such files silently said less than the truth.
    """
    root = Path(root)
    sections: dict[str, list[tuple[str, str, str]]] = {}
    hidden = 0
    layout = vault_layout(root)
    for path in iter_markdown(root):
        rel = path.relative_to(root)
        if path.name in RESERVED_FILENAMES or is_raw_root(rel.as_posix()) or is_capture(layout, rel.as_posix()):
            continue
        try:
            note = parse_note(path, root)
        except (UnicodeDecodeError, OSError):
            hidden += 1       # an index cannot describe a file no reader can decode, but it can count it
            continue
        if note_confidential_in(root, note):
            hidden += 1
            continue
        fm = note.frontmatter or {}
        section = rel.parts[0] if len(rel.parts) > 1 else "(root)"
        t = fm.get("title") if isinstance(fm.get("title"), str) else path.stem
        d = fm.get("description") if isinstance(fm.get("description"), str) else ""
        sections.setdefault(section, []).append((t, rel.as_posix(), d.strip()))
    lines = ["---", f'okf_version: "{OKF_VERSION}"', "---", "", f"# {title}", "",
             "Generated by `kit.py index`. One entry per concept, grouped by directory, with each note's `description`.", ""]
    if hidden:
        # The count only: it tells a reader the index is deliberately incomplete, and names nothing.
        lines += [f"{hidden} file(s) not listed: confidential, or unreadable.", ""]
    for section in sorted(sections):
        lines.append(f"# {section}")
        lines.append("")
        for t, rel, d in sorted(sections[section], key=lambda x: x[1]):
            entry = f"* [{t}]({rel})"
            if d:
                entry += f" - {d}"
            lines.append(entry)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_index(root: Path) -> Path:
    root = Path(root)
    out = root / "index.md"
    out.write_text(build_index(root), encoding="utf-8", newline="\n")
    return out


# ---------------------------------------------------------------- helpers

def obsidian_config(root: Path, name: str) -> dict[str, Any]:
    p = Path(root) / ".obsidian" / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def daily_note_path(root: Path, day) -> Path:
    """Compute today's daily-note path from .obsidian/daily-notes.json (moment-style tokens)."""
    cfg = obsidian_config(root, "daily-notes.json")
    fmt = cfg.get("format", "YYYY-MM-DD")
    folder = cfg.get("folder", "")
    out = []
    i = 0
    while i < len(fmt):
        if fmt[i] == "[":
            j = fmt.index("]", i)
            out.append(fmt[i + 1:j]); i = j + 1; continue
        for token, val in (("YYYY", f"{day.year:04d}"), ("MM", f"{day.month:02d}"), ("DD", f"{day.day:02d}")):
            if fmt.startswith(token, i):
                out.append(val); i += len(token); break
        else:
            out.append(fmt[i]); i += 1
    rel = "".join(out) + ".md"
    return Path(root) / folder / rel if folder else Path(root) / rel


def daily_notes_folder(root: Path) -> str:
    """The vault-relative folder that holds day notes: the configured folder plus the format's literal leading
    directories (`01-journal` + `[daily]/YYYY/...` -> `01-journal/daily`). Empty when that is the vault root."""
    cfg = obsidian_config(root, "daily-notes.json")
    parts = [p for p in str(cfg.get("folder", "")).split("/") if p]
    for segment in str(cfg.get("format", "YYYY-MM-DD")).split("/")[:-1]:
        if not (segment.startswith("[") and segment.endswith("]") and segment.count("[") == 1):
            break
        parts.append(segment[1:-1])
    return "/".join(parts)


def month_note_path(root: Path, day) -> Path:
    """The month note for `day`: `<journal folder>/monthly/YYYY-MM.md`.

    The journal folder is the daily-notes `folder`, so day and month notes move together when a
    user re-points it. One folder per period type, like `weekly/` and `quarterly/`.
    """
    folder = obsidian_config(root, "daily-notes.json").get("folder", "")
    rel = Path("monthly") / f"{day.year:04d}-{day.month:02d}.md"
    return Path(root) / folder / rel if folder else Path(root) / rel


# ---------------------------------------------------------------- templates, frontmatter edits, slugs

def render_template(text: str, title: str, day: datetime.date | None = None) -> str:
    """Minimal core-Templates emulation: {{title}}, {{date}}, {{time}}, {{date:FORMAT}} (moment-style tokens)."""
    now = datetime.datetime.now().astimezone()
    if day:
        now = now.replace(year=day.year, month=day.month, day=day.day)
    tokens = {
        "YYYY": f"{now.year:04d}", "MM": f"{now.month:02d}", "DD": f"{now.day:02d}", "D": str(now.day),
        "HH": f"{now.hour:02d}", "mm": f"{now.minute:02d}", "ss": f"{now.second:02d}",
        "dddd": now.strftime("%A"), "MMMM": now.strftime("%B"), "WW": f"{now.isocalendar()[1]:02d}",
        "Q": str((now.month - 1) // 3 + 1), "Z": now.strftime("%z")[:3] + ":" + now.strftime("%z")[3:],
    }

    def fmt(spec: str) -> str:
        out, i = [], 0
        while i < len(spec):
            if spec[i] == "[":
                j = spec.find("]", i)
                out.append(spec[i + 1:j]); i = j + 1; continue
            for tok in sorted(tokens, key=len, reverse=True):
                if spec.startswith(tok, i):
                    out.append(tokens[tok]); i += len(tok); break
            else:
                out.append(spec[i]); i += 1
        return "".join(out)

    text = text.replace("{{title}}", title)
    text = re.sub(r"\{\{date:([^}]+)\}\}", lambda m: fmt(m.group(1)), text)
    return text.replace("{{date}}", fmt("YYYY-MM-DD")).replace("{{time}}", fmt("HH:mm"))


def _rewrite_fm_lines(raw: str, values: dict[str, Any]) -> str | None:
    """Rewrite whole `key: value` lines in a raw frontmatter block, or None when that is not safe.

    PyYAML's data model carries no comments, quoting or scalar styles, so a key the caller never
    named must not pass through it. Keys that are one plain line are edited in place and everything
    else is returned untouched; a shape this cannot express (nested or multi-line value, a key that
    is absent) is refused so the caller can fall back to re-serialising the block.
    """
    lines = raw.split("\n")
    tops: list[tuple[str, int]] = []
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#") or line[:1] in (" ", "\t"):
            continue                       # blank, comment, or a continuation of the key above
        m = FM_KEY_RE.match(line)
        if not m:
            return None                    # not a plain `key:` line; only the full dump knows this shape
        tops.append((m.group(1), i))
    span = {key: (i, tops[n + 1][1] if n + 1 < len(tops) else len(lines)) for n, (key, i) in enumerate(tops)}
    out, appended = list(lines), []
    for key, value in values.items():
        one = yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True, default_flow_style=False).rstrip("\n")
        if "\n" in one:
            return None                    # a value PyYAML lays out over several lines
        if key not in span:
            appended.append(one); continue
        i, end = span[key]
        rest = lines[i].split(":", 1)[1].strip()
        if rest[:1] in ("|", ">") or any(l.strip() and not l.lstrip().startswith("#") for l in lines[i + 1:end]):
            return None
        out[i] = one + ("\r" if lines[i].endswith("\r") else "")
    return "\n".join(out + appended)


def set_frontmatter(path: Path, values: dict[str, Any]) -> None:
    """Set one or more top-level frontmatter keys, preserving the body and every untouched key.

    Untouched keys keep the text their author wrote — comments, quoting and block scalars included
    — whenever the named keys can be rewritten line by line; the line of a key that *is* set is
    replaced whole, its trailing comment with it. Only a block this cannot edit line by line is
    re-serialised as a whole, and then in block style, never collapsed onto one flow line.
    """
    path = Path(path)
    # utf-8-sig for the same reason parse_note uses it: split_frontmatter is anchored at the start
    # of the text, so a byte-order mark hides the existing block and this would prepend a second
    # one, orphaning the real type/title into the body. The mark is not written back.
    text = path.read_text(encoding="utf-8-sig")
    raw, body = split_frontmatter(text)
    if raw is None and EMPTY_FM_RE.match(text):
        raw, body = "", EMPTY_FM_RE.sub("", text)   # '---\n---': a block with no keys, not body text
    fm = _rewrite_fm_lines(raw, values) if raw else None
    if fm is None:
        data = yaml.safe_load(raw) if raw else {}
        data = data or {}
        data.update(values)
        fm = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False).rstrip("\n")
    path.write_text(f"---\n{fm}\n---\n{body}", encoding="utf-8", newline="\n")


def unparsed_frontmatter(body: str) -> bool:
    """True when a note kept its `---` block but parse_note handed back no frontmatter.

    A UTF-8 BOM (PowerShell 5.1, legacy Notepad) defeats the `\\A---` match, so the note reads as
    "no sensitivity set". The block is there; we simply could not read it — which is not the same
    as "not confidential". Lives here because the bridge and `llm ask` must answer identically:
    they diverged once, and the CLI failed open on exactly this input.
    """
    return body.lstrip("\ufeff \t\r\n").startswith("---")


CONFIDENTIAL = "confidential"


def note_confidentiality(note: Note) -> bool | None:
    """What this parsed note's frontmatter says: True (confidential), False (not), None (could not tell).

    None is frontmatter we could not parse (a YAML error, a block a BOM hid). Readers treat it as
    True; only a caller that destroys something on a True answer needs to tell the two apart.
    """
    if note.frontmatter is None:
        return None if (note.fm_error or unparsed_frontmatter(note.body)) else False
    return str(note.frontmatter.get("sensitivity", "")).strip().lower() == CONFIDENTIAL


def note_confidential(note: Note) -> bool:
    """Is this parsed note confidential? The one predicate every reader and writer of the kit shares.

    The bridge, `llm ask`, `index.md`, the hub tables and the todo digest used to decide this in
    three places, and the generated files did not decide it at all: they copied a confidential
    note's title, description and tasks into ordinary files the bridge then served whole (#52).
    Fails closed like the bridge: frontmatter we could not parse (a YAML error, a block a BOM
    hid) counts as confidential, because "I could not tell" is not "it is not confidential".
    """
    return note_confidentiality(note) is not False


# ---------------------------------------------------------------- confidentiality floors (#120)

# The vault's kit config (#135): the confidentiality floors, provider choices and qmd collection.
# Named after the tool, so neither the OKF format nor another tool claims the name, hidden so
# Obsidian does not list it, and at the root, outside `.kit/`, which holds machine state only.
# kitproviders reads the same file, leniently; every reader asks `config_rel` which file it is.
CONFIG_REL = ".okf-vault-kit.yaml"
LEGACY_CONFIG_REL = ".kit/config.yml"   # where it lived before #135; refused, with the fix, until moved
CONFIG_MIGRATE = "kit.py config migrate"
CONFIG_MOVED = f"the kit config moved to {CONFIG_REL} (#135); run `{CONFIG_MIGRATE} --apply`"
CONFIDENTIALITY_KEYS = ("confidential_folders", "confidential_paths", "open_folders")
TRASH_PREFIX = ".trash/"                # judged as well with this removed, in match form


def _present(path: Path) -> bool:
    """Is anything at `path` (a file, a folder, a dangling link)? An entry that cannot be looked at
    counts as present: the reader then fails on it, rather than passing over it to the next file."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def config_rel(root: Path) -> str:
    """Which config file this vault holds, vault-relative: the one function every reader asks (#135).

    `.okf-vault-kit.yaml` whenever anything is at that path, broken or not; else `.kit/config.yml`
    while anything is there, which no reader uses (`config_moved` says why); else
    `.okf-vault-kit.yaml`, which is then missing: no config. Never raises.
    """
    root = Path(root)
    if _present(root / CONFIG_REL):
        return CONFIG_REL
    if _present(root / LEGACY_CONFIG_REL):
        return LEGACY_CONFIG_REL
    return CONFIG_REL


def config_moved(root: Path) -> str | None:
    """Why the vault's config cannot be used, when it is only at `.kit/config.yml`, its place before
    #135; else None. There is no fallback to it: every reader refuses it as a broken config, and
    `kit.py config migrate` moves it."""
    return f"{LEGACY_CONFIG_REL}: {CONFIG_MOVED}" if config_rel(root) == LEGACY_CONFIG_REL else None


def config_notice(root: Path) -> str | None:
    """What doctor and validate say about an old `.kit/config.yml` the new file overrides, or None.
    Never names a path from inside the vault beyond the two config names."""
    root = Path(root)
    if _present(root / CONFIG_REL) and _present(root / LEGACY_CONFIG_REL):
        return (f"{LEGACY_CONFIG_REL} is ignored, since {CONFIG_REL} exists and wins; remove the old file, or set it "
                f"aside with `{CONFIG_MIGRATE} --force --apply`")
    return None


# ---------------------------------------------------------------- the vault's schema version (#146)

# One number for everything the kit reads or writes in a vault: the config, the layout, frontmatter
# rules, managed files, and what `.kit/` holds that is not rebuilt on demand. It rises in the release
# that changes any of them. 1: the config at `.kit/config.yml` (kits up to 0.3, which record nothing);
# 2: the config at the vault root (#135); 3: a `layout:` block in it (#113), which a kit up to 0.4 ignores,
# so it would leave a renamed people folder writable. A vault needs 3 only once it has the block
# (`schema_needed`). A bridge of another kit version is judged by reading this
# line as text (`kit.py doctor --check`), so it stays a plain integer on a line of its own.
SCHEMA_VERSION = 3
LAYOUT_SCHEMA = 3
OLDEST_READABLE_SCHEMA = 2      # below it, reading would be unsafe: refused until migrated
UNRECORDED_SCHEMA = 2           # the newest schema a vault without a lock file can be at; never raised
LOCK_REL = ".okf-vault-kit.lock"
_KIT_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,30}")


@dataclass(frozen=True)
class VaultSchema:
    """What `vault_schema` found. `error` is why this kit must not touch the vault, or None; it goes to
    models and into the doctor report, so it holds numbers and the kit's own words only."""
    number: int | None              # None: the lock file is there and cannot be used
    recorded: bool = False          # read from the lock file, not inferred
    kit: str = ""                   # the version that wrote it, "" when not recorded or not a version
    error: str | None = None
    unfinished: bool = False        # an upgrade is running or was interrupted (#141)

    @property
    def unknown(self) -> bool:
        """Newer than this kit, not readable, or half upgraded: no migration of this kit may touch the vault."""
        return self.unfinished or self.number is None or self.number > SCHEMA_VERSION


_LOCK_CACHE: dict[str, tuple[bytes, tuple[int, str, bool] | None]] = {}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key is given twice")
    return out


def read_lock(root: Path) -> dict[str, Any] | None:
    """The lock file's content; None when there is none. Raises ValueError or OSError when it is there
    and cannot be used. Keys this kit does not know are kept: a later kit adds some (#141)."""
    raw = _lock_bytes(Path(root))
    return None if raw is None else _parse_lock(raw)


def _lock_bytes(root: Path) -> bytes | None:
    path = root / LOCK_REL
    if not _present(path):
        return None
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError("not a regular file")
    return path.read_bytes()


def _parse_lock(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc
    number = data.get("schema") if isinstance(data, dict) else None
    if type(number) is not int or not 1 <= number < 1_000_000:      # `type`, since True is an int
        raise ValueError("no schema number")
    return data


def _recorded_schema(root: Path) -> tuple[int, str, bool] | None:
    """(number, kit version, upgrade unfinished) from the lock file, or None when it cannot be used.

    Every predicate call asks, so the parsed result is cached, on the file's bytes and not on its stat:
    `"schema": 2` and `"schema": 3` have one size, and a rewrite within one tick of a coarse clock
    (Windows) keeps the time, so a running bridge would go on serving a vault it must refuse."""
    try:
        raw = _lock_bytes(root)
    except (OSError, ValueError):
        return None
    if raw is None:
        return None
    cached = _LOCK_CACHE.get(str(root))
    if cached and cached[0] == raw:
        return cached[1]
    try:
        data = _parse_lock(raw)
        kit = data.get("kit")
        found = (data["schema"], kit if isinstance(kit, str) and _KIT_VERSION_RE.fullmatch(kit) else "",
                 "upgrading" in data)
    except ValueError:
        found = None
    _LOCK_CACHE[str(root)] = (raw, found)
    return found


def vault_schema(root: Path) -> VaultSchema:
    """The vault's schema and whether this kit may work on it: the one function every reader and writer
    asks (#146). Never raises and never writes.

    From `.okf-vault-kit.lock`. Without one, inferred: 1 while the config is only at its old place, else
    the newest schema that predates the file. A lock file that cannot be used is refused like a
    newer one: it may have been written by a kit this one does not know.
    """
    root = Path(root).resolve()
    moved = config_moved(root)
    if not _present(root / LOCK_REL):
        return VaultSchema(1, error=moved) if moved else VaultSchema(UNRECORDED_SCHEMA)
    found = _recorded_schema(root)
    if found is None:
        return VaultSchema(None, True, error=(
            f"{LOCK_REL} cannot be read, so the kit cannot tell which schema this vault has; restore it from git, or, if "
            f"no newer kit ever wrote this vault, delete it and run `{CONFIG_MIGRATE} --apply`"))
    number, kit, unfinished = found
    if unfinished:
        error: str | None = ("an upgrade of this vault is running or was interrupted; if none is running, `kit.py upgrade --apply` "
                             "puts the vault back as it was and upgrades it again")
    elif number > SCHEMA_VERSION:
        error = (f"this vault has schema {number}" + (f", written by kit {kit}" if kit else "") + f"; this kit "
                             f"({KIT_VERSION}) knows schemas up to {SCHEMA_VERSION} — upgrade the kit")
    elif moved:
        error = moved
    elif number < OLDEST_READABLE_SCHEMA:
        error = (f"this vault has schema {number}, which this kit ({KIT_VERSION}) no longer reads; run "
                 f"`{CONFIG_MIGRATE} --apply`")
    else:
        error = None
    return VaultSchema(number, True, kit, error, unfinished)


def schema_needed(root: Path) -> int:
    """The lowest schema that says what this vault holds: a kit that knows less would misread it.

    Not simply this kit's own number: a vault without anything new needs no migration, and stays usable
    by the kit on another machine that is one release behind.
    """
    try:
        return LAYOUT_SCHEMA if confidentiality_policy(root).layout else UNRECORDED_SCHEMA
    except PolicyConfigError:
        return UNRECORDED_SCHEMA            # reported as what it is; nothing is known about its content


def schema_pending(root: Path) -> str | None:
    """Why this vault's recorded schema is too low for what is in it, with the fix; else None."""
    schema, needed = vault_schema(root), schema_needed(root)
    if schema.error or schema.number is None or schema.number >= needed:
        return None
    return (f"{CONFIG_REL} has a `layout:` block, which needs schema {needed}, and the vault is at {schema.number}: a kit "
            f"up to 0.4 would ignore the block and leave a renamed people folder writable; run `{CONFIG_MIGRATE} --apply`")


def lock_text(root: Path, number: int) -> str:
    """The lock file's text with this schema number and kit version, other keys kept."""
    return json.dumps({**(read_lock(root) or {}), "schema": number, "kit": KIT_VERSION}, indent=2, ensure_ascii=False) + "\n"


class PolicyConfigError(ValueError):
    """The kit cannot say what is confidential in this vault: its kit config is unreadable, unparsable
    or has a `confidentiality:` block of the wrong shape, or its schema is not one this kit works on
    (#146). Readers then treat every path as confidential."""


def _match_form(rel: str) -> str:
    """One spelling for matching: POSIX separators, normalised, NFC, case-folded, no `./` or edge `/`."""
    rel = unicodedata.normalize("NFC", rel.replace("\\", "/"))
    rel = posixpath.normpath(rel) if rel else rel
    return rel.strip("/").casefold() if rel != "." else ""


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A vault-relative glob as a regex: `*` and `?` stay within one segment, `**` crosses them.

    Written out, not fnmatch (whose `*` crosses `/`) and not `glob.translate` (Python 3.13+).
    """
    out: list[str] = []
    segs = pattern.split("/")
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            out.append(".*" if last else "(?:.*/)?")
            continue
        out.append("".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in seg))
        if not last:
            out.append("/")
    return re.compile("".join(out), re.DOTALL)


def path_rule_spellings(pattern: str) -> tuple[str, ...]:
    """The spellings a path rule matches: itself, and with `.md` added unless it ends in `.md`
    already (any case) or in `*` (which matches the `.md` already).

    A reference is looked up with and without `.md`, so a rule without one covers the note too:
    `07-knowledge/salary-review` hides `07-knowledge/salary-review.md` however it is referenced.
    Any other dot is part of the name, not an extension: `daily/2024.11.26` hides
    `daily/2024.11.26.md`. The generator writes the same spellings, so the kit and an agent's deny
    list agree.
    """
    if pattern.endswith("*") or pattern.lower().endswith(".md"):
        return (pattern,)
    return (pattern, pattern + ".md")


@dataclass(frozen=True)
class ConfidentialityPolicy:
    """What the vault's kit config declares confidential regardless of any note's own frontmatter.

    `folders` are vault-relative folders: the folder and everything below it. `paths` are
    vault-relative globs for single files of any type. `open_folders`, once declared, turn the
    default around (#126): every path outside them is confidential, and inside them the folders,
    path rules and labels still hide what they hide. All three are stored in match form.
    """
    folders: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    _regexes: tuple[re.Pattern[str], ...] = field(default=(), compare=False, repr=False)
    # The entries as the config spells them (separators and `.` segments normalised, case kept),
    # for the policy export: an agent's own deny lists match literally, not case-folded.
    declared_folders: tuple[str, ...] = field(default=(), compare=False)
    declared_paths: tuple[str, ...] = field(default=(), compare=False)
    open_folders: tuple[str, ...] = ()
    declared_open_folders: tuple[str, ...] = field(default=(), compare=False)
    # The `layout:` block (#113) as (role, path) pairs. Not a confidentiality rule, but read, cached and
    # refused with them: it decides which folders the bridge protects, so a broken block may not read as none.
    layout: tuple[tuple[str, str], ...] = ()

    @classmethod
    def build(cls, folders: Iterable[str] = (), paths: Iterable[str] = (),
              open_folders: Iterable[str] = ()) -> ConfidentialityPolicy:
        folders, paths, open_folders = tuple(folders), tuple(paths), tuple(open_folders)
        f = tuple(_match_form(x) for x in folders)
        p = tuple(_match_form(x) for x in paths)
        return cls(f, p, tuple(_glob_regex(s) for x in p for s in path_rule_spellings(x)), folders, paths,
                   tuple(_match_form(x) for x in open_folders), open_folders)

    @property
    def declares_anything(self) -> bool:
        return bool(self.folders or self.paths or self.open_folders)

    def outside_open(self, rel: str) -> bool:
        """With `open_folders` declared: does this reference lie outside every open folder? (#126)

        False when none are declared. Every form must be inside an open folder: the path as
        written, the same with `.trash/` removed (as floors judge it), and each with `.md` added,
        since the reference `open` may be the root note `open.md`. So `.trash/` stays outside
        unless it is open itself and the origin is too: the trash does not record where a file
        came from, and an agent's sandbox refuses it. A path that leaves the vault is outside.
        Symlinks are `confidential_floor`'s business.
        """
        if not self.open_folders:
            return False
        forms = {_match_form(rel)}
        forms |= {f[len(TRASH_PREFIX):] for f in forms if f.startswith(TRASH_PREFIX)}
        forms |= {f + ".md" for f in forms if not f.endswith(".md")}
        for form in forms:
            if form in ("", "..", ".md") or form.startswith("../"):
                return True
            if not any(form == o or form.startswith(o + "/") for o in self.open_folders):
                return True
        return False

    def in_folder(self, rel: str) -> bool:
        """Is this vault-relative path a declared folder or below one? (Path rules aside.)"""
        form = _match_form(rel)
        return any(form == d or form.startswith(d + "/") for d in self.folders)

    def covers(self, rel: str) -> bool:
        """Does a floor or a path rule make this vault-relative reference confidential? (`.md` optional)"""
        if not (self.folders or self.paths):
            return False
        forms = {_match_form(rel)}
        # Obsidian's trash: a deleted note keeps the verdict of the place it came from.
        forms |= {f[len(TRASH_PREFIX):] for f in forms if f.startswith(TRASH_PREFIX)}
        forms |= {f + ".md" for f in forms if not f.endswith(".md")}
        for form in forms:
            if form.startswith("../") or form == "..":
                continue
            if any(form == d or form.startswith(d + "/") for d in self.folders):
                return True
            if any(rx.fullmatch(form) for rx in self._regexes):
                return True
        return False


_GLOB_CHARS = set("*?[]")
# Path rules support `*`, `?` and `**` only. A character class is gitignore syntax the kit's own
# matching never had (it took `[` literally, so the rule matched nothing), and `\`, `!` and `#`
# mean something else in an agent's deny rule than in the kit: refused rather than half-honoured.
_PATH_RULE_REFUSED = set("[]\\!#")


def _policy_entries(block: dict, key: str, rel: str) -> list[str]:
    value = block.get(key)
    if key == "open_folders" and key in block and not value:
        # `open_folders:` with nothing after it, or `[]`: half-edited, and reading it as "not
        # declared" would open the whole vault again.
        raise PolicyConfigError(f"{rel}: confidentiality.open_folders is empty; list at least one folder, "
                                "or remove the key to leave every folder open")
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise PolicyConfigError(f"{rel}: confidentiality.{key} must be a list of strings (quote each entry)")
    out = []
    for raw in value:
        if key == "confidential_paths":
            bad = sorted(_PATH_RULE_REFUSED.intersection(raw))
            if bad:
                raise PolicyConfigError(f"{rel}: confidentiality.confidential_paths entry {raw!r} holds "
                                        f"{' '.join(bad)}; path rules support only * ? and ** (a folder goes under "
                                        "confidential_folders)")
            if raw.strip().endswith("/"):
                raise PolicyConfigError(f"{rel}: confidentiality.confidential_paths entry {raw!r} ends in `/`; "
                                        "a path rule names files — put a folder under confidential_folders")
        entry = raw.strip().replace("\\", "/")
        parts = [x for x in entry.split("/") if x not in ("", ".")]
        if not parts and key == "open_folders":
            raise PolicyConfigError(f"{rel}: confidentiality.open_folders entry {raw!r} names the vault root; "
                                    "list folders below it (to leave everything open, remove the key)")
        if not parts:
            raise PolicyConfigError(f"{rel}: confidentiality.{key} has an empty entry {raw!r}")
        if entry.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", entry):
            raise PolicyConfigError(f"{rel}: confidentiality.{key} entry {raw!r} must be relative to the vault")
        if ".." in parts:
            raise PolicyConfigError(f"{rel}: confidentiality.{key} entry {raw!r} must not use `..`")
        if key == "confidential_folders" and _GLOB_CHARS.intersection(entry):
            raise PolicyConfigError(f"{rel}: confidentiality.confidential_folders entry {raw!r} is a pattern; "
                                    "folders are literal, put patterns under confidential_paths")
        if key == "open_folders" and _GLOB_CHARS.intersection(entry):
            raise PolicyConfigError(f"{rel}: confidentiality.open_folders entry {raw!r} is a pattern; "
                                    "open folders are literal")
        out.append("/".join(parts))
    return out


def _open_entries(block: dict, confidential_folders: list[str], rel: str) -> list[str]:
    """`open_folders`, refused where it would contradict itself or a confidential folder (#126)."""
    out = _policy_entries(block, "open_folders", rel)
    seen: dict[str, str] = {}
    floors = [_match_form(x) for x in confidential_folders]
    for entry in out:
        form = _match_form(entry)
        if form in seen:
            raise PolicyConfigError(f"{rel}: confidentiality.open_folders lists {entry!r} twice "
                                    f"(as {seen[form]!r} too; matching ignores case)")
        seen[form] = entry
        hit = next((c for c, f in zip(confidential_folders, floors, strict=True)
                    if form == f or form.startswith(f + "/")), None)
        if hit is not None:
            raise PolicyConfigError(f"{rel}: confidentiality.open_folders entry {entry!r} lies at or under the "
                                    f"confidential folder {hit!r}; confidential wins, so it would open nothing")
    return out


def parse_confidentiality(data: Any, rel: str = CONFIG_REL) -> ConfidentialityPolicy:
    """The `confidentiality:` block of a parsed config, strictly. Missing block: no floors.

    Strict where kitproviders is lenient: a block someone half-edited or misspelt must not read as
    "nothing is confidential". A null block and an unknown key are errors, not an empty policy.
    """
    if data is None:
        return ConfidentialityPolicy()
    if not isinstance(data, dict):
        raise PolicyConfigError(f"{rel}: the file must be a mapping of keys")
    # `Confidentiality:`, `confidentialty:`, or a bare `confidential_folders:` or `open_folders:` at the
    # top level would otherwise read as "no block", which is "nothing is confidential".
    def _key(k: Any) -> str:          # `Open-Folders`, `open folders`, `openfolders` all read as open_folders
        return str(k).casefold().replace("-", "_").replace(" ", "_")
    near = sorted(str(k) for k in data if k != "confidentiality" and (
        _key(k).startswith(("confidential", "open_folder", "openfolder")) or _key(k) in CONFIDENTIALITY_KEYS))
    if near:
        raise PolicyConfigError(f"{rel}: top-level key(s) {', '.join(near)} look like the confidentiality "
                                "block but are not `confidentiality:` (lower case, with "
                                f"{' and/or '.join(CONFIDENTIALITY_KEYS)} under it)")
    layout = parse_layout(data, rel)
    if "confidentiality" not in data:
        return ConfidentialityPolicy(layout=layout)
    block = data["confidentiality"]
    if not isinstance(block, dict):
        raise PolicyConfigError(f"{rel}: `confidentiality:` must be a mapping with "
                                f"{' and/or '.join(CONFIDENTIALITY_KEYS)}")
    unknown = sorted(str(k) for k in block if k not in CONFIDENTIALITY_KEYS)
    if unknown:
        raise PolicyConfigError(f"{rel}: unknown key(s) under confidentiality: {', '.join(unknown)} "
                                f"(known: {', '.join(CONFIDENTIALITY_KEYS)})")
    folders = _policy_entries(block, "confidential_folders", rel)
    return replace(ConfidentialityPolicy.build(folders, _policy_entries(block, "confidential_paths", rel),
                                               _open_entries(block, folders, rel)), layout=layout)


# ---------------------------------------------------------------- folder roles (#113)

# What each folder is for, and the two names the kit knows it by. The only place either is spelt
# (tests/test_layout.py looks for them everywhere else).
ROLES = {role: f"{number}-{role}" if number else role for role, number in (
    ("home", "00"), ("inbox", ""), ("journal", "01"), ("meetings", "02"), ("projects", "03"), ("areas", "04"),
    ("people", "05"), ("decisions", "06"), ("knowledge", "07"), ("resources", "08"), ("archive", "09"),
    ("templates", "90"), ("system", "99"))}
# Generated or reconciled notes: the role of the folder each is in by default, and its name there.
HUBS = {"project_hub": ("projects", "projects.md"), "decision_hub": ("decisions", "decision-log.md"),
        "priorities": ("home", "priorities.md"), "todo_digest": ("home", "todo-digest.md")}
PROTECTED_ROLES = ("people", "system", "templates", "archive")      # no tool of the bridge writes there by default


def parse_layout(data: dict, rel: str = CONFIG_REL) -> tuple[tuple[str, str], ...]:
    """The `layout:` block of a parsed config: which folder has which role, strictly. () without one."""
    near = sorted(str(k) for k in data if k != "layout" and difflib.get_close_matches(str(k).casefold(), ["layout"], cutoff=0.8))
    if near:
        raise PolicyConfigError(f"{rel}: top-level key(s) {', '.join(near)} look like the folder roles but are not `layout:`")
    if "layout" not in data:
        return ()
    block = data["layout"]
    if not isinstance(block, dict) or not block:
        raise PolicyConfigError(f"{rel}: `layout:` must be a mapping of roles to folders (people: contacts)")
    unknown = sorted(str(k) for k in block if k not in ROLES and k not in HUBS)
    if unknown:
        raise PolicyConfigError(f"{rel}: unknown role(s) under layout: {', '.join(unknown)} (known: {', '.join([*ROLES, *HUBS])})")
    out: dict[str, str] = {}
    for role, raw in block.items():
        where = f"{rel}: layout.{role}"
        if not isinstance(raw, str):
            raise PolicyConfigError(f"{where} must be a string (quote it)")
        entry = raw.strip().replace("\\", "/")
        parts = [x for x in entry.split("/") if x not in ("", ".")]
        if not parts:
            raise PolicyConfigError(f"{where} is empty or the vault root; name a folder below it")
        if entry.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", entry) or ".." in parts:
            raise PolicyConfigError(f"{where}: {raw!r} must be a path inside the vault, without `..`")
        if _GLOB_CHARS.intersection(entry):
            raise PolicyConfigError(f"{where}: {raw!r} is a pattern; folder names are literal")
        if any(p.startswith(".") or is_private_dir(p) for p in parts):
            raise PolicyConfigError(f"{where}: {raw!r} is in a folder the kit does not read (a `.` or `_` name)")
        if role in HUBS and not parts[-1].lower().endswith(".md"):
            raise PolicyConfigError(f"{where}: {raw!r} must be a note, ending in .md")
        out[role] = "/".join(parts)
    taken: dict[str, str] = {}
    for role, path in out.items():
        other = taken.setdefault(_match_form(path), role)
        if other != role:
            raise PolicyConfigError(f"{rel}: layout.{other} and layout.{role} name the same path {path!r}")
    return tuple(out.items())


@dataclass(frozen=True)
class Layout:
    """Where each role's folder and each hub note is in one vault, as vault-relative paths."""
    paths: dict[str, str]
    declared: frozenset[str] = frozenset()

    def __getitem__(self, role: str) -> str:
        return self.paths[role]

    def holds(self, role: str, rel: str) -> bool:
        """Is this vault-relative path in the role's folder?"""
        return _match_form(rel).startswith(_match_form(self.paths[role]) + "/")


def vault_layout(root: Path | None) -> Layout:
    """The folder of every role: the one function every reader and writer asks (#113). Never raises.

    What `layout:` declares; else, for templates, the folder Obsidian's templates.json names; else the one of
    the kit's two names that is there, the numbered one if both are. A folder that is not there gets the kind of
    name the others have, the plain one if there are none. A config that cannot be read declares nothing here,
    and is refused by every caller that writes or shows a note.
    """
    try:
        declared = dict(confidentiality_policy(root).layout) if root is not None else {}
    except PolicyConfigError:
        declared = {}
    paths = {}
    is_there = {n: root is not None and (Path(root) / n).is_dir() for role, n in ROLES.items() if n != role}
    for role, numbered in ROLES.items():
        path = declared.get(role)
        if path is None and role == "templates" and root is not None:
            path = template_folder(root)[0]
        if path is None:
            plain_there = root is not None and (Path(root) / role).is_dir()
            path = numbered if is_there.get(numbered) or (any(is_there.values()) and not plain_there) else role
        paths[role] = path
    for hub, (role, name) in HUBS.items():
        paths[hub] = declared.get(hub, f"{paths[role]}/{name}")
    return Layout(paths, frozenset(declared))


def protected_folders(root: Path | None) -> tuple[str, ...]:
    """The folders the bridge does not write to unless told otherwise, by role.

    Both names the kit knows a role by, whichever is on disk, and the folder that has the role: a folder
    that is not there yet must not open the other spelling. A name the vault gave to another role is not
    this one's any more.
    """
    layout = vault_layout(root)
    other = {_match_form(layout[r]) for r in layout.declared if r in ROLES and r not in PROTECTED_ROLES}
    out = [f for role in PROTECTED_ROLES for f in (layout[role], ROLES[role], role)
           if f == layout[role] or _match_form(f) not in other]
    if root is not None and (obsidian := template_folder(root)[0]):
        out.append(obsidian)
    return tuple(dict.fromkeys(out))


def daily_template(root: Path) -> Path:
    """The template of a new day note: Obsidian's own setting, else `daily.md` in the templates folder."""
    return Path(root) / obsidian_config(root, "daily-notes.json").get("template", vault_layout(root)["templates"] + "/daily.md")


def check_layout(root: Path) -> Report:
    """`validate`'s view of a declared layout: folders that are not there, Obsidian settings that name
    another folder, and a recorded schema that is too low for it."""
    rep = Report()
    layout = vault_layout(root)
    if not layout.declared:
        return rep
    rep.checked = len(layout.declared)
    for role in layout.paths:
        if role in layout.declared and role in ROLES and not _folder_exists(root, layout[role]):
            rep.warnings.append(f"{CONFIG_REL}: layout.{role}: folder {layout[role]!r} does not exist in the vault — check its spelling")
    try:
        journal = obsidian_config(root, "daily-notes.json").get("folder") or None
    except (OSError, ValueError, AttributeError):
        journal = None                       # not JSON, or not an object: nothing to compare with
    for role, setting, name in (("templates", template_folder(root)[0], "templates.json"), ("journal", journal, "daily-notes.json")):
        if role in layout.declared and setting and _match_form(str(setting)) != _match_form(layout[role]):
            rep.warnings.append(f"{CONFIG_REL}: layout.{role} is {layout[role]!r}, but .obsidian/{name} says {setting!r}; "
                                "Obsidian uses its own, so make them agree")
    if pending := schema_pending(root):
        rep.warnings.append(pending)
    return rep


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping key spelt twice; used for the confidentiality block only.

    `yaml.safe_load` keeps the last of two equal keys and says nothing, so a second, emptier
    `confidential_folders:` (or a second `confidentiality:` block) erased the first one's floors.
    """

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen: set[Any] = set()
            for key_node, _value in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                key = self.construct_object(key_node, deep=True)
                try:
                    if key in seen:
                        raise yaml.constructor.ConstructorError(None, None, f"found duplicate key {key!r}",
                                                                key_node.start_mark)
                    seen.add(key)
                except TypeError:
                    pass               # unhashable: the base constructor reports it
        return super().construct_mapping(node, deep)


# What `yaml.safe_load` raises besides YAMLError once the scanner has accepted the text and the
# constructor fails (yaml/pyyaml#382): `2026-02-30` is a ValueError, a bad `!!bool` value a
# KeyError, `!!int ""` an IndexError, `!!timestamp 20` an AttributeError.
YAML_CONSTRUCT_ERRORS = (ValueError, LookupError, AttributeError)

_POLICY_CACHE: dict[str, tuple[Any, ConfidentialityPolicy | PolicyConfigError]] = {}


def confidentiality_policy(root: Path) -> ConfidentialityPolicy:
    """The vault's declared floors and path rules; raises PolicyConfigError when they cannot be known.

    Read from `.okf-vault-kit.yaml` (#135). No config at all means no floors. Anything else that
    stops the file being read and parsed is an error, never an empty policy: "could not tell" is not
    "nothing is confidential". A vault this kit must not read (`vault_schema`: a newer schema, a broken
    lock file, a config only at its place before #135) is such an error too, asked before the
    cache so a running bridge sees it appear. Cached on the resolved root
    and the file's mtime_ns, size and mode, because every predicate call asks.
    """
    root = Path(root).resolve()
    refused = vault_schema(root).error
    if refused:
        raise PolicyConfigError(refused)
    rel = CONFIG_REL
    path = root / rel
    try:
        st = path.stat()
        stamp: Any = (rel, st.st_mtime_ns, st.st_size, st.st_mode)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if path.is_symlink():
            raise PolicyConfigError(f"{rel}: is a link to nothing") from exc
        stamp = None
    except OSError as exc:
        raise PolicyConfigError(f"{rel}: cannot be read ({exc.__class__.__name__})") from exc
    cached = _POLICY_CACHE.get(str(root))
    if cached and cached[0] == stamp:
        result = cached[1]
    else:
        result = _load_policy(path, rel, stamp)
        _POLICY_CACHE[str(root)] = (stamp, result)
    if isinstance(result, PolicyConfigError):
        raise result
    return result


def _load_policy(path: Path, rel: str, stamp: Any) -> ConfidentialityPolicy | PolicyConfigError:
    if stamp is None:
        return ConfidentialityPolicy()
    if not stat.S_ISREG(stamp[3]):
        return PolicyConfigError(f"{rel}: is not a regular file")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return PolicyConfigError(f"{rel}: cannot be read as UTF-8 ({exc.__class__.__name__})")
    try:
        loader = _UniqueKeyLoader(text)      # what yaml.safe_load does, with the duplicate check
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError as exc:
        return PolicyConfigError(f"{rel}: not valid YAML ({str(exc).splitlines()[0]})")
    except YAML_CONSTRUCT_ERRORS as exc:
        # Outside YAMLError, these escaped as a traceback from every reader that asked the predicate.
        # Only around the loader: PolicyConfigError is a ValueError too, and is returned below.
        return PolicyConfigError(f"{rel}: not valid YAML (a value cannot be read: {type(exc).__name__}: {exc})")
    try:
        return parse_confidentiality(data, rel)
    except PolicyConfigError as exc:
        return exc


def config_fingerprint(root: Path) -> int:
    """A number that changes whenever the config file in use appears, goes, changes or moves; never raises.

    For the graph's note-set signature: declaring a floor changes what a redacted graph holds, so
    a graph built before it must read as stale. From the bytes, not the parsed policy, so a broken
    file has a fingerprint too, and fixing it changes the number. Which file is in use is hashed
    with the bytes, so `kit.py config migrate`, which keeps the bytes, makes a graph stale too (#135).
    """
    rel = config_rel(root)
    try:
        data = (Path(root) / rel).read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return -1
    except OSError:
        return -2         # there but unreadable: fixed, so a database on disk compares equal across runs
    return int.from_bytes(hashlib.sha256(rel.encode() + b"\0" + data).digest()[:8], "big")


def confidentiality_config_error(root: Path) -> str | None:
    """Why the vault's kit config cannot say what is confidential, or None when it can (or is not there)."""
    try:
        confidentiality_policy(root)
    except PolicyConfigError as exc:
        return str(exc)
    return None


def config_refusal(root: Path) -> str | None:
    """Why a search of this vault is refused, or None. While the config cannot be used every note
    counts as confidential, and an empty result would read as "no such note" (#135).

    Goes to a model through the bridge, so it never carries the reason: that can quote the config.
    """
    if confidentiality_config_error(root) is None:
        return None
    return vault_schema(root).error or (f"{CONFIG_REL} is broken, so the kit cannot tell which notes are confidential and "
                                  "searches none; run `kit.py validate` to see why")


def _real_rels(root: Path, rel: str, strict: bool = False) -> list[str] | None:
    """Where a reference lands once symlinks are resolved, relative to the resolved vault root.

    Only targets inside the vault: one outside it has no vault-relative path to judge, so the
    reference is judged by its own spelling alone. With `strict` (open folders, #126) a target
    outside the vault, the vault root itself, or a path that cannot be resolved is None instead:
    such a reference is not proven to be inside an open folder.
    """
    try:
        real_root = os.path.realpath(root)
        cands = (rel,) if rel.lower().endswith(".md") else (rel, rel + ".md")
        out = []
        for cand in cands:
            real = os.path.realpath(os.path.join(real_root, cand))
            inner = os.path.relpath(real, real_root)
            if inner != "." and not inner.startswith(".." + os.sep) and inner != ".." and not os.path.isabs(inner):
                out.append(inner.replace(os.sep, "/"))
            elif strict:
                return None
        return out
    except (OSError, ValueError):      # ValueError: another drive on Windows
        return None if strict else []


def confidential_floor(root: Path, rel: str) -> bool | None:
    """Does the vault's config alone make this reference confidential? None when the config is broken.

    Judged on the path as written and on where it lands once symlinks are resolved: a link outside
    a floor to a note inside it, or a linked folder, would otherwise carry the note past the floor,
    since only a `sensitivity` line travels with the content.

    With `open_folders` declared (#126), a reference is cleared only when it is inside an open
    folder as written and wherever it lands; a link out of the vault, or one that cannot be
    resolved, is not inside one. Root files such as `index.md` are then confidential too.
    """
    try:
        policy = confidentiality_policy(root)
    except PolicyConfigError:
        return None
    if not policy.declares_anything:
        return False
    if policy.covers(rel) or policy.outside_open(rel):
        return True
    reals = _real_rels(root, rel, strict=bool(policy.open_folders))
    if reals is None:
        return True
    return any(policy.covers(r) or policy.outside_open(r) for r in reals)


def own_confidentiality(root: Path, rel: str) -> bool | None:
    """What the referenced note's own frontmatter says, floors aside (`.md` optional).

    True, False, or None for "could not tell" (unreadable, undecodable, unstatable, unparsable).
    A reference to no file is False. A reference to an existing file that is not Markdown has no
    frontmatter to raise it, so it is False too. Only a caller that must not act on a floor (one
    that writes the note's own `sensitivity`) asks this; readers ask `confidentiality`.
    """
    root = Path(root)
    is_md = rel.lower().endswith(".md")
    try:
        if not is_md:
            try:
                st = (root / rel).stat()
            except (FileNotFoundError, NotADirectoryError):
                st = None
            if st is not None and stat.S_ISREG(st.st_mode):
                return False      # a CSV, an image, a PDF: no frontmatter, the floor alone decides
        path = root / (rel if is_md else rel + ".md")
        if not stat.S_ISREG(path.stat().st_mode):
            return False
        note = parse_note(path, root)
    except (FileNotFoundError, NotADirectoryError):
        return False      # no such file, also when a parent of the path is a file
    except Exception:  # noqa: BLE001 — unreadable or undecodable: we cannot prove it is safe
        return None
    return note_confidentiality(note)


def confidentiality(root: Path, rel: str) -> bool | None:
    """Is this vault-relative reference confidential? True, False, or None for "could not tell".

    The floor first: a kit config that cannot be read or parsed is None for every path, and
    a folder or path rule it declares is True whatever the note says (a note may raise its level,
    never lower it). Then the note's own frontmatter (`own_confidentiality`).

    A reference to no file is False: there is nothing to hide, and callers that must treat an
    unresolvable reference as the worst case (the bridge) check that before calling. A file we
    cannot read or decode is None. So is one we cannot even stat: under a chmod-000 folder,
    `Path.is_file()` raises PermissionError up to Python 3.13 and returns False on 3.14, a
    traceback on one and "not confidential" on the other, so the stat is made here and judged.
    """
    floor = confidential_floor(root, rel)
    if floor is not False:
        return floor
    return own_confidentiality(root, rel)


def is_confidential(root: Path, rel: str) -> bool:
    """`confidentiality` as a reader needs it: anything but a proven "no" hides the reference."""
    return confidentiality(root, rel) is not False


def note_confidential_in(root: Path, note: Note) -> bool:
    """`note_confidential` for a note parsed from `root`, with the vault's floors applied."""
    return confidential_floor(root, note.rel) is not False or note_confidential(note)


def _folder_exists(root: Path, rel: str) -> bool:
    """Is there a folder at `rel`, matched as the predicate matches (case and Unicode form aside)?"""
    base = Path(root)
    for seg in rel.split("/"):
        want = _match_form(seg)
        try:
            with os.scandir(base) as it:
                hit = next((e.name for e in it if _match_form(e.name) == want and e.is_dir()), None)
        except OSError:
            return False
        if hit is None:
            return False
        base = base / hit
    return True


def check_confidentiality(root: Path) -> Report:
    """`validate`'s view of the floors: a broken config, and notes that claim less than their floor.

    A note inside a floor whose own `sensitivity` says something else stays confidential; the
    warning is there so the label in the note does not mislead the person reading it. Only the
    declared folders and path rules raise that warning: a note outside the open folders (#126) is
    confidential by default, and warning about every labelled one would bury the rest. An open
    folder that does not exist is a warning too, and so is an old `.kit/config.yml` that the new
    file overrides (#135): its floors are not the ones in force. A config only at the old place is
    an error, as a broken one is.
    """
    root = Path(root)
    rep = Report()
    notice = config_notice(root)
    if notice:
        rep.warnings.append(notice)
    cfg = config_rel(root)
    try:
        policy = confidentiality_policy(root)
    except PolicyConfigError as exc:
        rep.errors.append(f"{exc} — until this is fixed every reader treats every note as confidential")
        return rep
    if not policy.declares_anything:
        return rep
    for folder in policy.declared_open_folders:
        if not _folder_exists(root, folder):
            rep.warnings.append(f"{cfg}: open folder {folder!r} does not exist in the vault — check its "
                                "spelling (it opens nothing until it does)")
    if policy.declared_paths:
        # A rule that matches nothing is most often a misspelling, and it hides nothing. Every
        # file, not only notes: path rules exist for CSVs and attachments.
        unmatched = {p: ConfidentialityPolicy.build(paths=[p]) for p in policy.declared_paths}
        for dirpath, dirnames, filenames in os.walk(root):
            if Path(dirpath) == root:
                dirnames[:] = [d for d in dirnames if d != ".git"]
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            for name in filenames:
                rel = name if rel_dir == "." else f"{rel_dir}/{name}"
                for p in [p for p, one in unmatched.items() if one.covers(rel)]:
                    del unmatched[p]
            if not unmatched:
                break
        for p in unmatched:
            rep.warnings.append(f"{cfg}: path rule {p!r} matches no file in the vault — check its spelling "
                                "(it hides nothing until a file matches)")
    for note in load_vault(root):
        rep.checked += 1
        if not policy.covers(note.rel) or not note.frontmatter:
            continue
        own = note.frontmatter.get("sensitivity")
        if own is None or str(own).strip() == "":
            continue
        if str(own).strip().lower() != CONFIDENTIAL:
            rep.warnings.append(f"{note.rel}: `sensitivity: {own}` inside a folder or path `{cfg}` declares "
                                "confidential; the note stays confidential (a note may raise its level, never lower it)")
    return rep


def slugify(text: str, max_len: int = 60) -> str:
    s = re.sub(r"\(example\)", "", text, flags=re.I).strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:max_len].rstrip("-") or "note"


def append_log(root: Path, message: str, kind: str = "Update", today: datetime.date | None = None) -> Path | None:
    """Append an entry to the OKF log.md under today's heading (newest first).

    Returns None when log.md is there but cannot be decoded, having written nothing. Callers must
    report that: this is the last step of tools that have already created a note, and raising here
    left the vault changed while the tool reported failure. Rewriting a log we cannot read is the
    one thing worse than skipping the entry — it would throw away the user's history.
    """
    root = Path(root)
    log = root / "log.md"
    today = (today or datetime.date.today()).isoformat()
    entry = f"* **{kind}**: {message}"
    if not log.exists():
        log.write_text(f"# Vault Update Log\n\n## {today}\n{entry}\n", encoding="utf-8", newline="\n")
        return log
    text = read_text(log)
    if text is None:
        return None
    lines = text.splitlines()
    heading = f"## {today}"
    if heading in lines:
        lines.insert(lines.index(heading) + 1, entry)
    else:
        insert_at = 1
        if lines and lines[0].startswith("# "):
            insert_at = 2 if len(lines) > 1 and lines[1].strip() == "" else 1
        # the log is newest first, and a back-dated entry (filing last week's minutes) belongs at
        # its date, not on top: go in above the first older heading, or after every existing one.
        headings = [i for i, l in enumerate(lines) if LOG_HEADING.match(l)]
        older = next((i for i in headings if lines[i][3:].strip() < today), None)
        if older is not None:
            insert_at = older
        elif headings:
            insert_at = len(lines)
        block = [heading, entry, ""]
        if insert_at == len(lines) and lines and lines[-1].strip():
            block.insert(0, "")
        lines[insert_at:insert_at] = block
    log.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    return log
