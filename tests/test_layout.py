"""Folder roles (#113): which folder is the people folder, the templates folder and so on.

One function (`kitlib.vault_layout`) answers it: from the `layout:` block of the kit config, else from
what is in the vault. The bridge protects the people, system, templates and archive folders by role,
so a vault that calls them something else is protected too. A vault without the block behaves as before.
"""
import ast
import contextlib
import datetime as dt
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kit
import kitgraph
import kitproviders
import kitrecon
from tests.helpers import ROOT, kitlib, temp_vault

sys.path.insert(0, str(ROOT / "mcp"))
import bridge_policy as bp
import vault_bridge as ob

NUMBERED = dict(kitlib.ROLES)
PLAIN = {role: role for role in NUMBERED}
CUSTOM = {**PLAIN, "people": "Kontakte/Persönliches", "templates": "Vorlagen", "archive": "alt", "system": "regeln",
          "meetings": "Treffen", "projects": "Vorhaben", "home": "start"}
NOTE = "---\ntype: note\ntitle: T\ndescription: D.\n---\n\n# T\n"


def write(vault: Path, rel: str, text: str) -> None:
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def block(folders: dict) -> str:
    return "layout:\n" + "".join(f"  {k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in folders.items())


def renamed(case: unittest.TestCase, folders: dict, declare: bool = True) -> Path:
    """The sample vault with its folders renamed, as a user would leave it."""
    v = temp_vault(NUMBERED)
    case.addCleanup(shutil.rmtree, v.parent, ignore_errors=True)
    for role, folder in folders.items():
        if folder != NUMBERED[role] and (v / NUMBERED[role]).is_dir():
            (v / folder).parent.mkdir(parents=True, exist_ok=True)
            (v / NUMBERED[role]).rename(v / folder)
    write(v, ".obsidian/templates.json", json.dumps({"folder": folders["templates"]}))
    write(v, ".obsidian/daily-notes.json", json.dumps({"folder": folders["journal"], "format": "YYYY-MM-DD"}))
    if declare:
        write(v, kitlib.CONFIG_REL, block(folders))
    return v


def guard(v: Path, **policy) -> bp.Guarded:
    return bp.Guarded(ob.FsBackend(v), bp.Policy(**policy), v)


def main(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch.object(kitlib, "use_utf8_io"):
        try:
            return kit.main(list(args)), out.getvalue()
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1, out.getvalue() + str(exc.code)


class TheResolver(unittest.TestCase):
    def setUp(self):
        self.v = Path(tempfile.mkdtemp(prefix="okf-layout-"))
        self.addCleanup(shutil.rmtree, self.v, ignore_errors=True)

    def paths(self) -> dict:
        return kitlib.vault_layout(self.v).paths

    def test_without_a_block_it_goes_by_what_is_there(self):
        self.assertEqual(kitlib.vault_layout(None)["people"], "people")
        self.assertEqual(self.paths()["people"], "people", "none is there")
        (self.v / "03-projects").mkdir()
        self.assertEqual(self.paths()["people"], "05-people", "not there, so like the others")
        (self.v / "people").mkdir()
        self.assertEqual(self.paths()["people"], "people")
        (self.v / "05-people").mkdir()
        self.assertEqual(self.paths()["people"], "05-people", "both are there")

    def test_a_declared_folder_moves_its_hub_unless_the_hub_is_declared(self):
        write(self.v, kitlib.CONFIG_REL, "layout:\n  projects: work\\current/\n  todo_digest: work/open.md\n")
        p = self.paths()
        self.assertEqual((p["projects"], p["project_hub"], p["todo_digest"]), ("work/current", "work/current/projects.md", "work/open.md"))
        self.assertEqual(p["priorities"], "home/priorities.md")

    def test_templates_follow_obsidian_until_declared(self):
        (self.v / "tpl").mkdir()
        write(self.v, ".obsidian/templates.json", '{"folder": "tpl"}')
        self.assertEqual(self.paths()["templates"], "tpl")
        write(self.v, kitlib.CONFIG_REL, "layout:\n  templates: forms\n")
        self.assertEqual(self.paths()["templates"], "forms")
        self.assertLessEqual({"forms", "tpl", "templates", "90-templates"}, set(kitlib.protected_folders(self.v)))

    def test_a_block_that_cannot_be_meant_breaks_the_config(self):
        for text in ("layout:\n", "layout: []\n", "layout: {}\n", "Layout:\n  people: x\n", "layouts:\n  people: x\n",
                     "layout:\n  persons: x\n", "layout:\n  people: 5\n", "layout:\n  people:\n", 'layout:\n  people: ""\n',
                     "layout:\n  people: .\n", "layout:\n  people: /abs\n", "layout:\n  people: ~/x\n", 'layout:\n  people: "C:/x"\n',
                     "layout:\n  people: ../x\n", 'layout:\n  people: "x*"\n', "layout:\n  people: .hidden\n",
                     "layout:\n  people: _private/x\n", "layout:\n  project_hub: projects\n",
                     "layout:\n  people: X\n  archive: x/\n", "layout:\n  people: a\n  people: b\n"):
            with self.subTest(text):
                write(self.v, kitlib.CONFIG_REL, text)
                with self.assertRaises(kitlib.PolicyConfigError) as ctx:
                    kitlib.confidentiality_policy(self.v)
                self.assertTrue(str(ctx.exception).startswith(kitlib.CONFIG_REL))
                self.assertIsNone(kitlib.confidentiality(self.v, "x.md"), "fails closed, as any broken config")
                self.assertEqual(self.paths()["people"], "people", "never raises")

    def test_the_block_leaves_the_confidentiality_rules_alone(self):
        write(self.v, kitlib.CONFIG_REL, "layout:\n  people: p\nconfidentiality:\n  confidential_folders: [p]\n")
        policy = kitlib.confidentiality_policy(self.v)
        self.assertEqual((policy.declared_folders, policy.layout), (("p",), (("people", "p"),)))
        write(self.v, kitlib.CONFIG_REL, "layout:\n  people: p\n")
        self.assertFalse(kitlib.confidentiality_policy(self.v).declares_anything)


class EveryLayout(unittest.TestCase):
    """The same vault under the numbered, the plain and a custom layout."""
    CASES = (("numbered", NUMBERED, False), ("numbered, declared", NUMBERED, True), ("plain", PLAIN, False),
             ("plain, declared", PLAIN, True), ("custom", CUSTOM, True))

    def each(self):
        for name, folders, declare in self.CASES:
            with self.subTest(name):
                yield folders, renamed(self, folders, declare)

    def test_the_protected_folders_are_write_denied(self):
        for folders, v in self.each():
            g = guard(v)
            for role in kitlib.PROTECTED_ROLES:
                for rel in (f"{folders[role]}/new", f"{folders[role].upper()}/sub/new", f"{folders['projects']}/../{folders[role]}/new"):
                    with self.assertRaisesRegex(bp.PolicyError, "denied by policy", msg=rel):
                        g.create_note(rel, "x")
            self.assertTrue((v / g.create_note(f"{folders['projects']}/new", "x")).is_file())
            with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
                g.set_property("alex-example", "role", "x")

    def test_minutes_go_to_the_meetings_folder_the_policy_checked(self):
        for folders, v in self.each():
            meetings = folders["meetings"]
            g = guard(v, deny_write=(meetings,))
            with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
                g.file_minutes("Decision: go", "Sync", "2026-10-01")
            out = guard(v).file_minutes("Decision: go", "Sync", "2026-10-01")
            self.assertEqual(out["path"], f"{meetings}/2026-10-01-sync.md")
            text = (v / out["path"]).read_text(encoding="utf-8")
            self.assertIn("## Recap", text)
            for target in re.findall(r"\]\((\.\./[^)#]+)", text):
                self.assertTrue(((v / meetings) / target).exists(), f"{target}: a link the template gave")

    def test_templates_come_from_the_templates_folder_and_a_floor_over_it_is_kept(self):
        for folders, v in self.each():
            g = guard(v)
            self.assertIn("type: project", (v / g.create_note(f"{folders['projects']}/n", "", "project")).read_text(encoding="utf-8"))
            write(v, kitlib.CONFIG_REL, block(folders) + f"confidentiality:\n  confidential_folders: [{json.dumps(folders['templates'])}]\n")
            with self.assertRaisesRegex(bp.PolicyError, "do not copy it"):
                g.create_note(f"{folders['projects']}/m", "", "project")

    def test_readers_and_generated_notes_use_the_roles(self):
        for folders, v in self.each():
            write(v, f"{folders['templates']}/t.md", NOTE + "\n- [ ] Kestrel template task\n")
            write(v, f"{folders['archive']}/a.md", NOTE + "\n- [ ] Kestrel archived task\n")
            write(v, f"{folders['areas']}/b.md", NOTE + "\n- [ ] Kestrel live task\n")
            self.assertEqual([t.text for t in kitrecon.scan_todos(v) if "Kestrel" in t.text], ["Kestrel live task"])
            self.assertEqual([h.file for h in kitproviders.NaiveSearch().query(v, "Kestrel", 10, None) if "/t" in h.file], [])
            digest = f"{folders['home']}/todo-digest.md"
            self.assertEqual(main("todos", "--digest", "--vault", str(v))[0], 0)
            self.assertTrue((v / digest).is_file())
            self.assertFalse([t for t in kitrecon.scan_todos(v) if t.file == digest], "the digest is no source of tasks")
            self.assertEqual(kitgraph.ontology_path(v), v / folders["system"] / "ontology.yml")
            hub = f"{folders['projects']}/projects.md"
            text = (v / hub).read_text(encoding="utf-8")
            (v / hub).write_text(re.sub(r"(?m)^\| \[.*\n", "", text), encoding="utf-8")
            found = {c.file for c in kitrecon.reconcile(v, apply=True) if c.code == "hub_missing_row"}
            self.assertIn(hub, found)
            self.assertRegex((v / hub).read_text(encoding="utf-8"), r"(?m)^\| \[")

    def test_a_new_day_note_uses_the_daily_template(self):
        for folders, v in self.each():
            rel = guard(v).daily_append("- x", dt.date(2026, 10, 1))
            self.assertEqual(rel, f"{folders['journal']}/2026-10-01.md")
            self.assertGreater(len((v / rel).read_text(encoding="utf-8").splitlines()), 5, "from the template")


class TheDenyList(unittest.TestCase):
    def setUp(self):
        self.v = temp_vault()
        self.addCleanup(shutil.rmtree, self.v.parent, ignore_errors=True)

    def test_an_undeclared_role_denies_both_names_whichever_is_there(self):
        g = guard(self.v)
        for rel in ("people/x", "05-people/x", "archive/x", "Templates/x"):
            with self.assertRaisesRegex(bp.PolicyError, "denied by policy", msg=rel):
                g.create_note(rel, "x")

    def test_a_note_named_like_a_role_is_writable_elsewhere(self):
        g = guard(self.v)
        self.assertEqual(g.create_note("knowledge/archive", "x"), "knowledge/archive.md")
        with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
            g.create_note("knowledge/index", "x")
        g = guard(self.v, deny_write=("secret",))
        with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
            g.create_note("knowledge/secret", "x")

    def test_a_name_given_to_another_role_is_not_protected_for_the_old_one(self):
        write(self.v, kitlib.CONFIG_REL, "layout:\n  archive: old\n  resources: archive\n")
        g = guard(self.v)
        self.assertTrue(g.create_note("archive/x", "x"))
        for rel in ("old/y", "09-archive/z"):
            with self.assertRaises(bp.PolicyError):
                g.create_note(rel, "x")

    def test_a_running_bridge_follows_the_config(self):
        g = guard(self.v)
        self.assertTrue(g.create_note("contacts/a", "x"))
        write(self.v, kitlib.CONFIG_REL, "layout:\n  people: contacts\n")
        for call in (lambda: g.create_note("contacts/b", "x"), lambda: g.append_note("contacts/a", "x")):
            with self.assertRaisesRegex(bp.PolicyError, "`contacts` are denied"):
                call()

    def test_unicode_forms_are_one_name(self):
        write(self.v, kitlib.CONFIG_REL, "layout:\n  people: Persönliches\n")
        with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
            guard(self.v).create_note("Perso\u0308nliches/x", "x")

    def test_an_explicit_list_replaces_the_default(self):
        args = mock.Mock(deny_write="only/, this", allow_write=None, no_audit=True, read_only=False, show_confidential=False,
                         max_write_bytes=1000, max_writes_per_minute=9, allow_overwrite=False, propose=False)
        policy = bp.Policy.from_args(args, self.v)
        self.assertEqual(policy.deny_write, ("only", "this"))
        args.deny_write = None
        self.assertIn("people/", bp.Policy.from_args(args, self.v).describe(self.v))

    def test_a_proposal_is_checked_against_the_layout_when_applied(self):
        store = bp.ProposalStore(self.v / ".kit" / "proposals")
        pid = store.add("create_note", {"name": "contacts/a", "content": "x"})
        write(self.v, kitlib.CONFIG_REL, "layout:\n  people: contacts\n")
        with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
            store.apply(pid, ob.FsBackend(self.v))


class Validate(unittest.TestCase):
    def test_a_declared_layout_is_checked_and_strict_passes_when_it_fits(self):
        for folders in (NUMBERED, CUSTOM):
            v = renamed(self, folders)
            write(v, f"{folders['inbox']}/.keep", "")
            self.assertEqual(main("config", "migrate", "--apply", "--vault", str(v))[0], 0)
            report = kitlib.check_layout(v)
            self.assertEqual((report.errors, report.warnings, report.checked), ([], [], len(folders)))
        code, out = main("validate", "--vault", str(v))
        self.assertEqual(code, 0, out)
        self.assertIn("== Folder roles", out)

    def test_what_does_not_fit_is_named(self):
        v = temp_vault()
        self.addCleanup(shutil.rmtree, v.parent, ignore_errors=True)
        self.assertNotIn("Folder roles", main("validate", "--vault", str(v))[1], "no block, no section")
        write(v, kitlib.CONFIG_REL, "layout:\n  people: contcts\n  templates: system\n  journal: home\n  system: areas\n")
        out = "\n".join(kitlib.check_layout(v).warnings)
        for says in ("folder 'contcts' does not exist", "templates.json says 'templates'", "daily-notes.json says 'journal'",
                     "needs schema 3, and the vault is at 2"):
            self.assertIn(says, out)
        write(v, ".obsidian/daily-notes.json", "[")
        kitlib.check_layout(v)


class NoLiteralLeft(unittest.TestCase):
    def test_no_folder_name_outside_the_table(self):
        """Every string in the code, docstrings aside. A folder name spelt anywhere else is a place that
        ignores the vault's layout, and one of them was the write protection."""
        name = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(f) for r, f in NUMBERED.items() if f != r) + r")(?![\w-])")
        found = []
        for path in [*ROOT.glob("kit*.py"), *(ROOT / "mcp").glob("*.py")]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docs = {id(n.body[0].value) for n in ast.walk(tree)
                    if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
                    and isinstance(n.body[0], ast.Expr) and not any("tool" in ast.dump(d) for d in getattr(n, "decorator_list", ()))}
            found += [f"{path.name}:{n.lineno}: {n.value[:60]!r}" for n in ast.walk(tree)
                      if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs and name.search(n.value)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
