"""Server-owned ready text in the native session FIFO.

The checkpoint writes the admission and its transcript row in the Goal transaction.
Only the gateway dispatches it. Ordinary input claims never consume these rows.
"""
import asyncio
import hashlib
import json
import logging
import sqlite3
import time
import uuid

from hermes_state_keys import admission_fingerprint
from hermes_state_runtime import GOAL_PUBLICATION_PRINCIPAL as PRINCIPAL
from hermes_state_runtime import RuntimeStoreError, _canonical_chain, _epoch

KIND = "goal_publication_v1"
logger = logging.getLogger(__name__)


def publication_writer(agent, project_id, evidence_id, text):
    from hermes_runtime.adapters.goal_turn import admitted_input

    row = admitted_input.get()
    if not row:
        raise RuntimeStoreError("admission_conflict")
    from hermes_runtime.sessions import HOME_SESSION_ID

    owner = row["target_session_id"]
    if owner != HOME_SESSION_ID:
        raise RuntimeStoreError("permission_denied")
    request_id = f"goal:{project_id}:{evidence_id}"
    epoch = row["owner_epoch"]
    target = agent.session_id
    payload = {KIND: {"source_admission": row["admission_id"], "text": text}}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    digest = admission_fingerprint(canonical_target=owner, payload={"input": payload, "intent": "queue"})

    def write(conn):
        _epoch(conn, epoch)
        source = conn.execute(
            """SELECT a.payload_json FROM session_admissions a
               JOIN sessions s ON s.id=a.target_session_id AND s.runtime_generation=a.generation
               WHERE a.admission_id=? AND a.target_session_id=?
                 AND a.owner_epoch=? AND a.generation=? AND a.status='started'""",
            (row["admission_id"], owner, epoch, row["generation"]),
        ).fetchone()
        if source is None or _canonical_chain(conn, owner)[-1] != target:
            raise RuntimeStoreError("admission_conflict")
        source_payload = json.loads(source[0])
        if not (source_payload.get("local_automation_v1")
                or source_payload.get("native_text_v1", {}).get("automation")):
            raise RuntimeStoreError("permission_denied")
        identity = uuid.uuid4().hex
        inserted = conn.execute(
            """INSERT INTO session_admissions(admission_id,request_id,principal_id,target_session_id,
               lineage_json,payload_json,payload_digest,intent,status,owner_epoch)
               VALUES(?,?,?,?,?,?,?,'queue','queued',?)
               ON CONFLICT(principal_id,target_session_id,request_id) DO NOTHING""",
            (identity, request_id, PRINCIPAL, owner, json.dumps([owner]), encoded, digest, epoch),
        )
        if inserted.rowcount:
            # The project writer uses tuple rows. The canonical transcript writer needs named rows.
            original = conn.row_factory
            conn.row_factory = sqlite3.Row
            try:
                agent._session_db._append_messages_in_transaction(conn, target, [{
                    "role": "assistant", "content": text, "timestamp": time.time(),
                    "display_metadata": {KIND: identity},
                }], turn_lease_holder=getattr(agent, "_active_session_turn_lease_holder", None))
            finally:
                conn.row_factory = original

    return write


def pending_publications(authority, session_id):
    from hermes_state_runtime import _row

    return [_row(row) for row in authority.db._read_all(
        """SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued'
           AND principal_id=? ORDER BY seq""", (session_id, PRINCIPAL))]


async def _route(authority, ref, live, publication):
    from gateway.session_automation import _route_identity, check_local_automation
    from gateway.session_envelope import check_native_route
    from gateway.session_ingress_context import reauthorize_roles
    from hermes_runtime.adapters.main_transport import native_head_source
    from hermes_state_runtime import get_session_admission

    source = await asyncio.to_thread(get_session_admission, authority.db,
                                     admission_id=publication[KIND]["source_admission"])
    if source is None or source["target_session_id"] != ref.session_id:
        raise RuntimeStoreError("permission_denied")
    payload = source["payload"]
    if "local_automation_v1" in payload:
        check_local_automation(authority, ref, source)
        return None
    if not payload.get("native_text_v1", {}).get("automation"):
        raise RuntimeStoreError("permission_denied")
    available = native_head_source(authority, live, payload)
    adapter = authority.runner._adapter_for_source(available)
    delivery_source, route = await check_native_route(
        authority.runner, payload, authority.physical_target(ref), available, adapter)
    entry = authority.runner.session_store.lookup_by_session_key(route)
    if entry is None or entry.origin is None or _route_identity(entry.origin) != _route_identity(delivery_source):
        raise RuntimeStoreError("admission_conflict")
    runner = authority.runner
    provenance = payload["native_text_v1"].get("provenance")
    role = await reauthorize_roles(runner, delivery_source, provenance)
    delegated = role or bool(provenance and "relay" in provenance) or runner._adapter_flag(
        delivery_source.platform, "authorization_is_upstream", runner._adapter_profile_for_source(delivery_source))
    if not runner._is_user_authorized_for_source(delivery_source, allow_adapter_delegation=delegated):
        raise RuntimeStoreError("permission_denied")
    return adapter, delivery_source, route


def _settle(authority, row, outcome):
    def write(conn):
        _epoch(conn, authority.epoch)
        return conn.execute(
            """UPDATE session_admissions SET status='terminal',outcome=?,owner_epoch=?
               WHERE admission_id=? AND principal_id=? AND status='queued'""",
            (outcome, authority.epoch, row["admission_id"], PRINCIPAL),
        ).rowcount
    return authority.db._execute_write(write)


async def _publish_one(authority, ref, live, row):
    from gateway.platforms.event import MessageEvent
    from gateway.platforms.helpers import _thread_metadata_for_source

    try:
        destination = await _route(authority, ref, live, row["payload"])
    except RuntimeStoreError as exc:
        # Disconnected adapters can rebind; an explicitly different owner or route cannot.
        if exc.reason in {"admission_conflict", "permission_denied"}:
            await asyncio.to_thread(_settle, authority, row, "rejected")
            return True
        return False

    text = row["payload"][KIND]["text"]
    if destination is not None:
        adapter, source, route = destination
        event = MessageEvent(text="", source=source)
        sent, _ = await adapter.send_final_ledgered(event, route, text, _thread_metadata_for_source(source, None),
            reply_to=None, publication_id=row["admission_id"])
        if not sent.success:
            # Keep later publications behind this one while its transport receipt is unresolved.
            if sent.error == "abandoned":
                await asyncio.to_thread(_settle, authority, row, "failed")
                return True
            return False

    if await asyncio.to_thread(_settle, authority, row, "completed"):
        live.event_stream.publish(ref.session_id, {
            "text": text, "already_streamed": False, "timestamp": time.time(),
        }, event_type="message.interim")
    return True


async def _publish_with_retry(authority, ref, live, row):
    from gateway.session_settlement_recovery import _SETTLE_RETRY_DELAYS_S

    for delay in (*_SETTLE_RETRY_DELAYS_S, None):
        try:
            return await _publish_one(authority, ref, live, row)
        except (OSError, sqlite3.Error):
            if delay is None:
                logger.exception("Goal publication %s remains queued", row["admission_id"])
                return False
            await asyncio.sleep(delay)


async def _publish_fifo(authority, ref, live):
    async with live.publication_lock:
        rows = await asyncio.to_thread(pending_publications, authority, ref.session_id)
        for row in rows:
            if not await _publish_with_retry(authority, ref, live, row):
                break


async def publish_ready(authority, ref):
    """One ordered writer for this type, including already accepted work behind an unknown turn."""
    from hermes_runtime.sessions import HOME_SESSION_ID
    live = authority.sessions.get(ref.session_id)
    if ref.session_id == HOME_SESSION_ID and live is not None:
        from gateway.session_runtime_workers import track_mutation
        await asyncio.shield(track_mutation(authority, _publish_fifo(authority, ref, live)))


def publish_at_boundary(agent):
    from hermes_runtime.adapters.goal_turn import current_segment
    segment = current_segment(agent)
    callback = getattr(agent, "_managed_goal_publication", None)
    if segment is not None and segment.quiet_source and callback is not None:
        callback()


async def restore_ledger_route(runner, obligation):
    """A retry still belongs to the original profile, source admission and platform destination."""
    from gateway.delivery_ledger import GOAL_PUBLICATION_PREFIX
    from gateway.session_authorities import all_authorities, owner_scope
    from gateway.session_authority import LiveSession
    from gateway.session_contract import SessionRef
    from hermes_state_runtime import get_session_admission

    identity = obligation["obligation_id"].removeprefix(GOAL_PUBLICATION_PREFIX)
    for authority in all_authorities(runner):
        if authority is None or authority.retiring:
            continue
        row = await asyncio.to_thread(get_session_admission, authority.db, admission_id=identity)
        if row is None or row["principal_id"] != PRINCIPAL:
            continue
        if row["status"] != "queued" or row["payload"][KIND]["text"] != obligation["content"]:
            return None
        ref = SessionRef(authority.profile_id, row["target_session_id"])
        with owner_scope(authority):
            live = authority.sessions.get(ref.session_id)
            if live is None:
                # Boot retries run before native sessions are mounted. The routing index,
                # never the stored obligation, supplies the server-observed destination.
                entry = runner.session_store.lookup_by_session_key(obligation["session_key"])
                if entry is None or entry.origin is None:
                    return None
                live = LiveSession(entry.origin, entry.session_key)
            try:
                destination = await _route(authority, ref, live, row["payload"])
            except RuntimeStoreError:
                return None
        if destination is not None:
            adapter, source, route = destination
            if (route == obligation["session_key"] and str(source.chat_id) == obligation["chat_id"]
                    and (source.thread_id or None) == obligation["thread_id"]
                    and (getattr(adapter, "_owner_profile", None) or "default") == obligation["profile"]):
                return authority, ref, adapter
        return None
    return None


def schedule_recovered_publications(authority, ref):
    from gateway.session_authorities import owner_scope
    with owner_scope(authority):
        if ref.session_id in authority.sessions:
            authority._schedule(ref)
