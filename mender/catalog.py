"""Which AI each Mender step uses: a catalog of every supported model, the recommended ones per
step, and plain warnings about cost, what is needed (API keys, local installs) and privacy.

Every entry stays selectable; recommendations are only marked. The default for every step is the
app's own AI connection ("app"), so nothing changes until the owner picks something else.

Prices are per million tokens in US dollars, with the date they were checked; they change, so the
panel always says "estimate" and links the provider's price page. Cost per report is estimated from
typical token use per step (TYPICAL_TOKENS), not measured.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .adapter import COSMETIC, FIXES, FULL_REBUILD, LEVELS, SETTINGS

STEPS = {
    "fast": "Triage and settings or data fixes, in one agent call (most reports end here)",
    "investigator": "Only for code bugs: reads code and data look-ups to find the cause (up to 12 calls)",
    "fixer": "Only for code bugs: writes the code change",
    "builder": "Level 4 only: plans and builds a new feature on a separate copy, in rounds",
    "reviewer": "Level 4 only: the optional second opinion on a build before you merge it",
}
# Typical tokens per step for one report: (input, output). Estimates for the cost warning.
TYPICAL_TOKENS = {"fast": (25_000, 1_500), "investigator": (110_000, 6_000), "fixer": (14_000, 2_500),
                  "builder": (400_000, 30_000), "reviewer": (40_000, 2_000)}
# Model class each step needs to do its job well.
STEP_CLASS = {"fast": "mid", "investigator": "mid", "fixer": "strong", "builder": "strong", "reviewer": "strong"}
CLASS_ORDER = {"cheap": 0, "mid": 1, "strong": 2}
SUBSCRIPTION_NOTE = ("A chat subscription (ChatGPT Plus, Gemini Advanced, Claude Pro or Max) does not include API "
                     "access; this needs a separate API key, billed per use.")


@dataclass(frozen=True)
class ModelEntry:
    id: str
    label: str
    provider: str  # app | anthropic | openai_compatible | gemini
    model: str = ""
    base_url: str = ""
    key_env: str = ""  # environment variable or Keychain name for the API key; "" when none is needed
    key_where: str = ""
    kind: str = "paid"  # app | paid | free tier | local
    model_class: str = "mid"  # cheap | mid | strong
    reliable_level: int = FIXES  # highest level it is usually reliable for
    price_in: float | None = None
    price_out: float | None = None
    price_checked: str = ""
    price_page: str = ""
    size_note: str = ""
    note: str = ""


CATALOG: list[ModelEntry] = [
    ModelEntry("app", "This app's own AI connection", "app", kind="app", model_class="mid", reliable_level=FIXES,
               note="Whatever is chosen in the app's own settings. Cost and privacy follow that choice."),
    # Claude (Anthropic API). Prices from Anthropic's model table, checked 2026-11-03.
    ModelEntry("claude-opus-5-5", "Claude Opus 5.5", "anthropic", "claude-opus-5-5", key_env="ANTHROPIC_API_KEY",
               key_where="console.anthropic.com > API keys", model_class="strong", reliable_level=FULL_REBUILD,
               price_in=4.0, price_out=20.0, price_checked="2026-11-03", price_page="https://www.anthropic.com/pricing"),
    ModelEntry("claude-sonnet-5-5", "Claude Sonnet 5.5", "anthropic", "claude-sonnet-5-5", key_env="ANTHROPIC_API_KEY",
               key_where="console.anthropic.com > API keys", model_class="strong", reliable_level=FULL_REBUILD,
               price_in=2.0, price_out=10.0, price_checked="2026-11-03", price_page="https://www.anthropic.com/pricing"),
    ModelEntry("claude-haiku-5-5", "Claude Haiku 5.5", "anthropic", "claude-haiku-5-5", key_env="ANTHROPIC_API_KEY",
               key_where="console.anthropic.com > API keys", model_class="cheap", reliable_level=COSMETIC,
               price_in=0.10, price_out=0.50, price_checked="2026-11-03", price_page="https://www.anthropic.com/pricing"),
    # OpenAI (the models behind ChatGPT). Model names and prices change often: check before relying on them.
    ModelEntry("openai-strong", "OpenAI GPT-5 class", "openai_compatible", "gpt-5", "https://api.openai.com/v1",
               key_env="OPENAI_API_KEY", key_where="platform.openai.com > API keys", model_class="strong",
               reliable_level=FULL_REBUILD, price_in=1.25, price_out=10.0, price_checked="2025-08 (old, check)",
               price_page="https://openai.com/api/pricing", note="Set the exact current model name if it changed."),
    ModelEntry("openai-mini", "OpenAI GPT-5 mini class", "openai_compatible", "gpt-5-mini", "https://api.openai.com/v1",
               key_env="OPENAI_API_KEY", key_where="platform.openai.com > API keys", model_class="cheap",
               reliable_level=COSMETIC, price_in=0.25, price_out=2.0, price_checked="2025-08 (old, check)",
               price_page="https://openai.com/api/pricing"),
    # Google Gemini (API key from AI Studio; the key goes in a header, never in the URL).
    ModelEntry("gemini-pro", "Google Gemini Pro class", "gemini", "gemini-2.5-pro", key_env="GEMINI_API_KEY",
               key_where="aistudio.google.com > Get API key", model_class="strong", reliable_level=FIXES,
               price_in=1.25, price_out=10.0, price_checked="2025-08 (old, check)", price_page="https://ai.google.dev/pricing",
               note="Paid tier. Set the exact current model name if it changed."),
    ModelEntry("gemini-flash", "Google Gemini Flash class", "gemini", "gemini-2.5-flash", key_env="GEMINI_API_KEY",
               key_where="aistudio.google.com > Get API key", model_class="cheap", reliable_level=COSMETIC,
               price_in=0.30, price_out=2.50, price_checked="2025-08 (old, check)", price_page="https://ai.google.dev/pricing"),
    ModelEntry("gemini-flash-free", "Google Gemini Flash, free tier", "gemini", "gemini-2.5-flash", key_env="GEMINI_API_KEY",
               key_where="aistudio.google.com > Get API key (no billing set up)", kind="free tier", model_class="cheap",
               reliable_level=COSMETIC, price_in=0.0, price_out=0.0, price_page="https://ai.google.dev/pricing",
               note="Daily limits; a 12-step investigation can hit them."),
    # Free hosted open models.
    ModelEntry("openrouter-free", "OpenRouter free model (Llama 3.3 70B)", "openai_compatible",
               "meta-llama/llama-3.3-70b-instruct:free", "https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY",
               key_where="openrouter.ai > Keys", kind="free tier", model_class="mid", reliable_level=COSMETIC,
               price_in=0.0, price_out=0.0, price_page="https://openrouter.ai/models?max_price=0",
               note="Free models change and have rate limits; set the exact name from OpenRouter's list."),
    ModelEntry("groq-free", "Groq free tier (Llama 3.3 70B)", "openai_compatible", "llama-3.3-70b-versatile",
               "https://api.groq.com/openai/v1", key_env="GROQ_API_KEY", key_where="console.groq.com > API Keys",
               kind="free tier", model_class="mid", reliable_level=COSMETIC, price_in=0.0, price_out=0.0,
               price_page="https://groq.com/pricing", note="Fast, with daily token limits."),
    # Local models: free and private, slower, weaker at code.
    ModelEntry("ollama-qwen-coder-32b", "Local: Qwen2.5 Coder 32B (Ollama)", "openai_compatible", "qwen2.5-coder:32b",
               "http://localhost:11434/v1", kind="local", model_class="mid", reliable_level=COSMETIC, price_in=0.0,
               price_out=0.0, size_note="about 20 GB download, needs 32 GB memory or more; slow on a laptop",
               note="Install Ollama, then: ollama pull qwen2.5-coder:32b"),
    ModelEntry("ollama-llama-70b", "Local: Llama 3.3 70B (Ollama)", "openai_compatible", "llama3.3:70b",
               "http://localhost:11434/v1", kind="local", model_class="mid", reliable_level=COSMETIC, price_in=0.0,
               price_out=0.0, size_note="about 43 GB download, needs 64 GB memory or more; very slow on a laptop",
               note="Install Ollama, then: ollama pull llama3.3:70b"),
    ModelEntry("ollama-small", "Local: Llama 3.1 8B (Ollama)", "openai_compatible", "llama3.1:8b",
               "http://localhost:11434/v1", kind="local", model_class="cheap", reliable_level=SETTINGS, price_in=0.0,
               price_out=0.0, size_note="about 5 GB download, runs on most Macs",
               note="Small models often lose track in the investigation: expect more bug reports and fewer fixes."),
    ModelEntry("lmstudio", "Local: model loaded in LM Studio", "openai_compatible", "local-model",
               "http://localhost:1234/v1", kind="local", model_class="mid", reliable_level=COSMETIC, price_in=0.0,
               price_out=0.0, size_note="depends on the model; 30B or larger recommended",
               note="Start LM Studio's local server and set the model name it shows."),
]
BY_ID = {e.id: e for e in CATALOG}

# Prices (US dollars per million tokens, input and output) of models an app may already use, so the spend
# meter can price the app's own connection. From Anthropic's model table, checked 2026-11-03.
KNOWN_PRICES = {
    "claude-fable-5-2": (8.0, 40.0), "claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0), "claude-opus-4-7": (5.0, 25.0), "claude-opus-4-6": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0), "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-5-5": (0.10, 0.50), "claude-haiku-4-5": (1.0, 5.0),
}


def price_for(model_name: str) -> tuple[float, float] | None:
    """The known price of a model by name, or None (then only tokens are counted)."""
    return KNOWN_PRICES.get(str(model_name or "").strip())


def key_present(entry: ModelEntry) -> bool:
    """Whether the API key is available (environment, then the Keychain). Never returns the key."""
    if not entry.key_env:
        return True
    if os.getenv(entry.key_env):
        return True
    try:
        import keyring
        return bool(keyring.get_password("mender", entry.key_env))
    except Exception:
        return False


def get_key(entry: ModelEntry) -> str:
    value = os.getenv(entry.key_env, "") if entry.key_env else ""
    if not value and entry.key_env:
        try:
            import keyring
            value = keyring.get_password("mender", entry.key_env) or ""
        except Exception:
            value = ""
    return value


def estimate_cost(entry: ModelEntry, steps: list[str] | None = None) -> float | None:
    """Estimated US dollars for one report if this model ran the given steps (all by default)."""
    if entry.price_in is None or entry.price_out is None:
        return None
    total = 0.0
    for step in steps or list(STEPS):
        tin, tout = TYPICAL_TOKENS[step]
        total += tin / 1e6 * entry.price_in + tout / 1e6 * entry.price_out
    return round(total, 3)


def recommended(step: str) -> list[str]:
    need = CLASS_ORDER[STEP_CLASS[step]]
    good = [e for e in CATALOG if e.kind in {"paid"} and CLASS_ORDER[e.model_class] >= need]
    # cheapest model that is good enough first
    good.sort(key=lambda e: (CLASS_ORDER[e.model_class] != need, (e.price_in or 0) + (e.price_out or 0)))
    return [e.id for e in good[:3]]


def warnings(entry: ModelEntry, step: str, level: int, data_sent: str) -> list[dict]:
    """Plain warnings for choosing this model for this step. Each: {"kind", "text"}."""
    out: list[dict] = []
    cost = estimate_cost(entry, [step])
    if entry.kind == "app":
        out.append({"kind": "cost", "text": "Cost follows the app's own AI choice."})
    elif cost is None:
        out.append({"kind": "cost", "text": f"Price unknown; check {entry.price_page}."})
    elif cost == 0:
        out.append({"kind": "cost", "text": "No per-use charge."})
    else:
        out.append({"kind": "cost", "text": f"About ${cost:.2f} per report for this step (estimate, prices checked "
                                            f"{entry.price_checked}; see {entry.price_page})."})
    if entry.key_env:
        state = "found" if key_present(entry) else "missing"
        out.append({"kind": "needs", "text": f"Needs an API key in {entry.key_env} ({state}); get it at {entry.key_where}. "
                                             + (SUBSCRIPTION_NOTE if entry.kind != "free tier" else "")})
    if entry.kind == "local":
        out.append({"kind": "needs", "text": f"Runs on this Mac: {entry.size_note}. {entry.note}"})
    if entry.kind == "local":
        out.append({"kind": "privacy", "text": "Stays on this Mac."})
    elif entry.kind == "free tier":
        out.append({"kind": "privacy", "text": f"Free tiers may use what you send to train their models. A report sends {data_sent}."})
    elif entry.kind == "paid":
        out.append({"kind": "privacy", "text": f"Sent to the provider. A report sends {data_sent}."})
    if CLASS_ORDER[entry.model_class] < CLASS_ORDER[STEP_CLASS[step]] and entry.kind != "app":
        out.append({"kind": "reliability", "text": f"Weaker than this step needs ({STEP_CLASS[step]} model recommended): "
                                                   "expect more failed investigations and bug reports instead of fixes."})
    if step == "fixer" and entry.reliable_level < min(level, FULL_REBUILD) and entry.kind != "app":
        out.append({"kind": "reliability", "text": f"Usually reliable up to level {entry.reliable_level} "
                                                   f"{LEVELS[entry.reliable_level]}; this copy allows {level} {LEVELS[level]}."})
    if entry.note and entry.kind != "local":
        out.append({"kind": "note", "text": entry.note})
    return out


class ModelChoices:
    """Per-step choice, saved in the app's Mender data folder. Default: the app's own connection."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / "models.json"

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        out = {}
        for step in STEPS:
            choice = data.get(step) if isinstance(data.get(step), dict) and data[step].get("id") in BY_ID else {"id": "app", "model": ""}
            then = choice.get("then") if isinstance(choice.get("then"), dict) and choice["then"].get("id") in BY_ID else None
            out[step] = {"id": choice["id"], "model": choice.get("model", ""), "then": then}
        return out

    def set(self, step: str, model_id: str, model_name: str = "", then_id: str = "", then_model: str = "") -> dict:
        """Choose a model for a step, optionally with a fallback ("then"), e.g. local first, then cloud."""
        if step not in STEPS:
            raise ValueError(f"unknown step {step}")
        for mid in (model_id, then_id):
            if mid and mid not in BY_ID:
                raise ValueError(f"unknown model {mid}")
        if not model_id:
            raise ValueError("choose a model")
        data = self.load()
        data[step] = {"id": model_id, "model": str(model_name or "").strip()[:120],
                      "then": {"id": then_id, "model": str(then_model or "").strip()[:120]} if then_id else None}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        return data


def describe(choices: dict, level: int, data_sent: str) -> dict:
    """Everything the panel's AI page shows."""
    steps = {}
    for step, about in STEPS.items():
        choice = choices[step]
        entry = BY_ID[choice["id"]]
        found = warnings(entry, step, level, data_sent)
        if choice.get("then"):
            then = BY_ID[choice["then"]["id"]]
            found += [{"kind": w["kind"], "text": f"Fallback ({then.label}): {w['text']}"}
                      for w in warnings(then, step, level, data_sent) if w["kind"] in {"cost", "needs", "privacy"}]
        steps[step] = {"about": about, "choice": choice, "recommended": recommended(step), "warnings": found}
    total = [estimate_cost(BY_ID[choices[s]["id"]], [s]) for s in ("fast", "investigator", "fixer")]
    known = [c for c in total if c is not None]
    return {"steps": steps, "catalog": [asdict(e) | {"key_present": key_present(e)} for e in CATALOG],
            "report_cost_estimate": round(sum(known), 3) if known and len(known) == len(total) else None}


def build_model(entry: ModelEntry, model_name: str, app_model: Any):
    """A Model for this catalog entry ("app" returns the app's own)."""
    from .llm import AnthropicModel, GeminiModel, OpenAICompatibleModel
    name = model_name or entry.model
    if entry.provider == "app":
        return app_model
    if entry.provider == "anthropic":
        return AnthropicModel(model=name, api_key=get_key(entry) or None)
    if entry.provider == "gemini":
        return GeminiModel(model=name, api_key=get_key(entry))
    return OpenAICompatibleModel(base_url=entry.base_url, model=name, api_key=get_key(entry))
