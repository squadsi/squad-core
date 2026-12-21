"""
eval/models.py — registry of Bedrock model candidates for the bake-off.

Each entry is a model Squad might use for some pipeline stage. The
runner invokes every applicable model in this registry against every
fixture; operators rate the outputs.

Filter by `candidate_for` to pick which models run for which task_type.
e.g. tiny Gemma 3 4B is only reasonable for classification / routing /
metadata, not for spec_generation or full analysis.

All IDs verified via `aws bedrock list-foundation-models` +
`aws bedrock list-inference-profiles` on 2026-04-24 against the
Acme Media (000000000000) account, region us-east-1.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

TaskType = Literal[
    "spec_generation",
    "analysis",
    "planning",
    "execution",
    "exploration",
    "classification",
    "metadata",
    "routing",
    "validation",
    "escalation",
]


@dataclass
class ModelEntry:
    model_id: str                      # Bedrock inference profile or foundation model id
    display_name: str                  # Human-friendly label (shown in UI)
    provider: str                      # anthropic | moonshotai | qwen | zai | google | deepseek
    params_label: str                  # "7B", "70B", etc. or size qualifier
    supports_thinking: bool = False    # Kimi Thinking / DeepSeek R1 etc.
    supports_tools: bool = True        # Tool use support (most do; Gemma-small doesn't)
    candidate_for: tuple[TaskType, ...] = field(default_factory=tuple)
    notes: str = ""


REGISTRY: tuple[ModelEntry, ...] = (
    # ── Anthropic Claude family ────────────────────────────────────
    ModelEntry(
        model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
        display_name="Claude Haiku 4.5",
        provider="anthropic",
        params_label="small",
        candidate_for=("classification", "metadata", "routing", "validation"),
    ),
    ModelEntry(
        model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        display_name="Claude Sonnet 4.5",
        provider="anthropic",
        params_label="mid",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "exploration", "escalation", "classification", "routing",
            "metadata", "validation",
        ),
    ),
    ModelEntry(
        model_id="us.anthropic.claude-sonnet-4-6",
        display_name="Claude Sonnet 4.6",
        provider="anthropic",
        params_label="mid",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "exploration", "escalation", "classification", "routing",
            "metadata", "validation",
        ),
    ),
    ModelEntry(
        model_id="us.anthropic.claude-opus-4-5-20251101-v1:0",
        display_name="Claude Opus 4.5",
        provider="anthropic",
        params_label="large",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "escalation", "classification", "routing", "metadata", "validation",
        ),
        notes="expensive; reserve for tough fixtures",
    ),
    ModelEntry(
        model_id="us.anthropic.claude-opus-4-7",
        display_name="Claude Opus 4.7",
        provider="anthropic",
        params_label="large",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "escalation", "classification", "routing", "metadata", "validation",
        ),
        notes="flagship — top-end reference",
    ),

    # ── Moonshot AI (Kimi) ─────────────────────────────────────────
    ModelEntry(
        model_id="moonshotai.kimi-k2.5",
        display_name="Kimi K2.5",
        provider="moonshotai",
        params_label="mid",
        supports_tools=False,
        candidate_for=(
            "spec_generation", "classification", "routing",
        ),
        notes="NO tool calling via Bedrock litellm bridge — single-shot stages only",
    ),
    ModelEntry(
        model_id="moonshot.kimi-k2-thinking",
        display_name="Kimi K2 Thinking",
        provider="moonshotai",
        params_label="mid",
        supports_thinking=True,
        supports_tools=False,
        candidate_for=("spec_generation", "escalation"),
        notes="deep chain-of-thought; NO tool calling via Bedrock litellm bridge — use for single-shot stages only",
    ),

    # ── Qwen family ────────────────────────────────────────────────
    ModelEntry(
        model_id="qwen.qwen3-32b-v1:0",
        display_name="Qwen3 32B (dense)",
        provider="qwen",
        params_label="32B",
        candidate_for=("analysis", "planning", "classification", "routing", "validation"),
    ),
    ModelEntry(
        model_id="qwen.qwen3-coder-30b-a3b-v1:0",
        display_name="Qwen3 Coder 30B",
        provider="qwen",
        params_label="30B",
        candidate_for=("analysis", "planning", "execution", "classification", "routing"),
        notes="coding-specialized",
    ),
    ModelEntry(
        model_id="qwen.qwen3-coder-next",
        display_name="Qwen3 Coder Next",
        provider="qwen",
        params_label="next-gen",
        candidate_for=("analysis", "planning", "execution", "classification", "routing"),
        notes="coding-specialized, latest",
    ),
    ModelEntry(
        model_id="qwen.qwen3-next-80b-a3b",
        display_name="Qwen3 Next 80B",
        provider="qwen",
        params_label="80B",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "escalation", "classification", "routing",
        ),
    ),
    ModelEntry(
        model_id="qwen.qwen3-vl-235b-a22b",
        display_name="Qwen3 VL 235B",
        provider="qwen",
        params_label="235B",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "escalation", "classification", "routing",
        ),
        notes="flagship; multimodal-capable but we use text-only",
    ),

    # ── Z.AI (GLM) ─────────────────────────────────────────────────
    ModelEntry(
        model_id="zai.glm-4.7",
        display_name="GLM 4.7",
        provider="zai",
        params_label="mid",
        candidate_for=(
            "analysis", "planning", "exploration",
            "classification", "metadata", "routing", "validation",
        ),
    ),
    ModelEntry(
        model_id="zai.glm-4.7-flash",
        display_name="GLM 4.7 Flash",
        provider="zai",
        params_label="small",
        candidate_for=("classification", "metadata", "routing", "validation"),
        notes="fastest GLM tier",
    ),
    ModelEntry(
        model_id="zai.glm-5",
        display_name="GLM 5",
        provider="zai",
        params_label="mid",
        candidate_for=(
            "spec_generation", "analysis", "planning",
            "exploration", "escalation", "classification", "routing",
            "metadata", "validation",
        ),
    ),

    # ── Google Gemma ───────────────────────────────────────────────
    ModelEntry(
        model_id="google.gemma-3-4b-it",
        display_name="Gemma 3 4B IT",
        provider="google",
        params_label="4B",
        supports_tools=False,
        candidate_for=("classification", "metadata", "routing", "validation"),
        notes="tiny & fast; NO tool calls",
    ),
    ModelEntry(
        model_id="google.gemma-3-12b-it",
        display_name="Gemma 3 12B IT",
        provider="google",
        params_label="12B",
        supports_tools=False,
        candidate_for=("classification", "metadata", "routing", "validation"),
    ),
    ModelEntry(
        model_id="google.gemma-3-27b-it",
        display_name="Gemma 3 27B",
        provider="google",
        params_label="27B",
        supports_tools=False,
        candidate_for=("classification", "exploration", "validation"),
        notes="No tool calling — single-shot only",
    ),

    # ── DeepSeek ───────────────────────────────────────────────────
    ModelEntry(
        model_id="deepseek.v3.2",
        display_name="DeepSeek V3.2",
        provider="deepseek",
        params_label="large",
        candidate_for=(
            "spec_generation", "analysis", "planning", "execution",
            "escalation", "exploration",
        ),
    ),
)


def for_task(task_type: TaskType, *, only_ids: list[str] | None = None) -> list[ModelEntry]:
    """Return all models for any task_type — every model is a candidate for every stage.
    The operator decides which to run, not the code."""
    candidates = list(REGISTRY)
    if only_ids:
        whitelist = set(only_ids)
        candidates = [m for m in candidates if m.model_id in whitelist]
    return candidates


def all_models() -> list[ModelEntry]:
    return list(REGISTRY)


def get(model_id: str) -> ModelEntry | None:
    for m in REGISTRY:
        if m.model_id == model_id:
            return m
    return None
