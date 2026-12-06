"""Vision check: does a stock photo actually fit the story it illustrates?

Stock pictures were ranked only from their Pexels alt text, so a "VOTE" sticker
on a US ballot could illustrate a German party congress. This module shows the
downscaled pictures themselves to a vision model, one call per chapter or
presenter block judging all candidates at once, and returns a fit verdict with a
reason for each. It never stops the pipeline: errors, dry-run and a disabled
switch all mean "no verdict", and callers keep their previous choice.

Profile switch (``imagegen.vision_check``)::

    vision_check:
      enabled: true
      provider: copilot_cli  # copilot_cli | anthropic | openai; default settings.llm_provider
      model: claude-sonnet-5.5  # optional, default: the provider's configured model
      max_candidates: 4  # pictures judged per call
"""

from __future__ import annotations

import io
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

TEMPLATE_NAME = "image_relevance.md"
MAX_IMAGE_PX = 768
_FALLBACK_SYSTEM_PROMPT = (
    "You judge whether candidate photographs fit a news story. Reject wrong "
    "country cues, wrong event types, prominent readable text or logos and unrelated "
    'scenes. Answer JSON only: {"verdicts": [{"image": 1, "fit": true, "reason": "..."}]}'
)


@dataclass
class VisionCheckConfig:
    enabled: bool = False
    provider: str | None = None
    model: str | None = None
    max_candidates: int = 4
    prompt_namespace: str | None = None

    @classmethod
    def from_profile(cls, imagegen_cfg: dict | None, prompt_namespace: str | None = None):
        raw = (imagegen_cfg or {}).get("vision_check") or {}
        if not isinstance(raw, dict):
            raw = {"enabled": bool(raw)}
        return cls(
            enabled=bool(raw.get("enabled", False)),
            provider=raw.get("provider") or None,
            model=raw.get("model") or None,
            max_candidates=max(1, int(raw.get("max_candidates", 4) or 4)),
            prompt_namespace=prompt_namespace,
        )


@dataclass
class Verdict:
    fit: bool
    reason: str


@dataclass
class JudgeResult:
    """Verdicts by candidate key; empty when the check did not run or failed."""

    verdicts: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    model: str | None = None
    error: str | None = None

    def is_rejected(self, key) -> bool:
        verdict = self.verdicts.get(key)
        return verdict is not None and not verdict.fit


def prepare_image(data: bytes, max_px: int = MAX_IMAGE_PX) -> bytes:
    """Downscale to *max_px* on the long side and re-encode as JPEG (saves tokens)."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGB")
        image.thumbnail((max_px, max_px))
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=80)
        return out.getvalue()


def chapter_context(chapter, extra: str | None = None, max_chars: int = 600) -> str:
    """Title plus a short summary of the chapter narration (and an optional beat text)."""
    parts = [f"Title: {chapter.title}"]
    headline = getattr(chapter, "display_headline", None)
    if headline and headline != chapter.title:
        parts.append(f"Headline: {headline}")
    summary = getattr(chapter, "display_summary", None)
    if summary:
        parts.append(f"Summary: {summary}")
    narration = getattr(getattr(chapter, "narration", None), "text", "") or ""
    if narration:
        parts.append(f"Narration (start): {narration[:max_chars]}")
    if extra:
        parts.append(f"This picture illustrates: {extra[:max_chars]}")
    return "\n".join(parts)


def _system_prompt(namespace: str | None, session=None) -> str:
    try:
        from btcedu.core.prompt_registry import PromptRegistry

        registry = PromptRegistry(session)
        path = registry.resolve_template_path(TEMPLATE_NAME, profile=namespace)
        if path.exists():
            _meta, body = registry.load_template(path)
            return body.strip()
    except Exception as exc:  # noqa: BLE001 - a missing template must not stop imagegen
        logger.warning("Vision check template unavailable (%s); using built-in prompt", exc)
    return _FALLBACK_SYSTEM_PROMPT


def _parse_verdicts(text: str, count: int) -> list[Verdict | None]:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        raise ValueError(f"no JSON in vision answer: {text[:200]!r}")
    data = json.loads(match.group(0))
    verdicts: list[Verdict | None] = [None] * count
    for item in data.get("verdicts") or []:
        try:
            index = int(item.get("image")) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= index < count:
            fit = item.get("fit")
            if isinstance(fit, str):
                fit = fit.strip().lower() in {"true", "yes", "1"}
            verdicts[index] = Verdict(bool(fit), str(item.get("reason") or "").strip())
    return verdicts


def judge_candidates(
    candidates: list[tuple[object, bytes | Path]],
    context: str,
    settings,
    config: VisionCheckConfig,
    session=None,
) -> JudgeResult:
    """Judge (key, image bytes or path) candidates against *context* in one call.

    Fails open: any error is logged and returned as ``error`` with no verdicts.
    """
    if not config.enabled or not candidates:
        return JudgeResult(error="disabled" if not config.enabled else "no candidates")
    if getattr(settings, "dry_run", False):
        return JudgeResult(error="dry_run")
    candidates = candidates[: config.max_candidates]
    try:
        from btcedu.services.claude_service import call_claude_vision

        images = [
            prepare_image(src.read_bytes() if isinstance(src, Path) else src)
            for _key, src in candidates
        ]
        user_message = (
            f"## Story\n{context}\n\n"
            f"## Task\nJudge each of the {len(images)} images above for this story."
        )
        response = call_claude_vision(
            _system_prompt(config.prompt_namespace, session),
            user_message,
            images,
            settings,
            max_tokens=1024,
            model_override=config.model,
            provider_override=config.provider,
        )
        parsed = _parse_verdicts(response.text, len(images))
    except Exception as exc:  # noqa: BLE001 - fail open, never stop the pipeline
        logger.warning("Vision relevance check failed, keeping previous choice: %s", exc)
        return JudgeResult(error=f"{type(exc).__name__}: {exc}"[:300])
    verdicts = {
        key: verdict for (key, _src), verdict in zip(candidates, parsed) if verdict is not None
    }
    return JudgeResult(verdicts=verdicts, cost_usd=response.cost_usd, model=response.model)
