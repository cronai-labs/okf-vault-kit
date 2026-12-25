# Comparing chat models on the kit's own questions

Twelve questions, each in English and German, asked over the same frozen excerpts from the sample vault and the two German notes in `notes/`. The set checks whether a model finds the fact, notices that a decision is still open, says when the notes hold no answer, and answers in the language of the question. Six more prompts check whether it calls a search tool when it should, and only then.

The results behind the recommendations are in [docs/models.md](../../docs/models.md#tested-with-the-kit).

## Run it on a model

Start the model behind an OpenAI-compatible endpoint, then:

```bash
export KIT_LLM_BASE_URL=http://localhost:1234/v1
uv run evals/models/compare.py run --label my-model --out evals/models/results/YYYY-MM-DD-my-model-quant.json
uv run evals/models/compare.py score evals/models/results/*.json
KIT_E2E_TOOLS=1 uv run --with 'mcp>=2,<3' kit.py test -p "test_e2e_llm.py"
```

Requests use the kit's own settings: temperature 0.2 and 1,312 tokens for thinking and answer together. A model that returns nothing is asked again with room for 4,096 tokens of thinking; that second reply is recorded as `retry`.

**Read the replies before you conclude anything.** The score only matches patterns. It cannot see a wrong aside, a muddled answer or bad German.

## Files

| File | What it is |
|---|---|
| `cases.json` | the questions, the facts a correct answer names, and what must or must not be in the sources |
| `prompts.json` | the frozen prompts; `compare.py build` rewrites them and refuses a case whose fact did not reach the prompt, `build --check` only compares |
| `results/` | raw replies, timings and token counts, one file per run |

After a change to the sample vault or to the prompt of `kit.py llm ask`, `build --check` reports the prompts as out of date. Rebuild them only when you mean to start a new series: runs over different prompts do not compare.

## The runs of 2026-12-24 and 2026-12-25

- They were made before `kit.py llm ask` asked for the language of the question. Files with `language-line` in the name got that sentence through `--add-system`, so their prompts equal the current `prompts.json`. The others ran without it.
- The `right` values stored in the LFM3 files predate a fix for typeset hyphens and spaces. `compare.py score` applies the current patterns.
- The counts in `docs/models.md` come from reading the replies. They differ from the score in two runs: one MiniCPM5-2B run with the sentence (22, score 23) and the LFM3 run without it (18, score 19).
- Muse Glimmer ran with low reasoning effort and a reasoning budget of 2,000 tokens. The other models ran with the server's defaults.
