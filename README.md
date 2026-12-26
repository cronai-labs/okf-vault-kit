# OKF Vault Kit

A notes vault for Obsidian that a small language model can search and edit **on your own machine**, without a cloud account. Your notes stay plain Markdown files.

- **You decide what the model sees.** Mark a note or a whole folder confidential, and the kit keeps it out of the model's searches, answers and generated lists. By default the model cannot write to your people notes or templates, and every write is logged.
- **It answers with sources.** Search runs on your machine with [qmd](https://github.com/tobi/qmd), and answers name the notes they come from.
- **It stays readable without us.** The vault follows Google's Open Knowledge Format (OKF), so other tools can read it too.

For managers, project and product managers, and engineers. Works on macOS, Windows and Linux.

> **This is an alpha.** Read [ALPHA.md](ALPHA.md) for what we are asking of you and what is not
> finished yet, and [FEEDBACK.md](FEEDBACK.md) for where to send what you find. The version is in
> [`VERSION`](VERSION) and printed by `kit.py --version`.

```bash
git clone https://github.com/cronai-labs/okf-vault-kit && cd okf-vault-kit
uv run kit.py doctor                                   # what is installed, what is missing
uv run kit.py init --target ~/Notes/vault --actor human:you
export KIT_VAULT=~/Notes/vault                         # so the commands below mean YOUR vault

bun install -g @tobilu/qmd && qmd collection add ~/Notes/vault --name vault && qmd embed
lms get openbmb/MiniCPM5-2B-GGUF && lms server start   # or Unsloth Desktop / Ollama
uv run kit.py mcp-config --client lmstudio --write     # the chat window gets the tools
uv run kit.py llm ask "what is blocking the pilot" --graph   # search + graph facts → model, with citations
uv run kit.py graph build && uv run kit.py reconcile   # the vault as a graph; hubs vs notes
uv run --with 'mcp>=2,<3' kit.py test                  # prove it
```

`uv run` provisions each script's declared dependencies on the fly; plain `python kit.py …` works too once PyYAML is installed.

Or take a pinned release instead of the tip of `main`. Every release ships the archive and its
checksum; verify it before you unpack:

```bash
v=0.4.0
base=https://github.com/cronai-labs/okf-vault-kit/releases/download/v$v
curl -fsSLO $base/okf-vault-kit-$v.zip && curl -fsSLO $base/okf-vault-kit-$v.zip.sha256
shasum -a 256 -c okf-vault-kit-$v.zip.sha256    # sha256sum -c on Linux
unzip -q okf-vault-kit-$v.zip && cd okf-vault-kit-$v
```

The archive carries the vault, the CLI and the full suite, but not `.github/` — a dozen tests
assert things about CI and the git checkout and skip cleanly when run from it.

## What is in the box

| Path | What |
|---|---|
| `vault/` | The template vault (and sample): OKF-conformant frontmatter, 14 templates, 3 Bases with 16 views, example notes, conventions, AI workflows, an ontology, `context.jsonld`. Its folders have numbers in front here; `kit.py init` writes it with the names a vault uses, plain ones by default |
| `kitproviders.py` | Swappable slots — `search` (qmd · naive), `llm` (any OpenAI-compatible endpoint), `embed`, `graph`; chosen per vault in `.okf-vault-kit.yaml` |
| `kit.py` · `kitlib.py` | Cross-platform CLI: `doctor`, `init`, `validate` (OKF + links + ontology), `index`, `log`, `mcp-config`, `llm smoke\|ask [--graph]`, `graph build\|export\|query\|neighbors\|path\|pack`, `reconcile`, `todos`, `minutes`, `proposals`, `policy export`, `agent-settings claude-code`, `upgrade`, `test` |
| `kitupgrade.py` | Brings a vault made with an older kit to the current formats, as one step that can be undone (`upgrade`) |
| `kitagent.py` | What is confidential, as JSON (`policy export`), and Claude Code's own read deny rules and sandbox settings built from it (`agent-settings claude-code`), or with `open_folders` the allow-open settings and their PreToolUse guard |
| `kitgraph.py` · `kitrecon.py` | The vault as a graph (ontology, derived facts, exports, SQLite) · reconciliation (hubs, todos, minutes) |
| `mcp/vault_bridge.py` · `mcp/bridge_policy.py` | MCP server exposing the vault to a local model — read/write tools plus `graph_context`, `graph_neighbors`, `graph_path`, `graph_query`, `vault_todos`, `file_meeting_minutes`; policy layer: read-only, allow/deny lists, confidential hiding, limits, propose mode, audit, bearer token |
| `scripts/` | `install-macos.sh`, `install-windows.ps1`, `install-wsl.sh` |
| `config/` | qmd `index.yml` starter, LM Studio `mcp.json` example and system prompt |
| `tests/` | `unittest`/pytest suite: structure, OKF, links, CLI, bridge, docs; qmd and LLM e2e tests that skip cleanly when the tool or endpoint is absent |
| `.github/workflows/code.yml` · `policy.yml` | the two checks a pull request needs: the code on ubuntu / macos / windows, and the pull request itself |

## Documentation

| Read | When |
|---|---|
| [docs/quickstart.md](docs/quickstart.md) | first 15 minutes |
| [docs/vault-guide.md](docs/vault-guide.md) | how the vault is organised, properties, lanes, rhythm |
| [docs/tools.md](docs/tools.md) | qmd, official Obsidian CLI, yakitrak obsidian-cli, kit.py, the bridge |
| [docs/local-llm.md](docs/local-llm.md) | LM Studio / Unsloth Desktop / Ollama: endpoint + chat with tools |
| [docs/models.md](docs/models.md) | the 2026 2B class, a 30B option, models tested with the kit, quantisation, qmd's models, German notes |
| [docs/plugins.md](docs/plugins.md) | plugin recommendations and the approval process |
| [docs/okf.md](docs/okf.md) | how the vault maps to OKF v0.2 |
| [docs/examples.md](docs/examples.md) | eleven walkthroughs on the sample notes |
| [docs/testing.md](docs/testing.md) | what is tested, switches, CI |
| [docs/knowledge-graph.md](docs/knowledge-graph.md) | the vault as a graph: ontology, exports (JSON / N-Triples / JSON-LD / SQLite), derived facts, queries |
| [docs/reconciliation.md](docs/reconciliation.md) | hubs vs notes, todo surfacing and sync, filing meeting minutes, graph-assisted chat, conflict policy |
| [docs/security.md](docs/security.md) | threat model, the bridge policy layer (read-only, allow/deny, confidential hiding, propose mode, audit, bearer token), coding agents' own file tools and how to restrict them, and why OS-level isolation instead of containers |
| [docs/faq.md](docs/faq.md) | the questions that come up |
| [docs/platforms/wsl2.md](docs/platforms/wsl2.md) · [macos.md](docs/platforms/macos.md) · [windows.md](docs/platforms/windows.md) · [linux.md](docs/platforms/linux.md) | per-OS install; WSL2 is the recommended lane on Windows |
| [docs/platforms/proxy.md](docs/platforms/proxy.md) | managed machines: corporate proxy, company CA, blocked registries |
| [docs/it-review.md](docs/it-review.md) | the page to forward to your security team |

## Requirements

Two runtimes, both single binaries from Homebrew/winget: **uv** (Python 3.11+, PyYAML and the MCP SDK are provisioned automatically from the scripts' inline metadata) and **Bun** (for qmd). Obsidian 1.12+ for Bases and the official CLI. An 8 GB machine runs the whole stack. `requirements.txt` exists for people who prefer pip.

## Status

Everything offline is executed by the test suite. qmd and LLM end-to-end tests run wherever those tools exist; they are gated, not mocked. Bases views were validated structurally and need one visual check in Obsidian after edits.

Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). MIT — see [LICENSE](LICENSE); what else you end up installing, and under which licence, is in [THIRD-PARTY.md](THIRD-PARTY.md) (Obsidian itself is free for commercial use since its 2025-02-20 licence change). Changes in [CHANGELOG.md](CHANGELOG.md).
