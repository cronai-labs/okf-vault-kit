"""The kit config at the vault root, `.okf-vault-kit.yaml`, and the move from `.kit/config.yml` (#135).

One resolver (`kitlib.config_rel`) says which file the vault holds: the new one whenever anything is
at its path, else the old one, which no reader uses: every reader refuses it as a broken config and
names the fix, `kit.py config migrate --apply` (`kitlib.config_moved`). There is no read fallback.
A broken new file fails closed and is never passed over for a good old one. `kit.py config migrate`
moves the file and updates the .gitignore `init` wrote; `agent-settings` names the new file and
denies `.kit/` whole; the bridge denies writes to it.
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import kitagent
import kitgraph
from tests.helpers import ROOT, VAULT, kitlib, kitproviders
from tests.test_agent_settings import MANIFEST, SETTINGS, agent, read_settings
from tests.test_confidential_floor import (
    BROKEN,
    CONFIG,
    NO_FM_REL,
    OPEN_REL,
    floor_vault,
    symlink,
    write,
)

sys.path.insert(0, str(ROOT / "mcp"))
import bridge_policy as bp
import vault_bridge as ob

KIT = [sys.executable, str(ROOT / "kit.py")]
NEW, OLD = kitlib.CONFIG_REL, kitlib.LEGACY_CONFIG_REL
OPEN_CONFIG = CONFIG + '  open_folders: ["04-Areas", "07-knowledge", "08-RESOURCES"]\n'
# The .gitignore `init` wrote before #135 (#54), and the user's own lines around it.
OLD_INIT_BLOCK = ("# per-machine kit state: graph, bridge audit log, proposals, agent settings\n"
                  ".kit/*\n"
                  "# except the kit config: confidential folders, path rules and open folders must reach every clone\n"
                  "!.kit/config.yml\n")
NEW_INIT_BLOCK = "# per-machine kit state: graph, bridge audit log, proposals, agent settings\n.kit/\n"
MOVED = "the kit config moved to .okf-vault-kit.yaml (#135); run `kit.py config migrate --apply`"
MOVED_ERROR = f".kit/config.yml: {MOVED}"


def run(*args, env=None):
    env = {k: v for k, v in (env or os.environ).items() if k != "KIT_VAULT"}
    return subprocess.run(KIT + list(args), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=False, env={**env, "PYTHONIOENCODING": "utf-8"})


def migrate(vault: Path, *flags: str):
    return run("config", "migrate", "--vault", str(vault), *flags)


def to_old_place(vault: Path) -> None:
    """Move the vault's config back to where a kit before #135 kept it."""
    (vault / ".kit").mkdir(exist_ok=True)
    (vault / NEW).replace(vault / OLD)


class _Vault(unittest.TestCase):
    def setUp(self):
        self.v = floor_vault()                 # CONFIG at the new place
        self.addCleanup(shutil.rmtree, self.v.parent, ignore_errors=True)


class TheResolver(_Vault):
    def test_the_new_file_is_read(self):
        self.assertEqual(kitlib.config_rel(self.v), NEW)
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ("04-Areas/Board",))
        self.assertIs(kitlib.confidentiality(self.v, NO_FM_REL), True)
        write(self.v, NEW, CONFIG + 'collection: "notes-here"\n')
        self.assertEqual(kitproviders.read_config(self.v)["collection"], "notes-here")
        self.assertIsNone(kitlib.config_notice(self.v))

    def test_a_config_only_at_the_old_place_is_refused_with_the_fix(self):
        to_old_place(self.v)
        write(self.v, OLD, CONFIG + 'providers:\n  search: naive\ncollection: "old-place"\n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(kitlib.config_rel(self.v), OLD)
            self.assertEqual(kitlib.config_moved(self.v), MOVED_ERROR)
            with self.assertRaises(kitlib.PolicyConfigError) as ctx:
                kitlib.confidentiality_policy(self.v)
            self.assertEqual(str(ctx.exception), MOVED_ERROR)
            self.assertEqual(kitlib.confidentiality_config_error(self.v), MOVED_ERROR)
            for rel in (NO_FM_REL, OPEN_REL, "no/such/note.md"):
                self.assertIsNone(kitlib.confidentiality(self.v, rel), f"{rel}: fails closed, as a broken config")
            self.assertEqual(kitproviders.read_config(self.v), {}, "the provider reader does not read it either")
            self.assertEqual(kitproviders.load_config(self.v), {})
            self.assertEqual(kitproviders.collection_name(self.v), kitproviders.DEFAULT_COLLECTION)
        self.assertEqual(err.getvalue(), "", "no warning: it is refused, not used")
        self.assertIsNone(kitlib.config_notice(self.v), "the refusal says it; no second notice")

    def test_anything_at_the_old_path_is_refused(self):
        (self.v / NEW).unlink()
        (self.v / ".kit").mkdir(exist_ok=True)
        cases = {"a folder": lambda: (self.v / OLD).mkdir(),
                 "a link to nothing": lambda: symlink(self, self.v / OLD, "nowhere.yml"),
                 "an empty file": lambda: write(self.v, OLD, "")}
        for name, make in cases.items():
            with self.subTest(name):
                make()
                with self.assertRaisesRegex(kitlib.PolicyConfigError, "^" + re.escape(MOVED_ERROR) + "$"):
                    kitlib.confidentiality_policy(self.v)
                self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL))
                p = self.v / OLD
                p.rmdir() if p.is_dir() and not p.is_symlink() else p.unlink()

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX modes that bind the user")
    def test_an_old_config_in_a_folder_that_cannot_be_read_is_refused_too(self):
        """A `.kit/` the agent's sandbox denies, or one with mode 0: the old file cannot be looked at,
        so it counts as there, and the readers refuse rather than run with no floors."""
        to_old_place(self.v)
        os.chmod(self.v / ".kit", 0)
        self.addCleanup(os.chmod, self.v / ".kit", 0o755)
        self.assertEqual(kitlib.config_moved(self.v), MOVED_ERROR)
        self.assertEqual(kitproviders.read_config(self.v), {})
        self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL), "the floors fail closed")

    def test_a_running_reader_sees_the_old_file_appear_and_go(self):
        """The policy is cached per vault, keyed on the new file: a bridge that read "no config" must
        still refuse once an old file appears beside it (a sync, a checkout of an older commit)."""
        (self.v / NEW).unlink()
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ())
        self.assertIs(kitlib.confidentiality(self.v, OPEN_REL), False)
        write(self.v, OLD, CONFIG)
        with self.assertRaises(kitlib.PolicyConfigError):
            kitlib.confidentiality_policy(self.v)
        self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL))
        write(self.v, NEW, CONFIG)
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ("04-Areas/Board",), "the new one wins")
        (self.v / NEW).unlink()
        (self.v / OLD).unlink()
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ())

    def test_with_both_files_the_new_one_wins_and_validate_and_doctor_say_the_old_is_ignored(self):
        write(self.v, OLD, 'confidentiality:\n  confidential_folders: ["03-projects"]\n')
        self.assertEqual(kitlib.config_rel(self.v), NEW)
        self.assertIs(kitlib.confidentiality(self.v, NO_FM_REL), True)
        self.assertIs(kitlib.confidentiality(self.v, "03-projects/search-relaunch.md"), False, "the old file is not read")
        r = run("validate", "--vault", str(self.v))
        self.assertIn(".kit/config.yml is ignored, since .okf-vault-kit.yaml exists and wins", r.stdout)
        self.assertNotIn(MOVED, r.stdout + r.stderr)
        r = run("doctor", "--vault", str(self.v), "--base-url", "http://127.0.0.1:9")
        row = next(ln for ln in r.stdout.splitlines() if ln.startswith("kit config"))
        self.assertIn("warning: .kit/config.yml is ignored", row)

    def test_doctor_names_the_file_in_use(self):
        def row() -> str:
            r = run("doctor", "--vault", str(self.v), "--base-url", "http://127.0.0.1:9")
            return next(ln for ln in r.stdout.splitlines() if ln.startswith("kit config"))
        self.assertIn("ok — .okf-vault-kit.yaml", row())
        write(self.v, NEW, BROKEN["yaml"])
        broken = row()
        self.assertIn("WARNING: .okf-vault-kit.yaml is broken", broken, "never `ok` while every reader hides everything")
        self.assertNotIn("unclosed", broken, "the reason stays out of a report that leaves the machine")
        write(self.v, NEW, CONFIG)
        to_old_place(self.v)
        self.assertIn(f"FAIL: {MOVED_ERROR}", row())
        write(self.v, OLD, BROKEN["yaml"])
        self.assertIn(f"FAIL: {MOVED_ERROR}", row(), "not read, so not called broken")
        (self.v / OLD).unlink()
        self.assertIn("none — no .okf-vault-kit.yaml", row())

    def test_a_broken_new_file_beside_a_good_old_one_fails_closed(self):
        write(self.v, OLD, CONFIG)
        for name, text in BROKEN.items():
            with self.subTest(name):
                write(self.v, NEW, text + "#" * len(name))     # a new size each time: the cache keys on it
                with self.assertRaisesRegex(kitlib.PolicyConfigError, r"^\.okf-vault-kit\.yaml: "):
                    kitlib.confidentiality_policy(self.v)
                self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL), "every path, the open ones too")

    def test_a_new_path_that_is_no_file_is_never_passed_over(self):
        write(self.v, OLD, CONFIG)
        (self.v / NEW).unlink()
        (self.v / NEW).mkdir()
        self.assertEqual(kitlib.config_rel(self.v), NEW)
        self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL), "a folder")
        (self.v / NEW).rmdir()
        symlink(self, self.v / NEW, "nowhere.yaml")
        self.assertEqual(kitlib.config_rel(self.v), NEW)
        with self.assertRaisesRegex(kitlib.PolicyConfigError, "link to nothing"):
            kitlib.confidentiality_policy(self.v)
        self.assertIsNone(kitlib.confidentiality(self.v, OPEN_REL), "a link to nothing")

    def test_moving_the_file_makes_the_signature_stale(self):
        before = kitgraph.note_set_signature(self.v)
        self.assertIn((NEW, kitlib.config_fingerprint(self.v)), before)
        to_old_place(self.v)
        moved = kitgraph.note_set_signature(self.v)
        self.assertEqual(moved, ob.FsBackend(self.v)._note_set_signature(), "one definition")
        self.assertNotEqual(before, moved, "same bytes, other place: a graph built before must be rebuilt")
        (self.v / OLD).replace(self.v / NEW)
        self.assertEqual(kitgraph.note_set_signature(self.v), before)
        (self.v / NEW).unlink()
        self.assertNotEqual(kitgraph.note_set_signature(self.v), moved, "refused is not the same as no config")


class Readers(_Vault):
    """A vault whose config is only at `.kit/config.yml`: every reader refuses it as a broken config,
    names the fix, and none stops with a traceback."""

    def setUp(self):
        super().setUp()
        to_old_place(self.v)

    def test_validate_reports_it_as_an_error_and_exits_1(self):
        (self.v / NO_FM_REL).unlink()          # the fixture's one conformance error: the exit code is the config's
        self.assertEqual(run("validate", "--vault", str(self.v)).returncode, 1)
        (self.v / OLD).replace(self.v / NEW)
        self.assertEqual(run("validate", "--vault", str(self.v)).returncode, 0, "the same vault, moved: no error")
        to_old_place(self.v)
        for flags in ((), ("--strict",)):
            r = run("validate", "--vault", str(self.v), *flags)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertRegex(r.stdout, f"(?m)^ERROR  {re.escape(MOVED_ERROR)} — until this is fixed every reader")
            self.assertIn("so it fails `validate` with or without --strict; run `kit.py config migrate --apply`", r.stdout)
            self.assertNotIn("note: the findings above", r.stdout, "never also told it does not set the exit code")
            if not flags:
                self.assertIn("note: the other findings above", r.stdout, "the fixture's ontology finding")
            self.assertNotIn("Traceback", r.stderr)

    def test_index_graph_and_the_bridge_fail_closed_as_for_a_broken_config(self):
        r = run("index", "--vault", str(self.v))
        self.assertEqual(r.returncode, 0, r.stderr)
        index = (self.v / "index.md").read_text(encoding="utf-8")
        self.assertNotIn("](04-areas/", index)
        self.assertNotRegex(index, r"(?m)^\* \[")
        r = run("graph", "build", "--vault", str(self.v))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run("graph", "query", "select id from nodes where kind = 'note'", "--json", "--vault", str(self.v))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [], "every note redacted")
        g = bp.Guarded(ob.FsBackend(self.v), bp.Policy(audit_path=None), self.v)
        self.assertEqual(g.list_files(), [])
        with self.assertRaisesRegex(bp.PolicyError, re.escape(MOVED_ERROR)):
            g.search("kestrel")
        with self.assertRaises(bp.PolicyError):
            g.read_note(OPEN_REL)
        self.assertEqual([n for n in g.graph().nodes.values() if n.kind == "note"], [])

    def test_llm_ask_and_the_selftest_refuse_with_the_fix(self):
        r = run("llm", "ask", "kestrel", "--dry-run", "--search-provider", "naive", "--vault", str(self.v))
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn(f"refused: {MOVED_ERROR}", r.stderr)
        r = subprocess.run([sys.executable, str(ROOT / "mcp/vault_bridge.py"), "--vault", str(self.v), "--selftest", "--no-audit"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"selftest failed: search: {MOVED_ERROR}", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_policy_export_refuses_with_the_fix(self):
        r = run("policy", "export", "--vault", str(self.v))
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(r.stdout, "")
        self.assertIn(f"refused: {MOVED_ERROR} — nothing is exported", r.stderr)

    def test_agent_settings_refuses_and_writes_nothing(self):
        (self.v / OLD).replace(self.v / NEW)
        self.assertEqual(agent(self.v, "--apply").returncode, 0)
        before = ((self.v / SETTINGS).read_bytes(), (self.v / MANIFEST).read_bytes())
        to_old_place(self.v)
        for flags in (("--apply",), ("--check",), ()):
            with self.subTest(flags=flags):
                r = agent(self.v, *flags)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn(f"refused: {MOVED_ERROR} — no settings are generated", r.stderr)
                self.assertEqual(((self.v / SETTINGS).read_bytes(), (self.v / MANIFEST).read_bytes()), before)
        self.assertEqual(kitagent.doctor_row(self.v), (SETTINGS, f"cannot check: {MOVED_ERROR}"))
        self.assertEqual(migrate(self.v, "--apply").returncode, 0, "migrate works on a vault the readers refuse")
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ("04-Areas/Board",))
        self.assertEqual(agent(self.v, "--check").returncode, 0)


class Migrate(_Vault):
    def setUp(self):
        super().setUp()
        self.bytes = b"# my floors\r\n" + CONFIG.encode() + b'collection: "caf\xc3\xa9"\r\n'
        (self.v / NEW).unlink()
        (self.v / ".kit").mkdir(exist_ok=True)
        (self.v / OLD).write_bytes(self.bytes)
        self.gitignore = "# mine\r\n*.pdf\r\n" + OLD_INIT_BLOCK + ".obsidian/cache\nprivate/"
        (self.v / ".gitignore").write_text(self.gitignore, encoding="utf-8", newline="")

    def state(self) -> tuple:
        def read(rel):
            p = self.v / rel
            return p.read_bytes() if p.exists() else None
        return read(NEW), read(OLD), read(OLD + ".migrated"), read(".gitignore")

    def test_dry_run_apply_and_a_second_run(self):
        before = self.state()
        r = migrate(self.v)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would move .kit/config.yml to .okf-vault-kit.yaml", r.stdout)
        self.assertIn("would update .gitignore", r.stdout)
        self.assertIn("dry run: nothing written", r.stdout)
        self.assertEqual(self.state(), before, "a dry run writes nothing")
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("moved .kit/config.yml to .okf-vault-kit.yaml", r.stdout)
        self.assertIn("updated .gitignore", r.stdout)
        new, old, aside, gi = self.state()
        self.assertEqual((new, old, aside), (self.bytes, None, None), "moved, bytes and all")
        self.assertEqual(gi.decode(), "# mine\r\n*.pdf\r\n" + NEW_INIT_BLOCK + ".obsidian/cache\nprivate/",
                         "only init's block changes; the rest, line endings included, stays")
        self.assertEqual(sorted(p.name for p in self.v.iterdir() if p.name.startswith(".okf")), [NEW], "no temp file left")
        self.assertEqual(kitlib.confidentiality_policy(self.v).declared_folders, ("04-Areas/Board",))
        after = self.state()
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing to do", r.stdout)
        self.assertEqual(self.state(), after)

    def test_a_gitignore_without_the_block_is_left_alone(self):
        mine = b"# my own rules\r\n.kit/\r\n*.pdf"
        (self.v / ".gitignore").write_bytes(mine)
        self.assertEqual(migrate(self.v, "--apply").returncode, 0)
        self.assertEqual((self.v / ".gitignore").read_bytes(), mine)
        (self.v / ".gitignore").unlink()
        self.assertIn("nothing to do", migrate(self.v).stdout, "no .gitignore at all")

    def test_only_the_gitignore_left_is_finished_too(self):
        (self.v / OLD).replace(self.v / NEW)          # moved by hand, or a run stopped after the move
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("moved", r.stdout)
        self.assertIn("updated .gitignore", r.stdout)
        self.assertIn("nothing to do", migrate(self.v).stdout)

    def test_both_files_are_refused_without_force(self):
        write(self.v, NEW, "collection: other\n")
        before = self.state()
        for flags in ((), ("--apply",)):
            r = migrate(self.v, *flags)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("refused: both .okf-vault-kit.yaml and .kit/config.yml exist", r.stderr)
            self.assertIn("--force", r.stderr)
            self.assertEqual(self.state(), before)

    def test_force_sets_the_old_file_aside_and_says_so(self):
        write(self.v, NEW, "collection: other\n")
        r = migrate(self.v, "--force")
        self.assertIn("would set aside .kit/config.yml as .kit/config.yml.migrated", r.stdout)
        r = migrate(self.v, "--force", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("set aside .kit/config.yml as .kit/config.yml.migrated, not deleted", r.stdout)
        new, old, aside, _ = self.state()
        self.assertEqual((new, old, aside), (b"collection: other\n", None, self.bytes))
        self.assertIn("nothing to do", migrate(self.v, "--force", "--apply").stdout)

    def test_force_never_writes_over_a_file_set_aside_before(self):
        write(self.v, NEW, "collection: other\n")
        (self.v / (OLD + ".migrated")).write_bytes(b"earlier\n")
        before = self.state()
        r = migrate(self.v, "--force", "--apply")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn(".kit/config.yml.migrated exists already", r.stderr)
        self.assertEqual(self.state(), before)

    def test_an_old_copy_with_the_same_bytes_is_what_a_stopped_run_leaves_and_is_removed(self):
        (self.v / NEW).write_bytes(self.bytes)
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed .kit/config.yml: it holds the same bytes", r.stdout)
        self.assertEqual(self.state()[:3], (self.bytes, None, None))

    def test_a_gitignore_rule_it_cannot_rewrite_is_named_not_called_gone(self):
        """Only init's exact block is rewritten. A keep rule in any other shape, or a .gitignore that
        is a link, is left for the user, and the output says so rather than "no rule is left"."""
        (self.v / OLD).replace(self.v / NEW)
        for keep in ("!.kit/config.yml", "!/.kit/config.yml"):
            rules = f"/.kit/*\n{keep}\n"
            with self.subTest(keep=keep):
                (self.v / ".gitignore").write_text(rules, encoding="utf-8", newline="")
                for flags in ((), ("--apply",)):
                    r = migrate(self.v, *flags)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertNotIn("rule for it is left", r.stdout)
                    self.assertIn("by hand", r.stdout)
                    self.assertIn(f"`{keep}`", r.stdout)
                self.assertEqual((self.v / ".gitignore").read_text(encoding="utf-8"), rules)
        (self.v / ".gitignore").unlink()
        (self.v / "elsewhere").write_text(self.gitignore, encoding="utf-8", newline="")
        symlink(self, self.v / ".gitignore", "elsewhere")
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("rule for it is left", r.stdout)
        self.assertIn("it is a link", r.stdout)
        self.assertEqual((self.v / "elsewhere").read_bytes(), self.gitignore.encode())

    def test_it_says_to_upgrade_every_machine_before_the_old_file_goes(self):
        """A kit before #135 reads only `.kit/config.yml`, and a missing one means no floors: a
        bridge started before the upgrade, or a clone on an older kit, would apply none."""
        r = migrate(self.v)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("before --apply: upgrade the kit on every machine and restart any running bridge", r.stdout)
        r = migrate(self.v, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        # The old file is gone by then: a bridge started before the upgrade already serves without floors.
        self.assertIn("now: restart any running bridge", r.stdout)
        self.assertIn("before you push this: upgrade the kit on every machine", r.stdout)
        self.assertNotIn("restart any running bridge", migrate(self.v).stdout, "nothing to do: nothing to say")

    def test_the_sample_vault_is_refused_without_vault(self):
        r = run("config", "migrate", "--apply")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("refused: no vault given", r.stderr)
        r = run("config", "migrate", "--apply", "--force")
        self.assertEqual(r.returncode, 2, r.stdout)
        r = run("config", "migrate")
        self.assertEqual(r.returncode, 0, "a dry run reads the sample, as other dry runs do")
        self.assertIn("note: reading the kit's sample vault", r.stderr)
        self.assertFalse((VAULT / NEW).exists())

    def test_a_shortened_flag_is_refused(self):
        r = migrate(self.v, "--app")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.state()[1], self.bytes)


def to_old_settings(vault: Path, open_mode: bool) -> None:
    """Rewrite settings.json and the manifest into what a kit before #135 wrote: the config at
    `.kit/config.yml`, and the files in `.kit/` denied one by one rather than the folder whole."""
    old_reads = ["Read(./.kit/agent-settings/**)", "Read(./.kit/graph.*)", "Read(./.kit/bridge-audit.jsonl)",
                 "Read(./.kit/proposals/**)"]
    old_sbx = ["./.kit/agent-settings", "./.kit/graph.*", "./.kit/bridge-audit.jsonl", "./.kit/proposals"]

    def swap(entries: list, new_old: dict) -> list:
        out = []
        for e in entries:
            out += new_old.get(e, [e])
        return out
    deny = {"Edit(./.okf-vault-kit.yaml)": ["Edit(./.kit/config.yml)"]}
    sbx = {"./.okf-vault-kit.yaml": ["./.kit/config.yml"]}
    if not open_mode:          # in allow-open mode `./` covered .kit, and only `.kit` inside an open folder was listed
        deny["Read(./.kit/**)"] = old_reads
        sbx["./.kit"] = old_sbx
    s = read_settings(vault)
    m = json.loads((vault / MANIFEST).read_text(encoding="utf-8"))
    fs = s["sandbox"]["filesystem"]
    s["permissions"]["deny"] = swap(s["permissions"]["deny"], deny)
    m["permissions.deny"] = swap(m["permissions.deny"], deny)
    for key in ("denyRead", "denyWrite", "allowRead"):
        if key in fs:
            fs[key] = swap(fs[key], sbx)
            m[f"sandbox.filesystem.{key}"] = swap(m[f"sandbox.filesystem.{key}"], sbx)
    write(vault, SETTINGS, json.dumps(s, indent=2) + "\n")
    write(vault, MANIFEST, json.dumps(m, indent=2) + "\n")


class AgentSettings(_Vault):
    def plan(self):
        return kitagent.claude_code_plan(self.v, kitagent.policy_export(self.v))

    def test_both_modes_name_the_new_file_and_deny_kit_whole(self):
        for config in (CONFIG, OPEN_CONFIG):
            with self.subTest(open_folders="open_folders" in config):
                write(self.v, NEW, config)
                plan = self.plan()
                self.assertIn("Edit(./.okf-vault-kit.yaml)", plan.deny)
                self.assertIn("./.okf-vault-kit.yaml", plan.deny_write)
                self.assertIn("./.kit/agent-settings", plan.deny_write, "the manifest stays write-protected")
                self.assertNotIn("Read(./.okf-vault-kit.yaml)", plan.deny, "the agent's own kit runs read it")
                self.assertEqual([e for e in plan.deny + plan.deny_write + plan.deny_read + plan.allow_read
                                  if ".kit/config.yml" in e], [])
                if "open_folders" in config:
                    self.assertEqual(plan.allow_read[-1], "./.okf-vault-kit.yaml")
                    self.assertIn(".kit", plan.guard["folders"])
                    self.assertNotIn("./.kit", plan.deny_read, "`./` covers it outside the open folders")
                else:
                    self.assertIn("Read(./.kit/**)", plan.deny)
                    self.assertIn("./.kit", plan.deny_read)
                    self.assertEqual([e for e in plan.deny + plan.deny_read if e.startswith(("Read(./.kit/", "./.kit/"))],
                                     ["Read(./.kit/**)"], "one entry for the folder, none per file")

    def test_settings_from_before_drift_once_then_apply_replaces_them_and_says_so(self):
        for config in (CONFIG, OPEN_CONFIG):
            with self.subTest(open_folders="open_folders" in config):
                write(self.v, NEW, config)
                self.assertEqual(agent(self.v, "--apply").returncode, 0)
                to_old_settings(self.v, "open_folders" in config)
                self.assertEqual(agent(self.v, "--check").returncode, 1, "drift")
                self.assertTrue(kitagent.doctor_row(self.v)[1].startswith("drift:"))
                r = agent(self.v, "--apply")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("are replaced once", r.stdout)
                s = read_settings(self.v)
                text = json.dumps(s)
                for gone in ("Edit(./.kit/config.yml)", "./.kit/config.yml", "./.kit/graph.*", "./.kit/proposals"):
                    self.assertNotIn(f'"{gone}"', text)
                self.assertIn("Edit(./.okf-vault-kit.yaml)", s["permissions"]["deny"])
                r = agent(self.v, "--apply")
                self.assertIn("nothing to do", r.stdout)
                self.assertNotIn("replaced once", r.stdout)
                self.assertEqual(agent(self.v, "--check").returncode, 0)
                self.assertEqual(kitagent.doctor_row(self.v)[1], "ok")


class TheBridge(_Vault):
    def setUp(self):
        super().setUp()
        write(self.v, NEW, "collection: mine\n")      # no floors, no open folders: the deny list decides

    def test_writes_to_the_config_are_refused_by_default(self):
        self.assertIn(NEW, bp.DEFAULT_DENY_WRITE)
        g = bp.Guarded(ob.FsBackend(self.v), bp.Policy(audit_path=None), self.v)
        with self.assertRaisesRegex(bp.PolicyError, r"writes to `\.okf-vault-kit\.yaml` are denied"):
            g._check_write("create_note", NEW)
        # The tools write notes, so the name gets `.md`: that look-alike is refused as well.
        for call in (lambda: g.create_note(NEW, "confidentiality: {}\n", overwrite=False),
                     lambda: g.create_note(".OKF-Vault-Kit.yaml", "x")):
            with self.assertRaisesRegex(bp.PolicyError, "denied by policy"):
                call()
        self.assertEqual((self.v / NEW).read_text(encoding="utf-8"), "collection: mine\n")
        self.assertFalse((self.v / (NEW + ".md")).exists())
        g.create_note("03-projects/allowed", "fine")         # the deny list is not a blanket refusal
        self.assertTrue((self.v / "03-projects/allowed.md").exists())

    def test_help_names_the_default_list(self):
        r = subprocess.run([sys.executable, str(ROOT / "mcp" / "vault_bridge.py"), "--help"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", check=False)
        if r.returncode != 0:
            self.skipTest("the bridge needs the MCP SDK to print its help")
        self.assertIn(",".join(bp.DEFAULT_DENY_WRITE), "".join(r.stdout.split()), "argparse wraps at a hyphen")


if __name__ == "__main__":
    unittest.main()
