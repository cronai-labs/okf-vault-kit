"""Shared test helpers: paths, temp vault copies, environment gates."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VAULT = ROOT / "vault"
DOCS = ROOT / "docs"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp"))

import kitlib  # noqa: E402
import kitproviders  # noqa: E402

# The offline suite must not answer from the machine's own qmd index. Since the bridge searches
# through the provider slot, a tester who followed the quickstart has a collection named `vault`,
# and every search test would rank their notes, not the sample's. qmd is exercised on purpose by
# test_e2e_qmd.py, which passes the provider explicitly. setdefault: an explicit choice wins.
os.environ.setdefault("KIT_SEARCH_PROVIDER", "naive")

# kitlib is re-exported: every test module imports it from here rather than repeating the sys.path
# bootstrap above. Listing the surface explicitly is what says so.
__all__ = ["DOCS", "ROOT", "VAULT", "env_flag", "has_tool", "kitlib", "kitproviders", "llm_base_url",
           "llm_reachable", "temp_vault"]


def temp_vault(names: dict[str, str] | None = None) -> Path:
    """Copy the template vault into a fresh temp dir (caller removes it), with other folder names if given:
    `kitlib.ROLES` for the numbers that vaults of a kit up to 0.4 have."""
    import kitupgrade
    tmp = Path(tempfile.mkdtemp(prefix="okf-vault-"))
    dst = tmp / "vault"
    if names is None:
        shutil.copytree(VAULT, dst)
        return dst
    for p in sorted(VAULT.rglob("*")):
        rel = p.relative_to(VAULT).as_posix()
        if p.is_file() and not rel.startswith(".kit/"):
            place, data = kitupgrade.shipped(rel, names)
            (dst / place).parent.mkdir(parents=True, exist_ok=True)
            (dst / place).write_bytes(data)
    kitlib.write_index(dst)
    return dst


def has_tool(name: str) -> bool:
    return shutil.which(name) is not None


def llm_base_url() -> str:
    return os.environ.get("KIT_LLM_BASE_URL", "http://localhost:1234/v1")


def llm_reachable(timeout: float = 2.0) -> list[str]:
    """Return model ids if an OpenAI-compatible endpoint answers, else [].

    Through the kit's own opener: on a machine with HTTP_PROXY set, a bare urlopen sends the
    loopback probe to the proxy and the whole LLM suite skips itself while LM Studio is running.
    """
    try:
        with kitproviders.urlopen(f"{llm_base_url()}/models", timeout=timeout) as r:
            return [m.get("id", "") for m in json.load(r).get("data", [])]
    except Exception:  # noqa: BLE001
        return []


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")
