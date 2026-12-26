"""`kit.py layout --to plain|numbered` (#113): the folders are renamed, and what points at them follows.

What it may not do is as important: guess at prose, touch another tool's files, or let a confidential
folder lose its rule with its name.
"""
import json
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kit
import kitlayout
import kitupgrade
from tests.helpers import kitlib
from tests.test_confidential_floor import write
from tests.test_schema_lock import main
from tests.test_upgrade import LOCK, NEW, Killed, _Vault, tree

MOVES = {"05-people": "people", "03-projects": "projects", "90-templates": "templates"}
NOTE = "---\ntype: note\ntitle: T\ndescription: D.\n---\n"


class Rewriting(unittest.TestCase):
    def note(self, text: str, rel: str = "03-projects/a.md") -> str:
        return kitlayout.in_note(text, rel, MOVES)

    def test_links_in_every_form(self):
        for old, new in (
            ("[x](../05-people/ada.md#role)", "[x](../people/ada.md#role)"),
            ("![x](<../05-people/a b.png>)", "![x](<../people/a b.png>)"),
            ("[x](/05-people/ada.md)", "[x](/people/ada.md)"),
            ("[x](../05%2Dpeople/ada.md)", "[x](../people/ada.md)"),
            ("[x](../03-projects/b.md)", "[x](../projects/b.md)"),
            ('[x](../05-people/ada.md "05-people")', '[x](../people/ada.md "05-people")'),
            ("[r]: ../05-people/ada.md", "[r]: ../people/ada.md"),
            ("[[05-people/ada|05-people]]", "[[people/ada|05-people]]"),
            ("![[05-people/ada#role]]", "![[people/ada#role]]"),
        ):
            with self.subTest(old):
                self.assertEqual(self.note(old), new)

    def test_what_only_looks_like_one(self):
        for same in ("[x](05-people/ada.md)", "[x](../../05-people/ada.md)", "[x](https://example.org/05-people/a)", "[x](b.md)",
                     "`[x](../05-people/ada.md)`", "in 05-people/ada.md", "[[ada]]", "[[my/05-people/ada]]", "[x](../05-people-old/a.md)",
                     "```ore:js\nvault.read(\"05-people/ada.md\")\n```", "```\n[x](../05-people/ada.md)\n```", "~~~md\n[[05-people/a]]\n~~~"):
            with self.subTest(same):
                self.assertEqual(self.note(same), same)

    def test_searches_run_by_obsidian(self):
        self.assertEqual(self.note('```query\npath:"05-people" -path:"03-projects/x" 05-people-old\n```\n[[05-people/a]]'),
                         '```query\npath:"people" -path:"projects/x" 05-people-old\n```\n[[people/a]]')
        self.assertEqual(kitlayout.in_strings('{"folder": "90-templates", "t": "90-templates/d.md", "n": "my 90-templates"}', MOVES),
                         '{"folder": "templates", "t": "templates/d.md", "n": "my 90-templates"}')

    def test_a_plain_name_is_a_folder_only_where_a_path_is_meant(self):
        """`people` and `projects` are also words, columns and collections: on the way back those stay."""
        back = {new: old for old, new in MOVES.items()}
        for old, new in (
            ('```query\npath:"people" -path:projects/x people "projects"\n```', '```query\npath:"05-people" -path:03-projects/x people "projects"\n```'),
            ('```dataview\nTABLE projects, people AS "people" FROM "people" OR "projects/x"\nWHERE type = "projects" AND file.folder = "people"\n```',
             '```dataview\nTABLE projects, people AS "people" FROM "05-people" OR "03-projects/x"\nWHERE type = "projects" AND file.folder = "05-people"\n```'),
            ("```tasks\npath includes people\nfolder does not include projects/x\ndescription includes projects\n```",
             "```tasks\npath includes 05-people\nfolder does not include 03-projects/x\ndescription includes projects\n```"),
            ("[[people/ada|people]] people [x](/projects/p.md)", "[[05-people/ada|people]] people [x](/03-projects/p.md)"),
        ):
            with self.subTest(old):
                self.assertEqual(kitlayout.in_note(old, "a.md", back), new)
        for old, new in (
            ('- type == "projects"\n- file.inFolder("projects/x")\n- file.inFolder("people")', '- type == "projects"\n- file.inFolder("03-projects/x")\n- file.inFolder("05-people")'),
            ('{"title": "projects", "path": "projects/a.md"}', '{"title": "projects", "path": "03-projects/a.md"}'),
            ('{"folder":"templates"}', '{"folder":"90-templates"}'),
            ('{"type":"text","text":"people/process"}', '{"type":"text","text":"people/process"}'),
            ('{"userIgnoreFilters": [\n  "people/",\n  "drafts/",\n  "templates/"\n], "x": ["people/"]}',
             '{"userIgnoreFilters": [\n  "05-people/",\n  "drafts/",\n  "90-templates/"\n], "x": ["people/"]}'),
        ):
            with self.subTest(old):
                self.assertEqual(kitlayout.in_strings(old, back), new)

    def test_line_endings_stay(self):
        self.assertEqual(self.note("a\r\n[x](../05-people/a.md)\r\n```query\r\npath:\"05-people\"\r\n```\r\n"),
                         "a\r\n[x](../people/a.md)\r\n```query\r\npath:\"people\"\r\n```\r\n")


class TheCommand(_Vault):
    def layout(self, to: str, *flags: str) -> tuple[int, str, str]:
        return main("layout", "--to", to, "--vault", str(self.v), *flags)

    def healthy(self) -> None:
        self.assertEqual(main("validate", "--strict", "--vault", str(self.v))[0], 0)
        self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0)

    def test_there_and_back(self):
        self.as_0_4()
        before = tree(self.v)
        code, out, _ = self.layout("plain")
        self.assertEqual(code, 0)
        self.assertIn("dry run: nothing written", out)
        self.assertEqual(tree(self.v), before)
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        self.assertEqual({p.name for p in self.v.iterdir() if p.is_dir() and not p.name.startswith(".")}, {r for r, numbered in kitlib.ROLES.items() if r != numbered})
        self.assertEqual(kitlib.vault_schema(self.v).number, kitlib.LAYOUT_SCHEMA, "an older kit refuses it")
        self.healthy()
        self.assertIn("nothing to do", self.layout("plain", "--apply")[1])
        plain = tree(self.v)
        self.assertEqual(self.layout("numbered", "--apply")[0], 0)
        self.healthy()
        back = tree(self.v)
        self.assertEqual({k: v for k, v in back.items() if k not in (NEW, LOCK)}, {k: v for k, v in before.items() if k not in (NEW, LOCK)})
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertEqual(tree(self.v), plain)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_the_git_command_it_suggests_works(self):
        self.as_0_4()
        shutil.rmtree(self.v / "08-resources")
        (self.v / "08-resources").mkdir()                    # git does not know an empty folder
        (self.v / ".gitignore").unlink()

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.autocrlf=false", *args],
                                  cwd=self.v, capture_output=True, text=True, check=True).stdout
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "a")
        out = self.layout("plain", "--apply")[1]
        write(self.v, ".kit/graph.json", "{}")
        command = re.search(r"in git: git (.*) && git commit", out).group(1)
        git(*shlex.split(command))
        staged = git("diff", "--cached", "--name-only", "--no-renames")
        self.assertIn("05-people/team-platform-engineering.md", staged)
        self.assertIn("\npeople/team-platform-engineering.md", staged)
        self.assertNotIn(".kit/", staged)

    def test_undo_keeps_what_was_written_meanwhile(self):
        self.as_0_4()
        before = tree(self.v)
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        write(self.v, "people/new.md", NOTE)
        code, out, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("renamed people back to 05-people", out)
        self.assertEqual({k for k in tree(self.v)} - set(before), {"05-people/new.md"})
        self.assertEqual({k: v for k, v in tree(self.v).items() if k in before}, before)

    def test_a_confidential_folder_stays_confidential(self):
        self.as_0_4("confidentiality:\n  confidential_folders:\n    - 05-people   # all of it\n    - '03-projects/secret'\n")
        write(self.v, "03-projects/secret/a.md", NOTE)
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        text = (self.v / NEW).read_text(encoding="utf-8")
        self.assertIn("    - people   # all of it\n    - 'projects/secret'\n", text)
        for rel in ("people/x.md", "projects/secret/a.md"):
            self.assertTrue(kitlib.confidential_floor(self.v, rel), rel)
        self.assertFalse(kitlib.confidential_floor(self.v, "projects/projects.md"))

    def test_back_to_numbers_leaves_the_rest_of_the_config_alone(self):
        self.as_0_4("# people we know\nconfidentiality:\n  confidential_folders:\n    - 05-people   # people, all of it\n    - '03-projects/secret'\ncollection: projects\n")
        write(self.v, "03-projects/secret/a.md", NOTE)
        before = (self.v / NEW).read_text(encoding="utf-8")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        code, _, err = self.layout("numbered", "--apply")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.v / NEW).read_text(encoding="utf-8").startswith(before))
        for rel in ("05-people/x.md", "03-projects/secret/a.md"):
            self.assertTrue(kitlib.confidential_floor(self.v, rel), rel)

    def test_a_word_in_an_old_finding_is_not_a_new_error(self):
        self.as_0_4()
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        plan, _, _ = kitlayout.plan(self.v, "numbered")
        with mock.patch.object(kitupgrade, "_findings", lambda _root: ({"a.md: unknown type people"}, set())):
            self.assertEqual(kitupgrade.check(self.v, plan), ([], []))

    def test_a_rule_that_would_be_lost_stops_it(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        before = tree(self.v)
        real = kitlayout.in_config
        with mock.patch.object(kitlayout, "in_config", lambda text, moves, layout: real(text, {"-": "-"}, layout)):
            code, _, err = self.layout("plain", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("confidential before and not after", err)
        self.assertEqual(tree(self.v), before)

    def test_your_own_names_and_a_folder_in_the_way(self):
        self.as_0_4("layout:\n  people: contacts\n")
        (self.v / "05-people").rename(self.v / "contacts")
        (self.v / "projects").mkdir()
        self.assertIn("projects exists already", self.layout("plain", "--apply")[2])
        (self.v / "projects").rmdir()
        code, out, err = self.layout("plain", "--apply")
        self.assertEqual(code, 0, f"links broken by hand before are not this command's to judge: {err}")
        self.assertIn("kept: contacts is your own name for the people folder", out)
        self.assertEqual(kitlib.vault_layout(self.v)["people"], "contacts")
        self.assertEqual(kitlib.vault_layout(self.v)["projects"], "projects")

    def test_what_is_left_is_listed_and_a_tools_own_folder_is_not(self):
        self.as_0_4()
        write(self.v, "03-projects/w.md", "---\ntype: note\ntitle: W\ndescription: D.\nore: true\nschedule: daily\n---\n"
              "```ore:js\nvault.read(\"05-people/ada.md\")\n```\n")
        write(self.v, "_vaultore/runs/03-projects/w/run.json", '{"workflowPath": "03-projects/w.md"}')
        write(self.v, "tools/export.py", "open('05-people/ada.md')\n")
        run = (self.v / "_vaultore/runs/03-projects/w/run.json").read_bytes()
        code, out, _ = self.layout("plain", "--all", "--apply")
        self.assertEqual(code, 0)
        self.assertIn('projects/w.md:9  vault.read("05-people/ada.md")', out)
        self.assertIn("tools/export.py:1", out)
        self.assertIn("projects/w.md: a scheduled VaultOre workflow; approve it again", out)
        self.assertNotIn("_vaultore", out)
        self.assertEqual((self.v / "_vaultore/runs/03-projects/w/run.json").read_bytes(), run)
        self.assertIn("```ore:js\nvault.read(\"05-people/ada.md\")", (self.v / "projects/w.md").read_text(encoding="utf-8"))

    def test_the_config_keeps_its_comments_and_an_odd_one_is_refused(self):
        self.as_0_4("# mine\nlayout:   # ours\n  people: 05-people   # them\n\ncollection: mine\n")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        text = (self.v / NEW).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# mine\nlayout:   # ours\n  people: people   # them\n  home: home\n"), text)
        self.assertTrue(text.endswith("\n\ncollection: mine\n"), text)
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        write(self.v, NEW, "layout: {people: 05-people}\n")
        before = tree(self.v)
        code, _, err = self.layout("plain", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("one `role: folder` on each line", err)
        self.assertEqual(tree(self.v), before)


class StoppedAnywhere(unittest.TestCase):
    """At each rename and each write: the vault is as it was, or completely renamed, or refused and repaired."""

    def setUp(self):
        self.v = Path(tempfile.mkdtemp(prefix="okf-kit-")).resolve() / "v"
        self.addCleanup(shutil.rmtree, self.v.parent, ignore_errors=True)
        write(self.v, "05-people/ada.md", NOTE + "[p](../03-projects/p.md)\n")
        write(self.v, "03-projects/p.md", NOTE + "[a](../05-people/ada.md)\n")
        write(self.v, NEW, "confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, LOCK, json.dumps({"schema": 2, "kit": "0.4.0"}))
        p = mock.patch.object(kit, "_registered_bridges", lambda _v: ([], []))
        p.start()
        self.addCleanup(p.stop)

    def stopped(self, at: int, half: bool, how: type[BaseException], act):
        """`act` with the `at`-th change of the vault failing before or right after it. None when killed."""
        count = iter(range(10_000))
        reals = {name: getattr(kitupgrade, name) for name in ("put", "rename")}

        def wrap(name):
            def change(*args):
                n = next(count)
                if n == at and half:
                    reals[name](*args)
                if n == at or (n > at and how is Killed):
                    raise how("stopped")
                return reals[name](*args)
            return change
        with mock.patch.multiple(kitupgrade, put=wrap("put"), rename=wrap("rename"), check=lambda *_: ([], [])):
            try:
                return act()
            except Killed:
                return None

    def test_going_up_and_coming_back(self):
        def up():
            return main("layout", "--to", "plain", "--apply", "--vault", str(self.v))

        def back():
            return main("upgrade", "--rollback", "--apply", "--vault", str(self.v))
        old = tree(self.v)
        self.assertEqual(up()[0], 0)
        new = {k: v for k, v in tree(self.v).items() if k != LOCK}
        self.assertEqual(set(new), {"people/ada.md", "projects/p.md", NEW})
        self.assertEqual(back()[0], 0)
        for act, start in ((up, old), (back, None)):
            for how in (OSError, Killed):
                got_through = False
                for at in range(30):
                    for half in (False, True):
                        with self.subTest(act=act.__name__, how=how.__name__, at=at, half=half):
                            if start is None:
                                self.assertEqual(up()[0], 0)
                            result = self.stopped(at, half, how, act)
                            got_through = result is not None and result[0] == 0
                            if kitlib.vault_schema(self.v).error:
                                self.assertIs(how, Killed, "an error is repaired at once")
                                self.assertEqual(main("index", "--vault", str(self.v))[0], 2, "refused until it is repaired")
                                self.assertIn(kitlib.confidential_floor(self.v, "people/ada.md"), (True, None))
                                self.assertEqual(back()[0], 0, "repairs only")
                            now = {k: v for k, v in tree(self.v).items() if k != LOCK}
                            self.assertFalse(kitlib.vault_schema(self.v).error)
                            self.assertIn(now, (new, {k: v for k, v in old.items() if k != LOCK}), "one or the other, whole")
                            if now == new:
                                self.assertEqual(back()[0], 0)
                            self.assertEqual({k: v for k, v in tree(self.v).items() if k != LOCK}, {k: v for k, v in old.items() if k != LOCK})
                    if got_through:
                        self.assertGreater(at, 5, "it was stopped at the renames and the writes")
                        break
                self.assertTrue(got_through)

    def test_a_folder_made_meanwhile_is_not_written_over(self):
        plan, _, _ = kitlayout.plan(self.v, "plain")
        write(self.v, "people/mine.md", "x")
        with self.assertRaises(kitupgrade.Refused):
            kitupgrade.apply(self.v, plan)
        self.assertTrue((self.v / "05-people/ada.md").exists())
        self.assertEqual((self.v / "people/mine.md").read_text(encoding="utf-8"), "x")

    def test_the_rename_itself_never_lands_on_something(self):
        """The last look, right before it: a POSIX rename would replace an empty folder without a word."""
        (self.v / "people").mkdir()
        with self.assertRaises(kitupgrade.Refused):
            kitupgrade.rename(self.v, "05-people", "people")
        self.assertTrue((self.v / "05-people/ada.md").exists())

    def test_modes_survive(self):
        if kit.os.name == "nt":
            self.skipTest("no modes here")
        (self.v / "05-people/ada.md").chmod(0o600)
        self.assertEqual(main("layout", "--to", "plain", "--apply", "--vault", str(self.v))[0], 0)
        self.assertEqual(stat.S_IMODE((self.v / "people/ada.md").stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
