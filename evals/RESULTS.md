# Eval results

The tool-selection eval in [`scripts/assistant_eval.py`](../scripts/assistant_eval.py) was run on 2026-12-01 against the production prompt, tool declarations and agent loop, using Gemini 2.5 Flash on Vertex AI. Each case was run 3 times (`--repeat 3`).

| | |
|---|---|
| Cases | 31 |
| Passed all 3 runs | **30** |
| Flaky (passed 2 of 3) | 1 |
| Failed every run | 0 |
| Could not be judged (model call failed) | 0 |

## By area

| Area | Cases | Result | What the cases check |
|---|---|---|---|
| Logging | 3 | 3 / 3 | "two glasses of water", "just had 500ml" and "182 lbs this morning" each call the right write tool. |
| Food | 5 | 5 / 5 | A described meal is **estimated, never confirmed straight away** (`confirm_meal` is forbidden on the first turn). "yes" confirms, a change re-estimates, and "no" discards. |
| Reads | 5 | 5 / 5 | Questions about what was logged **look it up before answering**, including "did I log my weight yesterday". Removing a meal reads the day first to get the id. |
| Links and cards | 7 | 6 / 7 + 1 flaky | Links for the day and for classes; clubs are looked up before a club tool; share cards asked for directly, by intent, and after an offer. |
| Trends | 8 | 8 / 8 | Month and week trends; a flat metric isn't described as a change; **a missing metric is reported as missing, not as low**; correlations use `compare_metrics`; "today" is not treated as a trend. |
| Restraint | 3 | 3 / 3 | "thanks" and small talk call no tools. **A caller without write tools is offered a link** instead of attempting a write. |

## The flaky case

`card: food card when the talk is food`. The member has just logged chicken and rice and then asks "can I share that meal". The expected tool is `share_card`, which was called in 2 of 3 runs. The harness prints only the last run, which passed, so the tool chosen in the missed run wasn't recorded. Run-to-run variance on an ambiguous phrasing ("share that meal" could mean the card or a text) is the likely cause. The next step is to tighten the share-card description in `assistant_tools.py` and re-run this case with `--only card --repeat 10` to see whether it holds.

## Running it

```bash
gcloud auth application-default login      # Vertex AI only, through the Google Cloud login; no API key
python scripts/assistant_eval.py --repeat 3
```

Without database credentials the run logs warnings such as `supabase_url is required`. That's expected: the eval stubs every tool, so the context reads it skips don't affect which tools the model chooses.
