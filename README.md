# ai-radar

A **zero-dependency, self-hosted daily AI/tech radar.** It fetches from public sources, curates the raw feed with an LLM against *your* interests, and emails you a categorized brief. One cron line and you stop doom-scrolling Hacker News, Reddit, and GitHub trending to stay current.

Standard library only — no `pip install`. You bring an API key; that's it.

```
sources ──> dedup + balance ──> LLM curator ──> render ──> email / brief.md
(HN/Reddit/GitHub)   (per-source cap,   (provider chain +   (markdown)
                      14-day memory)     JSON repair)
```

## Why it's built this way (the engineering)

A daily automation that quietly breaks is worse than no automation. So the design is about **resilience**, not just fetching:

- **Provider chain with fallback** — tries Anthropic, then Gemini (configurable). If the primary times out or is rate-limited, the next one curates. No single point of failure.
- **Truncated-JSON repair** — LLMs sometimes hit the output-token limit mid-JSON. Instead of crashing, the parser balances the open brackets and recovers a usable object.
- **Cross-day dedup** — a 14-day memory (`seen.json`) so the same story doesn't show up every morning.
- **Per-source balancing** — caps how many items one chatty source contributes, so the brief doesn't become "all Reddit."
- **Visible source health** — every brief footer reports which sources returned data; a dead source degrades *loudly* instead of silently skewing the result.

> This is the generalized core of a radar I run in production every morning. The personalization (what's "relevant") lives entirely in `config.json` — point it at any niche.

## Quickstart

```bash
git clone https://github.com/EduardoDknight/ai-radar && cd ai-radar
cp config.example.json config.json     # edit: name, audience, interests, sources
cp .env.example .env                    # add ANTHROPIC_API_KEY (or GEMINI_API_KEY)
python radar.py --dry-run               # fetch sources only, no LLM (sanity check)
python radar.py --preview               # full run, print to stdout
python radar.py --no-email              # write brief.md
python radar.py                         # write + email
```

No virtualenv needed — it's pure standard library (Python 3.10+).

## Configure what matters (`config.json`)

```json
{
  "name": "AI Radar",
  "audience": "an indie AI / software builder",
  "topic": "AI engineering, LLMs, agents, developer tooling",
  "output_language": "English",
  "interests": ["new LLM models & pricing", "MCP / agents / RAG", "..."],
  "sources": {
    "hackernews": true,
    "reddit_subreddits": ["artificial", "LocalLLaMA", "programming"],
    "github_query": "AI agent OR MCP server OR LLM"
  }
}
```

The curator gets your `interests` and keeps only what's genuinely relevant — better four strong items than twelve filler ones.

## Schedule it (cron)

```cron
0 7 * * *  cd /path/to/ai-radar && /usr/bin/python3 radar.py >> radar.log 2>&1
```

## Tests

```bash
pytest -q     # pure-logic tests: JSON repair, dedup, balancing, prompt build (no network)
```

## License

MIT © 2026 Eduardo Perez Ignacio
