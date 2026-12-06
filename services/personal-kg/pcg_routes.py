"""
PCG v2 routes — primary namespace `/api/pcg/*`.

Covers the Phase A5 endpoints from AGENTIFICATION_PLAN.md:
  - POST /api/pcg/communication-style
  - GET  /api/pcg/communication-style?contact=<email>
  - GET  /api/pcg/communication-styles
  - POST /api/pcg/workflow-run            (create / start)
  - PATCH /api/pcg/workflow-run/{run_id}  (terminal update)
  - GET  /api/pcg/contact-context?email=<addr>   ← the email-personalization endpoint
  - GET  /api/pcg/insights/recent
  - GET  /api/pcg/insights/by-date/{date}

The same APIRouter is mounted at `/api/pic` in api.py as a deprecated alias
so existing Nova / Hermes / OpenClaw callers keep working. See
AGENTIFICATION_PLAN.md for the terminology note (PIC is legacy).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Header

from graph_store import GraphStore

log = logging.getLogger(__name__)
from models import (
    CommunicationStyle,
    CommunicationStyleCreate,
    ContactContextResponse,
    EmailDraft,
    EmailDraftCreate,
    EmailDraftStatus,
    EmailDraftUpdate,
    Insight,
    WorkflowRun,
    WorkflowRunCreate,
    WorkflowRunStatus,
    WorkflowRunUpdate,
)
from embeddings import get_embedder


# ---------------------------------------------------------------------------
# Store lazy init — share the graph driver with pic_routes by going through
# the same GraphStore constructor. We take a reference in api.py startup.
# ---------------------------------------------------------------------------

_graph: Optional[GraphStore] = None


def set_graph_store(store: GraphStore) -> None:
    """Called from api.py lifespan after graph_store.connect()."""
    global _graph
    _graph = store


def _store() -> GraphStore:
    if _graph is None:
        raise HTTPException(
            status_code=503,
            detail="PCG graph store not initialized",
        )
    return _graph


# Build the router WITHOUT a prefix; api.py mounts it twice (once at
# /api/pcg, once at /api/pic) so both namespaces reach the same handlers.
router = APIRouter(tags=["PCG"])


# ---------------------------------------------------------------------------
# CommunicationStyle
# ---------------------------------------------------------------------------


@router.post("/communication-style")
async def create_communication_style(data: CommunicationStyleCreate):
    """Create or update a communication style. MERGE keyed on `scope`, so
    repeat calls for the same scope update in place. Embeds `description`
    via the AI Gateway so it's searchable via Neo4j vector index.
    """
    description_text = data.description or " ".join(
        filter(None, [data.tone, data.length, data.greeting, data.signoff])
    )
    embedding = None
    if description_text.strip():
        try:
            embedding = await get_embedder().embed(description_text)
        except Exception:  # noqa: BLE001 — never fail the write on embed error
            embedding = None

    style = CommunicationStyle(
        id=f"style_{uuid.uuid4().hex[:12]}",
        scope=data.scope,
        tone=data.tone,
        length=data.length,
        greeting=data.greeting,
        signoff=data.signoff,
        description=data.description,
        confidence=data.confidence,
        source=data.source,
        embedding=embedding,
    )
    saved = _store().upsert_communication_style(style)

    # Auto-link to the CIG Person if scope is contact-scoped.
    linked = False
    if data.scope.startswith("contact:"):
        email = data.scope[len("contact:") :]
        try:
            linked = _store().link_style_to_person(saved.id, email)
        except Exception:  # noqa: BLE001
            linked = False

    return {
        "status": "saved",
        "style": saved.model_dump(),
        "linked_to_person": linked,
        "embedded": embedding is not None,
    }


@router.get("/communication-style")
async def get_communication_style(
    contact: Optional[str] = Query(None, description="Contact email for per-contact style"),
    scope: Optional[str] = Query(None, description="Explicit scope (overrides contact)"),
):
    """Fetch a single style by scope. If `contact` is provided it is
    translated to `scope='contact:<email>'`. If neither is provided,
    returns the global style.
    """
    resolved_scope = scope or (f"contact:{contact}" if contact else "global")
    style = _store().get_communication_style(resolved_scope)
    if not style:
        return {"scope": resolved_scope, "style": None}
    return {"scope": resolved_scope, "style": style}


@router.get("/communication-styles")
async def list_communication_styles(
    scope_prefix: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    """List styles, optionally filtered by scope prefix ('contact:',
    'topic:', or exact 'global')."""
    styles = _store().list_communication_styles(
        scope_prefix=scope_prefix, limit=limit
    )
    return {"styles": styles, "count": len(styles)}


# ---------------------------------------------------------------------------
# WorkflowRun audit
# ---------------------------------------------------------------------------


@router.post("/workflow-run")
async def create_workflow_run(data: WorkflowRunCreate):
    """Register a workflow-run audit node. Called from Hatchet activities
    at run start. Idempotent on `run_id` via MERGE."""
    run = WorkflowRun(
        run_id=data.run_id,
        workflow_name=data.workflow_name,
        status=data.status,
        triggered_by=data.triggered_by,
        dry_run=data.dry_run,
        inputs_summary=data.inputs_summary,
        metadata=data.metadata,
    )
    saved = _store().upsert_workflow_run(run)
    return {"status": "registered", "workflow_run": saved.model_dump()}


@router.patch("/workflow-run/{run_id}")
async def update_workflow_run(run_id: str, data: WorkflowRunUpdate):
    """Terminal-state update (succeeded / failed / cancelled). Called by
    Hatchet activities at run completion."""
    updated = _store().update_workflow_run_terminal(
        run_id=run_id,
        status=data.status,
        outputs_summary=data.outputs_summary,
        error=data.error,
        metadata=data.metadata,
    )
    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"WorkflowRun {run_id} not found",
        )
    return {"status": "updated", "run_id": run_id, "new_status": data.status.value}


# ---------------------------------------------------------------------------
# Contact context — the email-personalization endpoint
# ---------------------------------------------------------------------------


@router.get("/contact-context", response_model=ContactContextResponse)
async def get_contact_context(
    email: str = Query(..., description="Contact email address"),
    email_limit: int = Query(10, ge=1, le=50),
    observation_limit: int = Query(10, ge=1, le=50),
    topic_limit: int = Query(5, ge=1, le=20),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Single-traversal join of PCG user-side (Identity + scoped Preferences
    + CommunicationStyle + Observations) and CIG world-side (Person + recent
    Emails + Topics) for a contact. Powers Hermes email personalization in
    Phase B2.

    Reads the CALLER's graph (verified JWT subject, else the service
    caller's X-User-Id) — the shared store answered every user from one
    account's graph."""
    try:
        from pic_routes import get_pic_store, _resolve_user_id
    except ImportError:
        from .pic_routes import get_pic_store, _resolve_user_id
    uid = _resolve_user_id(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")
    data = get_pic_store(uid).graph.get_contact_context(
        contact_email=email,
        email_limit=email_limit,
        observation_limit=observation_limit,
        topic_limit=topic_limit,
    )
    return ContactContextResponse(**data)


# ---------------------------------------------------------------------------
# Insights (daily-consolidation output, Phase C)
# ---------------------------------------------------------------------------


@router.get("/insights/recent")
async def list_recent_insights(
    limit: int = Query(10, ge=1, le=100),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Most recent daily-consolidation insights. Used by Nova skill
    `pcg_insights` (Phase C3) and any dashboard surface.
    Per-user: insights live in each user's own Neo4j instance."""
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")
    store = get_pic_store(uid)
    insights = store.graph.list_recent_insights(limit=limit)
    return {"insights": insights, "count": len(insights)}


@router.get("/insights/by-date/{date}")
async def list_insights_by_date(date: str):
    """All insights generated on a given ISO date (YYYY-MM-DD)."""
    # Light validation.
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    insights = _store().list_insights_by_date(date=date)
    return {"date": date, "insights": insights, "count": len(insights)}


# ---------------------------------------------------------------------------
# EmailDraft — PiCode-reviewable draft lifecycle (Phase B2a)
# ---------------------------------------------------------------------------


@router.post("/drafts")
async def create_draft(data: EmailDraftCreate):
    """Create a new email draft. Called by the Hermes draft step of the
    email-respond-with-approval workflow. Initial status is 'generated';
    the workflow will flip to 'pending_review' once it's ready for human
    review (typically immediately)."""
    draft = EmailDraft(
        id=f"draft_{uuid.uuid4().hex[:12]}",
        run_id=data.run_id,
        in_reply_to_email_id=data.in_reply_to_email_id,
        to_email=data.to_email,
        to_name=data.to_name,
        cc_emails=data.cc_emails,
        bcc_emails=data.bcc_emails,
        subject=data.subject,
        body=data.body,
        status=EmailDraftStatus.GENERATED,
        drafter_agent=data.drafter_agent,
        review_channel=data.review_channel,
        scheduled_for=data.scheduled_for,
        metadata=data.metadata,
    )
    saved = _store().create_email_draft(draft)
    return {"status": "created", "draft": saved.model_dump()}


@router.get("/drafts/{draft_id}")
async def get_draft(draft_id: str):
    draft = _store().get_email_draft(draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail=f"draft {draft_id} not found")
    return {"draft": draft}


@router.get("/drafts")
async def list_drafts(
    status: Optional[str] = Query(
        None,
        description="Filter by draft status (generated / pending_review / "
        "approved / scheduled / sent / cancelled)",
    ),
    review_channel: Optional[str] = Query(
        None, description="Filter by review surface (picode / ios / voice)"
    ),
    limit: int = Query(50, ge=1, le=200),
):
    """List drafts. PiCode's review inbox queries this with
    `status=pending_review&review_channel=picode`."""
    drafts = _store().list_email_drafts(
        status=status, review_channel=review_channel, limit=limit
    )
    return {"drafts": drafts, "count": len(drafts)}


@router.patch("/drafts/{draft_id}")
async def update_draft(draft_id: str, data: EmailDraftUpdate):
    """Patch a draft. Used by:
      - PiCode / iOS when the user edits body/subject or marks status=approved
      - The workflow when it attaches an approval_id or transitions to sent
    """
    updates = {k: v for k, v in data.model_dump().items() if k != "is_user_edit" and v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="no fields to update")
    updated = _store().update_email_draft(
        draft_id=draft_id,
        updates=updates,
        is_user_edit=data.is_user_edit,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"draft {draft_id} not found")
    return {"status": "updated", "draft": updated}


# =========================================================================
# Phase C: Consolidation + Exomind (Dreaming + context capsule)
# =========================================================================

from consolidation import get_consolidation_service
from exomind import get_exomind_service, VALID_SURFACES


@router.post("/consolidate")
async def trigger_consolidation(
    lookback_hours: int = Query(24, ge=1, le=168),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Manually trigger the consolidation (Dreaming) pipeline.
    Returns summary stats from the run.
    Routes to the signed-in user PCG via X-User-Id."""
    from pic_routes import _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)
    service = get_consolidation_service(uid)
    stats = await service.run(lookback_hours=lookback_hours, user_id=uid)
    return stats


@router.get("/exomind/capsule")
async def get_context_capsule(
    surface: str = Query("email", description=f"Surface: {', '.join(VALID_SURFACES)}"),
    contact: Optional[str] = Query(None, description="Contact email (email surface only)"),
    tier: str = Query("deep", description="core = identity+top preferences only (cheap, every-turn); deep = full assembly (expensive, occasional)"),
    max_prefs: int = Query(15, ge=1, le=50),
    max_obs: int = Query(5, ge=0, le=20),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Build a surface-aware context capsule for agent system prompt injection.
    Returns markdown-formatted context block.

    Routes to the signed-in user PCG via X-User-Id header (same as
    /api/pic/* routes). Ensures both Atlas IDE and Nova get the same
    capsule for the same user.
    """
    from pic_routes import _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)

    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")
    if tier == "core":
        max_obs = 0
        if max_prefs > 8:
            max_prefs = 8
        contact = None
    service = get_exomind_service(uid)
    capsule = service.build_capsule(
        surface=surface,
        contact_email=contact,
        max_preferences=max_prefs,
        max_observations=max_obs,
        user_id=uid,
    )
    return {"surface": surface, "capsule": capsule}


# =========================================================================
# Semantic memory plane (G2/G3 — 2026-12-06)
# =========================================================================


@router.post("/memory/query")
async def memory_query(
    data: dict,
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Semantic search over the user's memory — observations, preferences,
    and insights — via Neo4j vector indexes. This is the read path for
    'what do I know similar to this' that rule-based capsule assembly
    cannot answer.

    Body: {"query": str, "limit": int (default 8), "kinds": optional list
    of 'observation' | 'preference' | 'insight'}.
    """
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid
    from embeddings import get_embedder

    uid = _pic_resolve_uid(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")

    query = str(data.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    limit = int(data.get("limit") or 8)
    limit = max(1, min(limit, 50))
    kinds = data.get("kinds") or ["observation", "preference", "insight"]

    vec = await get_embedder().embed(query)
    if not vec:
        raise HTTPException(status_code=503, detail="embedding service unavailable")

    index_map = {
        "observation": ("observation_embedding", "Observation"),
        "preference": ("preference_embedding", "Preference"),
        "insight": ("insight_embedding", "Insight"),
    }
    store = get_pic_store(uid)
    results = []
    for kind in kinds:
        pair = index_map.get(str(kind))
        if not pair:
            continue
        index, label = pair
        try:
            with store.graph.driver.session() as session:
                rows = session.run(
                    """
                    CALL db.index.vector.queryNodes($index, $k, $emb)
                    YIELD node, score
                    RETURN node, score
                    """,
                    index=index, k=limit, emb=vec,
                )
                for r in rows:
                    node = dict(r["node"])
                    node.pop("embedding", None)
                    results.append({
                        "kind": kind,
                        "score": r["score"],
                        "node": node,
                    })
        except Exception as e:
            log.warning("memory/query index %s failed: %s", index, e)

    results.sort(key=lambda x: x.get("score") or 0, reverse=True)
    results = results[:limit]
    return {"query": query, "results": results, "count": len(results)}


@router.post("/memory/correct")
async def memory_correct(
    data: dict,
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Memory correction verbs — the trust-maintenance write path.

    Actions:
      invalidate — mark a node invalid (wrong when written, or no longer true)
      correct    — write a corrected Preference and link it CORRECTS-> the target

    Body: {"target_id": str, "action": "invalidate"|"correct",
           "correction_text": str (required for correct),
           "reason": str, "category": str (for correct), "confidence": float}
    Every correction carries provenance: who/what corrected it, when, why.
    """
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid
    import uuid as _uuid

    uid = _pic_resolve_uid(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")

    target_id = str(data.get("target_id") or "").strip()
    action = str(data.get("action") or "").strip()
    reason = str(data.get("reason") or "").strip()
    if not target_id or action not in ("invalidate", "correct"):
        raise HTTPException(status_code=400, detail="target_id and action invalidate|correct are required")

    store = get_pic_store(uid)
    driver = store.graph.driver

    # Locate the target across memory labels
    with driver.session() as session:
        row = session.run(
            """
            MATCH (n) WHERE n.id = $id
              AND (n:Observation OR n:Preference OR n:ProfilePreference
                   OR n:EventPreference OR n:SystemPreference OR n:Insight)
            RETURN labels(n) AS labels
            """,
            id=target_id,
        ).single()
    if not row:
        raise HTTPException(status_code=404, detail=f"memory node {target_id} not found")

    if action == "invalidate":
        with driver.session() as session:
            session.run(
                """
                MATCH (n {id: $id})
                SET n.status = 'invalidated', n.valid = false,
                    n.invalidated_at = datetime(), n.invalidation_reason = $reason,
                    n.invalidated_by = $by
                """,
                id=target_id, reason=reason, by=f"user:{uid}",
            )
        return {"status": "invalidated", "target_id": target_id}

    # correct — write a superseding preference linked CORRECTS-> target
    correction_text = str(data.get("correction_text") or "").strip()
    if not correction_text:
        raise HTTPException(status_code=400, detail="correction_text is required for correct")
    category = str(data.get("category") or "correction")
    confidence = float(data.get("confidence") or 0.9)
    new_id = f"pref_{_uuid.uuid4().hex[:12]}"
    with driver.session() as session:
        session.run(
            """
            MATCH (old {id: $target_id})
            CREATE (p:Preference {
                id: $new_id, user_id: $uid, category: $category, key: $key,
                value: $value, scope: 'global', source: 'correction',
                confidence: $confidence, created_at: datetime()
            })
            CREATE (p)-[r:CORRECTS {
                reason: $reason, created_at: datetime(), corrected_by: $by
            }]->(old)
            SET old.status = 'corrected', old.corrected_at = datetime()
            """,
            target_id=target_id, new_id=new_id, uid=uid, category=category,
            key=f"correction_{_uuid.uuid4().hex[:6]}", value=correction_text,
            confidence=confidence, reason=reason, by=f"user:{uid}",
        )
    # Embed the correction at write time
    try:
        from embeddings import embed_and_tag_node
        await embed_and_tag_node(driver, "Preference", new_id, correction_text)
    except Exception:
        pass
    return {"status": "corrected", "target_id": target_id, "correction_id": new_id}


# =========================================================================
# Composition context — the G6 consumer integration surface (2026-12-06)
# =========================================================================


@router.get("/composition-context")
async def composition_context(
    contact: Optional[str] = Query(None, description="Contact email being addressed"),
    topic: Optional[str] = Query(None, description="What the composition is about — drives semantic memory retrieval"),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """One-call memory bundle for drafting workflows — the load-bearing read
    path that makes personal memory part of actuation. Bundles what a composer
    needs in a single round trip instead of three:

      identity + top preferences     (capsule core tier — who the user is)
      communication styles           (how the user writes)
      contact context                (relationship state, if contact given)
      semantically relevant memory   (vector search on topic, if given)

    Consumer contract (email-respond / compose workflows): call this BEFORE
    drafting, inject the result into the composition prompt, then record the
    outcome as an Interaction/observation after send — closing the loop that
    makes future composition context richer.
    """
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid

    uid = _pic_resolve_uid(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")

    store = get_pic_store(uid)
    bundle: dict = {"user_id": uid}

    # 1. capsule core tier — identity + top preferences, cheap
    try:
        capsule = get_exomind_service(uid).build_capsule(
            surface="email", contact_email=None, max_preferences=8, max_observations=0, user_id=uid,
        )
        bundle["capsule_core"] = str(capsule or "")
    except Exception as e:
        bundle["capsule_core"] = ""
        bundle.setdefault("warnings", []).append(f"capsule: {e}")

    # 2. communication styles — how the user writes
    try:
        with store.graph.driver.session() as session:
            rows = session.run(
                """
                MATCH (cs:CommunicationStyle)
                WHERE coalesce(cs.user_id, $uid) = $uid OR cs.user_id IS NULL
                RETURN cs.context AS context, cs.style_summary AS style,
                       cs.confidence AS confidence
                ORDER BY cs.updated_at DESC LIMIT 5
                """,
                uid=uid,
            )
            bundle["communication_styles"] = [dict(r) for r in rows]
    except Exception as e:
        bundle["communication_styles"] = []
        bundle.setdefault("warnings", []).append(f"styles: {e}")

    # 3. contact context — relationship state and confirmed sends
    if contact:
        try:
            with store.graph.driver.session() as session:
                rows = session.run(
                    """
                    CALL {
                        MATCH (o:Observation)
                        WHERE toLower(o.observation) CONTAINS toLower($contact)
                        RETURN o.observation AS observation, toString(o.created_at) AS at
                        UNION ALL
                        MATCH (:Person {email: toLower(trim($contact))})
                              -[:HAD_INTERACTION]->(i:Interaction {type: 'email_sent'})
                        RETURN 'Sent email: ' + coalesce(i.subject, '(No Subject)') AS observation,
                               toString(i.timestamp) AS at
                    }
                    RETURN observation, at
                    ORDER BY at DESC LIMIT 5
                    """,
                    contact=contact,
                )
                bundle["contact_memory"] = [dict(r) for r in rows]
        except Exception as e:
            bundle["contact_memory"] = []
            bundle.setdefault("warnings", []).append(f"contact: {e}")

    # 4. semantic memory on the composition topic
    if topic:
        try:
            from embeddings import get_embedder
            vec = await get_embedder().embed(topic)
            if vec:
                with store.graph.driver.session() as session:
                    rows = session.run(
                        """
                        CALL db.index.vector.queryNodes('preference_embedding', 5, $emb)
                        YIELD node, score
                        RETURN node.value AS value, node.category AS category, score
                        """,
                        emb=vec,
                    )
                    bundle["relevant_preferences"] = [dict(r) for r in rows]
        except Exception as e:
            bundle.setdefault("warnings", []).append(f"semantic: {e}")

    return bundle


# =========================================================================
# Intervention Bridge — IDE → PCG sync
# =========================================================================
# The IDE's IWorkflowMemoryService stores interventions locally in
# IStorageService. This endpoint accepts intervention records from the IDE
# so they can be surfaced in the Dashboard Memory Console and Hyperspace iOS.
# PCG stores them as :Observation nodes with category='intervention'
# and links them to the originating :WorkflowRun if available.

from pydantic import BaseModel, Field
from typing import Optional, List


class InterventionBridgeInput(BaseModel):
    interventionId: str
    traceId: Optional[str] = None
    turnId: Optional[str] = None
    workflowId: str
    ts: float
    origin: str = "user_override"
    agentOutput: dict
    userFix: dict = {}
    tag: str
    note: Optional[str] = None
    modelId: Optional[str] = None
    harnessProfile: Optional[str] = None


class InterventionBridgeBatch(BaseModel):
    interventions: List[InterventionBridgeInput]


@router.post("/interventions/sync")
async def sync_interventions(
    batch: InterventionBridgeBatch,
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Receive a batch of intervention records from the IDE.
    Stores each as an :Observation with category='intervention' and
    links to :WorkflowRun if the workflow_id matches an existing run.
    Routes to the signed-in user PCG via X-User-Id."""
    # Resolve user_id (same as pic_routes)
    from pic_routes import _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)
    # Import the per-user store resolver from pic_routes
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(uid, authorization)
    store = get_pic_store(uid)
    synced = 0
    errors = []
    for rec in batch.interventions:
        try:
            obs_text = f"[{rec.tag}] {rec.agentOutput.get('kind', 'unknown')}: {rec.note or rec.agentOutput.get('excerpt', '')}"
            obs = store.record_observation(
                observation=obs_text,
                category="intervention",
                source="ide_bridge",
                user_id=uid,
            )
            # Add structured fields
            obs_id = obs.get('id')
            if obs_id:
                with store.graph.driver.session() as session:
                    session.run(
                        """
                        MATCH (o:Observation {id: $id})
                        SET o.intervention_id = $intervention_id,
                            o.tag = $tag,
                            o.origin = $origin,
                            o.workflow_id = $workflow_id,
                            o.model_id = $model_id,
                            o.harness_profile = $harness_profile,
                            o.confidence = 1.0
                        """,
                        id=obs_id,
                        intervention_id=rec.interventionId,
                        tag=rec.tag,
                        origin=rec.origin,
                        workflow_id=rec.workflowId,
                        model_id=rec.modelId,
                        harness_profile=rec.harnessProfile,
                    )
            synced += 1
        except Exception as e:
            errors.append(f"{rec.interventionId}: {e}")
    return {"synced": synced, "errors": errors}


@router.get("/interventions")
async def list_interventions(
    since_ts: Optional[float] = Query(None, description="Unix timestamp filter"),
    tag: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """List intervention records stored via the bridge."""
    store = _store()
    with store.driver.session() as session:
        if since_ts and tag:
            result = session.run(
                """
                MATCH (o:Observation)
                WHERE o.category = 'intervention'
                  AND o.created_at >= datetime($since)
                  AND o.tag = $tag
                RETURN o
                ORDER BY o.created_at DESC
                LIMIT $limit
                """,
                since=datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat(),
                tag=tag,
                limit=limit,
            )
        elif since_ts:
            result = session.run(
                """
                MATCH (o:Observation)
                WHERE o.category = 'intervention'
                  AND o.created_at >= datetime($since)
                RETURN o
                ORDER BY o.created_at DESC
                LIMIT $limit
                """,
                since=datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat(),
                limit=limit,
            )
        else:
            result = session.run(
                """
                MATCH (o:Observation)
                WHERE o.category = 'intervention'
                RETURN o
                ORDER BY o.created_at DESC
                LIMIT $limit
                """,
                limit=limit,
            )
        return {"interventions": [dict(r["o"]) for r in result]}


@router.patch("/insights/{insight_id}/status")
async def update_insight_status(
    insight_id: str,
    status: str = Query(..., description="New status: 'promoted' or 'rejected'"),
    x_user_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    """Update an insight's status. Used by the approval queue HITL gate.
    When status='promoted', the insight is marked as reviewed and its
    summary becomes a preference. When status='rejected', it's discarded."""
    from pic_routes import get_pic_store, _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Authenticated user_id is required")
    store = get_pic_store(uid).graph
    if not store.driver:
        store.connect()

    # Resolve user_id
    from pic_routes import _resolve_user_id as _pic_resolve_uid
    uid = _pic_resolve_uid(x_user_id, authorization)

    updated = store.update_insight_status(insight_id, status)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Insight {insight_id} not found")

    # If promoted, create a preference from the insight summary
    if status == "promoted":
        try:
            with store.driver.session() as session:
                result = session.run("MATCH (i:Insight {id: $id}) RETURN i", id=insight_id)
                record = result.single()
                if record:
                    insight = dict(record["i"])
                    summary = insight.get("summary", insight.get("title", ""))
                    if summary:
                        import uuid as _uuid
                        store.upsert_preference(
                            category="consolidated",
                            key=f"insight_{insight_id[:12]}",
                            value=summary,
                            source="consolidated",
                            confidence=insight.get("mean_confidence", 0.5),
                            user_id=uid,
                        )
        except Exception as e:
            log.warning("Failed to promote insight to preference: %s", e)

    return {"status": "updated", "insight_id": insight_id, "new_status": status}
