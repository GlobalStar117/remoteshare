"""Settings: data/config.json, overridable by HUMANWRITE_* environment variables."""
from __future__ import annotations

import glob
import json
import os
import secrets
import shutil
from dataclasses import asdict, dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("HUMANWRITE_DATA_DIR", os.path.join(ROOT, "data"))
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

# Pipeline stages. Each can run on its own model and effort.
STAGES = ("draft", "audit", "rewrite", "verify", "repair", "profile")


@dataclass
class StageSettings:
    model: str = "opus"  # CLI alias (opus / sonnet / haiku / fable) or a full model id
    effort: str = "medium"  # low / medium / high / xhigh / max


def _default_stages() -> dict:
    return {
        "draft": StageSettings("opus", "medium"),
        "audit": StageSettings("opus", "low"),
        "rewrite": StageSettings("opus", "medium"),
        "verify": StageSettings("opus", "low"),
        "repair": StageSettings("opus", "medium"),
        "profile": StageSettings("opus", "medium"),
    }


@dataclass
class Settings:
    backend: str = "claude-cli"  # "claude-cli" (your Claude Code login) or "anthropic-api" (API key)
    claude_cli: str = ""  # path to claude / claude.exe; empty = auto-detect
    host: str = "127.0.0.1"
    port: int = 8780
    api_keys: list = field(default_factory=list)  # Bearer keys for /v1/*; local same-origin calls are free
    max_concurrency: int = 2  # backend calls in flight at once
    call_timeout_s: int = 240
    stages: dict = field(default_factory=_default_stages)
    # Anthropic API backend: full model ids (aliases are a CLI feature)
    api_model_map: dict = field(default_factory=lambda: {
        "opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
        "fable": "claude-fable-5-2"})

    def stage(self, name: str) -> StageSettings:
        return self.stages[name]


def find_claude_cli() -> str | None:
    """claude on PATH, else the binary bundled with the newest Claude Code VS Code extension."""
    for name in ("claude", "claude.exe"):
        p = shutil.which(name)
        if p:
            return p
    home = os.path.expanduser("~")
    cands = glob.glob(os.path.join(home, ".vscode", "extensions", "anthropic.claude-code-*", "resources",
                                   "native-binary", "claude*"))
    cands += glob.glob(os.path.join(home, ".cursor", "extensions", "anthropic.claude-code-*", "resources",
                                    "native-binary", "claude*"))
    cands += [os.path.join(home, ".local", "bin", "claude.exe"), os.path.join(home, ".local", "bin", "claude")]
    cands = [c for c in cands if os.path.isfile(c)]
    if not cands:
        return None
    return max(cands, key=os.path.getmtime)


def load() -> Settings:
    os.makedirs(DATA_DIR, exist_ok=True)
    s = Settings()
    if os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        for k, v in raw.items():
            if k == "stages":
                for name, st in v.items():
                    if name in s.stages:
                        s.stages[name] = StageSettings(**{**asdict(s.stages[name]), **st})
            elif hasattr(s, k):
                setattr(s, k, v)
    else:
        s.api_keys = ["hw-" + secrets.token_urlsafe(24)]
        save(s)
    env = os.environ
    s.backend = env.get("HUMANWRITE_BACKEND", s.backend)
    s.claude_cli = env.get("HUMANWRITE_CLAUDE_CLI", s.claude_cli)
    s.host = env.get("HUMANWRITE_HOST", s.host)
    s.port = int(env.get("HUMANWRITE_PORT", s.port))
    if env.get("HUMANWRITE_API_KEYS"):
        s.api_keys = [k.strip() for k in env["HUMANWRITE_API_KEYS"].split(",") if k.strip()]
    if env.get("HUMANWRITE_MODEL"):  # one model for every stage
        for st in s.stages.values():
            st.model = env["HUMANWRITE_MODEL"]
    return s


def save(s: Settings):
    os.makedirs(DATA_DIR, exist_ok=True)
    d = asdict(s)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, CONFIG_PATH)
