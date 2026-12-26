"""`kit.py layout --to plain|numbered` (#113): the folders are renamed, and what points at them follows.

What it may not do is as important: guess at prose, touch another tool's files, or let a confidential
folder lose its rule with its name.
"""
import contextlib
import json
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import kit
import kitgraph
import kitlayout
import kitproviders
import kitrecon
import kitupgrade
from tests.helpers import VAULT, kitlib, temp_vault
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
            ("[[../05-people/ada]]", "[[../people/ada]]"),
            ("a ` b\n\n[x](../05-people/ada.md)\n\nc ` d", "a ` b\n\n[x](../people/ada.md)\n\nc ` d"),
            ("```a``` b\n\n[x](../05-people/ada.md)", "```a``` b\n\n[x](../people/ada.md)"),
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

    def test_the_same_forms_both_ways(self):
        back = {new: old for old, new in MOVES.items()}
        for old, new, how in (
            ('- file.path.startsWith("05-people/x")\n- file.hasLink("05-people/ada")\n- file.folder.contains("05-people")',
             '- file.path.startsWith("people/x")\n- file.hasLink("people/ada")\n- file.folder.contains("people")', kitlayout.in_strings),
            ("- 'file.inFolder(\"05-people\")'\n- \"file.inFolder(\\\"05-people\\\")\"", "- 'file.inFolder(\"people\")'\n- \"file.inFolder(\\\"people\\\")\"", kitlayout.in_strings),
            ('{"type":"search","query":"path:05-people x"}', '{"type":"search","query":"path:people x"}', kitlayout.in_strings),
            ('{"query":"path:\\"05-people\\""}', '{"query":"path:\\"people\\""}', kitlayout.in_strings),
            ('{"file":"05-people/a.md"},{"text":"[[05-people/a]] people/x"}', '{"file":"people/a.md"},{"text":"[[people/a]] people/x"}', kitlayout.in_canvas),
            ("> ```query\n> path:\"05-people\" tag:#05-people-x\n> ```", "> ```query\n> path:\"people\" tag:#05-people-x\n> ```", self.in_note),
            ("- ```dataview\n  LIST WHERE contains(l, [[05-people/ada]])\n  ```", "- ```dataview\n  LIST WHERE contains(l, [[people/ada]])\n  ```", self.in_note),
        ):
            with self.subTest(old):
                self.assertEqual(how(old, MOVES), new)
                self.assertEqual(how(new, back), old)
        for same in ('```query\ntag:#05-people\n```', '```query\npath:"05-people and places"\n```'):
            self.assertEqual(self.note(same), same)
        self.assertEqual(kitlayout.in_note('```query\npath:"people and places"\n```', "a.md", back), '```query\npath:"people and places"\n```')

    @staticmethod
    def in_note(text: str, moves: dict[str, str]) -> str:
        return kitlayout.in_note(text, "a.md", moves)

    def test_git_rules(self):
        """A rule for the new name comes beside the old one, and none goes."""
        for old, new in (("/05-people/\n", "/05-people/\n/people/\n"), ("!05-people/ada.md  \r\n", "!05-people/ada.md  \r\n!people/ada.md  \r\n"),
                         ("# 05-people/\n", "# 05-people/\n"), ("05-people/\nx\n", "05-people/\n/people/\nx\n"), ("05-people", "05-people\n/people\n"),
                         ("05-people/\n/people/\n", "05-people/\n/people/\n"), ("people/\n05-people\n", "people/\n05-people\n"),
                         ("a/05-people/\n", "a/05-people/\n"), ("**/05-people/x/\n", "**/05-people/x/\n/people/x/\n"),
                         ("/05-people/*\n!/05-people/a\n", "/05-people/*\n/people/*\n!/05-people/a\n!/people/a\n")):
            with self.subTest(old):
                self.assertEqual(kitlayout.in_git_rules(old, MOVES), new)
                self.assertEqual(kitlayout.in_git_rules(new, MOVES), new, "a second time adds nothing")
                self.assertIsNone(kitlayout._treated_differently(new.splitlines(), MOVES, False))
        self.assertEqual(kitlayout.in_git_rules('05-people/** filter=x\n"05-people/a b" -text\n', MOVES, True),
                         '05-people/** filter=x\npeople/** filter=x\n"05-people/a b" -text\n"people/a b" -text\n')

    def test_what_git_would_treat_differently(self):
        for text, attributes, same in (
                ("/0?-people/\n", False, False), ("/0?-people/\npeople/\n", False, True), ("/0[0-9]-people/\n/people/\n", False, True), ("p*\n", False, False),
                ("*\n!people/\n", False, False), ("05-people/\n!people/\n", False, False), ("05-people/*\n!05-people/a\n!people/a\npeople/*\n", False, False),
                ("*.md\n*.py[cod]\n[Bb]in/\n\\#x\n", False, True),
                ("05-people/** filter=x\npeople/** -text\n", True, False), ("05-people/** a\n05-people/** -a\npeople/** -a\npeople/** a\n", True, False)):
            with self.subTest(text):
                self.assertEqual(kitlayout._treated_differently(text.splitlines(), {"05-people": "people"}, attributes) is None, same)
        rules = kitlayout.in_git_rules("05-people/\nPeople/\n", MOVES)
        self.assertEqual(rules, "05-people/\n/people/\nPeople/\n", "git may tell the two apart")
        self.assertIsNotNone(kitlayout._treated_differently(["0?-people/", "People/"], {"05-people": "people"}, False, fold=False))
        for text in ("/[[:digit:]][[:digit:]]-people/", "/0[^0]-people/", "/0[!0]-people/", "/05\\-people/"):
            with self.subTest(text), self.assertRaises(kitlayout._Unclear):
                kitlayout._treated_differently([text], {"05-people": "people"}, False)

    def test_words_in_a_query_stay(self):
        back = {new: old for old, new in MOVES.items()}
        for old, new in (('TABLE from, to AS "projects" FROM "people"', 'TABLE from, to AS "projects" FROM "05-people"'),
                         ('TABLE x WHERE note = "mail from" OR kind = "projects"',) * 2, ('TABLE x WHERE note = "mail from " OR kind = "projects"',) * 2,
                         ('LIST FROM #a and ("people" or -"projects/x")\nSORT "people"', 'LIST FROM #a and ("05-people" or -"03-projects/x")\nSORT "people"'),
                         ('> LIST\n> from "people"\n> or "projects"\n> WHERE a > "projects"', '> LIST\n> from "05-people"\n> or "03-projects"\n> WHERE a > "projects"')):
            with self.subTest(old):
                self.assertEqual(kitlayout.in_query(old, back), new)
        self.assertEqual(kitlayout.in_strings('{"userIgnoreFilters": ["/[0-9]/", "people/"]}', back), '{"userIgnoreFilters": ["/[0-9]/", "05-people/"]}')

    def test_an_undone_edit(self):
        """Lines nobody touched are what they were, also one that is the user's own word; and a long note takes no minutes."""
        was = 'a\n```query\npath:people\n```\n[x](05-people/a.md)\n'
        wrote = 'a\n```query\npath:people\n```\n[x](people/a.md)\n'
        def undo(now: str, was: str = was, wrote: str = wrote) -> str:
            change = kitupgrade.Change("n.md", kitupgrade.State(was.encode()), kitupgrade.State(wrote.encode()))
            return kitlayout.taken_back([("05-people", "people")], change, now.encode()).decode()
        self.assertEqual(undo(wrote + "[y](people/b.md)\n"), was + "[y](05-people/b.md)\n")
        self.assertEqual(undo("new\n" + wrote), "new\n" + was)
        self.assertEqual(undo(""), "")
        long_was, long = ("".join(f"[x]({f}/a.md)\n\ntext\n" for _ in range(8000)) for f in ("05-people", "people"))
        start = time.monotonic()
        self.assertEqual(undo("new\n" + long.replace("text", "mine", 1) + "end\n", long_was, long), "new\n" + long_was.replace("text", "mine", 1) + "end\n")
        self.assertLess(time.monotonic() - start, 10)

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
        self.assertEqual({p.name for p in self.v.iterdir() if p.is_dir() and not p.name.startswith(".")}, set(kitlib.ROLES))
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

    def refused(self, why: str) -> None:
        before = tree(self.v)
        code, _, err = self.layout("plain", "--apply")
        self.assertEqual((code, tree(self.v) == before), (2, True))
        self.assertIn(why, err)

    def test_a_rule_no_file_matches_yet_is_followed_or_stops_it(self):
        for n, (rule, new) in enumerate((("confidential_folders: [05-People/private]", "people/private/x.md"), ("confidential_folders: [./05-people/hr]", "people/hr/x.md"),
                                         ("confidential_paths: ['0?-people/hr/**']", None), ("confidential_paths: ['**/05-people/pay*']", None),
                                         ("confidential_paths: ['0?-people/hr/**', 'people/hr/**']", "people/hr/x.md"), ("open_folders: [people]", None))):
            with self.subTest(rule):
                if n:
                    self.setUp()
                self.as_0_4(f"confidentiality:\n  {rule}\n")
                if new is None:
                    self.refused("Nothing was written")
                else:
                    self.assertEqual(self.layout("plain", "--apply")[0], 0)
                    self.assertTrue(kitlib.confidential_floor(self.v, new))

    def test_deleted_notes_stay_confidential(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, ".trash/05-people/x.md", NOTE)
        self.refused("empty the trash")

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_what_git_leaves_out_or_encrypts_stays_so(self):
        self.as_0_4()
        write(self.v, ".gitignore", ".kit/\n/05-people/\n")
        write(self.v, ".gitattributes", "03-projects/** filter=secret\n")

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=self.v, capture_output=True, text=True, check=False).stdout
        git("init", "-q")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        self.assertIn("people/x.md", git("check-ignore", "people/x.md"))
        self.assertIn("05-people/x.md", git("check-ignore", "05-people/x.md"), "another clone still has files there")
        self.assertIn("filter: secret", git("check-attr", "filter", "projects/x.md"))
        for name, rule in ((".gitignore", "/meetings/\n"), (".gitattributes", "archive/** filter=secret\n")):      # new since
            write(self.v, name, (self.v / name).read_text(encoding="utf-8") + rule)
        code, out, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn(".gitignore keeps the rules for both names", out)
        for rel in ("05-people/x.md", "02-meetings/x.md"):
            self.assertIn(rel, git("check-ignore", rel))
        for rel in ("03-projects/x.md", "09-archive/x.md"):
            self.assertIn("filter: secret", git("check-attr", "filter", rel))
        for where, rule in ((".gitignore", "/0?-people/"), (".git/info/exclude", "05-people/"), (".git/info/attributes", "05-people/** filter=x")):
            with self.subTest(where):
                kept = (self.v / where).read_text(encoding="utf-8") if (self.v / where).exists() else ""
                write(self.v, where, rule + "\n")
                self.refused("treat what is in it differently")
                write(self.v, where, f"{rule}\n{rule.replace('0?-', '').replace('05-', '')}\n")
                self.assertEqual(self.layout("plain")[0], 0)
                write(self.v, where, kept)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_git_rules_after_a_byte_order_mark(self):
        self.as_0_4()
        for name, rules in ((".gitignore", "/05-people/\r\n.kit/\r\n"), (".gitattributes", "05-people/** filter=secret\n")):
            (self.v / name).write_bytes(b"\xef\xbb\xbf" + rules.encode())
        subprocess.run(["git", "init", "-q"], cwd=self.v, check=True)
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        self.assertTrue((self.v / ".gitignore").read_bytes().startswith(b"\xef\xbb\xbf/05-people/\r\n/people/\r\n"))
        for probe, says in ((("check-ignore", "people/x.md"), "people/x.md"), (("check-attr", "filter", "people/x.md"), "filter: secret")):
            self.assertIn(says, subprocess.run(["git", *probe], cwd=self.v, capture_output=True, text=True, check=False).stdout)

    def test_git_rules_where_upper_and_lower_case_differ(self):
        self.as_0_4()
        write(self.v, ".gitignore", "0?-people/\nPeople/\n")
        names = kitupgrade.Names({"05-people": "people"})
        with self.assertRaises(kitupgrade.Refused):
            kitlayout._git_rules(self.v, names)
        names.anycase = True
        self.assertEqual(len(kitlayout._git_rules(self.v, names)), 1)

    def test_a_git_rule_the_kit_cannot_read_stops_it(self):
        self.as_0_4()
        write(self.v, ".gitignore", ".kit/\n/[[:digit:]]5-people/\n")
        self.refused("cannot tell")
        write(self.v, ".gitignore", ".kit/\n")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        write(self.v, ".gitignore", ".kit/\n/p[^x]ople/\n")
        before = tree(self.v)
        for flags in ((), ("--apply",)):
            code, _, err = self.upgrade("--rollback", *flags)
            self.assertEqual((code, tree(self.v) == before), (2, True))
            self.assertIn("cannot tell", err)

    def test_undo_checks_the_trash_and_links_as_well(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        write(self.v, ".trash/people/gone.md", NOTE)
        self.assertIn("empty the trash", self.upgrade("--rollback", "--apply")[2])
        self.assertTrue(kitlib.confidential_floor(self.v, ".trash/people/gone.md"))
        (self.v / ".trash/people").rename(self.v / ".trash/05-people")
        if kit.os.name != "nt":
            (self.v / "_tool").mkdir()
            (self.v / "_tool/l").symlink_to("../people")
            self.assertIn("is a link into people", self.upgrade("--rollback", "--apply")[2])
            (self.v / "_tool/l").unlink()
        code, _, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertTrue(kitlib.confidential_floor(self.v, ".trash/05-people/gone.md"))

    def test_names_of_confidential_files_are_not_shown(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, "05-people/anna.md", NOTE + "[p](../03-projects/projects.md)\n")
        write(self.v, "03-projects/dora.md", NOTE.replace("title", "sensitivity: confidential\ntitle").replace("type: note", "type: note\nore: true\nschedule: daily") + "[p](../05-people/anna.md)\n")
        (self.v / "05-people/latin.md").write_bytes(b"\xff")
        said = self.layout("plain")[1] + self.layout("plain", "--apply")[1] + self.upgrade("--rollback")[1]
        self.assertNotRegex(said, "anna|dora|latin")
        self.assertRegex(said, r"would put back \d+ confidential file")
        self.assertRegex(self.upgrade("--rollback", "--show-confidential")[1], "(?s)people/anna.*projects/dora|projects/dora.*people/anna")
        write(self.v, "people/anna.md", (self.v / "people/anna.md").read_text(encoding="utf-8") + "MINE\n")
        code, out, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertNotRegex(out, "anna|dora|latin")
        self.assertIn("your changes stay in 1 confidential file", out)

    def test_configs_in_other_forms(self):
        self.as_0_4()
        for config in ("\ufeffconfidentiality:\n  confidential_folders: [05-people]\n", '"confidentiality":\n  confidential_folders: [05-people]\n',
                                    "confidentiality:\n  confidential_folders: [' 05-people']\n", "confidentiality:\n  confidential_folders:\n    - 05-people\n    - people\n"):
            with self.subTest(config):
                write(self.v, NEW, config)
                plan, _, _ = kitlayout.plan(self.v, "plain")
                text = next(c.after.data for c in plan.changes if c.rel == NEW).decode("utf-8")
                self.assertEqual(text.startswith("\ufeff"), config.startswith("\ufeff"))
                self.assertTrue(kitlib.parse_confidentiality(kitlib.yaml.safe_load(text)).covers("people/x.md"))

    def test_a_code_example_in_a_code_example(self):
        """What the rename leaves as code, `validate` takes for code too."""
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, "05-people/jane.md", NOTE + "````md\n```\n[x](../03-projects/projects.md)\n````\n")
        write(self.v, "03-projects/howto.md", NOTE + "````md\n```\n[x](../05-people/jane.md)\n```\n````\n[x](../05-people/jane.md)\n")
        code, _, err = self.layout("plain", "--apply")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.v / "projects/howto.md").read_text(encoding="utf-8").endswith("[x](../05-people/jane.md)\n```\n````\n[x](../people/jane.md)\n"))

    def test_what_validate_finds_in_a_confidential_file_is_counted(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, "05-people/jane.md", NOTE)
        found = ["people/jane.md: broken link -> x", "projects/projects.md: broken link -> y", f"{NEW}: layout.x: z", "nobody knows"]
        with mock.patch.object(kitupgrade, "check", lambda *_: (found, [])):
            code, out, _ = self.layout("plain")
            self.assertEqual(code, 2)
            self.assertNotRegex(out, "jane|nobody")
            for says in ("projects/projects.md: broken", "layout.x", "2 more, in confidential files"):
                self.assertIn(says, out)
            self.assertIn("jane", self.layout("plain", "--show-confidential")[1])

    def test_a_proposal_that_waits_stops_it(self):
        self.as_0_4()
        write(self.v, ".kit/proposals/a.json", json.dumps({"id": "a", "tool": "create_note", "args": {"name": "./05-People/bob", "content": "x"}, "status": "pending"}))
        write(self.v, ".kit/proposals/b.applied.json", json.dumps({"args": {"name": "05-people/x"}}))
        self.refused("1 proposal(s)")
        (self.v / ".kit/proposals/a.json").unlink()
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        write(self.v, ".kit/proposals/c.json", json.dumps({"args": {"file": "people/bob"}}))
        self.assertIn("1 proposal(s)", self.upgrade("--rollback")[2])

    def test_a_submodule_stops_it(self):
        self.as_0_4()
        write(self.v, "03-projects/lib/.git", "gitdir: ../../.git/modules/lib\n")
        self.refused("submodule or worktree in 03-projects")

    def test_undo_with_a_config_that_is_broken_now(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        write(self.v, NEW, (self.v / NEW).read_text(encoding="utf-8") + "x: [\n")
        self.assertIn("add --force", self.upgrade("--rollback", "--apply")[2])
        write(self.v, ".trash/people/gone.md", NOTE)
        self.assertIn("empty the trash", self.upgrade("--rollback", "--force", "--apply")[2])
        (self.v / ".trash/people").rename(self.v / ".trash/05-people")
        code, out, err = self.upgrade("--rollback", "--force", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{NEW} is the one from before again", out)
        self.assertTrue(kitlib.confidential_floor(self.v, "05-people/x.md"))

    def test_an_open_folder_further_down(self):
        self.as_0_4("confidentiality:\n  open_folders: [03-projects, people/public]\n")
        self.refused("would be opened")

    def test_a_folder_comes_back_as_it_was_spelt(self):
        self.as_0_4()
        (self.v / "05-people").rename(self.v / "05-People")
        if not (self.v / "05-people").is_dir():
            self.skipTest("two different names on this disk")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertIn("05-People", [p.name for p in self.v.iterdir()])

    def test_a_rule_of_a_checkout_the_vault_is_in(self):
        self.as_0_4()
        (self.v.parent / ".git").mkdir()
        write(self.v.parent, ".gitignore", f"other/05-people/\n{self.v.name}/05-people/\n")
        self.refused(f"{self.v.name}/05-people")
        write(self.v.parent, ".gitignore", "other/05-people/\n")
        self.assertEqual(self.layout("plain")[0], 0)

    def test_confidential_lines_are_counted_and_not_shown(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        write(self.v, "05-people/x.md", NOTE + "SALARY see 05-people/ada\n")
        write(self.v, "03-projects/y.md", NOTE.replace("title", "sensitivity: confidential\ntitle") + "SECRET see 05-people/ada\n")
        out = self.layout("plain", "--all")[1]
        self.assertNotRegex(out, "SALARY|SECRET|people/x.md|projects/y.md")
        self.assertRegex(out, r"not shown: \d+ line")
        self.assertRegex(self.layout("plain", "--all", "--show-confidential")[1], r"(?s)SECRET.*SALARY|SALARY.*SECRET")

    def test_undo_after_an_index_an_edit_and_a_deletion(self):
        self.as_0_4()
        write(self.v, "03-projects/a.md", NOTE + "[p](../05-people/ada.md)\n[q](../05-people/ada.md)\n")
        write(self.v, "05-people/ada.md", NOTE)
        write(self.v, "08-resources/gone.md", NOTE + "[p](../05-people/ada.md)\n")
        self.assertEqual(main("index", "--vault", str(self.v))[0], 0)
        before = tree(self.v)
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        text = (self.v / "projects/a.md").read_text(encoding="utf-8")
        write(self.v, "projects/a.md", text.replace("[q]", "MINE [q]"))
        shutil.rmtree(self.v / "resources")
        write(self.v, "people/new.md", NOTE)
        self.assertEqual(main("index", "--vault", str(self.v))[0], 0)
        code, out, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("resources is not there any more", out)
        self.assertEqual((self.v / "03-projects/a.md").read_text(encoding="utf-8"), NOTE + "[p](../05-people/ada.md)\nMINE [q](../05-people/ada.md)\n")
        self.assertIn("05-people/new.md", (self.v / "index.md").read_text(encoding="utf-8"))
        now = tree(self.v)
        self.assertEqual({k for k in before if before[k] != now.get(k)} - {"index.md", "03-projects/a.md"}, {k for k in before if k.startswith("08-resources/")})

    def test_undo_names_the_agent_settings(self):
        self.as_0_4("confidentiality:\n  confidential_folders: [05-people]\n")
        self.assertEqual(self.layout("plain", "--apply")[0], 0)
        self.assertEqual(main("agent-settings", "claude-code", "--apply", "--vault", str(self.v))[0], 0)
        self.assertIn("left to do now: `kit.py agent-settings", self.upgrade("--rollback", "--apply")[1])

    def test_vaults_that_are_fine_are_not_refused(self):
        self.as_0_4('layout:\n  project_hub: "03-projects/my hub.md"   # mine\n')
        (self.v / "03-projects/projects.md").rename(self.v / "03-projects/my hub.md")
        write(self.v, "03-projects/big.md", NOTE + "[x](../05-people/ada.md)\n" + "x" * 2_100_000)
        write(self.v, "05-people/ada.md", NOTE)
        if kit.os.name != "nt":
            write(self.v, "Meeting 10:30.md", NOTE)
        code, _, err = self.layout("plain", "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(kitlib.vault_layout(self.v)["project_hub"], "projects/my hub.md")
        self.assertIn('"projects/my hub.md"   # mine', (self.v / NEW).read_text(encoding="utf-8"))
        self.assertIn("(../people/ada.md)", (self.v / "projects/big.md").read_text(encoding="utf-8"))

    @unittest.skipIf(kit.os.name == "nt" or not hasattr(kit.os, "geteuid") or kit.os.geteuid() == 0, "needs file modes that hold")
    def test_a_note_that_cannot_be_read_is_named(self):
        self.as_0_4()
        write(self.v, "03-projects/shut.md", NOTE)
        (self.v / "03-projects/shut.md").chmod(0)
        code, out, err = self.layout("plain", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("not looked at: a confidential file (--show-confidential names it) cannot be read", out, "nobody knows what it is")
        self.assertIn("not looked at: templates/shut.md cannot be read", self.layout("numbered", "--show-confidential")[1].replace("03-projects", "templates"))

    @unittest.skipIf(kit.os.name == "nt", "a link needs a permission there")
    def test_a_link_that_would_lead_nowhere_stops_it(self):
        self.as_0_4()
        (self.v / "03-projects/people").symlink_to("../05-people")
        self.refused("03-projects/people is a link into 05-people")

    def test_a_folder_in_other_letters(self):
        self.as_0_4()
        (self.v / "05-people").rename(self.v / "05-People")
        write(self.v, "05-People/ada.md", NOTE)
        write(self.v, "03-projects/a.md", NOTE + "[x](../05-People/ada.md) [[05-People/ada]]\n")
        if not (self.v / "05-people").is_dir():
            self.skipTest("two different names on this disk")
        code, _, err = self.layout("plain", "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("[x](../people/ada.md) [[people/ada]]", (self.v / "projects/a.md").read_text(encoding="utf-8"))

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


class NewVaults(_Vault):
    """`init` writes the plain names, and what the kit ships speaks them too (#113)."""
    NUMBER = re.compile("|".join(n for role, n in kitlib.ROLES.items() if n != role))

    def init(self, name: str, *flags: str) -> Path:
        target = self.v.parent / name
        code, _, err = main("init", "--target", str(target), "--no-qmd", *flags)
        self.assertEqual(code, 0, err)
        return target

    def test_plain_names_from_the_start(self):
        v = self.init("plain")
        for rel, (data, _) in tree(v).items():
            if rel != LOCK:
                self.assertNotRegex(rel + "\n" + data.decode("utf-8", "replace"), self.NUMBER, rel)
        self.assertEqual({p.name for p in v.iterdir() if p.is_dir() and p.name[0] != "."}, set(kitlib.ROLES))
        self.assertEqual(main("validate", "--strict", "--vault", str(v))[0], 0)
        self.assertEqual(main("doctor", "--check", "--vault", str(v))[0], 0)
        self.assertEqual(kitlib.vault_schema(v).number, kitlib.LAYOUT_SCHEMA)
        self.assertIn("nothing to do", main("upgrade", "--vault", str(v))[1])
        self.assertIn("nothing to do", main("layout", "--to", "plain", "--vault", str(v))[1])

    def test_the_template_names_its_folders_so_that_any_name_can_be_put_in(self):
        """`people` is a word as well. In the template a folder is `people/`, or "people" in a setting or a search: only then is
        it renamed. This finds one written any other way, and a word that looks like a folder."""
        roles = list(kitlib.ROLES)
        odd = {r: f"x{n}x" for n, r in enumerate(roles)}
        there = {v: k for k, v in odd.items()}
        back = re.compile("|".join(there))
        for rel, (data, _) in tree(VAULT).items():
            if rel.startswith(".kit/"):
                continue
            place, now = kitupgrade.shipped(rel, odd)
            self.assertEqual(back.sub(lambda m: there[m.group(0)], now.decode("utf-8")), data.decode("utf-8"), rel)
            self.assertFalse(place.startswith(tuple(f"{r}/" for r in roles)))
            for m in kitupgrade._FOLDER.finditer(text := data.decode("utf-8")):
                self.assertRegex(text[:m.start()], r"""(?:"folder": "|inFolder\("|path:"|\]\(|\.\./|`|"(?:\w+P|p)ath": "|"template": "|qmd get "|\(|\n\s*")\Z""" if text[m.end()] == "/" else
                                 r"""(?:"folder": "|inFolder\("|path: ?"|folders: \[")\Z""", f"{rel}: is this {m.group(0)} a folder?")
            for word in re.findall(r"`([^`\n]+)`", data.decode("utf-8")):
                self.assertNotIn(word, set(roles) - {"people", "system"}, f"{rel}: write `{word}/` for the folder (those two alone are a property and a type)")
        v = temp_vault(odd)
        self.addCleanup(shutil.rmtree, v.parent, ignore_errors=True)
        write(v, NEW, "layout:\n" + "".join(f"  {r}: {n}\n" for r, n in odd.items()))
        write(v, LOCK, json.dumps({"schema": kitlib.LAYOUT_SCHEMA, "kit": kitlib.KIT_VERSION}))
        code, out, _ = main("validate", "--strict", "--vault", str(v))
        self.assertEqual(code, 0, out)

    def test_only_a_folder_is_renamed_in_the_template(self):
        for text, want in (('"people": "multitext"', None), ('"templates" : true', None), ("areas/people/x.md", "04-areas/people/x.md"),
                           ("the people here, `people`, #people, my-people/x, peoples/x", None), ("[p](../people/x.md)", "[p](../05-people/x.md)"),
                           ("`people/`", "`05-people/`"), ('inFolder("people")', 'inFolder("05-people")'), ('"folder": "templates",', '"folder": "90-templates",')):
            self.assertEqual(kitupgrade.in_names(text, kitlib.ROLES), want or text)
        v = self.init("v", "--layout", "numbered")
        for rel in (".obsidian/types.json", ".obsidian/core-plugins.json", "context.jsonld"):
            self.assertEqual((v / rel).read_bytes(), (VAULT / rel).read_bytes(), f"{rel} names properties and plugins, no folder")

    def test_numbered_on_request_and_both_ways_between_them(self):
        """The same vault, whether made with a kind of names or renamed to it: prose, history of kit files and all."""
        made = {kind: tree(self.init(kind, "--layout", kind, "--collection", "c")) for kind in kitlayout.TARGETS}
        self.assertIn("05-people/alex-example.md", made["numbered"])
        self.assertEqual(kitlib.vault_schema(self.v.parent / "numbered").number, 2, "as every vault up to kit 0.4")
        own = set(kitupgrade.own_files())
        for kind, other in (("numbered", "plain"), ("plain", "numbered")):
            with self.subTest(to=other):
                v = self.v.parent / kind
                code, _, err = main("layout", "--to", other, "--apply", "--vault", str(v))
                self.assertEqual(code, 0, err)
                now, names = tree(v), kitupgrade.folder_names(kitlib.vault_layout(v))
                for rel in own:
                    place = kitupgrade.in_names(rel, names)
                    self.assertEqual(now[place][0], made[other][place][0], place)
                files = [json.loads(t[LOCK][0])["files"] for t in (now, made[other])]
                self.assertEqual(files[0], files[1])
                self.assertIn("nothing to do", main("upgrade", "--vault", str(v))[1])
                self.assertEqual(main("validate", "--strict", "--vault", str(v))[0], 0)

    def test_a_kit_file_you_changed_is_still_yours_after_a_rename(self):
        v = self.init("v", "--layout", "numbered")
        write(v, "90-templates/meeting.md", (v / "90-templates/meeting.md").read_text(encoding="utf-8") + "MINE [x](../05-people/alex-example.md)\n")
        (v / "99-system/getting-started.md").unlink()
        self.assertEqual(main("layout", "--to", "plain", "--apply", "--vault", str(v))[0], 0)
        self.assertIn("MINE [x](../people/alex-example.md)", (v / "templates/meeting.md").read_text(encoding="utf-8"))
        self.assertIn("nothing to do", main("upgrade", "--vault", str(v))[1], "neither a conflict nor a file that comes back")

    def test_init_into_a_vault_that_has_names(self):
        v = self.init("v", "--layout", "numbered")
        shutil.rmtree(v / "08-resources")
        self.init("v", "--force")
        self.assertTrue((v / "08-resources").is_dir())
        self.assertFalse((v / "people").exists() or (v / "resources").exists())
        before = tree(v)
        code, _, err = main("init", "--target", str(v), "--no-qmd", "--force", "--layout", "plain")
        self.assertEqual((code, tree(v) == before), (1, True))
        self.assertIn("layout --to plain", err)
        p = self.init("p")
        self.init("p", "--force")
        self.assertFalse((p / "05-people").exists())

    def test_init_into_notes_that_are_there(self):
        """An Obsidian vault of someone's own: the new folders get plain names, and what is there stays."""
        v = self.v.parent / "mine"
        write(v, "ideas/a.md", "x")
        self.init("mine", "--force")
        self.assertTrue((v / "people").is_dir())
        self.assertEqual((v / "ideas/a.md").read_text(encoding="utf-8"), "x")
        self.assertEqual(kitlib.vault_schema(v).number, kitlib.LAYOUT_SCHEMA)
        self.assertTrue(kitlib.vault_layout(v).declared)


class TheInbox(_Vault):
    """Anything may land in the inbox, in any form; it is a note only once it is filed (#113)."""
    RAW = "call the dentist\n\n- [ ] Kestrel call — me, due 2026-10-01\n[x](nowhere.md) [[nothing]]\n"

    def setUp(self):
        super().setUp()
        self.v = self.v.parent / "new"
        self.assertEqual(main("init", "--target", str(self.v), "--no-qmd")[0], 0)

    def strict(self) -> tuple[int, str]:
        return main("validate", "--strict", "--vault", str(self.v))[:2]

    def test_init_makes_the_folder_with_its_rules_and_no_raw_note(self):
        text = (self.v / "inbox/README.md").read_text(encoding="utf-8")
        meta = kitlib.parse_note(self.v / "inbox/README.md", self.v).frontmatter
        self.assertEqual((meta["inboxes"], "inbox-readme" in meta["tags"]), ([{"path": "inbox", "kind": "folder"}], True))
        self.assertFalse((self.v / "Inbox.md").exists() or (self.v / "home/inbox.md").exists())
        self.assertIn("inbox/README.md", (self.v / "index.md").read_text(encoding="utf-8"), "the rules are a note like any other")
        write(self.v, "inbox/README.md", text + "\nMINE\n")
        for argv in (("init", "--target", str(self.v), "--no-qmd", "--force"), ("upgrade", "--apply", "--vault", str(self.v))):
            self.assertEqual(main(*argv)[0], 0)
            self.assertIn("MINE", (self.v / "inbox/README.md").read_text(encoding="utf-8"))

    def test_a_raw_inbox_note_on_request(self):
        v = self.v.parent / "raw"
        self.assertEqual(main("init", "--target", str(v), "--no-qmd", "--root-inbox")[0], 0)
        self.assertFalse((v / "Inbox.md").read_text(encoding="utf-8").startswith("---"))
        self.assertEqual(kitlib.parse_note(v / "inbox/README.md", v).frontmatter["inboxes"][1], {"path": "Inbox.md", "kind": "note"})
        self.assertNotIn("Inbox.md)", (v / "index.md").read_text(encoding="utf-8"))
        self.assertEqual(main("validate", "--strict", "--vault", str(v))[0], 0)
        write(v, "Inbox.md", "- mine\n")
        self.assertEqual(main("init", "--target", str(v), "--no-qmd", "--root-inbox", "--force")[0], 0)
        self.assertEqual((v / "Inbox.md").read_text(encoding="utf-8"), "- mine\n")

    def test_a_capture_needs_nothing_and_is_nothing_yet(self):
        index = kitlib.build_index(self.v)
        write(self.v, "inbox/IMG 2026.md", self.RAW)
        write(self.v, "inbox/from phone/p.md", "---\ntype: project\ntitle: Kestrel\nhealth: purple\n---\nx\n")
        (self.v / "inbox/scan.pdf").write_bytes(b"%PDF\xff")
        code, out = self.strict()
        self.assertEqual(code, 0, out)
        self.assertEqual(kitlib.build_index(self.v), index)
        self.assertFalse([n.rel for n in kitgraph.graph_notes(self.v) if n.rel.startswith("inbox/") and n.rel != "inbox/README.md"])
        self.assertFalse([c for c in kitrecon.reconcile(self.v) if "inbox/" in str(c)], "no project before it is filed")
        self.assertEqual([t.file for t in kitrecon.scan_todos(self.v) if "Kestrel" in t.text], ["inbox/IMG 2026.md"])
        self.assertEqual([h.file for h in kitproviders.NaiveSearch().query(self.v, "dentist", 5, None)], ["inbox/IMG 2026.md"])
        self.assertIs(kitlib.confidentiality(self.v, "inbox/from phone/p.md"), False)

    def test_what_hides_a_note_works_in_the_inbox_too(self):
        write(self.v, "inbox/a.md", "---\nsensitivity: confidential\n---\nx\n")
        write(self.v, "inbox/b.md", "---\ntitle: [\n---\nx\n")
        code, out = self.strict()
        self.assertEqual(code, 1)
        self.assertRegex(out, r"ERROR +inbox/b\.md: ")
        self.assertNotIn("inbox/a.md", out)
        self.assertEqual([kitlib.confidentiality(self.v, f"inbox/{n}.md") for n in "ab"], [True, None], "unreadable fails closed")

    def test_a_note_elsewhere_is_checked_as_before(self):
        write(self.v, "projects/inbox/x.md", self.RAW)
        self.assertRegex(self.strict()[1], r"projects/inbox/x\.md: missing YAML frontmatter")

    def test_an_inbox_by_another_name(self):
        v = self.v.parent / "de"
        write(v, NEW, "layout:\n  inbox: eingang\n")
        (v / "eingang").mkdir()
        self.assertEqual(main("init", "--target", str(v), "--no-qmd", "--force")[0], 0)
        self.assertFalse((v / "inbox").exists())
        self.assertEqual(kitlib.parse_note(v / "eingang/README.md", v).frontmatter["inboxes"][0]["path"], "eingang")
        write(v, "eingang/x.md", self.RAW)
        self.assertEqual(kitlib.validate_okf(v).errors, [])

    def test_an_older_vault_gets_the_folder_and_keeps_its_own_rules(self):
        old = temp_vault(kitlib.ROLES)
        self.addCleanup(shutil.rmtree, old.parent, ignore_errors=True)
        shutil.rmtree(old / "inbox")
        write(old, "Inbox.md", "- mine\n")
        code, out, err = main("upgrade", "--apply", "--vault", str(old))
        self.assertEqual(code, 0, err)
        self.assertTrue((old / "inbox/README.md").is_file(), out)
        self.assertEqual((old / "Inbox.md").read_text(encoding="utf-8"), "- mine\n")
        shutil.rmtree(old / "inbox")
        self.assertIn("nothing to do", main("upgrade", "--vault", str(old))[1], "thrown away stays away")
        own = temp_vault(kitlib.ROLES)
        self.addCleanup(shutil.rmtree, own.parent, ignore_errors=True)
        write(own, "inbox/README.md", "---\ntype: system\ntitle: Eingang\ndescription: D.\n---\nmine\n")
        before = (own / "inbox/README.md").read_bytes()
        self.assertEqual(main("upgrade", "--apply", "--vault", str(own))[0], 0)
        self.assertEqual({p.name: p.read_bytes() for p in (own / "inbox").iterdir()}, {"README.md": before}, "nothing beside it either")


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

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_git_never_sees_the_folder_on_the_way(self):
        """git does not know that a rename is under way, so what it leaves out has to be right at every step."""
        write(self.v, ".gitignore", ".kit/\n/05-people/\n")
        subprocess.run(["git", "init", "-q"], cwd=self.v, check=True)

        def hidden(when: str) -> None:
            seen = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=self.v, capture_output=True, text=True, check=True).stdout
            self.assertNotIn("ada.md", seen, when)

        def up():
            return main("layout", "--to", "plain", "--apply", "--vault", str(self.v))

        def back():
            return main("upgrade", "--rollback", "--apply", "--vault", str(self.v))
        for act in (up, back):
            for at in range(12):
                if act is back:
                    self.assertEqual(up()[0], 0)
                through = self.stopped(at, True, Killed, act) is not None
                hidden(f"{act.__name__} killed at {at}")
                if kitlib.vault_schema(self.v).unfinished:
                    self.stopped(2, True, Killed, back)
                    hidden("the repair killed as well")
                    self.assertEqual(back()[0], 0)
                    hidden("repaired")
                if (self.v / "people").exists():
                    self.assertEqual(back()[0], 0)
                self.assertTrue((self.v / "05-people/ada.md").exists())
                if through:
                    break
            self.assertTrue(through)

    def test_a_repair_keeps_the_rules_added_meanwhile(self):
        for n, (now, then) in enumerate((("/05-people/\n/people/\n/salaries/\n",) * 2, ("/people/\n", "/people/\n/05-people/\n"))):
            with self.subTest(now):
                if n:
                    self.setUp()
                write(self.v, ".gitignore", "/05-people/\n")
                self.stopped(3, True, Killed, lambda: main("layout", "--to", "plain", "--apply", "--vault", str(self.v)))
                self.assertTrue((self.v / "people").exists())
                write(self.v, ".gitignore", now)
                write(self.v, NEW, "confidentiality:\n  confidential_folders: [05-people, salaries]\n")
                code, _, err = main("upgrade", "--rollback", "--apply", "--vault", str(self.v))
                self.assertEqual((code, NEW in err), (2, True), "named, though it is not known what is confidential now")
                code, out, err = main("upgrade", "--rollback", "--force", "--apply", "--vault", str(self.v))
                self.assertEqual(code, 0, err)
                self.assertIn(f"{NEW} is the one from before again", out)
                self.assertEqual((self.v / ".gitignore").read_text(encoding="utf-8"), then)

    def test_no_copy_of_a_note_is_left_beside_it(self):
        """Killed between the temporary file and its last name: what is left is in the kit's own folder, and goes."""
        before = set(tree(self.v))
        real = kitupgrade.os.replace

        def die(src, dst):
            if str(dst).endswith("ada.md"):
                raise Killed
            real(src, dst)

        def stay(path, *args, unlink=kitupgrade.os.unlink, **more):
            if kitupgrade.TEMPORARY not in str(path):
                unlink(path, *args, **more)
        with mock.patch.object(kitupgrade.os, "replace", die), mock.patch.object(kitupgrade.os, "unlink", stay), \
                mock.patch.multiple(kitupgrade, _restore=mock.Mock(side_effect=Killed), check=lambda *_: ([], [])), contextlib.suppress(Killed):
            main("layout", "--to", "plain", "--apply", "--vault", str(self.v))
        ours = self.v / kitupgrade.DATA_REL
        self.assertEqual(len(list(ours.glob(f"{kitupgrade.TEMPORARY}*"))), 1)
        self.assertEqual(main("upgrade", "--rollback", "--apply", "--vault", str(self.v))[0], 0)
        self.assertEqual(set(tree(self.v)), before)
        self.assertEqual(list(ours.glob(f"{kitupgrade.TEMPORARY}*")), [])

    def test_two_edits_are_both_kept(self):
        """Two edited notes of one name, and the repair is stopped and repeated: neither copy is written over."""
        write(self.v, "05-people/x.md", NOTE + "[p](../03-projects/p.md)\n")
        write(self.v, "03-projects/x.md", NOTE + "[p](../05-people/ada.md)\n")

        def up():
            return main("layout", "--to", "plain", "--apply", "--vault", str(self.v))

        def repair():
            return main("upgrade", "--rollback", "--force", "--apply", "--vault", str(self.v))
        self.stopped(3, False, Killed, up)
        self.assertTrue((self.v / "people").exists())
        write(self.v, "people/x.md", "MY PEOPLE")
        write(self.v, "projects/x.md", "MY PROJECTS")
        self.stopped(3, True, Killed, repair)
        self.assertEqual(repair()[0], 0)
        kept = {p.read_text(encoding="utf-8") for p in (self.v / kitupgrade.DATA_REL).rglob("edited-*")}
        self.assertEqual(kept, {"MY PEOPLE", "MY PROJECTS"})

    def test_repair_goes_by_what_is_there(self):
        """Killed after the writes, then a folder was renamed or removed by hand: it is still put back, or refused."""
        old = {k: v for k, v in tree(self.v).items() if k != LOCK}

        def up():
            return main("layout", "--to", "plain", "--apply", "--vault", str(self.v))
        for act in ("renamed", "removed"):
            with self.subTest(act):
                (self.v / "08-resources").mkdir(exist_ok=True)
                self.assertIsNone(self.stopped(6, True, Killed, up))
                self.assertTrue(kitlib.vault_schema(self.v).unfinished)
                self.assertIn("[people]", (self.v / NEW).read_text(encoding="utf-8"))
                if act == "renamed":
                    (self.v / "people").rename(self.v / "05-people")
                else:
                    (self.v / "resources").rmdir()
                code, _, err = main("upgrade", "--rollback", "--apply", "--vault", str(self.v))
                self.assertEqual(code, 0, err)
                self.assertEqual({k: v for k, v in tree(self.v).items() if k != LOCK}, old)
                self.assertTrue(kitlib.confidential_floor(self.v, "05-people/ada.md"))
                self.assertTrue((self.v / "08-resources").is_dir())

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
