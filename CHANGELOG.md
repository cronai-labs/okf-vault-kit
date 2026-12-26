# Changelog

All notable changes to OKF Vault Kit are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] - 2026-12-26

### Features

- **layout:** The kit goes by what a folder is for, so a renamed people folder stays protected (#150) ([9e1c30e](https://github.com/cronai-labs/okf-vault-kit/commit/9e1c30ea46c5b9e41c0ed63a291ba05a76ad2eb6))
- **upgrade:** Kit.py upgrade brings a vault to the installed kit's formats as one step that can be undone (#152) ([05433d3](https://github.com/cronai-labs/okf-vault-kit/commit/05433d3669018b6c06f3bcb0a722bd9216ff7b28))
- **upgrade:** An upgrade also updates the templates and system notes you did not change, and is checked before it is written (#156) ([a517059](https://github.com/cronai-labs/okf-vault-kit/commit/a5170596bbe14715469a8e2d5c9b8ec7adb65acb))
- **layout:** Kit.py layout renames the numbered folders to plain names, and what points at them follows (#158) ([33e90da](https://github.com/cronai-labs/okf-vault-kit/commit/33e90da658582a7c593f830e9670fdf7b6ccf25a))
- **layout:** A new vault gets plain folder names, and the template has them too (#170) ([9682c00](https://github.com/cronai-labs/okf-vault-kit/commit/9682c004159fe2a53b2d36afa6318c254291d480))
- **inbox:** The inbox is a folder that takes anything (#171) ([e85e9ca](https://github.com/cronai-labs/okf-vault-kit/commit/e85e9cabc94dafa652a0d26c48307b13cf770b47))
- **policy:** The export says which folders are open, and that the rest is closed (#175) ([c7aa2d5](https://github.com/cronai-labs/okf-vault-kit/commit/c7aa2d5d3e0074f8b940ae946c55211dda080300))
## [0.4.0] - 2026-12-25

### Features

- **Breaking** — **policy:** Folder floors, a confidentiality export, and Claude Code read restrictions generated from the vault (#127) ([4387a4d](https://github.com/cronai-labs/okf-vault-kit/commit/4387a4d678f2411613e106e20b32acfcd87f190f))
- **Breaking** — **agent-settings:** Open folders, and an allow-open mode that denies the vault to Claude Code except the folders declared open (#128) ([d944f90](https://github.com/cronai-labs/okf-vault-kit/commit/d944f90c86524ac2ce1ba561509766b15c809d61))
- **llm:** Answers come in the language of the question, and the model guide names models tested with the kit (#145) ([59b20cc](https://github.com/cronai-labs/okf-vault-kit/commit/59b20cc645bfbc45350d2d55cb460db65aa1230f))
- **Breaking** — **config:** The kit config moves to .okf-vault-kit.yaml at the vault root, and .kit/ holds machine state only (#137) ([7bc4f2c](https://github.com/cronai-labs/okf-vault-kit/commit/7bc4f2cc30e66f84c97f5a7a6c72a782e18e0e28))
- **Breaking** — **schema:** The vault records its schema version, the kit refuses one it does not know, and doctor --check gives one health verdict (#147) ([df3f3bd](https://github.com/cronai-labs/okf-vault-kit/commit/df3f3bdcdfee97b9336baa0b50aa7f42d60b6deb))

### Bug Fixes

- **Breaking** — **policy:** Keep confidential notes out of generated files, prompts and graph output (#122) ([b294b2a](https://github.com/cronai-labs/okf-vault-kit/commit/b294b2a4657760691e0e0c3cfcc6c773a884acfb))
- **agent-settings:** Deny the vault as ./* too, so the allow-open mode holds on Linux (#129) ([b92b0bf](https://github.com/cronai-labs/okf-vault-kit/commit/b92b0bf6b35cbb2b636c7db1c2b0ba9edcd8806a))
- **ci:** A secret scan that fails closed, a pinned qmd, a per-test timeout and parseable decision records (#130) ([9d039c0](https://github.com/cronai-labs/okf-vault-kit/commit/9d039c0c41136044038deb4f9ca140931de2c671))
- **cli:** No writes into the sample vault, bad dates and odd YAML as findings, any URI scheme, and kitredact in the wheel (#131) ([a069695](https://github.com/cronai-labs/okf-vault-kit/commit/a06969587500ae03f4e38e40648331fb97eea3a1))
- **init:** New vaults get a .gitignore that keeps machine state out and the policy in, and doctor checks it (#132) ([c4b9074](https://github.com/cronai-labs/okf-vault-kit/commit/c4b907447270b8f5fbba80abeff25020d53ef2ff))
- **Breaking** — **validate:** The ontology reserves sensitivity, the ontology file is checked, aliases are named and can be fixed, and an empty vault is warned about (#133) ([cc363ca](https://github.com/cronai-labs/okf-vault-kit/commit/cc363cab49b176821d30a1470c2f8ec6cfc1e890))
## [0.3.0] - 2026-11-25

### Features

- **Breaking** — **bridge:** The bridge and the local model, proven end to end (#115) ([8188235](https://github.com/cronai-labs/okf-vault-kit/commit/818823525be46100d0f90b41ff398d6ae062b11e))
## [0.2.0] - 2026-10-19

### Features

- **journal:** Month notes in 01-journal/monthly, one folder per period type (#89) ([d785056](https://github.com/cronai-labs/okf-vault-kit/commit/d785056561dad5c7b5dedb39be55c927dfddefc4))
## [0.1.2] - 2026-10-15

### Bug Fixes

- **validate:** Skip links inside HTML and Obsidian comments (#82) ([ba1fb25](https://github.com/cronai-labs/okf-vault-kit/commit/ba1fb251a408173fd1bb207c7fe1dd93a1dba7b0))
- **release:** Gate the release notes on entries, not on a 200-byte floor (#85) ([c51d89a](https://github.com/cronai-labs/okf-vault-kit/commit/c51d89aa5d5a40f7e0e7cb31de69156120f0e30d))
## [0.1.1] - 2026-10-15

### Bug Fixes

- **release:** Generate the changelog for the version being released, and gate it (#44) ([a6ad52e](https://github.com/cronai-labs/okf-vault-kit/commit/a6ad52e3daaf3e59ebf3ea5f657af7141a7e6897))
- **todos:** Strip Tasks-plugin signifiers before reading the owner (#51) ([c9c045c](https://github.com/cronai-labs/okf-vault-kit/commit/c9c045cd4e0cd3bd479f74df5fb6cc4060053073))
- **vault:** Stop the template's stale_after dates from expiring in CI (#62) ([f987412](https://github.com/cronai-labs/okf-vault-kit/commit/f987412ada21e24f7b3dab97c26719931cf7966e))
- **validate:** Take the template folder from templates.json, and skip its placeholder links (#69) ([1678fcc](https://github.com/cronai-labs/okf-vault-kit/commit/1678fcc438b1cd8e6cff689cb0d99d2f485dfe21))
## [0.1.0] - 2026-09-16

### Bug Fixes

- **docs:** Escape pipes that were silently truncating two tables ([51eeedc](https://github.com/cronai-labs/okf-vault-kit/commit/51eeedcd39cc9ec74005d009d803e6bea8070d45))
- One unreadable file no longer takes out the ontology, a hub or a bridge write (#16) ([b1c6a22](https://github.com/cronai-labs/okf-vault-kit/commit/b1c6a2247b1bd3c1d1373405ddfa5f0fdbb429b4))
- The vault bridge now runs on the current MCP SDK, not the major behind it (#18) ([b676dc6](https://github.com/cronai-labs/okf-vault-kit/commit/b676dc633ff3761bc2b903604fa3b067c9adc69b))
- Correctness and hygiene in the CLI (#24) ([14a9b2f](https://github.com/cronai-labs/okf-vault-kit/commit/14a9b2fddab2a26cb0e9505b2792e6a0630ba93e))
- **validate:** Separate OKF conformance from this kit's own rules in the exit code (#25) ([0b6c830](https://github.com/cronai-labs/okf-vault-kit/commit/0b6c83054c4cf72142b17ef0bebd3f6d3b797cec))
- **security:** Close the three defaults that contradicted the security docs (#26) ([e6c2eeb](https://github.com/cronai-labs/okf-vault-kit/commit/e6c2eebba8f8edb536809752f37fd806d860c67e))
- **testkit:** One redactor, and a report that answers the follow-up questions (#28) ([7413f14](https://github.com/cronai-labs/okf-vault-kit/commit/7413f14c7a8f7aca5cc73dc224a42a5213f17568))
- **vault:** Make the sample set removable, and stop init corrupting its own onboarding page (#29) ([79d0bac](https://github.com/cronai-labs/okf-vault-kit/commit/79d0bacb8a4ade17fbf01399767b423f183737eb))
- **release:** One procedure, notes from the changelog, and a suite that passes from the zip (#30) ([5842744](https://github.com/cronai-labs/okf-vault-kit/commit/584274400843dc7af927a3b97436bcf210e18341))
- **release:** Next-version must not call the first release "nothing to release" (#37) ([3c3154e](https://github.com/cronai-labs/okf-vault-kit/commit/3c3154e4fc1526294df3322e73d3eb2218bdea35))
- **release:** Publish the changelog section's body, not its heading (#42) ([5fe4f94](https://github.com/cronai-labs/okf-vault-kit/commit/5fe4f94c8483a74384733d667b53b1182bd7e5d3))

