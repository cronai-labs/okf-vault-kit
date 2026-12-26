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
        for old, new in (("/05-people/\n", "/people/\n"), ("!05-people/ada.md  \r\n", "!people/ada.md  \r\n"), ("# 05-people/\n", "# 05-people/\n"),
                         ("05-people/\nx\n", "05-people/\n/people/\nx\n"), ("05-people", "05-people\n/people\n"), ("05-people/\n/people/\n", "05-people/\n/people/\n"),
                         ("a/05-people/\n", "a/05-people/\n")):
            with self.subTest(old):
                self.assertEqual(kitlayout.in_git_rules(old, MOVES), new)
        self.assertEqual(kitlayout.in_git_rules('05-people/** filter=x\n"05-people/a b" -text\n', MOVES, True), 'people/** filter=x\n"people/a b" -text\n')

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
        self.assertIn("filter: secret", git("check-attr", "filter", "projects/x.md"))
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        for where, rule in ((".gitignore", "/0?-people/"), (".git/info/exclude", "05-people/"), (".git/info/attributes", "05-people/** filter=x")):
            with self.subTest(where):
                kept = (self.v / where).read_text(encoding="utf-8") if (self.v / where).exists() else ""
                write(self.v, where, rule + "\n")
                self.refused("git would treat")
                write(self.v, where, f"{rule}\n{rule.replace('0?-', '').replace('05-', '')}\n")
                self.assertEqual(self.layout("plain")[0], 0)
                write(self.v, where, kept)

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
        self.assertIn("not looked at: projects/shut.md cannot be read", out)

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
