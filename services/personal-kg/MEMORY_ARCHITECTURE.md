# Memory Architecture — Working Memory, Long-Term Memory, and the Dream State

> Definitive mapping of the cognitive memory planes across the AI Homelab
> (2026-12-06). This document answers: which system is the working memory and
> personality substrate, which is the long-term memory, and which is the dream
> state — and how they connect.

## The four-plane model

```
┌─────────────────────────────────────────────────────────────────────┐
│  PLANE 1 — WORKING MEMORY (ephemeral, per-turn)                     │
│  FSD harness session state · ContextHub live deltas · agent cells   │
│  Where: PiCode pi-agent sessions, trajectories, KV cache            │
│  Lifetime: seconds–hours. Never authoritative.                      │
└──────────────┬──────────────────────────────────────────────────────┘
               │ observations, interventions, outcomes (write path)
               ▼
┌─────────────────────────────────────────────────────────────────────┐
│  PLANE 2 — LONG-TERM MEMORY (persistent, canonical)                 │
│  PCG per-user Neo4j graphs (:8765 service, per-user instances)      │
│  Episodic:   Observation (raw events, what happened)                │
│  Semantic:   Preference / ProfilePreference / Goal (what is true)   │
│  Procedural: WorkflowRun / skills feedback (what works)             │
│  Health:     PulseEntry, HealthProfile                              │
│  Personality: Identity + CommunicationStyle (who the user is,       │
│               how they write — the character substrate)             │
│  Lifetime: permanent, with lifecycle (decay/archive/correct)        │
└──────────────┬──────────────────────────────────────────────────────┘
               │ nightly consolidation (the dream pass)
               ▼
┌─────────────────────────────────────────────────────────────────────┐
│  PLANE 3 — DREAM STATE (offline synthesis, not a store)             │
│  pcg consolidation cron + Nova dream pass                           │
│  The dream state is a PROCESS, not a database. Its artifacts live   │
│  in the long-term graph as:                                         │
│    Insight nodes        — dreamed patterns (cluster summaries)      │
│    :CONSOLIDATES edges  — provenance: which episodes formed it      │
│    :PROMOTED_TO edges   — insight crystallized into Preference      │
│    :CONTRADICTS edges   — truth-maintenance conflicts to resolve    │
│    contradiction Insights — pending review                          │
│  Dreaming = compression: episodes → patterns → durable knowledge    │
└──────────────┬──────────────────────────────────────────────────────┘
               │ capsule + memory/query (retrieval at inference time)
               ▼
┌─────────────────────────────────────────────────────────────────────┐
│  PLANE 4 — JUDGMENT / DOMAIN SUBSTRATE (parallel system)            │
│  CIG per-user graphs — communications intelligence                  │
│  Relationship topology, commitments, thread states, urgencies —     │
│  the judgment layer for the email/comms domain. Feeds PCG with      │
│  observations; is queried through /v1/agent/query. NOT the same     │
│  thing as personal memory — CIG is domain truth, PCG is the person. │
└─────────────────────────────────────────────────────────────────────┘
```

## Direct answers

**Working memory + personality:**
- Working memory = the FSD harness session/trajectory plane (PiCode agent
  cells). It is transient attention, not memory in the archival sense.
- Personality/character = PCG `Identity` + `CommunicationStyle` + promoted
  `Preference` nodes, surfaced through the exomind capsule. This is what the
  harness injects so the agent speaks *as itself* and *to this user*
  correctly. (Note: CommunicationStyle is currently unpopulated — the
  personalization loop has never completed a full cycle.)

**Long-term memory** = the PCG per-user Neo4j graph. Canonical, embedded
(2048-dim vectors since 2026-12-06), lifecycle-managed, user-scoped. Three
memory types in one store: episodic (Observation), semantic (Preference/Goal),
procedural (WorkflowRun/skill outcomes).

**Dream state graph** = not a separate database. It is the nightly
consolidation *process* whose artifacts are the Insight layer of the PCG
graph: `(:Observation)<-[:CONSOLIDATES]-(:Insight)-[:PROMOTED_TO]->(:Preference)`
plus `:CONTRADICTS` edges for unresolved conflicts. Nova's dream pass is the
conversational equivalent (session compaction → fact promotion). The dream
state is where episodic memory becomes semantic knowledge — the same
compression-oriented consolidation as biological sleep.

## The retrieval paths (inference time)

| Path | Tier | Use |
|---|---|---|
| `/api/pcg/exomind/capsule?tier=core` | cheap, every-turn | identity + top preferences |
| `/api/pcg/exomind/capsule?tier=deep` | expensive, occasional | full assembly incl. observations |
| `/api/pcg/memory/query` | semantic | vector similarity over Observation/Preference/Insight |
| `/api/pcg/memory/correct` | maintenance | invalidate/correct verbs with provenance |

## Honest status (2026-12-06)

Working: write path (unified JWT), embeddings at write + backfill (857 nodes),
semantic query, correction verbs, lifecycle decay, contradiction detection,
tiered capsule, per-user isolation, nightly cron.

Not yet working: CommunicationStyle population (0 rows), consumer wiring of
memory into drafting workflows (Phase B never landed), insight approval drain
surface, multi-user parity beyond Eleazar.

## The actuation integration contract (G6 — 2026-12-06)

`GET /api/pcg/composition-context?contact=<email>&topic=<text>` is the
single-call memory bundle for drafting/composition workflows. It returns:
capsule_core (identity + top preferences), communication_styles,
contact_memory, and relevant_preferences (vector-matched on topic).

Consumer contract: composition workflows call this BEFORE drafting, inject
the bundle into the composition prompt, then record the outcome as an
observation after send — closing the loop that enriches future memory.
Remaining wiring: the Hatchet email workflows in CIG `workflows/` must make
this call; the endpoint is live and validated (capsule 1.7k chars + 5
vector-ranked preferences per call).
