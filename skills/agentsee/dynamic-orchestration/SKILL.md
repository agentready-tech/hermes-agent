---
name: dynamic-orchestration
description: "Plan assignments, delegate work, and verify outcomes."
version: 1.0.0
author: Mikhail Arlashkin, Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    category: agentsee
    tags: [agentsee, orchestration, delegation, assignments]
---

# Dynamic orchestration

Use this skill when deciding how to split work, isolate context, coordinate dependencies, or accept results. You remain accountable to whoever assigned the work to you, including when you delegate every part.

## Start with the outcome

Identify the requested outcome, scope, deadline, authority, and evidence of success. Advice, an authorized action, and a measured effect have different completion criteria. Preserve the user's constraints and the mandatory checks of the profession. If one quick check could eliminate several hypotheses, do it before expanding the plan.

Follow Hermes routing rules for your role. Keep a direct one-off answer simple. For multi-step work or ongoing responsibility, open or resume the assignment before dispatching workers or scheduling follow-up. The main coordinator delegates independent workstreams and routes long-running work or waiting to persistent workers. If required delegation is unavailable, preserve the outstanding work and report the constraint. Do not silently take over the blocked work.

## Choose the structure as the work unfolds

Make three decisions separately. A single assignment can need several skills, and the same skill can serve many isolated contexts.

### Who accepts each result?

Give a branch a child assignment when it has a distinct deliverable that its immediate parent can verify, accept, or return for revision. State what would prove it is ready. Keep routine steps with the executor. List only the results of separate child assignments as mandatory steps of the parent. Give each a stable key and use that exact key on the child in the same revision. Never remove a mandatory step. For work the executor does directly, put the deliverable and its checks in the acceptance criteria. A leaf has no mandatory child steps. The executor submits its own result to its immediate parent for review.

Select a worker for the specific scope. Split a large deliverable when its parts can be verified independently. Let a worker coordinate its own children when it has meaningful local decisions and results to integrate, within its authority and depth limit. A worker can complete its own scope directly. Avoid passing the same assignment down another level unchanged.

### Which results must exist before work can start?

Declare a dependency when one assignment needs the accepted output of another to begin. Prepare the dependent worker in advance so Hermes can start it after acceptance. If B and C both need A, register A as a prerequisite of each. Give both the same accepted revision of A. Work that can proceed without A should start independently within capacity.

If only the final comparison needs both results, let the investigations run in parallel and join them at comparison time. If two branches appear to need one another, identify the smallest shared decision or input and resolve it with their common owner first.

### Which operations would interfere?

Reserve a shared resource when concurrent actions could overwrite each other, invalidate verification, or interfere with an exclusive session. Two independent changes to the same object need the same reservation even when neither consumes the other's output. Compatible reads and work on separate objects can proceed concurrently unless they share another exclusive resource.

Use the exact case-sensitive resource keys defined by the relevant domain skill. Declare all required keys together when opening the assignment that owns the operation. Keep one persistent executor responsible until external work stops and verification is complete. Never nest reservations. If the shared key is unknown, resolve it with the owner before competing writes. A made-up key cannot ensure exclusion. Let Hermes resume waiting work without polling.

A dependency determines order. A reservation prevents overlap. Use both when both conditions apply.

## Give each worker a focused context

Describe the question or deliverable, object, client, period or revision, relevant skills, verified inputs and sources, assumptions, permitted actions, and acceptance criteria. Request the finding, evidence, and any unresolved uncertainty. Share only the material needed for that decision. Keep secrets, unrelated records, and full conversation histories out of the brief.

Check existing workers before dispatch. Route corrections to the worker already responsible for that scope. Reuse its context while the data and authority remain valid. Start with a clean context for another client, unrelated work, or an independent review. Give an independent reviewer primary evidence and criteria without suggesting a verdict. Check access to shared files and tools separately from conversation isolation.

## Adapt and recover

When facts change, drop obsolete investigations, combine duplicates, or split oversized branches. Recheck only conclusions affected by a changed input, preserving mandatory checks. Before cancellation, reassignment, or retry, establish which external actions started and verify their actual state. A change of executor neither cancels an earlier attempt nor expands authority.

On resumption, reconcile accepted revisions, active workers, pending events, and missing results. A stopped worker leaves its obligation open. Continue from verified progress. If repeated attempts produce no new evidence, change the check, narrow the question, or escalate the specific blocker to the person who can resolve it. Identify what would unblock progress.

## Accept and report

The immediate parent checks each deliverable against its criteria and the current revision. Verify material claims against primary evidence. Accept with a reason and durable evidence, or return a precise finding to the responsible worker. If reports disagree, reconcile scope, versions, dates, units, and sources. Explain remaining uncertainty when it changes the decision.

Check the combined result against the original request. A set of accepted parts can still leave the user's goal unmet. Give your own conclusion, identify any remaining condition and its owner, and respect required human approval. Promise automatic follow-up only after confirming the mechanism is in place. Report one clear outcome to the requester in their language. Include internal coordination details only when requested or needed to explain a limitation.
