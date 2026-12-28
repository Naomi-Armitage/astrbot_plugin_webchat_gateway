"""aiosqlite storage backend."""

from __future__ import annotations

import asyncio
import os
from datetime import date, timedelta

import aiosqlite

from astrbot.api import logger

from .base import (
    _UNSET,
    AUDIT_DETAIL_MAX,
    AbstractStorage,
    AuditRow,
    DropMessageRow,
    FileRow,
    NewEvent,
    SessionMetaRow,
    TokenRow,
    UpdateRow,
    UsageRow,
    _Sentinel,
)
from .ddl import (
    ALTER_FILES_ADD_FILENAME_SQLITE,
    ALTER_META_ADD_COUNT_SQLITE,
    ALTER_META_ADD_PREVIEW_SQLITE,
    ALTER_TOKENS_ADD_EXPIRES_AT_SQLITE,
    ALTER_UPDATES_ADD_TS_INDEX_SQLITE,
    CURRENT_SCHEMA_VERSION,
    SCHEMA_SQLITE,
    V2_TO_V3_SQLITE,
    V4_TO_V5_SQLITE,
    V5_TO_V6_SQLITE,
    V7_TO_V8_SQLITE,
    V8_TO_V9_SQLITE,
)
from .drop_filters import drop_filters


class SqliteStorage(AbstractStorage):
    """File-based SQLite storage with WAL mode.

    Concurrency invariant: this backend uses a single `aiosqlite.Connection`
    plus an `asyncio.Lock` (`_write_lock`) that all mutating methods acquire.
    Combined with AstrBot's "one process per plugin instance" model, this
    serializes writes safely without needing transactional read-then-write
    primitives. Adding a second connection or a worker pool would invalidate
    several methods (`record_ip_failure` in particular relies on the lock to
    bridge the SELECT/INSERT race).
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        directory = os.path.dirname(self._db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        # Legacy location detection. v0.3.0 and earlier defaulted to
        # `data/webchat_gateway.db` (under AstrBot working dir). v0.3.1
        # moved defaults under `data/plugin_data/{plugin_name}/` via
        # StarTools.get_data_dir. We do NOT auto-migrate — moving a
        # SQLite DB between volumes silently is the kind of operation
        # that loses data if the operator has multiple AstrBot installs
        # pointing at the same working tree. Just warn loudly.
        legacy_db = os.path.join("data", "webchat_gateway.db")
        if (
            os.path.abspath(self._db_path) != os.path.abspath(legacy_db)
            and os.path.exists(legacy_db)
            and not os.path.exists(self._db_path)
        ):
            logger.warning(
                "[WebChatGateway] legacy SQLite DB detected at %s but the "
                "configured path is %s (which does not exist yet). The "
                "plugin will start with an EMPTY database. To preserve "
                "existing tokens/usage/audit, stop AstrBot, move the "
                "legacy file to the new location, then restart. "
                "Auto-migration is intentionally disabled to avoid data "
                "loss in multi-install setups.",
                legacy_db,
                self._db_path,
            )
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        for stmt in SCHEMA_SQLITE:
            await self._conn.execute(stmt)
        async with self._conn.execute(
            "SELECT value FROM _schema_meta WHERE key = 'schema_version'"
        ) as cursor:
            row = await cursor.fetchone()
        stored = row["value"] if row else None
        stored_pre = stored  # remember pre-ladder value to skip dead UPDATEs
        if stored is None:
            # Fresh install — CREATE TABLE IF NOT EXISTS in SCHEMA_SQLITE
            # already produced every v3 table.
            await self._conn.execute(
                "INSERT INTO _schema_meta(key, value) VALUES('schema_version', ?)",
                (CURRENT_SCHEMA_VERSION,),
            )
        else:
            if stored == "1":
                # v1 → v2: add tokens.expires_at. Tolerate "duplicate column"
                # so the migration is idempotent if a previous attempt crashed
                # between ALTER and the version write.
                try:
                    await self._conn.execute(ALTER_TOKENS_ADD_EXPIRES_AT_SQLITE)
                except aiosqlite.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
                stored = "2"
            if stored == "2":
                # v2 → v3: webchat_session_meta + webchat_updates. Both
                # statements are CREATE TABLE / CREATE INDEX IF NOT EXISTS,
                # so the SCHEMA_SQLITE pass already ran them; replaying here
                # is a no-op but keeps the migration ladder explicit.
                for stmt in V2_TO_V3_SQLITE:
                    await self._conn.execute(stmt)
                stored = "3"
            if stored == "3":
                # v3 → v4: add cached message_count + preview to session_meta
                # so list_conversations doesn't have to do an N+1 CM lookup,
                # and add the ts index on webchat_updates so the retention
                # prune can range-scan instead of full-table-scan.
                for alter in (
                    ALTER_META_ADD_COUNT_SQLITE,
                    ALTER_META_ADD_PREVIEW_SQLITE,
                ):
                    try:
                        await self._conn.execute(alter)
                    except aiosqlite.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                # CREATE INDEX IF NOT EXISTS is its own idempotency.
                await self._conn.execute(ALTER_UPDATES_ADD_TS_INDEX_SQLITE)
                stored = "4"
            if stored == "4":
                # v4 → v5: introduce webchat_files for image uploads.
                # SCHEMA_SQLITE already ran the same CREATE TABLE IF NOT
                # EXISTS / CREATE INDEX IF NOT EXISTS statements above on
                # a fresh install; replaying them here is a no-op for that
                # case but keeps the migration ladder explicit so an
                # operator can `tail -f` the version progression.
                for stmt in V4_TO_V5_SQLITE:
                    await self._conn.execute(stmt)
                stored = "5"
            if stored == "5":
                # v5 → v6: Drop (multi-device self-to-self transfer). Two
                # additive changes — webchat_files.filename (for Content-
                # Disposition on non-image downloads) + webchat_drop_messages
                # table. The CREATE TABLE / CREATE INDEX are idempotent via
                # IF NOT EXISTS; the ALTER is guarded by the duplicate-
                # column check (same pattern as v3 → v4).
                try:
                    await self._conn.execute(ALTER_FILES_ADD_FILENAME_SQLITE)
                except aiosqlite.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
                for stmt in V5_TO_V6_SQLITE:
                    await self._conn.execute(stmt)
                stored = "6"
            if stored == "6":
                # v6 → v7 widens MySQL MIME columns; SQLite's TEXT fields
                # already preserve media types of any length.
                stored = "7"
            if stored == "7":
                await self._conn.execute(V7_TO_V8_SQLITE)
                stored = "8"
            if stored == "8":
                try:
                    await self._conn.execute(V8_TO_V9_SQLITE)
                except aiosqlite.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
                stored = "9"
            # Persist the marker only when the ladder actually
            # advanced (`stored != stored_pre`). A boot whose stored
            # value already matches CURRENT skips the dead UPDATE.
            # `stored > CURRENT` (older binary on newer DB, mid-
            # rollout or rollback) leaves the marker alone — we MUST
            # NOT downgrade, subsequent forward rolls would re-run
            # an already-completed ladder against partial state.
            if stored == CURRENT_SCHEMA_VERSION and stored != stored_pre:
                await self._conn.execute(
                    "UPDATE _schema_meta SET value = ? WHERE key = 'schema_version'",
                    (CURRENT_SCHEMA_VERSION,),
                )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SqliteStorage not initialized")
        return self._conn

    @staticmethod
    def _row_to_token(row: aiosqlite.Row) -> TokenRow:
        return TokenRow(
            name=row["name"],
            token_hash=row["token_hash"],
            daily_quota=int(row["daily_quota"]),
            note=row["note"] or "",
            created_at=int(row["created_at"]),
            revoked_at=(int(row["revoked_at"]) if row["revoked_at"] is not None else None),
            expires_at=(int(row["expires_at"]) if row["expires_at"] is not None else None),
        )

    # ----- tokens -----
    async def create_token(
        self,
        *,
        name: str,
        token_hash: str,
        daily_quota: int,
        note: str,
        now: int,
        expires_at: int | None = None,
    ) -> None:
        async with self._write_lock:
            await self._db.execute(
                "INSERT INTO tokens(name, token_hash, daily_quota, note, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, token_hash, daily_quota, note, now, expires_at),
            )
            await self._db.commit()

    async def get_token_by_hash(self, token_hash: str) -> TokenRow | None:
        async with self._db.execute(
            "SELECT * FROM tokens WHERE token_hash = ?", (token_hash,)
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_token(row) if row else None

    async def get_token_by_name(self, name: str) -> TokenRow | None:
        async with self._db.execute(
            "SELECT * FROM tokens WHERE name = ?", (name,)
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_token(row) if row else None

    async def revoke_token(self, name: str, *, now: int) -> bool:
        async with self._write_lock:
            cursor = await self._db.execute(
                "UPDATE tokens SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL",
                (now, name),
            )
            await self._db.commit()
            return cursor.rowcount > 0

    async def list_tokens(self, *, include_revoked: bool = False) -> list[TokenRow]:
        if include_revoked:
            sql = "SELECT * FROM tokens ORDER BY created_at DESC"
            args: tuple = ()
        else:
            sql = "SELECT * FROM tokens WHERE revoked_at IS NULL ORDER BY created_at DESC"
            args = ()
        async with self._db.execute(sql, args) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_token(r) for r in rows]

    async def update_token(
        self,
        name: str,
        *,
        daily_quota: int | None = None,
        note: str | None = None,
        expires_at: int | None | _Sentinel = _UNSET,
    ) -> bool:
        sets: list[str] = []
        args: list = []
        if daily_quota is not None:
            sets.append("daily_quota = ?")
            args.append(daily_quota)
        if note is not None:
            sets.append("note = ?")
            args.append(note)
        if expires_at is not _UNSET:
            sets.append("expires_at = ?")
            args.append(expires_at)
        if not sets:
            # No-op call. Treat as "matched if the token exists" so callers
            # can rely on the boolean return value uniformly.
            async with self._db.execute(
                "SELECT 1 FROM tokens WHERE name = ?", (name,)
            ) as cursor:
                return await cursor.fetchone() is not None
        sql = f"UPDATE tokens SET {', '.join(sets)} WHERE name = ?"
        args.append(name)
        async with self._write_lock:
            cursor = await self._db.execute(sql, args)
            await self._db.commit()
            return cursor.rowcount > 0

    async def set_token_revoked(
        self, name: str, *, revoked: bool, now: int
    ) -> bool:
        async with self._write_lock:
            if revoked:
                cursor = await self._db.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE name = ?",
                    (now, name),
                )
            else:
                cursor = await self._db.execute(
                    "UPDATE tokens SET revoked_at = NULL WHERE name = ?",
                    (name,),
                )
            await self._db.commit()
            return cursor.rowcount > 0

    async def regenerate_token(self, name: str, new_token_hash: str) -> bool:
        async with self._write_lock:
            cursor = await self._db.execute(
                "UPDATE tokens SET token_hash = ? WHERE name = ?",
                (new_token_hash, name),
            )
            await self._db.commit()
            return cursor.rowcount > 0

    async def rename_token(self, old_name: str, new_name: str) -> bool:
        if old_name == new_name:
            async with self._db.execute(
                "SELECT 1 FROM tokens WHERE name = ?", (old_name,)
            ) as cursor:
                return await cursor.fetchone() is not None
        async with self._write_lock:
            # Check both the source row and the destination collision atomically
            # under the write lock. BEGIN/COMMIT brackets the cascade so a
            # crash mid-rename can't leave daily_usage / audit_log pointing
            # at the old name while tokens already moved.
            async with self._db.execute(
                "SELECT 1 FROM tokens WHERE name = ?", (old_name,)
            ) as cursor:
                src = await cursor.fetchone()
            if not src:
                return False
            async with self._db.execute(
                "SELECT 1 FROM tokens WHERE name = ?", (new_name,)
            ) as cursor:
                if await cursor.fetchone():
                    return False
            await self._db.execute("BEGIN")
            try:
                await self._db.execute(
                    "UPDATE tokens SET name = ? WHERE name = ?",
                    (new_name, old_name),
                )
                await self._db.execute(
                    "UPDATE daily_usage SET name = ? WHERE name = ?",
                    (new_name, old_name),
                )
                await self._db.execute(
                    "UPDATE audit_log SET name = ? WHERE name = ?",
                    (new_name, old_name),
                )
                # Chat-sync tables are keyed by token_name; cascade so the
                # sidebar list and the long-poll event stream survive the
                # rename. NB: AstrBot's conversation_manager keys its
                # `unified_msg_origin` on `webchat_gateway:{token_name}:...`
                # — that namespace is NOT migrated (no CM API to do so),
                # so LLM context for prior sessions is detached. Service
                # layer audits this separately.
                await self._db.execute(
                    "UPDATE webchat_session_meta SET token_name = ? "
                    "WHERE token_name = ?",
                    (new_name, old_name),
                )
                await self._db.execute(
                    "UPDATE webchat_updates SET token_name = ? "
                    "WHERE token_name = ?",
                    (new_name, old_name),
                )
                # webchat_files is keyed by token_name too; on-disk files
                # also live under `{root}/{token_name}/...` but the prune
                # path uses `storage_key` (which carries the token name
                # baked-in at upload time), so the on-disk layout
                # diverges from the DB column. The serve path goes
                # through the DB column → no observable inconsistency.
                # Out-of-scope to move the disk files here.
                await self._db.execute(
                    "UPDATE webchat_files SET token_name = ? "
                    "WHERE token_name = ?",
                    (new_name, old_name),
                )
                await self._db.commit()
            except BaseException:
                try:
                    await self._db.rollback()
                except Exception:
                    pass
                raise
            return True

    # ----- daily usage -----
    async def increment_daily_usage(self, name: str, *, day: date) -> int:
        # Two statements (UPSERT then SELECT) instead of `RETURNING`, so this
        # works against SQLite < 3.35 (RETURNING was added 2021-03). Atomicity
        # is preserved by `_write_lock` plus the surrounding single transaction.
        day_key = day.isoformat()
        async with self._write_lock:
            await self._db.execute(
                "INSERT INTO daily_usage(name, day, count) VALUES(?, ?, 1) "
                "ON CONFLICT(name, day) DO UPDATE SET count = count + 1",
                (name, day_key),
            )
            async with self._db.execute(
                "SELECT count FROM daily_usage WHERE name = ? AND day = ?",
                (name, day_key),
            ) as cursor:
                row = await cursor.fetchone()
            await self._db.commit()
        return int(row["count"]) if row else 0

    async def get_today_usage(self, name: str, *, day: date) -> int:
        async with self._db.execute(
            "SELECT count FROM daily_usage WHERE name = ? AND day = ?",
            (name, day.isoformat()),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["count"]) if row else 0

    async def try_reserve_daily_usage(
        self, name: str, *, day: date, quota: int
    ) -> int | None:
        """Atomically reserve one unit of daily quota.

        Returns the new count if the reservation fit under `quota`, or None
        if the token is already at/over quota (no increment performed). The
        read-check-increment runs as one critical section under `_write_lock`
        (single-process model — same invariant `record_ip_failure` relies on),
        so concurrent sessions of the same token can never exceed `quota`.
        This replaces the cross-request serialization the per-token
        concurrency lock used to provide for the old check-then-increment.
        """
        day_key = day.isoformat()
        async with self._write_lock:
            async with self._db.execute(
                "SELECT count FROM daily_usage WHERE name = ? AND day = ?",
                (name, day_key),
            ) as cursor:
                row = await cursor.fetchone()
            current = int(row["count"]) if row else 0
            if current >= quota:
                return None
            await self._db.execute(
                "INSERT INTO daily_usage(name, day, count) VALUES(?, ?, 1) "
                "ON CONFLICT(name, day) DO UPDATE SET count = count + 1",
                (name, day_key),
            )
            await self._db.commit()
        return current + 1

    async def refund_daily_usage(self, name: str, *, day: date) -> None:
        """Return one previously-reserved unit of daily quota (floored at 0).

        Paired with `try_reserve_daily_usage` for turns that reserve but
        don't consume — cancelled generations and failures that delivered no
        content. A refund for a row that doesn't exist or is already at 0 is
        a no-op.
        """
        async with self._write_lock:
            await self._db.execute(
                "UPDATE daily_usage SET count = count - 1 "
                "WHERE name = ? AND day = ? AND count > 0",
                (name, day.isoformat()),
            )
            await self._db.commit()

    async def get_today_usage_bulk(
        self, names: list[str], *, day: date
    ) -> dict[str, int]:
        if not names:
            return {}
        placeholders = ",".join("?" for _ in names)
        sql = (
            f"SELECT name, count FROM daily_usage "
            f"WHERE day = ? AND name IN ({placeholders})"
        )
        async with self._db.execute(sql, (day.isoformat(), *names)) as cursor:
            rows = await cursor.fetchall()
        out = {n: 0 for n in names}
        for row in rows:
            out[row["name"]] = int(row["count"])
        return out

    async def get_usage_stats(self, name: str, *, days: int) -> list[UsageRow]:
        days = max(1, min(days, 365))
        today = date.today()
        first = today - timedelta(days=days - 1)
        async with self._db.execute(
            "SELECT day, count FROM daily_usage "
            "WHERE name = ? AND day >= ? AND day <= ? "
            "ORDER BY day ASC",
            (name, first.isoformat(), today.isoformat()),
        ) as cursor:
            rows = await cursor.fetchall()
        existing = {r["day"]: int(r["count"]) for r in rows}
        out: list[UsageRow] = []
        for offset in range(days):
            d = first + timedelta(days=offset)
            out.append(UsageRow(name=name, day=d, count=existing.get(d.isoformat(), 0)))
        return out

    # ----- ip failures -----
    async def record_ip_failure(
        self, ip: str, *, now: int, max_fails: int, block_seconds: int
    ) -> int:
        if max_fails <= 0:
            return 0
        # Single-statement UPSERT. The previous SELECT-then-(INSERT|UPDATE)
        # pattern was atomic only against the in-process `_write_lock`,
        # which an operator running multiple AstrBot workers against the
        # same sqlite file does NOT share. Two workers could each observe
        # "ip not seen" and race to INSERT, producing IntegrityError on
        # the second one. ON CONFLICT(ip) DO UPDATE collapses both paths
        # into one atomic statement that SQLite executes as a single
        # write, so the multi-process case stops needing the in-process
        # lock to be the only line of defence.
        #
        # The "blocked_until rolls forward each time we cross max_fails"
        # behaviour is preserved via the CASE expression: bump
        # blocked_until ONLY when the post-increment count meets the
        # threshold. `fail_count + 1` runs against the row's prior value
        # (so a fresh row lands at 1, an existing-and-failed row at
        # prior+1), matching the previous semantics exactly.
        async with self._write_lock:
            async with self._db.execute(
                "INSERT INTO ip_failures(ip, fail_count, first_fail_ts, last_fail_ts, blocked_until) "
                "VALUES (?, 1, ?, ?, 0) "
                "ON CONFLICT(ip) DO UPDATE SET "
                "  fail_count = fail_count + 1, "
                "  last_fail_ts = excluded.last_fail_ts, "
                "  blocked_until = CASE "
                "    WHEN fail_count + 1 >= ? THEN excluded.last_fail_ts + ? "
                "    ELSE blocked_until "
                "  END "
                "RETURNING fail_count",
                (ip, now, now, max_fails, block_seconds),
            ) as cursor:
                row = await cursor.fetchone()
            await self._db.commit()
            return int(row["fail_count"]) if row else 0

    async def is_ip_blocked(self, ip: str, *, now: int) -> tuple[bool, int]:
        async with self._db.execute(
            "SELECT blocked_until FROM ip_failures WHERE ip = ?", (ip,)
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return False, 0
        blocked_until = int(row["blocked_until"])
        if blocked_until > now:
            return True, blocked_until - now
        return False, 0

    async def reset_ip_failures(self, ip: str) -> None:
        async with self._write_lock:
            await self._db.execute("DELETE FROM ip_failures WHERE ip = ?", (ip,))
            await self._db.commit()

    async def decrement_ip_failure(self, ip: str) -> int:
        async with self._write_lock:
            async with self._db.execute(
                "SELECT fail_count FROM ip_failures WHERE ip = ?",
                (ip,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return 0
            new_count = max(0, int(row["fail_count"]) - 1)
            if new_count == 0:
                # Counter hit zero — drop the row entirely. The same DELETE
                # also clears any lingering `blocked_until` for the IP,
                # which matches the "fully paid back" intent. (The row
                # might still get re-created on the next failure.)
                await self._db.execute(
                    "DELETE FROM ip_failures WHERE ip = ?", (ip,)
                )
            else:
                await self._db.execute(
                    "UPDATE ip_failures SET fail_count = ? WHERE ip = ?",
                    (new_count, ip),
                )
            await self._db.commit()
        return new_count

    async def prune_ip_failures(self, *, before_ts: int) -> int:
        async with self._write_lock:
            cur = await self._db.execute(
                "DELETE FROM ip_failures WHERE last_fail_ts < ?",
                (before_ts,),
            )
            count = cur.rowcount or 0
            await self._db.commit()
        return count

    # ----- audit -----
    async def write_audit(
        self,
        *,
        ts: int,
        name: str | None,
        ip: str | None,
        event: str,
        detail: str,
    ) -> None:
        # AuditLogger already truncates detail at AUDIT_DETAIL_MAX; the
        # cap here is belt-and-braces so a caller bypassing AuditLogger
        # (test, ad-hoc tool, future refactor) can't pin a 1 MB row.
        # SQLite TEXT is unbounded, so without this we'd silently
        # store whatever the caller sends.
        detail_capped = (detail or "")[:AUDIT_DETAIL_MAX]
        async with self._write_lock:
            await self._db.execute(
                "INSERT INTO audit_log(ts, name, ip, event, detail) VALUES (?, ?, ?, ?, ?)",
                (ts, name, ip, event, detail_capped),
            )
            await self._db.commit()

    async def get_recent_audit(self, *, limit: int) -> list[AuditRow]:
        limit = max(1, min(limit, 500))
        async with self._db.execute(
            "SELECT id, ts, name, ip, event, detail FROM audit_log "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            AuditRow(
                id=int(r["id"]),
                ts=int(r["ts"]),
                name=r["name"],
                ip=r["ip"],
                event=r["event"],
                detail=r["detail"] or "",
            )
            for r in rows
        ]

    async def list_audit(
        self,
        *,
        limit: int,
        offset: int = 0,
        event: str | None = None,
        name: str | None = None,
        ip: str | None = None,
        ts_from: int | None = None,
        ts_to: int | None = None,
    ) -> tuple[list[AuditRow], int]:
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        where: list[str] = []
        params: list = []
        if event:
            where.append("event LIKE ?")
            params.append(f"%{event}%")
        if name:
            where.append("name LIKE ?")
            params.append(f"%{name}%")
        if ip:
            where.append("ip LIKE ?")
            params.append(f"%{ip}%")
        if ts_from is not None:
            where.append("ts >= ?")
            params.append(int(ts_from))
        if ts_to is not None:
            where.append("ts <= ?")
            params.append(int(ts_to))
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        async with self._db.execute(
            f"SELECT COUNT(*) AS c FROM audit_log{where_sql}",
            tuple(params),
        ) as cursor:
            total_row = await cursor.fetchone()
        total = int(total_row["c"]) if total_row else 0

        async with self._db.execute(
            f"SELECT id, ts, name, ip, event, detail FROM audit_log{where_sql} "
            "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset),
        ) as cursor:
            rows = await cursor.fetchall()
        return (
            [
                AuditRow(
                    id=int(r["id"]),
                    ts=int(r["ts"]),
                    name=r["name"],
                    ip=r["ip"],
                    event=r["event"],
                    detail=r["detail"] or "",
                )
                for r in rows
            ],
            total,
        )

    async def prune_audit(self, *, before_ts: int) -> int:
        async with self._write_lock:
            cur = await self._db.execute(
                "DELETE FROM audit_log WHERE ts < ?",
                (int(before_ts),),
            )
            count = cur.rowcount or 0
            await self._db.commit()
        return count

    # ----- chat sync (v3) -----
    @staticmethod
    def _row_to_session_meta(row: aiosqlite.Row) -> SessionMetaRow:
        # message_count / preview were added in v4. Older rows may not have
        # them populated yet on a freshly migrated DB; fall back to defaults.
        try:
            mc = int(row["message_count"])
        except (KeyError, IndexError, TypeError):
            mc = 0
        try:
            preview = row["preview"] or ""
        except (KeyError, IndexError):
            preview = ""
        return SessionMetaRow(
            token_name=row["token_name"],
            session_id=row["session_id"],
            title=row["title"] or "",
            title_manual=bool(row["title_manual"]),
            pinned_at=(
                int(row["pinned_at"]) if row["pinned_at"] is not None else None
            ),
            deleted_at=(
                int(row["deleted_at"]) if row["deleted_at"] is not None else None
            ),
            updated_at=int(row["updated_at"]),
            message_count=mc,
            preview=preview,
        )

    async def upsert_session_meta(
        self,
        *,
        token_name: str,
        session_id: str,
        title: str | None = None,
        title_manual: bool | None = None,
        pinned_at: int | None | _Sentinel = _UNSET,
        deleted_at: int | None | _Sentinel = _UNSET,
        message_count: int | None = None,
        preview: str | None = None,
        now: int,
    ) -> SessionMetaRow:
        async with self._write_lock:
            async with self._db.execute(
                "SELECT * FROM webchat_session_meta "
                "WHERE token_name = ? AND session_id = ?",
                (token_name, session_id),
            ) as cursor:
                existing = await cursor.fetchone()
            if existing is None:
                # First-write defaults: anything the caller didn't pin lands
                # at the column default. This branch sees `_UNSET` for the
                # nullable fields too — treat it the same as None (NULL).
                new_title = title if title is not None else ""
                new_manual = bool(title_manual) if title_manual is not None else False
                new_pinned = (
                    pinned_at
                    if pinned_at is not _UNSET
                    else None
                )
                new_deleted = (
                    deleted_at
                    if deleted_at is not _UNSET
                    else None
                )
                new_count = message_count if message_count is not None else 0
                new_preview = preview if preview is not None else ""
                await self._db.execute(
                    "INSERT INTO webchat_session_meta("
                    "token_name, session_id, title, title_manual, "
                    "pinned_at, deleted_at, updated_at, "
                    "message_count, preview) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        token_name,
                        session_id,
                        new_title,
                        1 if new_manual else 0,
                        new_pinned,
                        new_deleted,
                        now,
                        new_count,
                        new_preview,
                    ),
                )
            else:
                sets: list[str] = []
                args: list = []
                if title is not None:
                    sets.append("title = ?")
                    args.append(title)
                if title_manual is not None:
                    sets.append("title_manual = ?")
                    args.append(1 if title_manual else 0)
                if pinned_at is not _UNSET:
                    sets.append("pinned_at = ?")
                    args.append(pinned_at)
                if deleted_at is not _UNSET:
                    sets.append("deleted_at = ?")
                    args.append(deleted_at)
                if message_count is not None:
                    sets.append("message_count = ?")
                    args.append(message_count)
                if preview is not None:
                    sets.append("preview = ?")
                    args.append(preview)
                # updated_at is always rewritten so list/sort by updated_at
                # reflects the write — not the last user-meaningful change.
                sets.append("updated_at = ?")
                args.append(now)
                args.extend([token_name, session_id])
                await self._db.execute(
                    f"UPDATE webchat_session_meta SET {', '.join(sets)} "
                    "WHERE token_name = ? AND session_id = ?",
                    args,
                )
            async with self._db.execute(
                "SELECT * FROM webchat_session_meta "
                "WHERE token_name = ? AND session_id = ?",
                (token_name, session_id),
            ) as cursor:
                row = await cursor.fetchone()
            await self._db.commit()
        if row is None:
            raise RuntimeError("upsert_session_meta: row vanished after write")
        return self._row_to_session_meta(row)

    async def get_session_meta(
        self, *, token_name: str, session_id: str
    ) -> SessionMetaRow | None:
        async with self._db.execute(
            "SELECT * FROM webchat_session_meta "
            "WHERE token_name = ? AND session_id = ?",
            (token_name, session_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_session_meta(row) if row else None

    async def list_session_meta(
        self, *, token_name: str, include_deleted: bool = False
    ) -> list[SessionMetaRow]:
        if include_deleted:
            sql = (
                "SELECT * FROM webchat_session_meta WHERE token_name = ? "
                "ORDER BY updated_at DESC"
            )
        else:
            sql = (
                "SELECT * FROM webchat_session_meta "
                "WHERE token_name = ? AND deleted_at IS NULL "
                "ORDER BY updated_at DESC"
            )
        async with self._db.execute(sql, (token_name,)) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_session_meta(r) for r in rows]

    async def append_updates(
        self,
        *,
        token_name: str,
        events: list[NewEvent],
        now: int,
    ) -> list[int]:
        if not events:
            return []
        async with self._write_lock:
            # _write_lock serializes writes for the whole connection, so the
            # SELECT MAX(pts) and the INSERT batch run as a contiguous block;
            # no concurrent appender can slip a row in between. The PK guard
            # below stays as belt-and-braces against a future change to the
            # locking model (parallel connections, async pool, etc.).
            assigned: list[int] = []
            for attempt in range(2):
                assigned = []
                async with self._db.execute(
                    "SELECT COALESCE(MAX(pts), 0) AS m "
                    "FROM webchat_updates WHERE token_name = ?",
                    (token_name,),
                ) as cursor:
                    row = await cursor.fetchone()
                base = int(row["m"]) if row else 0
                try:
                    await self._db.execute("BEGIN")
                    for i, ev in enumerate(events):
                        pts = base + i + 1
                        await self._db.execute(
                            "INSERT INTO webchat_updates("
                            "token_name, pts, ts, event_type, "
                            "session_id, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                token_name,
                                pts,
                                now,
                                ev.event_type,
                                ev.session_id,
                                ev.payload,
                            ),
                        )
                        assigned.append(pts)
                    await self._db.commit()
                    return assigned
                except aiosqlite.IntegrityError:
                    try:
                        await self._db.rollback()
                    except Exception:
                        pass
                    if attempt == 0:
                        # PK collision means another writer raced us under
                        # the same lock — only possible if the lock is ever
                        # bypassed. Recompute MAX(pts) once and retry.
                        continue
                    raise
            return assigned

    async def get_updates(
        self,
        *,
        token_name: str,
        since_pts: int,
        limit: int,
    ) -> list[UpdateRow]:
        limit = max(1, min(limit, 500))
        async with self._db.execute(
            "SELECT token_name, pts, ts, event_type, session_id, payload "
            "FROM webchat_updates "
            "WHERE token_name = ? AND pts > ? "
            "  AND event_type != '_pruned_marker' "
            "ORDER BY pts ASC LIMIT ?",
            (token_name, since_pts, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            UpdateRow(
                token_name=r["token_name"],
                pts=int(r["pts"]),
                ts=int(r["ts"]),
                event_type=r["event_type"],
                session_id=r["session_id"],
                payload=r["payload"] or "{}",
            )
            for r in rows
        ]

    async def get_max_pts(self, *, token_name: str) -> int:
        async with self._db.execute(
            "SELECT COALESCE(MAX(pts), 0) AS m FROM webchat_updates "
            "WHERE token_name = ?",
            (token_name,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["m"]) if row else 0

    async def prune_chat_sync(
        self,
        *,
        events_before_ts: int,
        deleted_meta_before_ts: int,
        exclude_sessions: list[tuple[str, str]] | None = None,
    ) -> tuple[int, int]:
        async with self._write_lock:
            # 1. Event prune + retention marker dance — see
            #    AbstractStorage.prune_chat_sync for the full rationale.
            #    Always retain the latest row per token, even if past
            #    the cutoff, to keep MAX(pts) monotonic. Composite
            #    (token_name, pts) keys avoid the cross-token over-
            #    protection bug.
            cur = await self._db.execute(
                "DELETE FROM webchat_updates "
                "WHERE ts < ? "
                "  AND (token_name, pts) NOT IN ("
                "    SELECT token_name, MAX(pts) FROM webchat_updates "
                "    GROUP BY token_name"
                "  )",
                (events_before_ts,),
            )
            events_pruned = cur.rowcount or 0
            # If the retained row is itself past the cutoff, replace
            # its content with a `_pruned_marker` so MAX(pts) stays
            # anchored without leaking payload. Idempotent via the
            # `event_type != '_pruned_marker'` guard.
            await self._db.execute(
                "UPDATE webchat_updates "
                "SET payload = '{}', event_type = '_pruned_marker' "
                "WHERE ts < ? "
                "  AND event_type != '_pruned_marker' "
                "  AND (token_name, pts) IN ("
                "    SELECT token_name, MAX(pts) FROM webchat_updates "
                "    GROUP BY token_name"
                "  )",
                (events_before_ts,),
            )
            # 2. Physically prune session_meta rows past retention,
            #    BUT only when no webchat_files row still references
            #    the (token, session). Caller drives file deletion
            #    OUTSIDE this method (storage-first, DB-second). If a
            #    previous iteration's file_store.delete failed for any
            #    cascade file, its DB row remains; the NOT EXISTS
            #    guard then keeps session_meta around for the next
            #    iteration to retry. Without this guard we'd lose the
            #    cascade JOIN basis for re-discovering the file and
            #    permanently orphan its storage object.
            #
            #    Additionally, exclude_sessions lets the caller skip
            #    specific (token, session) pairs whose AstrBot CM
            #    clear failed in this iteration. Without the skip,
            #    deleting session_meta would strand the stale
            #    `ImageURLPart` references in CM (operators can't
            #    retry the cleanup once meta is gone). The exclusion
            #    is expressed as a portable chain of
            #    `AND NOT (token_name = ? AND session_id = ?)`
            #    instead of composite-key IN syntax that requires
            #    SQLite 3.39+; the N stays small (usually 0,
            #    occasionally 1-3 when CM had a transient hiccup) so
            #    the linear growth is irrelevant.
            sql_parts = [
                "DELETE FROM webchat_session_meta",
                "WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                "  AND NOT EXISTS (",
                "    SELECT 1 FROM webchat_files f",
                "    WHERE f.token_name = webchat_session_meta.token_name",
                "      AND f.session_id = webchat_session_meta.session_id",
                "  )",
            ]
            args: list = [deleted_meta_before_ts]
            for token_name, session_id in exclude_sessions or ():
                sql_parts.append(
                    "  AND NOT (token_name = ? AND session_id = ?)"
                )
                args.extend([token_name, session_id])
            cur = await self._db.execute("\n".join(sql_parts), args)
            meta_pruned = cur.rowcount or 0
            await self._db.commit()
        return events_pruned, meta_pruned

    async def list_files_to_prune(
        self,
        *,
        deleted_meta_before_ts: int,
        uncommitted_files_before_ts: int,
        limit: int = 500,
    ) -> list[FileRow]:
        limit = max(1, min(limit, 1000))
        # Orphan source: uploaded-but-never-committed (tab close).
        async with self._db.execute(
            "SELECT file_id, token_name, session_id, mime, size_bytes, "
            "       storage_key, committed, uploaded_at, committed_at, filename "
            "FROM webchat_files "
            "WHERE uploaded_at < ? AND ("
            "      (session_id <> 'drop' AND committed = 0)"
            "   OR (session_id = 'drop' AND NOT EXISTS ("
            "       SELECT 1 FROM webchat_drop_messages d"
            "       WHERE d.token_name = webchat_files.token_name"
            "         AND d.file_id = webchat_files.file_id"
            "   ))"
            ") ORDER BY uploaded_at ASC LIMIT ?",
            (uncommitted_files_before_ts, limit),
        ) as cursor:
            orphan_rows = await cursor.fetchall()
        orphans = [self._row_to_file(r) for r in orphan_rows]
        # Cascade source: belong to a soft-deleted session about to be
        # physically pruned. The JOIN snapshots against the still-
        # present session_meta rows; once `prune_chat_sync` deletes
        # them, this query returns nothing — by that time the cascade
        # files should already have been removed by the caller.
        async with self._db.execute(
            "SELECT f.file_id, f.token_name, f.session_id, f.mime, "
            "       f.size_bytes, f.storage_key, f.committed, "
            "       f.uploaded_at, f.committed_at, f.filename "
            "FROM webchat_files AS f "
            "INNER JOIN webchat_session_meta AS m "
            "  ON m.token_name = f.token_name "
            " AND m.session_id = f.session_id "
            "WHERE m.deleted_at IS NOT NULL AND m.deleted_at < ? "
            "LIMIT ?",
            (deleted_meta_before_ts, limit),
        ) as cursor:
            cascade_rows = await cursor.fetchall()
        cascade = [self._row_to_file(r) for r in cascade_rows]
        # Dedup by file_id, orphans first so the natural draining order
        # is "uncommitted abandonment → cascade".
        seen: set[str] = set()
        out: list[FileRow] = []
        for row in orphans + cascade:
            if row.file_id in seen:
                continue
            seen.add(row.file_id)
            out.append(row)
        return out

    async def list_sessions_to_purge(
        self,
        *,
        deleted_before_ts: int,
        limit: int = 500,
    ) -> list[tuple[str, str]]:
        limit = max(1, min(limit, 1000))
        async with self._db.execute(
            "SELECT token_name, session_id FROM webchat_session_meta "
            "WHERE deleted_at IS NOT NULL AND deleted_at < ? "
            "ORDER BY deleted_at ASC LIMIT ?",
            (deleted_before_ts, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [(r["token_name"], r["session_id"]) for r in rows]

    # ----- file uploads (v5) -----
    @staticmethod
    def _row_to_file(row: aiosqlite.Row) -> FileRow:
        return FileRow(
            file_id=row["file_id"],
            token_name=row["token_name"],
            session_id=row["session_id"],
            mime=row["mime"],
            size_bytes=int(row["size_bytes"]),
            storage_key=row["storage_key"],
            committed=bool(row["committed"]),
            uploaded_at=int(row["uploaded_at"]),
            committed_at=(
                int(row["committed_at"]) if row["committed_at"] is not None else None
            ),
            # filename is NULL-tolerant in case a custom test fixture
            # inserts a row without the v5 → v6 default.
            filename=str(row["filename"] or "") if "filename" in row.keys() else "",
        )

    async def insert_file(
        self,
        *,
        file_id: str,
        token_name: str,
        session_id: str,
        mime: str,
        size_bytes: int,
        storage_key: str,
        now: int,
        filename: str = "",
    ) -> None:
        async with self._write_lock:
            await self._db.execute(
                "INSERT INTO webchat_files("
                "file_id, token_name, session_id, mime, size_bytes, "
                "storage_key, committed, uploaded_at, committed_at, filename) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?, NULL, ?)",
                (file_id, token_name, session_id, mime, size_bytes, storage_key, now, filename or ""),
            )
            await self._db.commit()

    async def get_file(self, file_id: str) -> FileRow | None:
        async with self._db.execute(
            "SELECT file_id, token_name, session_id, mime, size_bytes, "
            "       storage_key, committed, uploaded_at, committed_at, filename "
            "FROM webchat_files WHERE file_id = ?",
            (file_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_file(row) if row else None

    async def mark_files_committed(
        self, file_ids: list[str], *, now: int
    ) -> int:
        if not file_ids:
            return 0
        placeholders = ",".join("?" for _ in file_ids)
        async with self._write_lock:
            # `committed = 0` guard makes the UPDATE idempotent: a row
            # already committed keeps its earlier committed_at and is
            # excluded from rowcount. Safe to call twice with the same
            # ids (e.g. retry on transient stream-handler failure).
            cur = await self._db.execute(
                f"UPDATE webchat_files "
                f"SET committed = 1, committed_at = ? "
                f"WHERE file_id IN ({placeholders}) AND committed = 0",
                (now, *file_ids),
            )
            affected = cur.rowcount or 0
            await self._db.commit()
        return affected

    async def total_committed_size_for_token(self, token_name: str) -> int:
        # COALESCE so an empty result (no committed files yet) returns 0
        # instead of NULL — keeps the caller's quota arithmetic simple.
        async with self._db.execute(
            "SELECT COALESCE(SUM(size_bytes), 0) AS total "
            "FROM webchat_files "
            "WHERE token_name = ? AND committed = 1",
            (token_name,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    async def total_size_for_token(self, token_name: str) -> int:
        # Sum committed + uncommitted. Used by the upload quota check
        # so spam-upload-no-commit can't bypass per_token_storage_mb
        # for up to a full orphan-GC cycle.
        async with self._db.execute(
            "SELECT COALESCE(SUM(size_bytes), 0) AS total "
            "FROM webchat_files "
            "WHERE token_name = ?",
            (token_name,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    async def list_files_for_session(
        self, *, token_name: str, session_id: str
    ) -> list[FileRow]:
        async with self._db.execute(
            "SELECT file_id, token_name, session_id, mime, size_bytes, "
            "       storage_key, committed, uploaded_at, committed_at, filename "
            "FROM webchat_files "
            "WHERE token_name = ? AND session_id = ? "
            "ORDER BY uploaded_at ASC",
            (token_name, session_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_file(r) for r in rows]

    async def list_uncommitted_orphans(
        self, *, older_than_ts: int, limit: int = 500
    ) -> list[FileRow]:
        limit = max(1, min(limit, 1000))
        async with self._db.execute(
            "SELECT file_id, token_name, session_id, mime, size_bytes, "
            "       storage_key, committed, uploaded_at, committed_at, filename "
            "FROM webchat_files "
            "WHERE committed = 0 AND uploaded_at < ? "
            "ORDER BY uploaded_at ASC LIMIT ?",
            (older_than_ts, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_file(r) for r in rows]

    async def list_files_for_purged_sessions(
        self, *, deleted_before_ts: int, limit: int = 500
    ) -> list[FileRow]:
        limit = max(1, min(limit, 1000))
        async with self._db.execute(
            "SELECT f.file_id, f.token_name, f.session_id, f.mime, "
            "       f.size_bytes, f.storage_key, f.committed, "
            "       f.uploaded_at, f.committed_at, f.filename "
            "FROM webchat_files AS f "
            "INNER JOIN webchat_session_meta AS m "
            "  ON m.token_name = f.token_name "
            " AND m.session_id = f.session_id "
            "WHERE m.deleted_at IS NOT NULL AND m.deleted_at < ? "
            "LIMIT ?",
            (deleted_before_ts, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_file(r) for r in rows]

    async def delete_files_by_ids(self, file_ids: list[str]) -> int:
        if not file_ids:
            return 0
        placeholders = ",".join("?" for _ in file_ids)
        async with self._write_lock:
            cur = await self._db.execute(
                f"DELETE FROM webchat_files WHERE file_id IN ({placeholders})",
                tuple(file_ids),
            )
            affected = cur.rowcount or 0
            await self._db.commit()
        return affected

    # ----- Drop (multi-device self-to-self transfer, v6) -----

    @staticmethod
    def _row_to_drop_message(row: aiosqlite.Row) -> DropMessageRow:
        return DropMessageRow(
            id=int(row["id"]),
            token_name=row["token_name"],
            device_id=row["device_id"],
            device_name=str(row["device_name"] or ""),
            kind=row["kind"],
            text=str(row["text"] or ""),
            file_id=(row["file_id"] if row["file_id"] is not None else None),
            filename=str(row["filename"] or ""),
            mime=str(row["mime"] or ""),
            size_bytes=int(row["size_bytes"] or 0),
            created_at=int(row["created_at"]),
            pinned_at=row["pinned_at"],
            deleted_at=(
                int(row["deleted_at"]) if row["deleted_at"] is not None else None
            ),
        )

    async def append_drop_message(
        self,
        *,
        token_name: str,
        device_id: str,
        device_name: str,
        kind: str,
        text: str,
        file_id: str | None,
        filename: str,
        mime: str,
        size_bytes: int,
        now: int,
    ) -> int:
        # The id is autoincrement-assigned by SQLite. `cursor.lastrowid`
        # is reliable inside the same connection (single-writer model).
        async with self._write_lock:
            cur = await self._db.execute(
                "INSERT INTO webchat_drop_messages("
                "token_name, device_id, device_name, kind, text, file_id, "
                "filename, mime, size_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    token_name,
                    device_id,
                    device_name,
                    kind,
                    text,
                    file_id,
                    filename,
                    mime,
                    size_bytes,
                    now,
                ),
            )
            await self._db.commit()
        new_id = int(cur.lastrowid or 0)
        return new_id

    async def list_drop_messages(
        self,
        *,
        token_name: str,
        limit: int,
        before_id: int | None,
        include_deleted: bool,
        query: str = "",
        category: str = "",
        pinned_only: bool = False,
    ) -> list[DropMessageRow]:
        # The id cursor identifies a (created_at, id) position, not an id
        # range: imported rows receive new ids but retain their old dates.
        # Include soft-deleted cursor rows so deleting the last visible row
        # of a page does not break the next-page request.
        clauses, params = drop_filters(query, category, pinned_only, "?")
        clauses.append("token_name = ?")
        params.append(token_name)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if before_id is not None:
            async with self._db.execute(
                "SELECT created_at FROM webchat_drop_messages "
                "WHERE token_name = ? AND id = ?", (token_name, before_id),
            ) as cursor:
                anchor = await cursor.fetchone()
            if anchor is None:
                return []
            clauses.append("(created_at, id) < (?, ?)")
            params.extend((int(anchor["created_at"]), before_id))
        params.append(limit)
        sql = (
            "SELECT id, token_name, device_id, device_name, kind, text, "
            "file_id, filename, mime, size_bytes, created_at, deleted_at, pinned_at "
            "FROM webchat_drop_messages "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        async with self._db.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_drop_message(r) for r in rows]

    async def set_drop_pins(
        self, *, token_name: str, ids: list[int], pinned_at: int | None
    ) -> int:
        placeholders = ", ".join(["?"] * len(ids))
        previous = "IS NULL" if pinned_at is not None else "IS NOT NULL"
        sql = (
            "UPDATE webchat_drop_messages SET pinned_at = ? "
            "WHERE token_name = ? AND deleted_at IS NULL "
            f"AND pinned_at {previous} AND id IN ({placeholders})"
        )
        async with self._write_lock:
            cur = await self._db.execute(sql, (pinned_at, token_name, *ids))
            await self._db.commit()
            return cur.rowcount

    async def get_drop_message(
        self, *, token_name: str, message_id: int
    ) -> DropMessageRow | None:
        async with self._db.execute(
            "SELECT id, token_name, device_id, device_name, kind, text, "
            "file_id, filename, mime, size_bytes, created_at, deleted_at, pinned_at "
            "FROM webchat_drop_messages "
            "WHERE token_name = ? AND id = ?",
            (token_name, message_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_drop_message(row) if row else None

    async def soft_delete_drop_message(
        self, *, token_name: str, message_id: int, now: int
    ) -> bool:
        async with self._write_lock:
            cur = await self._db.execute(
                "UPDATE webchat_drop_messages "
                "SET deleted_at = ? "
                "WHERE token_name = ? AND id = ? AND deleted_at IS NULL",
                (now, token_name, message_id),
            )
            await self._db.commit()
        return (cur.rowcount or 0) > 0

    async def hard_delete_drop_message(
        self, *, token_name: str, message_id: int
    ) -> bool:
        async with self._write_lock:
            cur = await self._db.execute(
                "DELETE FROM webchat_drop_messages "
                "WHERE token_name = ? AND id = ?",
                (token_name, message_id),
            )
            await self._db.commit()
        return (cur.rowcount or 0) > 0

    async def clear_drop_history(
        self, *, token_name: str, now: int
    ) -> int:
        # Clear is operator-initiated and emits its own
        # drop_history_cleared event. The message and Drop-file deletes stay
        # in this one transaction; the handler has already removed the
        # corresponding storage objects and will retry the whole operation if
        # this transaction fails.
        del now
        async with self._write_lock:
            try:
                messages_cur = await self._db.execute(
                    "DELETE FROM webchat_drop_messages WHERE token_name = ?",
                    (token_name,),
                )
                await self._db.execute(
                    "DELETE FROM webchat_files "
                    "WHERE token_name = ? AND session_id = 'drop'",
                    (token_name,),
                )
                message_count = int(messages_cur.rowcount or 0)
                await self._db.commit()
            except BaseException:
                try:
                    await self._db.rollback()
                except Exception:
                    pass
                raise
        return message_count

    async def list_drop_messages_to_purge(
        self, *, before_ts: int, limit: int = 500
    ) -> list[DropMessageRow]:
        async with self._db.execute(
            "SELECT id, token_name, device_id, device_name, kind, text, "
            "file_id, filename, mime, size_bytes, created_at, deleted_at, pinned_at "
            "FROM webchat_drop_messages "
            "WHERE deleted_at IS NOT NULL AND deleted_at < ? "
            "ORDER BY deleted_at ASC LIMIT ?",
            (before_ts, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_drop_message(r) for r in rows]

    async def list_drop_files(
        self, *, token_name: str
    ) -> list[FileRow]:
        async with self._db.execute(
            "SELECT file_id, token_name, session_id, mime, size_bytes, "
            "       storage_key, committed, uploaded_at, committed_at, filename "
            "FROM webchat_files "
            "WHERE token_name = ? AND session_id = 'drop'",
            (token_name,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_file(r) for r in rows]

    async def count_drop_file_references(
        self, *, token_name: str, file_id: str
    ) -> int:
        """Return the number of Drop rows that still point at file_id.

        Soft-deleted rows count until they are physically purged; deleting a
        file while one of those rows remains would turn a later history
        replay into a broken attachment.
        """
        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM webchat_drop_messages "
            "WHERE token_name = ? AND file_id = ?",
            (token_name, file_id),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0
