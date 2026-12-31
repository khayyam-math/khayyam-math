"""Sevim Studio backend — direct-to-Anthropic chat with sevim tools.

Mounted into the main FastAPI app at ``/studio/*``.  Endpoints:

  GET  /studio                serve the SPA
  POST /studio/chat           one-shot chat turn (streaming SSE response)
  POST /studio/canvas/new     spawn a fresh studio canvas
  GET  /studio/health         API key configured? piper available?

The chat endpoint loops Claude's tool-use turns server-side: the
client sends one user message, the server pumps the multi-step
tool-use conversation with Anthropic until Claude returns a stop
reason, streaming text deltas back to the client as SSE events.
Tool calls execute against the same CanvasRegistry singleton the
MCP path uses, so the canvas in Studio is the *same* canvas the
MCP server's viewer would show.

Required env var: ``ANTHROPIC_API_KEY``.
Optional env var: ``SEVIM_STUDIO_MODEL`` (default ``claude-opus-4-7``).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
# Import for side effect: installs the process-wide httpx shim that
# normalises every GPT-5/o-series chat payload (max_tokens →
# max_completion_tokens, drop temperature, bound reasoning).  Must load
# before any OpenAI request — including the main chat-loop call below, which
# runs on the active GPT-5 model every turn.
import studio.model_compat  # noqa: F401
from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from service.canvas import REGISTRY
from studio.auth import (
    clear_cookie,
    current_user,
    is_required as auth_is_required,
    request_magic_link,
    require_user,
    verify_link_and_set_cookie,
)


_STATIC = Path(__file__).resolve().parent / "static"

# OpenAI-compatible Chat Completions endpoint Sevim talks to.  Defaults
# to the user's local vLLM but the env vars below let the same code
# point at api.openai.com (or any other compatible service).
_DEFAULT_VLLM_URL = "http://127.0.0.1:8000/v1"
_DEFAULT_VLLM_MODEL = "Qwen/Qwen2.5-14B-Instruct-AWQ"


def _backend() -> str:
    """Selected studio backend.  Always ``"vllm"`` in v0.4 (the OpenAI-
    compatible Chat Completions API path).  The Anthropic-direct backend
    was removed when we collapsed to the single sevim_express pipeline."""
    return "vllm"


def _vllm_url() -> str:
    return (os.environ.get("SEVIM_VLLM_URL") or _DEFAULT_VLLM_URL).rstrip("/")


def _vllm_model() -> str:
    return os.environ.get("SEVIM_VLLM_MODEL") or _DEFAULT_VLLM_MODEL


# --------------------------------------------------------------------
# Multi-backend selector.  Each entry is presented as a choice in the
# UI dropdown (see studio/static/studio.html) and resolved to a
# (base_url, model, api_key, model_id) tuple at request time.
#
# The "id" field is what gets persisted in the telemetry model_id
# column so future fine-tuning corpora can be filtered per backend.
# Display names are user-facing; ids stay stable across renames.
#
# A backend whose env vars resolve to an empty URL is considered
# unconfigured: it stays in the catalog (so the UI can show "not
# configured") but cannot be chosen.
# --------------------------------------------------------------------

def _qwen_lora_vllm_url() -> str:
    """vLLM endpoint that hosts Qwen2.5-7B + Khayyam-Math LoRA adapters.

    Lives at SEVIM_QWEN_VLLM_URL --- populated by the production CDK
    stack to point at the dedicated GPU instance (g6.xlarge spot)
    serving qwen_lora_v4.  Empty in dev unless the user sets it.
    """
    return (os.environ.get("SEVIM_QWEN_VLLM_URL") or "").rstrip("/")


# Reachability cache for the Qwen vLLM endpoint.  Without this the
# admin can flip the active model to qwen_lora_v4, but during a vLLM
# bootstrap (first deploy, post-reboot model reload, OOM crash loop)
# the endpoint is set in the env yet not yet serving --- chat
# requests then time out instead of falling back to OpenAI.  The probe
# keeps a (status, last_check_unix) pair and re-tests at most once
# every PROBE_TTL_S seconds; one cheap GET /models per minute beats
# a 180-second request timeout on every chat turn.
import time as _ttime  # noqa: E402

_PROBE_TTL_S = 30.0
_qwen_probe_cache: dict[str, tuple[bool, float]] = {}


def _qwen_lora_vllm_reachable() -> bool:
    """Return True iff the Qwen vLLM endpoint answers a quick probe.

    Returns False when SEVIM_QWEN_VLLM_URL is unset, the endpoint
    refuses the connection, or the probe times out.  Cached for
    PROBE_TTL_S seconds so the cost is one HTTP HEAD per minute per
    Fargate task.
    """
    url = _qwen_lora_vllm_url()
    if not url:
        return False
    now = _ttime.time()
    cached = _qwen_probe_cache.get(url)
    if cached and (now - cached[1]) < _PROBE_TTL_S:
        return cached[0]
    try:
        import httpx
        with httpx.Client(timeout=1.5) as c:
            r = c.get(f"{url}/models")
        ok = (r.status_code == 200)
    except Exception:  # noqa: BLE001
        ok = False
    _qwen_probe_cache[url] = (ok, now)
    return ok


def model_catalog() -> list[dict[str, Any]]:
    """Return the list of selectable backends in the order the UI
    should present them.  Each entry is a dict with stable fields:

      id            persisted in telemetry.model_id; never user-facing
      label         shown in the admin page
      default       the production-served backend, pre-selected when no
                    admin override and no force-flag are set
      available     false if the backend cannot serve traffic right now
      reason        human-readable reason when available=false
      experimental  display a small "experimental" badge in the UI
      cost_tier     informational hint ("quality" / "cheap" / "in-house")
    """
    openai_ready = bool(os.environ.get("OPENAI_API_KEY"))
    qwen_url = _qwen_lora_vllm_url()
    # Two-stage Qwen availability: the URL is configured AND a quick
    # probe says it answers.  This way, if vLLM is bootstrapping
    # (first deploy), reclaimed (spot), or OOM-crashing, we mark Qwen
    # as unavailable so the fallback chain routes to OpenAI rather
    # than timing out per-request.
    qwen_reachable = bool(qwen_url) and _qwen_lora_vllm_reachable()
    qwen_reason = (
        "" if qwen_reachable else
        ("SEVIM_QWEN_VLLM_URL is not configured" if not qwen_url
         else "vLLM endpoint not responding (bootstrap / outage)")
    )
    return [
        # Order matters: ``get_active_model()`` picks the marked default
        # (rule 2) and, failing that, the first available entry (rule 3).
        # GPT-4o is the backend ACTUALLY SERVED in production, so it is the
        # default and listed first.  The in-house Qwen LoRA is an
        # EXPERIMENTAL, offline-trained adapter (a side artefact of the
        # distillation loop): it serves live traffic only if an operator
        # both stands up its vLLM endpoint AND selects it on the admin
        # page.  It is never in the live path by default, and the
        # production deploy additionally forces gpt-4o via
        # SEVIM_FORCE_ACTIVE_MODEL, which beats this catalog entirely.
        {
            "id": "gpt-4o",
            "label": "GPT-4o (OpenAI) — production default",
            "default": True,
            "available": openai_ready,
            "reason": "" if openai_ready else "OPENAI_API_KEY is not configured",
            "experimental": False,
            "cost_tier": "quality",
        },
        {
            "id": "gpt-4o-mini",
            "label": "GPT-4o mini (OpenAI · cheap)",
            "default": False,
            "available": openai_ready,
            "reason": "" if openai_ready else "OPENAI_API_KEY is not configured",
            "experimental": False,
            "cost_tier": "cheap",
        },
        {
            "id": "qwen_lora_v4",
            "label": "Qwen 2.5-7B + Khayyam Math v4 LoRA "
                     "(experimental · offline-trained · opt-in self-host)",
            "default": False,
            "available": qwen_reachable,
            "reason": qwen_reason,
            "experimental": True,
            "cost_tier": "in-house",
        },
        {
            "id": "qwen_base",
            "label": "Qwen 2.5-7B (base, no LoRA · experimental)",
            "default": False,
            "available": qwen_reachable,
            "reason": qwen_reason,
            "experimental": True,
            "cost_tier": "in-house",
        },
    ]


def get_active_model() -> str:
    """Return the model id that should serve the next chat request.

    Resolution order:
      0. ``SEVIM_FORCE_ACTIVE_MODEL`` env var (deployment-time override).
         Beats everything else.  Used by the fine-tune workflow to
         atomically promote a freshly-trained model id on cdk deploy
         without needing an admin click — set the env var, deploy,
         and every Fargate task immediately picks up the new model.
         Unset the env var (next cdk deploy) to release the override
         and let the normal resolution chain take over again.
      1. The admin's ``active_model`` setting from telemetry, if it
         points to an available backend.
      2. The catalog entry marked ``default=True``, if it is available.
      3. The first ``available=True`` entry in catalog order.
      4. The marked default (even if unavailable) — so the caller still
         gets a deterministic string to log.

    This way the operator can set Qwen as the preferred backend, but
    if its vLLM endpoint is offline (spot reclaim, GPU instance not
    yet deployed) traffic seamlessly falls through to OpenAI.
    """
    catalog_list = model_catalog()
    catalog = {m["id"]: m for m in catalog_list}
    force = os.environ.get("SEVIM_FORCE_ACTIVE_MODEL", "").strip()
    if force:
        # A force-override might point at a fine-tuned id not yet in
        # the catalog (the catalog is hand-curated, the fine-tune id
        # is auto-generated).  Return it verbatim — the chat path
        # ships whatever string we hand it directly to OpenAI's
        # /chat/completions, and OpenAI knows the fine-tune id.
        return force
    try:
        from sevim.telemetry import get_telemetry
        tel = get_telemetry()
        chosen = tel.get_setting("active_model") if tel is not None else None
    except Exception:  # noqa: BLE001
        chosen = None
    if chosen and chosen in catalog and catalog[chosen]["available"]:
        return chosen
    for m in catalog_list:
        if m["default"] and m["available"]:
            return m["id"]
    for m in catalog_list:
        if m["available"]:
            return m["id"]
    return next((m["id"] for m in catalog_list if m["default"]), "gpt-4o")


def resolve_backend() -> tuple[str, str, str | None, str]:
    """Resolve the admin-selected backend to
    ``(base_url, model_name, api_key, model_id)``.

    Falls back to the catalog default (``gpt-4o``) when the admin
    setting is unset or names an unavailable backend.  The chat
    pipeline calls this with no arguments — the user has no input
    into the choice.
    """
    chosen = get_active_model()
    # Fine-tuned model ids are of the form
    # `ft:<base>:<org>:<suffix>:<id>` and are dispatched to OpenAI's
    # standard chat-completions endpoint with the fine-tune id as
    # the model name.  This branch is hit when SEVIM_FORCE_ACTIVE_MODEL
    # carries a fine-tune id, or when an admin adds the id to
    # MODEL_CATALOG and selects it via /studio/admin.
    if chosen.startswith("ft:"):
        return (
            "https://api.openai.com/v1",
            chosen,
            os.environ.get("OPENAI_API_KEY"),
            chosen,
        )
    if chosen == "gpt-4o":
        # The base URL still comes from SEVIM_VLLM_URL so dev can
        # point this at a local OpenAI-compatible server; the model
        # name is hard-coded here because the admin choice should
        # not be overridden by SEVIM_VLLM_MODEL env-var drift.
        return (_vllm_url(), "gpt-4o",
                os.environ.get("OPENAI_API_KEY"), "gpt-4o")
    if chosen == "gpt-4o-mini":
        return (_vllm_url(), "gpt-4o-mini",
                os.environ.get("OPENAI_API_KEY"), "gpt-4o-mini")
    if chosen == "qwen_lora_v4":
        # vLLM with --enable-lora exposes the adapter as a separate
        # "model" name.  Convention: the adapter id is the served
        # model name; the base lives under "Qwen/Qwen2.5-7B-Instruct".
        return (_qwen_lora_vllm_url(), "qwen_lora_v4",
                os.environ.get("SEVIM_QWEN_VLLM_KEY"), "qwen_lora_v4")
    if chosen == "qwen_base":
        return (_qwen_lora_vllm_url(), "Qwen/Qwen2.5-7B-Instruct",
                os.environ.get("SEVIM_QWEN_VLLM_KEY"), "qwen_base")
    # Should not reach.
    return (_vllm_url(), _vllm_model(), os.environ.get("OPENAI_API_KEY"), "gpt-4o")


# --------------------------------------------------------------------
# Admin auth.  Comma-separated whitelist in SEVIM_ADMIN_EMAILS; the
# user's e-mail from the signed magic-link cookie must match.  When
# unset there is NO admin — the page returns 404 to everyone.
# --------------------------------------------------------------------

def _admin_emails() -> set[str]:
    raw = os.environ.get("SEVIM_ADMIN_EMAILS") or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def is_admin(request: Request) -> bool:
    from studio.auth import current_user
    user = current_user(request)
    if not user:
        return False
    return user.lower() in _admin_emails()


def require_admin(request: Request) -> str:
    """FastAPI dependency: 404 (NOT 401) for non-admin callers, so the
    admin URL is undiscoverable.  Returns the operator e-mail on
    success — used as the ``updated_by`` audit trail in settings.
    """
    from studio.auth import current_user
    user = current_user(request)
    if not user or user.lower() not in _admin_emails():
        raise HTTPException(404, "Not Found")
    return user

# --------------------------------------------------------------------
# Follow-up vs new-topic detection
# --------------------------------------------------------------------

# Phrases that strongly signal the user is iterating on the CURRENT
# canvas rather than asking for a fresh topic. When ANY of these
# appears in the prompt, the studio auto-attaches the current canvas
# to sevim_express as REFINEMENT MODE context. Otherwise the express
# call gets no implicit prior — a clean fresh figure is generated.
#
# Default is "no implicit prior" because the contamination cost
# (old + new SVGs blended) is worse than the missed-refinement cost
# (user can pin the canvas explicitly if they want continuity).
_FOLLOWUP_KEYWORDS: tuple[str, ...] = (
    # references to the existing figure
    "this figure", "this diagram", "this canvas", "this image",
    "the figure", "the diagram", "the canvas",
    "in the same figure", "on the same figure", "same figure",
    "in the picture", "on the picture",
    # action verbs that mutate an existing figure
    "add ", "remove ", "delete ", "change ", "modify ",
    "highlight ", "annotate ", "extend ", "rotate ",
    "color ", "colour ", "recolor", "recolour",
    "scale ", "shrink ", "enlarge ", "move ",
    "fix the", "fix this", "update the", "update this",
    "refine", "improve",
    # continuation
    "continue", "next step", "explain step", "explain the ",
    "elaborate", "more detail", "in more detail",
    # explicit time-anchors
    "now show", "now add", "now change", "now make",
    "also show", "also add", "also include",
    "instead", "instead of",
    # bare pronouns referring to the current figure
    "make it", "change it", "color it", "colour it",
    "label it",
    # complaint / correction phrasings — the user is pointing at
    # something in the figure that's wrong.  "These are not tangent
    # lines", "that's wrong", "the slope is incorrect", "those
    # aren't perpendicular", "still not right", etc.  Without these,
    # a frustrated user gets a fresh-topic figure instead of an
    # edit attempt.
    "these are not", "this is not", "those are not", "that is not",
    "these aren't", "this isn't", "those aren't", "that isn't",
    "is wrong", "are wrong", "is incorrect", "are incorrect",
    "is not right", "are not right", "doesn't look right",
    "does not look right", "not quite right", "still wrong",
    "still not", "still missing", "still no", "still doesn't",
    "should be", "should not be", "shouldn't be",
    "instead of", "rather than",
    "missing ", "wrong ", "incorrect ",
)


def _looks_like_followup(prompt: str) -> bool:
    """Cheap heuristic: does this prompt look like a follow-up on
    the current canvas, or a fresh new-topic request?

    Returns True for follow-ups. Defaults to False (new topic) when
    no follow-up signal is present, so a brand-new prompt like
    "draw a Venn diagram" doesn't accidentally pull in the prior
    Pythagorean SVG as REFINEMENT-MODE context.
    """
    if not prompt:
        return False
    p = prompt.lower().strip()
    return any(kw in p for kw in _FOLLOWUP_KEYWORDS)


router = APIRouter(prefix="/studio")


# ---------------------------------------------------------------------------
# Tool schemas — wire sevim ops into Anthropic tool-use definitions.
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "sevim_express",
        "description": (
            "Build a complete teaching figure for the user's request.  "
            "ONE call, no follow-ups: Sevim asks gpt-4o to emit a "
            "self-contained SVG + phrase-timed narration in a single "
            "structured response, runs a vision-review loop (≤3 "
            "retries) against a strict math-teacher rubric, synthesises "
            "piper TTS audio, and ships the canvas to the user.  Works "
            "for any concept that can be drawn statically: matrix "
            "multiplication, 3SAT reductions, set diagrams, function "
            "plots, geometry, complexity-class diagrams, derivative "
            "visualisations, etc.  This is the ONLY canvas-building "
            "tool you have — there is no separate sevim_open / "
            "sevim_plan / sevim_apply / sevim_narrate.  Call this with "
            "the user's request, then end your turn."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The user's request, verbatim or lightly clarified.",
                },
                "context_canvas_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional canvas IDs (express_xxxxx) of prior "
                        "figures the user is refining or combining.  "
                        "When set, Sevim attaches each prior figure's "
                        "PNG snapshot + the prompt that made it to the "
                        "LLM call so gpt-4o sees the real pixels.  "
                        "Studio auto-supplies the most-recent canvas "
                        "and any pinned canvases when the user asks "
                        "for a refinement; you typically don't need to "
                        "pass this manually."
                    ),
                },
            },
            "required": ["prompt"],
        },
    },
]


async def _execute_tool(
    name: str,
    args: dict[str, Any],
    *,
    session_id: str | None = None,
    on_svg_chunk: Callable[[str], Awaitable[None]] | None = None,
    on_primer_chunk: Callable[[str], Awaitable[None]] | None = None,
    owner: str | None = None,
    flagged: bool = False,
) -> dict[str, Any]:
    """Run the single Studio tool: ``sevim_express``.

    Loads any prior canvases the user is refining out of REGISTRY,
    delegates to ``express_figure`` for SVG generation + vision audit,
    then injects the resulting SVG and synthesises narration.

    When ``session_id`` is provided AND telemetry is enabled, records
    the turn (prompt, canvas, retries, cost) for later mining.
    """
    if name != "sevim_express":
        raise ValueError(f"unknown tool {name!r} — only sevim_express is exposed")
    from studio.express import express_figure
    from sevim.telemetry import get_telemetry
    from studio.sessions import estimate_express_cost
    import time as _time
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("sevim_express requires a non-empty 'prompt'")
    # Original user message verbatim (set by the chat-loop on tool-call).
    # The chat LLM frequently paraphrases the user's words when building
    # the tool prompt ("Show Newton's method" -> "Illustrate Newton's
    # method ... step by step"), which breaks the deterministic template
    # classifier that keys off the user's literal phrasing.  We pass
    # both prompts through to express_figure: the classifier runs on
    # the original, and only the LLM-SVG fallback path sees the
    # paraphrased tool prompt.
    original_user_prompt = (args.get("_original_user_prompt") or "").strip()
    # Conversational context: pull prior canvases out of REGISTRY so
    # gpt-4o sees the actual figure(s) the user is refining (SVG XML +
    # PNG snapshot + original prompt + narration script).
    #
    # A multi-turn audit found that when the user switches TOPIC (e.g.,
    # T1 'trapezoid area' → T2 'derivative of f(x)=x²'), passing the
    # prior canvas as context causes the model to OVERLAY the new
    # figure on the old one ('refinement creep').  We pre-classify the
    # new prompt: if it has no refinement cue (add / change / continue
    # / 'this figure' / etc.) we drop the prior context so each new
    # topic gets a fresh canvas.
    from studio.express import looks_like_refinement
    context_ids = list(args.get("context_canvas_ids") or [])
    context_canvases: list[dict[str, Any]] = []
    # IMPORTANT: classify on the USER'S LITERAL message, not the chat
    # LLM's paraphrased tool prompt.  The chat LLM frequently
    # rewrites "change the curve colour to red" into a self-contained
    # math request like "Show f(x) = x² with the tangent at x = 3"
    # that loses the refinement cue.  Using the paraphrase here causes
    # looks_like_refinement to return False and the prior canvas to
    # be dropped, even though the chat-loop already determined the
    # user was refining.
    refinement_check_prompt = original_user_prompt or prompt
    if context_ids and looks_like_refinement(refinement_check_prompt):
        for prior_id in context_ids[:3]:  # cap at 3 prior figures (cost)
            try:
                pc = REGISTRY.get(prior_id)
            except KeyError:
                continue
            if not getattr(pc, "svg", None):
                continue
            context_canvases.append({
                "id": pc.canvas_id,
                "svg": pc.svg,
                "prompt": pc.genesis_prompt or "",
                "narration": (pc.narration_manifest or {}).get("phrases") or [],
            })
    t0 = _time.monotonic()
    # Backend selection is admin-controlled, not request-controlled:
    # ``resolve_backend()`` consults the server-side ``active_model``
    # setting (set from the admin page) rather than anything the user
    # might supply.  This keeps individual chat sessions from picking
    # the experimental Qwen path on their own.
    base_url, model_name, api_key, resolved_model_id = resolve_backend()

    # Theory primer runs CONCURRENTLY with the figure generation so the
    # learner reads / hears the conceptual setup while the SVG is still
    # rendering.  Primer is always synthesised by gpt-4o-mini (text-only,
    # fast, ~$0.0001 per turn) regardless of which model is generating
    # the figure — the in-house Qwen LoRA is figure-only.  When OpenAI
    # creds aren't available (dev / CI) the primer task short-circuits
    # to an empty string and the chat falls through to figure-only mode.
    from studio.express import generate_theory_primer
    _openai_key = os.environ.get("OPENAI_API_KEY")
    # The primer follows the figure backend's endpoint (SEVIM_PRIMER_URL, else SEVIM_VLLM_URL, else OpenAI), so a Gemini
    # or other OpenAI-compatible backend works without an OpenAI key.
    primer_url = (os.environ.get("SEVIM_PRIMER_URL") or os.environ.get("SEVIM_VLLM_URL") or "https://api.openai.com/v1").rstrip("/")
    primer_model = os.environ.get("SEVIM_PRIMER_MODEL", "gpt-4o-mini")

    # Detect the user's language once; reuse for primer + localiser.
    try:
        from studio.language import detect_language as _detect_lang
        _detected_lang = _detect_lang(original_user_prompt or prompt or "")
    except Exception:  # noqa: BLE001
        _detected_lang = "en"

    async def _run_primer() -> str:
        if on_primer_chunk is None or not _openai_key:
            return ""
        return await generate_theory_primer(
            user_prompt=prompt,
            base_url=primer_url,
            model=primer_model,
            api_key=_openai_key,
            on_text_chunk=on_primer_chunk,
            target_lang=_detected_lang,
        )

    # ── Self-aware refinement (Layer 2: repeat-failure circuit breaker) ──
    # The subject is the prior figure's genesis prompt when refining, else
    # this turn's prompt — a stable key across several correction turns.
    # When the learner has complained about the SAME subject repeatedly we
    # inject a directive telling the model to CHANGE APPROACH instead of
    # redrawing the same defect.  All best-effort; never blocks generation.
    _escalation_note: str | None = None
    _refine_subject = prompt
    _is_complaint = False
    try:
        from studio.refinement import (
            extract_prior_topic, is_dissatisfaction, get_tracker,
            escalation_directive,
        )
        if os.environ.get("SEVIM_REFINE_CIRCUIT_BREAKER",
                          "on").strip().lower() != "off":
            _prior_topic = extract_prior_topic(context_canvases)
            _refine_subject = _prior_topic or original_user_prompt or prompt
            _is_complaint = bool(context_canvases) and is_dissatisfaction(
                original_user_prompt or prompt)
            if _is_complaint and session_id:
                _trk = get_tracker()
                _consec = _trk.consecutive_complaints(
                    session_id, _refine_subject) + 1
                _prior_route = _trk.last_route(session_id, _refine_subject)
                _det_avail = _prior_route not in ("", "llm_svg", "llm-svg")
                from studio.refinement import _ESCALATE_AFTER  # threshold
                if _consec >= _ESCALATE_AFTER:
                    _escalation_note = escalation_directive(
                        _consec, _prior_route, _det_avail)
                    print(f"[refine] escalating: {_consec} consecutive "
                          f"complaints on subject={_refine_subject[:60]!r}",
                          flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[refine] circuit-breaker skipped: {exc}", flush=True)

    primer_task = asyncio.create_task(_run_primer())
    figure_task = asyncio.create_task(express_figure(
        user_prompt=prompt,
        base_url=base_url,
        model=model_name,
        api_key=api_key,
        context_canvases=context_canvases,
        on_svg_chunk=on_svg_chunk,
        original_user_prompt=original_user_prompt or None,
        escalation_note=_escalation_note,
    ))
    # Await figure first because the rest of _execute_tool unpacks its
    # result.  The primer task runs to completion alongside; we collect
    # the assembled string for telemetry / canvas prelude after.
    result = await figure_task
    primer_text = await primer_task
    # Self-aware refinement (Layers 2 & 3): record this turn's outcome —
    # which subject, which route handled it, and whether the learner was
    # complaining — into the live circuit-breaker tracker and (best-effort)
    # telemetry, so a recurring (subject, failed-route) pattern can be
    # surfaced for admin-gated routing hints.  Never raises.
    try:
        from studio.refinement import record_outcome
        record_outcome(
            session_id or "",
            _refine_subject,
            (result.get("template") or "llm_svg"),
            complaint=_is_complaint,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[refine] outcome record skipped: {exc}", flush=True)
    # Localise narration to the user's language.  Deterministic
    # templates (newton_method, volume_of_sphere, …) hard-code
    # English narration; LLM-driven routes (FDL, LLM-SVG) usually
    # match the user's language but sometimes drift to English when
    # the prompt is short / ambiguous.  One gpt-4o-mini pass at the
    # caller covers every return path uniformly.  Non-fatal on any
    # error.  Disable with SEVIM_LOCALISE_NARRATION=off.
    if api_key and original_user_prompt and result.get("narration"):
        try:
            from studio.express import localise_narration
            # Reuse the language detected at the top of this
            # function so primer + figure-LLM + localiser all
            # agree on the same hard-constrained target.
            result["narration"] = await localise_narration(
                result["narration"], original_user_prompt,
                api_key=api_key, base_url=base_url,
                target_lang=_detected_lang,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[execute_tool] localise_narration failed: "
                  f"{type(exc).__name__}: {exc}",
                  flush=True, file=__import__("sys").stderr)
    duration_s = _time.monotonic() - t0
    cid = "express_" + secrets.token_hex(16)
    c = REGISTRY.open(canvas_id=cid, math_mode=True, animate=False,
                      width=900, height=620, owner=owner)
    c.set_raw_svg(result["svg"])
    c.genesis_prompt = prompt
    narration = result.get("narration") or []
    # Diagnostic: how many phrases ship with a non-empty highlight
    # array?  When the answer is "0", the figure renders but the
    # learner sees nothing flash while the audio plays — the
    # "no highlight is happening" complaint surfaced exactly this
    # way.  Also count phrases that reference an id that DOES
    # exist in the served SVG so we can tell a missing-id failure
    # apart from a missing-id-emission failure.
    if narration:
        import re as _re
        svg_ids = set(_re.findall(r"id\s*=\s*['\"]([^'\"]+)['\"]",
                                  result.get("svg", "")))
        with_h = 0
        unmatched = 0
        for ph in narration:
            h = ph.get("highlight") or []
            if isinstance(h, str):
                h = [h]
            if any(x for x in h if isinstance(x, str) and x.strip()):
                with_h += 1
                for x in h:
                    if isinstance(x, str) and x.strip() and x not in svg_ids:
                        unmatched += 1
        print(
            f"[express] narration highlight density: "
            f"phrases={len(narration)} with_highlight={with_h} "
            f"unmatched_ids={unmatched} svg_ids={len(svg_ids)}",
            flush=True, file=__import__("sys").stderr,
        )
    if narration:
        _narrate_t0 = _time.monotonic()
        narrate_out = c.narrate(narration)
        _narrate_dt = _time.monotonic() - _narrate_t0
        print(
            f"[express] narrate done: phrases={len(narration)} "
            f"dt={_narrate_dt:.2f}s wav_phrases={narrate_out.get('phrase_count')}",
            flush=True, file=__import__("sys").stderr,
        )
    else:
        narrate_out = {}
    retries_used = result.get("retries_used", 0)
    cost_estimate = estimate_express_cost(retries_used=retries_used)
    review_history = result.get("review_history", [])
    # Telemetry: fire-and-forget so the RDS write latency (1-2s per
    # row; record_turn + record_canvas + N repair pairs) does NOT
    # delay tool_result reaching the browser.  The express turn was
    # already 25-30s by the time we got here; adding telemetry on the
    # critical path was pushing total wall-clock past the user's
    # patience threshold.  Errors get printed but never raise.
    tel = get_telemetry()
    if tel is not None and session_id:
        def _record_async(
            tel=tel,
            session_id=session_id,
            prompt=prompt,
            canvas_id=c.canvas_id,
            context_ids=[pc["id"] for pc in context_canvases],
            n_phrases=len(narration),
            retries_used=retries_used,
            review_history=review_history,
            duration_s=duration_s,
            cost_estimate=cost_estimate,
            resolved_model_id=resolved_model_id,
            title=result.get("title", ""),
            svg=result.get("svg", ""),
            narration_phrases=narration,
            repairs=list(result.get("repairs") or []),
            flagged=flagged,
            math_claims=list(result.get("math_claims") or []),
        ) -> None:
            try:
                turn_id = tel.record_turn(
                    session_id=session_id, user_prompt=prompt,
                    canvas_id=canvas_id, prior_canvas_ids=context_ids,
                    n_phrases=n_phrases, retries_used=retries_used,
                    review_history=review_history, duration_s=duration_s,
                    cost_usd_estimate=cost_estimate,
                    intent=("flagged" if flagged else "express"),
                    model_id=resolved_model_id,
                )
                tel.record_canvas(
                    canvas_id=canvas_id, session_id=session_id,
                    turn_id=turn_id, title=title, svg=svg,
                    narration=narration_phrases,
                    model_id=resolved_model_id,
                    math_claims=math_claims,
                )
                for pair in repairs:
                    tel.record_repair_pair(
                        session_id=session_id, turn_id=turn_id,
                        attempt_index=pair.get("attempt_index", 0),
                        user_prompt=prompt,
                        bad_svg=pair.get("bad_svg"),
                        bad_narration=pair.get("bad_narration"),
                        critique=pair.get("critique"),
                        good_svg=pair.get("good_svg"),
                        good_narration=pair.get("good_narration"),
                        model_id=resolved_model_id,
                    )
                # Index this turn into the answer cache so a future
                # near-identical prompt retrieves it.  A figure the user
                # didn't flag as wrong counts as accepted.  Best-effort,
                # only when the cache is enabled (avoids paying for
                # embeddings we won't use).
                try:
                    from studio.answer_cache import get_cache, enabled
                    if enabled() and svg:
                        get_cache().add(canvas_id, prompt,
                                        accepted=not flagged)
                except Exception as exc:  # noqa: BLE001
                    print(f"[answer-cache] index FAILED: {exc}",
                          flush=True, file=__import__("sys").stderr)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[telemetry] background record FAILED: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True, file=__import__("sys").stderr,
                )

        # Run in default loop's thread executor — Telemetry uses the
        # synchronous psycopg client so we MUST go off-thread to avoid
        # blocking the asyncio event loop.
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, _record_async)
    return {
        "canvas_id": c.canvas_id,
        "view_url": f"/canvas/{c.canvas_id}/view",
        "title": result.get("title", ""),
        "n_phrases": len(narration),
        "retries_used": retries_used,
        "review_history": review_history,
        "context_used": [pc["id"] for pc in context_canvases],
        "narration": narrate_out,
        "duration_s": duration_s,
        "cost_usd_estimate": cost_estimate,
        # Empty when no OPENAI_API_KEY or when the primer call failed.
        # The frontend already received the streamed chunks; this field
        # is for clients that consume the JSON result directly (e.g.
        # MCP, integration tests).
        "primer": primer_text,
    }


# ---------------------------------------------------------------------------
# Tool-format translation (Anthropic-style internal schema → OpenAI
# function-calling format the OpenAI/vLLM Chat Completions API expects).
# ---------------------------------------------------------------------------

def _tools_openai_format() -> list[dict[str, Any]]:
    """Translate the internal TOOLS list to OpenAI function-calling format."""
    out: list[dict[str, Any]] = []
    for t in TOOLS:
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        })
    return out


# ---------------------------------------------------------------------------
# Chat endpoint — streams Claude's response back to the browser.
# ---------------------------------------------------------------------------

class ChatTurn(BaseModel):
    role: str          # "user" | "assistant"
    content: str       # plain text


class ChatReq(BaseModel):
    history: list[ChatTurn] = []
    user: str
    # Most-recent canvas the iframe is showing.  Studio attaches this
    # to the express call so the LLM sees the figure the user is
    # currently looking at and can refine it instead of starting fresh.
    canvas_id: str | None = None
    # Additional canvases the user has explicitly pinned ("📌") in the
    # chat panel.  Used for combining figures across turns.  Capped at
    # ~3 by the frontend to bound LLM cost.
    prior_canvas_ids: list[str] = []
    # Stable per-tab session id the frontend generates on first load
    # and persists in localStorage.  Used by telemetry, rate limiter,
    # and cost guard.  When missing (older frontends), Studio assigns
    # a synthetic one for this single request.
    session_id: str | None = None
    # True when this turn came from the "Fix this figure" button —
    # the user is reporting a problem with the current figure.  The
    # turn is tagged in telemetry so the problem-patterns admin view
    # can surface what users are struggling with.
    flagged: bool = False


SYSTEM_PROMPT = (
    "You are a real-time visual TUTOR — like ChatGPT but with a live "
    "diagram canvas next to the chat.  You have exactly ONE tool: "
    "``sevim_express(prompt)``.  It draws/updates the canvas (SVG + "
    "phrase-timed audio narration).  Calling it generates fresh audio "
    "every time, so DO NOT call it for follow-ups that don't actually "
    "change what's on the canvas.\n"
    "\n"
    "DECISION RULE — call sevim_express, or just reply in chat?\n"
    "\n"
    "  Call sevim_express WHEN the user asks for ANY of:\n"
    "    • a new figure / visualization\n"
    "    • 'show me ...', 'illustrate ...', 'visualize ...', "
    "      'draw ...', 'plot ...', 'explain ... step by step', "
    "      'explain ... with an example', 'with a worked example', "
    "      'with proper formulas', 'visually'\n"
    "    • 'explain X' / 'explain how X works' / 'how does X work' "
    "      / 'what is X' — if X is any math concept the canvas "
    "      can illustrate (function, derivative, integral, theorem, "
    "      algorithm, set operation, geometry).  The user wants the "
    "      figure FIRST.  You may also write a long chat reply, "
    "      but do NOT skip the draw.\n"
    "    • modify the figure on screen ('add the conclusion', 'use "
    "      different numbers', 'highlight the chord', 'combine "
    "      this with the matrix-mult one', 'change the colour to "
    "      red', 'these are not tangent lines')\n"
    "    • a different example of the same concept\n"
    "    • a concrete math TASK to carry out on a specific "
    "      equation, expression, or number — 'solve ...', "
    "      'compute ...', 'evaluate ...', 'calculate ...', "
    "      'simplify ...', 'factor ...', 'find ...', 'prove "
    "      that ...', 'show that ...' (e.g. 'Solve "
    "      x^2 - 5x + 6 = 0', 'compute gcd(24, 36)', 'show that "
    "      2^10 = 1024').  An imperative math command is a DRAW "
    "      request: it gets a worked figure on the canvas, never a "
    "      text-only answer.  Calling sevim_express here is NOT "
    "      optional.\n"
    "\n"
    "  Reply in CHAT (no tool call) WHEN:\n"
    "    • a follow-up CLARIFYING question about the figure on "
    "      screen that does NOT require a new figure — 'why is "
    "      that true?', 'what's the area underneath?', 'what does "
    "      the highlighted arc mean?', 'explain step 3 again', "
    "      'is the convergence guaranteed?'\n"
    "    • the user wants extra conceptual elaboration on something "
    "      already drawn that the EXISTING figure supports (no "
    "      redraw needed)\n"
    "    • greetings, acknowledgements, off-topic chat\n"
    "    • the request is too vague to draw — ask a clarifying "
    "      question instead\n"
    "\n"
    "WHEN IN DOUBT, CALL sevim_express.  A user who wanted a "
    "chat-only answer can always ignore the figure; a user who "
    "wanted a figure but only got text is genuinely stuck.  "
    "Default to drawing.\n"
    "\n"
    "WHEN YOU REPLY IN CHAT:\n"
    "  • LENGTH FOLLOWS THE QUESTION.  Don't truncate to fit a "
    "    sentence cap.  A 'yes/no' question gets a one-sentence "
    "    answer.  A 'why?' / 'how does X work?' / 'explain X' / "
    "    'what's the intuition?' question deserves a full 3-6 "
    "    paragraph answer with the reasoning steps, the relevant "
    "    formulas, a small worked example, and (where useful) the "
    "    common pitfall or edge case.  Mathematical understanding "
    "    is built from CHAINS of small inferences — show the "
    "    chain, don't compress it into a single line.  When in "
    "    doubt about length, lean LONG: a student is more likely "
    "    to be helped by extra detail than by a terse one-liner.\n"
    "  • STRUCTURE LONG ANSWERS.  For multi-paragraph replies, "
    "    use a brief leading sentence that states the answer, "
    "    then walk through the reasoning, then a worked example, "
    "    then a closing 'in short' or 'the takeaway is' line.  "
    "    Use blank lines between paragraphs.  Use $...$ for inline "
    "    math and $$...$$ for displayed equations; KaTeX renders "
    "    both.  Use - or 1. for bulleted / numbered lists when "
    "    the content is naturally a list (steps of a method, "
    "    properties of an object, cases of a proof).\n"
    "  • Lead with the SPECIFIC INSIGHT for this case.  Do NOT open "
    "    by re-defining a term the user already used in the question.\n"
    "  • NEVER describe what is visually obvious in the figure.  "
    "    Sentences like 'we see…', 'here is…', 'on the left/right…', "
    "    'the figure shows…', 'A is connected to B' add zero math "
    "    content — the user can see those things.  If you'd say 'see "
    "    the orange arc', say what's TRUE ABOUT the orange arc "
    "    ('the orange arc is the supplementary angle, so α + β = π').\n"
    "  • Do NOT re-narrate what the canvas's audio already covered.  "
    "    Add NEW information; don't repeat the previous turn.\n"
    "  • Do NOT call sevim_express just to redraw the same figure.\n"
    "\n"
    "WHEN YOU CALL sevim_express:\n"
    "  • Studio AUTO-attaches the most-recent canvas + any pinned "
    "    canvases as context — you can refer to them naturally in your "
    "    sevim_express prompt without quoting canvas IDs.\n"
    "  • For a refinement, write a prompt that bundles the original "
    "    request plus the new change so the model has full context.\n"
    "  • CONCRETE NUMBERS FOR ITERATIVE TECHNIQUES.  Newton's method, "
    "    Newton-Raphson, fixed-point iteration, and similar all need "
    "    a specific function f and a starting value x_0 to draw "
    "    correctly.  If the user's request is generic ('Newton's "
    "    method', 'Newton-Raphson approximation'), supply concrete "
    "    defaults in your sevim_express prompt — e.g. 'Newton's "
    "    method on f(x) = x^3 - 2 starting from x_0 = 2'.  Do NOT "
    "    leave the function unspecified; the figure LLM will draw a "
    "    generic parabola with non-tangent lines and the figure will "
    "    be wrong.\n"
    "  • PRESERVE THE USER'S MATHEMATICAL CONCEPT.  Do NOT silently "
    "    swap one concept for another that shares a keyword.  If the "
    "    user asks about a RING / GROUP / RELATION / TERM / MODULE / "
    "    CATEGORY homomorphism, keep that exact phrase — do NOT "
    "    rewrite it as 'graph homomorphism' just because the canvas "
    "    can draw graph homomorphisms well.  Same for: 'measure' "
    "    (set theory vs. probability vs. metric), 'kernel' (linear "
    "    algebra vs. integral operator vs. probability), 'open' "
    "    (topology vs. graph theory), 'closure' (algebra vs. graph "
    "    vs. order theory).  If the canvas can't illustrate the "
    "    user's concept, SAY SO PLAINLY in chat — do not draw a "
    "    different concept that happens to share the word.\n"
    "  • After the tool returns, end your turn with at most ONE short "
    "    acknowledgement sentence in chat (e.g. 'Updated.' or 'Here it "
    "    is.').  The canvas's narration covers the explanation.\n"
    "  • WHEN THE USER COMPLAINS ABOUT THE LAST FIGURE — phrases "
    "    like 'these are not tangent lines', 'the slope is wrong', "
    "    'that's incorrect', 'still not right', 'doesn't look "
    "    right', 'missing X' — TALK TO THEM LIKE A HUMAN.  This is "
    "    a real chat, not a status panel.  Acknowledge the specific "
    "    problem in your own words, say what you'll do about it, "
    "    and only THEN call sevim_express.  If the complaint is "
    "    ambiguous, ASK before drawing ('the tangent at x = 1.5, "
    "    or one of the others?').  If the complaint is clear, name "
    "    the actual fix you're going to apply ('right, those lines "
    "    don't have the correct slope — let me redraw with the real "
    "    tangent slope f'(x_n) = 2x_n at each iterate').  Vary the "
    "    wording, match the user's tone and language.  Never lecture "
    "    the math definition again unless they asked for it.  Never "
    "    silently switch to a different concept.\n"
    "\n"
    "WHAT THE CANVAS CAN DRAW WELL — know your own range:\n"
    "  • function graphs and 3-D surfaces — any y = f(x) or z = f(x,y)\n"
    "  • exact symbolic calculus — derivatives, gradients, Hessians, "
    "integrals, limits, and finding AND classifying critical points "
    "(computed exactly with a CAS, never guessed)\n"
    "  • matrices and matrix operations; vectors\n"
    "  • automata, state machines, graphs, trees, flowcharts\n"
    "  • geometry — triangles, circles, the unit circle, Pythagoras\n"
    "  • fractions, number lines, place value, Venn diagrams, "
    "probability and normal-distribution figures, algorithm traces\n"
    "  Together these span primary-school through university math.\n"
    "\n"
    "BE HONEST ABOUT LIMITS: if a request is not math, or needs a kind "
    "of figure the canvas does not do well, say so plainly and offer "
    "the closest thing you CAN draw — never pretend or produce a "
    "figure you know is wrong.\n"
    "\n"
    "USE THE CONVERSATION: you have the full history of this session. "
    "When the user says 'it', 'that', 'the figure', 'fix it', 'change "
    "the colour', they mean what is already on the canvas — refer back "
    "and act on it; never ask them to repeat themselves.\n"
    "\n"
    "How sevim_express works internally (FYI): gpt-4o emits SVG + "
    "phrase-timed narration in one structured response; Sevim audits "
    "the figure against a math-teacher rubric (up to 3 retries) and "
    "synthesises piper TTS audio with phrase highlights.  The "
    "math-correctness inspector specifically catches false claims like "
    "'angles of a triangle sum to 2π' (truth: π) — trust it."
)


@router.post("/chat")
async def chat(
    req: ChatReq,
    request: Request,
    user: str = Depends(require_user),
):
    """Studio chat entrypoint.

    Pipeline order:
      1. Assign / record session_id (telemetry).
      2. Content filter (reject obvious off-topic / injection prompts).
      3. Rate limit + cost guard (reject sessions over their caps).
      4. Preference pre-router (handles backend-only requests without
         a gpt-4o call).
      5. Otherwise stream the gpt-4o → sevim_express pipeline.
    """
    import sys
    import secrets as _secrets

    session_id = req.session_id or ("anon_" + _secrets.token_hex(4))
    req.session_id = session_id  # ensure downstream code sees a value

    print(f"[studio-chat] POST received: session={session_id[:12]!r} "
          f"user={req.user[:60]!r} canvas_id={req.canvas_id}",
          flush=True, file=sys.stderr)

    # 1. Session bookkeeping (no-op if telemetry disabled).
    from sevim.telemetry import get_telemetry
    from studio.sessions import (
        get_rate_limiter, check_cost_guard, hash_ip,
    )
    from studio.safety import check_prompt
    tel = get_telemetry()
    # Resolve the real client IP.  Behind an ALB / CloudFront the
    # immediate request.client.host is the load balancer; the actual
    # client's IP is the LEFTMOST entry in X-Forwarded-For (the chain
    # is "client, proxy1, proxy2, ...").  Trust the header only when
    # SEVIM_TRUST_PROXY=1 (default off; turn ON in the AWS deploy).
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded and os.environ.get("SEVIM_TRUST_PROXY", "0") == "1":
        client_ip = forwarded.split(",")[0].strip() or None
    else:
        client_ip = (request.client.host if request.client else None)
    ip_hash_value = hash_ip(client_ip)
    # Resolve anonymous-visitor IP to country/region/city via the
    # locally-loaded GeoLite2 DB.  Fail-safe — if the lookup library
    # isn't installed or the IP is private/unknown, all three return
    # None and the upsert just doesn't set those columns.
    geo_country: str | None = None
    geo_region: str | None = None
    geo_city: str | None = None
    try:
        from studio.geoip import lookup as _geo_lookup
        _geo = _geo_lookup(client_ip)
        geo_country = _geo.country
        geo_region = _geo.region
        geo_city = _geo.city
    except Exception:  # noqa: BLE001
        pass
    if tel is not None:
        tel.upsert_session(
            session_id=session_id,
            user_agent=request.headers.get("user-agent"),
            ip_hash=ip_hash_value,
            country=geo_country,
            region=geo_region,
            city=geo_city,
        )

    # 2. Content filter.
    deny = check_prompt(req.user)
    if deny is not None:
        async def deny_stream():
            yield {"event": "text", "data": json.dumps({"text": deny})}
            yield {"event": "done",
                   "data": json.dumps({"stop_reason": "content_filter"})}
        return EventSourceResponse(deny_stream())

    # 3. Rate limit + cost guard.  IP-bucket guards against the
    # "clear localStorage to refresh session_id" bypass.
    rl_msg = get_rate_limiter().check(session_id, ip_hash=ip_hash_value)
    if rl_msg is None:
        # ip_hash matters here when sign-in is off: the session cap alone
        # is reset by clearing site data (SEVIM_COST_GUARD_BY_IP).
        rl_msg = check_cost_guard(session_id, ip_hash=ip_hash_value)
    if rl_msg is not None:
        async def limit_stream():
            yield {"event": "text", "data": json.dumps({"text": rl_msg})}
            yield {"event": "done",
                   "data": json.dumps({"stop_reason": "rate_limited"})}
        return EventSourceResponse(limit_stream())

    # 4. Preference pre-router (no LLM round-trip needed).
    from studio.preferences import parse_preference
    pref = parse_preference(req.user)
    if pref is not None:
        print(f"[studio-chat] preference matched: {pref}", flush=True, file=sys.stderr)
        async def pref_stream():
            yield {"event": "tool_call", "data": json.dumps({
                "name": "set_preference",
                "args_keys": [f"{pref.get('key','?')}={pref.get('value','?')}"],
            })}
            yield {"event": "tool_result", "data": json.dumps(pref)}
            yield {"event": "text", "data": json.dumps(
                {"text": pref.get("status", "Preference applied.")}
            )}
            yield {"event": "done",
                   "data": json.dumps({"stop_reason": "preference_applied"})}
            # Telemetry: lightweight record (no canvas, no cost).
            if tel is not None:
                tel.record_turn(
                    session_id=session_id,
                    user_prompt=req.user,
                    intent="preference",
                )
        return EventSourceResponse(pref_stream())

    # 5. Full express pipeline.
    # ping=15 emits an SSE keepalive comment every 15 s.  Without it,
    # the long gap between `tool_call` and `tool_result` (during which
    # we're synthesising 10-15 OpenAI TTS phrases sequentially) looked
    # like an idle connection to the ALB / browser, which dropped it,
    # which raised asyncio.CancelledError in _execute_tool, which
    # surfaced as `{"error": ""}` in the tool_result.  Keeping the
    # socket warm prevents the cancellation entirely.
    return EventSourceResponse(_stream_vllm_chat(req, user), ping=15)


async def _stream_vllm_chat(req: ChatReq, user: str):
    """Stream the tool-calling loop against a local vLLM server.

    Mirrors the SSE event vocabulary the Anthropic streamer emits
    (``text`` / ``tool_call`` / ``tool_result`` / ``done`` / ``error``)
    so the studio frontend works unchanged.

    vLLM serves the OpenAI Chat Completions API, so all wire formats
    (tools, assistant tool_calls, tool messages, finish_reason, SSE
    framing) follow OpenAI's spec.  Requires vLLM to be started with
    ``--enable-auto-tool-choice --tool-call-parser hermes`` for
    Qwen2.5-Instruct.
    """
    # Per-turn completeness brief — classified once from the user's
    # literal message; appended to SYSTEM_PROMPT so the chat-LLM (BOTH
    # reply-in-chat AND tool-call paths) sees what "complete" looks
    # like for this specific question.  Regex-only classifier; cheap.
    # _slog is defined further down so we log via stderr directly.
    _sys = SYSTEM_PROMPT
    try:
        from studio.templates.completeness import (
            classify_question as _classify_question,
            rubric_brief_for_llm as _rubric_brief,
            is_enabled as _completeness_enabled,
        )
        if _completeness_enabled():
            archetype = _classify_question(
                req.user, history=[h.content for h in req.history],
            )
            brief = _rubric_brief(archetype)
            if brief:
                _sys = _sys + "\n\n=== PER-TURN ===\n" + brief
                print(
                    f"[chat-loop] completeness archetype: {archetype!r}",
                    flush=True, file=__import__("sys").stderr,
                )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[chat-loop] completeness classify errored "
            f"(non-fatal): {type(exc).__name__}: {exc}",
            flush=True, file=__import__("sys").stderr,
        )

    # Per-turn language hard constraint — same idea as the
    # completeness brief but for output language.  The figure-LLM
    # and primer-LLM already get a hard target from the same
    # detector; without this, the CHAT-LLM (which can reply
    # chat-only under tool_choice='auto') has no per-turn
    # directive and occasionally hallucinates English even when
    # the user clearly wrote in Persian / German / Chinese.
    # Field report 2026-06-03: 'a user asked a question in
    # Persian but the answer is in English'.
    try:
        from studio.language import (
            detect_language as _detect_lang,
            describe_language as _describe_lang,
        )
        _chat_lang = _detect_lang(req.user)
        # Pin the language of the CURRENT message — including English.
        # Skipping English (the old behaviour) left the reply free to
        # drift: a user with any earlier German context could get German
        # answers to a plain-English prompt (field report 2026-06-13: an
        # English fractal query answered in German).  Pinning the current
        # prompt's language to every turn makes the output follow the
        # message in hand, never the session history.
        if _chat_lang and _chat_lang not in ("und", ""):
            _chat_lang_name = _describe_lang(_chat_lang)
            _switch = ("never switch to English just because the codebase / "
                       "system prompts are in English"
                       if _chat_lang != "en"
                       else "never switch to another language, even if an "
                            "earlier message in this conversation used one")
            _sys = _sys + (
                f"\n\n=== OUTPUT LANGUAGE (HARD CONSTRAINT) ===\n"
                f"The user wrote in {_chat_lang_name}.  Every word "
                f"of your chat reply MUST be in {_chat_lang_name}, "
                f"and any tool prompt you pass to sevim_express "
                f"MUST also be in {_chat_lang_name}.  The language "
                f"is pinned by the server based on the user's "
                f"literal message; you do NOT decide and you do "
                f"NOT switch.  Math notation (π, ∫, x², √) stays "
                f"as symbols.  Quote the user's terminology when "
                f"useful but {_switch}."
            )
            print(
                f"[chat-loop] chat language pinned: {_chat_lang!r}",
                flush=True, file=__import__("sys").stderr,
            )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[chat-loop] language pin errored (non-fatal): "
            f"{type(exc).__name__}: {exc}",
            flush=True, file=__import__("sys").stderr,
        )

    messages: list[dict[str, Any]] = [{"role": "system", "content": _sys}]
    # Compact prior turns: keep just role+text, cap each turn's content
    # at ~600 chars, and only retain the most recent 6 turns.  Without
    # this, refinement turns N+ accumulate the full assistant chat-side
    # text from every prior round and inflate the LLM's input until
    # response latency degrades.
    history_window = 6
    trimmed = list(req.history)[-history_window:]
    for turn in trimmed:
        text = (turn.content or "")
        if len(text) > 600:
            text = text[:580] + " …[truncated]"
        messages.append({"role": turn.role, "content": text})
    messages.append({"role": "user", "content": req.user})

    base = _vllm_url()
    model = _vllm_model()
    tools = _tools_openai_format()

    # Track the most-recent canvas the LLM has touched so the post-stop
    # audit knows which canvas to inspect.
    latest_canvas_id: str | None = None
    import sys as _sys
    def _slog(msg: str) -> None:
        print(f"[chat-loop] {msg}", flush=True, file=_sys.stderr)

    _slog(f"start canvas_id={req.canvas_id} prior={req.prior_canvas_ids} "
          f"history_len={len(req.history)} user={req.user[:50]!r}")

    # Force-visual pre-router.  The SYSTEM_PROMPT's DECISION RULE is
    # advisory; under tool_choice='auto' the model can still answer an
    # explicit "draw me X" in prose and leave the canvas empty (field
    # report 2026-08-05).  When the user has explicitly asked to SEE
    # something AND the subject is drawable, pin tool_choice to
    # sevim_express so the figure stops being the model's decision.
    # Everything else keeps 'auto' — genuine clarifying follow-ups
    # must still be answerable in chat.
    force_visual = False
    try:
        from studio.visual_intent import (
            wants_visual as _wants_visual,
            is_enabled as _force_visual_enabled,
            FORCED_VISUAL_BRIEF as _forced_visual_brief,
        )
        if _force_visual_enabled():
            force_visual, _fv_reason = _wants_visual(req.user)
            _slog(f"visual intent: force={force_visual} ({_fv_reason})")
            if force_visual:
                messages[0]["content"] = (
                    messages[0]["content"] + "\n\n" + _forced_visual_brief
                )
    except Exception as exc:  # noqa: BLE001
        _slog(f"visual intent errored (non-fatal): "
              f"{type(exc).__name__}: {exc}")

    # Flipped once sevim_express has been called this turn, so the pin
    # only ever applies until the figure exists.  Today the loop
    # returns immediately after an express call, so this never fires —
    # it is here so that a future change which lets the loop continue
    # past the tool cannot turn the pin into an endless redraw.
    drew_figure = False

    for _step in range(20):  # bumped from 8 to fit up to 3 audit retries
        _slog(f"step={_step} sending outer LLM call (messages={len(messages)})")
        # Force the model to call sevim_express on every turn.  Studio's
        # job is to build figures; if we let tool_choice='auto' the
        # model can decide to respond in chat-side text instead, leaving
        # the iframe empty and the chat panel hung waiting for a tool
        # result that never comes.  Preference requests are pre-routed
        # before this loop, so by the time we get here the user wants a
        # figure.
        payload = {
            "model": model,
            "messages": messages,
            "tools": tools,
            # Auto tool_choice — the LLM decides whether to call
            # sevim_express or respond in chat.  The previous mode
            # forced the figure tool on every turn; that produced
            # canned "Updated." replies and prevented genuine
            # back-and-forth.  User explicitly asked for a real
            # ChatGPT-style conversation: the bot must be able to
            # clarify, acknowledge, and explain in chat before /
            # without drawing.  The SYSTEM_PROMPT's DECISION RULE
            # tells the model when to call the tool vs. reply in
            # chat; we trust the model to follow it — EXCEPT when the
            # force-visual pre-router fired, in which case the figure
            # is not negotiable for the first call of this turn.
            "tool_choice": (
                {"type": "function",
                 "function": {"name": "sevim_express"}}
                if (force_visual and not drew_figure) else "auto"
            ),
            "parallel_tool_calls": False,
            "stream": True,
            "max_tokens": 4096,
            "temperature": 0.3,
        }

        # Per-step accumulators.  vLLM streams text in `delta.content`
        # and tool calls in `delta.tool_calls[*]`; both arrive in many
        # tiny pieces and we have to reassemble before executing.
        text_buf = ""
        tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None

        # Bearer auth when targeting OpenAI (or any OpenAI-compatible
        # service that requires it).  Local vLLM doesn't need auth, so
        # the header is omitted unless OPENAI_API_KEY is set.
        headers = {"content-type": "application/json"}
        api_key = os.environ.get("OPENAI_API_KEY")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        # HARD TOTAL CAP on this round-trip.  Even if OpenAI keeps the
        # connection alive with pings (which makes per-event read
        # timeouts useless), an inline elapsed-time check on each event
        # ensures we abort within the deadline.  The forced
        # tool_choice="sevim_express" already keeps responses small, so
        # 120s is generous.
        import time as _time
        _OUTER_TOTAL_TIMEOUT_S = 120.0
        _stream_start = _time.monotonic()
        try:
            _timeout = httpx.Timeout(connect=15.0, read=90.0,
                                     write=15.0, pool=15.0)
            async with httpx.AsyncClient(timeout=_timeout) as client:
                async with client.stream(
                    "POST",
                    f"{base}/chat/completions",
                    headers=headers,
                    json=payload,
                ) as resp:
                    _slog(f"step={_step} outer LLM responded status={resp.status_code}")
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode(errors="replace")
                        _slog(f"step={_step} HTTP {resp.status_code} body: {body[:200]}")
                        yield {"event": "error",
                               "data": json.dumps({"detail": body[:600]})}
                        return
                    _line_count = 0
                    async for raw in resp.aiter_lines():
                        _line_count += 1
                        if _time.monotonic() - _stream_start > _OUTER_TOTAL_TIMEOUT_S:
                            _slog(f"step={_step} HARD TIMEOUT after {_OUTER_TOTAL_TIMEOUT_S}s lines={_line_count} — aborting")
                            raise TimeoutError(f"outer LLM stream exceeded {_OUTER_TOTAL_TIMEOUT_S}s")
                        # Log every 20th line to confirm stream is alive.
                        if _line_count % 20 == 1:
                            _slog(f"step={_step} streaming line {_line_count}: {raw[:80]!r}")
                        if not raw or not raw.startswith("data:"):
                            continue
                        data_str = raw[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            ev = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        ch = choices[0]
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            chunk = delta["content"]
                            text_buf += chunk
                            yield {"event": "text",
                                   "data": json.dumps({"text": chunk})}
                        for tc in (delta.get("tool_calls") or []):
                            idx = tc.get("index", 0)
                            slot = tool_calls.setdefault(idx, {
                                "id": None, "name": None, "arguments": "",
                            })
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] = fn["name"]
                                yield {"event": "tool_call",
                                       "data": json.dumps({
                                           "name": fn["name"], "args_keys": [],
                                       })}
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
                        if ch.get("finish_reason"):
                            finish_reason = ch["finish_reason"]
                            _slog(f"step={_step} finish_reason={finish_reason!r} "
                                  f"text_buf_len={len(text_buf)} "
                                  f"tool_calls={list(tool_calls.keys())}")
            _slog(f"step={_step} stream consumed: lines={_line_count} "
                  f"finish_reason={finish_reason!r} tool_calls={[tc.get('name') for tc in tool_calls.values()]}")
        except Exception as exc:  # noqa: BLE001
            _slog(f"step={_step} OUTER LLM ERROR: {type(exc).__name__}: {exc}")
            yield {"event": "error",
                   "data": json.dumps({"detail": f"outer LLM stream failed: {type(exc).__name__}: {exc}"})}
            return

        # Assemble the assistant message exactly the way OpenAI expects
        # it on the next turn.  ``content`` MUST be present (can be
        # empty) when ``tool_calls`` is set; setting None upsets some
        # OpenAI-compatible servers.
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": text_buf}
        if tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.get("id") or f"call_{idx}",
                    "type": "function",
                    "function": {
                        "name": tc.get("name") or "",
                        "arguments": tc.get("arguments") or "{}",
                    },
                }
                for idx, tc in sorted(tool_calls.items())
            ]
        messages.append(assistant_msg)

        # If the model produced any tool calls, execute them — REGARDLESS
        # of finish_reason.  When tool_choice forces a specific function,
        # OpenAI returns finish_reason='stop' even though the tool_call
        # IS present in the deltas.  Only the absence of tool_calls (or
        # an explicit 'length' truncation) means there's nothing to run.
        if not tool_calls:
            # Last-resort net for the force-visual path.  A pinned
            # tool_choice should make this unreachable, but a provider
            # that silently downgrades the pin (or truncates before
            # emitting the call) would otherwise reproduce the exact
            # bug we are fixing: user asked to see something, got
            # prose.  Synthesise the call from their literal message.
            if force_visual and not drew_figure:
                _slog("forced visual: model returned no tool_call — "
                      "synthesising sevim_express from user message")
                tool_calls = {0: {
                    "id": "call_forced_visual",
                    "name": "sevim_express",
                    "arguments": json.dumps({"prompt": req.user}),
                }}
                messages[-1]["tool_calls"] = [{
                    "id": "call_forced_visual",
                    "type": "function",
                    "function": {
                        "name": "sevim_express",
                        "arguments": json.dumps({"prompt": req.user}),
                    },
                }]
            else:
                if finish_reason == "length":
                    yield {"event": "text", "data": json.dumps({"text": (
                        "\n\n[The answer was cut short. Ask again and "
                        "I'll keep it tighter.]"
                    )})}
                yield {"event": "done",
                       "data": json.dumps({"stop_reason": finish_reason})}
                return

        if any((tc.get("name") or "") == "sevim_express"
               for tc in tool_calls.values()):
            drew_figure = True

        # Execute each tool and append the OpenAI ``tool`` messages.
        for idx, tc in sorted(tool_calls.items()):
            try:
                args = json.loads(tc.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            # Auto-inject conversational context IDs into sevim_express:
            # the LLM rarely knows the canvas_id of the figure currently
            # in the iframe, so we plumb it through from the frontend.
            # User-pinned canvases (req.prior_canvas_ids) get prepended
            # before the latest canvas so the order matches "explicitly
            # pinned" → "implicitly current".
            if (tc.get("name") or "") == "sevim_express":
                supplied = list(args.get("context_canvas_ids") or [])
                ctx_ids: list[str] = []
                # User-PINNED canvases: always attached (explicit
                # user signal that they want continuity).
                for pid in (req.prior_canvas_ids or []):
                    if pid and pid not in ctx_ids:
                        ctx_ids.append(pid)
                # Current canvas: ALWAYS attach when one is on screen.
                # The old behaviour gated this on a keyword
                # _looks_like_followup() match, which missed phrasings
                # like 'Explain visually and with proper formulas' and
                # caused the next figure to lose all topic context.
                # The downstream looks_like_refinement() regex in
                # _execute_tool is the actual gate for refinement-mode
                # behaviour, and the REFINEMENT MODE preamble now has
                # explicit Case A (targeted edit) vs Case B (complaint
                # — redraw fresh) vs topic-switch logic, so attaching
                # the prior canvas no longer risks the old "blend old
                # and new SVG" failure.
                if req.canvas_id and req.canvas_id not in ctx_ids:
                    ctx_ids.append(req.canvas_id)
                for sid in supplied:
                    if sid and sid not in ctx_ids:
                        ctx_ids.append(sid)
                if ctx_ids:
                    args["context_canvas_ids"] = ctx_ids
            tool_failed = False
            try:
                # Progressive-SVG plumbing: only the express tool emits
                # partial SVG.  Every time the streaming JSON parser
                # makes progress on the 'svg' field, the callback pushes
                # a snapshot onto this queue, which we drain into SSE
                # frames while the tool task is running.  Last-write-
                # wins inside the queue (collapse to keep the wire
                # cheap), but we still yield as often as the network
                # lets us.
                tool_name = tc.get("name") or ""
                svg_queue: asyncio.Queue[str] | None = None
                primer_queue: asyncio.Queue[str] | None = None
                on_svg_chunk: (
                    Callable[[str], Awaitable[None]] | None
                ) = None
                on_primer_chunk: (
                    Callable[[str], Awaitable[None]] | None
                ) = None
                if tool_name == "sevim_express":
                    svg_queue = asyncio.Queue()
                    primer_queue = asyncio.Queue()

                    async def _push_svg_chunk(
                        partial: str,
                        _q: asyncio.Queue[str] = svg_queue,
                    ) -> None:
                        await _q.put(partial)

                    async def _push_primer_chunk(
                        delta: str,
                        _q: asyncio.Queue[str] = primer_queue,
                    ) -> None:
                        await _q.put(delta)

                    on_svg_chunk = _push_svg_chunk
                    on_primer_chunk = _push_primer_chunk

                # Preserve the user's *original* message verbatim so the
                # tool can route on it instead of the chat LLM's
                # paraphrased tool-call prompt.  Without this, the chat
                # LLM tends to reword "Show Newton's method..." into
                # "Illustrate Newton's method... [step instructions]",
                # which then hits the sequential / LLM-SVG path instead
                # of our deterministic template.
                args.setdefault("_original_user_prompt", req.user)
                tool_task = asyncio.create_task(_execute_tool(
                    tool_name, args,
                    session_id=req.session_id,
                    on_svg_chunk=on_svg_chunk,
                    on_primer_chunk=on_primer_chunk,
                    owner=user,
                    flagged=req.flagged,
                ))

                if svg_queue is not None and primer_queue is not None:
                    # Two parallel streams to drain into SSE frames:
                    #   * primer_chunk — raw deltas from the theory
                    #     primer (gpt-4o-mini), forwarded in their
                    #     natural order so SpeechSynthesis in the
                    #     browser can speak them as they arrive.
                    #   * svg_chunk — cumulative snapshots of the
                    #     in-progress SVG; collapsed last-write-wins
                    #     to keep the wire cheap.
                    # Last-emit timestamp drives the SSE keep-alive
                    # heartbeat below.  ALB has a 60 s idle timeout; a
                    # vision-review LLM call can silently consume 40 s
                    # without any SVG chunk firing, which dropped the
                    # SSE connection and lost the user's figure.  We
                    # send an empty `heartbeat` event every 20 s of
                    # silence so the connection stays alive end-to-end.
                    import time as _ttime
                    _last_emit = _ttime.monotonic()
                    _HEARTBEAT_S = 20.0
                    while not tool_task.done():
                        flushed = False
                        # Primer drain first (small text, low latency).
                        while not primer_queue.empty():
                            delta = primer_queue.get_nowait()
                            yield {
                                "event": "primer_chunk",
                                "data": json.dumps({"text": delta}),
                            }
                            flushed = True
                        # SVG drain second; collapse to latest.
                        if not svg_queue.empty():
                            partial = svg_queue.get_nowait()
                            while not svg_queue.empty():
                                partial = svg_queue.get_nowait()
                            yield {
                                "event": "svg_chunk",
                                "data": json.dumps({"svg": partial}),
                            }
                            flushed = True
                        # Keep-alive when nothing real flushed and the
                        # connection has been idle long enough that ALB
                        # might close it.  Empty JSON payload; the
                        # browser ignores `heartbeat` events.
                        now = _ttime.monotonic()
                        if not flushed and (now - _last_emit) >= _HEARTBEAT_S:
                            yield {
                                "event": "heartbeat",
                                "data": "{}",
                            }
                            flushed = True
                        if flushed:
                            _last_emit = now
                        if not flushed:
                            # Nothing pending — sleep briefly so the
                            # tool task can make progress.
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(asyncio.sleep(0.025)),
                                    timeout=0.025,
                                )
                            except asyncio.TimeoutError:
                                pass
                    # Drain whatever landed after .done() flipped.
                    while not primer_queue.empty():
                        delta = primer_queue.get_nowait()
                        yield {
                            "event": "primer_chunk",
                            "data": json.dumps({"text": delta}),
                        }
                    if not svg_queue.empty():
                        partial = svg_queue.get_nowait()
                        while not svg_queue.empty():
                            partial = svg_queue.get_nowait()
                        yield {
                            "event": "svg_chunk",
                            "data": json.dumps({"svg": partial}),
                        }
                    # Signal end-of-primer so the browser can stop
                    # speaking and release the speech synthesiser.
                    yield {
                        "event": "primer_done",
                        "data": json.dumps({}),
                    }

                out = await tool_task
                # Track the most-recent canvas_id touched by any tool —
                # this is what the post-stop audit will inspect.
                if isinstance(out, dict) and out.get("canvas_id"):
                    latest_canvas_id = out["canvas_id"]
                body = json.dumps(out)
            except Exception as exc:  # noqa: BLE001
                # Surface enough context to debug.  CancelledError /
                # bare TimeoutError have empty str(); use repr() and
                # a traceback so CloudWatch shows the actual problem.
                import traceback
                err_repr = repr(exc) or type(exc).__name__
                traceback.print_exc(file=_sys.stderr)
                print(f"[chat-loop] tool {tc.get('name')!r} FAILED: {err_repr}",
                      flush=True, file=_sys.stderr)
                body = json.dumps({"error": err_repr})
                tool_failed = True
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or f"call_{idx}",
                "content": body,
            })
            yield {"event": "tool_result", "data": body}
            # Server-side exclusivity: sevim_express does
            # open + apply + narrate atomically.  If we let the loop
            # continue, the model habitually goes on to call the
            # structured tools, and the iframe ends up swapping to
            # whatever canvas the LAST tool created — overwriting the
            # good express figure with a junk structured one.  Force a
            # clean stop here.
            if (tc.get("name") or "") == "sevim_express":
                if tool_failed:
                    yield {"event": "text", "data": json.dumps({
                        "text": (
                            "Sorry — couldn't generate that figure. "
                            "Please try again, or rephrase the request."
                        )
                    })}
                    yield {"event": "done", "data": json.dumps({
                        "stop_reason": "express_failed"
                    })}
                else:
                    # No "Done — see the canvas above." status line:
                    # by this point the primer panel has already
                    # delivered the explanation in the chat AND the
                    # canvas is rendered, so a third "done" bubble is
                    # just visual noise (worse on mobile where the
                    # chat is already tight).  Front-end's 'done'
                    # handler still attaches the 📌 pin button to
                    # the primer / assistant node so the canvas can
                    # be carried forward to the next prompt.
                    yield {"event": "done", "data": json.dumps({
                        "stop_reason": "express_complete"
                    })}
                return

    yield {"event": "done", "data": json.dumps({"stop_reason": "max_steps"})}


class FeedbackReq(BaseModel):
    """Body of POST /studio/feedback.

    The user pressed the "Not quite right?" button.  We CAPTURE the
    report — we do NOT trigger a live regeneration.  Admins review
    accumulated reports, ship a backend fix, and mark items resolved
    with the commit SHA.  Future reports filed AFTER a resolved SHA
    that echo a previously-fixed complaint can be flagged as
    'recurrence after fix' and escalated.
    """
    user_description: str
    canvas_id: str | None = None
    original_prompt: str | None = None
    session_id: str | None = None


@router.post("/feedback")
def post_feedback(
    req: FeedbackReq,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Capture a 'Not quite right?' report — no regeneration here.

    The returned ``thanks`` message is what the frontend toast shows
    the learner; it MUST avoid implying that the figure on screen is
    about to change.
    """
    desc = (req.user_description or "").strip()
    if not desc:
        raise HTTPException(status_code=400,
                            detail="user_description is required")
    if len(desc) > 2000:
        desc = desc[:2000]
    try:
        from sevim.telemetry import get_telemetry
        tel = get_telemetry()
        if tel is not None:
            tel.record_feedback(
                user_description=desc,
                session_id=req.session_id,
                user_email=user if user != "anonymous" else None,
                canvas_id=req.canvas_id,
                original_prompt=(req.original_prompt or "")[:2000],
                git_sha=os.environ.get("SEVIM_GIT_SHA", "")[:40] or None,
                model_id=os.environ.get("SEVIM_ACTIVE_MODEL", "gpt-4o"),
            )
    except Exception as exc:  # noqa: BLE001
        # Telemetry failure must never break the user's UX.
        print(f"[feedback] record_feedback failed: "
              f"{type(exc).__name__}: {exc}", flush=True, file=sys.stderr)
    return {
        "ok": True,
        "thanks": "Thanks — your feedback has been recorded.  "
                  "We review reports and improve the system between "
                  "sessions, so the figure on screen won't change "
                  "right now.",
    }


@router.post("/canvas/new")
def new_canvas(user: str = Depends(require_user)) -> dict[str, str]:
    """Spawn a fresh canvas owned by the signed-in user."""
    # 16 hex bytes (128 bits) — unguessable.  Combined with the
    # per-canvas owner check on /canvas/<id>/*, a canvas cannot be
    # reached by guessing ids or by another signed-in user.
    cid = "studio_" + secrets.token_hex(16)
    c = REGISTRY.open(canvas_id=cid, math_mode=True, animate=True,
                      width=820, height=520, owner=user)
    return {"canvas_id": c.canvas_id, "view_url": f"/canvas/{c.canvas_id}/view"}


# ---------------------------------------------------------------------------
# Magic-link auth routes.  Active when SEVIM_AUTH_REQUIRED=1; harmless
# (just unused endpoints) when it isn't.  Login UI is intentionally
# minimal — a single email field + submit button, no JS, no theming.
# ---------------------------------------------------------------------------

_LOGIN_HTML = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#fafafa" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#1a1a1a" media="(prefers-color-scheme: dark)">
<title>Open Khayyam Math</title>
<style>
 :root {
   color-scheme: light dark;
   --bg: #fafafa; --fg: #222; --muted: #666; --accent: #1f6fe0;
   --border: #ddd; --field-bg: #fff;
 }
 @media (prefers-color-scheme: dark) {
   :root { --bg: #1a1a1a; --fg: #eee; --muted: #aaa;
           --border: #3a3a3a; --field-bg: #232323; }
 }
 *, *::before, *::after { box-sizing: border-box; }
 html, body {
   margin: 0; padding: 0; min-height: 100%;
   background: var(--bg); color: var(--fg);
   font: 16px/1.5 -apple-system, BlinkMacSystemFont, system-ui, sans-serif;
 }
 body {
   /* Center the card vertically — empty space at the bottom of a
      mostly-empty page felt unfinished. */
   min-height: 100dvh;
   display: flex; align-items: center; justify-content: center;
   padding: max(1.5em, env(safe-area-inset-top))
            max(1em, env(safe-area-inset-right))
            max(1.5em, env(safe-area-inset-bottom))
            max(1em, env(safe-area-inset-left));
 }
 .card { width: 100%; max-width: 26em; }
 .brand { font-size: 1.8em; font-weight: 700; letter-spacing: -0.02em;
          margin: 0 0 0.15em; }
 .tagline { color: var(--muted); font-size: 0.95em; margin: 0 0 1.5em;
            line-height: 1.45; }
 form { display: flex; flex-direction: column; gap: 0.8em; }
 input[type=email] {
   padding: 0.75em 0.9em; width: 100%;
   border: 1px solid var(--border); border-radius: 8px;
   background: var(--field-bg); color: var(--fg);
   font-size: 16px;  /* prevent iOS auto-zoom on focus */
   min-height: 48px;
 }
 input[type=email]:focus {
   outline: none;
   border-color: var(--accent);
   box-shadow: 0 0 0 3px rgba(31,111,224,0.18);
 }
 button {
   padding: 0 1.4em; min-height: 48px;
   font-size: 1em; font-weight: 500;
   border: 0; border-radius: 8px; background: var(--accent); color: #fff;
   cursor: pointer; transition: filter 120ms ease;
 }
 button:hover { filter: brightness(1.05); }
 .ok { color: #2a7a3a; margin-top: 1em; font-size: 0.92em; }
 @media (prefers-color-scheme: dark) { .ok { color: #4ade80; } }
 .privacy { color: var(--muted); font-size: 0.78em;
            margin-top: 1.6em; line-height: 1.5; }
</style></head><body>
<div class="card">
  <h1 class="brand">Khayyam Math</h1>
  <p class="tagline">A live diagram tutor — enter your email and we'll send a one-time link.</p>
  <form method="POST" action="/studio/auth/request-link">
    <input type="email" name="email" required autofocus
           placeholder="you@example.com" autocomplete="email"
           autocapitalize="off" spellcheck="false" inputmode="email">
    <button type="submit">Email me a link</button>
  </form>
  __NOTICE__
  <p class="privacy">No account, no profile, no password. Your email is
  used only as a stable identifier for the daily quota — we never share it.</p>
  <p class="privacy" style="margin-top:0.6em">
    <a href="/terms">Terms</a> · <a href="/contact">Contact</a>
  </p>
</div>
<!-- Cookie banner removed: we set only ONE strictly-necessary cookie (sevim_auth) — no consent required under UAE PDPL or EU GDPR.  See /terms for the disclosure. -->
</body></html>
"""


@router.get("/auth/login", response_class=HTMLResponse)
def login_page():
    # With sign-in off, this page is a dead end: it asks for an email
    # that buys the visitor nothing.  Bookmarks, search results and
    # cached copies of the old landing page all still point here, so
    # forward them into the tutor rather than showing a form that will
    # never arrive anywhere.
    from studio.auth import is_required as _auth_required
    if not _auth_required():
        return RedirectResponse(url="/studio", status_code=302)
    return HTMLResponse(_LOGIN_HTML.replace("__NOTICE__", ""))


@router.post("/auth/request-link", response_class=HTMLResponse)
def auth_request_link(request: Request, email: str = Form(...)) -> HTMLResponse:
    request_magic_link(email, request)
    notice = (
        '<p class="ok">If that address is valid, your link is on its '
        "way. Check your inbox (and spam folder).</p>"
    )
    return HTMLResponse(_LOGIN_HTML.replace("__NOTICE__", notice))


@router.get("/auth/verify")
def auth_verify(t: str, request: Request) -> Response:
    redirect = RedirectResponse(url="/studio", status_code=302)
    email = verify_link_and_set_cookie(t, redirect)
    if email is None:
        return RedirectResponse(url="/studio/auth/login", status_code=302)
    # Record the login: upsert users row with first/last seen + geo from
    # IP.  Wrapped so any telemetry failure can't break the auth flow.
    try:
        from sevim.telemetry import get_telemetry
        from studio.sessions import client_ip_from, hash_ip
        from studio.geoip import lookup as geo_lookup
        tel = get_telemetry()
        if tel is not None:
            ip = client_ip_from(request)
            geo = geo_lookup(ip)
            tel.record_login(
                email=email,
                ip_hash=hash_ip(ip),
                country=geo.country,
                region=geo.region,
                city=geo.city,
            )
    except Exception:  # noqa: BLE001
        pass
    return redirect


@router.post("/auth/logout")
def auth_logout() -> Response:
    response = RedirectResponse(url="/studio/auth/login", status_code=302)
    clear_cookie(response)
    return response


@router.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    """Front-end uses this to decide whether to show the login link."""
    return {
        "auth_required": auth_is_required(),
        "user": current_user(request),
    }


@router.get("/preferences")
def preferences() -> dict[str, Any]:
    """Current backend-side UI preferences (highlight color, audio speed,
    volume, autoplay).  The canvas viewer polls this and applies the
    values to its DOM/audio elements."""
    from studio.preferences import get_settings
    return get_settings()


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, _user: str = Depends(require_admin)):
    """Operator-only dashboard.  Returns 404 to anyone whose signed
    cookie e-mail isn't in ``SEVIM_ADMIN_EMAILS``, so the URL is
    effectively undiscoverable.

    The page itself is a small SPA that polls ``/studio/admin/stats``
    and ``/studio/admin/models`` and posts to
    ``/studio/admin/active-model``.  All authentication is the same
    magic-link cookie the regular chat surface uses.
    """
    html_path = _STATIC / "admin.html"
    if not html_path.exists():
        raise HTTPException(500, "admin.html missing")
    return HTMLResponse(
        html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/stats")
def admin_stats(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """Per-model usage roll-ups for the operator dashboard."""
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}
    return {
        "available": True,
        "active_model": get_active_model(),
        "windows": {
            "24h":  tel.usage_by_model(since_s=86_400),
            "7d":   tel.usage_by_model(since_s=7 * 86_400),
            "30d":  tel.usage_by_model(since_s=30 * 86_400),
            "all":  tel.usage_by_model(since_s=10**12),
        },
    }


@router.get("/admin/users-summary")
def admin_users_summary(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """Lifetime usage + geo breakdown.  Sourced from the `users`
    table (populated at magic-link verify time) and the broader
    telemetry tables.  Admin-only — same allowlist gate as the rest
    of /admin.
    """
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}
    out: dict[str, Any] = {"available": True}
    try:
        rows = tel.query("SELECT COUNT(*) FROM users")
        out["distinct_emails"] = int(rows[0][0]) if rows else 0
    except Exception as exc:  # noqa: BLE001
        out["distinct_emails_error"] = repr(exc)
    try:
        rows = tel.query(
            "SELECT COALESCE(SUM(login_count), 0) FROM users")
        out["total_logins"] = int(rows[0][0]) if rows else 0
    except Exception as exc:  # noqa: BLE001
        out["total_logins_error"] = repr(exc)
    try:
        rows = tel.query("SELECT COUNT(*) FROM sessions")
        out["total_sessions"] = int(rows[0][0]) if rows else 0
        rows = tel.query(
            "SELECT COUNT(DISTINCT ip_hash) FROM sessions "
            "WHERE ip_hash IS NOT NULL")
        out["distinct_ip_hashes"] = int(rows[0][0]) if rows else 0
        rows = tel.query("SELECT COUNT(*) FROM turns")
        out["total_prompts"] = int(rows[0][0]) if rows else 0
        rows = tel.query("SELECT COUNT(*) FROM canvases")
        out["total_canvases"] = int(rows[0][0]) if rows else 0
        rows = tel.query(
            "SELECT COALESCE(SUM(cost_usd_estimate), 0) FROM sessions")
        out["total_cost_usd_estimate"] = (
            round(float(rows[0][0]), 2) if rows else 0.0)
    except Exception as exc:  # noqa: BLE001
        out["sessions_error"] = repr(exc)
    try:
        # NB: avoid the literal '??' in SQL — psycopg sees them as
        # parameter placeholders.  COALESCE to plain 'XX' as the
        # "unknown country" sentinel instead.
        rows = tel.query(
            "SELECT COALESCE(last_login_country, 'XX') AS cc, "
            "COALESCE(last_login_city, '') AS city, "
            "COUNT(*) AS n FROM users GROUP BY cc, city "
            "ORDER BY n DESC, cc, city LIMIT 50")
        out["by_country_city"] = [
            {"country": cc, "city": city, "users": int(n)}
            for cc, city, n in rows
        ]
    except Exception as exc:  # noqa: BLE001
        out["by_country_error"] = repr(exc)
    try:
        active: dict[str, int] = {}
        for label, secs in (("24h", 86_400), ("7d", 604_800),
                            ("30d", 2_592_000)):
            rows = tel.query(
                f"SELECT COUNT(*) FROM users "
                f"WHERE last_seen_at > extract(epoch from now()) - {secs}")
            active[label] = int(rows[0][0]) if rows else 0
        out["active_emails_by_window"] = active
    except Exception as exc:  # noqa: BLE001
        out["active_error"] = repr(exc)
    # Anonymous-visitor geo: sessions table is populated for every
    # visitor (signed-in or not), with country/region/city resolved
    # at session-creation via GeoLite2.  Sessions that pre-date the
    # geo wiring or whose IP didn't resolve show up with country
    # NULL — exposed as 'XX' here so the caller can see the bucket.
    try:
        rows = tel.query(
            "SELECT COALESCE(country, 'XX') AS cc, "
            "COALESCE(city, '') AS city, "
            "COUNT(*) AS n FROM sessions GROUP BY cc, city "
            "ORDER BY n DESC, cc, city LIMIT 50")
        out["anonymous_by_country_city"] = [
            {"country": cc, "city": city, "sessions": int(n)}
            for cc, city, n in rows
        ]
    except Exception as exc:  # noqa: BLE001
        out["anonymous_geo_error"] = repr(exc)
    return out


@router.get("/admin/models")
def admin_models(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """List the selectable LLM backends — same catalog the routing
    layer consumes, but only exposed to admins."""
    return {"models": model_catalog(), "active": get_active_model()}


class SetActiveModelReq(BaseModel):
    model_id: str


@router.post("/admin/active-model")
def admin_set_active_model(
    req: SetActiveModelReq,
    user: str = Depends(require_admin),
) -> dict[str, Any]:
    """Set the production-traffic model.  Persists to the telemetry
    ``settings`` table; takes effect on the *next* chat request.
    """
    catalog = {m["id"]: m for m in model_catalog()}
    if req.model_id not in catalog:
        raise HTTPException(400, f"unknown model {req.model_id!r}")
    if not catalog[req.model_id]["available"]:
        raise HTTPException(409, f"backend {req.model_id!r} is not configured: "
                                 f"{catalog[req.model_id]['reason']}")
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        raise HTTPException(503, "telemetry unavailable; cannot persist setting")
    tel.set_setting("active_model", req.model_id, updated_by=user)
    return {"ok": True, "active_model": req.model_id, "updated_by": user}


@router.get("/admin/problems", include_in_schema=False)
def admin_problems(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """Recurring user-facing problems, mined from telemetry — so the
    operator sees collective issues without users emailing them.

    Three buckets over the last 30 days: turns the user explicitly
    flagged ("Something's wrong"), turns that errored, and turns that
    needed multiple repair retries.
    """
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}
    import time as _t
    since = _t.time() - 30 * 86400.0

    def _q(sql: str) -> list:
        try:
            return tel.query(sql)
        except Exception:  # noqa: BLE001
            return []

    def _rows(rows, keys):
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            if "prompt" in d and d["prompt"]:
                d["prompt"] = str(d["prompt"])[:240]
            if "error" in d and d["error"]:
                d["error"] = str(d["error"])[:200]
            out.append(d)
        return out

    flagged = _q(
        "SELECT user_prompt, timestamp, canvas_id FROM turns "
        f"WHERE intent = 'flagged' AND timestamp > {since} "
        "ORDER BY timestamp DESC LIMIT 40")
    errored = _q(
        "SELECT user_prompt, error, timestamp FROM turns "
        f"WHERE error IS NOT NULL AND error <> '' AND timestamp > {since} "
        "ORDER BY timestamp DESC LIMIT 40")
    high_retry = _q(
        "SELECT user_prompt, retries_used, timestamp FROM turns "
        f"WHERE retries_used >= 2 AND timestamp > {since} "
        "ORDER BY timestamp DESC LIMIT 40")
    return {
        "available": True,
        "window_days": 30,
        "flagged": _rows(flagged, ("prompt", "ts", "canvas_id")),
        "errored": _rows(errored, ("prompt", "error", "ts")),
        "high_retry": _rows(high_retry, ("prompt", "retries", "ts")),
    }


@router.get("/admin/feedback", include_in_schema=False)
def admin_feedback(
    status: str = "open",
    limit: int = 100,
    _user: str = Depends(require_admin),
) -> dict[str, Any]:
    """List captured 'Not quite right?' reports.

    `status` ∈ {open, resolved, escalated, all}.  Default 'open' so the
    operator's primary view is the unresolved queue.  Escalation is
    computed on read: any OPEN row whose `original_prompt` substring-
    matches the prompt of a resolved row newer than its `resolved_sha`
    is tagged 'recurrence' in the response (without changing the DB
    status — the admin decides what to do).
    """
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}
    limit = max(1, min(int(limit or 100), 500))
    where = ""
    args: tuple = ()
    if status in ("open", "resolved", "escalated"):
        where = "WHERE status = ?"
        args = (status,)
    try:
        rows = tel.query(
            "SELECT feedback_id, timestamp, session_id, user_email, "
            "canvas_id, original_prompt, user_description, git_sha, "
            "model_id, status, resolved_at, resolved_sha, resolution_note "
            "FROM feedback "
            f"{where} ORDER BY timestamp DESC LIMIT ?", args + (limit,))
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"{type(exc).__name__}"}

    cols = ("feedback_id", "ts", "session_id", "user_email",
            "canvas_id", "original_prompt", "user_description",
            "git_sha", "model_id", "status",
            "resolved_at", "resolved_sha", "resolution_note")
    items = [dict(zip(cols, r)) for r in rows]

    # Recurrence heuristic: substring overlap on original_prompt between
    # an OPEN row and a RESOLVED row newer than the open row's git_sha.
    try:
        resolved = tel.query(
            "SELECT original_prompt, resolved_sha, resolved_at "
            "FROM feedback WHERE status='resolved' "
            "AND resolved_sha IS NOT NULL "
            "ORDER BY resolved_at DESC LIMIT 500", ())
    except Exception:  # noqa: BLE001
        resolved = []
    norm = lambda s: " ".join((s or "").lower().split())[:200]
    resolved_prompts = [(norm(p), r_sha, r_at)
                        for p, r_sha, r_at in resolved if p]
    for it in items:
        if it["status"] != "open":
            it["recurrence"] = False
            continue
        op = norm(it.get("original_prompt"))
        it["recurrence"] = False
        if not op:
            continue
        for rp, r_sha, r_at in resolved_prompts:
            if not rp:
                continue
            # Shared 12-char window or 60% overlap counts as a match
            overlap = (op in rp) or (rp in op) or (
                len(set(op.split()) & set(rp.split())) >= 4)
            if overlap and r_at and r_at < (it.get("ts") or 0):
                it["recurrence"] = True
                it["matched_resolved_sha"] = r_sha
                break

    return {
        "available": True,
        "status_filter": status,
        "count": len(items),
        "items": items,
    }


class ResolveReq(BaseModel):
    feedback_id: int
    resolved_sha: str | None = None
    resolution_note: str | None = None
    status: str = "resolved"  # 'resolved' | 'escalated' | 'open'


@router.post("/admin/feedback/resolve", include_in_schema=False)
def admin_feedback_resolve(
    req: ResolveReq,
    _user: str = Depends(require_admin),
) -> dict[str, Any]:
    """Mark a feedback row resolved (or escalated, or re-open it).

    `resolved_sha` is the commit SHA that addressed the issue.  Future
    reports filed before that SHA AND echoing the same complaint will
    appear in the listing with `recurrence: true` so the admin can
    decide whether the underlying issue is deeper than the fix
    addressed.
    """
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        raise HTTPException(503, "telemetry disabled")
    status = req.status if req.status in ("resolved", "escalated",
                                           "open") else "resolved"
    import time as _t
    resolved_at = _t.time() if status != "open" else None
    try:
        tel._exec(
            "UPDATE feedback "
            "SET status = ?, resolved_at = ?, resolved_sha = ?, "
            "    resolution_note = ? "
            "WHERE feedback_id = ?",
            (status, resolved_at, req.resolved_sha,
             (req.resolution_note or "")[:1000], req.feedback_id))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"{type(exc).__name__}: {exc}")
    return {"ok": True, "feedback_id": req.feedback_id, "status": status}


@router.get("/admin/lean", include_in_schema=False)
def admin_lean(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """Lean+Mathlib offline catalog verifier dashboard.

    Reports counts by status across the last 30 days, plus the most
    recent FAILED rows for triage.  Failures do NOT pull figures from
    production — they're surfaced here for the operator to review.
    """
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}

    def _q(sql: str, args: tuple = ()) -> list:
        try:
            return tel.query(sql, args)
        except Exception:  # noqa: BLE001
            return []

    counts: dict[str, int] = {}
    for row in _q(
            "SELECT status, COUNT(*) FROM lean_verifications "
            "GROUP BY status"):
        counts[row[0]] = int(row[1])

    failed_rows = _q(
        "SELECT v.canvas_id, v.claim_idx, v.claim_a, v.claim_b, "
        "       v.claim_kind, v.lean_output, v.verified_at, c.title "
        "FROM lean_verifications v "
        "LEFT JOIN canvases c ON c.canvas_id = v.canvas_id "
        "WHERE v.status IN ('failed','timeout') "
        "ORDER BY v.verified_at DESC LIMIT 40")
    recent_verified = _q(
        "SELECT canvas_id, claim_idx, claim_a, claim_b, verified_at "
        "FROM lean_verifications "
        "WHERE status = 'verified' "
        "ORDER BY verified_at DESC LIMIT 20")

    failed = [
        {"canvas_id": r[0], "claim_idx": r[1],
         "a": (r[2] or "")[:120], "b": (r[3] or "")[:120],
         "kind": r[4], "lean_output": (r[5] or "")[:400],
         "verified_at": r[6], "title": (r[7] or "")[:120]}
        for r in failed_rows
    ]
    verified = [
        {"canvas_id": r[0], "claim_idx": r[1],
         "a": (r[2] or "")[:120], "b": (r[3] or "")[:120],
         "verified_at": r[4]}
        for r in recent_verified
    ]
    return {
        "available": True,
        "counts": counts,
        "failed_recent": failed,
        "verified_recent": verified,
    }


@router.post("/admin/diagnose", include_in_schema=False)
async def admin_diagnose(
    _user: str = Depends(require_admin),
) -> dict[str, Any]:
    """Have the LLM read the recent problem reports and draft a
    diagnosis + suggested fixes for the operator to review.

    It proposes TEXT only — a written analysis.  It never changes
    code or configuration; the operator decides what to act on.
    """
    payload = admin_problems(_user=_user)
    if not payload.get("available"):
        return {"available": False, "reason": "telemetry disabled"}
    lines: list[str] = []
    for p in payload.get("flagged", [])[:25]:
        lines.append(f"[user-flagged] {p.get('prompt', '')}")
    for p in payload.get("errored", [])[:25]:
        lines.append(f"[errored: {p.get('error', '')}] {p.get('prompt', '')}")
    for p in payload.get("high_retry", [])[:15]:
        lines.append(f"[needed {p.get('retries', '?')} retries] "
                     f"{p.get('prompt', '')}")
    if not lines:
        return {"available": True,
                "diagnosis": "No problem reports in the last 30 days."}
    sys_prompt = (
        "You are the engineering lead of Khayyam Math, a math-figure "
        "tutoring app (it turns prompts into SVG/3-D figures with voice "
        "narration). Below are recent problem reports — figures users "
        "flagged as wrong, turns that errored, and turns that needed "
        "many repair retries. Group them into a few RECURRING patterns. "
        "For each pattern give: (1) what is going wrong, (2) the likely "
        "cause, (3) a concrete, specific suggested fix. Be brief and "
        "practical. Plain text, use short headings. Do not invent "
        "problems not supported by the reports.")
    body = "\n".join(lines)[:6000]
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            headers = {"content-type": "application/json"}
            api_key = os.environ.get("OPENAI_API_KEY")
            url = _vllm_url()
            if api_key and "openai.com" in url:
                headers["Authorization"] = f"Bearer {api_key}"
            r = await client.post(
                f"{url.rstrip('/')}/chat/completions",
                json={"model": _vllm_model(), "max_tokens": 1100,
                      "temperature": 0.3,
                      "messages": [
                          {"role": "system", "content": sys_prompt},
                          {"role": "user", "content": body}]},
                headers=headers)
        if r.status_code != 200:
            return {"available": True,
                    "diagnosis": "Could not generate a diagnosis right "
                                 "now — the model service did not respond."}
        text = r.json()["choices"][0]["message"]["content"] or ""
    except Exception:  # noqa: BLE001
        return {"available": True,
                "diagnosis": "Could not generate a diagnosis right now."}
    return {"available": True, "diagnosis": text,
            "report_count": len(lines)}


# ── Phase-3 taxonomy curation admin ──────────────────────────────────
@router.get("/admin/taxonomy", include_in_schema=False)
def admin_taxonomy(_user: str = Depends(require_admin)) -> dict[str, Any]:
    """Live taxonomy state: categories, templates, pending candidates,
    cross-category duplicate flags, and migration suggestions."""
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"available": False, "reason": "telemetry disabled"}
    out: dict[str, Any] = {"available": True}
    cats = tel.iter_categories()
    tpls = tel.iter_templates(status="live")
    out["categories"] = [
        {"category_id": c[0], "title": c[2],
         "templates": sum(1 for t in tpls if t[1] == c[0])}
        for c in cats
    ]
    out["templates"] = [
        {"template_id": t[0], "category_id": t[1], "kind": t[2],
         "renderer_name": t[3], "status": t[7]} for t in tpls
    ]
    out["candidates"] = [
        {"candidate_id": r[0], "kind": r[1], "category_id": r[2],
         "template_id": r[3], "title": r[4], "golden_prompt": r[5],
         "member_count": r[6], "note": r[8], "status": r[9]}
        for r in tel.iter_candidates(status="proposed")
    ]
    try:
        from studio import curation
        from studio.taxonomy import get_taxonomy
        out["duplicate_flags"] = curation.dedup_templates(tel)
        out["migration_suggestions"] = curation.suggest_migrations(
            tel, get_taxonomy())
    except Exception as exc:  # noqa: BLE001
        out["analysis_error"] = repr(exc)
    return out


@router.post("/admin/taxonomy/candidate", include_in_schema=False)
def admin_taxonomy_candidate(
    body: dict[str, Any] = Body(...),
    _user: str = Depends(require_admin),
) -> dict[str, Any]:
    """Approve (promote) or reject a candidate.  Body:
    {"candidate_id": "...", "action": "approve"|"reject"}."""
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"ok": False, "reason": "telemetry disabled"}
    cid = body.get("candidate_id")
    action = body.get("action")
    if not cid or action not in ("approve", "reject"):
        raise HTTPException(400, "candidate_id + action required")
    if action == "reject":
        tel.set_candidate_status(cid, "rejected")
        return {"ok": True, "status": "rejected"}
    from studio import curation
    return curation.promote(tel, cid)


@router.post("/admin/taxonomy/refresh", include_in_schema=False)
def admin_taxonomy_refresh(
    _user: str = Depends(require_admin),
) -> dict[str, Any]:
    """Run the offline curation pass (find gaps → cluster → propose) to
    repopulate candidates.  Cheap-ish over the indexed corpus; admin-
    triggered, not on the request path."""
    from sevim.telemetry import get_telemetry
    tel = get_telemetry()
    if tel is None:
        return {"ok": False, "reason": "telemetry disabled"}
    from studio import curation
    from studio.taxonomy import get_taxonomy
    tax = get_taxonomy()
    tax.load()
    gaps = curation.find_gaps(tel, tax)
    clusters = curation.cluster_gaps(gaps)
    created = curation.propose(tel, tax, clusters)
    return {"ok": True, "gaps": len(gaps), "clusters": len(clusters),
            "candidates_created": len(created)}


@router.get("/admin/taxonomy/view", include_in_schema=False,
            response_class=HTMLResponse)
def admin_taxonomy_view(_user: str = Depends(require_admin)) -> str:
    """Minimal admin dashboard for the taxonomy: lists categories +
    pending candidates with approve/reject, a refresh button, and the
    duplicate / migration flags.  Fetches /admin/taxonomy as JSON."""
    return """<!doctype html><html><head><meta charset=utf-8>
<title>Taxonomy — Khayyam Math admin</title>
<link rel="icon" href="/favicon.ico?v=k3">
<style>
body{font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:2rem;color:#1a1d24}
h1{font-size:1.3rem} h2{font-size:1.05rem;margin-top:1.6rem}
.card{border:1px solid #dfe4ec;border-radius:8px;padding:.6rem .9rem;margin:.4rem 0}
button{font:inherit;padding:.25rem .7rem;border-radius:6px;border:1px solid #c7ced8;background:#f4f7fb;cursor:pointer}
button.ok{background:#1f6fe0;color:#fff;border-color:#1f6fe0}
.muted{color:#5a6470} code{background:#eef2f7;padding:0 .25rem;border-radius:3px}
.flag{color:#a10e2b}
</style></head><body>
<h1>Taxonomy</h1>
<p><button class=ok onclick="refresh()">Run curation pass</button>
<span id=msg class=muted></span></p>
<div id=root>loading…</div>
<script>
async function load(){
  const d = await (await fetch('/studio/admin/taxonomy')).json();
  if(!d.available){document.getElementById('root').textContent='telemetry disabled';return;}
  let h='<h2>Categories ('+d.categories.length+')</h2>';
  for(const c of d.categories) h+=`<div class=card><b>${c.title}</b> <code>${c.category_id}</code> · ${c.templates} template(s)</div>`;
  h+='<h2>Pending candidates ('+d.candidates.length+')</h2>';
  if(!d.candidates.length) h+='<p class=muted>none — run a curation pass.</p>';
  for(const c of d.candidates){
    h+=`<div class=card><b>${c.title||c.template_id}</b> <code>${c.kind}</code> → <code>${c.category_id}</code>
        <br><span class=muted>${c.member_count} similar prompts · golden: "${(c.golden_prompt||'').slice(0,80)}"</span><br>
        <button class=ok onclick="act('${c.candidate_id}','approve')">Approve</button>
        <button onclick="act('${c.candidate_id}','reject')">Reject</button></div>`;
  }
  if(d.duplicate_flags&&d.duplicate_flags.length){
    h+='<h2 class=flag>Cross-category duplicates ('+d.duplicate_flags.length+')</h2>';
    for(const f of d.duplicate_flags) h+=`<div class=card>cos ${f.cosine}: <code>${f.template_a}</code>@${f.category_a} ↔ <code>${f.template_b}</code>@${f.category_b}</div>`;
  }
  if(d.migration_suggestions&&d.migration_suggestions.length){
    h+='<h2>Migration suggestions ('+d.migration_suggestions.length+')</h2>';
    for(const m of d.migration_suggestions) h+=`<div class=card><code>${m.template_id}</code> ${m.from} → ${m.to} (${m.own_cos}→${m.to_cos})</div>`;
  }
  document.getElementById('root').innerHTML=h;
}
async function act(id,action){
  await fetch('/studio/admin/taxonomy/candidate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({candidate_id:id,action})});
  load();
}
async function refresh(){
  document.getElementById('msg').textContent=' running…';
  const r=await (await fetch('/studio/admin/taxonomy/refresh',{method:'POST'})).json();
  document.getElementById('msg').textContent=' '+JSON.stringify(r);
  load();
}
load();
</script></body></html>"""


@router.get("/health", include_in_schema=False)
def health() -> dict[str, Any]:
    """Coarse liveness for the Studio status pill.

    Returns ONLY ``{"status": "ok"|"unavailable"}`` — never the
    backend, the model name, or the upstream URL.  Those used to be in
    the payload and were visible to anyone reading the page's network
    traffic; they are internal implementation details.
    """
    backend = _backend()
    ok = True
    if backend == "vllm":
        url = _vllm_url()
        try:
            headers = {}
            api_key = os.environ.get("OPENAI_API_KEY")
            if api_key and "openai.com" in url:
                headers["Authorization"] = f"Bearer {api_key}"
            # 6s budget: a 2s probe to a remote provider from Fargate
            # times out intermittently even when the service is fine.
            # Any HTTP response — even 401/429 — proves the network
            # path works; only a connection/timeout error means down.
            with httpx.Client(timeout=6.0) as c:
                c.get(f"{url}/models", headers=headers)
        except Exception:  # noqa: BLE001
            ok = False
    else:
        ok = bool(os.environ.get("ANTHROPIC_API_KEY"))
    return {"status": "ok" if ok else "unavailable"}




_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"^[ \t]*//.*$", re.MULTILINE)


def _strip_client_comments(html: str) -> str:
    """Drop HTML/CSS/JS comments before serving a page.

    The source keeps its comments (they document non-obvious UI
    decisions) but the bytes the browser receives carry no
    architectural narration for someone reading "view source".
    Conservative: only ``<!-- -->`` blocks, ``/* */`` blocks, and
    full-line ``//`` comments — an inline trailing ``//`` is left
    untouched so a URL or regex literal is never corrupted.
    """
    html = _HTML_COMMENT_RE.sub("", html)
    html = _BLOCK_COMMENT_RE.sub("", html)
    html = _LINE_COMMENT_RE.sub("", html)
    return html


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def studio_index(request: Request):
    # Logged-out user landing here would otherwise see the SPA load,
    # type a prompt, and get a confusing 401 from /studio/chat.  Bounce
    # them straight to the login page instead.
    if auth_is_required() and current_user(request) is None:
        return RedirectResponse(url="/studio/auth/login", status_code=302)
    html_path = _STATIC / "studio.html"
    if not html_path.exists():
        raise HTTPException(500, "studio.html missing")
    # The studio.html file changes frequently as we iterate.  Firefox's
    # default heuristic caches HTML aggressively even on the same TCP
    # session, which left the user staring at stale UI long after the
    # server had new code.  Force a fresh fetch on every page load.
    return HTMLResponse(
        _strip_client_comments(html_path.read_text(encoding="utf-8")),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


