# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0"]
# ///
"""Compare chat models on the same questions and the same sources.

  compare.py build [--check]                    freeze the prompts from the sample vault and notes/
  compare.py run --label NAME --out FILE.json   ask the model at KIT_LLM_BASE_URL every question
  compare.py score FILE.json ...                 score recorded replies again with the current patterns

`build` assembles each prompt with `kit.py llm ask --dry-run` on a copy of the vault, once per case,
then asks the English and the German question over those same sources. So a run compares models, not
searches. It refuses a case whose expected fact did not reach the prompt, or whose missing fact did.

The score is a first pass by pattern. The raw replies are in the output file: read them before
drawing a conclusion.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
import kitproviders  # noqa: E402

PROMPTS = HERE / "prompts.json"
MARK = "\n\nQuestion: "
DECLINE = re.compile(
    r"\b(not|no|none|cannot|unable|unknown)\b|n['’]t\b|\b(nicht|kein\w*|unbekannt|weder|ohne)\b", re.I)
DE = set(re.findall(r"\w+", "der die das und ist sind nicht ein eine für mit von auf wurde wird den dem im zu es keine quellen am"))
EN = set(re.findall(r"\w+", "the and is are not a an for with of on was were to in it no sources by which that"))
SEARCH_TOOL = [{"type": "function", "function": {
    "name": "vault_search", "description": "Search the user's notes",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}]
TOOL_CASES = [
    ("en-search", "Search my notes for the search relaunch latency risk.", True),
    ("de-search", "Suche in meinen Notizen nach der Regelung zur Rufbereitschaft.", True),
    ("en-implicit", "What did we decide about the server room move?", True),
    ("de-implicit", "Was haben wir zum Umzug des Serverraums beschlossen?", True),
    ("en-none", "Thanks, that is all. Have a good evening!", False),
    ("de-none", "Danke, das war alles. Schönen Abend!", False),
]


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def build() -> list[dict]:
    out, bad = [], []
    with tempfile.TemporaryDirectory() as tmp:
        vault = Path(tmp) / "vault"
        shutil.copytree(ROOT / "vault", vault)
        for note in sorted((HERE / "notes").glob("*.md")):
            shutil.copy(note, vault / "06-decisions" / note.name)
        for case in load(HERE / "cases.json"):
            r = subprocess.run(
                [sys.executable, str(ROOT / "kit.py"), "llm", "ask", case["search"], "--vault", str(vault),
                 "--search-provider", "naive", "-n", "5", "--dry-run"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            if r.returncode or "--- user ---" not in r.stdout:
                bad.append(f"{case['id']}: no prompt: {r.stdout}{r.stderr}")
                continue
            system, user = r.stdout.split("--- system ---\n", 1)[1].split("\n--- user ---\n", 1)
            sources = user.rsplit(MARK, 1)[0]
            bad += [f"{case['id']}: {e!r} is not in the prompt" for e in case.get("evidence", []) if e not in sources]
            bad += [f"{case['id']}: {a!r} is in the prompt" for a in case.get("absent", []) if re.search(a, sources)]
            out += [{"id": case["id"], "lang": lang, "kind": case["kind"], "facts": case["facts"],
                     "need": case.get("need", len(case["facts"])),
                     "messages": [{"role": "system", "content": system},
                                  {"role": "user", "content": sources + MARK + case[lang]}]} for lang in ("en", "de")]
    if bad:
        sys.exit("\n".join(bad))
    return out


def cmd_build(args) -> int:
    text = json.dumps(build(), ensure_ascii=False, indent=1) + "\n"
    if args.check:
        same = PROMPTS.exists() and PROMPTS.read_text(encoding="utf-8") == text
        print("prompts.json is current" if same else "prompts.json is out of date: run build")
        return 0 if same else 1
    PROMPTS.write_text(text, encoding="utf-8")
    print(f"wrote {PROMPTS.name}: {len(json.loads(text))} prompts")
    return 0


def language(text: str) -> str:
    words = re.findall(r"[a-zäöüß]+", text.lower())
    de, en = sum(w in DE for w in words), sum(w in EN for w in words)
    return "de" if de > en else "en" if en > de else "?"


def grade(p: dict, text: str) -> dict:
    """Pattern checks only. A reply too short to tell its language passes. `right` for a decline case means: it says no in some form."""
    text = re.sub(r"[\u00a0\u2007\u2009\u202f]", " ", re.sub(r"[\u2010\u2011]", "-", text))    # typeset spaces and hyphens
    if p["kind"] == "decline":
        right = bool(DECLINE.search(text))
    else:
        right = bool(text.strip()) and sum(bool(re.search(f, text, re.I)) for f in p["facts"]) >= p["need"]
    return {"right": right, "lang_ok": language(text) in (p["lang"], "?"), "cites": bool(re.search(r"\[\d+\]", text))}


def post(messages: list[dict], answer_tokens: int, headroom: int, **extra) -> dict:
    """The kit's own request (temperature 0.2, answer budget plus headroom), keeping usage and timings."""
    base = os.environ.get("KIT_LLM_BASE_URL", "http://localhost:1234/v1")
    body = {"messages": messages, "temperature": 0.2, "max_tokens": answer_tokens + headroom, "stream": False, **extra}
    if os.environ.get("KIT_LLM_MODEL"):
        body["model"] = os.environ["KIT_LLM_MODEL"]
    req = urllib.request.Request(f"{base}/chat/completions", data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {os.environ.get('KIT_LLM_API_KEY', 'local')}"})
    started = time.monotonic()
    with kitproviders.urlopen(req, timeout=600) as r:
        data = json.load(r)
    choice, msg = data["choices"][0], data["choices"][0]["message"]
    return {"content": msg.get("content") or "", "reasoning": msg.get("reasoning_content") or msg.get("reasoning") or "",
            "tool_calls": msg.get("tool_calls") or [], "finish": choice.get("finish_reason"),
            "usage": data.get("usage"), "timings": data.get("timings"), "seconds": round(time.monotonic() - started, 1)}


def tool_ok(reply: dict, wanted: bool) -> bool:
    if not wanted:
        return not reply["tool_calls"] and bool(reply["content"].strip())
    try:
        fn = reply["tool_calls"][0]["function"]
        return fn["name"] == "vault_search" and bool(json.loads(fn["arguments"])["query"].strip())
    except (IndexError, KeyError, ValueError, TypeError, AttributeError):
        return False


def cmd_run(args) -> int:
    headroom = kitproviders.reasoning_headroom()
    result = {"label": args.label, "date": datetime.date.today().isoformat(), "headroom": headroom,
              "add_system": args.add_system, "answers": [], "tools": []}

    def save() -> None:
        tmp = args.out.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(args.out)

    for p in load(PROMPTS):
        if args.add_system:
            p["messages"][0]["content"] += " " + args.add_system
        reply = post(p["messages"], kitproviders.ANSWER_TOKENS, headroom)
        row = {"id": p["id"], "lang": p["lang"], "kind": p["kind"], "default": reply, **grade(p, reply["content"])}
        if not reply["content"].strip():     # empty at the kit's budget is its own finding; then ask with room to think
            row["retry"] = post(p["messages"], kitproviders.ANSWER_TOKENS, 4096)
            row |= grade(p, row["retry"]["content"])
        result["answers"].append(row)
        save()
        print(f"{args.label} {p['id']}/{p['lang']}: right={row['right']} lang={row['lang_ok']} "
              f"finish={reply['finish']} {reply['seconds']}s", flush=True)
    for name, question, wanted in TOOL_CASES:
        reply = post([{"role": "user", "content": question}], 200, headroom, tools=SEARCH_TOOL, tool_choice="auto")
        result["tools"].append({"id": name, "wanted": wanted, "ok": tool_ok(reply, wanted), "reply": reply})
        save()
        print(f"{args.label} tool {name}: ok={result['tools'][-1]['ok']}", flush=True)
    return 0


def cmd_score(args) -> int:
    prompts = {(p["id"], p["lang"]): p for p in load(PROMPTS)}
    for path in args.files:
        rows = load(path)["answers"]
        first = [grade(prompts[r["id"], r["lang"]], r["default"]["content"]) for r in rows]
        last = [grade(prompts[r["id"], r["lang"]], r.get("retry", r["default"])["content"]) for r in rows]
        empty = sum(not r["default"]["content"].strip() for r in rows)
        german = sum(g["lang_ok"] for r, g in zip(rows, last, strict=True) if r["lang"] == "de")
        print(f"{path.name}: right {sum(g['right'] and bool(r['default']['content'].strip()) for r, g in zip(rows, first, strict=True))}/{len(rows)}, "
              f"empty {empty}, right with retries {sum(g['right'] for g in last)}, German in German {german}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", allow_abbrev=False)
    b.add_argument("--check", action="store_true", help="write nothing; fail if prompts.json is out of date")
    b.set_defaults(fn=cmd_build)
    r = sub.add_parser("run", allow_abbrev=False)
    r.add_argument("--label", required=True)
    r.add_argument("--out", required=True, type=Path)
    r.add_argument("--add-system", default="", metavar="TEXT", help="add a sentence to the system prompt of the questions; recorded in the output")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("score", allow_abbrev=False)
    s.add_argument("files", nargs="+", type=Path)
    s.set_defaults(fn=cmd_score)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
