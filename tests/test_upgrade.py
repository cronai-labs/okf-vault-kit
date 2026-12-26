"""`kit.py upgrade` and its engine, kitupgrade (#141).

The promise is that an upgrade happens whole or not at all. So the tests stop it at every single write,
once with an error and once as if the process had been killed there, on the way up, on the way back
and while repairing, and compare the whole vault byte for byte with what it was.
"""
import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import kit
import kitupgrade
from tests.helpers import ROOT, kitlib, temp_vault
from tests.test_confidential_floor import CONFIG, symlink, write
from tests.test_config_file import NEW_INIT_BLOCK, OLD_INIT_BLOCK
from tests.test_schema_lock import REFUSES, main

sys.path.insert(0, str(ROOT / "mcp"))
import bridge_policy as bp
import vault_bridge as ob

LOCK, NEW, OLD = kitlib.LOCK_REL, kitlib.CONFIG_REL, kitlib.LEGACY_CONFIG_REL


class Killed(BaseException):
    """The process is gone: nothing after it runs, the repair included."""


def tree(vault: Path) -> dict:
    """Every file with its bytes and mode, but for what the kit saves about its runs."""
    return {p.relative_to(vault).as_posix(): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode) if os.name != "nt" else 0)
            for p in sorted(vault.rglob("*")) if p.is_file() and not p.relative_to(vault).as_posix().startswith(kitupgrade.DATA_REL)}


class _Vault(unittest.TestCase):
    def setUp(self):
        self.v = temp_vault(kitlib.ROLES)               # as a kit up to 0.4 made it
        self.addCleanup(shutil.rmtree, self.v.parent, ignore_errors=True)
        env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "KIT_VAULT"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        home = self.v.parent / "home"
        home.mkdir()
        for p in (mock.patch.object(Path, "home", lambda: home), mock.patch.object(kit, "_mcp_config_path", lambda c: home / c)):
            p.start()
            self.addCleanup(p.stop)

    def as_0_3(self) -> None:
        """What a vault of kit 0.3 looks like: the config in `.kit/`, no lock file."""
        write(self.v, OLD, CONFIG + 'collection: "mine"\n')
        (self.v / ".gitignore").write_bytes(("# mine\r\n" + OLD_INIT_BLOCK + "*.pdf").encode())
        if os.name != "nt":
            (self.v / OLD).chmod(0o600)

    def as_0_4(self, config: str = "collection: mine\n") -> None:
        write(self.v, NEW, config)
        write(self.v, ".gitignore", kitupgrade.VAULT_GITIGNORE)
        write(self.v, LOCK, json.dumps({"schema": 2, "kit": "0.4.0"}))

    def upgrade(self, *flags: str) -> tuple[int, str, str]:
        return main("upgrade", "--vault", str(self.v), *flags)


class TheCommand(_Vault):
    def test_a_dry_run_says_everything_and_writes_nothing(self):
        self.as_0_3()
        before = tree(self.v)
        code, out, _ = self.upgrade()
        self.assertEqual(code, 0)
        for says in (f"would move {OLD} to {NEW}", "would update .gitignore", f"would write {LOCK}: schema 2", "before --apply:", "dry run"):
            self.assertIn(says, out)
        self.assertEqual(tree(self.v), before)
        self.assertFalse((self.v / kitupgrade.DATA_REL).exists())

    def test_up_twice_and_down(self):
        self.as_0_3()
        before = tree(self.v)
        code, out, err = self.upgrade("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("left to do: restart any running bridge", out)
        self.assertIn(f"git rm -q --cached --ignore-unmatch {OLD} && git add {NEW} {LOCK} .gitignore", out)
        up = tree(self.v)
        self.assertNotIn(OLD, up)
        self.assertEqual(up[NEW], before[OLD], "bytes and mode")
        self.assertEqual(up[".gitignore"][0], ("# mine\r\n" + NEW_INIT_BLOCK + "*.pdf").encode())
        self.assertEqual({k: v for k, v in up.items() if k not in (NEW, LOCK, ".gitignore")},
                         {k: v for k, v in before.items() if k not in (OLD, ".gitignore")}, "nothing else")
        self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0)
        self.assertIn("nothing to do", self.upgrade("--apply")[1])
        self.assertEqual(tree(self.v), up)
        code, out, _ = self.upgrade("--rollback")
        self.assertEqual(code, 0)
        self.assertIn(f"would put back {OLD}", out)
        self.assertEqual(tree(self.v), up, "a dry run")
        code, out, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("this kit refuses the vault as it is now", out)
        self.assertEqual(tree(self.v), before, "byte for byte")
        self.assertEqual([p.name for p in (self.v / kitupgrade.DATA_REL).iterdir() if p.is_dir()], [], "no copy of the vault is left behind")
        self.assertIn("nothing to roll back", self.upgrade("--rollback", "--apply")[1])
        self.assertEqual(self.upgrade("--apply")[0], 0, "and up again")
        self.assertEqual(tree(self.v)[NEW], up[NEW])

    def test_a_vault_that_needs_nothing_is_left_alone(self):
        self.as_0_4()
        out = self.upgrade("--apply")[1]
        self.assertIn("recorded the versions of", out)
        self.assertNotIn("the kit's own files:", out, "they are this kit's already")
        before = tree(self.v)
        code, out, _ = self.upgrade("--apply")
        self.assertEqual((code, out.split(":")[0]), (0, "nothing to do"))
        self.assertEqual(tree(self.v), before, "not even the kit version in the lock file")

    def test_the_schema_number_follows_the_content(self):
        self.as_0_4("layout:\n  people: 05-people\n")
        self.assertIn("schema 3", self.upgrade()[1])
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.assertEqual(kitlib.vault_schema(self.v).number, 3)
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertEqual(kitlib.vault_schema(self.v).number, 2)
        (self.v / LOCK).unlink()
        (self.v / NEW).unlink()
        write(self.v, OLD, "layout:\n  people: 05-people\n")
        self.assertIn("schema 3", self.upgrade("--apply")[1], "read from the config on its way")

    def test_two_upgrades_are_undone_one_by_one(self):
        self.as_0_3()
        first = tree(self.v)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        write(self.v, NEW, (self.v / NEW).read_text(encoding="utf-8") + "layout:\n  people: 05-people\n")
        second = tree(self.v)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertEqual(tree(self.v), second)
        code, _, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 2)
        self.assertIn(f"{NEW} changed since that upgrade", err)
        self.assertEqual(tree(self.v), second)
        code, out, _ = self.upgrade("--rollback", "--apply", "--force")
        self.assertEqual(code, 0)
        self.assertEqual(tree(self.v), first)
        kept = self.v / out.split(f"kept your version of {NEW} as ")[1].split("\n")[0]
        self.assertEqual(kept.read_bytes(), second[NEW][0], "--force loses nothing")

    def test_what_it_refuses(self):
        for name, make, says in (
                ("a newer vault", lambda: write(self.v, LOCK, '{"schema": 99}'), "upgrade the kit"),
                ("a broken lock file", lambda: write(self.v, LOCK, "{"), "restore it from git"),
                ("both configs", lambda: (write(self.v, OLD, CONFIG), write(self.v, NEW, "a: 1\n")), "config migrate --force")):
            with self.subTest(name):
                make()
                before = tree(self.v)
                for flags in ((), ("--apply",), ("--apply", "--force")):
                    code, out, err = self.upgrade(*flags)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn(says, err)
                self.assertEqual(tree(self.v), before)
                for rel in (LOCK, OLD, NEW):
                    (self.v / rel).unlink(missing_ok=True)
        for text in ('{"schema": 99, "upgrade": "20260101T000000-00000000"}', "{"):
            write(self.v, LOCK, text)
            self.assertEqual(self.upgrade("--rollback", "--apply")[0], 2)

    def test_it_wants_a_vault_and_whole_flags(self):
        self.assertEqual(main("upgrade", "--apply")[0], 2)
        self.assertEqual(self.upgrade("--app")[0], 2)

    def test_config_migrate_is_the_same_transaction(self):
        self.as_0_3()
        before = tree(self.v)
        self.assertEqual(main("config", "migrate", "--apply", "--vault", str(self.v))[0], 0)
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertEqual(tree(self.v), before)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_the_git_commands_it_prints_commit_the_upgrade_and_no_saved_copy(self):
        def git(*args):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                                   "-c", "core.autocrlf=false", *args], cwd=self.v, check=True, capture_output=True, text=True).stdout
        self.as_0_3()
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "a")
        self.assertIn(OLD, git("ls-files"))
        out = self.upgrade("--apply")[1]
        for command in out.split("commit the move: ")[1].split("\n")[0].split(" && "):
            words = command.split()
            git(*words[1:], *(["-qm", "b"] if words[1] == "commit" else []))
        self.assertEqual(git("status", "--porcelain"), "", "nothing left over")
        files = git("ls-files").split("\n")
        self.assertIn(NEW, files)
        self.assertFalse([f for f in files if f.startswith(".kit/")])
        # A vault made with 0.3.0 has no .gitignore at all: the saved copies must not go in with `add -A`.
        (self.v / ".gitignore").unlink()
        git("add", "-A")
        self.assertFalse([f for f in git("ls-files").split("\n") if f.startswith(".kit/")])


class StoppedAnywhere(_Vault):
    """Every write goes through `kitupgrade.put`; these stop it at the first, the second and so on."""

    @contextlib.contextmanager
    def stop(self, at: int, how: type[BaseException], half: bool = False):
        """The `at`-th write fails with `how`, before it happens or right after it."""
        real, count = kitupgrade.put, iter(range(10_000))

        def put(root, rel, state):
            n = next(count)
            if n == at and half:
                real(root, rel, state)
            if n == at or (n > at and how is Killed):
                raise how("stopped")
            return real(root, rel, state)
        # What is judged beforehand writes nothing to the vault, and has its own tests.
        with mock.patch.object(kitupgrade, "put", put), mock.patch.object(kitupgrade, "check", lambda *_: ([], [])):
            yield

    def every_stop(self, how: type[BaseException], act):
        """Run `act` stopped at each write in turn, until it gets through. Yields after each stop."""
        for at in range(50):
            for half in (False, True):
                with self.stop(at, how, half):
                    try:
                        result = act()
                    except Killed:
                        result = None
                if result is not None and result[0] == 0:
                    self.assertGreater(at, 2, "it was stopped nowhere")
                    return
                with self.subTest(at=at, half=half):
                    yield result
        self.fail("it never got through")

    def whole(self) -> bool:
        """Completely upgraded: healthy, and nothing of the old place left."""
        done = not kitlib.vault_schema(self.v).error and kitlib.vault_schema(self.v).recorded
        if done:
            self.assertFalse((self.v / OLD).exists())
            self.assertIn(NEW_INIT_BLOCK, (self.v / ".gitignore").read_bytes().decode().replace("\r\n", "\n"))
            self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0)
        return done

    def test_an_error_puts_everything_back_at_once(self):
        self.as_0_3()
        before = tree(self.v)
        for code, _, err in self.every_stop(OSError, lambda: self.upgrade("--apply")):
            self.assertEqual(code, 2)
            self.assertIn("the vault is as it was", err)
            self.assertEqual(tree(self.v), before)

    def test_a_killed_upgrade_is_refused_by_all_and_put_back_by_the_next(self):
        self.as_0_3()
        before = tree(self.v)
        for _ in self.every_stop(Killed, lambda: self.upgrade("--apply")):
            now = tree(self.v)
            self.assertTrue(NEW in now or OLD in now, "never a moment without a config")
            if now == before:
                continue                       # stopped before the first write
            if self.whole():                   # stopped after the last one: it is done, and undone like any other
                self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
                self.assertEqual(tree(self.v), before)
                continue
            self.assertEqual(main("index", "--vault", str(self.v))[0], 2)
            code, out, _ = self.upgrade()
            self.assertEqual(code, 1)
            self.assertIn("was interrupted", out)
            self.assertEqual(tree(self.v), now, "a dry run repairs nothing")
            code, out, err = self.upgrade("--rollback", "--apply")
            self.assertEqual(code, 0, err)
            self.assertEqual(tree(self.v), before)

    def test_a_killed_repair_is_repaired(self):
        self.as_0_3()
        before = tree(self.v)
        with self.stop(3, Killed), contextlib.suppress(Killed):
            self.upgrade("--apply")
        half = {p: p.read_bytes() for p in self.v.rglob("*") if p.is_file()}
        self.assertTrue(kitlib.vault_schema(self.v).unfinished)
        for _ in self.every_stop(Killed, lambda: self.upgrade("--apply")):
            if self.whole() or kitlib.vault_schema(self.v).unfinished:
                self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
            self.assertEqual(tree(self.v), before)
            for p, data in half.items():       # the same half-way vault again
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            for p in self.v.rglob("*"):
                if p.is_file() and p not in half:
                    p.unlink()
        self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0, "put back, then upgraded, in one go")

    def test_a_rollback_is_whole_or_not_at_all_too(self):
        for how in (OSError, Killed):
            self.as_0_3()
            before = tree(self.v)
            self.assertEqual(self.upgrade("--apply")[0], 0)
            up = tree(self.v)
            for _ in self.every_stop(how, lambda: self.upgrade("--rollback", "--apply")):
                if tree(self.v) == before:
                    self.assertIs(how, Killed)     # stopped after its last write
                    self.assertEqual(self.upgrade("--apply")[0], 0)
                    up = tree(self.v)
                    continue
                if kitlib.vault_schema(self.v).unfinished:
                    self.assertIs(how, Killed)
                    self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0, "undoes the half rollback")
                self.assertEqual(tree(self.v), up)
            self.assertEqual(tree(self.v), before)


class Unfinished(_Vault):
    def setUp(self):
        super().setUp()
        self.as_0_3()
        self.before = tree(self.v)
        real, calls = kitupgrade.put, []

        def put(root, rel, state):
            calls.append(rel)
            if len(calls) > 2:                 # the marker and the new config are written, no more
                raise Killed
            return real(root, rel, state)
        with mock.patch.object(kitupgrade, "put", put), contextlib.suppress(Killed):
            self.upgrade("--apply")
        self.assertTrue((self.v / NEW).exists() and (self.v / OLD).exists())

    def test_a_kit_that_does_not_know_the_marker_refuses_it_too(self):
        """Kit 0.4.0 looks at the schema number only, and knows schemas up to 2."""
        data = json.loads((self.v / LOCK).read_text(encoding="utf-8"))
        self.assertGreater(data["schema"], kitlib.SCHEMA_VERSION + 1000)
        self.assertIn("upgrade --apply", kitlib.vault_schema(self.v).error, "this kit says what it is")

    def test_every_command_and_the_bridge_refuse_and_name_the_way_out(self):
        recap = self.v.parent / "r.txt"
        recap.write_text("x", encoding="utf-8")
        half = tree(self.v)
        for argvs in (*REFUSES.values(), [["config", "migrate"], ["config", "migrate", "--apply"]]):
            for argv in argvs:
                with self.subTest(argv):
                    code, out, err = main(*(str(recap) if a == "RECAP" else a for a in argv), "--vault", str(self.v))
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("kit.py upgrade --apply", err)
        with self.assertRaisesRegex(bp.PolicyError, "was interrupted"):
            bp.Guarded(ob.FsBackend(self.v), bp.Policy(hide_confidential=False), self.v).list_files()
        self.assertEqual(main("init", "--target", str(self.v), "--no-qmd", "--force")[0], 1)
        for command in ("validate", "doctor"):
            code, out, _ = main(command, *(["--check"] if command == "doctor" else []), "--vault", str(self.v))
            self.assertEqual(code, 1)
            self.assertIn("was interrupted", out)
        self.assertEqual(tree(self.v), half)

    def test_a_file_edited_in_between_is_not_overwritten_without_force(self):
        write(self.v, NEW, "mine: 1\n")
        half = tree(self.v)
        code, _, err = self.upgrade("--apply")
        self.assertEqual(code, 2)
        self.assertIn(f"{NEW} changed since the upgrade started", err)
        self.assertEqual(tree(self.v), half)
        code, out, _ = self.upgrade("--rollback", "--apply", "--force")
        self.assertEqual(code, 0)
        self.assertEqual(tree(self.v), self.before)
        kept = self.v / out.split(" as ", 1)[1].split("\n")[0]
        self.assertEqual(kept.read_text(encoding="utf-8"), "mine: 1\n")

    def test_without_the_saved_content_it_says_where_to_go(self):
        shutil.rmtree(self.v / kitupgrade.DATA_REL)
        half = tree(self.v)
        code, _, err = self.upgrade("--apply")
        self.assertEqual(code, 2)
        self.assertIn("not on this machine", err)
        self.assertEqual(tree(self.v), half)

    def test_a_record_cannot_write_outside_the_vault_or_through_a_link(self):
        outside = self.v.parent / "outside"
        outside.mkdir()
        (outside / "x").write_text("theirs", encoding="utf-8")
        symlink(self, self.v / "linked", "../outside")
        record = next((self.v / kitupgrade.DATA_REL).glob("*/record.json"))
        saved = json.loads(record.read_text(encoding="utf-8"))
        for rel in ("../outside/x", str(outside / "x"), "linked/x", "a\\..\\x", ""):
            with self.subTest(rel):
                saved["changes"][0]["rel"] = rel
                record.write_text(json.dumps(saved), encoding="utf-8")
                self.assertEqual(self.upgrade("--apply", "--force")[0], 2)
                self.assertEqual((outside / "x").read_text(encoding="utf-8"), "theirs")
        for run in ("../../x", 5, ""):
            write(self.v, LOCK, json.dumps({"schema": 1, "upgrading": run}))
            self.assertEqual(self.upgrade("--apply")[0], 2)
        record.write_text("[]", encoding="utf-8")


class TheEngine(_Vault):
    def test_a_file_that_changed_since_the_plan_stops_it(self):
        self.as_0_3()
        plan = kitupgrade.plan(self.v)
        write(self.v, OLD, "other: 1\n")
        before = tree(self.v)
        with self.assertRaisesRegex(kitupgrade.Refused, "changed while this ran"):
            kitupgrade.apply(self.v, plan)
        self.assertEqual(tree(self.v), before)

    def test_only_one_at_a_time(self):
        self.as_0_3()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import kitupgrade, pathlib\n"
                "with kitupgrade._only_one(pathlib.Path(sys.argv[2]).resolve()):\n    print('held', flush=True); sys.stdin.read()")
        with subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(self.v)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as other:
            self.assertEqual(other.stdout.readline().strip(), "held")
            code, _, err = self.upgrade("--apply")
            self.assertEqual(code, 2)
            self.assertIn("another upgrade of this vault is running", err)
            other.kill()
        self.assertEqual(self.upgrade("--apply")[0], 0, "the lock went with the process")

    def test_a_link_in_the_way_is_refused_before_anything_is_written(self):
        write(self.v, ".kit-elsewhere/config.yml", CONFIG)
        symlink(self, self.v / ".kit", ".kit-elsewhere")
        before = tree(self.v)
        code, _, err = self.upgrade("--apply")
        self.assertEqual(code, 2)
        self.assertIn(".kit is a link", err)
        self.assertEqual(tree(self.v), before)


if __name__ == "__main__":
    unittest.main()
