"""Model and reasoning-effort options, validation, and discovery for New chats."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from typing import Literal

from .config import AppConfig

CatalogSource = Literal["live", "static", "unavailable"]

ANTIGRAVITY_QUOTA_GROUPS: tuple[str, str] = ("Gemini", "Claude/GPT")
STATIC_CHEAPEST_PING_MODELS: dict[str, str] = {"claude": "haiku", "gemini": "flash-lite"}

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_EFFORT_SUFFIX_RE = re.compile(r"[-_/\s]+(none|minimal|low|medium|high|xhigh|max)$", re.IGNORECASE)
_ANTIGRAVITY_CLAUDE_GPT_TOKENS = frozenset({
    "claude", "sonnet", "opus", "haiku", "anthropic",
    "gpt", "openai", "o1", "o3", "o4", "oss",
})
_EFFORT_ORDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_GEMINI_LITE_TOKENS = frozenset({"lite", "nano", "mini"})
_GEMINI_FAST_TOKENS = frozenset({"hydrogen", "flash"})
_GEMINI_PRO_TOKENS = frozenset({"helium", "pro"})
_GEMINI_ULTRA_TOKENS = frozenset({"neon", "ultra"})
_CLAUDE_GPT_LITE_TOKENS = frozenset({"nano", "mini", "lite", "spark", "luna", "oss"})
_CHEAP_TIER_TOKENS = frozenset({"mini", "spark", "lite", "luna", "flash", "small", "haiku", "fast"})
_HEAVY_TIER_TOKENS = frozenset({"terra", "pro", "max", "ultra", "opus", "heavy"})


@dataclass(frozen=True)
class ModelChoice:
    id: str
    label: str
    efforts: tuple[str, ...] = ()
    default_effort: str = ""


@dataclass(frozen=True)
class ProviderModelSpec:
    provider: str
    model_supported: bool
    effort_supported: bool
    effort_label: str
    effort_editable: bool
    effort_requires_model: bool
    allowed_efforts: tuple[str, ...]
    default_efforts: tuple[str, ...]
    fallback_models: tuple[ModelChoice, ...]
    model_placeholder: str
    effort_placeholder: str
    limitation_note: str


@dataclass(frozen=True)
class ModelCatalog:
    provider: str
    models: tuple[ModelChoice, ...]
    source: CatalogSource
    note: str = ""


_CLAUDE_ALIASES = tuple(
    ModelChoice(alias, alias)
    for alias in ("opus", "sonnet", "haiku", "fable", "best")
)

_GEMINI_ALIASES = tuple(
    ModelChoice(alias, alias)
    for alias in ("auto", "pro", "flash", "flash-lite")
)

PROVIDER_MODEL_SPECS: dict[str, ProviderModelSpec] = {
    "codex": ProviderModelSpec(
        provider="codex",
        model_supported=True,
        effort_supported=True,
        effort_label="_Effort",
        effort_editable=False,
        effort_requires_model=False,
        allowed_efforts=(),
        default_efforts=("low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
        fallback_models=(),
        model_placeholder="Default (or enter model ID)",
        effort_placeholder="Default",
        limitation_note=(
            "Codex applies model and config.model_reasoning_effort at thread/start; "
            "first-turn delivery uses inheritThreadSettings: True (or desktop tools), "
            "so desktop overrides or unsupported model/effort pairs may fall back or be rejected by Codex."
        ),
    ),
    "claude": ProviderModelSpec(
        provider="claude",
        model_supported=True,
        effort_supported=True,
        effort_label="_Effort",
        effort_editable=False,
        effort_requires_model=False,
        allowed_efforts=("low", "medium", "high", "xhigh", "max"),
        default_efforts=("low", "medium", "high", "xhigh", "max"),
        fallback_models=_CLAUDE_ALIASES,
        model_placeholder="Default (alias or full model ID)",
        effort_placeholder="Default",
        limitation_note=(
            "Claude Code has no CLI model-listing command; pick an alias or type any "
            "full model ID. New chats launch in an interactive terminal."
        ),
    ),
    "muse": ProviderModelSpec(
        provider="muse",
        model_supported=True,
        effort_supported=True,
        effort_label="_Effort",
        effort_editable=False,
        effort_requires_model=False,
        allowed_efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
        default_efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
        fallback_models=(),
        model_placeholder="Default (or enter model ID)",
        effort_placeholder="Default",
        limitation_note=(
            "Model listing via muse exec --list-models requires Muse sign-in "
            "(muse login or META_API_KEY); manual model IDs still work. "
            "New chats launch in an interactive terminal."
        ),
    ),
    "antigravity": ProviderModelSpec(
        provider="antigravity",
        model_supported=True,
        effort_supported=True,
        effort_label="_Effort",
        effort_editable=False,
        effort_requires_model=False,
        allowed_efforts=("none", "low", "medium", "high", "xhigh", "max"),
        default_efforts=("none", "low", "medium", "high", "xhigh", "max"),
        fallback_models=(),
        model_placeholder="Default (or enter agy model ID)",
        effort_placeholder="Default",
        limitation_note=(
            "Many agy model IDs already encode an effort tier (e.g. gemini-helium-xhigh); "
            "--effort is passed alongside --model and effective behavior depends on the model. "
            "agy models queries the language server and may take several seconds."
        ),
    ),
    "gemini": ProviderModelSpec(
        provider="gemini",
        model_supported=True,
        effort_supported=False,
        effort_label="_Effort",
        effort_editable=False,
        effort_requires_model=False,
        allowed_efforts=(),
        default_efforts=(),
        fallback_models=_GEMINI_ALIASES,
        model_placeholder="Default (alias or custom modelConfigs alias)",
        effort_placeholder="Not supported via CLI",
        limitation_note=(
            "Google Gemini CLI has no CLI effort/thinking flag; configure thinkingConfig "
            "via modelConfigs.customAliases in settings.json and enter that alias in Model."
        ),
    ),
    "opencode": ProviderModelSpec(
        provider="opencode",
        model_supported=True,
        effort_supported=True,
        effort_label="_Effort / variant",
        effort_editable=True,
        effort_requires_model=True,
        allowed_efforts=(),
        default_efforts=("low", "medium", "high", "xhigh", "max"),
        fallback_models=(),
        model_placeholder="provider/model (optional #variant)",
        effort_placeholder="Optional variant (requires model)",
        limitation_note=(
            "OpenCode uses model-specific variants rather than a fixed effort scale; "
            "selecting a variant requires a provider/model ID."
        ),
    ),
}


def provider_model_spec(provider: str) -> ProviderModelSpec:
    spec = PROVIDER_MODEL_SPECS.get(provider)
    if spec is None:
        raise ValueError("Choose a supported provider")
    return spec


def _clean_token(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    if "\0" in value:
        raise ValueError(f"{label} cannot contain NUL characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{label} cannot contain control characters or newlines")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"{label} cannot contain whitespace")
    if cleaned.startswith("-"):
        raise ValueError(f"{label} cannot start with '-'")
    return cleaned


def parse_opencode_model(model: str, effort: str = "") -> tuple[str, str, str] | None:
    """Parse an OpenCode model/variant pair into (provider_id, model_id, variant)."""
    cleaned_model = _clean_token(model, "Model")
    cleaned_effort = _clean_token(effort, "Effort / variant")
    if not cleaned_model and not cleaned_effort:
        return None
    if cleaned_effort and not cleaned_model:
        raise ValueError("OpenCode Effort / variant requires a provider/model ID")
    if "#" in cleaned_effort:
        raise ValueError("OpenCode variant cannot contain '#'")
    if "#" in cleaned_model:
        if cleaned_effort:
            raise ValueError(
                "Specify the OpenCode variant either after '#' in Model or in Effort / variant, not both"
            )
        base, variant = cleaned_model.split("#", 1)
        if not variant or "#" in variant:
            raise ValueError("OpenCode variant after '#' must be a single non-empty token without '#'")
    else:
        base, variant = cleaned_model, cleaned_effort
    if "/" not in base:
        raise ValueError("OpenCode model must use provider/model format")
    provider_id, model_id = base.split("/", 1)
    if not provider_id or not model_id:
        raise ValueError("OpenCode model must use provider/model format")
    return provider_id, model_id, variant


def opencode_model_ref(model: str, effort: str = "") -> dict[str, str] | None:
    """Build an OpenCode V2 Model.Ref dictionary or None when no model is selected."""
    parsed = parse_opencode_model(model, effort)
    if parsed is None:
        return None
    provider_id, model_id, variant = parsed
    ref = {"providerID": provider_id, "id": model_id}
    if variant:
        ref["variant"] = variant
    return ref


def opencode_cli_model(model: str, effort: str = "") -> str:
    """Build the OpenCode CLI --model value (provider/model or provider/model#variant)."""
    parsed = parse_opencode_model(model, effort)
    if parsed is None:
        return ""
    provider_id, model_id, variant = parsed
    return f"{provider_id}/{model_id}#{variant}" if variant else f"{provider_id}/{model_id}"


def validate_model_and_effort(provider: str, model: str, effort: str) -> tuple[str, str]:
    """Validate and normalize (model, effort) for the given provider."""
    spec = provider_model_spec(provider)
    cleaned_model = _clean_token(model, "Model")
    cleaned_effort = _clean_token(effort, "Effort")
    if provider == "gemini":
        if cleaned_effort:
            raise ValueError(
                "Google Gemini CLI has no CLI effort/thinking flag; configure thinkingConfig "
                "via modelConfigs.customAliases in settings.json and enter that alias in Model."
            )
        return cleaned_model, ""
    if provider == "opencode":
        parsed = parse_opencode_model(model, effort)
        if parsed is None:
            return "", ""
        provider_id, model_id, variant = parsed
        return f"{provider_id}/{model_id}", variant
    if provider in ("claude", "muse", "antigravity"):
        if cleaned_effort:
            cleaned_effort = cleaned_effort.lower()
            if cleaned_effort not in spec.allowed_efforts:
                allowed = ", ".join(spec.allowed_efforts)
                raise ValueError(f"Unsupported {provider} effort '{cleaned_effort}'. Allowed values: {allowed}")
        return cleaned_model, cleaned_effort
    if provider == "codex":
        if cleaned_effort:
            cleaned_effort = cleaned_effort.lower()
        return cleaned_model, cleaned_effort
    return cleaned_model, cleaned_effort


def _short_error(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    detail = " ".join(((result.stderr or "") + " " + (result.stdout or "")).split())
    return detail[:200] if detail else fallback


def _discover_codex_models(config: AppConfig, profile: str, timeout: float) -> ModelCatalog:
    from .codex_creation import CreationServer
    from .targets import codex_home

    home = str(Path(profile).expanduser().resolve() if profile else codex_home().resolve())
    with CreationServer(home, executable=config.codex_path, timeout=timeout) as server:
        result = server.call("model/list", {})
    raw_items = result.get("data", []) if isinstance(result, dict) else []
    defaults: list[ModelChoice] = []
    others: list[ModelChoice] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict) or item.get("hidden") is True:
            continue
        model_id = str(item.get("id") or item.get("model") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        is_default = item.get("isDefault") is True
        label = str(item.get("displayName") or model_id).strip() or model_id
        if is_default and not label.endswith("(default)"):
            label = f"{label} (default)"
        default_effort = str(item.get("defaultReasoningEffort") or "").strip()
        efforts: list[str] = []
        raw_efforts = item.get("supportedReasoningEfforts")
        if isinstance(raw_efforts, (list, tuple)):
            for entry in raw_efforts:
                if not isinstance(entry, dict):
                    continue
                token = str(entry.get("reasoningEffort") or "").strip()
                if token and token not in efforts:
                    efforts.append(token)
        choice = ModelChoice(model_id, label, tuple(efforts), default_effort)
        if is_default:
            defaults.append(choice)
        else:
            others.append(choice)
    ordered = tuple(defaults + others)
    note = "" if ordered else "Codex returned no visible models."
    return ModelCatalog("codex", ordered, "live", note=note)


def _discover_antigravity_models(config: AppConfig, timeout: float) -> ModelCatalog:
    from .antigravity import antigravity_cli_home, discover_antigravity

    spec = PROVIDER_MODEL_SPECS["antigravity"]
    executable = discover_antigravity(config.antigravity_path)
    home = antigravity_cli_home().resolve()
    env = {**os.environ, "ANTIGRAVITY_CLI_HOME": str(home)}
    result = subprocess.run(
        [executable, "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return ModelCatalog(
            "antigravity",
            spec.fallback_models,
            "unavailable",
            note=_short_error(result, "agy models failed."),
        )
    choices: list[ModelChoice] = []
    seen: set[str] = set()
    for line in result.stdout.splitlines():
        if "\t" not in line:
            continue
        raw_id, raw_label = line.split("\t", 1)
        model_id = raw_id.strip()
        if not model_id or model_id in seen or model_id.startswith("-") or any(ch.isspace() for ch in model_id):
            continue
        seen.add(model_id)
        label = raw_label.strip() or model_id
        choices.append(ModelChoice(model_id, label))
    note = "" if choices else "agy models returned no models."
    return ModelCatalog("antigravity", tuple(choices), "live", note=note)


def _discover_opencode_models(config: AppConfig, timeout: float) -> ModelCatalog:
    from .opencode import discover_opencode

    spec = PROVIDER_MODEL_SPECS["opencode"]
    executable = discover_opencode(config.opencode_path)
    result = subprocess.run(
        [executable, "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return ModelCatalog(
            "opencode",
            spec.fallback_models,
            "unavailable",
            note=_short_error(result, "opencode models failed."),
        )
    choices: list[ModelChoice] = []
    seen: set[str] = set()
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or "/" not in line or line.startswith("-") or any(ch.isspace() for ch in line):
            continue
        if line in seen:
            continue
        seen.add(line)
        choices.append(ModelChoice(line, line))
    note = "" if choices else "opencode models returned no models."
    return ModelCatalog("opencode", tuple(choices), "live", note=note)


def _discover_muse_models(config: AppConfig, timeout: float) -> ModelCatalog:
    from .muse import discover_muse

    spec = PROVIDER_MODEL_SPECS["muse"]
    executable = discover_muse(config.muse_path)
    env = {**os.environ, "MUSE_NO_AUTO_UPDATE": "1"}
    result = subprocess.run(
        [executable, "exec", "--list-models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        # Do not forward arbitrary subprocess output or provider credentials.
        combined = ((result.stderr or "") + " " + (result.stdout or "")).lower()
        if any(token in combined for token in ("login", "sign in", "auth", "api_key", "api key", "401", "unauthorized")):
            note = "Muse model listing requires sign-in (muse login or META_API_KEY); enter a model ID manually."
        else:
            note = f"Muse model listing failed (exit {result.returncode}). Check muse login or META_API_KEY, or enter a model ID manually."
        return ModelCatalog("muse", spec.fallback_models, "unavailable", note=note)
    choices: list[ModelChoice] = []
    seen: set[str] = set()
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("-") or line.endswith(":") or any(ch.isspace() for ch in line):
            continue
        if line in seen:
            continue
        seen.add(line)
        choices.append(ModelChoice(line, line))
    note = "" if choices else "Muse returned no models."
    return ModelCatalog("muse", tuple(choices), "live", note=note)


def discover_models(
    provider: str,
    *,
    config: AppConfig | None = None,
    profile: str = "",
    timeout: float = 8.0,
) -> ModelCatalog:
    """Return available models for a provider without raising on discovery failures."""
    spec = provider_model_spec(provider)
    if provider == "claude":
        return ModelCatalog(
            provider,
            spec.fallback_models,
            "static",
            note="Documented Claude Code aliases; enter any full model ID manually.",
        )
    if provider == "gemini":
        return ModelCatalog(
            provider,
            spec.fallback_models,
            "static",
            note="Documented Gemini CLI aliases; enter a custom modelConfigs alias manually if configured.",
        )
    try:
        resolved_config = config if config is not None else AppConfig.load()
        if provider == "codex":
            return _discover_codex_models(resolved_config, profile, timeout)
        if provider == "antigravity":
            return _discover_antigravity_models(resolved_config, timeout)
        if provider == "opencode":
            return _discover_opencode_models(resolved_config, timeout)
        if provider == "muse":
            return _discover_muse_models(resolved_config, timeout)
    except Exception as exc:
        if provider == "muse":
            note = "Muse model listing is unavailable; run muse login or set META_API_KEY, or enter a model ID manually."
        else:
            detail = " ".join(str(exc).split())[:200]
            note = detail or f"Could not list models for {provider}."
        return ModelCatalog(provider, spec.fallback_models, "unavailable", note=note)
    return ModelCatalog(provider, spec.fallback_models, "unavailable", note="Unsupported provider.")


def _tokenize_model_text(text: str) -> list[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split((text or "").lower()) if tok]


def _classify_antigravity_tokens(tokens: list[str]) -> str:
    if not tokens:
        return ""
    has_gemini = "gemini" in tokens
    has_claude_gpt = any(token in _ANTIGRAVITY_CLAUDE_GPT_TOKENS for token in tokens)
    if has_gemini and not has_claude_gpt:
        return "Gemini"
    if has_claude_gpt and not has_gemini:
        return "Claude/GPT"
    return ""


def _normalize_antigravity_quota_group(quota_group: str) -> str:
    cleaned = (quota_group or "").strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    has_gemini = "gemini" in lowered
    has_claude_gpt = "claude" in lowered or "gpt" in lowered
    if has_gemini and not has_claude_gpt:
        return "Gemini"
    if has_claude_gpt and not has_gemini:
        return "Claude/GPT"
    return cleaned


def antigravity_model_quota_group(model_id: str, label: str = "") -> str:
    """Classify an Antigravity model ID (and optional label) into its quota pool."""
    id_tokens = _tokenize_model_text(model_id)
    if id_tokens:
        has_gemini = "gemini" in id_tokens
        has_claude_gpt = any(token in _ANTIGRAVITY_CLAUDE_GPT_TOKENS for token in id_tokens)
        if has_gemini and has_claude_gpt:
            return ""
        if has_gemini:
            return "Gemini"
        if has_claude_gpt:
            return "Claude/GPT"
    return _classify_antigravity_tokens(_tokenize_model_text(label))


def antigravity_model_encodes_effort(model_id: str) -> bool:
    """Return True when an Antigravity model ID ends with an explicit effort suffix."""
    return bool(_EFFORT_SUFFIX_RE.search((model_id or "").strip()))


def filter_antigravity_models(choices: Sequence[ModelChoice], quota_group: str) -> tuple[ModelChoice, ...]:
    """Filter Antigravity model choices to the requested quota pool."""
    normalized = _normalize_antigravity_quota_group(quota_group)
    if not normalized:
        return tuple(choices)
    return tuple(c for c in choices if antigravity_model_quota_group(c.id, c.label) == normalized)


def _effort_rank_from_token(token: str) -> int | None:
    if token in ("none", "minimal"):
        return 0
    if token == "low":
        return 1
    if token == "medium":
        return 2
    if token == "high":
        return 4
    if token in ("xhigh", "max", "ultra"):
        return 5
    return None


def _model_effort_rank(model_id: str, label: str = "") -> int:
    match = _EFFORT_SUFFIX_RE.search((model_id or "").strip())
    if match:
        ranked = _effort_rank_from_token(match.group(1).lower())
        if ranked is not None:
            return ranked
    for text in (model_id, label):
        for token in reversed(_tokenize_model_text(text)):
            ranked = _effort_rank_from_token(token)
            if ranked is not None:
                return ranked
    return 3


def _antigravity_family_rank(choice: ModelChoice) -> int:
    group = antigravity_model_quota_group(choice.id, choice.label)
    id_lower = (choice.id or "").lower()
    label_lower = (choice.label or "").lower()
    tokens = set(_tokenize_model_text(id_lower)) | set(_tokenize_model_text(label_lower))
    if group == "Gemini":
        if "flash-lite" in id_lower or "flash-lite" in label_lower or (tokens & _GEMINI_LITE_TOKENS):
            return 0
        if tokens & _GEMINI_FAST_TOKENS:
            return 1
        if "carbon" in tokens:
            return 2
        if tokens & _GEMINI_PRO_TOKENS:
            return 3
        if tokens & _GEMINI_ULTRA_TOKENS:
            return 4
        return 3
    if group == "Claude/GPT":
        if "haiku" in tokens:
            return 0
        if "sonnet" in tokens:
            return 1
        if "opus" in tokens:
            return 4
        if tokens & _CLAUDE_GPT_LITE_TOKENS:
            return 2
        return 3
    return 3


def _generic_tier_rank_for_tokens(raw_lower: str, tokens: set[str]) -> int | None:
    if "nano" in tokens:
        return 0
    if "codex-max" in raw_lower or (tokens & _HEAVY_TIER_TOKENS):
        return 3
    if tokens & _CHEAP_TIER_TOKENS:
        return 1
    return None


def _generic_tier_rank(choice: ModelChoice) -> int:
    id_lower = (choice.id or "").lower()
    id_rank = _generic_tier_rank_for_tokens(id_lower, set(_tokenize_model_text(id_lower)))
    if id_rank is not None:
        return id_rank
    label_lower = (choice.label or "").lower()
    label_rank = _generic_tier_rank_for_tokens(label_lower, set(_tokenize_model_text(label_lower)))
    return label_rank if label_rank is not None else 2


def cheapest_ping_model(
    provider: str,
    choices: Sequence[ModelChoice] = (),
    *,
    quota_group: str = "",
) -> str:
    """Select the cheapest suitable model ID for a headless quota ping."""
    if provider == "claude":
        for choice in choices:
            if choice.id.strip().lower() == "haiku":
                return choice.id
        haiku_candidates = [
            (idx, choice)
            for idx, choice in enumerate(choices)
            if "haiku" in _tokenize_model_text(choice.id) or "haiku" in _tokenize_model_text(choice.label)
        ]
        if haiku_candidates:
            _, winner = min(
                haiku_candidates,
                key=lambda item: (_model_effort_rank(item[1].id, item[1].label), item[0]),
            )
            return winner.id
        return STATIC_CHEAPEST_PING_MODELS["claude"]

    if provider == "gemini":
        gemini_candidates: list[tuple[int, int, int, ModelChoice]] = []
        for idx, choice in enumerate(choices):
            id_norm = choice.id.strip().lower()
            label_norm = (choice.label or "").lower()
            tokens = set(_tokenize_model_text(id_norm)) | set(_tokenize_model_text(label_norm))
            if id_norm == "flash-lite":
                rank = 0
            elif "flash-lite" in id_norm or "flash-lite" in label_norm or ("flash" in tokens and "lite" in tokens):
                rank = 1
            elif id_norm == "flash":
                rank = 2
            elif "flash" in tokens:
                rank = 3
            else:
                continue
            gemini_candidates.append((rank, _model_effort_rank(choice.id, choice.label), idx, choice))
        if gemini_candidates:
            return min(gemini_candidates, key=lambda item: item[:3])[3].id
        return STATIC_CHEAPEST_PING_MODELS["gemini"]

    if provider == "antigravity":
        candidates = filter_antigravity_models(choices, quota_group)
        if not candidates:
            return ""
        _, winner = min(
            enumerate(candidates),
            key=lambda item: (
                _antigravity_family_rank(item[1]),
                _model_effort_rank(item[1].id, item[1].label),
                item[0],
            ),
        )
        return winner.id

    if provider in ("codex", "muse"):
        if not choices:
            return ""
        _, winner = min(
            enumerate(choices),
            key=lambda item: (
                _generic_tier_rank(item[1]),
                1 if "(default)" in (item[1].label or "").lower() else 0,
                item[0],
            ),
        )
        return winner.id

    if provider == "opencode":
        return ""

    return ""


def cheapest_ping_effort(
    provider: str,
    model_id: str = "",
    choice: ModelChoice | None = None,
) -> str:
    """Return the lowest-cost reasoning effort for a headless quota ping."""
    if provider in ("gemini", "opencode"):
        return ""
    if provider == "muse":
        return "none"
    if provider == "antigravity":
        return "" if antigravity_model_encodes_effort(model_id) else "low"
    if provider == "codex":
        if choice is not None and choice.efforts:
            available = {entry.strip().lower() for entry in choice.efforts if entry and entry.strip()}
            for tier in _EFFORT_ORDER:
                if tier in available:
                    return tier
            for entry in choice.efforts:
                cleaned = entry.strip()
                if cleaned:
                    return cleaned
        return "low"
    if provider == "claude":
        return "low"
    return ""
