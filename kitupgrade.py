"""kitupgrade — bring a vault to the formats this kit works on, as one step that can be undone (#141).

A migration computes what it would change and touches nothing: a list of files with their content
before and after. `apply` then makes those changes as one transaction:

  1. the content of every file before and after goes to `.kit/upgrade/<id>/`
  2. the lock file gets an `upgrading` key: from here on every command and bridge refuses the vault
  3. each file is compared with what the plan saw, written beside itself and renamed into place;
     deletions come last, so a config is never missing while its new place is still empty
  4. the lock file is replaced by its final text, without that key: the one step that completes it

An error on the way puts everything back. A run that was killed leaves the key in place, and the next
`kit.py upgrade --apply` puts the vault back from the saved content and starts again. Nothing else ever
repairs a vault: reading one writes nothing (#146).

Standard library plus kitlib.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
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

import kitlib

DATA_REL = ".kit/upgrade"
RECORD = "record.json"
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

    @property
    def changes(self) -> list[Change]:
        return [c for s in self.steps for c in s.changes]


# ---------------------------------------------------------------- files

def _path(root: Path, rel: str) -> Path:
    """The file `rel` names, refused when it would leave the vault or go through a link: a rename onto a
    link replaces the link, and a linked folder is somewhere else. The records are files too, so what
    they name is checked like anything else."""
    parts = PurePosixPath(rel).parts
    if not parts or rel.startswith("/") or "\\" in rel or ":" in parts[0] or ".." in parts:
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


def _write(path: Path, data: bytes, mode: int) -> None:
    """Beside the target and renamed into place: a reader sees the old file or the new one."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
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
    """Make the file what `state` says. The only function here that changes a vault file."""
    path = _path(root, rel)
    if os.name == "nt" and path.exists():
        os.chmod(path, stat.S_IWRITE)          # Windows neither replaces nor deletes a read-only file
    if state.data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, state.data, state.mode)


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

    def folder(self, root: Path) -> Path:
        return _path(root, f"{DATA_REL}/{self.id}")

    def save(self, root: Path) -> None:
        folder = self.folder(root)
        folder.mkdir()
        _write(folder / RECORD, json.dumps({
            "id": self.id, "new_folders": self.new_folders,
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
                          _unpack(d["lock"]["before"]), _unpack(d["lock"]["after"]), list(d["new_folders"]))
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

def _restore(root: Path, rec: Record, changes: list[Change], force: bool = False) -> list[str]:
    """Put `changes` back to what they were, and the lock file last. Returns what --force moved aside.

    A file that is neither what the run found nor what it wrote was edited since: refused before
    anything is touched, unless `force`, which keeps the edited file in the record's folder."""
    edited = [c for c in changes if read_state(root, c.rel).data not in (c.before.data, c.after.data)]
    if edited and not force:
        raise Refused(f"{', '.join(c.rel for c in edited)} changed since the upgrade started; look at it, then add --force to "
                      f"put back the version from before (yours is kept in {DATA_REL}/{rec.id}/)")
    kept = _keep(root, rec, edited)
    # What was there comes back before what was new goes, for the same reason as in `_run`.
    for c in sorted(changes, key=lambda c: c.before.data is None):
        put(root, c.rel, c.before)
    for rel in sorted(rec.new_folders, key=len, reverse=True):
        with contextlib.suppress(OSError):
            _path(root, rel).rmdir()
    put(root, kitlib.LOCK_REL, rec.lock_before)
    if not kept:
        _forget(root, rec)
    return kept


def _keep(root: Path, rec: Record, edited: list[Change]) -> list[str]:
    kept = []
    for n, c in enumerate(edited):
        now = read_state(root, c.rel)
        if now.data is not None:
            rel = f"{DATA_REL}/{rec.id}/edited-{n}-{PurePosixPath(c.rel).name}"
            put(root, rel, now)
            kept.append(f"{c.rel} as {rel}")
    return kept


def _forget(root: Path, rec: Record) -> None:
    with contextlib.suppress(OSError, Refused):
        shutil.rmtree(rec.folder(root))


def _run(root: Path, changes: list[Change], lock_before: State, lock_after: Callable[[str], State]) -> Record:
    """The transaction (module docstring). `lock_after` gets the run's id."""
    run = f"{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
    for c in [*changes, Change(kitlib.LOCK_REL, lock_before, ABSENT)]:
        if read_state(root, c.rel).data != c.before.data:
            raise Refused(f"{c.rel} changed while this ran; nothing was written. Run it again")
    folders = {p.as_posix() for c in changes if c.after.data is not None for p in PurePosixPath(c.rel).parents
               if p.as_posix() != "." and not (root / p).exists()}
    rec = Record(run, changes, lock_before, lock_after(run), sorted(folders))
    rec.save(root)
    done: list[Change] = []
    try:
        # A vault without a lock file gets one for the time being, at the number it is taken for.
        marked = _lock_data(lock_before) or {"schema": kitlib.vault_schema(root).number or 1}
        put(root, kitlib.LOCK_REL, _lock_state({**marked, "upgrading": run}, lock_before.mode))
        for c in sorted(changes, key=lambda c: c.after.data is None):
            if read_state(root, c.rel).data != c.before.data:
                raise Refused(f"{c.rel} changed while this ran; the vault is as it was. Run it again")
            done.append(c)
            put(root, c.rel, c.after)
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
        return _lock_state({**old, "schema": plan.schema, "kit": kitlib.KIT_VERSION, "migrations": list(dict.fromkeys(ran)),
                            "upgrade": run}, plan.lock_before.mode)
    with _only_one(root):
        return _run(root, plan.changes, plan.lock_before, final)


def recover(root: Path, force: bool = False) -> list[str]:
    """Put a vault whose upgrade did not finish back to what it was before it."""
    root = Path(root).resolve()
    with _only_one(root):
        rec = Record.load(root, _lock_data(read_state(root, kitlib.LOCK_REL)).get("upgrading"))
        return _restore(root, rec, rec.changes, force)


def last(root: Path) -> Record | None:
    """The last upgrade of this vault that has not been undone."""
    root = Path(root).resolve()
    run = _lock_data(read_state(root, kitlib.LOCK_REL)).get("upgrade")
    return None if run is None else Record.load(root, run)


def rollback(root: Path, rec: Record, force: bool = False) -> list[str]:
    """Undo a finished upgrade: the same transaction, the other way round."""
    root = Path(root).resolve()
    with _only_one(root):
        now = {rel: read_state(root, rel) for rel in [*(c.rel for c in rec.changes), kitlib.LOCK_REL]}
        edited = [c for c in rec.changes if now[c.rel].data != c.after.data]
        names = [c.rel for c in edited] + ([kitlib.LOCK_REL] if now[kitlib.LOCK_REL].data != rec.lock_after.data else [])
        if names and not force:
            raise Refused(f"{', '.join(names)} changed since that upgrade, and undoing it would lose the change; add --force to undo "
                          f"it anyway (your version is kept in {DATA_REL}/{rec.id}/)")
        kept = _keep(root, rec, edited)
        back = _run(root, [Change(c.rel, now[c.rel], c.before) for c in rec.changes], now[kitlib.LOCK_REL], lambda _run: rec.lock_before)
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


def config_move(root: Path, force: bool = False) -> Step | None:
    """#135: the kit config from `.kit/config.yml` to the vault root, its bytes unchanged.

    With both there, the new one is in force: refused unless `force`, which sets the old one aside. An
    old file with the same bytes as the new one is what an interrupted move of an earlier kit left.
    `notes` says what is left to do by hand.
    """
    new_rel, old_rel = kitlib.CONFIG_REL, kitlib.LEGACY_CONFIG_REL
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
    _gitignore(root, step)
    return step if step.changes or step.notes else None


def _gitignore(root: Path, step: Step) -> None:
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


# In order, and never removed: a vault of any age upgrades straight to this kit. Each looks at the vault,
# not at the list of ids in the lock file, so a vault someone changed by hand is judged as it is.
MIGRATIONS: tuple[Callable[[Path, bool], Step | None], ...] = (config_move,)


def _schema_after(root: Path, changes: list[Change]) -> int:
    """The schema the vault needs once these changes are made: its config may be one of them."""
    moved = next((c.after.data for c in changes if c.rel == kitlib.CONFIG_REL), None)
    if moved is None:
        return kitlib.schema_needed(root)
    with tempfile.TemporaryDirectory(prefix="okf-kit-") as tmp:
        (Path(tmp) / kitlib.CONFIG_REL).write_bytes(moved)
        return kitlib.schema_needed(Path(tmp))


def plan(root: Path, force: bool = False) -> Plan | None:
    """What this vault needs, or None when it needs nothing. Reads only. Raises Refused.

    `force` is `config migrate --force`: set an old config aside that the new one overrides.
    """
    root = Path(root).resolve()
    schema = kitlib.vault_schema(root)
    if schema.unknown:
        raise Refused(schema.error or "")
    steps = [s for m in MIGRATIONS if (s := m(root, force)) is not None]
    needed = _schema_after(root, [c for s in steps for c in s.changes])
    number = max(needed, schema.number or 0) if schema.recorded else needed
    if not schema.recorded or number != schema.number:
        text = (f"{kitlib.LOCK_REL}: schema {number}, so a kit that does not know this vault's formats refuses it; keep it in git, "
                "and leave writing it to the kit")
        steps.append(Step("schema-number", lines=[(f"wrote {text}", f"would write {text}")]))
    if not any(s.lines for s in steps):
        return None if not any(s.notes for s in steps) else Plan(steps, number, read_state(root, kitlib.LOCK_REL))
    return Plan(steps, number, read_state(root, kitlib.LOCK_REL))
