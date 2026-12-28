"""Stream registry — bookkeeping layer over StreamBuffer.

Owns the lifecycle of a single chat-stream: lock acquisition, buffer
entry creation, chat-sync `stream_started` / `stream_ended` events,
chat-history persistence on terminal states, and the matching audit
events. The HTTP `/chat/stream` POST handler drives a stream by
calling `open() → append() → close_*` and never touches the buffer or
the lock directly.

Lifecycle states:

    open()            → lock acquired, buffer entry created (PENDING),
                        chat_stream_started audit, stream_started event.
    append(handle, t) → buffer chunk appended, seq returned.
    close_ok(...)     → record_chat_pair(incomplete=False), stream_ended
                        event with status="ok", buffer CLOSED_OK,
                        lock released, chat_stream_completed audit.
    close_incomplete  → record_chat_pair(incomplete=True), stream_ended
                        event with status="incomplete", buffer
                        CLOSED_INCOMPLETE, lock released,
                        chat_stream_partial audit.
    close_failed(...) → no persist (no content), stream_ended event with
                        status="failed", buffer CLOSED_FAILED, lock
                        released, chat_stream_failed audit.

Order inside each close_* method is fixed by the PLAN:
    persist → emit event → close buffer → release lock → audit
A persist failure DOES NOT block the lock release: subsequent steps
run inside their own try-blocks so the registry never leaks a held
lock or buffer entry on transient storage errors.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .audit import AuditLogger
from .file_lifecycle import release_files_safely
from .ratelimit import PerTokenConcurrency, session_key
from .stream_buffer import BufferFullError, StreamBuffer, StreamBufferEntry

if TYPE_CHECKING:
    from ..handlers.conversations import ConversationService
    from ..storage.base import AbstractStorage
    from .file_store import FileStore


# Validation regex shared between registry (id construction) and the
# resume HTTP handler (id allow-list on the URL path). 128 chars covers
# the worst case of long token+session names without bloat. Token-name
# and session-id segments are themselves bounded upstream
# (`token_name` ≤ 64, `session_id` ≤ 128 in chat handler), but the
# regex is the canonical gatekeeper.
STREAM_ID_PATTERN: re.Pattern[str] = re.compile(
    r"^[a-zA-Z0-9_:.\-]{1,128}$"
)


# Audit event vocabulary. Strings live here rather than in audit.py so
# the chat-streaming module is self-contained; audit.py's docstring
# enumerates the canonical set but the strings are arbitrary.
_AUDIT_STARTED = "chat_stream_started"
_AUDIT_COMPLETED = "chat_stream_completed"
_AUDIT_PARTIAL = "chat_stream_partial"
_AUDIT_FAILED = "chat_stream_failed"


@dataclass
class StreamHandle:
    """Per-stream context returned by `StreamRegistry.open`.

    Carries everything close_* needs without having to re-look-up the
    buffer entry: stream_id (also serves as the lock holder tag),
    token_name, session_id, and the seq counter (driver-allocated, so
    we can't recompute from the buffer). `started_at` is the moment
    `open()` returned and the registry took ownership of the lock —
    used in audits.

    `_used` is a defensive guard against double-close: the close_*
    methods set it to True on entry, so a subsequent close call on the
    same handle becomes a no-op rather than double-releasing the lock.
    """

    stream_id: str
    token_name: str
    session_id: str
    started_at: float
    next_seq: int = 0
    # file_ids of attachments that were `mark_files_committed`-ed at
    # POST time. On `close_failed` (stream produced no content), the
    # registry uses this list to release those files — without it the
    # files would stay committed=1 forever, occupying quota for a turn
    # that has no CM record. On close_ok / close_incomplete the files
    # legitimately belong to a persisted user message and stay.
    attachment_file_ids: list[str] = field(default_factory=list)
    # Set to True by the HTTP handler IMMEDIATELY after the chat-sync
    # `message_added(user)` event with these attachments has been
    # successfully written + notified. Once that's happened, peer
    # devices' webchat_updates stream has already rendered the user
    # bubble; releasing the files in close_failed would 404 every
    # `<img src>` on the peer side. So the release path checks this
    # flag and skips file cleanup when set — the cost is the files
    # staying committed=1 until the user clears the session or the
    # 90-day cascade prune runs, which is a quota leak we accept in
    # exchange for not breaking already-rendered peer UI.
    user_message_emitted: bool = False
    previous_summary: tuple[int, str] | None = None
    # The atomic daily-quota reservation made when the stream opened. The
    # HTTP handler commits it on a content-delivering terminal (close_ok /
    # close_incomplete); close_failed refunds it. None until reserved — and
    # for the quota_exceeded close_failed, which fires before any reserve.
    reservation: Any = None
    _used: bool = field(default=False, repr=False)


class StreamRegistry:
    def __init__(
        self,
        *,
        buffer: StreamBuffer,
        concurrency: PerTokenConcurrency,
        audit: AuditLogger,
        conv_service: ConversationService,
        storage: AbstractStorage | None = None,
        file_store: FileStore | None = None,
    ) -> None:
        self._buffer = buffer
        self._concurrency = concurrency
        self._audit = audit
        self._conv_service = conv_service
        # Optional — only needed for close_failed attachment cleanup.
        # Tests can still construct StreamRegistry without these.
        self._storage = storage
        self._file_store = file_store
        # stream_id -> (token_name, driver task). Populated by the SSE
        # handler immediately after open() and cleared in its finally so
        # the entry never outlives the request task. Lets the user-initiated
        # cancel endpoint reach across requests to stop the LLM iteration —
        # without this the only termination signal is the client-side
        # AbortController, which the design comment in handlers/chat.py
        # makes clear does NOT stop the driver (it just tears down the
        # live SSE viewer while the LLM keeps generating).
        self._drivers: dict[str, tuple[str, asyncio.Task]] = {}

    # --- driver task registry (for user-initiated cancel) ---

    def register_driver(
        self, *, stream_id: str, token_name: str, task: asyncio.Task
    ) -> None:
        """Record the asyncio Task driving `stream_id` so cancel() can find it.

        Called by the SSE handler exactly once per stream, after open()
        succeeds and before the main iteration begins. Stored keyed by
        stream_id; the token_name is kept alongside so cancel() can enforce
        the cross-token-returns-404 invariant without leaking existence.
        """
        self._drivers[stream_id] = (token_name, task)

    def unregister_driver(self, stream_id: str) -> None:
        """Forget the driver task for `stream_id`. Idempotent.

        Called from the SSE handler's `finally` so the entry doesn't
        outlive the request task — important because a stale Task ref
        would let a cancel() landing after natural completion send a
        no-op cancel to a Task that may already be gc'd or reused.
        """
        self._drivers.pop(stream_id, None)

    def cancel_all_drivers(self) -> list[asyncio.Task]:
        """Cancel every registered driver task and return them.

        Used by plugin shutdown: in-flight `/chat/stream` handlers
        parked in `reader.read()` or LLM await must be cancelled
        BEFORE storage closes, otherwise their next storage call
        raises `RuntimeError("not initialized")` and the handler
        returns 500 instead of a clean abort. Caller awaits the
        returned tasks (with a bounded timeout) to drain.
        """
        tasks: list[asyncio.Task] = []
        for _token, task in self._drivers.values():
            if not task.done():
                task.cancel()
                tasks.append(task)
        return tasks

    def cancel(self, *, stream_id: str, token_name: str) -> bool:
        """Cancel the driver task for `stream_id` if it belongs to `token_name`.

        Returns True iff a matching driver was found AND cancel() was
        called on it. False covers BOTH "no such stream" AND "stream
        owned by a different token" — the caller maps both to 404 so
        an attacker can't enumerate stream existence across tokens.

        Cancellation is fire-and-forget: this method does not await the
        driver's teardown. The driver's existing `except asyncio.CancelledError`
        handler (see handlers/chat.py) persists any partial reply as
        incomplete, emits the terminal frame, and runs close_incomplete /
        close_failed; we do not need to coordinate from here.
        """
        entry = self._drivers.get(stream_id)
        if entry is None:
            return False
        owner, task = entry
        if owner != token_name:
            return False
        if task.done():
            # Driver already terminated naturally between the registry
            # lookup and the cancel call — treat as a no-op success so
            # the caller doesn't have to special-case the race. Either
            # way the close_* path has run (or is running) and the
            # client will see the terminal frame on its existing SSE.
            return True
        task.cancel()
        return True

    # --- buffer surface for the resume handler ---

    @property
    def buffer(self) -> StreamBuffer:
        """The underlying buffer.

        Exposed read-only so the resume handler can call
        `iter_subscribe(...)` directly — that path is a long-lived async
        generator and wrapping it in a registry forwarder would obscure
        the lifecycle without buying anything.
        """
        return self._buffer

    async def fetch(
        self, *, stream_id: str, token_name: str
    ) -> StreamBufferEntry | None:
        """Return the buffer entry IFF it exists AND belongs to `token_name`.

        Encapsulates the cross-token-returns-404 invariant so the resume
        handler doesn't have to compare token names itself: a snapshot
        whose `token_name` differs from the requesting token is
        indistinguishable, from the caller's perspective, from a missing
        stream — preventing existence-by-timing leaks across tokens.

        `after_seq=-1` returns the full chunk list; the resume handler
        does its own seq-window filtering when emitting the replay.
        """
        snapshot = await self._buffer.fetch_since(stream_id, after_seq=-1)
        if snapshot is None:
            return None
        if snapshot.token_name != token_name:
            return None
        return snapshot

    # --- id construction ---

    @staticmethod
    def _new_stream_id(token_name: str) -> str:
        """Build a stream id matching `STREAM_ID_PATTERN`.

        Format: `{token}:{ms}-{hex8}` — token-scoped, monotonic within a
        millisecond by the random suffix, and short enough to fit URL
        paths without further encoding.

        `session_id` is intentionally NOT embedded: callers may use
        arbitrary-charset session identifiers (Chinese, spaces, '+',
        URL-unsafe punctuation) which would fail STREAM_ID_PATTERN and
        regress on v1 `/chat`. The session_id is still tracked on the
        buffer entry and StreamHandle, so cross-token isolation and
        peer-attach lookups don't depend on it being part of the id.
        token_name is admin-validated upstream against a strict charset,
        so embedding it is safe.
        """
        return (
            f"{token_name}:"
            f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
        )

    # --- lifecycle ---

    async def open(
        self,
        *,
        token_name: str,
        session_id: str,
        attachments: list[dict] | None = None,
        attachment_file_ids: list[str] | None = None,
    ) -> StreamHandle | None:
        """Acquire the per-token lock and create a new buffer entry.

        Returns None if another stream is already in flight for this
        token (caller responds with 429). On success, returns a
        StreamHandle the caller drives via append/close_* and emits
        the `chat_stream_started` audit + `stream_started` chat-sync
        audit event before any chunks are pushed.

        The chat-sync `stream_started` event is intentionally emitted by
        the HTTP handler only after the SSE handshake and stream_id frame
        are written. Emitting it here would let peer devices attach to a
        stream that the origin client never successfully opened.

        `attachments` (optional, full {file_id, mime, ...} dicts) flows
        through to the handler so it can pass them to
        `emit_stream_started` once the SSE handshake is complete.

        `attachment_file_ids` (optional, bare list of file_ids) is stored
        on the handle so `close_failed` can release those files —
        without this list, a stream that fails before producing any
        content (no chunks → close_failed → no CM persist) would leave
        files committed=1 indefinitely with no UI record, eating the
        token's storage quota for a "ghost turn".
        """
        stream_id = self._new_stream_id(token_name)
        # Defensive: the constructor format always satisfies the
        # pattern, but a future change to _new_stream_id could regress.
        # Cheap to re-validate and the alternative (a malformed id
        # poisoning later URL routing) is bad.
        if not STREAM_ID_PATTERN.match(stream_id):
            logger.error(
                "[WebChatGateway] generated stream_id failed validation: %s",
                stream_id,
            )
            return None
        # Lock keyed by (token, session) so different sessions of the same
        # token stream concurrently; same-session stays single-flight.
        lock_key = session_key(token_name, session_id)
        acquired = await self._concurrency.acquire_with_id(
            lock_key, stream_id
        )
        if not acquired:
            return None
        # Buffer entry has to exist before stream_started fires, so a
        # peer device that immediately attaches via resume sees a real
        # PENDING buffer rather than a 404.
        try:
            await self._buffer.create(
                stream_id=stream_id,
                token_name=token_name,
                session_id=session_id,
            )
        except BufferFullError:
            # All entries active and the global cap is hit — log as a
            # distinct event so an operator can tell the postmortem
            # apart from a generic buffer.create failure (e.g. Redis
            # outage). The handler converts our None return into the
            # same 429 it would emit on lock contention.
            logger.warning(
                "[WebChatGateway] stream-registry buffer full; refusing "
                "new stream sid=%s",
                stream_id,
            )
            try:
                await asyncio.shield(
                    self._concurrency.release(lock_key, stream_id)
                )
            except Exception:
                logger.exception(
                    "[WebChatGateway] stream-registry release after "
                    "buffer-full failed sid=%s",
                    stream_id,
                )
            return None
        except Exception:
            logger.exception(
                "[WebChatGateway] stream-registry buffer.create failed sid=%s",
                stream_id,
            )
            # Shielded so a CancelledError raised mid-cleanup can't leave
            # the per-token lock held forever. The release itself is
            # idempotent — a no-op if the holder doesn't match.
            try:
                await asyncio.shield(
                    self._concurrency.release(lock_key, stream_id)
                )
            except Exception:
                logger.exception(
                    "[WebChatGateway] stream-registry release after "
                    "buffer.create failure failed sid=%s",
                    stream_id,
                )
            return None
        handle = StreamHandle(
            stream_id=stream_id,
            token_name=token_name,
            session_id=session_id,
            started_at=time.time(),
            attachment_file_ids=list(attachment_file_ids or []),
        )
        try:
            await self._audit.write(
                _AUDIT_STARTED,
                name=token_name,
                detail={
                    "stream_id": stream_id,
                    "session_id": session_id,
                },
            )
        except Exception:
            logger.exception(
                "[WebChatGateway] audit chat_stream_started failed sid=%s",
                stream_id,
            )
        return handle

    async def append(self, handle: StreamHandle, text: str) -> int:
        """Append a chunk of `text` to the stream's buffer.

        Returns the seq assigned to the chunk. The seq is monotonic
        per-handle starting at 0 and is owned by the registry (not the
        buffer), so a future implementation could back the buffer with
        a transport that doesn't return per-entry sequence numbers.
        """
        if handle._used:
            raise RuntimeError(
                "stream handle already closed; cannot append after close_*"
            )
        seq = handle.next_seq
        handle.next_seq = seq + 1
        await self._buffer.append_chunk(handle.stream_id, seq, text)
        return seq

    # --- terminal closes ---

    async def close_ok(
        self,
        handle: StreamHandle,
        *,
        user_text: str,
        full_text: str,
        remaining: int,
        daily_quota: int,
        user_attachments: list[dict] | None = None,
    ) -> None:
        """Successful completion: persist + emit ok + close OK + audit.

        `user_attachments` is forwarded to record_chat_pair so the CM
        write attaches ImageURLParts for the user turn — purely the
        persistence side. The stream's user message_added event has
        already been emitted by emit_stream_started with the same
        attachments list, so peers see them at stream start; this kwarg
        keeps CM history aligned with the wire event.
        """
        await self._close(
            handle,
            buffer_state="closed_ok",
            buffer_final={
                "remaining": remaining,
                "daily_quota": daily_quota,
                "incomplete": False,
            },
            event_status="ok",
            audit_event=_AUDIT_COMPLETED,
            audit_detail={
                "stream_id": handle.stream_id,
                "session_id": handle.session_id,
                "reply_len": len(full_text),
                "remaining": remaining,
                "incomplete": False,
            },
            persist=lambda: self._conv_service.record_chat_pair(
                token_name=handle.token_name,
                session_id=handle.session_id,
                user_text=user_text,
                assistant_text=full_text,
                incomplete=False,
                user_already_emitted=True,
                user_attachments=user_attachments or [],
            ),
        )

    async def close_incomplete(
        self,
        handle: StreamHandle,
        *,
        user_text: str,
        partial_text: str,
        remaining: int,
        daily_quota: int,
        reason: str,
        user_attachments: list[dict] | None = None,
    ) -> None:
        """Aborted-with-content: persist as incomplete + emit incomplete +
        close INCOMPLETE + audit.

        Mirrors `close_ok`'s `user_attachments` forwarding — partial
        replies still carry the original user attachments into CM so
        the next turn's context sees them too.
        """
        await self._close(
            handle,
            buffer_state="closed_incomplete",
            buffer_final={
                "remaining": remaining,
                "daily_quota": daily_quota,
                "incomplete": True,
            },
            event_status="incomplete",
            audit_event=_AUDIT_PARTIAL,
            audit_detail={
                "stream_id": handle.stream_id,
                "session_id": handle.session_id,
                "reply_len": len(partial_text),
                "remaining": remaining,
                "incomplete": True,
                "reason": reason,
            },
            persist=lambda: self._conv_service.record_chat_pair(
                token_name=handle.token_name,
                session_id=handle.session_id,
                user_text=user_text,
                assistant_text=partial_text,
                incomplete=True,
                user_already_emitted=True,
                user_attachments=user_attachments or [],
            ),
        )

    async def close_failed(
        self,
        handle: StreamHandle,
        *,
        error_code: str,
    ) -> None:
        """Aborted-no-content: emit failed + close FAILED + audit, no persist.

        The previous user message stays in CM history alone (or doesn't
        land at all — record_chat_pair was never called) and the user
        can resend. Any attachments that were `mark_files_committed`-ed
        at POST time get released here, otherwise they'd sit at
        committed=1 forever (no CM record, no UI record, only quota
        consumption) since this path doesn't persist the user message
        to CM.
        """
        # Refund the quota reservation (if any) — a no-content terminal
        # consumed nothing. Idempotent and a no-op once a content-delivering
        # close committed it, so defensive double-closes stay correct.
        if handle.reservation is not None:
            await handle.reservation.close()
        await self._release_attached_files(handle)
        await self._close(
            handle,
            buffer_state="closed_failed",
            buffer_final={"error": error_code},
            event_status="failed",
            audit_event=_AUDIT_FAILED,
            audit_detail={
                "stream_id": handle.stream_id,
                "session_id": handle.session_id,
                "error": error_code,
            },
            persist=None,
        )

    async def _release_attached_files(self, handle: StreamHandle) -> None:
        """Delete the DB rows + storage objects for files attached to a
        failed stream. Best-effort: each failure is logged and skipped
        so a flaky storage step doesn't leave the lock stranded.

        Skipped entirely when `handle.user_message_emitted` is True —
        peer devices have already rendered the user bubble (containing
        these file_ids) from the `message_added` event written by
        `emit_stream_started`, and deleting the files now would 404
        every `<img>` on those peers. The trade-off is documented on
        `StreamHandle.user_message_emitted`: files stay committed=1
        until session clear / cascade prune.

        Order is storage-first, DB-second (handled by
        `release_files_safely`): a mid-cleanup crash leaves the DB
        row pointing at a missing storage object, which the next
        orphan / cascade sweep naturally re-discovers and retries.
        Reversing the order would risk a permanent R2 orphan with no
        DB anchor (no sweep could find it again).
        """
        if handle.user_message_emitted:
            return
        file_ids = list(handle.attachment_file_ids)
        if not file_ids or self._storage is None:
            return
        rows = []
        for fid in file_ids:
            try:
                row = await self._storage.get_file(fid)
            except Exception:
                logger.exception(
                    "[WebChatGateway] _release_attached_files lookup failed fid=%s",
                    fid,
                )
                row = None
            if row is None:
                continue
            # Defence in depth: only release files owned by this stream's
            # token. The validation already ran upstream in the chat
            # handler, but a future refactor that weakens it would make
            # this method a vector for deleting any file_id by guessing
            # it. Cheap check, no observable cost.
            if row.token_name != handle.token_name:
                logger.warning(
                    "[WebChatGateway] _release_attached_files: skipping "
                    "cross-token file fid=%s handle_token=%s row_token=%s",
                    fid,
                    handle.token_name,
                    row.token_name,
                )
                continue
            rows.append(row)
        if not rows:
            return
        await release_files_safely(
            storage=self._storage,
            file_store=self._file_store,
            rows=rows,
            log_label="_release_attached_files",
        )

    # --- shared close path ---

    async def _close(
        self,
        handle: StreamHandle,
        *,
        buffer_state: str,
        buffer_final: dict[str, Any],
        event_status: str,
        audit_event: str,
        audit_detail: dict[str, Any],
        persist: Any,
    ) -> None:
        """Single implementation of the close pipeline.

        Step order is fixed: persist → emit event → close buffer →
        release lock → audit. Steps 1-3 (persist, emit, buffer.close)
        run inside a try-block; step 4 (release lock) sits in the
        matching `finally` and is `asyncio.shield`-wrapped because
        `asyncio.CancelledError` is NOT an `Exception` subclass — a
        cancellation in any earlier step would otherwise skip the
        release entirely and leak the per-token lock until process
        restart. Step 5 (audit) runs after the finally; if it gets
        cancelled too we lose the audit row, which is the right
        tradeoff vs. never releasing the lock.
        """
        if handle._used:
            return
        handle._used = True
        try:
            # 1. Persist (skipped on failed-no-content). Must not block
            #    lock release: a transient storage error here can't be
            #    allowed to pin the per-token slot.
            if persist is not None:
                try:
                    await persist()
                except Exception:
                    logger.exception(
                        "[WebChatGateway] stream-registry persist failed sid=%s",
                        handle.stream_id,
                    )
            # 2. Emit chat-sync stream_ended. This wakes peer devices'
            #    typing indicators. Same best-effort posture as
            #    stream_started.
            try:
                await self._conv_service.emit_stream_ended(
                    token_name=handle.token_name,
                    session_id=handle.session_id,
                    stream_id=handle.stream_id,
                    status=event_status,
                    previous_summary=handle.previous_summary,
                )
            except Exception:
                logger.exception(
                    "[WebChatGateway] emit_stream_ended failed sid=%s",
                    handle.stream_id,
                )
            # 3. Close the buffer entry. Setting state + final atomically
            #    here is what unblocks parked iter_subscribe iterators
            #    (see InMemoryBuffer.close); resume callers race-free
            #    observe a closed entry from this point on.
            try:
                await self._buffer.close(
                    handle.stream_id,
                    state=buffer_state,
                    final=buffer_final,
                )
            except Exception:
                logger.exception(
                    "[WebChatGateway] stream-registry buffer.close failed sid=%s",
                    handle.stream_id,
                )
        finally:
            # 4. Release the per-token concurrency lock. SHIELDED so a
            #    CancelledError propagating up from steps 1-3 cannot
            #    skip the release — `release` is itself fast (a single
            #    mutex round-trip) so the shielded await is safe.
            try:
                await asyncio.shield(
                    self._concurrency.release(
                        session_key(handle.token_name, handle.session_id),
                        handle.stream_id,
                    )
                )
            except Exception:
                logger.exception(
                    "[WebChatGateway] stream-registry release failed sid=%s",
                    handle.stream_id,
                )
            # Drop the driver-task ref unconditionally so a cancel landing
            # AFTER the natural close doesn't try to cancel a finished /
            # gc'd Task. unregister_driver is idempotent; safe even on
            # paths where register_driver was never called (e.g. open()
            # returned None and the handler never got this far).
            self.unregister_driver(handle.stream_id)
        # 5. Audit last. Outside the try/finally because if everything
        #    above was cancelled we'd rather drop this audit row than
        #    further extend the cancellation window.
        try:
            await self._audit.write(
                audit_event,
                name=handle.token_name,
                detail=audit_detail,
            )
        except Exception:
            logger.exception(
                "[WebChatGateway] audit %s failed sid=%s",
                audit_event,
                handle.stream_id,
            )


__all__ = [
    "STREAM_ID_PATTERN",
    "StreamHandle",
    "StreamRegistry",
]
