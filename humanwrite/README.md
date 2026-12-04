# HumanWrite

A writer agent with an HTTP API. You send a chat message or a piece of text, and you get back writing that
reads as if a careful person wrote it. It keeps the facts, avoids the habits that make text read as
machine-written, and can write in a specific person's voice.

- `POST /v1/chat/completions` is OpenAI compatible, so any chatbot app or OpenAI SDK can use it by changing the
  base URL.
- `POST /v1/humanize` rewrites text you send.
- `POST /v1/voices` learns a voice from writing samples.
- `POST /v1/analyze` gives an instant, free check for writing tells.
- A playground at `/` and interactive API docs at `/docs`.

Claude does the writing. By default it runs through the **Claude Code CLI on this machine**, which uses your
Claude login and needs no API key. Set one option to switch to the **Claude API** for a service other people
call (see [Backends](#backends)).

## Quick start (Windows)

```bat
cd humanwrite
run.bat            :: installs on first run, starts http://127.0.0.1:8780, opens the playground
run.bat --show-key :: prints the API key for programs (stored in data\config.json)
```

This needs Python 3.11+ and Claude Code, either installed or as the VS Code extension. HumanWrite finds the
`claude` binary on PATH, or inside the newest Claude Code VS Code extension.

## How it works

```
chat:      messages ─► draft ─┐
humanize:          text ──────┴─► audit ─► rewrite ─► verify ─► (repair) ─► text + report
                               (26 patterns     (keeps a       (lost / changed / added facts,
                                + rule check,    fact list,     remaining tells, voice match)
                                fact list)       voice card)
```

| Level | What runs | Typical time* |
|---|---|---|
| `light` | One writing pass, then the rule check, plus a repair only if a strong tell survives | 5–6 s for a chat reply |
| `standard` | Audit, rewrite, verify, and up to 1 repair. Text with nothing to fix passes through unchanged. | 12 s (clean chat reply) to 31 s (heavy rewrite) |
| `deep` | Standard, with more thinking on the rewrite and up to 2 repairs | slower |

\* Measured with Claude Opus 5.5 through the CLI, for 150–250 word texts.

What each stage does:

- **Draft** writes the chat reply with the style guide and the pattern catalog already in mind.
- **Audit** marks every tell from a 26-pattern catalog, using Wikipedia's "Signs of AI writing" and the
  `humanizer` skill. Among the patterns are "not X but Y" contrasts, one-line dramatic closers, staged
  openers ("Let's dive in"), forced lists of three, dashes everywhere, stock words (delve, pivotal,
  testament), inflated significance, bold labels on every bullet, and chatbot sign-offs. It also lists every
  fact, number, name, quote and citation that the rewrite has to keep.
- **Rule check** (`humanwrite/lint.py`) is deterministic and free. It catches the mechanical patterns and
  measures sentence-length variety, dash rate, bold use and contractions.
- **Rewrite** fixes the tells without changing what the text says. Attributions stay exactly as strong as the
  original, so "studies show" never turns into "a survey found".
- **Verify** compares the rewrite with the fact list, flags anything lost, changed or invented, and lists the
  tells that remain. Problems trigger a targeted repair.

The prompts follow Anthropic's guidance for Claude:
- Say what to do instead of what not to do.
- Explain why a rule exists.
- Name specific patterns to avoid.
- Write the prompts in the plain prose you want back.
- Give examples to steer voice.

They're in `humanwrite/prompts/`.

**The score is a style measure, not a detector.** "Tells per 100 words" counts writing habits. It does not
estimate whether a machine wrote the text: AI detectors are unreliable, and they misflag non-native English
writers at high rates. HumanWrite aims at text that reads well and keeps its meaning. It doesn't test itself
against AI detectors.

## API

Authenticate with `Authorization: Bearer <key>`. The playground on the same machine needs no key.

### Humanize text

```bash
curl -s http://127.0.0.1:8780/v1/humanize -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"text": "In today'\''s fast-paced landscape, ...", "level": "standard", "register": "auto"}'
```

| Field | Values |
|---|---|
| `text` | the text to rewrite |
| `level` | `light`, `standard` (default), `deep` |
| `register` | `auto`, `casual`, `professional`, `academic`, `technical`, `creative`, `reference` |
| `voice_id` | write in a saved voice |
| `formatting` | `auto`, `preserve` (keep headings and lists, drop decoration), `prose` |
| `context` | optional: audience, purpose, or where the text will appear |
| `stream` | `true` for server-sent events: `stage`, `delta` (live rewrite), `done` (text + report) |
| `report` | `false` to omit the report |

The response is `{"text": "...", "report": {...}}`. The report contains:
- the score and rating before and after
- the audit summary and findings
- `fidelity` (`verdict`, `lost`, `changed`, `added`, `voice_match`)
- `remaining_by_reviewer`
- metrics before and after
- `repairs`
- per-stage `stages` (model, seconds, tokens)
- `unchanged: true` when the text needed no changes

### Chat (OpenAI compatible)

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8780/v1", api_key=KEY)
r = client.chat.completions.create(
    model="humanwrite",  # or humanwrite-light / humanwrite-deep
    messages=[{"role": "system", "content": "You answer questions for a bakery's customers."},
              {"role": "user", "content": "Why does sourdough last longer?"}],
    extra_body={"humanwrite": {"register": "casual", "voice_id": None}},
)
print(r.choices[0].message.content)
```

- **Message roles:** System and developer messages are treated as operator instructions for the writer. User
  and assistant turns are the conversation.
- **Ignored parameters:** `temperature`, `top_p` and `max_tokens` are accepted but have no effect.
- **The report:** non-streaming responses add a `humanwrite` field with the report.
- **Streaming (`stream: true`):** this sends standard `chat.completion.chunk` events. While a stage runs, the
  server sends SSE comments (`: stage audit`) that clients ignore. These also stop proxies from timing out.
  The final chunk carries the report.
- **What streams live:** in `light` mode the reply streams as it's written. In `standard` and `deep`, the final
  rewrite streams after the draft and audit, and the meaning check runs afterwards; streaming mode has no
  repair pass, because the text has already been sent.

### Voices

```bash
curl -s http://127.0.0.1:8780/v1/voices -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "Alex blog", "samples": ["first sample ...", "second sample ..."]}'
```

Claude studies the samples and writes a voice card covering:
- sentence length, openings and transitions
- punctuation, including dash rate
- vocabulary, tone and quirks
- do and avoid lists
- two or three short excerpts

HumanWrite also measures the samples' real statistics.

Pass the returned `id` as `voice_id`. Imitation gets closer with more text. Research shows few-shot
imitation improves style matching a lot, but it doesn't make text indistinguishable from the real author, so
500 or more words of samples are recommended. `GET /v1/voices` lists voices and `DELETE /v1/voices/{id}`
removes one.

### Analyze

`POST /v1/analyze {"text": "...", "deep": false}` runs the rule check instantly and for free. With
`"deep": true` it also runs the model audit.

## Backends

| `backend` in `data/config.json` | Uses | When |
|---|---|---|
| `claude-cli` (default) | Claude Code headless (`claude -p`) with your Claude login | Personal use and development on this machine. Calls count against your Claude plan's usage limits. |
| `anthropic-api` | The Claude API via the official SDK (`ANTHROPIC_API_KEY`) | A service other people or apps call. It uses server-side refusal fallback, prompt caching and structured outputs. |

You can also switch with the `HUMANWRITE_BACKEND=anthropic-api` environment variable.

The CLI backend runs each call with no tools, no MCP servers, no settings, no session files, and an empty
working directory, so nothing from your projects leaks in. Each stage's system prompt is a static file, so
it's cached between calls.

### Settings (`data/config.json`)

```json
{
  "backend": "claude-cli",
  "port": 8780,
  "api_keys": ["hw-..."],
  "max_concurrency": 2,
  "stages": {
    "draft":   {"model": "opus", "effort": "medium"},
    "audit":   {"model": "opus", "effort": "low"},
    "rewrite": {"model": "opus", "effort": "medium"},
    "verify":  {"model": "opus", "effort": "low"},
    "repair":  {"model": "opus", "effort": "medium"},
    "profile": {"model": "opus", "effort": "medium"}
  }
}
```

Model names are CLI aliases (`opus`, `sonnet`, `haiku`, `fable`) or full model IDs. The API backend maps the
aliases to `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` and `claude-fable-5-2`. To make it faster
and lighter on usage, set `audit` and `verify` to `sonnet`. `HUMANWRITE_MODEL=sonnet` sets every stage at
once.

## Files

```
humanwrite/
  server.py      FastAPI app: endpoints, auth, SSE, OpenAI compatibility
  pipeline.py    draft / audit / rewrite / verify / repair, reports
  backends.py    ClaudeCLI and AnthropicAPI
  lint.py        rule-based tell finder + text metrics
  voices.py      voice library and voice cards
  prompts/       catalog.md, style.md and one file per stage
  static/        playground
tests/
  test_lint.py, test_api.py   offline tests (fake model): run with  .venv\Scripts\python.exe -m pytest -q
  live_smoke.py               end-to-end check against a running server (uses real model calls)
data/            config.json (API keys), voices/, rendered prompts (git-ignored)
```

## Limits and responsible use

- English only. The pattern catalog is built from English writing.
- HumanWrite never invents facts, sources or experiences to sound more human. The verify stage checks for
  that, but read anything important before you publish it.
- It's a writing tool, not a way to pass off work as your own where that's not allowed. Schools and
  publications have their own rules about AI-assisted writing.
- Only build a voice from someone's writing with their permission.
