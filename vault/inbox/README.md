---
type: system
title: Inbox
description: What lands in the inbox and how this vault files it — names, targets, what to ask first. Yours to fill in; an upgrade never changes it.
tags: [system, inbox-readme]
sensitivity: internal
inboxes:
  - {path: "inbox", kind: folder}
  # - {path: Inbox.md, kind: note}     # only if a tool appends lines to a note at a fixed path
---

# Inbox

Put anything here, under any name: a quick note without a header, a PDF, a photo, a voice memo, an export. From a phone, save into this folder through the app that syncs it. Search finds the notes in here, and their tasks count, but nothing is in the index or the project lists until it is filed.

## Emptying it

Weekly, or ask an agent to do it by this page ([AI Workflows](../system/ai-workflows.md), prompt 6).

1. **Leave what is still arriving:** an empty file, one that is still growing, a name with `.part` or `~`.
2. **Look inside,** not only at the name. Is the same file in the vault already? Then stop and ask.
3. **File it** by the table below: move the file, or turn the note into a task, a part of another note, or a note of its own.
4. **Carry over what matters:** a deadline becomes a task with a due date, an amount or a contract date goes into the note it belongs to.
5. **Throw nothing away without a yes.** An unreadable figure is a question, not a guess.

This page stays here: it holds the rules and keeps the folder in git.

## Where things go

| What | Where | Name |
|---|---|---|
| letter, invoice, contract | `resources/attachments/` | `YYYY-MM-DD-sender-subject.pdf` |
| photo, scan, voice memo | `resources/attachments/` | `YYYY-MM-DD-what-it-shows.jpg` |
| article, web clipping | `resources/clippings/` | its title in kebab-case |
| something to do | a task in the project, area or person it belongs to | |
| a thought worth keeping | a note in `knowledge/` | its title in kebab-case |
| anything else | ask | |

## Private things

A capture has no `sensitivity` line yet, so agents that use the kit's bridge can read a note in here. If confidential notes arrive this way, put `confidential_folders: ["inbox"]` under `confidentiality:` in `.okf-vault-kit.yaml`; agents then do not see the folder, and you file it yourself.
