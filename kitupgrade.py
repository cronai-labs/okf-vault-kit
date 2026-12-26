"""kitupgrade — bring a vault to the formats this kit works on, as one step that can be undone (#141).

A migration computes what it would change and touches nothing: a list of files with their content
before and after. `apply` then makes those changes as one transaction:

  1. the content of every file before and after goes to `.kit/upgrade/<id>/`
  2. the lock file gets an `upgrading` key: from here on every command and bridge refuses the vault
  3. folders are renamed, if the plan has any (#113), after git's own rules know both names; then each file is compared with
     what the plan saw, written beside itself and renamed into place; deletions come last, so a config is never missing
     while its new place is still empty
  4. the lock file is replaced by its final text, without that key: the one step that completes it

An error on the way puts everything back. A run that was killed leaves the key in place, and the next
`kit.py upgrade --apply` puts the vault back from the saved content and starts again. Nothing else ever
repairs a vault: reading one writes nothing (#146).

The kit's own notes in a vault (templates, system notes, views) are brought up to date the same way, by
comparing three versions: what the kit last wrote, what is there now, and what this kit ships.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import kitgraph
import kitlib

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "vault"
DATA_REL = ".kit/upgrade"
RECORD = "record.json"
# In the lock file while an upgrade runs. Kit 0.4.0 does not know the `upgrading` key, but it refuses a schema
# number it does not know, and so stays away from a half upgraded vault as well.
BUSY_SCHEMA = 999_999
# What git leaves out or encrypts. Where folders are renamed, these know both names before the first rename and as long as
# a folder can have either: git and the tools that commit by themselves do not know that a run is under way.
GIT_FILES = (".gitignore", ".gitattributes")
TEMPORARY = ".okf-kit-tmp-"
_ID = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{8}")


class Refused(Exception):
    """The vault is as it was, and why. The message is for the user's own terminal."""


@dataclass(frozen=True)
class State:
    """One file: its bytes and permission bits, or `data` None when there is no such file."""
    data: bytes | None = None
    mode: int = 0o644


ABSENT = State()


@dataclass(frozen=True)
class Change:
    rel: str
    before: State
    after: State


@dataclass
class Step:
    """What one migration does to this vault. `lines` are (done, to do) wordings."""
    id: str
    changes: list[Change] = field(default_factory=list)
    lines: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Plan:
    steps: list[Step]
    schema: int                      # the number the lock file gets
    lock_before: State
    files: dict[str, str] | None = None      # what the kit's own files are recorded as; None: as before
    # Folders at the vault's root to rename, (now, then), before any file is changed: `changes` name files by
    # their place afterwards. Renamed, not copied, so what is in them needs no saving and keeps later edits.
    moves: list[tuple[str, str]] = field(default_factory=list)

    @property
    def changes(self) -> list[Change]:
        """One change per file: two migrations may touch the same one, the second on what the first left."""
        merged: dict[str, Change] = {}
        for c in (c for s in self.steps for c in s.changes):
            first = merged.get(c.rel)
            merged[c.rel] = Change(c.rel, first.before if first else c.before, c.after)
        return [c for c in merged.values() if c.before.data != c.after.data]


class Names(dict[str, str]):
    """The folders to rename, {now: then}. Found in any spelling of upper and lower case where the disk does so too."""

    def __init__(self, moves, root: Path | None = None):
        super().__init__(moves)
        self.anycase = root is not None and any(old.swapcase() != old and (root / old.swapcase()).is_dir() for old in self)
        self._folded = {k.casefold(): v for k, v in self.items()}

    def __missing__(self, name: str) -> str:
        if self.anycase:
            return self._folded[name.casefold()]
        raise KeyError(name)

    def __contains__(self, name: object) -> bool:
        return super().__contains__(name) or (self.anycase and isinstance(name, str) and name.casefold() in self._folded)

    def then(self, rel: str) -> str:
        """What a file or folder of the vault is called after the renames."""
        top, sep, rest = rel.partition("/")
        return (self[top] if top in self else top) + sep + rest      # noqa: SIM401 (`get` knows one spelling only)


def shown(root: Path, rel: str, moves: list[tuple[str, str]], show: bool = False) -> str | None:
    """`rel` for a message, or None when it is the name of a confidential file and `show` is off. While folders are
    being renamed the file and the rule for it may have different names, so it is judged by both."""
    if show or not moves or rel in (kitlib.CONFIG_REL, kitlib.LOCK_REL, *GIT_FILES):      # without renames only the kit's own files are touched
        return rel
    top, sep, rest = rel.partition("/")
    also = {**dict(moves), **{new: old for old, new in moves}}
    both = [rel, *([also[top] + sep + rest] if sep and top in also else [])]
    if any(kitlib.confidential_floor(root, r) is not False for r in both):
        return None
    there = next((r for r in both if (root / r).is_file()), None)
    if there is None:
        return None if rel.endswith(".md") else rel      # what it said about itself is gone with it
    return rel if kitlib.own_confidentiality(root, there) is False else None


def shown_findings(root: Path, findings: list[str], moves: list[tuple[str, str]], show: bool = False) -> list[str]:
    """What `validate` found, each starting with its file; the ones about a confidential file, or none that is known, as a number."""
    if show or not moves:
        return findings
    also = {new: old for old, new in moves}

    def file_of(finding: str) -> str | None:
        ends = [m.start() for m in re.finditer(":", finding)]
        for rel in (finding[:end] for end in ends):
            top, sep, rest = rel.partition("/")
            if (root / rel).is_file() or (sep and top in also and (root / (also[top] + sep + rest)).is_file()):
                return rel
        return None
    out = [f for f in findings if (rel := file_of(f)) and shown(root, rel, moves) is not None]
    return [*out, *([f"{len(findings) - len(out)} more, in confidential files (--show-confidential shows them)"] if len(out) < len(findings) else [])]


def listed(names: list[str | None]) -> str:
    """Names for a message, the confidential ones (None) as a number."""
    open_, hidden = [n for n in names if n is not None], sum(n is None for n in names)
    return _some([*open_, *([f"{hidden} confidential file(s), which --show-confidential names"] if hidden else [])])


class View:
    """The vault as it will be once the steps so far are done. A migration reads through this."""

    def __init__(self, root: Path):
        self.root, self.pending = root, {}

    def read(self, rel: str) -> State:
        return self.pending[rel] if rel in self.pending else read_state(self.root, rel)

    def take(self, step: Step | None) -> Step | None:
        for c in step.changes if step else ():
            self.pending[c.rel] = c.after
        return step


# ---------------------------------------------------------------- files

def _path(root: Path, rel: str) -> Path:
    """The file `rel` names, refused when it would leave the vault or go through a link: a rename onto a
    link replaces the link, and a linked folder is somewhere else. The records are files too, so what
    they name is checked like anything else."""
    parts = PurePosixPath(rel).parts
    if not parts or rel.startswith("/") or "\\" in rel or (":" in parts[0] if os.name == "nt" else re.match("[A-Za-z]:", parts[0])) or ".." in parts:
        raise Refused(f"{rel!r} is not a path inside the vault")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise Refused(f"{path.relative_to(root).as_posix()} is a link; replace it with what it points to first")
    return path


def read_state(root: Path, rel: str) -> State:
    path = _path(root, rel)
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f"{rel} is not a regular file")
    return State(path.read_bytes(), st.st_mode & 0o777)


def _write(path: Path, data: bytes, mode: int, folder: Path | None = None) -> None:
    """In `folder`, or beside the target, and renamed into place: a reader sees the old file or the new one."""
    fd, tmp = tempfile.mkstemp(prefix=TEMPORARY, dir=folder or path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def put(root: Path, rel: str, state: State) -> None:
    """Make the file what `state` says. The only function that changes a file of the vault itself."""
    _place(root, rel, state)


def _place(root: Path, rel: str, state: State) -> None:
    path = _path(root, rel)
    if os.name == "nt" and path.exists():
        os.chmod(path, stat.S_IWRITE)          # Windows neither replaces nor deletes a read-only file
    if state.data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not beside the file: one left by a run that was killed there would hold a note's text under a name no rule knows.
    ours = root / DATA_REL
    _write(path, state.data, state.mode, ours if ours.is_dir() else None)


@contextlib.contextmanager
def _only_one(root: Path) -> Iterator[None]:
    """One upgrade at a time on this machine. The operating system lets go of the lock when the process
    ends, however it ends, so a run that was killed is told from one that is still going."""
    folder = _path(root, DATA_REL)
    folder.mkdir(parents=True, exist_ok=True)
    # What is saved here is vault content, and a vault from before #132 does not ignore `.kit/`.
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    with (folder / "run.lock").open("a+b") as fh:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Refused("another upgrade of this vault is running") from exc
        try:
            for left in folder.glob(f"{TEMPORARY}*"):         # of a run that was killed
                left.unlink(missing_ok=True)
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


# ---------------------------------------------------------------- the record of a run

def _pack(s: State) -> dict[str, Any]:
    return {"mode": s.mode, "data": None if s.data is None else base64.b64encode(s.data).decode("ascii")}


def _unpack(d: dict[str, Any]) -> State:
    return ABSENT if d["data"] is None else State(base64.b64decode(d["data"]), int(d["mode"]) & 0o777)


@dataclass
class Record:
    id: str
    changes: list[Change]
    lock_before: State
    lock_after: State
    new_folders: list[str]
    moves: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)      # what an undo has to tell the user; not saved
    show: bool = False                                  # name confidential files in messages; not saved

    def folder(self, root: Path) -> Path:
        return _path(root, f"{DATA_REL}/{self.id}")

    def named(self, root: Path, rels: list[str]) -> str:
        return listed([shown(root, rel, self.moves, self.show) for rel in rels])

    def save(self, root: Path) -> None:
        folder = self.folder(root)
        folder.mkdir()
        _write(folder / RECORD, json.dumps({
            "id": self.id, "new_folders": self.new_folders, "moves": self.moves,
            "lock": {"before": _pack(self.lock_before), "after": _pack(self.lock_after)},
            "changes": [{"rel": c.rel, "before": _pack(c.before), "after": _pack(c.after)} for c in self.changes],
        }, indent=1).encode("utf-8"), 0o600)

    @staticmethod
    def load(root: Path, run: Any) -> Record:
        if not isinstance(run, str) or not _ID.fullmatch(run):
            raise Refused(f"{kitlib.LOCK_REL} names no upgrade this kit made; restore the vault from git")
        try:
            d = json.loads(_path(root, f"{DATA_REL}/{run}/{RECORD}").read_text(encoding="utf-8"))
            return Record(run, [Change(c["rel"], _unpack(c["before"]), _unpack(c["after"])) for c in d["changes"]],
                          _unpack(d["lock"]["before"]), _unpack(d["lock"]["after"]), list(d["new_folders"]),
                          [(str(a), str(b)) for a, b in d.get("moves", [])])
        except FileNotFoundError as exc:
            raise Refused(f"what the vault was before upgrade {run} is not on this machine; do this on the machine that ran "
                          "it, or restore the vault from git") from exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Refused(f"the record of upgrade {run} cannot be read ({exc.__class__.__name__}); restore the vault from git") from exc


def _lock_data(state: State) -> dict[str, Any]:
    try:
        data = {} if state.data is None else json.loads(state.data.decode("utf-8-sig"))
    except ValueError as exc:
        raise Refused(f"{kitlib.LOCK_REL} cannot be read; restore it from git") from exc
    return data if isinstance(data, dict) else {}


def _lock_state(data: dict[str, Any], mode: int) -> State:
    return State((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), mode)


# ---------------------------------------------------------------- the transaction

def _is_there(root: Path, rel: str) -> bool:
    return kitlib._present(_path(root, rel))


def rename(root: Path, old: str, new: str) -> None:
    """Rename a folder of the vault; the other function that changes one. Never onto something."""
    if _is_there(root, new):
        raise Refused(f"{new} is there already, so {old} cannot be renamed to it; move it away and run this again")
    os.rename(_path(root, old), _path(root, new))


def _renamed(root: Path, moves: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Which of these renames have happened, by looking."""
    done = []
    for old, new in moves:
        was, now = _is_there(root, old), _is_there(root, new)
        if was and now:
            raise Refused(f"both {old} and {new} are there; something made one of them since the upgrade started. Move what is in "
                          f"the newer one away and run this again")
        if now:
            done.append((old, new))
    return done


def _where(root: Path, moves: list[tuple[str, str]]) -> Callable[[str], str]:
    """Where a file named by its place after the renames is now: a folder may not have been renamed yet, or
    be back under its old name, and someone else may have done that. So each one is looked at."""
    old_names = {new: old for old, new in moves if not _is_there(root, new)}

    def where(rel: str) -> str:
        top, sep, rest = rel.partition("/")
        return old_names.get(top, top) + sep + rest if sep else rel
    return where


def _some(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _restore(root: Path, rec: Record, changes: list[Change], force: bool = False,
             rules: Callable[[list[tuple[str, str]]], list[Change]] | None = None) -> list[str]:
    """Put `changes` back to what they were, then the folders, and the lock file last. Returns what --force moved aside.

    Judged by what is there, file by file, not by how far the run got: something else may have renamed or
    deleted a folder since. A file that is neither what the run found nor what it wrote was edited: refused
    before anything is touched, unless `force`, which keeps the edited file in the record's folder.

    git's rules are not put back where folders are renamed: they keep both names. `rules` gets the renames to come, as
    (now, then), and returns what these files lack for them, which may have been edited since the run was stopped."""
    moved = _renamed(root, rec.moves)
    changes = [c for c in changes if not (rec.moves and c.rel in GIT_FILES)]
    where = _where(root, rec.moves)
    now = {c.rel: read_state(root, where(c.rel)) for c in changes}
    edited = [c for c in changes if now[c.rel].data not in (c.before.data, c.after.data)]
    if edited and not force:
        raise Refused(f"{rec.named(root, [where(c.rel) for c in edited])} changed since the upgrade started; look at it, then add --force to "
                      f"put back the version from before (yours is kept in {DATA_REL}/{rec.id}/)")
    git = rules([(new, old) for old, new in moved]) if rules and moved else []
    kept = _keep(root, rec, [(where(c.rel), now[c.rel]) for c in edited])
    _config_note(rec, edited)
    for c in git:
        if c.before.data != c.after.data:
            put(root, c.rel, c.after)
    # What was there comes back before what was new goes, for the same reason as in `_run`.
    for c in sorted(changes, key=lambda c: c.before.data is None):
        if now[c.rel].data != c.before.data:
            put(root, where(c.rel), c.before)
    for rel in sorted(rec.new_folders, key=len, reverse=True):
        with contextlib.suppress(OSError):
            _path(root, rel).rmdir()
    for old, new in reversed(moved):
        rename(root, new, old)
    for old, _new in rec.moves:
        if not _is_there(root, old):
            _path(root, old).mkdir()
            rec.notes.append(f"{old} was gone; it is there again, empty")
    put(root, kitlib.LOCK_REL, rec.lock_before)
    if not kept:
        _forget(root, rec)
    return kept


def _config_note(rec: Record, edited: list[Change]) -> None:
    if rec.moves and any(c.rel == kitlib.CONFIG_REL for c in edited):
        rec.notes.append(f"{kitlib.CONFIG_REL} is the one from before again: a confidentiality rule you added since is only in the kept "
                         "version, so what it covers is open until you add it again")


def _keep(root: Path, rec: Record, edited: list[tuple[str, State]]) -> list[str]:
    """Save edited files in the record's folder. Named by what is in them, so a second try never writes over another one."""
    kept = []
    for name, now in edited:
        if now.data is not None:
            folder = f"{DATA_REL}/{rec.id}"
            rel = f"{folder}/edited-{hashlib.sha256(now.data).hexdigest()[:12]}-{PurePosixPath(name).name[-50:]}"
            put(root, rel, now)
            kept.append(f"{name} as {rel}" if shown(root, name, rec.moves, rec.show) else f"a confidential file in {folder}/")
    return kept


def _forget(root: Path, rec: Record) -> None:
    """Remove the record of a run, unless it holds a file someone edited, also one an earlier try put there."""
    with contextlib.suppress(OSError, Refused):
        if any(rec.folder(root).glob("edited-*")):
            rec.notes.append(f"edited files from an earlier try are kept in {DATA_REL}/{rec.id}/")
        else:
            shutil.rmtree(rec.folder(root))


def _run(root: Path, changes: list[Change], lock_before: State, lock_after: Callable[[str], State],
         moves: list[tuple[str, str]] | None = None) -> Record:
    """The transaction (module docstring). `lock_after` gets the run's id."""
    run = f"{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
    moves = moves or []
    if _renamed(root, moves):
        raise Refused("a folder was renamed while this ran; nothing was written. Run it again")
    back = {new: old for old, new in moves}
    for c in [*changes, Change(kitlib.LOCK_REL, lock_before, ABSENT)]:
        top, sep, rest = c.rel.partition("/")
        if read_state(root, back.get(top, top) + sep + rest).data != c.before.data:
            raise Refused(f"{listed([shown(root, c.rel, moves)])} changed while this ran; nothing was written. Run it again")
    folders = {p.as_posix() for c in changes if c.after.data is not None for p in PurePosixPath(c.rel).parents
               if p.as_posix() != "." and p.parts[0] not in back and not (root / p).exists()}
    rec = Record(run, changes, lock_before, lock_after(run), sorted(folders), moves)
    rec.save(root)
    done: list[Change] = []
    try:
        put(root, kitlib.LOCK_REL, _lock_state({**_lock_data(lock_before), "schema": BUSY_SCHEMA, "upgrading": run}, lock_before.mode))
        first = [c for c in changes if moves and c.rel in GIT_FILES]

        def write(these: list[Change]) -> None:
            for c in sorted(these, key=lambda c: c.after.data is None):
                if read_state(root, c.rel).data != c.before.data:
                    raise Refused(f"{rec.named(root, [c.rel])} changed while this ran; the vault is as it was. Run it again")
                done.append(c)
                put(root, c.rel, c.after)
        write(first)
        for old, new in moves:
            rename(root, old, new)
        write([c for c in changes if c not in first])
        put(root, kitlib.LOCK_REL, rec.lock_after)
    except BaseException as exc:
        try:
            _restore(root, rec, done)
        except (OSError, Refused) as again:
            raise Refused(f"it failed ({_why(exc)}) and the vault could not be put back ({_why(again)}); every command refuses it "
                          "until `kit.py upgrade --apply` has put it back") from exc
        if isinstance(exc, OSError):
            raise Refused(f"it failed ({_why(exc)}); the vault is as it was") from exc
        raise
    return rec


def _why(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, Refused) else getattr(exc, "strerror", None) or exc.__class__.__name__


def apply(root: Path, plan: Plan) -> Record:
    root = Path(root).resolve()

    def final(run: str) -> State:
        old = _lock_data(plan.lock_before)
        ran = [*(old.get("migrations") or []), *(s.id for s in plan.steps)]
        files = {} if plan.files is None else {"files": dict(sorted(plan.files.items()))}
        return _lock_state({**old, "schema": plan.schema, "kit": kitlib.KIT_VERSION, "migrations": list(dict.fromkeys(ran)),
                            **files, "upgrade": run}, plan.lock_before.mode)
    with _only_one(root):
        return _run(root, plan.changes, plan.lock_before, final, plan.moves)


def recover(root: Path, force: bool = False, show: bool = False,
            rules: Callable[[list[tuple[str, str]]], list[Change]] | None = None) -> tuple[Record, list[str]]:
    """Put a vault whose upgrade did not finish back to what it was before it. (its record, what --force moved aside)"""
    root = Path(root).resolve()
    with _only_one(root):
        rec = Record.load(root, _lock_data(read_state(root, kitlib.LOCK_REL)).get("upgrading"))
        rec.show = show
        return rec, _restore(root, rec, rec.changes, force, rules)


def last(root: Path) -> Record | None:
    """The last upgrade of this vault that has not been undone."""
    root = Path(root).resolve()
    run = _lock_data(read_state(root, kitlib.LOCK_REL)).get("upgrade")
    return None if run is None else Record.load(root, run)


def rollback(root: Path, rec: Record, force: bool = False,
             revise: Callable[[Change, bytes], bytes | None] | None = None,
             guard: Callable[[list[tuple[str, str]]], list[Change]] | None = None, dry: bool = False) -> list[str]:
    """Undo a finished upgrade: the same transaction, the other way round. `dry` stops before the first write.

    With folders to rename back, `guard` gets them as (now, then), refuses what would no longer be protected and
    returns the changes to git's rules, which are never put back to what they were: they keep both names.

    A file edited since is refused without `force`, which puts the old version back and keeps the edited one.
    Before that, `revise` (for a change that only rewrote paths) may take the change out of the edited text."""
    root = Path(root).resolve()
    with _only_one(root):
        where = _where(root, rec.moves)
        _renamed(root, rec.moves)
        now = {rel: read_state(root, where(rel)) for rel in [*(c.rel for c in rec.changes), kitlib.LOCK_REL]}
        changes = [c for c in rec.changes if not (rec.moves and c.rel in GIT_FILES)]
        then = {c.rel: c.before for c in changes}
        edited, mine = [], []
        for c in changes:
            data = now[c.rel].data
            # A `.kit-new` that is gone was merged and deleted, as asked: no edit to lose.
            if data == c.after.data or (c.rel.endswith(NEW_SUFFIX) and data is None):
                continue
            if revise and data is None:
                then[c.rel] = ABSENT                     # deleted since, and stays so
            elif revise and data is not None and (new := revise(c, data)) is not None:
                then[c.rel] = State(new, now[c.rel].mode)
                mine.append(where(c.rel))
            else:
                edited.append(c)
        rec.notes += [f"your changes stay in {rec.named(root, mine)}"] if mine else []
        names = [c.rel for c in edited] + ([kitlib.LOCK_REL] if now[kitlib.LOCK_REL].data != rec.lock_after.data else [])
        if names and not force:
            raise Refused(f"{rec.named(root, names)} changed since that upgrade, and undoing it would lose the change; add --force to undo "
                          f"it anyway (your version is kept in {DATA_REL}/{rec.id}/)")
        _config_note(rec, edited)
        was = {new: old for old, new in rec.moves}
        # A folder that is gone, or has its old name again, is not in the way of the others.
        back_again = [(new, old) for old, new in rec.moves if _is_there(root, new)]
        rec.notes += [f"{new} is not there any more, so it was not renamed back" for old, new in rec.moves
                      if not _is_there(root, new) and not _is_there(root, old)]

        def before(rel: str) -> str:
            top, sep, rest = rel.partition("/")
            return was.get(top, top) + sep + rest if sep else rel
        git = guard(back_again) if guard and rec.moves else []
        if dry:
            return []
        kept = _keep(root, rec, [(c.rel, now[c.rel]) for c in edited])
        back = _run(root, [*(c for c in git if c.before.data != c.after.data),
                           *(Change(before(c.rel), now[c.rel], then[c.rel]) for c in changes if now[c.rel].data != then[c.rel].data)],
                    now[kitlib.LOCK_REL], lambda _run: rec.lock_before, back_again)
        for rel in sorted(rec.new_folders, key=len, reverse=True):
            with contextlib.suppress(OSError):
                _path(root, rel).rmdir()
        _forget(root, back)
        if not kept:
            _forget(root, rec)
        return kept


# ---------------------------------------------------------------- migrations

# The two rules the vault .gitignore `init` wrote before #135 held for the config (#54), the comment
# between them, and the one rule that replaces them now that `.kit/` is machine state only.
OLD_KIT_RULE, OLD_KEEP_RULE, NEW_KIT_RULE = ".kit/*", f"!{kitlib.LEGACY_CONFIG_REL}", ".kit/"
OLD_KEEP_COMMENT = "# except the kit config: confidential folders, path rules and open folders must reach every clone"
SET_ASIDE = f"{kitlib.LEGACY_CONFIG_REL}.migrated"


def migrated_gitignore(text: str) -> str | None:
    """The vault .gitignore with init's old `.kit/*` + `!.kit/config.yml` block as a plain `.kit/`,
    or None when it holds no such block. Only those lines (and init's comment between them) change;
    every other line, and every line ending, stays as it is."""
    lines = text.splitlines(keepends=True)
    bare = [ln.rstrip("\r\n") for ln in lines]
    if OLD_KIT_RULE not in bare or OLD_KEEP_RULE not in bare:
        return None
    out = []
    for i, (ln, b) in enumerate(zip(lines, bare, strict=True)):
        if b == OLD_KIT_RULE:
            out.append(NEW_KIT_RULE + ln[len(b):])
        elif b == OLD_KEEP_RULE or (b == OLD_KEEP_COMMENT and i + 1 < len(bare) and bare[i + 1] == OLD_KEEP_RULE):
            continue
        else:
            out.append(ln)
    return "".join(out)


def config_move(view: View, force: bool = False) -> Step | None:
    """#135: the kit config from `.kit/config.yml` to the vault root, its bytes unchanged.

    With both there, the new one is in force: refused unless `force`, which sets the old one aside. An
    old file with the same bytes as the new one is what an interrupted move of an earlier kit left.
    `notes` says what is left to do by hand.
    """
    root, new_rel, old_rel = view.root, kitlib.CONFIG_REL, kitlib.LEGACY_CONFIG_REL
    step = Step("config-at-the-root")
    if kitlib._present(root / old_rel):
        if (root / old_rel).is_symlink() or not (root / old_rel).is_file():
            raise Refused(f"{old_rel} is a link or not a regular file; move it to {new_rel} by hand")
        old = read_state(root, old_rel)
        same = (root / new_rel).is_file() and not (root / new_rel).is_symlink() and (root / new_rel).read_bytes() == old.data
        if not kitlib._present(root / new_rel):
            step.changes.append(Change(new_rel, ABSENT, old))
            text = f"{old_rel} to {new_rel}, its bytes unchanged"
            step.lines.append((f"moved {text}", f"would move {text}"))
        elif same:
            text = f"{old_rel}: it holds the same bytes as {new_rel} (an earlier migrate stopped before removing it)"
            step.lines.append((f"removed {text}", f"would remove {text}"))
        elif not force:
            raise Refused(f"both {new_rel} and {old_rel} exist; {new_rel} is in force and the old file is ignored. Compare them, "
                          f"then remove {old_rel}, or run `{kitlib.CONFIG_MIGRATE} --force` to set it aside as {SET_ASIDE}")
        elif kitlib._present(root / SET_ASIDE):
            raise Refused(f"{SET_ASIDE} exists already; move it away first, it is not written over")
        else:
            step.changes.append(Change(SET_ASIDE, ABSENT, old))
            text = f"{old_rel} as {SET_ASIDE}, not deleted: {new_rel} is in force; delete it once you no longer need it"
            step.lines.append((f"set aside {text}", f"would set aside {text}"))
        step.changes.append(Change(old_rel, old, ABSENT))
    _old_rules(root, step)
    return step if step.changes or step.notes else None


def _old_rules(root: Path, step: Step) -> None:
    gi = root / ".gitignore"
    try:
        text = gi.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return
    # Any rule that re-includes the old file, in whatever shape; only init's exact block is rewritten.
    keep = [b.strip() for b in text.splitlines()
            if b.strip().startswith("!") and b.strip().rstrip("/").endswith(kitlib.LEGACY_CONFIG_REL)]
    if not keep:
        return
    by_hand = (f"replace {' and '.join(f'`{k}`' for k in keep)} and the rule above it that ignores what is in "
               f".kit/ with one `{NEW_KIT_RULE}` by hand")
    if gi.is_symlink():
        step.notes.append(f"kept .gitignore: it is a link, which a write would replace with a file; {by_hand}")
        return
    before = read_state(root, ".gitignore")
    try:
        new = migrated_gitignore((before.data or b"").decode("utf-8"))
    except UnicodeDecodeError:
        step.notes.append(f"kept .gitignore: it cannot be read as UTF-8; {by_hand}")
        return
    if new is None:
        step.notes.append(f"kept .gitignore: its rules for .kit/ are not the block `init` wrote; {by_hand}")
        return
    step.changes.append(Change(".gitignore", before, State(new.encode("utf-8"), before.mode)))
    text = f".gitignore: `{OLD_KIT_RULE}` and `{OLD_KEEP_RULE}` become `{NEW_KIT_RULE}`, the rest is unchanged"
    step.lines.append((f"updated {text}", f"would update {text}"))


# Written from code, not shipped as `vault/.gitignore`: `copytree` overwrites what it copies, so a
# template file would replace a user's own .gitignore under `init --force`, and the repository's
# root .gitignore must stay the rule that ignores the checkout's generated paths (tests/test_release.py).
# The kit config is not in `.kit/` (#135), so `.kit/` is one rule: `.okf-vault-kit.yaml` at the root
# reaches every clone with the floors it declares, and doctor warns if a rule ignores it.
VAULT_GITIGNORE = """\
# per-machine kit state: graph, bridge audit log, proposals, agent settings
.kit/
# Obsidian window layout: changes with every window, conflicts across machines
.obsidian/workspace*.json
# Obsidian cache: rebuilt on each machine
.obsidian/cache
# plugin settings; some hold credentials (Local REST API's key) - re-include one with !.obsidian/plugins/<id>/data.json
.obsidian/plugins/*/data.json
"""


def gitignore(view: View, force: bool = False) -> Step | None:
    """#132: `.kit/` out of git. It holds the graph, the audit log and what `upgrade` saves, all of it vault
    content. A vault without a .gitignore gets the one `init` writes; an existing one gets that line only,
    since what else to ignore (a plugin's settings, say) is the user's choice, and `doctor` names it."""
    step = Step("gitignore-kit-state")
    if (view.root / ".gitignore").is_symlink():
        return None                      # not ours to replace; `config_move` and doctor say what is missing
    before = view.read(".gitignore")
    if before.data is None:
        step.changes.append(Change(".gitignore", ABSENT, State(VAULT_GITIGNORE.encode("utf-8"))))
        text = f".gitignore: keeps `{NEW_KIT_RULE}`, Obsidian's workspace and cache, and plugin settings out of git"
        step.lines.append((f"wrote {text}", f"would write {text}"))
        return step
    try:
        text = before.data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    rules = [ln.strip() for ln in text.splitlines()]
    if any(r.strip("/") == ".kit" for r in rules) or any(r.startswith("!") and ".kit" in r for r in rules):
        return None                      # there, or the user re-includes something in it on purpose
    eol = "\r\n" if "\r\n" in text else "\n"
    added = f"{'' if not text or text.endswith(chr(10)) else eol}# per-machine kit state, with copies of notes in it{eol}{NEW_KIT_RULE}{eol}"
    step.changes.append(Change(".gitignore", before, State((text + added).encode("utf-8"), before.mode)))
    line = f"`{NEW_KIT_RULE}` to .gitignore: it holds per-machine state with copies of notes in it"
    step.lines.append((f"added {line}", f"would add {line}"))
    return step


# In order, and never removed: a vault of any age upgrades straight to this kit. Each looks at the vault,
# not at the list of ids in the lock file, so a vault someone changed by hand is judged as it is.
MIGRATIONS: tuple[Callable[[View, bool], Step | None], ...] = (config_move, gitignore)


# ---------------------------------------------------------------- the kit's own files

# The files of the template vault that are the kit's, by the role of their folder. Everything else in it is
# a start for the user's own notes, or Obsidian's settings, which Obsidian rewrites itself.
OWN = (("templates", "*.md"), ("system", "*.md"), ("system", "ontology.yml"), ("home", "bases/*.base"))
OWN_AT_THE_ROOT = ("README.md", "context.jsonld")
# Written once, when it is not there, and the user's from then on: the inbox's rules are theirs to fill in, and a second
# version beside it would lie in the inbox like something to file.
ONCE = ("inbox/README.md",)
# Every version of these files a release up to 0.4.0 shipped, by `fingerprint`, oldest first. Those releases
# did not record what they wrote, so this is how an unedited file of theirs is known. It never grows: a later
# kit records its files. tests/test_managed_files.py builds it again from the release tags.
HISTORY = ROOT / "config" / "managed-history.json"
NEW_SUFFIX = ".kit-new"
_ACTOR = re.compile(rb"by: (human:[^\s,}`<>\"']+)")       # bytes: a handle may be `human:j\xc3\xb6rg`


def own_files(template: Path | None = None) -> list[str]:
    """The kit's own files, as the template vault names them."""
    template = template or TEMPLATE
    found = [p.relative_to(template).as_posix() for role, glob in OWN for p in (template / role).glob(glob)]
    return sorted(found + [rel for rel in OWN_AT_THE_ROOT + ONCE if (template / rel).is_file()])


def fingerprint(data: bytes) -> str:
    """What makes two copies of a kit file the same: not line endings, nor whose handle `init --actor` put in."""
    return hashlib.sha256(_ACTOR.sub(b"by: human:me", data.replace(b"\r\n", b"\n"))).hexdigest()


@functools.cache
def _history() -> dict[str, list[str]]:
    try:
        return json.loads(HISTORY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}                        # a wheel has neither the template nor this


# The template has the plain names, and every other set is written from it: 05-people, contacts. `people` is a word as well,
# so the template names a folder only in a form that is nothing else: with the slash after it, at the start of a path or
# after `../`, or alone in double quotes, as Obsidian's settings and searches have it. tests/test_managed_files.py holds it to that.
_FOLDER = re.compile(r"(?<![\w-])(?<![\w)*]/)(?:{0})(?=/)|(?<=\")(?:{0})(?=\"(?!\s*:))".format("|".join(kitlib.ROLES)))
_SIMPLE_NAME = re.compile(r"\w[\w.-]*")


def folder_names(paths: Any) -> dict[str, str]:
    """{role: this vault's folder}, from a layout, without those the template cannot be written for: in a name with a space or
    a folder below another one, its links would lead nowhere."""
    return {role: paths[role] for role in kitlib.ROLES if _SIMPLE_NAME.fullmatch(paths[role])}


def in_names(text: str, names: Any) -> str | None:
    """A path or a file of the template with a vault's folder names, or None when it names a folder `names` does not have."""
    if any(role not in names for role in _FOLDER.findall(text)):
        return None
    return _FOLDER.sub(lambda m: names[m.group(0)], text)


def _released(rel: str) -> list[str]:
    """The versions of an own file that releases up to 0.4.0 shipped. All of them had numbered folders."""
    return _history().get(in_names(rel, kitlib.ROLES) or rel, [])


def shipped(rel: str, names: dict[str, str], template: Path | None = None) -> tuple[str, bytes] | None:
    """(where a file of the template is in a vault with these names, what this kit ships there), or None."""
    data, place = ((template or TEMPLATE) / rel).read_bytes(), in_names(rel, names)
    try:
        text = in_names(data.decode("utf-8"), names)
    except UnicodeDecodeError:
        return None if place is None else (place, data)
    return None if place is None or text is None else (place, text.encode("utf-8"))


def record_files(root: Path) -> dict[str, str]:
    """What `init` records after it copied the template: each own file as this kit ships it to this vault. Recorded under
    the template's name for it, which stays when a folder is renamed."""
    names = folder_names(kitlib.vault_layout(root))
    return {rel: fingerprint(ship[1]) for rel in own_files() if (ship := shipped(rel, names)) and (Path(root) / ship[0]).is_file()}


def renamed_own_files(read: Callable[[str], State], recorded: dict[str, str] | None, was: Any,
                      then: Any) -> tuple[dict[str, bytes], dict[str, str]]:
    """For a rename of folders, from layout `was` to `then`: ({where an own file nobody edited is now: what it becomes}, what
    to record). So these files get the new names in their prose too, and the next upgrade still knows which were edited."""
    old, new = folder_names(was), folder_names(then)
    become, files = {}, dict(recorded or {})
    for rel in own_files() if TEMPLATE.is_dir() else ():
        before, after = shipped(rel, old), shipped(rel, new)
        if before is None or after is None:
            continue
        ours = fingerprint(before[1])
        known = files.get(rel) or (ours if ours in _released(rel) else None)
        now = read(before[0])
        if now.data is not None and fingerprint(now.data) == ours:
            handle = m.group(1) if (m := _ACTOR.search(now.data)) else b"human:me"
            become[before[0]] = _like(after[1], now.data, handle)
            known = ours
        if known == ours:
            files[rel] = fingerprint(after[1])
    return become, files


def _like(new: bytes, old: bytes | None, actor: bytes) -> bytes:
    """The kit's version with the vault's handle in it, and the line endings of the file it replaces."""
    new = new.replace(b"\r\n", b"\n").replace(b"by: human:me", b"by: " + actor)
    return new.replace(b"\n", b"\r\n") if old and b"\r\n" in old else new


def _judge(rel: str, now: State, new: str, recorded: str | None) -> str:
    """same | update | add | yours | deleted | both, for one file: what the kit last wrote, what is there, and
    what it would write. Without a record, a version an old release shipped counts as what the kit wrote."""
    shipped = _released(rel)
    if now.data is None:
        # Never written (it came after the vault's release), or thrown away: only the first is added.
        return "add" if recorded is None and (not shipped or shipped[0] == "") else "deleted"
    have = fingerprint(now.data)
    if have == new:
        return "same"
    if have == recorded or (recorded is None and have in shipped):
        return "update"
    changed_here = recorded != new if recorded is not None else set(shipped) - {""} != {new}
    return "both" if changed_here else "yours"


def own_files_step(view: View, recorded: dict[str, str] | None) -> tuple[Step | None, dict[str, str] | None]:
    """Bring the kit's own files up to date, three ways, and say what to record. Nothing of the user's is
    written over: what both sides changed gets the kit's version beside it."""
    if not TEMPLATE.is_dir():
        return None, recorded
    step = Step("own-files")
    names = folder_names(kitlib.vault_layout(view.root))
    states: dict[str, State] = {}
    ships_: dict[str, tuple[str, bytes]] = {}
    left = 0
    for rel in own_files():
        if (ship := shipped(rel, names)) is None:
            left += 1
            continue
        try:
            states[rel], ships_[rel] = view.read(ship[0]), ship
        except Refused as exc:
            step.notes.append(f"left alone: {exc}")
    if left:
        step.notes.append(f"{left} of the kit's own files are not updated: they name a folder that this vault calls by a name with a "
                          "space in it, or keeps in another folder")
    handles = [m.group(1) for s in states.values() if s.data and (m := _ACTOR.search(s.data)) and m.group(1) != b"human:me"]
    actor = max(sorted(set(handles)), key=handles.count) if handles else b"human:me"
    files = dict(recorded or {})
    said: dict[str, list[str]] = {}
    for rel, now in states.items():
        place, ships = ships_[rel]
        new = fingerprint(ships)
        verdict = "yours" if rel in ONCE and now.data is not None else _judge(rel, now, new, files.get(rel))
        after = State(_like(ships, now.data, actor), now.mode)
        if verdict in ("update", "add"):
            step.changes.append(Change(place, now, after))
        elif verdict == "both":
            beside = view.read(place + NEW_SUFFIX)
            if beside.data is not None and fingerprint(beside.data) not in (new, files.get(rel)):
                step.notes.append(f"left alone: {place}{NEW_SUFFIX} was edited; merge it into {place} and delete it, then upgrade again")
                continue
            step.changes.append(Change(place + NEW_SUFFIX, beside, after))
        said.setdefault(verdict, []).append(place)
        files[rel] = new
    for verdict, done, todo in (("update", "updated", "would update"), ("add", "added", "would add")):
        if rels := said.get(verdict):
            step.lines.append((f"{done} {len(rels)} of the kit's own files: {', '.join(rels)}", f"{todo} {len(rels)} of the kit's own files: {', '.join(rels)}"))
    if rels := said.get("both"):
        text = (f"{', '.join(r + NEW_SUFFIX for r in rels)}: you and the kit both changed {'these files' if len(rels) > 1 else 'this file'}; "
                f"yours stays, take over what you want and delete the {NEW_SUFFIX} file")
        step.lines.append((f"wrote {text}", f"would write {text}"))
    if files != (recorded or {}):
        text = f"the versions of {len(files)} kit files in {kitlib.LOCK_REL}, so that the next upgrade knows which of them you changed"
        step.lines.append((f"recorded {text}", f"would record {text}"))
    return (step if step.lines or step.notes else None), files


def own_files_state(root: Path) -> str:
    """doctor's row about the kit's own files: counts, no names. Never raises."""
    try:
        view = View(Path(root).resolve())
        step, _files = own_files_step(view, _lock_data(read_state(view.root, kitlib.LOCK_REL)).get("files"))
    except (Refused, OSError) as exc:
        return f"cannot check ({_why(exc)})"
    if step is None:
        return "ok — the kit's templates and system notes are up to date, or changed by you"
    if not step.lines:
        return "some left alone (`kit.py upgrade` says why)"
    return f"{len(step.changes)} to update, `kit.py upgrade` shows them" if step.changes else "ok — `kit.py upgrade` records their versions"


# ---------------------------------------------------------------- the result, judged before it is written

_TEXT = {".md", ".yml", ".yaml", ".json", ".jsonld", ".base"}


def _findings(root: Path) -> tuple[set[str], set[str]]:
    reports = [kitlib.validate_okf(root), kitlib.check_links(root), kitlib.check_confidentiality(root), kitlib.check_layout(root),
               kitgraph.check_ontology_file(root), kitgraph.ontology_report(kitgraph.build_graph(root))]
    return {e for r in reports for e in r.errors}, {w for r in reports for w in r.warnings}


def _copy_for_check(root: Path, to: Path) -> None:
    """The vault as `validate` sees it: text files and the lock file whole, every other as an empty one of its name."""
    for folder, names, files in os.walk(root):
        rel = Path(folder).relative_to(root)
        names[:] = [n for n in names if not (rel == Path(".") and n in (".git", ".kit"))]
        for n in [n for n in names if (Path(folder) / n).is_symlink()]:
            names.remove(n)
            files.append(n)
        (to / rel).mkdir(exist_ok=True)
        for n in files:
            src, dst = Path(folder) / n, to / rel / n
            with contextlib.suppress(OSError):          # one it cannot read is one `validate` reports on both sides
                if src.is_symlink():
                    inside = root in src.resolve().parents
                    dst.symlink_to(os.path.normpath(os.readlink(src)) if inside else src.resolve(), target_is_directory=src.is_dir())
                elif src.suffix.lower() in _TEXT or (rel / n).as_posix() == kitlib.LOCK_REL:
                    shutil.copyfile(src, dst)
                else:
                    dst.touch()
    with contextlib.suppress(OSError):
        old = (root / kitlib.LEGACY_CONFIG_REL).read_bytes()
        _write_new(to / kitlib.LEGACY_CONFIG_REL, old)


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _hidden(root: Path) -> set[str]:
    """The files the vault's config makes confidential whatever they say themselves."""
    out = set()
    for folder, _dirs, files in os.walk(root):
        for n in files:
            rel = (Path(folder) / n).relative_to(root).as_posix()
            if kitlib.confidential_floor(root, rel) is not False:
                out.add(rel)
    return out - {kitlib.CONFIG_REL, kitlib.LOCK_REL}


def check(root: Path, plan: Plan) -> tuple[list[str], list[str]]:
    """(errors, warnings) `validate` would report after this plan and does not report now.

    Made and judged in a private temporary folder: nothing of the vault is touched.
    """
    root = Path(root).resolve()
    if not plan.changes and not plan.moves:
        return [], []
    names = Names(plan.moves, root)
    with tempfile.TemporaryDirectory(prefix="okf-kit-") as tmp:
        stage = Path(tmp).resolve() / "vault"
        _copy_for_check(root, stage)
        # Both from the copy: a link to a file outside the vault leads nowhere from here, before and after.
        was_errors, was_warnings = _findings(stage)
        hidden = {names.then(rel) for rel in _hidden(stage)}
        for old, new in plan.moves:
            _path(stage, old).rename(_path(stage, new))
        for c in plan.changes:
            _place(stage, c.rel, c.after)
        _place(stage, kitlib.LOCK_REL, _lock_state({"schema": plan.schema}, 0o644))
        kitlib._POLICY_CACHE.pop(str(stage), None)
        if plan.moves and (differs := sorted(hidden ^ _hidden(stage))):
            raise Refused(f"{len(differs)} file(s) would be confidential before and not after, or the other way round, the first in "
                          f"{differs[0].partition('/')[0]}: a rule in {kitlib.CONFIG_REL} names a folder in a way the kit cannot follow. Nothing was written; rewrite that rule "
                          "so that it holds for both names, then run this again")
        errors, warnings = _findings(stage)
    if not names:
        return sorted(errors - was_errors), sorted(warnings - was_warnings)
    old = re.compile(rf"(?<![\w-])({'|'.join(re.escape(n) for n in names)})(?![\w-])", re.IGNORECASE if names.anycase else 0)

    def new(now: set[str], was: set[str]) -> list[str]:
        """Both sides with the new names: a plain one is also a word, which a message may hold before and after."""
        def renamed(finding: str) -> str:
            return old.sub(lambda m: names[m.group(1)], finding)
        known = {renamed(f) for f in was}
        return sorted(f for f in now if renamed(f) not in known)
    return new(errors, was_errors), new(warnings, was_warnings)


def _schema_after(root: Path, changes: list[Change]) -> int:
    """The schema the vault needs once these changes are made: its config may be one of them."""
    moved = next((c.after.data for c in changes if c.rel == kitlib.CONFIG_REL), None)
    if moved is None:
        return kitlib.schema_needed(root)
    with tempfile.TemporaryDirectory(prefix="okf-kit-") as tmp:
        (Path(tmp) / kitlib.CONFIG_REL).write_bytes(moved)
        return kitlib.schema_needed(Path(tmp))


def plan(root: Path, force: bool = False, only: Callable | None = None) -> Plan | None:
    """What this vault needs, or None when it needs nothing. Reads only. Raises Refused.

    `only` is one migration on its own, for `config migrate`; `force` is its --force: set an old config aside
    that the new one overrides.
    """
    root = Path(root).resolve()
    schema = kitlib.vault_schema(root)
    if schema.unknown:
        raise Refused(schema.error or "")
    lock = read_state(root, kitlib.LOCK_REL)
    view = View(root)
    steps = [s for m in ((only,) if only else MIGRATIONS) if (s := view.take(m(view, force))) is not None]
    files = None
    if only is None:
        recorded = _lock_data(lock).get("files")
        step, files = own_files_step(view, recorded if isinstance(recorded, dict) else None)
        steps += [step] if step else []
    needed = _schema_after(root, [c for s in steps for c in s.changes])
    number = max(needed, schema.number or 0) if schema.recorded else needed
    if not schema.recorded or number != schema.number:
        text = (f"{kitlib.LOCK_REL}: schema {number}, so a kit that does not know this vault's formats refuses it; keep it in git, "
                "and leave writing it to the kit")
        steps.append(Step("schema-number", lines=[(f"wrote {text}", f"would write {text}")]))
    return Plan(steps, number, lock, files) if any(s.lines or s.notes for s in steps) else None
