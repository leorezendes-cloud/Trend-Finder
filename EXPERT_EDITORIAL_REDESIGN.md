# NFL Expert editorial redesign

The earlier request sent independent matchup facts but carried two prompts that required six sections and repeated decisions. Generation inserted a Scout comparison afterward. The new packet contains team identity, kickoff, signed sportsbook spreads, total and pregame research. The prompt lives in `expert_beta.EXPERT_PROMPT`. New reports store a headline, article body, short preview, ATS side and signed line, total side and line, and projected scores in away/home order. Pass is represented by a null side. The existing receipt hash, immutable report store, review, publication and grading still use the original frozen forecast record.

## Injury diagnosis

The collector previously rejected a whole game if either team lacked a uniquely identified table. The evidence builder also skipped older official injury rows when a newer depth-only snapshot had no injury rows, and missing schedule data prevented personnel loading. A verified manual import used a directory outside the existing persistent links. The redesign accepts a usable team report independently, normalizes aliases at injury boundaries, attaches personnel independently of the box-score cache, preserves verified imports on persistent storage and distinguishes stale, unavailable and reported conditions. A recorded concern is not a prediction that a player will sit.

Render evidence is needed to confirm which cause affected individual Week 12 drafts. At the draft's saved editorial cutoff, check the official observation file, verified imports, and exact season/week NFLverse row counts. The diagnostic reads saved evidence without refreshing it. The collector retains only 21 days of observations, and later snapshots may have replaced earlier ones.

```sh
python -m expert_evidence_diagnostic --store /var/data/expert_beta \
  --root /var/data/site-data --season 2026 --week 12 --game GB@LA \
  --as-of '<saved editorial_as_of from the draft>'
```

## Web research

GPT-5.4 mini supports the Responses API web search tool and structured output. Search is off by default. In the budgeted OpenAI queue, `TREND_FINDAH_EXPERT_WEB_SEARCH=1` enables at most one low-context search call per request. The weekly budget is unchanged. The queue reserves $0.321250 per search-enabled request at published model rates, using the entire input context as a conservative ceiling. Typical incremental cost is $0.01 per tool call plus search tokens at $0.75 per million input tokens. At 10,000 search input tokens, the incremental cost is approximately $0.0175. Search URLs are saved for owner review.

- [GPT-5.4 mini and supported tools](https://developers.openai.com/api/docs/models/gpt-5.4-mini)
- [Web search configuration](https://developers.openai.com/api/docs/guides/tools-web-search)
- [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)

## Controlled live test

After review, run from the tested checkout against a **local copy** of the existing Expert store containing eligible, upcoming production imports. Run the first command to preview capacity. Run the second only with approval and an OpenAI API key already configured in the shell. This uses the normal queue, writes up to two pending drafts and never invokes publication or newsletter rollover.

```sh
TREND_FINDAH_EXPERT_WEB_SEARCH=0 python -m expert_auto_queue --store "$EXPERT_TEST_STORE" --provider openai --model gpt-5.4-mini --run-limit 2
TREND_FINDAH_EXPERT_AUTO_DRAFT=1 TREND_FINDAH_EXPERT_WEB_SEARCH=0 python -m expert_auto_queue --store "$EXPERT_TEST_STORE" --provider openai --model gpt-5.4-mini --run-limit 2 --execute
```

## Mocked article preview

### Make them earn every yard

HOU at JAX · Week 1

The visitors can keep this tight if their front holds up.

The total depends on whether either offense can turn drives into touchdowns.

**The Expert’s Picks** · ATS HOU +3 · Total Pass · Projected final HOU 23, JAX 24
