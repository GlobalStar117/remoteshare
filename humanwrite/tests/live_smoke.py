"""Live end-to-end check against a running server (uses the real model; costs usage).

    .venv\\Scripts\\python.exe tests\\live_smoke.py [--url http://127.0.0.1:8780] [--only humanize,chat,stream,voice]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from humanwrite import config  # noqa: E402

SAMPLES = {
    "blog": """In today's fast-paced digital landscape, remote work isn't just a trend — it's a fundamental shift in how we approach productivity. Studies show that 68% of remote employees report higher job satisfaction, highlighting the crucial interplay between autonomy and wellbeing.

**Flexibility:** Employees can tailor their schedules to their peak productivity hours.
**Cost Savings:** Companies save an average of $11,000 per employee per year.
**Talent Access:** Organizations can tap into a diverse array of global talent.

However, it's important to note that remote work also presents challenges. Communication can suffer, and team cohesion may be harder to maintain. That's where intentional culture-building comes in.

Ultimately, the future of work is hybrid. Companies that embrace this shift will thrive. Those that don't will be left behind.

I hope this helps! Let me know if you'd like me to expand on any section.""",
    "technical": """## Setting Up Your Environment

Let's dive into setting up the project. This step is crucial for ensuring a seamless development experience.

First, you'll need to install the dependencies — this is a pivotal step:

```bash
pip install -r requirements.txt --no-cache-dir
```

Next, configure the `DATABASE_URL` environment variable. It serves as the backbone of the application's data layer, ensuring robust connectivity. The default port is 5432, and connections time out after 30 seconds.

That's it! You're now ready to start building.""",
}


def show(title, r):
    rep = r.get("report") or r.get("humanwrite") or {}
    print(f"\n===== {title}  ({rep.get('total_seconds')}s, level {rep.get('level')}, register {rep.get('register')})")
    print(r.get("text") or r["choices"][0]["message"]["content"])
    if rep:
        b, a = rep["before"], rep["after"]
        print(f"--- tells/100w {b['score']} ({b['rating']}) -> {a['score']} ({a['rating']}); "
              f"variety {b['metrics']['sentence_variety']} -> {a['metrics']['sentence_variety']}; "
              f"dashes/1000 {b['metrics']['dashes_per_1000_words']} -> {a['metrics']['dashes_per_1000_words']}")
        if rep.get("audit"):
            print(f"--- audit: {len(rep['audit']['findings'])} findings, {rep['audit']['facts_checked']} facts; "
                  f"{rep['audit']['summary']}")
        if rep.get("fidelity"):
            f = rep["fidelity"]
            print(f"--- fidelity: {f['verdict']} lost={f['lost']} changed={f['changed']} added={f['added']}")
        print(f"--- remaining rule findings: {[(x['pattern'], x['quote'][:40]) for x in a['findings']]}")
        print("--- stages: " + ", ".join(f"{s['stage']}:{s['model'].replace('claude-', '')}:{s['seconds']}s"
                                        for s in rep["stages"]) + f"; repairs {rep.get('repairs')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8780")
    ap.add_argument("--only", default="humanize,chat,stream,voice")
    a = ap.parse_args()
    key = config.load().api_keys[0]
    c = httpx.Client(base_url=a.url, headers={"Authorization": f"Bearer {key}"}, timeout=900)
    only = set(a.only.split(","))
    print("health:", c.get("/health").json()["status"])
    if "humanize" in only:
        for name, text in SAMPLES.items():
            t0 = time.time()
            r = c.post("/v1/humanize", json={"text": text, "level": "standard"})
            r.raise_for_status()
            show(f"humanize/{name} (HTTP {time.time() - t0:.0f}s)", r.json())
    if "chat" in only:
        msgs = [{"role": "user", "content": "Explain in a short paragraph why sourdough bread lasts longer than "
                                            "regular yeast bread."}]
        for model in ("humanwrite-light", "humanwrite"):
            r = c.post("/v1/chat/completions", json={"model": model, "messages": msgs})
            r.raise_for_status()
            show(f"chat/{model}", r.json())
    if "stream" in only:
        t0, first, text, comments = time.time(), None, "", []
        with c.stream("POST", "/v1/chat/completions", json={
                "model": "humanwrite", "stream": True,
                "messages": [{"role": "user", "content": "Give me three tips for a first marathon, briefly."}]}) as r:
            for line in r.iter_lines():
                if line.startswith(":"):
                    comments.append(line)
                elif line.startswith("data: ") and line != "data: [DONE]":
                    d = json.loads(line[6:])
                    piece = d["choices"][0]["delta"].get("content")
                    if piece:
                        first = first or time.time() - t0
                        text += piece
                    if "humanwrite" in d:
                        rep = d["humanwrite"]
        print(f"\n===== stream: first token after {first:.1f}s, total {time.time() - t0:.1f}s, progress: "
              f"{[x for x in comments if 'stage' in x]}")
        print(text)
        print(f"--- tells {rep['before']['score']} -> {rep['after']['score']}, fidelity {rep.get('fidelity', {}).get('verdict')}")
    if "voice" in only:
        samples = [
            "So here's my deal with mornings. I don't do them. Coffee first, then email, then maybe a human "
            "conversation if you're lucky. I've tried the 5am club thing (twice!) and both times I lasted about "
            "four days before my body staged a revolt. Some people are wired for it. I'm not, and that's fine.",
            "Quick update on the garden: tomatoes are finally coming in, the zucchini has gone feral again, and "
            "something ate every single one of my strawberries. My money's on the squirrel who sits on the fence "
            "and stares at me. We have an understanding. Well, he does. I'm still working on it.",
            "Went back to the old bookshop on Fifth this weekend. It's smaller than I remembered, or maybe I'm "
            "bigger. Bought two paperbacks I'll probably never read and one I already own. Classic me. The owner "
            "still remembers my name though, which honestly made my whole week.",
        ]
        v = c.post("/v1/voices", json={"name": "Casual blogger", "samples": samples})
        v.raise_for_status()
        v = v.json()
        print(f"\n===== voice created: {v['id']}  stats {v['stats']}\n{v['card']['summary']}")
        r = c.post("/v1/humanize", json={"text": SAMPLES["blog"], "level": "standard", "voice_id": v["id"]})
        r.raise_for_status()
        show("humanize/blog in the casual voice", r.json())


if __name__ == "__main__":
    main()
