"""Independent second-opinion QA and factual quality gate for the target script.

After the adapt stage produces the final Turkish narration, this module runs a
restricted, independent quality gate:

1. Deterministic translation QA (zero cost) runs first.
2. A *standard* independent model (different from the producer) critiques the
   target fassung against the German source, story structure, glossary and the
   deterministic findings, returning **structured findings only**.
3. High-risk findings escalate to a stronger model for a second opinion.
4. All findings are merged/deduped into a single ``QualityGateDocument`` whose
   decision (GREEN/YELLOW/RED) gates the pipeline.

Unlike the previous advisory critique, RED blocks the pipeline and GREEN records
the SHA-256 of the exact narration consumed downstream.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session

from btcedu.config import Settings
from btcedu.core.prompt_registry import PromptRegistry
from btcedu.models.episode import (
    Episode,
    EpisodeStatus,
    PipelineRun,
    PipelineStage,
    RunStatus,
)
from btcedu.models.qa_schema import (
    QAFinding,
    QAFindingEvent,
    QAModelCall,
    QualityGateDocument,
    QualityGateSummary,
)
from btcedu.services.claude_service import (
    ClaudeResponse,
    _extract_json_object,
    call_claude,
    effective_model,
)

logger = logging.getLogger(__name__)

QUALITY_GATE_ARTIFACT = "translation_quality_gate.json"

# Escalation triggers the profile may enable.
ESCALATION_TRIGGERS = frozenset(
    {
        "suspected_hallucination",
        "missing_story",
        "casualty_claim",
        "legal_claim",
        "unresolved_transcript",
        "contradictory_findings",
    }
)

# Categories the independent model may emit (kept broad but enumerated in prompt).
_LLM_CATEGORIES = frozenset(
    {
        "hallucination",
        "invented_fact",
        "missing_story",
        "meaning_error",
        "casualty_claim",
        "legal_claim",
        "number_error",
        "name_error",
        "neutralization_gap",
        "register",
        "fluency",
        "other",
    }
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class QaReviewResult:
    """Result of an independent QA quality gate evaluation."""

    episode_id: str
    json_path: str
    markdown_path: str
    model: str
    overall_score: float | None = None
    issue_count: int = 0
    gate_path: str = ""
    decision: str = ""
    blocked: bool = False
    deterministic_status: str = ""
    critical_count: int = 0
    major_count: int = 0
    minor_count: int = 0
    generation: int = 0
    escalated: bool = False
    narration_sha256: str | None = None
    reasons: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    skipped: bool = False
    reason: str = ""


def _split_prompt(template_body: str) -> tuple[str, str]:
    """Split rendered template into system prompt and user message at '# Input'."""
    marker = "# Input"
    idx = template_body.find(marker)
    if idx == -1:
        return ("", template_body)
    return (template_body[:idx].strip(), template_body[idx:].strip())


def _qa_paths(settings: Settings, episode_id: str) -> tuple[Path, Path, Path]:
    base = Path(settings.outputs_dir) / episode_id
    json_path = base / "qa_review.json"
    md_path = base / "qa_review.md"
    prov_path = base / "provenance" / "qa_provenance.json"
    return json_path, md_path, prov_path


def load_qa_review(settings: Settings, episode_id: str) -> dict | None:
    """Return the persisted legacy QA review dict for an episode, or None.

    Kept for backward compatibility: old ``qa_review.json`` files load as-is.
    New pipelines should prefer :func:`load_quality_gate`.
    """
    json_path, _, _ = _qa_paths(settings, episode_id)
    if not json_path.exists():
        return None
    try:
        return json.loads(json_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def load_quality_gate(
    settings: Settings,
    episode_id: str,
    *,
    strict: bool = False,
) -> dict | None:
    """Return the validated merged quality gate document, or None if absent."""
    path = Path(settings.outputs_dir) / episode_id / QUALITY_GATE_ARTIFACT
    if not path.exists():
        return None
    try:
        document = QualityGateDocument.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if strict:
            return None
        # Fall back to the raw JSON so a slightly-out-of-schema legacy gate still
        # loads for display rather than vanishing.
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
    return document.model_dump(mode="json")


def _render_markdown(data: dict, model: str) -> str:
    """Render the structured QA dict as a human-readable Markdown report."""
    lines: list[str] = []
    score = data.get("overall_score")
    score_str = f"{score}/10" if isinstance(score, (int, float)) else "—"
    lines.append(f"# QA-Zweitmeinung (Modell: {model})\n")
    lines.append(f"**Gesamtscore: {score_str}**\n")
    if data.get("summary"):
        lines.append(f"{data['summary']}\n")

    top_fixes = data.get("top_fixes") or []
    if top_fixes:
        lines.append("## Wichtigste Korrekturen\n")
        for fix in top_fixes:
            lines.append(f"- {fix}")
        lines.append("")

    missing = data.get("missing_content") or []
    if missing:
        lines.append("## Fehlende Inhalte\n")
        for m in missing:
            lines.append(f"- {m}")
        lines.append("")

    halluc = data.get("hallucinations") or []
    if halluc:
        lines.append("## Halluzinationen / erfundene Fakten\n")
        for h in halluc:
            lines.append(f"- {h}")
        lines.append("")

    neut = data.get("neutralization_gaps") or []
    if neut:
        lines.append("## Neutralisierungslücken\n")
        for n in neut:
            lines.append(f"- {n}")
        lines.append("")

    stories = data.get("stories") or []
    if stories:
        lines.append("## Bewertung pro Abschnitt\n")
        for st in stories:
            title = st.get("title", "?")
            s = st.get("score")
            s_str = f"{s}/10" if isinstance(s, (int, float)) else "—"
            lines.append(f"### {title}: {s_str}\n")
            for issue in st.get("issues") or []:
                lines.append(f"- {issue}")
            lines.append("")

    return "\n".join(lines).strip() + "\n"


def _count_issues(data: dict) -> int:
    count = 0
    for key in ("missing_content", "hallucinations", "neutralization_gaps"):
        count += len(data.get(key) or [])
    for st in data.get("stories") or []:
        count += len(st.get("issues") or [])
    return count


def format_qa_feedback(
    settings: Settings,
    episode_id: str,
    *,
    max_story_issues: int = 2,
) -> str | None:
    """Format the latest QA critique as an actionable correction block.

    Reads ``qa_review.json`` (written by a prior pipeline pass) and turns the
    critical findings into a compact German instruction block that can be
    injected into the ``{{ reviewer_feedback }}`` placeholder of the translate
    and adapt prompts. This closes the loop: the QA second opinion from the
    previous run becomes correction guidance for the re-run.

    Returns ``None`` when no QA report exists or it contains nothing
    actionable.
    """
    data = load_qa_review(settings, episode_id)
    if not data:
        return None

    model = data.get("model") or getattr(settings, "qa_model", "")
    score = data.get("overall_score")
    score_str = f"{score}/10" if isinstance(score, (int, float)) else "—"

    sections: list[str] = []

    top_fixes = [str(x).strip() for x in (data.get("top_fixes") or []) if str(x).strip()]
    if top_fixes:
        sections.append("WICHTIGSTE KORREKTUREN:\n" + "\n".join(f"- {x}" for x in top_fixes))

    halluc = [str(x).strip() for x in (data.get("hallucinations") or []) if str(x).strip()]
    if halluc:
        sections.append(
            "ERFUNDENE FAKTEN (entfernen oder vorsichtig neutralisieren, "
            "niemals eigene Fakten ergänzen):\n" + "\n".join(f"- {x}" for x in halluc)
        )

    missing = [str(x).strip() for x in (data.get("missing_content") or []) if str(x).strip()]
    if missing:
        sections.append(
            "FEHLENDE INHALTE (müssen wenigstens zusammengefasst enthalten sein):\n"
            + "\n".join(f"- {x}" for x in missing)
        )

    neut = [str(x).strip() for x in (data.get("neutralization_gaps") or []) if str(x).strip()]
    if neut:
        sections.append(
            "NEUTRALISIERUNG (entfernen: Moderatorennamen, Sendungsname, "
            "Verabschiedung, Programmhinweise):\n" + "\n".join(f"- {x}" for x in neut)
        )

    story_lines: list[str] = []
    for st in data.get("stories") or []:
        issues = [str(x).strip() for x in (st.get("issues") or []) if str(x).strip()]
        if not issues:
            continue
        title = str(st.get("title", "?")).strip() or "?"
        for issue in issues[:max_story_issues]:
            story_lines.append(f"- [{title}] {issue}")
    if story_lines:
        sections.append("WEITERE HINWEISE PRO ABSCHNITT:\n" + "\n".join(story_lines))

    if not sections:
        return None

    header = (
        f"## QA-Zweitmeinung des vorherigen Laufs (Modell: {model}, Score: {score_str})\n"
        "Ein unabhängiges Modell hat die vorherige Fassung geprüft. Korrigiere gezielt "
        "die unten genannten Punkte. Ändere Passagen, die nicht bemängelt wurden, nicht. "
        "Erfinde keine Fakten und übernimm diesen Hinweistext nicht wörtlich in die Ausgabe."
    )
    return header + "\n\n" + "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Phase 7 — merged quality gate
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _gate_path(settings: Settings, episode_id: str) -> Path:
    return Path(settings.outputs_dir) / episode_id / QUALITY_GATE_ARTIFACT


@contextlib.contextmanager
def _quality_gate_lock(path: Path) -> Iterator[None]:
    """Serialize generation and manual mutation of one episode's quality gate."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace a text artifact atomically without exposing partial JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            temp_path = Path(handle.name)
        os.replace(temp_path, path)
        temp_path = None
        parent_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _default_qa_config(settings: Settings) -> dict:
    provider = getattr(settings, "llm_provider", "anthropic")
    model = getattr(settings, "qa_model", "") or getattr(settings, "claude_model", "")
    return {
        "enabled": bool(getattr(settings, "qa_review_enabled", False)),
        "deterministic_checks": True,
        "standard": {"provider": provider, "model": model},
        "escalation": {
            "enabled": False,
            "provider": provider,
            "model": model,
            "trigger_on": [],
        },
        "quality_gate": {
            "max_automatic_retries": 2,
            # Repairs of findings an adjudicator upheld have their own budget, so
            # routine YELLOW repairs can never use up the fix for a confirmed error.
            "max_adjudication_repairs": 2,
            "block_on_critical": True,
            "block_on_missing_story": True,
            "block_on_unresolved_transcript": True,
            "max_minor_findings": 5,
        },
        # Optional LLM adjudication of a non-green gate. When enabled the pipeline
        # asks an independent model to decide, per open finding, whether the gate
        # should still block. ``block_on_hold`` controls whether a "hold" verdict
        # (or an adjudication failure) still blocks: False = fully automatic
        # (never halts), True = only auto-continue on an explicit "approve".
        "gate_adjudication": {
            "enabled": False,
            "provider": provider,
            "model": model,
            "block_on_hold": True,
        },
    }


def resolve_qa_config(settings: Settings, episode: Episode) -> dict:
    """Merge the profile ``stage_config.qa`` over safe defaults.

    Model/provider names live entirely in configuration — never hardcoded in
    business logic. Missing keys fall back to the defaults derived from
    ``settings``.
    """
    config = _default_qa_config(settings)
    profile_qa: dict = {}
    try:
        from btcedu.profiles import get_registry

        name = getattr(episode, "content_profile", None)
        if name:
            stage_config = get_registry(settings).get(name).stage_config
            profile_qa = stage_config.get("qa", {}) or {}
            translation_qa = stage_config.get("translation_qa", {}) or {}
            if translation_qa.get("enabled") is False:
                config["deterministic_checks"] = False
    except Exception:  # noqa: BLE001
        profile_qa = {}
    if "enabled" in profile_qa:
        config["enabled"] = bool(profile_qa["enabled"])
    if "deterministic_checks" in profile_qa:
        config["deterministic_checks"] = bool(profile_qa["deterministic_checks"])
    for key in ("standard", "escalation", "quality_gate", "gate_adjudication"):
        override = profile_qa.get(key)
        if isinstance(override, dict):
            config[key] = {**config[key], **override}
    return config


def _cumulative_cost(session: Session, episode: Episode) -> float:
    return float(
        session.query(func.coalesce(func.sum(PipelineRun.estimated_cost_usd), 0.0))
        .filter(PipelineRun.episode_id == episode.id)
        .scalar()
        or 0.0
    )


def _cost_exceeded(session: Session, episode: Episode, settings: Settings) -> bool:
    return _cumulative_cost(session, episode) >= float(
        getattr(settings, "max_episode_cost_usd", 15.0)
    )


def _downstream_narration(settings: Settings, episode_id: str) -> tuple[Path | None, str]:
    """Return the (path, text) of the exact narration the next stage consumes.

    Mirrors the input-selection logic in ``chapterizer.chapterize_script`` so the
    gate hashes precisely what chapterization will read.
    """
    base = Path(settings.outputs_dir) / episode_id
    stories_translated = base / "stories_translated.json"
    adapted = base / "script.adapted.tr.md"
    reviewed_adapted = base / "review" / "script.adapted.reviewed.tr.md"
    stories_reviewed = base / "review" / "stories_translated.reviewed.json"
    use_story_mode = stories_translated.exists() and not adapted.exists()
    if use_story_mode:
        path: Path | None = stories_reviewed if stories_reviewed.exists() else stories_translated
    elif adapted.exists():
        path = reviewed_adapted if reviewed_adapted.exists() else adapted
    else:
        transcript = Path(settings.transcripts_dir) / episode_id / "transcript.tr.txt"
        path = transcript if transcript.exists() else None
    if path is None or not path.exists():
        return None, ""
    return path, path.read_text(encoding="utf-8")


def _extract_story_narration(path: Path) -> str:
    """Ordered spoken narration from a ``stories_*.json`` file.

    Uses the adapted Turkish text when present, else the translated Turkish
    text, concatenated in story order. Never the raw JSON — that also carries
    the German source and structural keys, which are not narration. Mirrors the
    ``adapted_text`` assembled in ``adapter.py`` so the canonical narrative is
    identical regardless of which artifact carries it.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    parts: list[str] = []
    for story in data.get("stories") or []:
        text = story.get("text_adapted_tr") or story.get("text_tr") or ""
        if text and text.strip():
            parts.append(text.strip())
    return "\n\n".join(parts)


def canonical_narration(settings: Settings, episode_id: str) -> tuple[Path | None, str]:
    """Return (path, canonical spoken narration text) downstream must preserve.

    Single source of truth for the *approved narrative*: QA hashes it
    (:func:`narration_sha256`) and chapterization locks its composed chapters
    against it. For story mode the ordered ``text_adapted_tr``/``text_tr`` is
    extracted; for adapted/transcript mode the file text is used verbatim (so
    those hashes are byte-identical to the legacy behaviour).
    """
    path, raw = _downstream_narration(settings, episode_id)
    if path is None:
        return None, ""
    if path.suffix == ".json":
        return path, _extract_story_narration(path)
    return path, raw


def narration_sha256(settings: Settings, episode_id: str) -> str | None:
    """SHA-256 of the current canonical downstream narration, or None."""
    _, text = canonical_narration(settings, episode_id)
    if not text.strip():
        return None
    return _sha256_text(text)


def _load_story_structure(settings: Settings, episode_id: str) -> list[dict]:
    base = Path(settings.outputs_dir) / episode_id
    for name in ("stories_adapted.json", "stories_translated.json", "stories.json"):
        path = base / name
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        structure = []
        for story in data.get("stories") or []:
            structure.append(
                {
                    "story_id": story.get("story_id"),
                    "headline_de": story.get("headline_de"),
                    "source_text": (story.get("source_text") or story.get("text_de") or "")[:1200],
                    "target_text": (story.get("text_adapted_tr") or story.get("text_tr") or "")[
                        :1200
                    ],
                    "source_segment_ids": story.get("source_segment_ids") or [],
                    "is_lead_story": bool(story.get("is_lead_story", False)),
                }
            )
        return structure
    return []


def _unaired_segment_ids(settings: Settings, episode_id: str) -> set[str]:
    """Segments that only feed the source's own intro/outro, which is never narrated."""
    from btcedu.core.story_ranking import _is_meta

    path = Path(settings.outputs_dir) / episode_id / "stories.json"
    try:
        stories = json.loads(path.read_text(encoding="utf-8")).get("stories") or []
    except (OSError, ValueError, AttributeError):
        return set()
    aired: set[str] = set()
    unaired: set[str] = set()
    for story in stories:
        if isinstance(story, dict):
            ids = story.get("source_segment_ids") or []
            (unaired if _is_meta(story) else aired).update(ids)
    return unaired - aired


def _load_transcript_unresolved(settings: Settings, episode_id: str) -> list[dict]:
    try:
        from btcedu.core.transcript_qa import load_transcript_qa

        document = load_transcript_qa(settings, episode_id)
    except Exception:  # noqa: BLE001
        document = None
    if not document:
        return []
    unaired = _unaired_segment_ids(settings, episode_id)
    unresolved = []
    for finding in document.get("findings") or []:
        segment_ids = finding.get("segment_ids") or []
        if segment_ids and set(segment_ids) <= unaired:
            logger.info(
                "Transcript issue in %s only affects the unaired intro/outro (%s)",
                episode_id,
                ", ".join(segment_ids),
            )
            continue
        if finding.get("blocking") or finding.get("severity") in ("critical", "major"):
            unresolved.append(
                {
                    "category": finding.get("category"),
                    "severity": finding.get("severity"),
                    "blocking": bool(finding.get("blocking")),
                    "segment_ids": finding.get("segment_ids") or [],
                    "message": finding.get("message") or "",
                }
            )
    return unresolved


def _category_bucket(category: str) -> str:
    c = (category or "").lower()
    if "cost" in c:
        return "cost"
    if "transcript" in c or "unresolved_transcript" in c:
        return "transcript"
    if "legal" in c:
        return "legal"
    if any(k in c for k in ("casualty", "injury")):
        return "casualty"
    if any(
        k in c
        for k in (
            "missing_story",
            "missing_main",
            "duplicate_story",
            "unknown_story",
            "order_mismatch",
        )
    ):
        return "story"
    if any(k in c for k in ("hallucinat", "invented", "unexpected_")):
        return "hallucination"
    if any(
        k in c
        for k in (
            "date",
            "time",
            "percent",
            "money",
            "temperature",
            "score",
            "number",
            "age",
            "year",
            "duration",
            "numeric_role",
        )
    ):
        return "number"
    if any(k in c for k in ("entity", "name", "protected_term")):
        return "entity"
    if any(
        k in c
        for k in ("neutral", "moderator", "anchor", "register", "fluency", "chronology", "negation")
    ):
        return "style"
    return c or "other"


def _deterministic_findings(deterministic_qa: dict | None) -> list[dict]:
    if not deterministic_qa:
        return []
    findings = []
    for finding in deterministic_qa.get("findings") or []:
        findings.append(
            {
                "story_id": finding.get("story_id"),
                "category": finding.get("category") or "other",
                "severity": finding.get("severity") or "minor",
                "source_excerpt": finding.get("source_excerpt") or "",
                "target_excerpt": finding.get("target_excerpt") or "",
                "explanation": finding.get("explanation") or finding.get("category") or "finding",
                "required_action": finding.get("required_action") or "Review manually.",
                "source_segment_ids": finding.get("source_segment_ids") or [],
                "structural_invariant": bool(finding.get("structural_invariant", False)),
                "source_unreliable": bool(finding.get("source_unreliable", False)),
                "review_required": bool(finding.get("review_required", False)),
            }
        )
    return findings


def _transcript_findings(transcript_unresolved: list[dict]) -> list[dict]:
    findings = []
    for item in transcript_unresolved:
        findings.append(
            {
                "story_id": None,
                "category": f"unresolved_transcript_{item.get('category', 'item')}",
                "severity": "critical" if item.get("severity") == "critical" else "major",
                "source_excerpt": item.get("message") or "",
                "target_excerpt": ", ".join(item.get("segment_ids") or []),
                "explanation": (
                    f"Transcript QA left this {item.get('severity', 'issue')} unresolved: "
                    f"{item.get('message') or item.get('category')}."
                ),
                "required_action": "Resolve the transcript issue before publishing.",
                "source_segment_ids": item.get("segment_ids") or [],
                "structural_invariant": False,
                "source_unreliable": True,
                "review_required": True,
            }
        )
    return findings


def _model_error_finding(provider: str, model: str) -> dict:
    return {
        "story_id": None,
        "category": "qa_model_error",
        "severity": "major",
        "source_excerpt": "",
        "target_excerpt": "",
        "explanation": "The independent QA model did not return valid structured findings.",
        "required_action": "Re-run QA or review the target manually.",
        "_detector": "llm",
        "_provider": provider,
        "_model": model,
    }


def _cost_limit_finding() -> dict:
    return {
        "story_id": None,
        "category": "cost_limit",
        "severity": "critical",
        "source_excerpt": "",
        "target_excerpt": "",
        "explanation": "The cumulative episode cost limit was reached before QA could verify.",
        "required_action": "Raise max_episode_cost_usd or reduce upstream cost, then re-run QA.",
        "source_segment_ids": [],
        "structural_invariant": True,
    }


def _build_qa_prompt(
    session: Session,
    episode: Episode,
    settings: Settings,
    german_text: str,
    story_structure: list[dict],
    turkish_text: str,
    deterministic_qa: dict | None,
    transcript_unresolved: list[dict],
    escalation_note: str,
) -> tuple[str, str]:
    profile_namespace = None
    try:
        from btcedu.profiles import get_registry

        name = getattr(episode, "content_profile", None)
        if name:
            profile_namespace = getattr(get_registry(settings).get(name), "prompt_namespace", None)
    except Exception:  # noqa: BLE001
        profile_namespace = None

    registry = PromptRegistry(session)
    template_file = registry.resolve_template_path("qa_review.md", profile=profile_namespace)
    _, template_body = registry.load_template(template_file)
    system_prompt, user_template = _split_prompt(template_body)

    glossary_terms: dict = {}
    try:
        from btcedu.prompts.glossary_loader import load_glossary

        glossary = load_glossary(getattr(episode, "content_profile", None)) or {}
        glossary_terms = glossary.get("protected_terms", {}) or {}
    except Exception:  # noqa: BLE001
        glossary_terms = {}

    det_findings = (deterministic_qa or {}).get("findings", [])
    user_message = (
        user_template.replace("{{ german_source }}", german_text)
        .replace(
            "{{ story_structure }}",
            json.dumps(story_structure, ensure_ascii=False, indent=2),
        )
        .replace("{{ turkish_final }}", turkish_text)
        .replace("{{ glossary }}", json.dumps(glossary_terms, ensure_ascii=False, indent=2))
        .replace(
            "{{ deterministic_findings }}",
            json.dumps(det_findings, ensure_ascii=False, indent=2, default=str),
        )
        .replace(
            "{{ transcript_unresolved }}",
            json.dumps(transcript_unresolved, ensure_ascii=False, indent=2),
        )
        .replace("{{ escalation_note }}", escalation_note or "")
    )
    return system_prompt, user_message


def _parse_llm_findings(text: str) -> dict | None:
    try:
        data = json.loads(_extract_json_object(text))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("findings"), list):
        return None
    disputed_raw = data.get("disputed_deterministic_categories", [])
    if not isinstance(disputed_raw, list):
        return None
    findings = []
    for item in data.get("findings") or []:
        if not isinstance(item, dict):
            return None
        if item.get("story_id") is not None and not isinstance(item.get("story_id"), str):
            return None
        category_value = item.get("category")
        severity_value = item.get("severity")
        explanation_value = item.get("explanation")
        action_value = item.get("required_action")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (category_value, severity_value, explanation_value, action_value)
        ):
            return None
        if not isinstance(item.get("source_excerpt", ""), str) or not isinstance(
            item.get("target_excerpt", ""), str
        ):
            return None
        category = category_value.strip()
        severity = severity_value.strip().lower()
        if severity not in ("info", "minor", "major", "critical"):
            return None
        findings.append(
            {
                "story_id": item.get("story_id") or None,
                "category": category,
                "severity": severity,
                "source_excerpt": str(item.get("source_excerpt") or "")[:500],
                "target_excerpt": str(item.get("target_excerpt") or "")[:500],
                "explanation": explanation_value.strip(),
                "required_action": action_value.strip(),
            }
        )
    disputed = {str(entry).strip().lower() for entry in disputed_raw if str(entry).strip()}
    return {"findings": findings, "disputed": disputed}


def _call_llm_qa(
    system_prompt: str,
    user_message: str,
    settings: Settings,
    provider: str,
    model: str,
    max_tokens: int = 4000,
    before_call=None,
) -> tuple[dict | None, list[ClaudeResponse], bool]:
    """Call the QA model, validating JSON with a single bounded retry."""
    responses: list[ClaudeResponse] = []
    active_message = user_message
    for attempt in range(2):
        if before_call is not None and not before_call(sum(r.cost_usd for r in responses)):
            return None, responses, True
        response = call_claude(
            system_prompt=system_prompt,
            user_message=active_message,
            settings=settings,
            max_tokens=max_tokens,
            json_mode=True,
            model_override=model or None,
            provider_override=provider or None,
        )
        responses.append(response)
        parsed = _parse_llm_findings(response.text)
        if parsed is not None:
            return parsed, responses, False
        active_message = (
            user_message
            + "\n\nThe previous answer was not a valid JSON object with a 'findings' array. "
            "Return ONLY the JSON object described above."
        )
    return None, responses, False


def _escalation_note(triggers: set[str]) -> str:
    return (
        "ESKALATION: Diese Prüfung wurde wegen erhöhter Risikohinweise angefordert "
        f"({', '.join(sorted(triggers))}). Prüfe diese Punkte besonders streng und "
        "bestätige oder widerlege sie konkret."
    )


def _merge_findings(
    det_findings: list[dict],
    model_raw: list[dict],
    disputed: set[str],
    previous_gate: dict | None,
    generation: int,
) -> list[QAFinding]:
    findings: list[QAFinding] = []
    previous = list((previous_gate or {}).get("findings") or [])
    previous_by_identity: dict[tuple, list[dict]] = {}
    used_previous_ids: set[str] = set()
    max_id = 0
    for item in previous:
        finding_id = str(item.get("finding_id") or "")
        if finding_id.startswith("qa-") and finding_id[3:].isdigit():
            max_id = max(max_id, int(finding_id[3:]))
        detector_group = "deterministic" if item.get("detector") == "deterministic" else "llm"
        identity = (
            item.get("story_id"),
            _category_bucket(item.get("category", "")),
            detector_group,
            str(item.get("source_excerpt", "")).strip().casefold(),
            str(item.get("target_excerpt", "")).strip().casefold(),
            str(item.get("explanation", "")).strip().casefold(),
        )
        previous_by_identity.setdefault(identity, []).append(item)

    def _next_id() -> str:
        nonlocal max_id
        max_id += 1
        return f"qa-{max_id:04d}"

    def _identity(
        story_id: str | None,
        category: str,
        detector: str,
        source_excerpt: str,
        target_excerpt: str,
        explanation: str,
    ) -> tuple:
        detector_group = "deterministic" if detector == "deterministic" else "llm"
        return (
            story_id,
            _category_bucket(category),
            detector_group,
            source_excerpt.strip().casefold(),
            target_excerpt.strip().casefold(),
            explanation.strip().casefold(),
        )

    def _history_and_id(
        story_id: str | None,
        category: str,
        detector: str,
        status: str,
        source_excerpt: str,
        target_excerpt: str,
        explanation: str,
        note: str | None = None,
    ) -> tuple[str, list[QAFindingEvent]]:
        candidates = previous_by_identity.get(
            _identity(
                story_id,
                category,
                detector,
                source_excerpt,
                target_excerpt,
                explanation,
            ),
            [],
        )
        previous_item = next(
            (item for item in candidates if item.get("finding_id") not in used_previous_ids),
            None,
        )
        if previous_item is None:
            return _next_id(), [QAFindingEvent(generation=generation, status=status, note=note)]
        finding_id = previous_item["finding_id"]
        used_previous_ids.add(finding_id)
        history = [QAFindingEvent(**event) for event in previous_item.get("history") or []]
        history.append(QAFindingEvent(generation=generation, status=status, note=note))
        return finding_id, history

    det_keys: set[tuple] = set()
    disputed_buckets = {_category_bucket(entry) for entry in disputed} | disputed

    for det in det_findings:
        bucket = _category_bucket(det["category"])
        det_keys.add((det.get("story_id"), bucket))
        contradiction = bucket in disputed_buckets or det["category"].lower() in disputed
        # An independent-model dispute clears heuristic findings. Only evidence
        # explicitly marked as a structurally safe invariant remains open.
        det_status = "open"
        det_note = None
        if contradiction and not det.get("structural_invariant", False):
            det_status = "dismissed"
            det_note = "adjudicated: disputed by independent QA model"
        finding_id, history = _history_and_id(
            det.get("story_id"),
            det["category"],
            "deterministic",
            det_status,
            det.get("source_excerpt", ""),
            det.get("target_excerpt", ""),
            det["explanation"],
            det_note,
        )
        findings.append(
            QAFinding(
                finding_id=finding_id,
                story_id=det.get("story_id"),
                category=det["category"],
                severity=det["severity"],
                source_excerpt=det.get("source_excerpt", ""),
                target_excerpt=det.get("target_excerpt", ""),
                explanation=det["explanation"],
                required_action=det["required_action"],
                source_segment_ids=det.get("source_segment_ids", []),
                detector="deterministic",
                status=det_status,
                provider="deterministic",
                model="translation-qa",
                retry_generation=generation,
                contradiction=contradiction,
                structural_invariant=bool(det.get("structural_invariant", False)),
                source_unreliable=bool(det.get("source_unreliable", False)),
                review_required=bool(det.get("review_required", False)),
                history=history,
            )
        )

    seen_model_keys: set[tuple] = set()
    for model_finding in model_raw:
        bucket = _category_bucket(model_finding["category"])
        evidence_key = (
            model_finding.get("story_id"),
            bucket,
            model_finding.get("source_excerpt", "").strip().casefold(),
            model_finding.get("target_excerpt", "").strip().casefold(),
        )
        duplicate = (
            model_finding.get("story_id"),
            bucket,
        ) in det_keys or evidence_key in seen_model_keys
        seen_model_keys.add(evidence_key)
        status = "dismissed" if duplicate else "open"
        note = "duplicate finding" if duplicate else None
        finding_id, history = _history_and_id(
            model_finding.get("story_id"),
            model_finding["category"],
            model_finding.get("_detector", "llm"),
            status,
            model_finding.get("source_excerpt", ""),
            model_finding.get("target_excerpt", ""),
            model_finding["explanation"],
            note,
        )
        findings.append(
            QAFinding(
                finding_id=finding_id,
                story_id=model_finding.get("story_id"),
                category=model_finding["category"],
                severity=model_finding["severity"],
                source_excerpt=model_finding.get("source_excerpt", ""),
                target_excerpt=model_finding.get("target_excerpt", ""),
                explanation=model_finding["explanation"],
                required_action=model_finding["required_action"],
                source_segment_ids=model_finding.get("source_segment_ids", []),
                detector=model_finding.get("_detector", "llm"),
                status=status,
                provider=model_finding.get("_provider"),
                model=model_finding.get("_model"),
                retry_generation=generation,
                contradiction=(
                    (model_finding.get("story_id"), bucket) in det_keys
                    and (
                        bucket in disputed_buckets or model_finding["category"].lower() in disputed
                    )
                ),
                structural_invariant=False,
                source_unreliable=False,
                review_required=False,
                history=history,
            )
        )

    if previous:
        for prev in previous:
            if prev.get("finding_id") in used_previous_ids:
                continue
            previous_status = prev.get("status", "open")
            status = "resolved" if previous_status == "open" else previous_status
            history = [QAFindingEvent(**event) for event in (prev.get("history") or [])]
            if status != previous_status:
                history.append(
                    QAFindingEvent(
                        generation=generation,
                        status="resolved",
                        note="resolved after targeted repair",
                    )
                )
            findings.append(
                QAFinding(
                    finding_id=prev.get("finding_id") or _next_id(),
                    story_id=prev.get("story_id"),
                    category=prev.get("category", "other"),
                    severity=prev.get("severity", "minor"),
                    source_excerpt=prev.get("source_excerpt", ""),
                    target_excerpt=prev.get("target_excerpt", ""),
                    explanation=prev.get("explanation", "historical finding"),
                    required_action=prev.get("required_action", "No action needed."),
                    source_segment_ids=prev.get("source_segment_ids", []),
                    detector=prev.get("detector", "deterministic"),
                    status=status,
                    provider=prev.get("provider"),
                    model=prev.get("model"),
                    retry_generation=generation,
                    contradiction=bool(prev.get("contradiction", False)),
                    structural_invariant=bool(prev.get("structural_invariant", False)),
                    source_unreliable=bool(prev.get("source_unreliable", False)),
                    review_required=bool(prev.get("review_required", False)),
                    history=history,
                )
            )
    return findings


def _evaluate_triggers(
    findings: list[QAFinding],
    transcript_unresolved: list[dict],
    config: dict,
) -> set[str]:
    triggers: set[str] = set()
    open_findings = [f for f in findings if f.status == "open"]
    buckets = {_category_bucket(f.category) for f in open_findings}
    categories = {f.category.lower() for f in open_findings}
    if "hallucination" in buckets:
        triggers.add("suspected_hallucination")
    if any("missing_story" in c or "missing_main" in c for c in categories):
        triggers.add("missing_story")
    if "casualty" in buckets:
        triggers.add("casualty_claim")
    if "legal" in buckets or any("legal" in c for c in categories):
        triggers.add("legal_claim")
    if any(
        item.get("blocking") or item.get("severity") in ("critical", "major")
        for item in transcript_unresolved
    ):
        triggers.add("unresolved_transcript")
    if any(f.contradiction for f in findings):
        triggers.add("contradictory_findings")
    configured = set(config.get("escalation", {}).get("trigger_on") or [])
    return triggers & configured & ESCALATION_TRIGGERS


def _evaluate_decision(
    findings: list[QAFinding],
    transcript_unresolved: list[dict],
    config: dict,
) -> tuple[str, list[str]]:
    gate = config.get("quality_gate", {})
    open_findings = [f for f in findings if f.status == "open"]
    critical = [f for f in open_findings if f.severity == "critical"]
    major = [f for f in open_findings if f.severity == "major"]
    minor = [f for f in open_findings if f.severity == "minor"]
    max_minor = int(gate.get("max_minor_findings", 5))
    reasons: list[str] = []
    red = False

    if gate.get("block_on_critical", True) and critical:
        red = True
        reasons.append("critical_findings")
    missing = [
        f
        for f in open_findings
        if _category_bucket(f.category) == "story"
        and ("missing_story" in f.category.lower() or "missing_main" in f.category.lower())
    ]
    if gate.get("block_on_missing_story", True) and missing:
        red = True
        reasons.append("missing_story")
    transcript_block = any(
        item.get("blocking") or item.get("severity") == "critical" for item in transcript_unresolved
    )
    if gate.get("block_on_unresolved_transcript", True) and transcript_block:
        red = True
        reasons.append("unresolved_transcript")
    if any(
        f.severity in {"major", "critical"}
        and (
            _category_bucket(f.category) == "hallucination"
            or f.category.lower()
            in {
                "factual_deviation",
                "unsupported_addition",
                "date_mismatch",
                "score_mismatch",
                "result_mismatch",
                "semantic_role_disagreement",
            }
        )
        for f in open_findings
    ):
        red = True
        reasons.append("critical_factual_risk")
    if any(_category_bucket(f.category) == "cost" for f in open_findings):
        red = True
        reasons.append("cost_limit")

    if red:
        return "red", sorted(set(reasons))
    if critical or major or len(minor) > max_minor:
        if critical:
            reasons.append("critical_findings")
        if major:
            reasons.append("major_findings")
        if len(minor) > max_minor:
            reasons.append("too_many_minor_findings")
        return "yellow", sorted(set(reasons))
    return "green", []


def _summarize(findings: list[QAFinding]) -> QualityGateSummary:
    open_findings = [f for f in findings if f.status == "open"]
    return QualityGateSummary(
        info_count=sum(f.severity == "info" for f in open_findings),
        minor_count=sum(f.severity == "minor" for f in open_findings),
        major_count=sum(f.severity == "major" for f in open_findings),
        critical_count=sum(f.severity == "critical" for f in open_findings),
        open_count=len(open_findings),
        resolved_count=sum(f.status == "resolved" for f in findings),
        dismissed_count=sum(f.status == "dismissed" for f in findings),
        contradiction_count=sum(f.contradiction for f in findings),
    )


def _render_gate_markdown(gate: QualityGateDocument) -> str:
    lines = [f"# Übersetzungs-Qualitätsgate: {gate.decision.upper()}\n"]
    lines.append(
        "Findings offen: "
        f"critical={gate.summary.critical_count}, major={gate.summary.major_count}, "
        f"minor={gate.summary.minor_count} · gelöst={gate.summary.resolved_count} · "
        f"Kosten=${gate.total_cost_usd:.4f}\n"
    )
    if gate.reasons:
        lines.append("**Gründe:** " + ", ".join(gate.reasons) + "\n")
    open_findings = [f for f in gate.findings if f.status == "open"]
    if open_findings:
        lines.append("## Offene Findings\n")
        for finding in open_findings:
            story = f"[{finding.story_id}] " if finding.story_id else ""
            lines.append(
                f"- {finding.severity.upper()} · {story}{finding.category} — {finding.explanation}"
            )
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _legacy_view(gate: QualityGateDocument, model: str) -> dict:
    """Backward-compatible ``qa_review.json`` projection of the gate."""
    open_findings = [f for f in gate.findings if f.status == "open"]
    return {
        "model": model,
        "generated_at": gate.generated_at.isoformat(),
        "quality_gate": True,
        "decision": gate.decision,
        "status": gate.decision,
        "overall_score": None,
        "summary": (
            f"Quality gate: {gate.decision.upper()}"
            + (f" ({', '.join(gate.reasons)})" if gate.reasons else "")
        ),
        "reasons": gate.reasons,
        "findings": [f.model_dump(mode="json") for f in gate.findings],
        "missing_content": [
            f.explanation for f in open_findings if _category_bucket(f.category) == "story"
        ],
        "hallucinations": [
            f.explanation for f in open_findings if _category_bucket(f.category) == "hallucination"
        ],
        "neutralization_gaps": [
            f.explanation for f in open_findings if _category_bucket(f.category) == "style"
        ],
        "top_fixes": [f.required_action for f in open_findings[:5]],
        "stories": [],
    }


def _result_from_gate(
    gate: dict,
    json_path: str,
    md_path: str,
    gate_path: str,
    model: str,
    *,
    skipped: bool,
    reason: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    escalated: bool = False,
) -> QaReviewResult:
    summary = gate.get("summary", {})
    return QaReviewResult(
        episode_id=gate.get("episode_id", ""),
        json_path=json_path,
        markdown_path=md_path,
        gate_path=gate_path,
        model=model,
        decision=gate.get("decision", ""),
        blocked=bool(gate.get("blocked", gate.get("decision") == "red")),
        deterministic_status=gate.get("deterministic_status", ""),
        issue_count=int(summary.get("open_count", 0)),
        critical_count=int(summary.get("critical_count", 0)),
        major_count=int(summary.get("major_count", 0)),
        minor_count=int(summary.get("minor_count", 0)),
        generation=int(gate.get("retry_generation", 0)),
        escalated=escalated
        or any(c.get("kind") == "escalation" for c in gate.get("model_calls", [])),
        narration_sha256=gate.get("narration_sha256"),
        reasons=list(gate.get("reasons", [])),
        cost_usd=float(gate.get("total_cost_usd", 0.0)),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        skipped=skipped,
        reason=reason,
    )


def _generate_qa_review_unlocked(
    session: Session,
    episode_id: str,
    settings: Settings,
    force: bool = False,
    *,
    previous_gate: dict | None = None,
    generation: int = 0,
    retry_history: list[dict] | None = None,
) -> QaReviewResult:
    """Run the merged deterministic + independent-model quality gate.

    Produces ``translation_quality_gate.json`` (the authoritative artifact) plus
    backward-compatible ``qa_review.json``/``qa_review.md``. RED blocks the
    pipeline; GREEN records the SHA-256 of the exact downstream narration.
    """
    json_path, md_path, prov_path = _qa_paths(settings, episode_id)
    gate_path = _gate_path(settings, episode_id)
    model_label = getattr(settings, "qa_model", "") or getattr(settings, "claude_model", "")

    def _skip(reason: str) -> QaReviewResult:
        logger.info("QA gate skipped for %s: %s", episode_id, reason)
        return QaReviewResult(
            episode_id=episode_id,
            json_path=str(json_path),
            markdown_path=str(md_path),
            gate_path=str(gate_path),
            model=model_label,
            skipped=True,
            reason=reason,
        )

    if settings.dry_run:
        return _skip("dry_run")

    adapted_path, turkish_text = _downstream_narration(settings, episode_id)
    corrected_path = Path(settings.transcripts_dir) / episode_id / "transcript.corrected.de.txt"
    if adapted_path is None or not turkish_text.strip():
        return _skip(f"target narration missing for {episode_id}")
    if not corrected_path.exists():
        return _skip(f"corrected German transcript missing: {corrected_path}")

    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    if not episode:
        return _skip(f"episode not found: {episode_id}")

    config = resolve_qa_config(settings, episode)
    if not config.get("enabled", True):
        return _skip("QA disabled by effective configuration")
    standard = config["standard"]
    std_provider = standard.get("provider") or getattr(settings, "llm_provider", "anthropic")
    std_model = standard.get("model") or model_label

    # 1. Deterministic checks first.
    deterministic_qa: dict | None = None
    if config.get("deterministic_checks", True):
        from btcedu.core.translation_qa import load_translation_qa, run_translation_qa

        det_result = run_translation_qa(session, episode_id, settings, force=force)
        deterministic_qa = load_translation_qa(settings, episode_id)
        allowed_skip = {
            "story-based source or target artifact missing",
            "translation QA disabled by profile",
        }
        if deterministic_qa is None and getattr(det_result, "reason", "") not in allowed_skip:
            raise RuntimeError("Deterministic translation QA did not produce its artifact")

    german_text = corrected_path.read_text(encoding="utf-8")
    story_structure = _load_story_structure(settings, episode_id)
    transcript_unresolved = _load_transcript_unresolved(settings, episode_id)
    standard_system_prompt, standard_user_message = _build_qa_prompt(
        session,
        episode,
        settings,
        german_text,
        story_structure,
        turkish_text,
        deterministic_qa,
        transcript_unresolved,
        escalation_note="",
    )

    fingerprint = _sha256_text(
        ":".join(
            [
                _sha256_text(german_text),
                _sha256_text(turkish_text),
                _sha256_text(json.dumps(config, sort_keys=True, default=str)),
                _sha256_text(json.dumps(deterministic_qa or {}, sort_keys=True, default=str)),
                _sha256_text(standard_system_prompt),
                _sha256_text(standard_user_message),
            ]
        )
    )
    if not force and gate_path.exists() and prov_path.exists():
        try:
            previous_prov = json.loads(prov_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            previous_prov = {}
        if previous_prov.get("fingerprint") == fingerprint:
            existing = load_quality_gate(settings, episode_id, strict=True)
            if existing is not None:
                logger.info("QA gate current for %s (use force to re-run)", episode_id)
                return _result_from_gate(
                    existing,
                    str(json_path),
                    str(md_path),
                    str(gate_path),
                    std_model,
                    skipped=True,
                    reason="already current",
                    input_tokens=previous_prov.get("input_tokens", 0),
                    output_tokens=previous_prov.get("output_tokens", 0),
                )
            logger.warning("QA gate cache is invalid for %s; regenerating", episode_id)

    pipeline_run = PipelineRun(
        episode_id=episode.id,
        stage=PipelineStage.REVIEW,
        status=RunStatus.RUNNING,
    )
    session.add(pipeline_run)
    session.flush()

    t0 = time.monotonic()
    try:
        det_findings = _deterministic_findings(deterministic_qa)
        det_findings.extend(_transcript_findings(transcript_unresolved))
        model_raw: list[dict] = []
        disputed: set[str] = set()
        model_calls: list[QAModelCall] = []
        total_input = 0
        total_output = 0
        spent_before_qa = _cumulative_cost(session, episode)
        current_qa_cost = 0.0
        cost_limit = float(getattr(settings, "max_episode_cost_usd", 15.0))

        def _budget_available(attempt_cost: float = 0.0) -> bool:
            return spent_before_qa + current_qa_cost + attempt_cost < cost_limit

        # 2. Standard independent model — cost-guarded.
        if not _budget_available():
            det_findings.append(_cost_limit_finding())
            model_calls.append(
                QAModelCall(
                    kind="standard",
                    provider=std_provider,
                    model=std_model,
                    generation=generation,
                    ok=False,
                    error="cost_limit",
                )
            )
        else:
            parsed, responses, call_cost_limited = _call_llm_qa(
                standard_system_prompt,
                standard_user_message,
                settings,
                std_provider,
                std_model,
                before_call=_budget_available,
            )
            std_cost = sum(r.cost_usd for r in responses)
            current_qa_cost += std_cost
            total_input += sum(r.input_tokens for r in responses)
            total_output += sum(r.output_tokens for r in responses)
            model_calls.append(
                QAModelCall(
                    kind="standard",
                    provider=std_provider,
                    model=std_model,
                    generation=generation,
                    input_tokens=sum(r.input_tokens for r in responses),
                    output_tokens=sum(r.output_tokens for r in responses),
                    cost_usd=std_cost,
                    ok=parsed is not None and not call_cost_limited,
                    error=(
                        "cost_limit"
                        if call_cost_limited
                        else None
                        if parsed is not None
                        else "invalid_json"
                    ),
                )
            )
            if call_cost_limited:
                det_findings.append(_cost_limit_finding())
            elif parsed is None:
                model_raw.append(_model_error_finding(std_provider, std_model))
            else:
                disputed.update(parsed["disputed"])
                for item in parsed["findings"]:
                    model_raw.append(
                        {**item, "_detector": "llm", "_provider": std_provider, "_model": std_model}
                    )

        # 3. Escalation — only for configured triggers, cost-guarded.
        merged = _merge_findings(det_findings, model_raw, disputed, previous_gate, generation)
        escalated = False
        escalation = config.get("escalation", {})
        triggers = _evaluate_triggers(merged, transcript_unresolved, config)
        if triggers and escalation.get("enabled"):
            esc_provider = escalation.get("provider") or std_provider
            esc_model = escalation.get("model") or std_model
            if not _budget_available():
                det_findings.append(_cost_limit_finding())
                model_calls.append(
                    QAModelCall(
                        kind="escalation",
                        provider=esc_provider,
                        model=esc_model,
                        generation=generation,
                        triggered_by=sorted(triggers),
                        ok=False,
                        error="cost_limit",
                    )
                )
            else:
                system_prompt, user_message = _build_qa_prompt(
                    session,
                    episode,
                    settings,
                    german_text,
                    story_structure,
                    turkish_text,
                    deterministic_qa,
                    transcript_unresolved,
                    escalation_note=_escalation_note(triggers),
                )
                parsed, responses, call_cost_limited = _call_llm_qa(
                    system_prompt,
                    user_message,
                    settings,
                    esc_provider,
                    esc_model,
                    before_call=_budget_available,
                )
                esc_cost = sum(r.cost_usd for r in responses)
                current_qa_cost += esc_cost
                total_input += sum(r.input_tokens for r in responses)
                total_output += sum(r.output_tokens for r in responses)
                escalated = True
                model_calls.append(
                    QAModelCall(
                        kind="escalation",
                        provider=esc_provider,
                        model=esc_model,
                        generation=generation,
                        triggered_by=sorted(triggers),
                        input_tokens=sum(r.input_tokens for r in responses),
                        output_tokens=sum(r.output_tokens for r in responses),
                        cost_usd=esc_cost,
                        ok=parsed is not None and not call_cost_limited,
                        error=(
                            "cost_limit"
                            if call_cost_limited
                            else None
                            if parsed is not None
                            else "invalid_json"
                        ),
                    )
                )
                if call_cost_limited:
                    det_findings.append(_cost_limit_finding())
                elif parsed is None:
                    model_raw.append(_model_error_finding(esc_provider, esc_model))
                else:
                    disputed.update(parsed["disputed"])
                    for item in parsed["findings"]:
                        model_raw.append(
                            {
                                **item,
                                "_detector": "llm_escalation",
                                "_provider": esc_provider,
                                "_model": esc_model,
                            }
                        )
            merged = _merge_findings(det_findings, model_raw, disputed, previous_gate, generation)

        decision, reasons = _evaluate_decision(merged, transcript_unresolved, config)
        summary = _summarize(merged)
        deterministic_status = (deterministic_qa or {}).get("status", "green")

        narration_hash = None
        narration_approved = False
        if decision == "green":
            # Lock the *canonical* narrative (ordered adapted/translated text),
            # not the raw turkish_text/JSON — so QA and chapterization agree on
            # exactly which characters are approved.
            narration_hash = narration_sha256(settings, episode_id) or _sha256_text(turkish_text)
            narration_approved = True

        std_cost_total = sum(c.cost_usd for c in model_calls if c.kind == "standard")
        esc_cost_total = sum(c.cost_usd for c in model_calls if c.kind == "escalation")
        history_records = list(retry_history or [])
        for record in history_records:
            if record.get("resulting_status") is None:
                record["resulting_status"] = decision

        gate = QualityGateDocument(
            episode_id=episode_id,
            generated_at=_utcnow(),
            decision=decision,
            status=decision,
            blocked=decision == "red",
            deterministic_status=deterministic_status,
            reasons=reasons,
            findings=merged,
            summary=summary,
            model_calls=model_calls,
            retry_history=history_records,
            retry_generation=generation,
            standard_cost_usd=std_cost_total,
            escalation_cost_usd=esc_cost_total,
            total_cost_usd=std_cost_total + esc_cost_total,
            narration_sha256=narration_hash,
            narration_approved=narration_approved,
            gate_config=config,
        )

        gate_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            gate_path,
            json.dumps(gate.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
        json_path.write_text(
            json.dumps(_legacy_view(gate, std_model), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(_render_gate_markdown(gate), encoding="utf-8")

        prov_path.parent.mkdir(parents=True, exist_ok=True)
        prov_path.write_text(
            json.dumps(
                {
                    "fingerprint": fingerprint,
                    "decision": decision,
                    "generation": generation,
                    "standard_model": std_model,
                    "input_tokens": total_input,
                    "output_tokens": total_output,
                    "cost_usd": std_cost_total + esc_cost_total,
                    "generated_at": _utcnow().isoformat(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        cost_limited = "cost_limit" in reasons
        pipeline_run.status = RunStatus.FAILED if cost_limited else RunStatus.SUCCESS
        pipeline_run.completed_at = _utcnow()
        pipeline_run.input_tokens = total_input
        pipeline_run.output_tokens = total_output
        pipeline_run.estimated_cost_usd = std_cost_total + esc_cost_total
        if cost_limited:
            pipeline_run.error_message = "Episode cost limit reached during translation QA"
            episode.status = EpisodeStatus.COST_LIMIT
        session.flush()

        logger.info(
            "QA gate for %s: %s (gen=%d, critical=%d, major=%d, minor=%d, $%.4f, %.1fs)",
            episode_id,
            decision.upper(),
            generation,
            summary.critical_count,
            summary.major_count,
            summary.minor_count,
            std_cost_total + esc_cost_total,
            time.monotonic() - t0,
        )
        return QaReviewResult(
            episode_id=episode_id,
            json_path=str(json_path),
            markdown_path=str(md_path),
            gate_path=str(gate_path),
            model=std_model,
            decision=decision,
            blocked=decision == "red",
            deterministic_status=deterministic_status,
            issue_count=summary.open_count,
            critical_count=summary.critical_count,
            major_count=summary.major_count,
            minor_count=summary.minor_count,
            generation=generation,
            escalated=escalated,
            narration_sha256=narration_hash,
            reasons=reasons,
            input_tokens=total_input,
            output_tokens=total_output,
            cost_usd=std_cost_total + esc_cost_total,
        )
    except Exception as exc:
        pipeline_run.status = RunStatus.FAILED
        pipeline_run.completed_at = _utcnow()
        pipeline_run.error_message = str(exc)[:1000]
        session.flush()
        logger.warning("QA gate failed for %s: %s", episode_id, exc)
        raise


def generate_qa_review(
    session: Session,
    episode_id: str,
    settings: Settings,
    force: bool = False,
    *,
    previous_gate: dict | None = None,
    generation: int = 0,
    retry_history: list[dict] | None = None,
) -> QaReviewResult:
    """Run one serialized generation of the authoritative translation QA gate."""
    with _quality_gate_lock(_gate_path(settings, episode_id)):
        return _generate_qa_review_unlocked(
            session,
            episode_id,
            settings,
            force=force,
            previous_gate=previous_gate,
            generation=generation,
            retry_history=retry_history,
        )


def build_story_findings(gate: dict) -> dict[str, list[dict]]:
    """Compact per-story structured findings for targeted translate/adapt reruns."""
    story_findings: dict[str, list[dict]] = {}
    for finding in gate.get("findings") or []:
        if finding.get("status") != "open":
            continue
        if finding.get("contradiction") and not finding.get("structural_invariant"):
            continue
        # An adjudicator-upheld finding carries a concrete instruction, so it is
        # repaired even when it stems from an unreliable transcript passage.
        upheld = bool(finding.get("adjudication_upheld"))
        if not upheld and (finding.get("review_required") or finding.get("source_unreliable")):
            continue
        story_id = finding.get("story_id")
        if not story_id:
            continue
        if _category_bucket(finding.get("category", "")) == "cost":
            continue
        if not upheld and _category_bucket(finding.get("category", "")) == "transcript":
            continue
        if finding.get("category") == "qa_model_error":
            continue
        story_findings.setdefault(story_id, []).append(
            {
                "finding_id": finding.get("finding_id"),
                "category": finding.get("category"),
                "severity": finding.get("severity"),
                "explanation": finding.get("explanation"),
                "source": finding.get("source_excerpt"),
                "target": finding.get("target_excerpt"),
                "required_action": finding.get("required_action"),
            }
        )
    return story_findings


def target_story_ids_from_gate(gate: dict) -> list[str]:
    """Story IDs with open, repairable findings (excludes transcript/cost/model errors)."""
    return sorted(build_story_findings(gate).keys())


def apply_targeted_repair(
    session: Session,
    episode_id: str,
    settings: Settings,
    gate: dict,
) -> list[str]:
    """Re-run translate + adapt for only the stories carrying open findings."""
    story_findings = build_story_findings(gate)
    targets = sorted(story_findings.keys())
    if not targets:
        return []
    review_dir = Path(settings.outputs_dir) / episode_id / "review"
    reviewed_sidecars = [
        review_dir / "script.adapted.reviewed.tr.md",
        review_dir / "stories_translated.reviewed.json",
    ]
    if any(path.exists() for path in reviewed_sidecars):
        logger.warning(
            "Targeted repair skipped for %s because reviewed narration is authoritative",
            episode_id,
        )
        return []

    from btcedu.core.adapter import adapt_script
    from btcedu.core.translator import translate_transcript
    from btcedu.services.errors import ErrorCategory, PipelineError

    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    if episode is None:
        raise ValueError(f"Episode not found: {episode_id}")
    cost_limit = float(getattr(settings, "max_episode_cost_usd", 15.0))

    def _budget_check(base_cost: float):
        return lambda pending_cost=0.0: base_cost + pending_cost < cost_limit

    translate_base = _cumulative_cost(session, episode)
    if not _budget_check(translate_base)():
        episode.status = EpisodeStatus.COST_LIMIT
        session.commit()
        raise PipelineError(
            "Episode cost limit reached before targeted translation repair",
            ErrorCategory.PERMANENT_COST_LIMIT,
        )

    try:
        translate_transcript(
            session,
            episode_id,
            settings,
            force=True,
            target_story_ids=targets,
            structured_findings=story_findings,
            budget_check=_budget_check(translate_base),
        )
    except PipelineError as exc:
        if exc.category == ErrorCategory.PERMANENT_COST_LIMIT:
            episode.status = EpisodeStatus.COST_LIMIT
            session.commit()
        raise
    adapt_base = _cumulative_cost(session, episode)
    if not _budget_check(adapt_base)():
        episode.status = EpisodeStatus.COST_LIMIT
        session.commit()
        raise PipelineError(
            "Episode cost limit reached before targeted adaptation repair",
            ErrorCategory.PERMANENT_COST_LIMIT,
        )
    try:
        adapt_script(
            session,
            episode_id,
            settings,
            force=True,
            target_story_ids=targets,
            structured_findings=story_findings,
            budget_check=_budget_check(adapt_base),
        )
    except PipelineError as exc:
        if exc.category == ErrorCategory.PERMANENT_COST_LIMIT:
            episode.status = EpisodeStatus.COST_LIMIT
            session.commit()
        raise
    return targets


def gate_review_artifacts(settings: Settings, episode_id: str) -> list[str]:
    """Artifact paths that bind a manual translation_qa review to current content.

    Includes the quality gate document and the exact downstream narration file so
    an approval becomes stale the moment either changes.
    """
    artifacts = [str(_gate_path(settings, episode_id))]
    narration_path, _ = _downstream_narration(settings, episode_id)
    if narration_path is not None:
        artifacts.append(str(narration_path))
    return artifacts


# Finding lifecycle statuses a reviewer may set directly (mirrors QAFinding.status).
FINDING_STATUSES = frozenset({"open", "resolved", "dismissed"})


def update_finding_status(
    settings: Settings,
    episode_id: str,
    finding_id: str,
    status: str,
    *,
    note: str | None = None,
) -> dict:
    """Mutate one finding's lifecycle status directly on the persisted quality gate.

    This is manual curation (e.g. marking a finding as a false positive, or
    confirming a fix applied outside the automated repair loop) — it does NOT
    re-evaluate the gate's overall decision/blocked state, which requires the
    full episode/config context and only changes via a fresh QA run (the
    "Restart Translate + Adapt" / "Restart All" actions). The audit trail is the
    finding's own durable ``history`` inside the JSON artifact itself — no
    parallel DB table is used for translation QA findings.

    Raises:
        ValueError: if the gate document, or the finding within it, is missing,
            or if ``status`` is not one of the allowed lifecycle values.
    """
    if status not in FINDING_STATUSES:
        raise ValueError(
            f"Invalid finding status: '{status}' (expected one of {sorted(FINDING_STATUSES)})"
        )

    path = _gate_path(settings, episode_id)
    with _quality_gate_lock(path):
        if not path.exists():
            raise ValueError(f"No quality gate found for episode {episode_id}")
        try:
            gate = QualityGateDocument.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Quality gate for {episode_id} is unreadable: {exc}") from exc

        target = next((f for f in gate.findings if f.finding_id == finding_id), None)
        if target is None:
            raise ValueError(f"Finding not found: {finding_id}")

        target.status = status
        target.history = [
            *target.history,
            QAFindingEvent(generation=gate.retry_generation, status=status, note=note),
        ]
        gate.summary = _summarize(gate.findings)

        # Re-validate the full document (summary/decision consistency) before persisting.
        updated = QualityGateDocument.model_validate(gate.model_dump(mode="json"))
        _atomic_write_text(
            path,
            json.dumps(updated.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
        json_path, md_path, _ = _qa_paths(settings, episode_id)
        model = next(
            (
                call.model
                for call in reversed(updated.model_calls)
                if call.kind == "standard" and call.model
            ),
            getattr(settings, "qa_model", ""),
        )
        derived_artifacts = (
            (
                json_path,
                json.dumps(_legacy_view(updated, model), ensure_ascii=False, indent=2),
            ),
            (md_path, _render_gate_markdown(updated)),
        )
        for derived_path, content in derived_artifacts:
            try:
                _atomic_write_text(derived_path, content)
            except OSError as exc:
                # The quality gate above is authoritative. Keep the audited
                # mutation usable even if a legacy projection cannot refresh.
                logger.warning("Could not refresh derived QA artifact %s: %s", derived_path, exc)

    return updated.model_dump(mode="json")


def resolve_translation_quality_gate(
    session: Session,
    episode_id: str,
    settings: Settings,
    *,
    max_retries: int | None = None,
    allow_retry: bool = True,
    force: bool = False,
) -> QaReviewResult:
    """Evaluate the gate and apply bounded targeted repairs on YELLOW.

    Returns the final gate result. RED or an exhausted non-green gate is left for
    the caller (pipeline / web) to convert into a blocking review task. Retry
    state persists across pipeline runs via the gate's ``retry_generation`` so the
    automatic-repair budget is never exceeded.
    """
    existing_gate = load_quality_gate(settings, episode_id) or {}
    initial_generation = int(existing_gate.get("retry_generation", 0))
    initial_history = list(existing_gate.get("retry_history", []))
    result = generate_qa_review(
        session,
        episode_id,
        settings,
        force=force,
        previous_gate=existing_gate or None,
        generation=initial_generation,
        retry_history=initial_history,
    )
    if result.skipped and not result.decision:
        # QA disabled / dry-run / artifacts missing — no active gate.
        return result

    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    config = resolve_qa_config(settings, episode) if episode else {}
    if max_retries is None:
        max_retries = int(config.get("quality_gate", {}).get("max_automatic_retries", 2))

    gate = load_quality_gate(settings, episode_id) or {}
    generation = int(gate.get("retry_generation", 0))
    retry_history: list[dict] = list(gate.get("retry_history", []))
    while allow_retry and gate.get("decision") == "yellow" and generation < max_retries:
        targets = target_story_ids_from_gate(gate)
        if not targets:
            break
        finding_ids = [
            finding.get("finding_id")
            for finding in gate.get("findings", [])
            if finding.get("status") == "open" and finding.get("story_id") in targets
        ]
        repair_cost_before = _cumulative_cost(session, episode) if episode else 0.0
        repaired = apply_targeted_repair(session, episode_id, settings, gate)
        if not repaired:
            break
        repair_cost_after = _cumulative_cost(session, episode) if episode else repair_cost_before
        generation += 1
        retry_history.append(
            {
                "generation": generation,
                "action": "translate_adapt",
                "target_story_ids": repaired,
                "finding_ids": [fid for fid in finding_ids if fid],
                "provider": getattr(settings, "llm_provider", None),
                "model": effective_model(settings),
                "cost_usd": max(0.0, repair_cost_after - repair_cost_before),
                "resulting_status": None,
            }
        )
        result = generate_qa_review(
            session,
            episode_id,
            settings,
            force=True,
            previous_gate=gate,
            generation=generation,
            retry_history=retry_history,
        )
        gate = load_quality_gate(settings, episode_id) or {}
    return result


def repair_upheld_findings(
    session: Session,
    episode_id: str,
    settings: Settings,
    adjudication: GateAdjudicationResult,
) -> QaReviewResult | None:
    """Re-translate only the stories whose findings the adjudicator upheld, then re-gate.

    Shares the gate's ``retry_generation`` budget with the YELLOW repairs, so a
    'hold' can never loop. Returns the new gate result, or None when nothing
    was repaired.
    """
    upheld = {
        d.get("finding_id")
        for d in adjudication.finding_decisions
        if d.get("decision") == "uphold" and d.get("finding_id")
    }
    gate = load_quality_gate(settings, episode_id) or {}
    if not upheld or not gate:
        return None
    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    config = resolve_qa_config(settings, episode) if episode else {}
    max_repairs = int(config.get("quality_gate", {}).get("max_adjudication_repairs", 2))
    generation = int(gate.get("retry_generation", 0))
    done = sum(
        1
        for entry in gate.get("retry_history") or []
        if entry.get("note") == "upheld by gate adjudication"
    )
    if done >= max_repairs:
        return None
    segment_story = _segment_story_map(settings, episode_id)
    # The adjudicator's reason says what exactly is wrong; hand it to the repair.
    notes = {
        d.get("finding_id"): str(d.get("reason") or "").strip()
        for d in adjudication.finding_decisions
        if d.get("decision") == "uphold"
    }
    upheld_gate = {
        **gate,
        "findings": [
            {
                **f,
                "story_id": _finding_story_id(f, segment_story),
                "adjudication_upheld": True,
                "required_action": " ".join(
                    part
                    for part in (
                        str(f.get("required_action") or "").strip(),
                        f"Adjudicator: {notes[f.get('finding_id')]}"
                        if notes.get(f.get("finding_id"))
                        else "",
                    )
                    if part
                ),
            }
            for f in gate.get("findings", [])
            if f.get("finding_id") in upheld
        ],
    }
    cost_before = _cumulative_cost(session, episode) if episode else 0.0
    repaired = apply_targeted_repair(session, episode_id, settings, upheld_gate)
    if not repaired:
        return None
    cost_after = _cumulative_cost(session, episode) if episode else cost_before
    generation += 1
    retry_history = list(gate.get("retry_history", []))
    retry_history.append(
        {
            "generation": generation,
            "action": "translate_adapt",
            "target_story_ids": repaired,
            "finding_ids": sorted(upheld),
            "provider": getattr(settings, "llm_provider", None),
            "model": effective_model(settings),
            "cost_usd": max(0.0, cost_after - cost_before),
            "resulting_status": None,
            "note": "upheld by gate adjudication",
        }
    )
    logger.info(
        "Repairing %d upheld finding(s) in %s for %s",
        len(upheld),
        ", ".join(repaired),
        episode_id,
    )
    return generate_qa_review(
        session,
        episode_id,
        settings,
        force=True,
        previous_gate=gate,
        generation=generation,
        retry_history=retry_history,
    )


GATE_ADJUDICATION_ARTIFACT = "gate_adjudication.json"


@dataclass
class GateAdjudicationResult:
    """Outcome of an independent LLM adjudication of a non-green quality gate."""

    performed: bool = False
    approved: bool = False
    verdict: str = ""
    reason: str = ""
    block_on_hold: bool = True
    open_finding_count: int = 0
    finding_decisions: list[dict] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    cost_usd: float = 0.0
    audit_path: str = ""
    error: str | None = None
    gate_sha256: str = ""


def _gate_adjudication_route(config: dict) -> dict | None:
    """Return the enabled gate-adjudication route from a resolved QA config."""
    adj = config.get("gate_adjudication", {}) or {}
    if not adj.get("enabled", False):
        return None
    provider = str(adj.get("provider") or "").strip()
    model = str(adj.get("model") or "").strip()
    if not provider or not model:
        return None
    return {
        "provider": provider,
        "model": model,
        "block_on_hold": bool(adj.get("block_on_hold", True)),
    }


def _parse_gate_adjudication(text: str) -> dict | None:
    """Validate the adjudicator JSON: {verdict, reason, findings:[...]}."""
    try:
        data = json.loads(_extract_json_object(text))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict not in ("approve", "hold"):
        return None
    findings_raw = data.get("findings")
    if findings_raw is None:
        findings_raw = []
    if not isinstance(findings_raw, list):
        return None
    decisions: list[dict] = []
    for item in findings_raw:
        if not isinstance(item, dict):
            return None
        decision = str(item.get("decision") or "").strip().lower()
        if decision not in ("uphold", "dismiss"):
            return None
        decisions.append(
            {
                "finding_id": str(item.get("finding_id") or "").strip(),
                "decision": decision,
                "reason": str(item.get("reason") or "").strip()[:500],
            }
        )
    return {
        "verdict": verdict,
        "reason": str(data.get("reason") or "").strip()[:1000],
        "findings": decisions,
    }


_GATE_ADJUDICATION_SYSTEM_PROMPT = (
    "You are the final independent editorial decision-maker for an automated "
    "German-to-Turkish news video pipeline. A factual quality gate produced findings "
    "against the Turkish narration. Adjudicate every OPEN finding and decide whether the "
    "pipeline may proceed automatically without human review. Judge by the actual meaning "
    "of source and target, not string matching or heuristic contradictions. Uphold a "
    "finding only when it marks a genuine problem that would mislead viewers: a reversed or "
    "distorted meaning, a wrong or missing casualty count, number, name, date or place, an "
    "invented fact, or a missing key story. Dismiss deterministic false positives, benign "
    "rephrasings, and pure style or fluency nits. Set verdict to 'approve' when the "
    "narration is safe to publish as-is, or 'hold' when a human must intervene. "
    'Return JSON only: {"verdict": "approve"|"hold", "reason": string, '
    '"findings": [{"finding_id": string, "decision": "uphold"|"dismiss", '
    '"reason": string}]}.'
)


def _perform_gate_adjudication(
    settings: Settings,
    episode_id: str,
    *,
    route: dict,
    gate_kind: str,
    gate_decision: str | None,
    gate_reasons: list,
    findings_payload: list[dict],
    context: dict,
    artifact_name: str,
    gate_sha256: str = "",
) -> GateAdjudicationResult:
    """Shared LLM adjudication used by every blocking review gate.

    Builds the prompt, calls the independent model, parses the verdict, writes an
    audit file and returns the decision. ``block_on_hold`` (from ``route``)
    controls whether a "hold" verdict or an adjudication failure still blocks.
    """
    block_on_hold = route["block_on_hold"]
    result = GateAdjudicationResult(
        performed=True,
        block_on_hold=block_on_hold,
        open_finding_count=len(findings_payload),
        provider=route["provider"],
        model=route["model"],
        gate_sha256=gate_sha256,
    )
    if not findings_payload:
        result.approved = True
        result.verdict = "approve"
        result.reason = "no open findings to adjudicate"
        _write_gate_adjudication_audit(settings, episode_id, result, artifact_name)
        return result

    user_message = json.dumps(
        {
            "episode_id": episode_id,
            "gate_kind": gate_kind,
            "gate_decision": gate_decision,
            "gate_reasons": list(gate_reasons or []),
            **context,
            "open_findings": findings_payload,
        },
        ensure_ascii=False,
        indent=2,
    )
    try:
        response = call_claude(
            system_prompt=_GATE_ADJUDICATION_SYSTEM_PROMPT,
            user_message=user_message,
            settings=settings,
            max_tokens=4000,
            json_mode=True,
            provider_override=route["provider"],
            model_override=route["model"],
        )
    except Exception as exc:  # noqa: BLE001
        result.approved = not block_on_hold
        result.error = f"gate adjudication call failed: {exc}"
        result.reason = result.error
        _write_gate_adjudication_audit(settings, episode_id, result, artifact_name)
        logger.warning("Gate adjudication (%s) call failed for %s: %s", gate_kind, episode_id, exc)
        return result

    result.cost_usd = response.cost_usd
    result.model = response.model or route["model"]
    parsed = _parse_gate_adjudication(response.text)
    if parsed is None:
        result.approved = not block_on_hold
        result.error = "gate adjudication returned an invalid response"
        result.reason = result.error
        _write_gate_adjudication_audit(settings, episode_id, result, artifact_name)
        logger.warning("Gate adjudication (%s) returned invalid JSON for %s", gate_kind, episode_id)
        return result

    result.verdict = parsed["verdict"]
    result.reason = parsed["reason"]
    result.finding_decisions = parsed["findings"]
    result.approved = result.verdict == "approve" or not block_on_hold
    _write_gate_adjudication_audit(settings, episode_id, result, artifact_name)
    logger.info(
        "Gate adjudication (%s) for %s: verdict=%s approved=%s (block_on_hold=%s)",
        gate_kind,
        episode_id,
        result.verdict,
        result.approved,
        block_on_hold,
    )
    return result


def adjudicate_quality_gate(
    session: Session,
    episode_id: str,
    settings: Settings,
    *,
    gate: dict | None = None,
) -> GateAdjudicationResult:
    """Ask an independent model to adjudicate a non-green translation gate.

    Writes an audit trail to ``gate_adjudication.json`` and returns a decision.
    When ``block_on_hold`` is False the pipeline continues regardless of the
    verdict (fully automatic operation); when True it continues only on an
    explicit ``approve``. An adjudication failure honours ``block_on_hold`` too.
    The gate document itself is never mutated — approval is recorded by the
    caller as an artifact-bound review, exactly like a manual approval.
    """
    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    config = resolve_qa_config(settings, episode) if episode else _default_qa_config(settings)
    route = _gate_adjudication_route(config)
    if route is None:
        return GateAdjudicationResult(
            performed=False, approved=False, reason="adjudication disabled"
        )

    block_on_hold = route["block_on_hold"]
    if gate is None:
        gate = load_quality_gate(settings, episode_id) or {}
    gate_sha256 = _quality_gate_sha256(settings, episode_id)
    open_findings = [
        f for f in gate.get("findings", []) if isinstance(f, dict) and f.get("status") == "open"
    ]
    result = GateAdjudicationResult(
        performed=True,
        block_on_hold=block_on_hold,
        open_finding_count=len(open_findings),
        provider=route["provider"],
        model=route["model"],
        gate_sha256=gate_sha256,
    )

    if not open_findings:
        result.approved = True
        result.verdict = "approve"
        result.reason = "no open findings to adjudicate"
        _write_gate_adjudication_audit(settings, episode_id, result)
        return result

    if episode is not None and _cost_exceeded(session, episode, settings):
        result.approved = not block_on_hold
        result.error = "cost limit reached before gate adjudication"
        result.reason = result.error
        _write_gate_adjudication_audit(settings, episode_id, result)
        return result

    _, target_narration = canonical_narration(settings, episode_id)
    findings_payload = [
        {
            "finding_id": f.get("finding_id"),
            "severity": f.get("severity"),
            "category": f.get("category"),
            "story_id": f.get("story_id"),
            "contradiction": bool(f.get("contradiction")),
            "source_excerpt": str(f.get("source_excerpt") or "")[:600],
            "target_excerpt": str(f.get("target_excerpt") or "")[:600],
            "explanation": str(f.get("explanation") or "")[:600],
            "required_action": str(f.get("required_action") or "")[:400],
        }
        for f in open_findings
    ]
    return _perform_gate_adjudication(
        settings,
        episode_id,
        route=route,
        gate_kind="translation_qa",
        gate_decision=gate.get("decision"),
        gate_reasons=gate.get("reasons", []),
        findings_payload=findings_payload,
        context={"target_narration": target_narration},
        artifact_name=GATE_ADJUDICATION_ARTIFACT,
        gate_sha256=gate_sha256,
    )


def _quality_gate_sha256(settings: Settings, episode_id: str) -> str:
    path = Path(settings.outputs_dir) / episode_id / QUALITY_GATE_ARTIFACT
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _current_adjudication(settings: Settings, episode_id: str) -> tuple[dict, dict] | None:
    """The adjudication audit and gate it covers, or None when it is not about this gate."""
    base = Path(settings.outputs_dir) / episode_id
    try:
        audit = json.loads((base / GATE_ADJUDICATION_ARTIFACT).read_text(encoding="utf-8"))
        gate_bytes = (base / QUALITY_GATE_ARTIFACT).read_bytes()
    except (OSError, ValueError):
        return None
    recorded = audit.get("gate_sha256")
    if recorded and recorded != hashlib.sha256(gate_bytes).hexdigest():
        return None
    try:
        gate = json.loads(gate_bytes)
    except ValueError:
        gate = {}
    if not recorded and gate.get("decision") == "green":
        return None
    return audit, gate


def _segment_story_map(settings: Settings, episode_id: str) -> dict[str, str]:
    """Transcript segment id -> story id, from ``stories.json``."""
    path = Path(settings.outputs_dir) / episode_id / "stories.json"
    try:
        stories = json.loads(path.read_text(encoding="utf-8")).get("stories") or []
    except (OSError, ValueError, AttributeError):
        return {}
    return {
        str(seg): str(story["story_id"])
        for story in stories
        if isinstance(story, dict) and story.get("story_id")
        for seg in story.get("source_segment_ids") or []
    }


def _finding_story_id(finding: dict, segment_story: dict[str, str]) -> str | None:
    """The finding's story, or the single story its transcript segments belong to.

    Transcript findings carry only segment ids; without this they could neither
    be repaired nor left out of the broadcast.
    """
    if finding.get("story_id"):
        return str(finding["story_id"])
    segments = list(finding.get("source_segment_ids") or []) + list(
        finding.get("segment_ids") or []
    )
    stories = {segment_story.get(str(seg)) for seg in segments}
    stories.discard(None)
    return stories.pop() if len(stories) == 1 else None


def adjudication_upheld_story_ids(settings: Settings, episode_id: str) -> set[str] | None:
    """Stories carrying a finding the current adjudication upheld in a clean 'hold'.

    Those stories still contain a confirmed meaning error after the automatic
    repairs, so the broadcast script leaves them out. None when there is no such
    hold, or when an upheld finding belongs to no story (it cannot be cut out).
    """
    current = _current_adjudication(settings, episode_id)
    if current is None:
        return None
    audit, gate = current
    if audit.get("verdict") != "hold" or audit.get("error"):
        return None
    upheld = {
        d.get("finding_id")
        for d in audit.get("finding_decisions") or []
        if d.get("decision") == "uphold"
    }
    if not upheld:
        return None
    segment_story = _segment_story_map(settings, episode_id)
    story_by_finding = {
        f.get("finding_id"): _finding_story_id(f, segment_story) for f in gate.get("findings") or []
    }
    stories = {story_by_finding.get(fid) for fid in upheld}
    if None in stories or "" in stories:
        return None
    return {str(s) for s in stories}


def _omitted_story_ids(settings: Settings, episode_id: str) -> set[str]:
    path = Path(settings.outputs_dir) / episode_id / "script_omissions.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {
        str(o.get("story_id"))
        for o in data.get("omitted") or []
        if o.get("decision") == "omitted" and o.get("story_id")
    }


def adjudication_publish_hold(settings: Settings, episode_id: str) -> str | None:
    """Why the automatic verdict on the current gate does not cover an unattended upload.

    With ``block_on_hold: false`` a 'hold' still lets the pipeline run on, but
    only a clean 'approve' of this very gate may publish without a person -- or
    a 'hold' whose upheld findings all sit in stories the broadcast leaves out,
    because then the confirmed error is never aired.
    """
    current = _current_adjudication(settings, episode_id)
    if current is None:
        return None
    audit, _gate = current
    if audit.get("verdict") == "approve" and not audit.get("error"):
        return None
    upheld_stories = adjudication_upheld_story_ids(settings, episode_id)
    if upheld_stories and upheld_stories <= _omitted_story_ids(settings, episode_id):
        logger.info(
            "Adjudication hold for %s only concerns omitted stories %s; not airing them",
            episode_id,
            ", ".join(sorted(upheld_stories)),
        )
        return None
    verdict = audit.get("verdict") or "failed"
    return f"translation adjudication {verdict}: {audit.get('reason') or ''}"[:300]


TRANSCRIPT_GATE_ADJUDICATION_ARTIFACT = "gate_adjudication_transcript_qa.json"


def adjudicate_transcript_qa_gate(
    session: Session,
    episode_id: str,
    settings: Settings,
    *,
    qa: dict | None = None,
) -> GateAdjudicationResult:
    """Independently adjudicate a blocking transcript-QA gate.

    Uses the same ``qa.gate_adjudication`` route/config as the translation gate
    so a single switch governs automatic gate decisions. Returns a decision the
    caller records as an artifact-bound ``transcript_qa`` approval.
    """
    from btcedu.core.transcript_qa import load_transcript_qa

    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    config = resolve_qa_config(settings, episode) if episode else _default_qa_config(settings)
    route = _gate_adjudication_route(config)
    if route is None:
        return GateAdjudicationResult(
            performed=False, approved=False, reason="adjudication disabled"
        )

    if qa is None:
        qa = load_transcript_qa(settings, episode_id) or {}
    findings = [
        f
        for f in qa.get("findings", [])
        if isinstance(f, dict) and (f.get("blocking") or f.get("severity") in {"major", "critical"})
    ]
    if episode is not None and _cost_exceeded(session, episode, settings):
        block_on_hold = route["block_on_hold"]
        result = GateAdjudicationResult(
            performed=True,
            block_on_hold=block_on_hold,
            open_finding_count=len(findings),
            provider=route["provider"],
            model=route["model"],
            approved=not block_on_hold,
            error="cost limit reached before gate adjudication",
            reason="cost limit reached before gate adjudication",
        )
        _write_gate_adjudication_audit(
            settings, episode_id, result, TRANSCRIPT_GATE_ADJUDICATION_ARTIFACT
        )
        return result

    findings_payload = [
        {
            "finding_id": f.get("finding_id"),
            "severity": f.get("severity"),
            "category": f.get("category"),
            "blocking": bool(f.get("blocking")),
            "message": str(f.get("message") or "")[:600],
            "primary_text": str(f.get("primary_text") or "")[:600],
            "corrected_text": str(f.get("corrected_text") or "")[:600],
        }
        for f in findings
    ]
    return _perform_gate_adjudication(
        settings,
        episode_id,
        route=route,
        gate_kind="transcript_qa",
        gate_decision=qa.get("status"),
        gate_reasons=[],
        findings_payload=findings_payload,
        context={},
        artifact_name=TRANSCRIPT_GATE_ADJUDICATION_ARTIFACT,
    )


def _write_gate_adjudication_audit(
    settings: Settings,
    episode_id: str,
    result: GateAdjudicationResult,
    artifact_name: str = GATE_ADJUDICATION_ARTIFACT,
) -> None:
    path = Path(settings.outputs_dir) / episode_id / artifact_name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "episode_id": episode_id,
                "timestamp": _utcnow().isoformat(),
                "provider": result.provider,
                "model": result.model,
                "verdict": result.verdict,
                "approved": result.approved,
                "block_on_hold": result.block_on_hold,
                "reason": result.reason,
                "open_finding_count": result.open_finding_count,
                "finding_decisions": result.finding_decisions,
                "cost_usd": result.cost_usd,
                "error": result.error,
                "gate_sha256": result.gate_sha256,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    result.audit_path = str(path)
