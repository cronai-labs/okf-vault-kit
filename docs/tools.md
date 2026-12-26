# Tools — what each one is, how to install it, how the kit uses it

| Task | Tool | Needs Obsidian running? |
|---|---|---|
| Search notes by keyword or meaning, from a terminal or an agent | **qmd** | no |
| Read/create/append notes, apply templates, set properties, from a script or an agent | **Obsidian CLI** (official) | yes |
| Same, headless (CI, WSL, servers) | **yakitrak/obsidian-cli** or the kit's **MCP bridge** (`fs` backend) | no |
| Validate, index, log, wire up MCP, talk to the model | **`kit.py`** | no |
| Fast grep / find / JSON in shell pipelines | ripgrep, fd, jq (optional) | no |

## Swapping a tool out

Nothing here is load-bearing by name. The pieces that touch the outside world sit in slots, and
`kit.py doctor` prints which provider is active in each:

| Slot | Providers | What it does |
|---|---|---|
| `search` | `qmd` · `naive` | find notes for a question |
| `llm` | `openai-compat` | answer from any `/v1/chat/completions` endpoint |
| `embed` | `qmd` | vectors for semantic search |
| `graph` | `builtin` | the vault as nodes and edges |

Selection order, first hit wins: the command-line flag (`--search-provider`), then
`KIT_SEARCH_PROVIDER` in the environment, then the vault's kit config, `.okf-vault-kit.yaml` at the
vault root, then `auto`.

```yaml
# <vault>/.okf-vault-kit.yaml
providers:
  search: naive        # or qmd, or auto
```

The same file declares which folders and files are confidential as a whole, whatever their notes say (`confidentiality:`, with `confidential_folders` and `confidential_paths`), or turns the default around with `open_folders`: everything outside the folders it lists is then confidential, and inside them the folders, path rules and labels still hide what they hide. That block is read strictly, and a broken one hides every note from every reader until it is fixed: [security.md](security.md#scoped-hiding-confidential-folders-and-path-rules), and for open folders [security.md](security.md#open-folders-everything-else-is-confidential).

```yaml
# <vault>/.okf-vault-kit.yaml
confidentiality:
  confidential_folders: ["people"]
  confidential_paths: ["resources/exports/*.csv"]
  open_folders: ["areas", "knowledge"]      # optional: everything else is confidential
```

`auto` takes the first provider that reports itself usable. That is what makes a locked-down
machine survivable: if the package registry is blocked and qmd never installs, the search slot
falls back to `naive` — term frequency over the files, no index, no dependencies — and everything
else carries on. Slower and less clever, but the vault, the model and the tool calls all still work.
The same fallback catches a qmd that is installed but has not indexed anything yet.

**The config used to live at `.kit/config.yml`.** Up to 0.3 the kit kept this file in `.kit/`, which
otherwise holds machine state (the graph, the bridge's audit log, proposals, the agent-settings
manifest). It is named after the tool now, so neither the OKF format nor another tool claims the
name, hidden so Obsidian does not list it, and at the root so `.kit/` can be ignored and denied whole.
There is no fallback to the old place. After upgrading, a vault whose config is still at
`.kit/config.yml` is refused until `kit.py config migrate --apply` runs: every command and every
bridge tool refuses it, names that fix and writes nothing ([below](#the-vaults-schema-version-and-one-health-check)),
`validate` reports it as an error and exits 1, and `doctor` shows it in its `kit config` row. The provider settings in the old file (`providers:`, `collection:`) are not read either. With both files present the new file is in
force, and `doctor` and `validate` say the old one is ignored. A broken `.okf-vault-kit.yaml` hides
every note instead, and `llm ask` and the bridge's search refuse: run `validate`, which says what is
wrong with it, when a vault looks empty. The kit never passes over it to the old file.
`kit.py config migrate --vault ~/Notes/vault` previews the move, and `--apply` makes it: the file
keeps its bytes, the `.kit/*` and `!.kit/config.yml` rules `init` wrote into the vault's `.gitignore`
become one `.kit/`, and the rest of that file is left as it is. With both files present it refuses
unless `--force`, which sets the old file aside as `.kit/config.yml.migrated` and never deletes it;
an old file with the same bytes as the new one, which a run stopped between its two steps leaves, is
removed without `--force`. A second run says there is nothing to do. `--apply` refuses the kit's own
sample vault unless `--vault` names it. A kit up to 0.3 reads only `.kit/config.yml` and applies no
floors once it is gone: upgrade the kit on every machine that uses the vault, and restart any
running bridge, before you push the move. Then re-run `kit.py agent-settings claude-code --apply`:
it refuses until the move, and settings from an older kit do not protect the new file.
[vault-guide.md](vault-guide.md#sync-and-safety) has the git side.

The `llm` slot has one provider because it does not need more: LM Studio, llama.cpp's
`llama-server`, Ollama and vLLM all speak the same API. Point `KIT_LLM_BASE_URL` at whichever you
run. Adding a provider means adding a class to `kitproviders.py` and registering it; it does not
mean touching `kit.py`.

## Folder roles: your own folder names

The kit works by what a folder is for. It knows each role under two names, `05-people` and `people`, and
takes the one that is there, or the numbered one if both are. `init` gives a new vault the plain names and
writes them into this block. If you call a folder something else, say so:

```yaml
# <vault>/.okf-vault-kit.yaml
layout:
  people: contacts
  archive: old/archive
```

| Key | Used for |
|---|---|
| `people`, `system`, `templates`, `archive` | the folders the bridge does not write to by default ([security.md](security.md)) |
| `system` | the vault's `ontology.yml` |
| `templates` | note templates, left out of `todos` and the simple search; undeclared, it is the folder in `.obsidian/templates.json` |
| `archive` | left out of `todos` |
| `meetings` | where `minutes` and `file_meeting_minutes` file a note |
| `project_hub`, `decision_hub`, `priorities`, `todo_digest` | single notes; by default `projects.md`, `decision-log.md`, `priorities.md` and `todo-digest.md` in the `projects`, `decisions` and `home` folders |
| `home`, `projects`, `decisions` | where those four are |
| `inbox` | what lies in it needs no front matter and is in no index, graph or hub until it is filed; its `README.md` is a note like any other ([vault-guide.md](vault-guide.md#the-inbox)) |
| `journal`, `areas`, `knowledge`, `resources` | accepted, not used by any command yet; day notes follow `.obsidian/daily-notes.json` |

The block only tells the kit where things are; it renames nothing. A vault without it behaves as before. An
unknown role, a pattern, a path out of the vault, a `.` or `_` folder, or one folder for two roles
makes the config broken, and every note is hidden until it is fixed: the block decides what is protected,
so the kit does not guess. `validate` warns about a folder that is not there and about an Obsidian
setting that names another one.

After adding the block, run `kit.py config migrate --apply`. It raises the vault's schema number to 3, so
that a kit up to 0.4, which would ignore the block and leave `contacts/` writable, refuses the vault.

## The vault's schema version, and one health check

A vault records which version of the kit's formats it uses in `.okf-vault-kit.lock` at its root:

```json
{
  "schema": 2,
  "kit": "0.4.0"
}
```

`schema` is one number for everything the kit reads or writes in a vault: the config, the layout,
frontmatter rules, managed files, and what `.kit/` holds that is not rebuilt on demand. It rises in the
release that changes any of them. A vault carries the number its content needs, not the newest one: 2,
or 3 once its config has a [`layout:` block](#folder-roles-your-own-folder-names). `kit` is the version that wrote the file, for you to read; only the
number decides. The kit writes the file (`init`, and `config migrate --apply`, which also gives an
older vault one; `init --force` over an older vault records the schema that vault had); do not edit it, and keep it in git, so every clone has it.

| The vault's schema | What the kit does |
|---|---|
| the kit's own | works |
| newer than the kit | every command and every bridge tool refuses, `--show-confidential` or not, and says to upgrade the kit |
| older, and unsafe to read (1: the config still at `.kit/config.yml`) | refuses the same way and names the migration |
| lower than its content needs (a `layout:` block at 2) | works; `doctor` and `validate` say to run `config migrate --apply` |
| the file is there but broken (a merge conflict, say) | refuses: restore it from git. Only if no newer kit ever wrote the vault, delete it and run `config migrate --apply` |
| marked as being upgraded | refuses: an [upgrade](#upgrading-a-vault) is running or was interrupted |
| no file | works out the schema from the vault and says so in `doctor`; reading never creates the file |

`validate`, `doctor`, `upgrade` and `config migrate` run on a vault the others refuse, to say why or to repair it;
`config migrate` still refuses one that is newer or whose lock file is broken.

Two limits. A kit up to 0.3 does not know the file and is not stopped by it, so upgrade the kit on
every machine. And if the file is deleted from a vault newer than the kit, the kit cannot tell.

`kit.py doctor --check --vault ~/Notes/vault` answers one question, is this vault healthy, and exits 1
when it is not. It fails on:

- a schema that does not fit this kit, a pending migration, or an upgrade that did not finish;
- a kit config that is broken, still at its old place, or has an old copy beside it (which is also what
  a `config migrate` stopped halfway leaves);
- whatever `validate` fails on without `--strict`;
- agent settings that drifted ([security.md](security.md#5-coding-agents-and-other-direct-readers));
- a bridge for this vault, registered with LM Studio, Claude Desktop, Cursor, Claude Code
  (`~/.claude.json`) or in the vault's own `.mcp.json`, from a kit that does not know the vault's schema or cannot be found. A bridge reached by
  URL is named as not checked.

What `--strict` adds, broken links included, is not part of it, and neither is whether git ignores the
lock file, which plain `doctor` warns about. It prints counts and no path from inside the vault, needs no model endpoint, and refuses to run (exit 2)
when no vault is named, so a hook never gets a verdict on the kit's sample. As a git hook, in
`.git/hooks/pre-commit`: `uv run /path/to/okf-vault-kit/kit.py doctor --check --vault .` Plain `doctor`
shows the same in rows and keeps its exit code.

## Plain folder names

`kit.py layout --to plain` renames the kit's folders from `05-people` to `people` and so on;
`--to numbered` goes the other way. It is a dry run until you add `--apply`. Close Obsidian, stop any
bridge and commit your own changes first.

- **Renamed:** each folder that has the kit's other name. A folder with a name of your own stays. If the
  new name is taken, nothing is written.
- **Rewritten:** links and embeds, searches and views (`query`, `dataview`, `tasks` and `base` blocks,
  `.base` files), files and wikilinks on canvases, Obsidian's daily-notes, templates, bookmarks and app
  settings, and the kit config with its confidentiality rules and a `layout:` block.
- **Added:** a rule in the vault's own `.gitignore` or `.gitattributes` that names an old folder gets the
  same rule for the new name beside it. Both stay, also after going back: git and the tools that commit by
  themselves then treat the folder the same under either name, at every moment. A run that fails or is
  repaired leaves them as well.
- **Going back to numbers:** `people` is also an ordinary word, so a plain name is replaced only where a
  path is meant, as in `path:`, `FROM` or `inFolder()`. A column or collection called `projects` stays.
- **Listed, not rewritten:** other lines that name an old folder, such as prose, code, scripts and plugin
  settings. `--all` shows all of them. Lines of confidential files are only counted, unless you add
  `--show-confidential`. Folders that start with `_` belong to a tool and are left out, and so are files
  that are not text, and files over 2 MB that are not notes, views or canvases.
- **What is hidden stays hidden.** Nothing is written if a confidentiality rule holds for the old name and
  cannot be made to hold for the new one, or if git would treat the two names differently: leave one out
  and not the other, or encrypt only one. That goes for a rule no file matches yet, for the rules of a
  checkout the vault is in, and for a pattern with a backslash or a set in brackets that may name one of the
  folders, which the kit does not work out. Not looked at: an ignore file that git's own settings name
  (`core.excludesFile`), and the ignore lists of other tools, which are listed at most.
- **Finish first:** a bridge's pending proposals that write into one of the folders (`kit.py proposals list`)
  stop the rename, and so does a git submodule or worktree in one.
- **Links in the file system** into a renamed folder would lead nowhere, so they stop it as well.

Afterwards, run `kit.py agent-settings claude-code --apply` if you use it: its rules name the folders, and
until then they protect the old names only. A scheduled VaultOre workflow in a renamed folder has to be
approved again. The kit's own templates, system notes and views that you did not change get the new names in
their text as well, and `kit.py upgrade` keeps them up to date under either kind of names.

**On another computer**, `git pull` renames what git knows. Files it leaves out stay behind there in the old
folder. Git still leaves them out, but the kit's confidentiality rules name the new folder only: move them
over by hand.

The vault then has schema 3, so a kit up to 0.4 refuses it. `kit.py upgrade --rollback` undoes it on the same
machine, the schema included; only the added git rules stay. It keeps notes you wrote and lines you changed
meanwhile, and it makes the same checks as the rename, so it stops as well where something would no longer be
hidden. Names of confidential files are only counted, unless you add `--show-confidential`. Run
`agent-settings` again after that too, and `kit.py validate`, which names links in new notes that need the
old folder names.

## Upgrading a vault

`kit.py upgrade --vault ~/Notes/vault` shows what a vault made with an older kit needs, and changes
nothing. `--apply` does it, as one step:

- **All or nothing.** If something goes wrong on the way, the vault is put back as it was at once.
- **Safe to interrupt.** After a crash or a power cut every other command, the bridge included, refuses
  the vault and says so. Run `upgrade --apply` again: it puts the vault back and starts over.
  `upgrade --rollback --apply` puts it back and stops there.
- **Can be undone.** `upgrade --rollback` shows what undoing the last upgrade would change, and with
  `--apply` puts every file back byte for byte. It refuses when one of those files was edited since;
  `--force` goes ahead and keeps your edited version.
- **Can be repeated.** A second run finds nothing to do.

It does three things:

- **The kit's formats:** the config moves from `.kit/config.yml` to the vault root, and the schema number
  is written or raised. `config migrate` is that step on its own, and can also set aside an old config
  that a new one overrides.
- **`.gitignore`:** a vault without one gets the one `init` writes. An existing one gets the line `.kit/`
  if it is missing, and nothing else.
- **The kit's own files:** the templates, the notes in the system folder, `ontology.yml`, the Bases
  views, `context.jsonld` and the vault's `README.md`. Your notes, the examples and Obsidian's settings are
  never touched. `inbox/README.md` is written if the vault never had it, and is yours from then on.

| One of the kit's own files | What happens |
|---|---|
| you did not change it | it is updated |
| you changed it, the kit did not | nothing |
| you both changed it | yours stays, and the kit's version is written beside it as `<file>.kit-new`: take over what you want and delete it. You get each version once |
| you deleted it | it stays deleted |
| it is new in the kit | it is added |

The lock file records what the kit last wrote, which is how it knows. For a vault made with a kit up to
0.4 it compares with the released versions. Your handle (`human:you`) and line endings do not count as
changes. The kit's versions are written with the names your folders have, also
[names of your own](#folder-roles-your-own-folder-names). Only a file that names a folder whose name has a
space in it, or that lies in another folder, is left as it is, and `upgrade` says so.

**Checked before it is written.** The result is put together in a private temporary folder and
validated there. If `validate` would report an error it does not report now, nothing is written (`--force`
goes ahead). New warnings are only shown.

What a vault was before is kept in `.kit/upgrade/`, which git ignores, so only the machine that ran an
upgrade can undo it; elsewhere, use git. It is a copy of the files that were changed: treat it like the
vault. Stop a running bridge first, commit the result yourself (the command prints how), and do what the
output lists as left to do, since an upgrade changes nothing outside the vault.

## qmd — Query Markup Documents

Tobi Lütke's on-device search engine for Markdown (MIT). BM25 full-text search (SQLite FTS5) + vector search + LLM re-ranking, all local via node-llama-cpp and GGUF models. It ships an MCP server, which is what makes a small local model useful on a large vault.

**Install** — the kit standardises on **Bun** as the runtime: one Homebrew/winget package, one global install, no Node version management, and none of npm's global-bin wrapper problems (there is an open qmd issue about exactly that on Linuxbrew). qmd's own README lists the bun path first.

```bash
brew install oven-sh/bun/bun sqlite   # Windows: winget install Oven-sh.Bun; Linux: curl -fsSL https://bun.sh/install | bash
bun install -g @tobilu/qmd            # global bin in ~/.bun/bin — add it to PATH once
qmd doctor                            # runtime, sqlite-vec, GPU probe
```

`npm install -g @tobilu/qmd` (Node ≥ 22) remains a valid alternative. Windows works natively either way (see [platforms/windows.md](platforms/windows.md) for the CUDA note). There is no Homebrew formula for qmd itself; a Rust port, `rqmd`, exists for people who prefer a compiled binary — check its README for current feature parity before relying on it.

### The commands you will actually use

```bash
qmd collection add ~/Notes/vault --name vault --mask "**/*.md"
qmd context add qmd://vault "My working notes …"     # context is returned with hits — do not skip it
qmd update                                           # re-scan after edits (fast)
qmd embed                                            # vectors for new/changed chunks; -f after a model change
qmd search "latency"                                 # BM25, instant, no models
qmd vsearch "how do we combine keyword and semantic results"   # vector
qmd query "why did we pick qmd"                      # hybrid + expansion + re-rank; --no-rerank is faster on CPU
qmd get "knowledge/hybrid-search.md"              # read; supports :line:count and #docid
qmd search "pilot" --format json -n 10               # for scripts and agents; also csv|md|xml|files
qmd status · qmd cleanup · qmd bench <fixture.json>  # health · cache · retrieval quality
```

**Configuration** lives in `~/.config/qmd/index.yml` (a commented starter is in [`config/qmd/index.example.yml`](../config/qmd/index.example.yml)). Notable keys: `ignore:` globs per collection (keep `archive/**` and `.obsidian/**` out), `models:` overrides, per-collection `update:` hooks (e.g. `git pull`). `qmd init` creates a **project-local** index in `.qmd/`, which qmd finds by walking up from the working directory. The e2e tests take a different route — they redirect `XDG_CONFIG_HOME`/`XDG_CACHE_HOME` into a temp directory, so your real index is never touched ([testing.md](testing.md)). Checked-in `.qmd` configs are trust-gated; `QMD_TRUST_LOCAL_CONFIG=1` allows them in CI.

**Metadata filters**: notes may carry a `qmd: { metadata: {...} }` frontmatter block and every search surface accepts a JSON filter (`--filter '{"key":"status","operator":"eq","value":"stable"}'`). The vault's OKF frontmatter is *not* automatically the qmd metadata namespace; add the block to notes where you want typed filtering.

**MCP**: `qmd mcp` (stdio) or `qmd mcp --http [--daemon]` on `localhost:8181` (`POST /mcp`, `POST /query`, `GET /health`). Tools: `query`, `get`, `multi_get`, `status`. HTTP keeps the models loaded between calls, which matters on CPU-only machines.

## The official Obsidian CLI

Shipped with Obsidian 1.12 (February 2026), in the standard desktop release since 1.12.4, native binary since 1.12.7. It is a **remote control for the running app** — index-aware, template-aware, and able to do anything the UI can — not a headless tool. If Obsidian is not running, the first command launches it.

**Enable**: Settings → General → *Command line interface* → **Register CLI**. macOS symlinks `/usr/local/bin/obsidian`; Windows adds `Obsidian.com` next to `Obsidian.exe` (put that folder on `PATH`); Linux copies to `~/.local/bin/obsidian`. Test with `obsidian version`.

**Grammar**: `obsidian <command> key=value flag`. Flags are bare words; the only dashed flag is `--copy`. With several vaults, `vault="Name"` first.

```bash
obsidian files                                          # list notes
obsidian read file="projects/search-relaunch"
obsidian create name="meetings/2026-09-14-sync" template="meeting" silent
obsidian append file="projects/search-relaunch" content="- 2026-09-14 — benchmark scheduled"
obsidian daily:append content="- [ ] call legal — me, due 2026-09-15"
obsidian property:set name="health" value="green" file="projects/search-relaunch"
obsidian search query="latency" limit=10
obsidian backlinks file="knowledge/hybrid-search"
obsidian tasks daily todo
```

Limits: desktop only, app must be running, sequential execution (slow for thousands of files), syntax still evolving. The kit's MCP bridge wraps exactly these commands (`--backend cli`) so a local model can use them with confirmation prompts.

## yakitrak/obsidian-cli (Go)

A third-party, file-based CLI that predates the official one. Works without the app, which makes it the right tool for scripts on servers or in WSL.

```bash
brew tap yakitrak/yakitrak && brew install yakitrak/yakitrak/obsidian-cli      # macOS / Linux
scoop bucket add scoop-yakitrak https://github.com/yakitrak/scoop-yakitrak.git && scoop install obsidian-cli   # Windows
obsidian-cli set-default "vault"
obsidian-cli create "meetings/2026-09-14-sync" --content "# Sync"
obsidian-cli search "latency"
obsidian-cli move "old-name" "new-name"      # rewrites links
```

It also edits frontmatter (`obsidian-cli frontmatter ...`); check `obsidian-cli --help` for the current verbs — releases are frequent.

## kit.py and the MCP bridge

Both scripts carry inline dependency metadata (PEP 723), so **uv** runs them without any setup — `uv run kit.py …` — and that is what the installers and docs use. Plain `python kit.py …` works too once PyYAML (and `mcp>=2,<3` for the bridge) is installed.

```bash
uv run kit.py doctor [--check] | init | validate | index | log | mcp-config | test
uv run kit.py validate --fix-aliases [--apply]                         # rename property aliases to their canonical names
uv run kit.py llm smoke | llm ask [--graph]
uv run kit.py graph build | export | query | neighbors | path | pack [--show-confidential]
uv run kit.py reconcile | proposals list|show|apply|reject
uv run kit.py todos [--show-confidential]
uv run kit.py minutes recap.txt --title "Sync" [--keep-open]
uv run kit.py examples remove [--dry-run]                                # delete the sample notes and repair what referred to them
uv run kit.py policy export [--out FILE]                                 # what is confidential and what is open, as JSON
uv run kit.py agent-settings claude-code [--apply | --check | --remove] [--allow-git]   # deny it to Claude Code's own tools
uv run kit.py upgrade [--apply] [--rollback] [--force] [--show-confidential]  # bring a vault made with an older kit to this one's formats
uv run kit.py layout --to plain|numbered [--apply] [--all] [--show-confidential]  # rename the kit's folders, and what points at them
uv run kit.py config migrate [--apply] [--force]                         # move .kit/config.yml to .okf-vault-kit.yaml
uv run mcp/vault_bridge.py --backend fs --vault ~/Notes/vault          # MCP server, headless
uv run mcp/vault_bridge.py --backend cli --vault-name "vault"          # MCP server via official CLI
```

Every vault command acts on `--vault`, else on `KIT_VAULT`, else on the kit's own sample vault (`vault/` in the checkout). The sample is a fallback for reading only: a command that reads it says so in one line on stderr, and a command that writes (`index`, `log`, `minutes`, `examples remove`, `graph build`, `graph query --rebuild`, `reconcile --apply`, `todos --digest` or `--sync-done`, `proposals apply` or `reject`, `validate --fix-aliases --apply`, `agent-settings --apply`, `config migrate --apply`, `upgrade --apply`) refuses it with exit code 2 and changes nothing. `init` copies that sample into every new vault, so changing it is a deliberate act: name it, `--vault vault` (`agent-settings --apply` and `mcp-config --write` refuse the sample even then). Dry runs (`minutes --dry-run`, `examples remove --dry-run`) count as reads. A read leaves nothing behind in the sample either: `graph query` answers from memory there instead of refreshing `.kit/graph.sqlite`, and `proposals list` or `show` creates no `.kit/proposals/`.

`validate` warns once per note that uses a property alias from `system/ontology.yml` and names the rename, for example ``rename `attendees` to `people` ``. `validate --fix-aliases` lists each such note and the renames it would make, and writes nothing; `--fix-aliases --apply` makes them. It changes only the key of the top-level frontmatter line: the value, a trailing comment, quoting, the order of keys, line endings and a byte-order mark stay as they are, and the rest of the note is untouched. A note that sets both an alias and its canonical name (`attendees` and `people`), or two aliases of one name (`assignee` and `responsible`), is refused and listed for you to merge by hand; the run then exits 1. So is a note reached through a symbolic link (the write would replace the link with a copy). An alias onto or away from `sensitivity` is never listed: the ontology reserves that name, every reader ignores such an alias and judges the line as written ([security.md](security.md#scoped-hiding-confidential-folders-and-path-rules)), and plain `validate` names it. While the vault's `ontology.yml` cannot be parsed, `--fix-aliases` renames nothing, since the readers fall back to the kit's own alias table. A note that cannot be written (read-only, or locked by another program on Windows) is listed and left as it was, the others are still renamed, and the run exits 1. Notes in the template folder are left alone, as `validate` does not check them. A second run finds nothing to do and writes nothing. Value aliases (`health: amber`) are reported, not rewritten. `--apply` without `--fix-aliases` is a usage error.

`policy export` and `agent-settings claude-code` turn the vault's policy into a coding agent's own read restrictions: the export lists every confidential folder, path rule and file as the vault spells them, names the open folders, and says what holds for every path it does not name ([its keys](security.md#the-policy-as-data-kitpy-policy-export)); the generator merges matching `Read(...)` deny rules, `sandbox.filesystem.denyRead` entries and the sandbox switches into the vault's `.claude/settings.json`, and write-protects `.okf-vault-kit.yaml`, `.okf-vault-kit.lock` and its own manifest against the agent's shell and file tools, and denies `.kit/` (machine state) whole to reads (dry run by default, `--apply` to write, `--check` for CI, `--remove` to undo, `.git` denied unless `--allow-git`). With `open_folders` declared it writes allow-open settings instead: the vault denied to the sandbox, the open folders allowed, what is confidential inside them denied one by one, and a PreToolUse guard written inline into `settings.json` that refuses the agent's file tools anywhere outside the open folders, for writes as well as reads. `kit.py doctor` reports drift, and a guard that is missing, altered or switched off. What each entry is, what it does not cover, and what was tested: [security.md §5](security.md#generated-from-the-vault-kitpy-agent-settings-claude-code) and [allow-open mode](security.md#allow-open-mode).

Notes marked `sensitivity: confidential`, the files a confidential folder or path rule in `.okf-vault-kit.yaml` covers ([security.md](security.md#scoped-hiding-confidential-folders-and-path-rules)), and, with `open_folders` declared, every file outside the open folders, stay out of what `kit.py` hands a model or writes to disk, as they stay out of the bridge's tools:

- `llm ask` leaves a confidential search hit out of the prompt whole (no path, no title, no snippet) and only prints how many it left out: the confidential hits that ranked ahead of the last source it sends. It asks the search for more hits than it uses, so the hits it leaves out do not shrink the list of sources the model gets. With `--graph`, the context packs come from the redacted graph, so a visible note's pack does not name a confidential neighbour either. A confidential note's title counts as confidential, on the bridge and in the CLI alike.
- `graph build`, `export`, `query`, `neighbors`, `path` and `pack` use the same redacted graph as the bridge's graph tools by default: confidential notes, their edges, their findings, and every derived value or finding of another note that refers to one are left out of `.kit/graph.json`, `graph.jsonld`, `graph.nt`, `graph.sqlite` and the printed output. `graph build` prints how many notes it left out; the other graph commands do not. `--show-confidential` includes them, with the same meaning as the bridge's flag; use it only for output that stays with you.
- `graph query` reads `.kit/graph.sqlite`, which records the mode it was built in. A default query rewrites the file without confidential notes first when it was built with `--show-confidential`, by a kit version that did not redact yet, or when any note was added, removed, moved or edited since the build (the file records each note's path and modification time). A file that is only out of date is rewritten in the mode it was built in, except that a default query never answers from one built with `--show-confidential`. `graph query --show-confidential` over a redacted file answers from memory and leaves the file as it is. `--rebuild` forces a rebuild, for example after an edit that kept a note's modification time.
- `todos` leaves tasks from confidential notes out of its summary and its `--json`, and prints how many it left out (with `--json` that line goes to stderr, so stdout stays JSON); `--show-confidential` includes them. The digest file `todos --digest` writes leaves them out even with `--show-confidential`, since it is a file others read. `--sync-done` still ticks matching copies inside confidential notes and names none of them. Details in [reconciliation.md](reconciliation.md#kitpy-todos).
- `minutes` follows one rule: a note may raise its confidentiality, never lower it. By default it links people and projects as the whole vault knows them, and a meeting note that links a confidential note is marked `sensitivity: confidential` itself; the command says so in one line, and log.md and the daily note then name the meeting without its title or path. `--keep-open` links only notes that are not confidential and keeps the template's sensitivity: a name passed with `--people` that links to no such note, confidential or unknown, goes to `attendees:` as written (plain text; `people:` holds only links), a name the recap merely mentions is listed only when it links, and a confidential project is left out. `--force` over a meeting note that is confidential keeps it confidential. Details in [reconciliation.md](reconciliation.md#kitpy-minutes--filing-meeting-notes).
- Rebuild graph files from an older version (`kit.py graph build`) to take confidential nodes off the disk. A visible note's own fields and body can still name a confidential note (an `owner` link, for example); that is the visible note's content, and the bridge serves it the same way.

The bridge exposes `vault_search`, `vault_read_note`, `vault_list_files`, `vault_backlinks`, `graph_context`, `graph_neighbors`, `graph_path`, `graph_query`, `vault_todos` and — unless it is started with `--read-only` — `vault_create_note`, `vault_append_note`, `vault_daily_append`, `vault_set_property`, `file_meeting_minutes`. The `fs` backend refuses paths outside the vault, and overwriting an existing note is denied by the policy layer unless the bridge is started with `--allow-overwrite`; the `cli` backend delegates to the official CLI. `kit.py mcp-config` registers it as `uv run …` when uv is on PATH (override with `--no-uv`). With `--http --port 8765` the bridge serves MCP over streamable HTTP at `http://127.0.0.1:8765/mcp`, which is what a client that cannot spawn a local process needs — an MCP client on Windows talking to a bridge inside WSL, for instance; `mcp-config --bridge-http` points clients at it.

## Supporting tools

`ripgrep` (`rg`) and `fd` are the fastest way to grep/find inside a vault from scripts; `jq` turns `qmd --format json` into pipelines. All three are one `brew`/`winget`/`apt` away and entirely optional.
