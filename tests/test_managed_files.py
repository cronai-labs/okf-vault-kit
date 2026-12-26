"""The kit's own files in a vault, and the other half of `kit.py upgrade` (#141).

Three versions decide about each file: what the kit last wrote, what is there, and what this kit ships.
Nothing the user changed is written over. A vault from every release is upgraded here, from the release
tags, which CI fetches; without them (a release archive, a shallow clone) those tests skip.
"""
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kit
import kitgraph
import kitupgrade
from tests.helpers import ROOT, VAULT, kitlib
from tests.test_confidential_floor import symlink, write
from tests.test_schema_lock import main
from tests.test_upgrade import LOCK, _Vault, tree

RELEASES = ("v0.1.0", "v0.1.1", "v0.1.2", "v0.2.0", "v0.3.0", "v0.4.0")
TPL, SYS = "90-templates/meeting.md", "99-system/conventions.md"


def plain(rel: str) -> str:
    """A file of a numbered vault, as the template calls it."""
    return re.sub(r"^\d\d-", "", rel)


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", *args], cwd=ROOT, capture_output=True, check=False)


HAVE_TAGS = shutil.which("git") is not None and all(git("rev-parse", "-q", "--verify", f"{t}^{{commit}}").returncode == 0 for t in RELEASES)


class _Own(_Vault):
    """A vault whose kit files are recorded, and a newer kit made by changing a copy of the template."""

    def setUp(self):
        super().setUp()
        write(self.v, ".gitignore", kitupgrade.VAULT_GITIGNORE)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.kit = self.v.parent / "template"
        shutil.copytree(VAULT, self.kit)
        p = mock.patch.object(kitupgrade, "TEMPLATE", self.kit)
        p.start()
        self.addCleanup(p.stop)

    def ship(self, rel: str, extra: str = "\nNew in the kit.\n") -> bytes:
        p = self.kit / plain(rel)
        p.write_bytes((p.read_bytes() if p.exists() else b"---\ntype: template\ntitle: N\ndescription: D.\n---\n") + extra.encode())
        return kitupgrade.shipped(plain(rel), kitlib.ROLES)[1]

    def edit(self, rel: str, extra: str = "\nMine.\n") -> bytes:
        p = self.v / rel
        p.write_bytes(p.read_bytes() + extra.encode())
        return p.read_bytes()

    def read(self, rel: str) -> bytes:
        return (self.v / rel).read_bytes()


class ThreeWays(_Own):
    def test_a_file_you_did_not_change_is_updated(self):
        new = self.ship(TPL)
        before = tree(self.v)
        self.assertIn(f"would update 1 of the kit's own files: {TPL}", self.upgrade()[1])
        self.assertEqual(tree(self.v), before)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.assertEqual(self.read(TPL), new)
        self.assertEqual({k: v for k, v in tree(self.v).items() if k not in (TPL, LOCK)}, {k: v for k, v in before.items() if k not in (TPL, LOCK)})
        self.assertIn("nothing to do", self.upgrade("--apply")[1])
        self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
        self.assertEqual(tree(self.v), before)

    def test_a_file_only_you_changed_is_left_alone(self):
        mine = self.edit(TPL)
        self.assertIn("nothing to do", self.upgrade("--apply")[1])
        self.assertEqual(self.read(TPL), mine)

    def test_a_file_both_changed_gets_the_kits_version_beside_it_once(self):
        mine, new = self.edit(TPL), self.ship(TPL)
        code, out, _ = self.upgrade("--apply")
        self.assertEqual(code, 0)
        self.assertIn(f"wrote {TPL}.kit-new: you and the kit both changed this file", out)
        self.assertNotIn(".kit-new", out.split("git add ")[1], "it is to be merged, not committed")
        self.assertEqual((self.read(TPL), self.read(TPL + ".kit-new")), (mine, new))
        self.assertEqual(main("validate", "--strict", "--vault", str(self.v))[0], 0, "no note, so nothing to complain about")
        self.assertIn("nothing to do", self.upgrade("--apply")[1])
        (self.v / (TPL + ".kit-new")).unlink()
        self.assertIn("nothing to do", self.upgrade("--apply")[1], "merged or not, it was offered")
        newer = self.ship(TPL, "\nAnd again.\n")
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.assertEqual((self.read(TPL), self.read(TPL + ".kit-new")), (mine, newer))

    def test_a_merged_kit_version_that_is_gone_does_not_stop_the_undo(self):
        self.edit(TPL)
        self.ship(TPL)
        new = self.ship(SYS)
        before = tree(self.v)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        (self.v / (TPL + ".kit-new")).unlink()
        self.assertEqual(self.read(SYS), new)
        code, _, err = self.upgrade("--rollback", "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(tree(self.v), before)

    def test_a_kit_version_you_are_merging_is_not_written_over(self):
        self.edit(TPL)
        self.ship(TPL)
        self.upgrade("--apply")
        half = self.edit(TPL + ".kit-new", "half merged\n")
        self.ship(TPL, "\nAnd again.\n")
        out = self.upgrade("--apply")[1]
        self.assertIn(f"left alone: {TPL}.kit-new was edited", out)
        self.assertEqual(self.read(TPL + ".kit-new"), half)
        (self.v / (TPL + ".kit-new")).unlink()
        self.assertIn(f"would write {TPL}.kit-new", self.upgrade()[1], "offered once it is out of the way")

    def test_a_deleted_file_stays_deleted_and_a_new_one_is_added(self):
        (self.v / TPL).unlink()
        self.ship(TPL)
        self.ship("90-templates/brand-new.md")
        code, out, _ = self.upgrade("--apply")
        self.assertEqual(code, 0)
        self.assertIn("added 1 of the kit's own files: 90-templates/brand-new.md", out)
        self.assertFalse((self.v / TPL).exists())
        (self.v / "90-templates/brand-new.md").unlink()
        self.assertIn("nothing to do", self.upgrade("--apply")[1])

    def test_your_handle_and_line_endings_are_no_changes_and_are_kept(self):
        was = b"by: human:me"
        for handle in ("human:ada", "human:jörg+x@example.org"):
            now = f"by: {handle}".encode()
            for rel in kitupgrade.own_files(VAULT):
                p = self.v / kitupgrade.in_names(rel, kitlib.ROLES)
                p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(was, now).replace(b"\n", b"\r\n"))
            self.assertIn("nothing to do", self.upgrade("--apply")[1], handle)
            new = self.ship(SYS)
            self.assertEqual(self.upgrade("--apply")[0], 0)
            self.assertEqual(self.read(SYS), new.replace(b"by: human:me", now).replace(b"\n", b"\r\n"))
            was = now

    def test_a_vault_with_its_own_folder_names_is_updated_in_them(self):
        (self.v / "90-templates").rename(self.v / "forms")
        write(self.v, kitlib.CONFIG_REL, "layout:\n  templates: forms\n")
        new = self.ship(TPL, "\nSee [t](../templates/daily.md) in `templates/`.\n")
        code, _, err = self.upgrade("--apply")
        self.assertEqual(code, 0, err)
        self.assertFalse((self.v / TPL).exists())
        self.assertEqual(self.read("forms/meeting.md"), new.replace(b"90-templates", b"forms"))
        self.assertIn(b"forms", self.read("99-system/conventions.md"))
        self.assertIn("nothing to do", self.upgrade("--apply")[1])
        write(self.v, "forms/meeting.md", "mine\n")
        self.ship(TPL, "\nNewer.\n")
        self.assertIn(f"forms/meeting.md{kitupgrade.NEW_SUFFIX}", self.upgrade("--apply")[1])
        self.assertEqual(self.read("forms/meeting.md"), b"mine\n")

    def test_a_name_the_templates_links_could_not_follow_is_told_and_left_alone(self):
        (self.v / "90-templates").rename(self.v / "my forms")
        write(self.v, kitlib.CONFIG_REL, "layout:\n  templates: my forms\n")
        before = self.read("my forms/meeting.md")
        self.ship(TPL)
        for _ in range(2):
            code, out, _ = self.upgrade("--apply")
            self.assertEqual(code, 0)
            self.assertRegex(out, r"\d+ of the kit's own files are not updated")
        self.assertEqual(self.read("my forms/meeting.md"), before)
        self.assertFalse((self.v / TPL).exists())

    def test_a_link_in_the_place_of_a_file_is_left_alone_and_the_rest_goes_on(self):
        (self.v / TPL).rename(self.v / "mine.md")
        symlink(self, self.v / TPL, str(Path("..") / "mine.md"))
        self.ship(TPL)
        new = self.ship(SYS)
        out = self.upgrade("--apply")[1]
        self.assertIn(f"left alone: {TPL} is a link", out)
        self.assertEqual(self.read(SYS), new)

    def test_doctor_counts_and_names_nothing(self):
        def row() -> str:
            out = main("doctor", "--base-url", "http://127.0.0.1:9/v1", "--vault", str(self.v))[1]
            return re.search(r"(?m)^kit files +(.*)$", out).group(1)
        self.assertTrue(row().startswith("ok"))
        self.ship(TPL)
        self.assertEqual(row(), "1 to update, `kit.py upgrade` shows them")
        self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0, "an older template is no illness")

    def test_init_force_records_what_it_wrote(self):
        self.edit(TPL)
        with mock.patch.object(kitupgrade, "TEMPLATE", VAULT):
            self.assertEqual(main("init", "--target", str(self.v), "--no-qmd", "--force")[0], 0)
            self.assertIn("nothing to do", self.upgrade("--apply")[1])


class TheCheck(_Own):
    def test_an_upgrade_that_would_break_the_vault_is_not_made(self):
        self.ship(SYS, "\n[gone](nowhere.md)\n")
        before = tree(self.v)
        for flags in ((), ("--apply",)):
            code, out, err = self.upgrade(*flags)
            self.assertEqual(code, 2)
            self.assertIn("1 new error(s)", out)
            self.assertIn("nowhere.md", out)
            self.assertIn("nothing was written", err)
        self.assertEqual(tree(self.v), before)
        self.assertEqual(self.upgrade("--apply", "--force")[0], 0)

    def test_what_was_wrong_before_does_not_stop_it(self):
        write(self.v, "03-projects/bad.md", "no frontmatter, and a [link](nowhere.md)\n")
        write(self.v, "03-projects/out.md", "---\ntype: note\ntitle: T\ndescription: D.\n---\n[bill](../../outside/bill.pdf)\n")
        write(self.v.parent, "outside/bill.pdf", "x")
        write(self.v, "08-resources/attachments/big.pdf", "x")
        write(self.v, "03-projects/in.md", "---\ntype: note\ntitle: T\ndescription: D.\n---\n[f](../08-resources/attachments/big.pdf)\n")
        self.ship(SYS)
        code, out, err = self.upgrade("--apply")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("new from `validate`", out)

    def test_the_copy_is_judged_like_the_vault_itself(self):
        """A lock file left empty there made every vault look broken beforehand, which hides what is new."""
        with tempfile.TemporaryDirectory(prefix="okf-kit-") as tmp:
            copy = Path(tmp).resolve() / "v"
            kitupgrade._copy_for_check(self.v, copy)
            self.assertEqual(kitupgrade._findings(copy), kitupgrade._findings(self.v))
            self.assertEqual(kitlib.vault_schema(copy), kitlib.vault_schema(self.v))

    def test_the_copy_it_judges_is_gone_afterwards_and_the_vault_untouched(self):
        self.ship(SYS)
        seen = []
        real = tempfile.TemporaryDirectory

        def note(*a, **k):
            seen.append(real(*a, **k))
            return seen[-1]
        before = tree(self.v)
        with mock.patch.object(kitupgrade.tempfile, "TemporaryDirectory", note):
            self.upgrade()
        self.assertTrue(seen)
        self.assertFalse([t.name for t in seen if Path(t.name).exists()], "it holds the notes")
        self.assertEqual(tree(self.v), before)


class GitIgnore(_Vault):
    def after(self, text: bytes | None) -> bytes | None:
        gi = self.v / ".gitignore"
        gi.unlink(missing_ok=True)
        if text is not None:
            gi.write_bytes(text)
        self.assertEqual(self.upgrade("--apply")[0], 0)
        return gi.read_bytes()

    def test_a_vault_without_one_gets_inits(self):
        self.assertEqual(self.after(None).decode(), kitupgrade.VAULT_GITIGNORE)

    def test_an_existing_one_gets_the_one_line_and_keeps_the_rest(self):
        self.assertEqual(self.after(b"*.pdf\r\n.kit/graph*"), b"*.pdf\r\n.kit/graph*\r\n"
                         b"# per-machine kit state, with copies of notes in it\r\n.kit/\r\n")
        for there in (b".kit/\n", b"/.kit\n", b".kit/*\n!.kit/mine.json\n", b"\xff\xfe"):
            self.assertEqual(self.after(there), there)


@unittest.skipUnless(HAVE_TAGS, "needs the release tags")
class EveryRelease(_Vault):
    def released(self, tag: str, actor: str = "human:ada") -> None:
        """A vault as that release's `init` left it."""
        shutil.rmtree(self.v)
        self.v.mkdir()
        data = git("archive", "--format=tar", tag, "vault").stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(self.v.parent / "x", filter="data")
        for p in (self.v.parent / "x" / "vault").iterdir():
            p.rename(self.v / p.name)
        shutil.rmtree(self.v.parent / "x")
        for p in self.v.rglob("*.md"):
            p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"by: human:me", f"by: {actor}".encode()))
        if tag == "v0.4.0":
            write(self.v, kitlib.CONFIG_REL, "collection: mine\n")
            write(self.v, LOCK, '{"schema": 2, "kit": "0.4.0"}')
            write(self.v, ".gitignore", kitupgrade.VAULT_GITIGNORE)
        else:
            write(self.v, kitlib.LEGACY_CONFIG_REL, "collection: mine\n")

    def test_it_upgrades_without_a_conflict_and_comes_back_byte_for_byte(self):
        for tag in RELEASES:
            with self.subTest(tag):
                self.released(tag)
                before = tree(self.v)
                code, out, err = self.upgrade("--apply")
                self.assertEqual(code, 0, out + err)
                self.assertEqual([p.name for p in self.v.rglob("*.kit-new")], [], "nobody edited anything")
                for rel, want in (kitupgrade.shipped(rel, kitlib.ROLES) for rel in kitupgrade.own_files()):
                    want = want.replace(b"\r\n", b"\n").replace(b"by: human:me", b"by: human:ada")
                    self.assertEqual((self.v / rel).read_bytes(), want, rel)
                self.assertEqual(main("doctor", "--check", "--vault", str(self.v))[0], 0)
                self.assertIn("nothing to do", self.upgrade("--apply")[1])
                self.assertEqual(self.upgrade("--rollback", "--apply")[0], 0)
                self.assertEqual(tree(self.v), before)

    def test_an_edited_file_of_an_old_release_is_kept(self):
        self.released("v0.1.0")
        for rel in (SYS, TPL):                      # the kit changed the first since, and never the second
            (self.v / rel).write_bytes((self.v / rel).read_bytes() + b"\nMine.\n")
        mine = {rel: (self.v / rel).read_bytes() for rel in (SYS, TPL)}
        self.assertEqual(self.upgrade("--apply")[0], 0)
        self.assertEqual({rel: (self.v / rel).read_bytes() for rel in mine}, mine)
        self.assertEqual([p.name for p in self.v.rglob("*.kit-new")], [Path(SYS).name + ".kit-new"])

    def test_the_table_of_released_versions_is_what_the_tags_hold(self):
        own = {kitupgrade.in_names(rel, kitlib.ROLES) for rel in kitupgrade.own_files()}
        want: dict[str, list[str]] = {}
        for n, tag in enumerate(RELEASES):
            for rel in sorted(own):
                r = git("show", f"{tag}:vault/{rel}")
                if r.returncode == 0:
                    seen = want.setdefault(rel, [""] if n else [])     # "": it came after the first release
                    if (f := kitupgrade.fingerprint(r.stdout)) not in seen:
                        seen.append(f)
        self.assertEqual(json.loads(kitupgrade.HISTORY.read_text(encoding="utf-8")), want)


class NothingChangesUnseen(unittest.TestCase):
    """What an older kit would misread, or an upgrade would miss, has to be decided by whoever changes it."""

    # Yours from the first day: a start for your notes, examples, and settings Obsidian rewrites itself.
    USERS = re.compile(r"\.obsidian/|home/[^/]+\.md$|(?:journal|meetings|projects|areas|people|decisions|knowledge|resources|archive)/|Inbox\.md$|index\.md$|log\.md$")

    def test_every_file_of_the_template_is_the_kits_or_the_users(self):
        own = set(kitupgrade.own_files(VAULT))
        tracked = [p.relative_to(VAULT).as_posix() for p in VAULT.rglob("*") if p.is_file()]
        unsorted_ = [r for r in tracked if r not in own and not self.USERS.match(r) and not r.startswith(".kit/") and "/.DS_Store" not in r]
        self.assertEqual(unsorted_, [], "say in kitupgrade.OWN whether an upgrade updates it, or here that it is the user's")

    def test_a_changed_format_needs_a_decision(self):
        """The formats at each schema number. If this fails, a format changed: CONTRIBUTING.md, "Changing what is
        in a vault", says when it needs a new SCHEMA_VERSION and a migration. Then put the new value here."""
        formats = {
            "roles": kitlib.ROLES, "hubs": kitlib.HUBS, "confidentiality": kitlib.CONFIDENTIALITY_KEYS,
            "places": [kitlib.CONFIG_REL, kitlib.LOCK_REL, kitupgrade.DATA_REL], "gitignore": kitupgrade.VAULT_GITIGNORE,
            "ontology": [kitgraph.ONTOLOGY_SECTIONS, kitgraph.EDGE_KEYS, kitgraph.CLASS_KEYS], "okf": kitlib.OKF_VERSION,
            "lock": self.lock_keys(),
        }
        value = hashlib.sha256(json.dumps(formats, sort_keys=True).encode()).hexdigest()[:16]
        self.assertEqual((kitlib.SCHEMA_VERSION, value), (3, "5599a0e15a0a6f84"))

    @staticmethod
    def lock_keys() -> list[str]:
        with tempfile.TemporaryDirectory(prefix="okf-kit-") as tmp:
            target = Path(tmp) / "v"
            with mock.patch.object(kit, "_qmd", lambda: None):
                main("init", "--target", str(target), "--no-qmd")
            main("upgrade", "--apply", "--vault", str(target))
            return sorted(json.loads((target / LOCK).read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
