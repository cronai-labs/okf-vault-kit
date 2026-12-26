#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0"]
# ///
"""kit — the OKF Vault Kit command line (macOS, Windows, Linux; Python 3.11+).

  python kit.py doctor                      environment and tooling check
  python kit.py doctor --check --vault DIR  one health verdict for a vault: exit 1 when it is not healthy
  python kit.py init --target ~/Notes/vault --actor human:you
  python kit.py validate [--vault DIR]      OKF conformance + link check
  python kit.py index [--vault DIR]         regenerate the OKF root index.md
  python kit.py mcp-config --client lmstudio --vault ~/Notes/vault [--write]
  python kit.py llm smoke                   ping the local model endpoint
  python kit.py llm ask "question"          qmd search -> local LLM, with citations
  python kit.py log "message"               append to the vault's OKF log.md
  python kit.py test                        run the end-to-end test suite
  python kit.py graph build|export|query|neighbors|path|pack   the vault as an explicit graph (.kit/graph.*)
  python kit.py reconcile [--apply]         hub tables vs. notes, derived-state conflicts
  python kit.py todos [--digest] [--sync-done]   surface and reconcile every open task
  python kit.py minutes recap.txt --title "Sync"  file a recap as a meeting note
  python kit.py proposals list|show|apply|reject   human-in-the-loop writes from a --propose bridge (docs/security.md)
  python kit.py policy export [--out FILE]  what is confidential and what is open, as JSON
  python kit.py agent-settings claude-code [--apply|--check|--remove]   deny it to Claude Code's own tools, or allow only the open folders (docs/security.md §5)
  python kit.py upgrade [--apply] [--rollback]   bring a vault made with an older kit to this one's formats
  python kit.py layout --to plain|numbered [--apply]   rename the folders, 05-people to people, and what points at them
  python kit.py config migrate [--apply] [--force]   move the kit config from .kit/config.yml to .okf-vault-kit.yaml

Every command also runs as `uv run kit.py ...` with no manual dependency setup (inline script metadata above).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fnmatch
import functools
import importlib.metadata
import itertools
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import kitagent  # noqa: E402
import kitgraph  # noqa: E402
import kitlayout  # noqa: E402
import kitlib  # noqa: E402
import kitproviders  # noqa: E402
import kitrecon  # noqa: E402
import kitredact  # noqa: E402
import kitupgrade  # noqa: E402

TEMPLATE_VAULT = ROOT / "vault"
QMD_MASK = "{*.md,!(_*)/**/*.md}"   # every markdown file except the tool-private `_`-prefixed folders
DEFAULT_BASE_URL = os.environ.get("KIT_LLM_BASE_URL", "http://localhost:1234/v1")
DEFAULT_MODEL = os.environ.get("KIT_LLM_MODEL", "")
IS_WINDOWS = platform.system() == "Windows"


def _vault(arg: str | None, write: bool = False, any_schema: bool = False) -> Path:
    """The vault a command acts on: --vault, else KIT_VAULT, else the kit's own sample (#114).

    The sample is a fallback for reading only. A command that writes refuses it unless it was
    named, because the template is what every later `init` copies and a release archive has no
    git to undo a change with; `--vault vault` (what `make lint` passes) is a deliberate choice.
    A reader says on stderr that it read the sample, so an answer about the sample is never
    taken for one about the user's own notes, and stdout stays the command's output.

    A vault whose schema this kit does not know, or no longer reads, is refused here (#146), for
    readers and writers and whatever --show-confidential says: read anyway, every note would be hidden,
    and `index` would write an index with none in it. `any_schema` is for the commands that diagnose or
    repair such a vault.
    """
    named = arg or os.environ.get("KIT_VAULT")
    p = Path(named or TEMPLATE_VAULT).expanduser().resolve()
    if not _vault_given(arg):
        if write:
            print(f"refused: no vault given, and this command writes — it will not change the kit's own sample vault "
                  f"({p}). Pass --vault ~/Notes/vault or set KIT_VAULT; to change the sample itself, pass --vault {p}",
                  file=sys.stderr)
            sys.exit(2)
        print(f"note: reading the kit's sample vault ({p}) — pass --vault or set KIT_VAULT to read yours", file=sys.stderr)
    if not p.exists():
        sys.exit(f"vault not found: {p}")
    refused = None if any_schema else kitlib.vault_schema(p).error
    if refused:
        sys.exit(_refuse(refused))
    _warn_undecodable(p)
    return p


def _vault_given(arg: str | None) -> bool:
    """True when the user named the vault (--vault or KIT_VAULT), False on the sample fallback."""
    return bool(arg or os.environ.get("KIT_VAULT"))


def _warn_undecodable(vault: Path) -> None:
    """Name the files every reader skips, once, before the command runs.

    `kitlib.load_vault` drops a note it cannot decode so that one file cannot take out the whole
    command; that is only safe because this line says it happened. Every vault command comes
    through `_vault`, so there is no path where a file goes missing unannounced. Paths are fine
    here — this is the user's own terminal, not the doctor report, which carries none.
    """
    skipped = kitlib.undecodable(vault)
    if not skipped:
        return
    more = f" (+{len(skipped) - 1} more)" if len(skipped) > 1 else ""
    print(f"warning: skipping {len(skipped)} file(s) that are not valid UTF-8: {skipped[0]}{more}"
          " — re-save as UTF-8 (PowerShell: `Set-Content -Encoding utf8`)", file=sys.stderr)


def _which(name: str) -> str | None:
    return shutil.which(name)


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, **kw)


def _qmd() -> str | None:
    """Absolute path to qmd, or None.

    Always spawn the resolved path: on Windows `CreateProcess` only appends `.exe`, so a
    `qmd.cmd` shim — which is exactly what `npm install -g` produces — is not found when the
    bare name is passed to subprocess.
    """
    return shutil.which("qmd")


# ---------------------------------------------------------------- doctor

def _schema_row(schema: kitlib.VaultSchema, moved: bool, pending: str | None = None) -> str:
    if schema.error and not moved:
        return f"FAIL: {schema.error} — every command refuses this vault until then"
    if moved:
        return "FAIL: the kit config is at its old place, which is schema 1 (see kit config)"
    if pending:
        return f"WARNING: {pending}"
    if not schema.recorded:
        return (f"ok — schema {schema.number}, inferred: there is no {kitlib.LOCK_REL} "
                f"(`{kitlib.CONFIG_MIGRATE} --apply` writes it)")
    return f"ok — schema {schema.number}" + (f", written by kit {schema.kit}" if schema.kit else "")


def _bridge_kit_schema(script: Path) -> int | None:
    """The newest schema the kit around a bridge script knows; None when that cannot be told.

    Read as text, never imported: it is another version's code. A kit without the constant is one from
    before it, which knows schema 1 only.
    """
    if not script.is_absolute() or not script.is_file():
        return None
    if script.resolve().parent.parent == ROOT:
        return kitlib.SCHEMA_VERSION
    try:
        text = (script.resolve().parent.parent / "kitlib.py").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = re.search(r"^SCHEMA_VERSION = ([0-9]{1,6})\b", text, re.MULTILINE)
    return int(m.group(1)) if m else 1


def _same_folder(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a.expanduser(), b)
    except (OSError, ValueError, RuntimeError):
        return False


def _mcp_registrations(vault: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    """(client, folder its relative paths start from, servers) for every client config that can be read:
    the clients `mcp-config` writes, the vault's own `.mcp.json`, and Claude Code's `~/.claude.json`,
    which holds servers for every project and for single ones. Read only; a file of any other shape is skipped."""
    def load(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    found = [(c, Path.home(), load(_mcp_config_path(c)).get("mcpServers")) for c in MCP_CLIENTS]
    found.append((".mcp.json", vault, load(vault / ".mcp.json").get("mcpServers")))
    claude = load(Path.home() / ".claude.json")
    found.append(("claude-code", Path.home(), claude.get("mcpServers")))
    projects = claude.get("projects")
    for folder, project in projects.items() if isinstance(projects, dict) else ():
        found.append(("claude-code", Path(folder), project.get("mcpServers") if isinstance(project, dict) else None))
    return [(client, base, servers) for client, base, servers in found if isinstance(servers, dict)]


def _registered_bridges(vault: Path) -> tuple[list[str], list[str]]:
    """(problems, notes) about the bridges MCP clients start for this vault (#146).

    A bridge installed from an older kit reads the vault without knowing that its formats changed, and
    nothing in the vault can stop one from before the lock file. Names the client only, never a path.
    """
    number = kitlib.vault_schema(vault).number
    problems, notes = [], []
    for client, base, servers in _mcp_registrations(vault):
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if name in ("okf-vault", LEGACY_SERVER) and entry.get("url"):
                note = f"{client} reaches a bridge by URL; which vault and kit it serves cannot be told from here"
                notes += [note] if note not in notes else []
                continue
            argv = [str(a) for a in entry.get("args") or ()] if isinstance(entry.get("args"), list) else []
            script = next((a for a in argv if re.search(r"(^|[/\\])(vault|obsidian)_bridge\.py$", a)), None)
            served = next((b for a, b in itertools.pairwise(argv) if a == "--vault"),
                          next((a.split("=", 1)[1] for a in argv if a.startswith("--vault=")), None))
            if script is None or served is None or not _same_folder(base / served, vault):
                continue
            knows = _bridge_kit_schema(base / script)
            fix = "register this kit's with `kit.py mcp-config`" if client in MCP_CLIENTS else "point it at a current kit"
            if knows is None:
                problems.append(f"{client} registers a bridge for this vault whose kit cannot be found; {fix}")
            elif number is not None and knows < number:
                problems.append(f"{client} registers a bridge for this vault from a kit that knows schemas up to {knows}, "
                                f"and the vault has {number}; {fix}")
    return problems, notes


def _doctor_check(args) -> int:
    """`doctor --check`: is this vault healthy? One verdict, exit 1 when it is not (#146).

    For a git hook or CI, so nothing about the machine's tools or the model endpoint, and never an
    answer about the kit's sample when the user's vault was not named. Counts, not paths.
    """
    if not _vault_given(args.vault):
        return _refuse("no vault given, and a verdict on the kit's own sample would say nothing about yours. "
                       "Pass --vault ~/Notes/vault or set KIT_VAULT")
    vault = _vault(args.vault, any_schema=True)
    schema = kitlib.vault_schema(vault)
    problems, checked = [], 0
    if schema.error:
        problems.append(schema.error)         # a kit that does not know the formats does not judge them
    else:
        if pending := kitlib.schema_pending(vault):
            problems.append(pending)
        okf = kitlib.validate_okf(vault)
        checked = okf.checked
        fails = _validate_failures(vault, okf, kitgraph.check_ontology_file(vault))
        if fails.config:
            problems.append(f"{kitlib.CONFIG_REL} is broken, so every reader hides every note (`kit.py validate` says why)")
        elif notice := kitlib.config_notice(vault):
            problems.append(notice)           # also what a `config migrate` stopped halfway leaves
        if fails.conformance:
            problems.append(f"{len(okf.errors)} OKF conformance error(s) (`kit.py validate` lists them)")
        if fails.security:
            problems.append(f"{kitgraph.ontology_rel(vault)} has an alias of `sensitivity`, which every reader ignores "
                            "(`kit.py validate` names it)")
        settings = "ok" if fails.config else kitagent.doctor_row(vault)[1]
        if settings not in ("ok", "-"):
            problems.append(f"agent settings: {settings}")
    bridges, notes = _registered_bridges(vault)
    problems += bridges
    for p in problems:
        print(f"FAIL  {p}")
    for n in notes:
        print(f"note  {n}")
    if problems:
        print(f"unhealthy: {len(problems)} problem(s)")
        return 1
    print(f"healthy: schema {schema.number}{'' if schema.recorded else ' (inferred)'}, {checked} notes")
    return 0


def cmd_doctor(args) -> int:
    if args.check:
        return _doctor_check(args)
    rows: list[tuple[str, str, str]] = []
    rows.append(("kit", kitlib.KIT_VERSION, "ok"))
    py_ok = sys.version_info >= (3, 11)
    rows.append(("python", sys.version.split()[0], "ok" if py_ok else "need 3.11+"))
    for tool, hint in [
        ("bun", "runtime for qmd: brew install oven-sh/bun/bun | winget install Oven-sh.Bun"),
        ("uv", "runs kit.py and the bridge with managed deps: brew install uv | winget install astral-sh.uv"),
        ("qmd", "bun install -g @tobilu/qmd   (npm install -g @tobilu/qmd also works)"),
        ("node", "optional — only if you install qmd through npm instead of bun"),
        ("obsidian", "official CLI: Obsidian 1.12+ → Settings → General → Command line interface → Register"),
        ("obsidian-cli", "yakitrak/obsidian-cli (brew tap yakitrak/yakitrak | scoop)"),
        ("lms", "LM Studio CLI — run LM Studio once, then `lms --help`"),
        ("unsloth", "Unsloth Desktop/Studio CLI (optional)"),
        ("ollama", "optional alternative endpoint"),
        ("rg", "ripgrep — fast grep for scripts"),
        ("fd", "fd — fast find for scripts"),
        ("jq", "jq — JSON in shell pipelines"),
    ]:
        path = _which(tool)
        rows.append((tool, path or "-", "ok" if path else hint))
    try:
        import yaml  # noqa: F401
        rows.append(("pyyaml", "installed", "ok"))
    except ImportError:
        rows.append(("pyyaml", "-", "pip install pyyaml"))
    # Ask the package database, not the import system. This repository has a directory named
    # `mcp/`, so from the repo root `import mcp` succeeds as a namespace package and reports the
    # SDK present on exactly the machines where it is absent.
    try:
        _mcp_version = importlib.metadata.version("mcp")
        if _mcp_version.split(".")[0] == "2":
            rows.append(("mcp (python sdk)", _mcp_version, "ok"))
        else:
            rows.append(("mcp (python sdk)", _mcp_version,
                         "the bridge targets the 2.x API — pip install 'mcp>=2,<3'"))
    except importlib.metadata.PackageNotFoundError:
        rows.append(("mcp (python sdk)", "-", "pip install 'mcp>=2,<3' — needed only for the MCP bridge"))
    base = args.base_url or DEFAULT_BASE_URL
    proxies = kitproviders.proxy_vars()
    if proxies:
        loopback = kitproviders.is_loopback(base)
        rows.append(("proxy", ", ".join(proxies),
                     "set — the kit calls the endpoint directly (loopback bypasses it)" if loopback else
                     f"set — {base} is not loopback, so the kit's model calls go through it; add the host to NO_PROXY to keep them local"))
    try:
        with kitproviders.urlopen(f"{base}/models", timeout=3) as r:
            data = json.load(r)
            ids = [m.get("id") for m in data.get("data", [])]
            rows.append(("llm endpoint", base, f"ok — {len(ids)} model(s): {', '.join(ids[:3])}"))
    except Exception as exc:  # noqa: BLE001
        rows.append(("llm endpoint", base, f"not reachable ({exc.__class__.__name__}) — start LM Studio's server or set KIT_LLM_BASE_URL"))
    vault_for_cfg = Path(args.vault or os.environ.get("KIT_VAULT") or TEMPLATE_VAULT).expanduser()
    try:
        provider_rows = kitproviders.status(vault_for_cfg if vault_for_cfg.exists() else None, base)
    except SystemExit as exc:
        # A provider slot naming something we do not have is a diagnosis, not a reason to stop
        # diagnosing: doctor exists for exactly this misconfiguration, and the report is how a
        # tester reports it.
        provider_rows = [("search", "-", f"provider misconfigured: {exc}")]
    for slot, name, state in provider_rows:
        rows.append((f"  {slot}" if slot else "   ", name, state))
    for client in _legacy_clients():
        rows.append(("mcp client", client, (f"registers the bridge under its old name `{LEGACY_SERVER}` — "
                     f"run `kit.py mcp-config --client {client} --vault <your vault> --write` to replace it")))
    vault = vault_for_cfg
    if vault.exists():
        schema = kitlib.vault_schema(vault)
        rows.append(("schema", "-", _schema_row(schema, schema.error is not None and schema.error == kitlib.config_moved(vault),
                                                kitlib.schema_pending(vault))))
        rows += [("registered bridge", "-", f"WARNING: {p}") for p in _registered_bridges(vault)[0]]
        # No paths from inside the vault in this row: the report goes out, and the paths are confidential.
        where, state = kitagent.doctor_row(vault)
        rows.append(("agent settings (claude-code)", where, state))
        # Which config file is in force (#135): a config only at the old place is refused with the fix,
        # and a leftover old file beside the new one looks like policy but is not.
        # A broken file is said first: every reader then hides every note. Without the reason, which
        # can quote the file, since the report leaves the machine.
        notice, moved = kitlib.config_notice(vault), kitlib.config_moved(vault)
        if schema.error and schema.error != moved:
            state = "not judged — see schema"
        elif moved:
            state = f"FAIL: {moved} — every command refuses the vault until then"
        elif kitlib.confidentiality_config_error(vault):
            state = (f"WARNING: {kitlib.config_rel(vault)} is broken — every reader hides every note until it is "
                     "fixed (`kit.py validate` says why)" + (f"; {notice}" if notice else ""))
        elif notice:
            state = f"warning: {notice}"
        elif kitlib._present(vault / kitlib.CONFIG_REL):
            state = f"ok — {kitlib.CONFIG_REL}"
        else:
            state = f"none — no {kitlib.CONFIG_REL}, so no floors are declared"
        rows.append(("kit config", "-", state))
        if not schema.error and vault.resolve() != TEMPLATE_VAULT.resolve():
            rows.append(("kit files", "-", kitupgrade.own_files_state(vault)))
        rep = kitlib.validate_okf(vault)
        # Say when this is the shipped sample. Without it the row is identical for every tester
        # and cannot answer the one question it exists for: is my own vault healthy?
        sample = " — the kit's sample; pass --vault or set KIT_VAULT to describe yours" if vault == TEMPLATE_VAULT.resolve() else ""
        rows.append(("vault", str(vault), f"{rep.checked} notes, {len(rep.errors)} OKF error(s), {len(rep.warnings)} warning(s){sample}"))
        # The sample lives in the kit's own checkout, whose git rules are the kit's, not a vault's.
        git_row = None if vault.resolve() == TEMPLATE_VAULT.resolve() else _vault_git_row(vault)
        if git_row:
            rows.append(("vault git", "-", git_row))
    else:
        rows.append(("vault", str(vault), "not found — run `kit.py init`"))
    w = max(len(r[0]) for r in rows)
    lines = [f"{name.ljust(w)}  {status}" + (f"  [{where}]" if where not in ("-", "installed") else "")
             for name, where, status in rows]
    print("\n".join(lines))
    if args.report:
        out = Path(args.report).expanduser()
        out.write_text(_report(rows, vault), encoding="utf-8", newline="\n")
        print(f"\nreport written: {out}  — no note content in it; safe to send")
    return 0 if py_ok else 1


# Paths that stand for "would `git add .` commit this?". They need not exist: the point is to warn
# before the first commit. The plugin id is made up, and no real plugin is probed: a real one that
# is not ignored is one the user re-included (`!.obsidian/plugins/<id>/data.json`), which
# docs/vault-guide.md recommends, so it is not warned about.
_GIT_PROBES = {
    ".kit/": (".kit/graph.json", ".kit/bridge-audit.jsonl", ".kit/proposals/probe.json"),
    "plugin settings": (".obsidian/plugins/okf-kit-probe/data.json",),
}
# The fix picks files by the ignore rules, not by folder, so it never untracks a file the user
# re-included (one plugin's data.json). No glob in it: the report's redactor reads `*/data.json` as
# an absolute path.
_GIT_FIX = "`git rm --cached` on each file `git ls-files -ci --exclude-standard` lists in the vault"


def _git(git: str, vault: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run([git, "-C", str(vault), *args], input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def _vault_git_row(vault: Path) -> str | None:
    """Would the vault's git take in `.kit/` state or plugin settings, or leave out the kit config?
    Counts only (#54, #135).

    None (no row) without git on PATH or outside a git work tree. Nothing here names a path from
    inside the vault but the config's own name: the row goes into the doctor report. Informational;
    doctor's exit code ignores it.
    """
    git = _which("git")     # spawned by its resolved path, as `_qmd` explains for Windows shims
    if not git:
        return None
    inside = _git(git, vault, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    tracked = _git(git, vault, "ls-files", "-z", "--", ".kit", ":(glob).obsidian/plugins/*/data.json")
    if tracked is None or tracked.returncode != 0:
        return "cannot check: git did not answer"
    tracked_paths = [p for p in tracked.stdout.split("\0") if p]
    probes = [p for group in _GIT_PROBES.values() for p in group]
    # --no-index: answer from the ignore rules alone, so a tracked file still says whether a rule
    # covers it. -v -n: one record per path, naming the deciding pattern (empty when none matches),
    # so a re-included path (`!...`) is told apart from one no rule covers.
    # The config is asked about whether it exists or not: a rule that ignores it drops the floors from
    # every clone, and from the first commit once the file is written.
    configs = (kitlib.CONFIG_REL, kitlib.LOCK_REL)
    verdict = _git(git, vault, "check-ignore", "--no-index", "-v", "-n", "--stdin", "-z",
                   stdin="".join(f"{p}\0" for p in (*probes, *tracked_paths, *configs)))
    if verdict is None or verdict.returncode not in (0, 1):
        return "cannot check: git did not answer"
    fields = verdict.stdout.split("\0")
    # Records are source, line, pattern, path; a path given twice keeps its one answer.
    pattern = {fields[i + 3]: fields[i + 2] for i in range(0, len(fields) - 3, 4)}
    if any(p not in pattern for p in (*probes, *tracked_paths, *configs)):
        return "cannot check: git did not answer"
    hit = {p for p, pat in pattern.items() if pat and not pat.startswith("!")}
    exposed = [name for name, group in _GIT_PROBES.items() if any(p not in hit for p in group)]
    # Tracked and re-included is the user's choice; tracked and ignored, or with no rule, is the leak.
    n_tracked = len([p for p in tracked_paths if not pattern[p].startswith("!")])
    parts = []
    if kitlib.CONFIG_REL in hit:
        parts.append(f"WARNING: {kitlib.CONFIG_REL} is ignored by git — a clone would lose the confidentiality "
                     "floors, path rules and open folders it declares; remove the rule that ignores it "
                     f"(`git check-ignore -v {kitlib.CONFIG_REL}` names it)")
    if kitlib.LOCK_REL in hit:
        parts.append(f"WARNING: {kitlib.LOCK_REL} is ignored by git — a kit too old for this vault could not tell in a "
                     f"clone; remove the rule that ignores it (`git check-ignore -v {kitlib.LOCK_REL}` names it)")
    if n_tracked:
        parts.append(f"WARNING: {n_tracked} file(s) under .kit/ or plugin data.json already tracked — "
                     + ("add the lines `kit.py init` writes to .gitignore, then " if exposed else "")
                     + f"run {_GIT_FIX}, and commit; if that history was pushed, rewrite it "
                     "and rotate any key it holds")
    if exposed:
        parts.append(f"warning: not ignored: {', '.join(exposed)} — `git add .` would commit them; "
                     "add the lines `kit.py init` writes to .gitignore (docs/vault-guide.md)")
    return "; ".join(parts) or "ok — .kit/ state and plugin settings are ignored"


# The redactor lives in kitredact so `testkit/` can share it without importing this module or
# PyYAML — see kitredact's docstring. The private names stay as aliases: they are what the
# report code and its tests already call.
_SAFE_HOSTS = kitredact._SAFE_HOSTS
_URL_OR_PATH = kitredact._URL_OR_PATH
_TRAILING_PUNCT = kitredact._TRAILING_PUNCT
_basename = kitredact._basename
_redact_url = kitredact._redact_url
_redact_user = kitredact._redact_user
_scrub = kitredact.scrub


def _report(rows: list[tuple[str, str, str]], vault: Path) -> str:
    """A diagnosis someone can email us.

    Deliberately boring: versions, what is installed, which providers are active, whether the
    endpoint answers, and how many notes and errors. No note titles, no note content, and no paths
    from inside the vault — only its name, so we can tell "empty" from "1,200 notes". Every line
    goes through _scrub, the header included: the vault folder is often named after its owner.
    """
    redacted = [(name.strip(), "installed" if (where not in ("-", "installed", "") and Path(where).is_absolute()) else where, status)
                for name, where, status in rows]
    w = max(len(r[0]) for r in redacted)
    head = [
        f"okf-vault-kit {kitlib.KIT_VERSION} — doctor report",
        f"platform  {platform.system()} {platform.release()} ({platform.machine()})",
        f"python    {sys.version.split()[0]}",
        f"vault     {vault.name if vault.exists() else '(none)'}",
        f"proxy     {'set' if any(os.environ.get(v) for v in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy')) else 'not set'}",
        "",
    ]
    return _scrub("\n".join(head + [f"{n.ljust(w)}  {s}" + (f"  [{d}]" if d not in ("-", "installed", "") else "")
                                    for n, d, s in redacted])) + "\n"


# ---------------------------------------------------------------- init

# What `init` leaves out of the copy: per-machine state the template vault picks up in a checkout.
# After a plain `graph build` there, `vault/.kit/` holds the sample's graph, audit log and proposals.
# Paths from the template root, one glob per segment: matched at every depth, they dropped a notes
# folder named `cache` or a note's `workspace-plan.json`. The template's kit config is left out too
# and copied on its own, after the copy (`_copy_template_config`), so `--force` never overwrites one.
# The lock file is `init`'s to write, for the vault it made.
TEMPLATE_STATE = (".kit", kitlib.CONFIG_REL, kitlib.LOCK_REL, ".obsidian/workspace*.json", ".obsidian/cache")


def _template_state(root: Path):
    """A `copytree` ignore callable that leaves out TEMPLATE_STATE under `root`, and only there."""
    patterns = [tuple(pat.split("/")) for pat in TEMPLATE_STATE]

    def ignore(src: str, names: list[str]) -> set[str]:
        here = Path(src).relative_to(root).parts
        return {name for name in names for pat in patterns
                if len(pat) == len(here) + 1
                and all(fnmatch.fnmatch(part, glob) for part, glob in zip((*here, name), pat, strict=True))}
    return ignore


def _copy_template_config(target: Path) -> None:
    """Copy the template's `.okf-vault-kit.yaml`, if it ships one.

    Never when the vault has a config of its own: under `init --force` that would swap its
    confidential folders for the template's, and open what it hid without a word.
    """
    src = TEMPLATE_VAULT / kitlib.CONFIG_REL
    if src.is_file() and not kitlib._present(target / kitlib.CONFIG_REL):
        shutil.copyfile(src, target / kitlib.CONFIG_REL)

def _init_names(target: Path, asked: str | None) -> dict[str, str]:
    """{role: the folder it gets in `target`}. A new vault gets the plain names unless asked otherwise. One that has some of
    the folders keeps their names, and gets the missing ones in the same manner."""
    layout, numbers = kitlib.vault_layout(target), {role: n for role, n in kitlib.ROLES.items() if n != role}
    there = {role for role in kitlib.ROLES if role in layout.declared or (target / layout[role]).is_dir()}
    if asked and (other := sorted(layout[r] for r in there & numbers.keys() if layout[r] != (numbers[r] if asked == "numbered" else r))):
        sys.exit(f"refused: this vault has {', '.join(other[:3])}{' and more' if len(other) > 3 else ''} already; `kit.py layout --to {asked}` "
                 "renames its folders — nothing was written")
    numbered = asked == "numbered" or (not asked and any(layout[r] == numbers[r] for r in there & numbers.keys()))
    own = kitupgrade.folder_names(layout)                # without a name the template's links could not follow
    return {role: own[role] if role in there and role in own else n if numbered else role for role, n in kitlib.ROLES.items()}


def _copy_template(target: Path, names: dict[str, str]) -> None:
    """The template into `target`, with these folder names in paths and texts. Existing files are written over, as --force says."""
    ignore = _template_state(TEMPLATE_VAULT)
    for folder, dirs, files in os.walk(TEMPLATE_VAULT):
        left_out = ignore(folder, [*dirs, *files])
        dirs[:] = [d for d in dirs if d not in left_out]
        here = Path(folder).relative_to(TEMPLATE_VAULT)
        (target / kitupgrade.in_names(f"{here.as_posix()}/", names)).mkdir(parents=True, exist_ok=True)
        for name in (f for f in files if f not in left_out):
            rel, data = kitupgrade.shipped((here / name).as_posix(), names, TEMPLATE_VAULT)
            (target / rel).write_bytes(data)


def _write_root_inbox(target: Path, inbox: str) -> None:
    """The raw `Inbox.md`, for a tool that appends lines to a note at a fixed path, and its line in the inbox's README."""
    note, readme = target / "Inbox.md", target / inbox / "README.md"
    if not kitlib._present(note):
        note.write_text("# Inbox\n\nCapture first, sort later. Raw on purpose: no frontmatter, no index entry.\n", encoding="utf-8", newline="\n")
    text = kitlib.read_text(readme) or ""
    if "  # - {path: Inbox.md, kind: note}" in text:
        readme.write_text(text.replace("  # - {path: Inbox.md, kind: note}", "  - {path: Inbox.md, kind: note}"), encoding="utf-8", newline="\n")


def _write_vault_gitignore(target: Path) -> None:
    """Give a new vault the ignore file it needs before its first `git add .`; never touch an existing one."""
    gi = target / ".gitignore"
    if gi.exists() or gi.is_symlink():
        print("kept the existing .gitignore — the lines a vault needs are in docs/vault-guide.md (Sync and safety)")
        return
    gi.write_text(kitupgrade.VAULT_GITIGNORE, encoding="utf-8", newline="\n")
    print("wrote .gitignore — keeps .kit/ state, Obsidian's workspace and cache, and plugin settings out of git; "
          f"{kitlib.CONFIG_REL} and {kitlib.LOCK_REL} stay in")


def cmd_init(args) -> int:
    target = Path(args.target).expanduser().resolve()
    fresh = not (target.exists() and any(target.iterdir()))
    if not fresh and not args.force:
        sys.exit(f"{target} exists and is not empty (use --force to overwrite files)")
    schema = kitlib.vault_schema(target)
    if schema.error and schema.error == kitlib.config_moved(target):
        # Before anything is copied: the template's config would win over the old file and drop its floors.
        sys.exit(f"refused: {kitlib.LEGACY_CONFIG_REL}: the kit config moved to {kitlib.CONFIG_REL} (#135); run "
                 f"`{kitlib.CONFIG_MIGRATE} --vault {target} --apply`, then init again — nothing was written")
    if schema.error:
        sys.exit(f"refused: {schema.error} — nothing was written")
    names = _init_names(target, args.layout)
    kept = target / names["inbox"] / "README.md"                 # the user's rules for the inbox, which --force leaves alone
    rules = kept.read_bytes() if kept.is_file() else None
    _copy_template(target, names)
    if rules is not None:
        kept.write_bytes(rules)
    _copy_template_config(target)
    if args.root_inbox:
        _write_root_inbox(target, names["inbox"])
    _write_vault_gitignore(target)
    actor = args.actor
    if actor:
        if not kitlib.ACTOR.match(actor) or not actor.startswith("human:"):
            sys.exit("actor must look like human:<handle>")
        n = skipped = 0
        for p in kitlib.iter_markdown(target):
            text = kitlib.read_text(p)
            if text is None:
                # `--force` runs over a directory that already has files in it, so one of them can
                # be UTF-16. Rewriting bytes we cannot decode would corrupt the note; say so and
                # leave it alone. `kit.py validate` names it again, in full.
                skipped += 1
                continue
            # `by: human:me` — the frontmatter actor, not every occurrence of the token. A blind
            # replace rewrote the prose of system/getting-started.md, whose whole job is to
            # tell the reader to replace `human:me`, into an instruction contradicting itself —
            # and would do the same to the user's own notes on a later `init --force`.
            if "by: human:me" in text:
                p.write_text(text.replace("by: human:me", f"by: {actor}"), encoding="utf-8", newline="\n")
                n += 1
        print(f"personalised {n} file(s) with {actor}"
              + (f" — {skipped} file(s) left untouched: not valid UTF-8" if skipped else ""))
    kitlib.write_index(target)
    collection = args.collection or kitproviders.suggest_collection_name(target)
    configured = kitlib._present(target / kitlib.CONFIG_REL)
    _write_kit_config(target, collection, names)
    if not schema.recorded:
        # Files --force copies over an older vault do not migrate it, so that vault keeps the schema it had, unless
        # it got its config, and in it the names of its folders, just now.
        needed = kitlib.schema_needed(target)
        _record_schema(target, needed if fresh else schema.number if configured else max(schema.number, needed))
    else:
        _record_schema(target, schema.number)              # --force wrote every kit file anew
    print(f"vault ready: {target}")
    layout = kitlib.vault_layout(target)
    qmd = None if args.no_qmd else _qmd()
    if qmd:
        name = collection
        r = _run([qmd, "collection", "add", str(target), "--name", name, "--mask", QMD_MASK])
        said = r.stdout.strip() or r.stderr.strip()
        if said:
            print(said)
        if r.returncode != 0:
            print(f"qmd collection '{name}' NOT registered (qmd exited {r.returncode}) — search falls back to plain "
                  f'term frequency until you run: qmd collection add "{target}" --name {name} --mask "{QMD_MASK}"')
        else:
            c = _run([qmd, "context", "add", f"qmd://{name}", "Personal knowledge vault: journal, meetings, projects, people, decisions, knowledge notes (OKF frontmatter)."])
            if c.returncode != 0:
                print(f"qmd context for '{name}' not set (qmd exited {c.returncode}): {c.stderr.strip() or c.stdout.strip()}")
            print(f"qmd collection '{name}' registered — run `qmd embed` to enable semantic search")
            print("  the whole vault is indexed, templates and archive included — `qmd collection add` takes no "
                  "ignore list. To match config/qmd/index.example.yml, put this under the collection in qmd's "
                  f"index.yml: ignore: [\".obsidian/**\", \"{layout['archive']}/**\", \"{layout['templates']}/**\"]")
    else:
        print(f'next: install qmd (docs/tools.md) and run `qmd collection add "{target}" '
              f'--name {collection} --mask "{QMD_MASK}"`')
    print(f"open the folder as a vault in Obsidian and read {layout['system']}/getting-started.md")
    return 0


def _record_schema(vault: Path, number: int) -> None:
    """Write the schema number into the vault's lock file (#146); only `init` and a migration do."""
    data = json.loads(kitlib.lock_text(vault, number))
    data["files"] = kitupgrade.record_files(vault)         # what the next upgrade compares them with (#141)
    kitagent.write_atomic(vault / kitlib.LOCK_REL, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _write_kit_config(vault: Path, collection: str, names: dict[str, str]) -> None:
    """Record what `init` chose, so later commands need not guess. Folder names other than the numbered ones are named, which
    also keeps kits up to 0.4 away: those protect a `05-people`, and would not know `people`.

    The qmd collection name is the one that matters: without it `llm ask` queries the whole qmd
    index and answers from collections that have nothing to do with this vault.
    """
    path = vault / kitlib.CONFIG_REL
    if kitlib._present(path):
        if "collection" not in kitproviders.read_config(vault):
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(f"collection: {json.dumps(collection)}\n")
        return
    chosen = "".join(f"  {role}: {name}\n" for role, name in names.items() if name != kitlib.ROLES[role])
    path.write_text(f"# written by `kit.py init` — hand edits are fine (docs/tools.md)\n"
                    f"collection: {json.dumps(collection)}   # the qmd collection `kit.py llm ask` searches\n"
                    + (f"# which folder is which (docs/tools.md)\nlayout:\n{chosen}" if chosen else ""),
                    encoding="utf-8", newline="\n")


# ---------------------------------------------------------------- index / validate / log

def cmd_index(args) -> int:
    vault = _vault(args.vault, write=True)
    out = kitlib.write_index(vault)
    print(f"wrote {out}")
    # The index counts such a note as "not listed" and names nothing, since it is a file others
    # read. This terminal is the user's own, so say which notes those are and why (#114).
    for note in kitlib.load_vault(vault):
        if note.fm_error:
            print(f"warning: {note.rel} is not listed: {note.fm_error} (`kit.py validate` reports it)", file=sys.stderr)
    return 0


def _fix_aliases(vault: Path, apply: bool) -> int:
    """`validate --fix-aliases`: rename each aliased frontmatter key to its canonical name (#96).

    A dry run unless `apply`. Each file is written whole and atomically, and only when it changes,
    so a second run finds nothing and touches nothing. A refused note, or one that cannot be
    written, fails the run (exit 1) and the other notes are still renamed.
    """
    data, problems = kitgraph.read_ontology(vault / kitgraph.ontology_rel(vault), kitgraph.ontology_rel(vault))
    if data is None and problems:
        # The readers fall back to the kit's own ontology; its alias table is not the one this
        # vault declared, so nothing is renamed on it.
        print(f"refused: {problems[0]}", file=sys.stderr)
        return 1
    fixes = kitgraph.fix_property_aliases(vault)
    todo = [f for f in fixes if not f.refused]
    refused = [f for f in fixes if f.refused]
    if not fixes:
        print("no property aliases to rename")
        return 0
    failed: list[tuple[kitgraph.AliasFix, OSError]] = []
    if apply:
        # One note that cannot be written (read-only, locked on Windows, a full disk) is reported
        # and the run goes on: write_atomic leaves that note as it was, and the others are fixed.
        for f in todo:
            try:
                kitagent.write_atomic(vault / f.rel, f.text)
            except OSError as exc:
                failed.append((f, exc))
        todo = [f for f in todo if all(f is not g for g, _exc in failed)]
    if todo:
        print(f"{'renamed' if apply else 'would rename'} in {len(todo)} note(s):")
        for f in todo:
            print(f"  {f.rel}: " + ", ".join(f"{a} → {c}" for a, c in f.renames))
    if failed:
        print(f"could not be written, left as they are: {len(failed)} note(s):")
        for f, exc in failed:
            print(f"  {f.rel}: {exc.strerror or exc.__class__.__name__}")
    if refused:
        print(f"refused {len(refused)} note(s), left as they are:")
        for f in refused:
            print(f"  {f.rel}: {f.refused}")
    if todo and not apply:
        print("dry run: nothing written; add --apply to make these renames")
    elif todo:
        print("run `kit.py validate` to confirm")
    return 1 if refused or failed else 0


class _Failures(NamedTuple):
    """What fails `validate` without --strict, and so makes a vault unhealthy for `doctor --check`."""
    conformance: bool
    security: bool
    config: bool


def _validate_failures(vault: Path, okf: kitlib.Report, onto_file: Any) -> _Failures:
    return _Failures(bool(okf.errors), bool(onto_file.refused), kitlib.confidentiality_config_error(vault) is not None)


def cmd_validate(args) -> int:
    # It says why a vault is refused, so it runs on one that is; --fix-aliases does not.
    vault = _vault(args.vault, write=bool(args.fix_aliases and args.apply), any_schema=not args.fix_aliases)
    if args.fix_aliases:
        return _fix_aliases(vault, args.apply)
    okf = kitlib.validate_okf(vault)
    # A `--vault` that points at an existing but wrong directory is otherwise a green `OK` (#100).
    # Counted from the walk, not `okf.checked`: undecodable notes are reported as errors already.
    # Here and not in validate_okf, which the doctor's report shares and which carries no paths.
    if next(iter(kitlib.iter_markdown(vault)), None) is None:
        okf.warnings.append(f"no markdown files under {vault}; is --vault right?")
    links = kitlib.check_links(vault)
    print("== OKF conformance ==")
    print(okf.render())
    print("== Links, wikilinks, Bases embeds ==")
    print(links.render())
    hygiene = [links]
    floors = kitlib.check_confidentiality(vault)
    if floors.errors or floors.warnings or floors.checked:
        print(f"== Confidentiality: floors, path rules and open folders in {kitlib.config_rel(vault)} ==")
        print(floors.render())
    hygiene.append(floors)
    roles = kitlib.check_layout(vault)
    if roles.checked:
        print(f"== Folder roles: layout in {kitlib.CONFIG_REL} ==")
        print(roles.render())
        hygiene.append(roles)
    # The file itself, whenever the vault has one, `--no-ontology` or not: the graph, `reconcile`
    # and the bridge apply it regardless, so a misplaced block or a refused alias is never unseen.
    onto_file = kitgraph.check_ontology_file(vault)
    if onto_file.checked:
        print(f"== Ontology file: {kitgraph.ontology_rel(vault)} ==")
        print(onto_file.render())
        hygiene.append(onto_file)
    use_onto =not args.no_ontology and (args.ontology or kitgraph.ontology_path(vault) is not None)
    if use_onto:
        g = kitgraph.build_graph(vault)
        onto = kitgraph.ontology_report(g)
        print("== Ontology: ranges, enums, required, references, derived facts ==")
        print(onto.render())
        hygiene.append(onto)

    # OKF v0.2 §11 lists what a consumer MUST NOT reject a bundle for, and broken cross-links and
    # a missing index.md are both on that list. So conformance decides the default exit code: a
    # bundle can be conformant and still be a mess, and only the first is ours to assert. Our own
    # rules are gated by --strict, which is what `make lint` and CI run. Two exceptions fail either
    # way. An alias onto `sensitivity` is a confidentiality misconfiguration, not hygiene (#121, the
    # owner's decision): the ontology reserves `sensitivity`, so every reader ignores the alias and
    # serves the notes it was meant to hide. And a kit config that cannot be used (#135), broken or
    # still only at `.kit/config.yml`: every reader then hides every note. The same for a schema this
    # kit does not know or no longer reads (#146).
    conformance_failed, security_failed, config_failed = _validate_failures(vault, okf, onto_file)
    schema_error = kitlib.vault_schema(vault).error
    moved_failed = schema_error is not None and schema_error == kitlib.config_moved(vault)
    hygiene_failed = (any(r.errors or r.warnings for r in hygiene if r is not onto_file and not (config_failed and r is floors))
                      or bool(okf.warnings)
                      or len(onto_file.errors) > len(onto_file.refused) or bool(onto_file.warnings))
    if security_failed:
        print(f"\nerror: the alias of `sensitivity` in {kitgraph.ontology_rel(vault)} (above) is ignored, since the "
              "ontology reserves `sensitivity`: every reader judges the note's raw `sensitivity:` line instead. That is a "
              "confidentiality misconfiguration, not a style rule, so it fails `validate` with or without --strict.")
    if moved_failed:
        print(f"\nerror: the kit config is still at {kitlib.LEGACY_CONFIG_REL} (above), which every reader refuses "
              f"since #135, so it fails `validate` with or without --strict; run `{kitlib.CONFIG_MIGRATE} --apply`.")
    elif schema_error:
        print(f"\nerror: {schema_error}. Until then every command but `validate` and `doctor` refuses this vault, and what "
              "is listed above was judged by rules that may not be this vault's. That fails `validate` with or without --strict.")
    elif config_failed:
        print(f"\nerror: {kitlib.CONFIG_REL} is broken (above), so every reader hides every note until it is fixed. "
              "That fails `validate` with or without --strict.")
    if hygiene_failed and not args.strict:
        print(f"\nnote: the {'other ' if security_failed or config_failed else ''}findings above outside `OKF conformance` are "
              "this kit's rules, not the spec's — OKF v0.2 §11 forbids rejecting a bundle for them, so they do "
              "not set the exit code. Run `validate --strict` to fail on them too (this is what CI runs).")
    return 1 if conformance_failed or security_failed or config_failed or (args.strict and hygiene_failed) else 0


def cmd_log(args) -> int:
    vault = _vault(args.vault, write=True)
    if kitlib.append_log(vault, args.message, args.kind) is None:
        print("log.md is not valid UTF-8 — nothing was written; re-save it as UTF-8 and log again")
        return 1
    print(f"logged under {dt.date.today().isoformat()}: * **{args.kind}**: {args.message}")
    return 0


# ---------------------------------------------------------------- mcp-config

MCP_CLIENTS = ("lmstudio", "claude-desktop", "cursor")
LEGACY_SERVER = "obsidian-vault"      # the bridge's server name before 0.3.0; now "okf-vault"


def _is_legacy_bridge(entry: Any) -> bool:
    """Is this client entry the kit's own bridge under its pre-0.3.0 name?

    Only ours: the old script name in its args, or the url `mcp-config --bridge-http` wrote. Other
    projects ship servers called obsidian-vault too, and those are not ours to remove.
    """
    if not isinstance(entry, dict):
        return False
    if any(str(a).replace("\\", "/").endswith("mcp/obsidian_bridge.py") for a in entry.get("args") or []):
        return True
    return bool(re.fullmatch(r"http://127\.0\.0\.1:\d+/mcp", str(entry.get("url", ""))))


def _legacy_clients() -> list[str]:
    """Clients whose config still registers the kit's bridge under the old name."""
    out = []
    for client in MCP_CLIENTS:
        path = _mcp_config_path(client)
        try:
            servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {}) if path.is_file() else {}
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(servers, dict) and _is_legacy_bridge(servers.get(LEGACY_SERVER)):
            out.append(client)
    return out


def _mcp_config_path(client: str) -> Path:
    home = Path.home()
    if client == "lmstudio":
        return home / ".lmstudio" / "mcp.json"
    if client == "claude-desktop":
        if platform.system() == "Darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if IS_WINDOWS:
            return Path(os.environ.get("APPDATA", home)) / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    if client == "cursor":
        return home / ".cursor" / "mcp.json"
    raise ValueError(client)


def _is_wsl() -> bool:
    """True inside WSL, where `Path.home()` is the Linux home and the Windows client cannot read it."""
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def cmd_mcp_config(args) -> int:
    vault = _vault(args.vault)
    if vault == TEMPLATE_VAULT.resolve():
        if args.write:
            sys.exit("that vault is the kit's own sample, not yours — the client would search and write the copy "
                     "inside this checkout. Pass your own: --vault ~/Notes/vault")
        template_warning = (f"# WARNING: this config serves the kit's own sample vault ({vault}) — the client "
                            "would answer from the sample notes and write into this checkout. Point it at yours: "
                            "--vault ~/Notes/vault.")
    else:
        template_warning = ""
    bridge = ROOT / "mcp" / "vault_bridge.py"
    notes: list[str] = []
    servers: dict = {}
    # qmd's own MCP server has no policy layer: it indexes the whole vault, confidential notes
    # included, and answers `query`/`get` straight from that index. Registering it alongside the
    # bridge would hand the model a second door into exactly what the bridge hides, and
    # `qmd collection add` takes no ignore list, so there is no mask that fixes it. The bridge's
    # own `vault_search` serves search and does honour the policy. Opt in knowingly or not at all.
    if args.with_qmd_mcp:
        if args.qmd_http:
            servers["qmd"] = {"url": "http://localhost:8181/mcp"}
        else:
            qmd = _qmd()              # resolved path: the client spawns this, and a .cmd shim needs the full name
            if not qmd:
                notes.append("# qmd is not on PATH, so its entry says \"qmd\" — an MCP client on Windows cannot spawn "
                             "that (the installer writes qmd.cmd and CreateProcess only appends .exe). Install qmd and "
                             "re-run this command, or put the full path to qmd(.cmd) in the entry by hand.")
            servers["qmd"] = {"command": qmd or "qmd", "args": ["mcp"]}
        notes.append("# WARNING: the qmd server below is NOT behind this kit's policy layer. It indexes every note, "
                     "including sensitivity: confidential, and answers from that index — so docs/security.md's "
                     "confidential-hiding does not hold for the tools it exposes. Drop --with-qmd-mcp to remove it.")
    else:
        notes.append("# qmd's MCP server is not registered: it has no policy layer and would expose the confidential "
                     "notes the bridge hides (docs/security.md). Search still works — the bridge's vault_search "
                     "uses the same qmd index and applies the policy. Pass --with-qmd-mcp to register it anyway.")
    bridge_args = [str(bridge), "--backend", args.backend, "--vault", str(vault)]
    uv = None if (args.no_uv or os.environ.get("KIT_NO_UV")) else _which("uv")
    if uv:
        # uv provisions pyyaml + mcp from the bridge's inline metadata; nothing to pip-install
        servers["okf-vault"] = {"command": uv, "args": ["run", *bridge_args]}
    else:
        servers["okf-vault"] = {"command": sys.executable, "args": bridge_args}
    if args.backend == "cli" and args.vault_name:
        servers["okf-vault"]["args"] += ["--vault-name", args.vault_name]
    if args.bridge_http:
        if args.bridge_flags:
            # A url entry starts no process, so clients ignore `args` in it: the --read-only the
            # user asked for would silently not exist.
            sys.exit("--bridge-flags cannot reach an HTTP bridge: the client only connects to it. Pass the flags "
                     "where the bridge is started, e.g. `uv run mcp/vault_bridge.py --http --vault … --read-only`.")
        servers["okf-vault"] = {"url": f"http://127.0.0.1:{args.bridge_port}/mcp"}
        if args.bridge_token:
            servers["okf-vault"]["headers"] = {"Authorization": f"Bearer {args.bridge_token}"}
            notes.append("# the client config holds the bearer token in plain text; with --write the kit makes it "
                         "readable by your account only (0600) on macOS and Linux (docs/security.md)")
        else:
            notes.append("# no Authorization header: neither --bridge-token nor KIT_BRIDGE_TOKEN is set, so this only "
                         "works against a bridge started without --token (docs/security.md)")
    if args.bridge_flags:
        servers["okf-vault"].setdefault("args", []).extend(args.bridge_flags.split())
    cfg = {"mcpServers": servers}
    text = json.dumps(cfg, indent=2)
    path = _mcp_config_path(args.client)
    wsl_lmstudio = args.client == "lmstudio" and _is_wsl()
    if wsl_lmstudio:
        notes.append(f"# WSL detected: {path} is inside WSL, and LM Studio running on Windows never reads it. "
                     "Paste this JSON into C:\\Users\\<you>\\.lmstudio\\mcp.json instead, merging it with the "
                     "servers already there. Nothing here can write that file for you.")
    if not args.write:
        print(text)
        print(f"\n# would be written to: {path}  (add --write)")
        for note in notes:
            print(note)
        if template_warning:
            print(template_warning)
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            sys.exit(f"{path} is not valid JSON — fix or move it first")
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
        print(f"backup: {backup}")
    registered = existing.setdefault("mcpServers", {})
    if _is_legacy_bridge(registered.get(LEGACY_SERVER)):
        # Left in place, the old entry spawns a script that no longer exists on every client start.
        del registered[LEGACY_SERVER]
        print(f"replaced the old `{LEGACY_SERVER}` entry with `okf-vault` (the bridge's name since 0.3.0)")
    registered.update(servers)
    path.write_text(json.dumps(existing, indent=2), encoding="utf-8", newline="\n")
    if args.bridge_http and args.bridge_token and not IS_WINDOWS:
        # The token is the HTTP bridge's only authentication, and on a shared machine every local
        # account reaches the loopback port: a 0644 config hands it to them. The backup may hold an
        # earlier token. Windows profile ACLs already keep other standard users out.
        for f in (path, path.with_suffix(path.suffix + ".bak")):
            if f.exists():
                f.chmod(0o600)
    print(f"wrote {path} — restart the client so it picks up the servers")
    print(f"  vault served: {vault}")
    for note in notes:
        print(note)
    if wsl_lmstudio:
        print(text)
    return 0


# ---------------------------------------------------------------- policy export / agent-settings

def _refuse(message: str) -> int:
    print(f"refused: {message}", file=sys.stderr)
    return 2


def cmd_policy_export(args) -> int:
    vault = _vault(args.vault)
    try:
        text = kitagent.export_json(kitagent.policy_export(vault))
    except kitlib.PolicyConfigError as exc:
        return _refuse(f"{exc} — nothing is exported until it is fixed (`kit.py validate` reports it)")
    if args.out:
        out = Path(args.out).expanduser()
        kitagent.write_atomic(out, text)
        print(f"wrote {out} — it names every confidential path in the vault", file=sys.stderr)
        return 0
    sys.stdout.write(text)
    return 0


def _agent_settings_remove(vault: Path, args) -> int:
    if args.check or args.allow_git:
        return _refuse("--remove takes only --vault and --apply")
    try:
        result, raw = kitagent.removal_state(vault)
    except kitagent.AgentSettingsError as exc:
        return _refuse(str(exc))
    if result is None:
        print(f"nothing to remove: there is no {kitagent.MANIFEST_REL}, so the kit owns nothing in {kitagent.SETTINGS_REL}")
        return 0
    counts = (f"{len(result.removed)} entries the kit added (list entries and the guard), {len(result.restored)} sandbox switch(es) it set, "
              f"and {kitagent.MANIFEST_REL}")
    for line in result.restored:
        print(f"puts back: {line}")
    if not args.apply:
        sys.stdout.write(kitagent.diff_text(raw, result.settings) if result.settings is not None and raw is not None else "")
        print(f"dry run: would take out {counts} — add --apply to write")
        return 0
    try:
        writes_settings = kitagent.settings_differ(vault, result.settings)
        kitagent.remove_apply(vault, result)
    except kitagent.AgentSettingsError as exc:
        return _refuse(str(exc))
    print(f"took out {counts}" + ("" if writes_settings else f"; left {kitagent.SETTINGS_REL} alone, nothing in it to change"))
    return 0


def cmd_agent_settings(args) -> int:
    vault = _vault(args.vault, write=args.apply)
    if args.apply and vault == TEMPLATE_VAULT.resolve():
        sys.exit("that vault is the kit's own sample, not yours — --apply would write into this checkout. "
                 "Pass your own: --vault ~/Notes/vault")
    if args.remove:
        return _agent_settings_remove(vault, args)
    try:
        # --check answers for the choice the last --apply recorded, as doctor does, unless told otherwise.
        state = kitagent.claude_code_state(vault, allow_git=(args.allow_git or None) if args.check else args.allow_git)
    except kitlib.PolicyConfigError as exc:
        return _refuse(f"{exc} — no settings are generated until it is fixed (`kit.py validate` reports it)")
    except kitagent.AgentSettingsError as exc:
        return _refuse(str(exc))
    m = state.merge
    writes_settings = m.changed and kitagent.settings_differ(vault, m.settings)
    if args.apply and writes_settings:
        try:
            kitagent.refuse_symlinked_settings(vault)
        except kitagent.AgentSettingsError as exc:
            return _refuse(str(exc))
    for line in m.warnings:
        print(f"warning: {line}", file=sys.stderr)
    def overriding(flags: list[str]) -> list[str]:
        return [f"warning: {flag} — it overrides what this command writes (docs/security.md §5)" for flag in flags]
    plan = state.plan
    wanted = (f"{len(plan.deny)} deny rule(s), {len(plan.deny_read)} sandbox denyRead and "
              f"{len(plan.deny_write)} denyWrite entries")
    if plan.mode == kitagent.ALLOW_OPEN:
        wanted = (f"allow-open: {wanted}, {len(plan.allow_read)} allowRead entries and the open-folder guard")
    summary = f"{wanted} wanted; {len(m.added)} entries to add, {len(m.removed)} stale"
    if args.check:
        for flag in state.plan.flags:
            print(f"warning: {flag} (docs/security.md §5)", file=sys.stderr)
        for line in overriding(state.local_flags):
            print(line, file=sys.stderr)
        if not m.changed:
            print(f"ok: {kitagent.SETTINGS_REL} matches the vault ({summary})")
            return 0
        extra = [f"{len(m.flags_set)} sandbox flag(s) not set"] if m.flags_set else []
        if not (m.added or m.removed or m.flags_set):
            extra.append(f"{kitagent.MANIFEST_REL} out of date")
        print(f"drift: {', '.join([summary, *extra])} — {kitagent.APPLY_HINT}")
        return 1
    for note in state.plan.notes:
        print(f"note: {note}")
    for line in m.overrides:
        print(f"overrides your value: {line}")
    # Flags about what --apply leaves, not about the file before it: a guard this run writes is no warning.
    for line in overriding(state.after_flags):
        print(line)
    if not args.apply:
        for flag in state.local_flags:
            if flag not in state.after_flags:
                print(f"note: {kitagent.will_fix(flag)}")
    if not m.changed:
        print(f"nothing to do: {kitagent.SETTINGS_REL} already matches the vault ({summary})")
        return 0
    if not args.apply:
        text = kitagent.diff(state)
        sys.stdout.write(text or f"(no change to {kitagent.SETTINGS_REL}; only {kitagent.MANIFEST_REL} would be rewritten)\n")
        print(f"dry run: {summary} — add --apply to write {kitagent.SETTINGS_REL} and {kitagent.MANIFEST_REL}")
        return 0
    kitagent.apply(vault, state)
    if writes_settings:
        print(f"wrote {vault / kitagent.SETTINGS_REL} and {kitagent.MANIFEST_REL}: {summary}")
    else:
        print(f"wrote {kitagent.MANIFEST_REL}; left {kitagent.SETTINGS_REL} alone, it already matches: {summary}")
    print("  takes effect at the agent's next tool call; settings in .claude/settings.local.json, --settings and "
          "managed settings still apply on top (docs/security.md §5)")
    return 0


# ---------------------------------------------------------------- upgrade (#141), config migrate (#135)

def _say(plan: kitupgrade.Plan, done: bool) -> list[str]:
    return [line for s in plan.steps for line in ([d if done else todo for d, todo in s.lines] + s.notes)]


# A kit up to 0.3 reads only the old file, and with it gone applies no floors: not on a machine still on
# that kit, a clone the push reaches, nor in a bridge started before the upgrade.
_OLD_KITS = f"a kit up to 0.3 reads only {kitlib.LEGACY_CONFIG_REL} and applies no confidentiality floors once it is gone"


def _config_goes(plan: kitupgrade.Plan) -> bool:
    return any(c.rel == kitlib.LEGACY_CONFIG_REL for c in plan.changes)


def _git_hint(changed: list[str], removed: list[str]) -> str:
    rm = f"git rm -q --cached --ignore-unmatch {' '.join(removed)} && " if removed else ""
    return f"if the vault is in git, commit {'the move' if removed else 'it'}: {rm}git add {' '.join(changed)} && git commit"


def _committable(plan: kitupgrade.Plan) -> tuple[list[str], list[str]]:
    """(files to add, files to drop) of a plan, without what `.kit/` holds: machine state stays out of git."""
    changed = [c.rel for c in plan.changes if c.after.data is not None and not c.rel.startswith(".kit/")
               and not c.rel.endswith(kitupgrade.NEW_SUFFIX)]
    return [shlex.quote(r) for r in dict.fromkeys(sorted({kitlib.CONFIG_REL} & set(changed)) + [kitlib.LOCK_REL] + changed)], [
        c.rel for c in plan.changes if c.after.data is None]


def cmd_config_migrate(args) -> int:
    """Move the kit config from `.kit/config.yml` to `.okf-vault-kit.yaml` (#135); a dry run unless --apply.

    The migration and the transaction are `kitupgrade`'s; this is the direct way to them, with --force for
    a vault that has both files. Like every writer, `--apply` refuses the kit's own sample vault unless
    --vault names it; the dry run reads it, as other dry runs do.
    """
    vault = _vault(args.vault, write=args.apply, any_schema=True)
    try:
        plan = kitupgrade.plan(vault, args.force, only=kitupgrade.config_move)
        if plan is None or not any(s.lines for s in plan.steps):
            where = (f"the config is at {kitlib.CONFIG_REL}" if kitlib._present(vault / kitlib.CONFIG_REL)
                     else f"this vault has no {kitlib.CONFIG_REL}")
            if plan is not None:
                print(f"nothing to move: {where}, and no old {kitlib.LEGACY_CONFIG_REL} is left; {'; '.join(_say(plan, True))}")
            else:
                print(f"nothing to do: {where}, and no old {kitlib.LEGACY_CONFIG_REL} or .gitignore rule for it is left")
            return 0
        if args.apply:
            kitupgrade.apply(vault, plan)
    except kitupgrade.Refused as exc:
        return _refuse(str(exc))
    lines = _say(plan, args.apply)
    if _config_goes(plan):
        if args.apply:
            lines.append(f"now: restart any running bridge, which serves without floors until it reloads — {_OLD_KITS}")
            lines.append(f"before you push this: upgrade the kit on every machine and clone — {_OLD_KITS}")
        else:
            lines.append(f"before --apply: upgrade the kit on every machine and restart any running bridge — {_OLD_KITS}")
    print("\n".join(lines))
    if not args.apply:
        print("dry run: nothing written; add --apply to make these changes")
        return 0
    print(_git_hint(*_committable(plan)))
    return 0


def cmd_upgrade(args) -> int:
    """Bring a vault to the formats this kit works on, as one step; a dry run unless --apply (#141)."""
    vault = _vault(args.vault, write=args.apply, any_schema=True)
    try:
        return _upgrade(vault, args)
    except kitupgrade.Refused as exc:
        return _refuse(str(exc))


def cmd_layout(args) -> int:
    """Rename a vault's folders to the plain or the numbered names, with everything that points at them (#113)."""
    vault = _vault(args.vault, write=args.apply)
    try:
        plan, notes, left = kitlayout.plan(vault, args.to, args.show_confidential)
        for note in notes:
            print(note)
        if plan is None:
            print(f"nothing to do: no folder has the kit's {'numbered' if args.to == 'plain' else 'plain'} name")
            return 0
        errors, warnings = (kitupgrade.shown_findings(vault, f, plan.moves, args.show_confidential) for f in kitupgrade.check(vault, plan))
        if errors:
            print("`validate` would then report new errors:", *(f"  {e}" for e in errors[:10]), sep="\n")
            return _refuse("nothing was written; look at the lines named above, and if nothing is wrong with them, please report this")
        if args.apply:
            kitupgrade.apply(vault, plan)
    except kitupgrade.Refused as exc:
        return _refuse(str(exc))
    print("\n".join(_say(plan, args.apply)))
    for w in warnings[:10]:
        print(f"new from `validate` after this: {w}")
    _left_over(left, args.all)
    if not args.apply:
        print("dry run: nothing written; add --apply to make these changes as one step, which `kit.py upgrade --rollback` undoes. "
              "Close Obsidian and stop any bridge first, and commit your own changes if the vault is in git")
        return 0
    settings = kitagent.doctor_row(vault)[1]
    if settings not in ("ok", "-"):
        # First of all: until then the agent is denied the old names and may read the new ones.
        print(f"left to do now: `kit.py agent-settings claude-code --apply`, since they still deny the old folder names ({settings})")
    print("left to do: restart any running bridge; `kit.py index`; if you use qmd, `qmd update`")
    for problem in _registered_bridges(vault)[0]:
        print(f"left to do: {problem}")
    print("if the vault is in git: git add -A -- . ':!.kit' && git commit")
    print("undo: `kit.py upgrade --rollback`, on this machine; later, or on another one, "
          f"`kit.py layout --to {'numbered' if args.to == 'plain' else 'plain'}`")
    return 0


def _left_over(left: list[tuple[str, int, str]], everything: bool) -> None:
    """The old names that stay, by file: a few lines of each unless all are asked for."""
    if not left:
        return
    files: dict[str, list[tuple[int, str]]] = {}
    for rel, n, line in left:
        if rel:
            files.setdefault(rel, []).append((n, line))
    if hidden := sum(not rel for rel, _, _ in left):
        print(f"not rewritten and not shown: {hidden} line(s) in confidential files name an old folder (--show-confidential shows them)")
    left = [x for x in left if x[0]]
    if not left:
        return
    print(f"not rewritten, change by hand where it matters: {len(left)} line(s) in {len(files)} file(s) name an old folder")
    for rel, lines in files.items():
        for n, line in lines if everything else lines[:2]:
            print(f"  {rel}:{n}  {line[:120]}")
        if not everything and len(lines) > 2:
            print(f"  {rel}  and {len(lines) - 2} more (--all lists them)")


def _kept(kept: list[str]) -> None:
    for line in kept:
        print(f"kept your version of {line}")


def _upgrade(vault: Path, args) -> int:
    if kitlib.vault_schema(vault).unfinished:
        if not args.apply:
            print("an upgrade of this vault is running or was interrupted, and every other command refuses it until it is put "
                  "back.\ndry run: nothing written; --apply puts the vault back as it was before"
                  + (" and stops there" if args.rollback else ", then upgrades it"))
            return 1
        rec, kept = kitupgrade.recover(vault, args.force, args.show_confidential, functools.partial(kitlayout.rules_back, vault))
        _kept(kept)
        for note in rec.notes:
            print(note)
        print("put the vault back as it was before the interrupted upgrade")
        if args.rollback:
            return 0
    if args.rollback:
        schema = kitlib.vault_schema(vault)
        if schema.unknown:                   # a newer kit's upgrade is that kit's to undo
            return _refuse(schema.error or "")
        rec = kitupgrade.last(vault)
        if rec is None:
            print("nothing to roll back: the kit has not upgraded this vault, or that was undone")
            return 0
        verb = "put back" if args.apply else "would put back"
        rec.show = args.show_confidential
        revise = functools.partial(kitlayout.taken_back, rec.moves) if rec.moves else None
        guard = functools.partial(kitlayout.before_undo, vault, rec) if rec.moves else None
        names = {c.rel: kitupgrade.shown(vault, c.rel, rec.moves, rec.show) for c in rec.changes}
        # The preview refuses what the undo itself would; only an upgrade without renames has nothing more to check.
        kept = kitupgrade.rollback(vault, rec, args.force, revise, guard, dry=not args.apply) if args.apply or rec.moves else []
        for old, new in rec.moves:
            print(f"{'renamed' if args.apply else 'would rename'} {new} back to {old}")
        for c in rec.changes:
            if rec.moves and c.rel in kitupgrade.GIT_FILES:
                print(f"{c.rel} keeps the rules for both names")
            elif names[c.rel] is not None:
                print(f"{'removed' if args.apply else 'would remove'} {c.rel}" if c.before.data is None else f"{verb} {c.rel}")
        if hidden := sum(n is None for n in names.values()):
            print(f"{verb} {hidden} confidential file(s) (--show-confidential names them)")
        print(f"{verb} {kitlib.LOCK_REL} as it was" if rec.lock_before.data is not None else
              f"{'removed' if args.apply else 'would remove'} {kitlib.LOCK_REL}")
        _kept(kept)
        for note in rec.notes:
            print(note)
        if rec.moves and args.apply:
            settings = kitagent.doctor_row(vault)[1]
            if settings not in ("ok", "-"):
                print(f"left to do now: `kit.py agent-settings claude-code --apply`, since they still name the other folder names ({settings})")
            print("left to do: `kit.py index`; `kit.py validate` names any link in notes you wrote since that needs the old folder names")
        if not args.apply:
            print("dry run: nothing written; add --apply to undo the last upgrade")
        elif kitlib.vault_schema(vault).error:
            print("this kit refuses the vault as it is now; use the older kit with it, or run `kit.py upgrade --apply` again")
        return 0
    plan = kitupgrade.plan(vault)
    if plan is None or not any(s.lines for s in plan.steps):
        print(f"nothing to do: the vault is at schema {kitlib.vault_schema(vault).number}, and has nothing this kit would change")
        for line in _say(plan, True) if plan else []:
            print(line)
        return 0
    errors, warnings = kitupgrade.check(vault, plan)
    if errors and not args.force:
        print("\n".join(_say(plan, False)))
        print(f"`validate` would then report {len(errors)} new error(s):", *(f"  {e}" for e in errors[:10]), sep="\n")
        return _refuse("nothing was written, since the vault would be worse than before; fix what the errors name, or add --force")
    for w in warnings[:10]:
        print(f"new from `validate` after this: {w}")
    if not args.apply:
        print("\n".join(_say(plan, False)))
        if _config_goes(plan):
            print(f"before --apply: upgrade the kit on every machine and stop any running bridge — {_OLD_KITS}")
        print("dry run: nothing written; add --apply to make these changes as one step, which --rollback undoes")
        return 0
    kitupgrade.apply(vault, plan)
    print("\n".join(_say(plan, True)))
    # What an upgrade cannot do from here: named, never changed.
    print("left to do: restart any running bridge" + (f", before anything else — {_OLD_KITS}" if _config_goes(plan) else ""))
    for problem in _registered_bridges(vault)[0]:
        print(f"left to do: {problem}")
    settings = kitagent.doctor_row(vault)[1]
    if settings not in ("ok", "-"):
        print(f"left to do: agent settings: {settings}")
    print(_git_hint(*_committable(plan)))
    print("undo: `kit.py upgrade --rollback`, on this machine")
    return 0


# ---------------------------------------------------------------- graph

def _graph(vault: Path, show_confidential: bool = False, onto: kitgraph.Ontology | None = None) -> kitgraph.Graph:
    """The graph every `graph` command and `llm ask --graph` reads: confidential notes left out.

    The same redaction as the bridge's graph tools (#52). A graph command prints or writes node
    titles, descriptions and full frontmatter, and its output is what lands in a model's prompt
    or in a file an agent can open, so hiding stops at neither. --show-confidential opts back in.
    """
    g = kitgraph.build_graph(vault, onto)
    return g if show_confidential else kitgraph.redact_vault(g, vault)


def _hidden_line(full: int, shown: kitgraph.Graph) -> str:
    """A count, never a name: how many notes the redaction left out, and how to include them."""
    left_out = full - len(shown.nodes)
    return (f"{left_out} confidential note(s) left out (--show-confidential includes them)"
            if left_out else "")


def cmd_graph_build(args) -> int:
    vault = _vault(args.vault, write=True)            # it writes .kit/graph.* into the vault
    onto = kitgraph.load_ontology(vault)
    full = kitgraph.build_graph(vault, onto)
    g = full if args.show_confidential else kitgraph.redact_vault(full, vault)
    paths = kitgraph.write_artifacts(vault, g, onto, Path(args.out) if args.out else None)
    notes = sum(1 for n in g.nodes.values() if n.kind == "note")
    print(f"graph: {len(g.nodes)} nodes ({notes} notes), {len(g.edges)} edges, {len(g.findings)} finding(s)")
    if hidden := _hidden_line(len(full.nodes), g):
        print(hidden)
    for f in g.findings:
        print("  " + f.render())
    for k, p in paths.items():
        print(f"  {k:7} {p}")
    return 0


def cmd_graph_export(args) -> int:
    vault = _vault(args.vault)
    onto = kitgraph.load_ontology(vault)
    g = _graph(vault, args.show_confidential, onto)
    ctx = kitgraph.load_context(vault, onto)
    if args.format == "json":
        text = json.dumps(kitgraph.to_json(g), indent=1, ensure_ascii=False)
    elif args.format == "nt":
        text = "\n".join(kitgraph.to_ntriples(g, ctx, onto.base_iri))
    else:
        text = json.dumps(kitgraph.to_jsonld(g, ctx, onto.base_iri), indent=1, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8", newline="\n"); print(f"wrote {args.out}")
    else:
        print(text)
    return 0


def cmd_graph_query(args) -> int:
    # --rebuild asks for a write. The rebuild a missing, stale or unredacted .kit/graph.sqlite
    # triggers on its own is a cache refresh into the vault's .kit/: in a vault the user named it
    # happens, but the kit's sample is only read when no vault was given, so there the query is
    # answered from memory instead. `init` copies that sample whole, and a release archive has no
    # .gitignore to keep a graph cache out of every new vault (#114).
    vault = _vault(args.vault, write=args.rebuild)
    may_write = args.rebuild or _vault_given(args.vault)
    db = vault / kitgraph.KIT_DIR / "graph.sqlite"
    want = kitgraph.CONFIDENTIAL_SHOWN if args.show_confidential else kitgraph.CONFIDENTIAL_HIDDEN
    import sqlite3
    have = kitgraph.sqlite_confidential(db) if db.exists() else None
    # Nor from a file built from other notes than those on disk now: a note marked confidential
    # since the build is still in it (#52). A file that records no signature counts as stale.
    stale = db.exists() and kitgraph.sqlite_meta(db, "notes") != kitgraph.signature_digest(kitgraph.note_set_signature(vault))
    # A default query must not be answered from a file built with --show-confidential, or by a kit
    # that redacted nothing yet (no mode recorded): rewrite it redacted, which also takes the
    # confidential nodes off the disk. --show-confidential never writes them as a side effect of a
    # query unless --rebuild asks for it; `graph build --show-confidential` is the deliberate way.
    # A stale file is rewritten in the mode it already has, so that never adds them either.
    if may_write and (args.rebuild or (not args.show_confidential and have != want) or (have == want and stale)):
        if db.exists() and have != want and not args.rebuild:
            print(f"{db} was built with confidential notes in it; rebuilding it without them", file=sys.stderr)
        onto = kitgraph.load_ontology(vault)
        kitgraph.write_artifacts(vault, _graph(vault, args.show_confidential, onto), onto)
        have, stale = want, False
    if have == want and not stale:
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)  # as_uri(): drive letters and spaces are not URI-safe
    else:
        con = kitgraph.to_sqlite(_graph(vault, args.show_confidential), ":memory:")
    try:
        cols, rows = kitgraph.query_sqlite(con, args.sql, args.limit)
    except (ValueError, sqlite3.Error) as exc:
        print(f"query error: {exc}"); return 1
    finally:
        con.close()
    if args.json:
        print(json.dumps([dict(zip(cols, r, strict=True)) for r in rows], ensure_ascii=False, indent=1))
    else:
        print("\t".join(cols))
        for r in rows:
            print("\t".join("" if v is None else str(v) for v in r))
    return 0


def cmd_graph_neighbors(args) -> int:
    g = _graph(_vault(args.vault), args.show_confidential)
    preds = [p.strip() for p in args.pred.split(",")] if args.pred else None
    rows = kitgraph.neighbors(g, args.node, args.depth, preds)
    if not rows:
        print("no node or no neighbours"); return 1
    for src, p, dst, d in rows:
        print(f"{'  ' * (d - 1)}{src} —{p}→ {dst}")
    return 0


def cmd_graph_path(args) -> int:
    g = _graph(_vault(args.vault), args.show_confidential)
    path = kitgraph.shortest_path(g, args.a, args.b)
    if not path:
        print("no path"); return 1
    for src, p, dst in path:
        print(f"{src} —{p}→ {dst}")
    return 0


def cmd_graph_pack(args) -> int:
    g = _graph(_vault(args.vault), args.show_confidential)
    text = kitgraph.context_pack(g, args.node, args.depth)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n"); print(f"wrote {args.out}")
    else:
        print(text)
    return 0


# ---------------------------------------------------------------- reconcile / todos / minutes

def cmd_reconcile(args) -> int:
    vault = _vault(args.vault, write=args.apply)
    changes = kitrecon.reconcile(vault, apply=args.apply)
    if args.json:
        print(json.dumps([c.__dict__ for c in changes], indent=1, ensure_ascii=False))
    elif not changes:
        print("hubs and notes agree; nothing to reconcile")
    else:
        for c in changes:
            print(c.render())
        if not args.apply and any(c.code in ("hub_drift", "hub_missing_row", "state_conflict") for c in changes):
            print("\nrun again with --apply to update hub rows and derived states (notes are the source of truth)")
    return 0 if args.apply or not changes else 2


def cmd_todos(args) -> int:
    vault = _vault(args.vault, write=args.sync_done or args.digest is not None)
    full = kitrecon.todo_report(vault, sync_done=args.sync_done)
    # What is listed leaves out tasks in confidential notes, as the bridge's vault_todos does: the
    # listing is what gets pasted into a model or a ticket (#52). What acts works on every task:
    # --sync-done ticked its copies inside todo_report, and the digest filters itself.
    rep = full if args.show_confidential else full.without_confidential()
    owner = args.owner.lower() if args.owner else ""

    def mine(t) -> bool:
        return not owner or (t.owner or "").lower() == owner

    hidden = sum(1 for t in full.tasks if t.file in full.confidential and mine(t)) if rep is not full else 0
    left_out = (f"{hidden} task(s) in confidential notes left out (--show-confidential includes them)"
                if hidden else "")
    tasks = [t for t in (rep.tasks if args.all else rep.open) if mine(t)]
    if args.json:
        print(json.dumps([t.__dict__ for t in tasks], indent=1, ensure_ascii=False))
        if left_out:
            print(left_out, file=sys.stderr)       # stdout stays one JSON document
    else:
        # the filter applies here too: a summary that ignores --owner reads as "nothing is assigned to you"
        overdue = [t for t in rep.overdue if mine(t)]
        due_soon = [t for t in rep.due_soon if mine(t)]
        duplicates = [grp for grp in rep.duplicates if any(mine(t) for t in grp)]
        conflicts = [grp for grp in rep.done_conflicts if any(mine(t) for t in grp)]
        open_tasks = [t for t in rep.open if mine(t)]
        all_tasks = [t for t in rep.tasks if mine(t)]
        scope = f" for owner {args.owner}" if owner else ""
        print(f"{len(open_tasks)} open / {len(all_tasks)} tasks{scope} — {len(overdue)} overdue, {len(due_soon)} due within 7 days, "
              f"{len(duplicates)} duplicated, {len(conflicts)} done/open conflict(s)")
        if left_out:
            print(left_out)
        for label, items in (("OVERDUE", overdue), ("DUE SOON", due_soon)):
            for t in items:
                print(f"  {label:9} {t.due}  {t.text}  ({t.owner or '-'})  {t.file}:{t.line}")
        for grp in conflicts:
            print(f"  CONFLICT  {grp[0].text}  in " + ", ".join(f"{t.file}:{t.line}{'(done)' if t.done else ''}" for t in grp))
        if full.synced:
            # every task ticked, counted, not named: the view would undercount what changed on disk
            print(f"  synced {len(full.synced)} task(s) to done")
        for skip in full.skipped:
            print(f"  skipped: {skip}")
    if args.digest is not None:
        out = kitrecon.write_digest(vault, full, args.digest or None)
        print(f"digest written: {out}")
    return 0


def _decode_recap(data: bytes, source: str) -> str:
    """Decode a recap as the field writes one: UTF-8 with or without a BOM, or UTF-16 from PowerShell.

    The bytes are decoded here rather than by the stream so that neither a Windows code page
    nor a leading BOM can reach the vault; anything else fails with a message, not a traceback.
    """
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        sys.exit(f"{source} is not UTF-8 or UTF-16 text (byte 0x{data[exc.start]:02x} at offset {exc.start}); re-save it as UTF-8")


def _iso_date(value: str) -> dt.date:
    """An argparse type: a calendar date as YYYY-MM-DD, or a usage error naming the value.

    `date.fromisoformat` raised straight out of `minutes` for `--date 2026-02-30` (#114). As a
    `type=`, the refusal comes before the vault is resolved or the recap is read.
    """
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date that exists, as YYYY-MM-DD: {value!r} ({exc})") from exc


def cmd_minutes(args) -> int:
    vault = _vault(args.vault, write=not args.dry_run)
    if args.file == "-":
        text = _decode_recap(sys.stdin.buffer.read(), "the recap on stdin")
    else:
        text = _decode_recap(Path(args.file).read_bytes(), args.file)
    date = args.date or dt.date.today()
    people = [p.strip() for p in args.people.split(",")] if args.people else None
    extra = None
    if args.llm:
        extra = _llm_structure(text, args.base_url or DEFAULT_BASE_URL, args.model or DEFAULT_MODEL)
    try:
        # A note may raise its confidentiality, never lower it (#52). By default people and the
        # project are linked as the whole vault knows them, and a meeting that links a confidential
        # note becomes confidential itself; --keep-open links only the notes that are not
        # confidential and keeps every other name as written. The recap text is filed as written.
        m = kitrecon.file_minutes(vault, text, args.title, date, args.project, people, args.kind,
                                  dry_run=args.dry_run, force=args.force, daily=args.daily, extra=extra,
                                  mode="plain" if args.keep_open else "raise")
    except FileExistsError as exc:
        print(exc); return 1
    except kitlib.PolicyConfigError as exc:
        return _refuse(f"{exc} (`kit.py validate` reports it; --keep-open files without linking)")
    print(f"{'would write' if args.dry_run else 'wrote'} {m.path}")
    print(f"  people: {', '.join(m.names) or '-'}   project: {m.project or '-'}   unresolved: {', '.join(m.unresolved) or '-'}")
    if m.confidential_links:
        print(f"  {'would be marked' if args.dry_run else 'marked'} confidential because it links {len(m.confidential_links)} note(s)"
              " marked confidential; --keep-open files it open with their names as plain text")
    print(f"  {len(m.outcomes)} outcomes, {len(m.decisions)} decisions, {len(m.actions)} actions")
    for a in m.actions:
        print("  " + a)
    for skip in m.skipped:
        print(f"  skipped: {skip}")
    return 0


def _llm_structure(text: str, base: str, model: str) -> dict | None:
    prompt = ("Extract from this meeting recap. Reply with JSON only, no prose, shaped exactly as "
              '{"outcomes": [..], "decisions": [..], "actions": [{"text": "...", "owner": "...", "due": "YYYY-MM-DD or empty"}]}.\n\n' + text)
    try:
        raw = _chat(base, model, [{"role": "system", "content": "You extract structured minutes. JSON only."}, {"role": "user", "content": prompt}], max_tokens=800)
        data = json.loads(re.sub(r"```(?:json)?|```", "", raw).strip())
    except Exception as exc:  # noqa: BLE001
        print(f"  (LLM structuring skipped: {exc.__class__.__name__}: {exc})")
        return None
    actions = []
    for a in data.get("actions", []):
        if isinstance(a, dict) and a.get("text"):
            meta = ", ".join(x for x in (str(a.get("owner") or ""), f"due {a['due']}" if a.get("due") else "") if x)
            actions.append(f"- [ ] {a['text'].strip().rstrip('.')}" + (f" — {meta}" if meta else ""))
        elif isinstance(a, str):
            actions.append(f"- [ ] {a.strip()}")
    return {"outcomes": [str(x) for x in data.get("outcomes", [])], "decisions": [str(x) for x in data.get("decisions", [])], "actions": actions}


# ---------------------------------------------------------------- examples

def _sample_notes(vault: Path) -> list[kitlib.Note]:
    """Notes the vault ships to demonstrate itself, marked machine-readably.

    `example: true` in frontmatter is the boundary. The `(example)` suffix in a title is its
    human rendering and is deliberately not the marker: it was one of four inconsistent ways the
    set used to be signalled, and a person following "delete the (example) notes" left two
    fake colleagues behind and broke fifteen links.
    """
    return [n for n in kitlib.load_vault(vault)
            if isinstance(n.frontmatter, dict) and n.frontmatter.get("example") is True]


def _lines_referencing(path: Path, targets: set[Path], vault: Path) -> list[int]:
    """Indices of lines carrying a markdown link to any target, code fences and spans excluded.

    Whole-line removal is right for every shape these references take — a list item, a table row,
    a numbered priority — and a link inside a code span is a naming example, not a reference, so
    `system/conventions.md` keeps the filename it teaches with.
    """
    out: list[int] = []
    in_fence = False
    for i, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines()):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        bare = kitlib.CODE_SPAN_RE.sub("", line)
        for m in list(kitlib.MD_LINK_RE.finditer(bare)) + list(kitlib.MD_IMAGE_RE.finditer(bare)):
            target = kitlib.local_link(m.group(1))
            if target is None:
                continue
            target = urllib.parse.unquote(target.split("#", 1)[0])
            if not target:
                continue
            resolved = (vault / target.lstrip("/")) if target.startswith("/") else (path.parent / target)
            with contextlib.suppress(OSError):
                if resolved.resolve() in targets:
                    out.append(i)
                    break
    return out


def _names_sample(value: Any, resolver: kitgraph.Resolver, ranges: list[str], from_rel: str, samples: set[str]) -> bool:
    """Does this reference entry point at a sample note, by a name that can only mean that note?

    A link, a wikilink, the file name or the full title. Not an alias or a first name alone: the
    sample people are `Alex` and `Sam` by alias, and so may be real colleagues, so `people: [Alex]`
    is a name the user wrote and stays (#114). Left behind, it is an unresolved reference that
    `validate` reports; pruned, it was a colleague gone from the note without a word.
    """
    if not isinstance(value, str):
        return False
    tid, method, _ = resolver.resolve(value, ranges, from_rel)
    if tid not in samples:
        return False
    if method in ("link", "wikilink"):
        return True
    node = resolver.nodes[tid]
    raw = value.strip().lower().removesuffix(".md")
    return kitgraph._norm(value) == kitgraph._norm(node.title) or raw == Path(node.path).stem.lower()


def _frontmatter_repairs(note: kitlib.Note, onto: kitgraph.Ontology, resolver: kitgraph.Resolver,
                         samples: set[str]) -> dict[str, Any]:
    """The note's reference lists with the entries that name a sample dropped.

    The ontology resolves `people: [Alex Example]` by title, so deleting the note leaves the
    property pointing at nothing and `validate --strict` red, which is the whole failure this
    command exists to prevent. Only the properties the ontology declares `type: ref` for the
    note's class are touched (through `property_aliases`, so an aliased key counts too): tags and
    every other list are the user's text, not references (#114). Only lists are pruned: a scalar
    reference cannot be removed without deciding whether the key is required, and none of the
    shipped sample set has one.
    """
    fm = note.frontmatter or {}
    cls = str(fm.get("type") or "")
    refs = onto.ref_props(cls if onto.has_class(cls) else "node")
    out: dict[str, Any] = {}
    for key, value in fm.items():
        spec = refs.get(onto.canonical_key(key))
        if spec is None or not isinstance(value, list):
            continue
        kept = [v for v in value if not _names_sample(v, resolver, spec.range, note.rel, samples)]
        if len(kept) != len(value):
            out[key] = kept
    return out


def cmd_examples(args) -> int:
    vault = _vault(args.vault, write=not args.dry_run)
    if args.action != "remove":
        return 2
    samples = _sample_notes(vault)
    if not samples:
        print("no notes are marked `example: true` — nothing to remove")
        return 0
    targets = {n.path.resolve() for n in samples}

    onto = kitgraph.load_ontology(vault)
    resolver = kitgraph.Resolver(kitgraph.build_graph(vault, onto).nodes, onto)
    sample_ids = {n.rel for n in samples}
    repairs: dict[Path, list[int]] = {}
    fm_repairs: dict[Path, dict[str, Any]] = {}
    for note in kitlib.load_vault(vault):
        if note.path.resolve() in targets:
            continue
        hits = _lines_referencing(note.path, targets, vault)
        if hits:
            repairs[note.path] = hits
        props = _frontmatter_repairs(note, onto, resolver, sample_ids)
        if props:
            fm_repairs[note.path] = props

    print(f"{len(samples)} sample note(s) to delete:")
    for n in sorted(samples, key=lambda x: x.rel):
        print(f"  - {n.rel}")
    if repairs:
        total = sum(len(v) for v in repairs.values())
        print(f"{total} referring line(s) to remove, in {len(repairs)} file(s):")
        for path in sorted(repairs):
            for i in repairs[path]:
                line = path.read_text(encoding="utf-8-sig").splitlines()[i].strip()
                print(f"  - {path.relative_to(vault).as_posix()}:{i + 1}  {line[:90]}")
    if fm_repairs:
        print(f"{len(fm_repairs)} file(s) with frontmatter entries to prune:")
        for path in sorted(fm_repairs):
            for key, value in fm_repairs[path].items():
                print(f"  - {path.relative_to(vault).as_posix()}  {key}: -> {value}")
    print("index.md will be regenerated.")
    if args.dry_run:
        print("\ndry run — nothing was changed. Re-run without --dry-run to apply.")
        return 0

    for path, hits in repairs.items():
        drop = set(hits)
        text = path.read_text(encoding="utf-8-sig")
        kept = [ln for i, ln in enumerate(text.splitlines()) if i not in drop]
        path.write_text("\n".join(kept) + ("\n" if text.endswith("\n") else ""),
                        encoding="utf-8", newline="\n")
    for path, props in fm_repairs.items():
        kitlib.set_frontmatter(path, props)
    for n in samples:
        n.path.unlink()
    kitlib.write_index(vault)
    kitlib.append_log(vault, f"Removed {len(samples)} example note(s) and their references.", "Update")
    print(f"\nremoved {len(samples)} note(s); repaired {len(repairs) + len(fm_repairs)} file(s); index regenerated")
    print("run `kit.py validate --strict` to confirm")
    return 0


# ---------------------------------------------------------------- proposals (human-in-the-loop writes)

def _bridge_modules():
    sys.path.insert(0, str(ROOT / "mcp"))
    import bridge_policy
    import vault_bridge
    return bridge_policy, vault_bridge


def cmd_proposals(args) -> int:
    bridge_policy, vault_bridge = _bridge_modules()
    try:
        return _proposals(args, bridge_policy, vault_bridge)
    except bridge_policy.PolicyError as exc:
        # Refusing a proposal at apply time is what the policy layer is for; docs/security.md
        # advertises this path, so it reports rather than crashes.
        print(f"refused: {exc}", file=sys.stderr)
        return 1


def _proposals(args, bridge_policy, vault_bridge) -> int:
    vault = _vault(args.vault, write=args.action in ("apply", "reject"))
    store = bridge_policy.ProposalStore(vault / kitgraph.KIT_DIR / "proposals")
    if args.action == "list":
        items = store.pending()
        if not items:
            print("no pending proposals"); return 0
        for rec in items:
            a = rec["args"]; target = a.get("file") or a.get("name") or a.get("title") or "today's daily note"
            preview = str(a.get("content") or a.get("text") or a.get("value") or "").replace("\n", " ")[:80]
            print(f"{rec['id']}  {rec['tool']:13} → {target}  {preview!r}")
        return 0
    if args.action == "show":
        _, rec = store.get(args.id); print(json.dumps(rec, indent=1, ensure_ascii=False)); return 0
    if args.action == "apply":
        backend = vault_bridge.FsBackend(vault)
        out = store.apply(args.id, backend)
        kitlib.append_log(vault, f"Applied proposal {args.id} ({out})", "Update")
        print(f"applied {args.id}: {out}"); return 0
    if args.action == "reject":
        store.reject(args.id, getattr(args, "reason", None) or ""); print(f"rejected {args.id}"); return 0
    return 2


# ---------------------------------------------------------------- llm

SMOKE_TOKEN = "KIT-OK"
SMOKE_ANSWER_TOKENS = 64     # six characters of answer; kitproviders adds the thinking headroom


def _chat(base_url: str, model: str, messages: list[dict], temperature: float = 0.2,
          max_tokens: int = kitproviders.ANSWER_TOKENS) -> str:
    return kitproviders.llm_provider(base_url).chat(model, messages, temperature, max_tokens)


def _complete(base_url: str, model: str, messages: list[dict], temperature: float = 0.2,
              max_tokens: int = kitproviders.ANSWER_TOKENS) -> kitproviders.ChatResult:
    return kitproviders.llm_provider(base_url).complete(model, messages, temperature, max_tokens)


def _normalised(text: str) -> str:
    """Letters and digits only, folded to lower case — what a smoke answer is compared on."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _smoke_passed(answer: str) -> bool:
    """True when `answer` is the smoke token, allowing for a small model's phrasing.

    The question smoke asks is whether the endpoint completes, not whether a 2B model punctuates:
    `KIT`, `"KIT-OK."` and `kit ok` all prove the same thing. Case, punctuation and whitespace are
    dropped and the match runs both ways, so a truncated token still counts.
    """
    got, want = _normalised(answer), _normalised(SMOKE_TOKEN)
    return bool(got) and (want in got or got in want)


def _http_detail(exc: BaseException) -> str:
    """What the server said in an error response — LM Studio names the actual problem there."""
    if not isinstance(exc, urllib.error.HTTPError):
        return ""
    try:
        body = exc.read().decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""
    return f": {body[:300]}" if body else ""


def cmd_llm_smoke(args) -> int:
    base = args.base_url or DEFAULT_BASE_URL
    try:
        with kitproviders.urlopen(f"{base}/models", timeout=5) as r:
            models = [m.get("id") for m in json.load(r).get("data", [])]
    except Exception as exc:  # noqa: BLE001
        print(f"endpoint {base} not reachable: {exc}")
        return 2
    print(f"models available: {models}")
    model = args.model or DEFAULT_MODEL or (models[0] if models else "")
    try:
        res = _complete(base, model, [
            {"role": "system", "content": "You are a terse assistant."},
            {"role": "user", "content": f"Reply with exactly the text {SMOKE_TOKEN} and nothing else."},
        ], max_tokens=SMOKE_ANSWER_TOKENS)
    except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
        # the state smoke exists to diagnose: the server answers /models and cannot complete
        print(f"endpoint {base} answered /models but not the chat call "
              f"({exc.__class__.__name__}: {exc}){_http_detail(exc)}")
        print("server up, no model loaded — load one in LM Studio (Developer tab), or pass --model" if not models
              else f"the endpoint lists {len(models)} model(s) but would not complete — load one in the app, "
                   f"or name it with --model")
        return 2
    answer = res.content.strip()
    thinking = f" reasoning={len(res.reasoning)} chars" if res.reasoning else ""
    print(f"model={model!r} answer={answer!r}{thinking}")
    if res.out_of_budget:
        print(res.budget_hint())
        return 1
    if _smoke_passed(answer):
        return 0
    print(f"the endpoint completes but did not answer {SMOKE_TOKEN} — it is reachable and the model "
          f"is not following a one-line instruction; try another model")
    return 1


def _confidential(vault: Path, rel: str) -> bool:
    """True when the note is confidential — by its own `sensitivity`, or by a folder floor or path
    rule in `.okf-vault-kit.yaml` — the line the MCP bridge enforces."""
    # Only the two schemes a search provider can hand back as a hit. Not the link rule
    # (`kitlib.is_external_link`): `Re: plan.md` is a note name on macOS and Linux, and a
    # scheme-shaped name must not exempt a note from the check (#114).
    if not rel or rel.startswith(("http://", "https://")):
        return False
    # The shared predicate fails closed like the bridge: an unreadable note, a YAML error or a
    # block a BOM hid counts as confidential. A path to no file stays False, as in the bridge.
    return kitlib.is_confidential(vault, rel)


# The cap of the over-fetch in `llm ask`; the bridge's Guarded.SEARCH_FETCH_CAP, for the same reason.
ASK_FETCH_CAP = 100


def _note_id(rel: str) -> str:
    """One spelling per note, so a note found by search and named in the question counts once."""
    return rel if rel.endswith(".md") else rel + ".md"


def _search_hits(vault: Path, question: str, n: int, collection: str | None,
                 provider: str | None = None) -> list[dict]:
    """Ask the configured search provider, then fall back.

    Two different fallbacks, both needed: `search_provider` falls back when the tool is not
    installed, and this one when it is installed but answers nothing — an unindexed vault, a
    collection that was never embedded, a qmd that errored. Without it, `llm ask` on a fresh
    vault says "no matching notes found" while the note sits right there.
    """
    p = kitproviders.search_provider(vault, provider)
    hits = p.query(vault, question, n, collection)
    if not hits and p.name != kitproviders.NaiveSearch.name:
        hits = kitproviders.NaiveSearch().query(vault, question, n, collection)
    return [h.as_dict() for h in hits]


def cmd_llm_ask(args) -> int:
    vault = _vault(args.vault)
    refusal = kitlib.config_refusal(vault)
    if refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2
    base = args.base_url or DEFAULT_BASE_URL
    collection = kitproviders.collection_name(vault, args.collection)
    # The provider applies its limit before the confidential filter below, so asking it for -n let
    # confidential notes that ranked first use up the slots. Asked once for more, with the bridge's
    # rule (Guarded.search), never again in a loop: a qmd search is a process with a timeout.
    fetch = min(max(args.n, 1) * 3 + 10, ASK_FETCH_CAP)
    hits = _search_hits(vault, args.question, fetch, collection, getattr(args, "search_provider", None))
    if not hits:
        print("no matching notes found")
        return 1
    # A confidential hit is dropped whole: no path, no title, no snippet. The bridge hides titles
    # too (its graph is redacted because nodes carry them), and `llm ask` agrees with it (#52).
    # Only the count is shown; it is not a secret.
    withheld: set[str] = set()
    visible = []
    for h in hits:
        if len(visible) >= args.n:
            break       # what ranks below the last source was never going to be sent, so it is not counted either
        rel = kitproviders.hit_rel(h["file"])
        if _confidential(vault, rel):
            withheld.add(_note_id(rel))
        else:
            visible.append(h)
    hits = visible
    facts = ""
    if args.graph:
        full = kitgraph.build_graph(vault)
        g = kitgraph.redact_vault(full, vault)           # the packs name neighbours by title
        wanted: list[str] = []
        for nid in kitgraph.mentions(full, args.question):                # notes named in the question come first
            if nid in g.nodes:
                wanted.append(nid)
            else:
                withheld.add(_note_id(nid))
        for h in hits[: min(3, len(hits))]:
            nid = kitgraph.resolve_id(g, kitproviders.hit_rel(h["file"]))
            if nid and nid not in wanted:
                wanted.append(nid)
        packs = [kitgraph.context_pack(g, nid, 1) for nid in wanted[:4]]
        for nid in wanted[:2]:                                              # and their text joins the sources
            if nid in g.nodes and g.nodes[nid].kind == "note" and not any(kitproviders.hit_rel(h["file"]).endswith(nid) for h in hits):
                n = g.nodes[nid]
                hits.insert(0, {"file": nid, "title": n.title, "snippet": (vault / nid).read_text(encoding="utf-8")[:600], "score": None})
        if packs:
            facts = "\n\nFacts from the vault graph (authoritative for relations, states, dates):\n\n" + "\n".join(packs)
    if withheld:
        print(f"{len(withheld)} matching confidential note(s) were left out of the prompt.")
    if not hits and not facts:
        print("no matching notes found that may be sent to the model")
        return 1
    context = "\n\n".join(f"[{i+1}] {h['file']} — {h['title']}\n{h['snippet']}" for i, h in enumerate(hits))
    messages = [
        {"role": "system", "content": "You answer questions about the user's notes using ONLY the provided sources and facts. Cite sources as [n]. Prefer the graph facts for relationships, owners, states and dates. If the sources do not contain the answer, say so plainly. Answer in the language of the question."},
        {"role": "user", "content": f"Sources:\n\n{context}{facts}\n\nQuestion: {args.question}"},
    ]
    if args.dry_run:
        print("--- system ---"); print(messages[0]["content"]); print("--- user ---"); print(messages[1]["content"])
        return 0
    try:
        res = _complete(base, args.model or DEFAULT_MODEL, messages)
    except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
        print(f"endpoint {base} did not answer ({exc.__class__.__name__}: {exc}){_http_detail(exc)}. Sources found:")
        for i, h in enumerate(hits):
            print(f"  [{i+1}] {h['file']}")
        return 2
    if res.out_of_budget:
        print(f"{res.budget_hint()}. Sources found:")
        for i, h in enumerate(hits):
            print(f"  [{i+1}] {h['file']}")
        return 2
    print(res.content.strip())
    print("\nSources:")
    for i, h in enumerate(hits):
        print(f"  [{i+1}] {h['file']}")
    return 0


# ---------------------------------------------------------------- test

def test_command(start: Path, top: Path, pattern: str | None = None) -> list[str]:
    """unittest discovery through tests/runner.py, which stops a test that hangs (KIT_TEST_TIMEOUT)."""
    cmd = [sys.executable, str(ROOT / "tests" / "runner.py"), "discover", "-s", str(start), "-t", str(top), "-v"]
    if pattern:
        cmd += ["-p", pattern]
    return cmd


def cmd_test(args) -> int:
    if args.jobs == 1:
        cmd = test_command(ROOT / "tests", ROOT, args.pattern)
    else:
        cmd = [sys.executable, str(ROOT / "tests" / "runner.py"), "--jobs", str(args.jobs), str(ROOT / "tests"), str(ROOT), args.pattern or "test*.py"]
    return subprocess.call(cmd, env={**os.environ, "PYTHONIOENCODING": "utf-8"})


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    kitlib.use_utf8_io()
    ap = argparse.ArgumentParser(prog="kit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"okf-vault-kit {kitlib.KIT_VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="check tools, endpoint and vault"); p.add_argument("--vault"); p.add_argument("--base-url")
    only = p.add_mutually_exclusive_group()
    only.add_argument("--report", metavar="FILE", help="also write a redacted report (no note content) to send with feedback")
    only.add_argument("--check", action="store_true",
                      help="only say whether the vault is healthy, and exit 1 when it is not: its schema fits this kit, the "
                           "config works, `validate` passes, agent settings have not drifted, and no client registers a "
                           "bridge from a kit too old for it. Needs --vault or KIT_VAULT; for a git hook or CI")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("init", help="create a personal vault from the template")
    p.add_argument("--target", required=True); p.add_argument("--actor", help="human:<handle> — replaces human:me in the copied vault")
    p.add_argument("--collection", help="qmd collection name (default: derived from the vault path, so two vaults do not share one index)"); p.add_argument("--no-qmd", action="store_true"); p.add_argument("--force", action="store_true")
    p.add_argument("--root-inbox", action="store_true", help="also write a raw Inbox.md at the root, for a tool that appends lines to a note at a fixed path")
    p.add_argument("--layout", choices=kitlayout.TARGETS, help="folder names: plain (the default for a new vault) or numbered (a number in front, for a fixed order in every file list)")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("index", help="regenerate index.md"); p.add_argument("--vault"); p.set_defaults(fn=cmd_index)
    # allow_abbrev=False: `--app` must not stand in for `--apply` on a command that writes.
    vp = p = sub.add_parser("validate", help="OKF conformance, links, ontology", allow_abbrev=False); p.add_argument("--vault"); p.add_argument("--strict", action="store_true", help="fail on this kit's own rules too — links, ontology and warnings — not only on OKF §11 conformance "
                        "and an ontology alias onto or away from `sensitivity`, which fail either way")
    p.add_argument("--ontology", action="store_true", help="force the ontology checks (default: on when the system folder has an ontology.yml)"); p.add_argument("--no-ontology", action="store_true")
    p.add_argument("--fix-aliases", action="store_true",
                   help="instead of validating, list each note whose frontmatter uses a property alias from the ontology "
                        "and the rename to its canonical name (dry run); only the key changes, and a note that sets "
                        "both names is refused")
    p.add_argument("--apply", action="store_true", help="with --fix-aliases: make the renames"); p.set_defaults(fn=cmd_validate)
    gp = sub.add_parser("graph", help="build, export and query the vault graph"); gsub = gp.add_subparsers(dest="graph_cmd", required=True)
    p = gsub.add_parser("build", help="write .kit/graph.{json,nt,jsonld,sqlite}"); p.add_argument("--vault"); p.add_argument("--out"); p.set_defaults(fn=cmd_graph_build)
    p = gsub.add_parser("export", help="print or write one format"); p.add_argument("--vault"); p.add_argument("--format", choices=["json", "nt", "jsonld"], default="json"); p.add_argument("--out"); p.set_defaults(fn=cmd_graph_export)
    p = gsub.add_parser("query", help="SQL over .kit/graph.sqlite (SELECT only)"); p.add_argument("sql"); p.add_argument("--vault"); p.add_argument("--json", action="store_true"); p.add_argument("--rebuild", action="store_true"); p.add_argument("--limit", type=int, default=200); p.set_defaults(fn=cmd_graph_query)
    p = gsub.add_parser("neighbors", help="edges around a note"); p.add_argument("node"); p.add_argument("--vault"); p.add_argument("--depth", type=int, default=1); p.add_argument("--pred", help="comma-separated predicates"); p.set_defaults(fn=cmd_graph_neighbors)
    p = gsub.add_parser("path", help="shortest path between two notes"); p.add_argument("a"); p.add_argument("b"); p.add_argument("--vault"); p.set_defaults(fn=cmd_graph_path)
    p = gsub.add_parser("pack", help="markdown context pack for a note (for models)"); p.add_argument("node"); p.add_argument("--vault"); p.add_argument("--depth", type=int, default=1); p.add_argument("--out"); p.set_defaults(fn=cmd_graph_pack)
    for _p in gsub.choices.values():   # one flag, one meaning, as on the bridge: hidden unless asked for
        _p.add_argument("--show-confidential", action="store_true",
                        help="include notes with sensitivity: confidential (left out by default, as on the bridge)")
    p = sub.add_parser("reconcile", help="hub tables vs notes; derived-state conflicts"); p.add_argument("--vault"); p.add_argument("--apply", action="store_true"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_reconcile)
    p = sub.add_parser("todos", help="surface and reconcile tasks"); p.add_argument("--vault"); p.add_argument("--json", action="store_true"); p.add_argument("--all", action="store_true", help="include done tasks in --json")
    p.add_argument("--owner", help="only tasks with this owner — filters the summary and --json alike"); p.add_argument("--digest", nargs="?", const="", help=f"write the digest page (default {kitrecon.DIGEST}, or where the vault's layout has it)"); p.add_argument("--sync-done", action="store_true", help="tick open copies of tasks already ticked in another note")
    p.add_argument("--show-confidential", action="store_true",
                   help="list tasks in notes with sensitivity: confidential (left out by default, as on the bridge)"); p.set_defaults(fn=cmd_todos)
    p = sub.add_parser("minutes", help="file a recap as a meeting note"); p.add_argument("file", help="text file or - for stdin"); p.add_argument("--title", required=True); p.add_argument("--vault"); p.add_argument("--date", type=_iso_date, help="YYYY-MM-DD (default: today)"); p.add_argument("--project"); p.add_argument("--people", help="comma-separated names")
    p.add_argument("--kind", default="project"); p.add_argument("--llm", action="store_true", help="also ask the local model to structure the recap"); p.add_argument("--base-url"); p.add_argument("--model"); p.add_argument("--daily", action="store_true", help="link the note from today's daily note")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--force", action="store_true")
    p.add_argument("--keep-open", action="store_true",
                   help="link only people and projects that are not confidential, keep other names as written, and keep the "
                        "template's sensitivity (by default a meeting that links a confidential note is marked confidential)")
    p.set_defaults(fn=cmd_minutes)
    p = sub.add_parser("log", help="append an entry to log.md"); p.add_argument("message"); p.add_argument("--vault"); p.add_argument("--kind", default="Update", help="Update | Creation | Deprecation"); p.set_defaults(fn=cmd_log)
    p = sub.add_parser("mcp-config", help="print or write a client's MCP config that registers the vault bridge (okf-vault)")
    p.add_argument("--client", choices=["lmstudio", "claude-desktop", "cursor"], default="lmstudio"); p.add_argument("--vault")
    p.add_argument("--backend", choices=["fs", "cli"], default="fs", help="bridge backend: fs (direct files, headless) or cli (official Obsidian CLI, app running)")
    p.add_argument("--vault-name", help="Obsidian vault name for the cli backend"); p.add_argument("--with-qmd-mcp", action="store_true", help="also register qmd's own MCP server — it has NO policy layer and exposes confidential notes (off by default)")
    p.add_argument("--qmd-http", action="store_true", help="when registering qmd (--with-qmd-mcp), use its HTTP transport on :8181 instead of stdio")
    p.add_argument("--no-uv", action="store_true", help="launch the bridge with this Python instead of `uv run` (also KIT_NO_UV=1)")
    p.add_argument("--bridge-http", action="store_true", help="point the client at an already running `vault_bridge.py --http` instead of spawning it"); p.add_argument("--bridge-port", type=int, default=8765)
    p.add_argument("--bridge-token", default=os.environ.get("KIT_BRIDGE_TOKEN", ""),
                   help="bearer token the running HTTP bridge expects (sent as an Authorization header); defaults to "
                        "KIT_BRIDGE_TOKEN — prefer the variable, a token in argv lands in shell history and `ps`")
    p.add_argument("--bridge-flags", help="extra bridge flags for the spawned server, e.g. \"--read-only\" or \"--propose --allow-write FOLDER,FOLDER\"")
    p.add_argument("--write", action="store_true"); p.set_defaults(fn=cmd_mcp_config)
    llm = sub.add_parser("llm", help="talk to the local model endpoint"); lsub = llm.add_subparsers(dest="llm_cmd", required=True)
    p = lsub.add_parser("smoke", help="list models and run a one-line completion"); p.add_argument("--base-url"); p.add_argument("--model"); p.set_defaults(fn=cmd_llm_smoke)
    p = lsub.add_parser("ask", help="search the vault, then ask the model with citations"); p.add_argument("question"); p.add_argument("--vault"); p.add_argument("--base-url"); p.add_argument("--model")
    p.add_argument("--collection", help=f"qmd collection to search (default: the one `init` wrote into {kitlib.CONFIG_REL}, else 'vault')"); p.add_argument("-n", type=int, default=5)
    p.add_argument("--search-provider", choices=["auto", "qmd", "naive"], help="override the configured search backend")
    p.add_argument("--graph", action="store_true", help="add graph facts (context packs) for the top hits"); p.add_argument("--dry-run", action="store_true", help="print the assembled prompt, do not call the model"); p.set_defaults(fn=cmd_llm_ask)
    p = sub.add_parser("test", help="run the end-to-end tests"); p.add_argument("-p", "--pattern", default=None)
    p.add_argument("-j", "--jobs", type=int, choices=range(1, 65), metavar="N", default=1, help="run N test files at a time, each in a process of its own (default: 1)")
    p.set_defaults(fn=cmd_test)
    p = sub.add_parser("examples", help="the notes this vault ships to demonstrate itself")
    esub = p.add_subparsers(dest="action", required=True)
    _e = esub.add_parser("remove", help="delete every note marked `example: true` and repair what referred to it")
    _e.add_argument("--vault"); _e.add_argument("--dry-run", action="store_true", help="print what would change and stop")
    _e.set_defaults(fn=cmd_examples)

    p = sub.add_parser("proposals", help="list/show/apply/reject writes recorded by a bridge running with --propose")
    psub = p.add_subparsers(dest="action", required=True)
    for _name, _help, _needs_id in (("list", "pending proposals, oldest first", False),
                                    ("show", "the full record of one proposal", True),
                                    ("apply", "write one proposal into the vault", True),
                                    ("reject", "discard one proposal", True)):
        _p = psub.add_parser(_name, help=_help)
        if _needs_id:
            _p.add_argument("id")
        _p.add_argument("--vault")
        if _name == "reject":
            _p.add_argument("--reason")
        _p.set_defaults(fn=cmd_proposals)

    p = sub.add_parser("policy", help="what the vault declares and marks confidential")
    posub = p.add_subparsers(dest="policy_cmd", required=True)
    p = posub.add_parser("export", allow_abbrev=False,
                         help="print, as JSON, every confidential folder, path rule and file, the open folders, and what "
                              "holds for the rest (paths as the vault spells them)")
    p.add_argument("--vault"); p.add_argument("--out", metavar="FILE", help="write the JSON here instead of stdout")
    p.set_defaults(fn=cmd_policy_export)
    p = sub.add_parser("agent-settings", help="turn the policy export into a coding agent's own read restrictions")
    asub = p.add_subparsers(dest="agent", required=True)
    p = asub.add_parser("claude-code", allow_abbrev=False,
                        help="merge Read(...) deny rules, sandbox denyRead entries and the sandbox switches into "
                             "<vault>/.claude/settings.json, or with open_folders declared the allow-open settings "
                             "and guard (dry run by default)",
                        description="Restrict Claude Code's own tools in the vault's .claude/settings.json. The config "
                                    "picks the mode: without open_folders, a deny list of the confidential folders and "
                                    f"files; with open_folders in the confidentiality block of {kitlib.CONFIG_REL}, "
                                    "allow-open: the vault is denied to the sandbox, the open folders are allowed, "
                                    "what is confidential inside them is denied one by one, and a PreToolUse guard "
                                    "written inline into settings.json refuses the file tools anywhere else, so the "
                                    "agent's file tools read and write only inside the open folders; its shell reads "
                                    "only there, but the kit sets no sandbox write rule (docs/security.md §5).")
    p.add_argument("--vault")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write settings.json and the kit's manifest (default: preview a diff)")
    mode.add_argument("--check", action="store_true", help="exit 1 when settings.json or the manifest differs from what --apply would write (with the .git choice the last --apply recorded); writes nothing")
    p.add_argument("--allow-git", action="store_true",
                   help="do not deny .git (in allow-open mode: allow it to the shell, and let the guard pass the read tools, "
                        "not the edit tools, into it) — "
                        "confidential notes tracked in git then stay readable through the history")
    p.add_argument("--remove", action="store_true",
                   help="take out what the kit added (the entries its manifest owns, the sandbox switches as recorded) "
                        "and delete the manifest; a dry run unless --apply is given too")
    p.set_defaults(fn=cmd_agent_settings)
    p = sub.add_parser("config", help=f"the vault's kit config, {kitlib.CONFIG_REL}")
    csub = p.add_subparsers(dest="config_cmd", required=True)
    p = csub.add_parser("migrate", allow_abbrev=False,
                        help=f"move the config from {kitlib.LEGACY_CONFIG_REL} to {kitlib.CONFIG_REL} and update the "
                             ".gitignore `init` wrote (dry run by default)",
                        description=f"Move the vault's kit config from {kitlib.LEGACY_CONFIG_REL}, its old place, "
                                    f"to {kitlib.CONFIG_REL} at the vault root, keeping its bytes, and turn the "
                                    f"`{kitupgrade.OLD_KIT_RULE}` and `{kitupgrade.OLD_KEEP_RULE}` rules `init` wrote into .gitignore into "
                                    f"one `{kitupgrade.NEW_KIT_RULE}`. A dry run unless --apply is given. When both files exist, "
                                    f"{kitlib.CONFIG_REL} is in force and this refuses unless --force, which sets the "
                                    f"old file aside as {kitupgrade.SET_ASIDE}; an old file with the same bytes as the new one "
                                    "(what a run stopped halfway leaves) is removed without it. A second run says "
                                    f"there is nothing to do. It also writes {kitlib.LOCK_REL}, the vault's schema "
                                    "number, when there is none. Upgrade the kit on every machine and restart any running "
                                    "bridge first: a kit up to 0.3 applies no floors once the old file is gone.")
    p.add_argument("--vault")
    p.add_argument("--apply", action="store_true", help="make the changes (default: show them)")
    p.add_argument("--force", action="store_true",
                   help=f"with both files present, set {kitlib.LEGACY_CONFIG_REL} aside as {kitupgrade.SET_ASIDE} (never deleted)")
    p.set_defaults(fn=cmd_config_migrate)

    p = sub.add_parser("upgrade", allow_abbrev=False, help="bring a vault to the formats this kit works on (dry run by default)",
                       description="Bring a vault made with an older kit to the formats this one works on. Shows what it would do "
                                   "unless --apply is given. The changes are made as one step: an error puts everything back, "
                                   "and after an interruption the next --apply does. A second run finds nothing to do.")
    p.add_argument("--vault")
    p.add_argument("--apply", action="store_true", help="make the changes (default: show them)")
    p.add_argument("--rollback", action="store_true", help="undo the last upgrade instead, on the machine that ran it; a dry run unless --apply is given too")
    p.add_argument("--force", action="store_true", help="upgrade although `validate` would report new errors; with --rollback, put a file back although it was "
                        "edited since (the edited version is kept in .kit/upgrade/)")
    p.add_argument("--show-confidential", action="store_true", help="with --rollback, name confidential files as well, instead of their number only")
    p.set_defaults(fn=cmd_upgrade)
    p = sub.add_parser("layout", allow_abbrev=False, help="rename the vault's folders to the plain or the numbered names (dry run by default)",
                       description="Rename the folders the kit knows between their numbered and plain names (a number and a dash in front, or not), and "
                                   "rewrite the links, searches, views, Obsidian settings and the kit config that point at them. "
                                   "Lists every other place that names an old folder. A folder with a name of your own stays.")
    p.add_argument("--to", choices=kitlayout.TARGETS, required=True); p.add_argument("--vault")
    p.add_argument("--apply", action="store_true", help="make the changes (default: show them)")
    p.add_argument("--all", action="store_true", help="list every line that is not rewritten, not only the first ones of each file")
    p.add_argument("--show-confidential", action="store_true", help="show the lines of confidential files as well, instead of their number only")
    p.set_defaults(fn=cmd_layout)

    args = ap.parse_args(argv)
    if args.cmd == "validate" and args.apply and not args.fix_aliases:
        vp.error("--apply only goes with --fix-aliases; validate itself writes nothing")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
