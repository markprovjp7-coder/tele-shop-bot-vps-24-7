"""Theo dõi & xóa tin nhắn cũ của thành viên (theo từng user hoặc toàn bộ).

Lưu ý giới hạn Telegram Bot API:
- Bot chỉ xóa được tin nhắn trong vòng 48 giờ gần nhất (cả trong chat riêng).
- Tin nhắn cũ hơn 48 giờ sẽ bị Telegram từ chối xóa; module sẽ thống kê rõ
  số tin đã xóa, số tin không thể xóa (>48h hoặc đã xóa trước đó) và dọn bản ghi cũ trong DB.
- Mọi lời gọi delete_messages / delete_message đều truyền đúng `chat_id=uid`
  nên tuyệt đối không bao giờ xóa nhầm tin nhắn của thành viên khác.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.methods.base import Response, TelegramType
from aiogram.types import Message

import db

log = logging.getLogger(__name__)

# Trừ hao 5 phút trước mốc 48 giờ của Telegram để tránh lỗi sát biên
SAFE_DELETE_WINDOW_SEC = 48 * 3600 - 300
BATCH_SIZE = 50
DEFAULT_SWEEP_COUNT = 200
MAX_SWEEP_COUNT = 500
# Không ghi đè bản ghi cho tin nhắn thăm dò tạm khi quét sâu
_ephemeral_chat_ids: set[int] = set()


async def record_message(
    chat_id: int,
    message_id: int,
    sender: str = "bot",
    created_ts: int | None = None,
) -> None:
    """Lưu (chat_id, message_id) vào bảng chat_messages (bỏ qua nếu trùng)."""
    if not chat_id or not message_id or chat_id <= 0:
        return
    if db._conn is None:
        return
    ts = int(created_ts if created_ts is not None else time.time())
    safe_sender = "user" if sender == "user" else "bot"
    try:
        await db.execute(
            "INSERT OR IGNORE INTO chat_messages(chat_id, message_id, sender, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (int(chat_id), int(message_id), safe_sender, ts),
        )
    except Exception as e:  # noqa: BLE001
        log.debug("record_message(%s, %s) failed: %s", chat_id, message_id, e)


def _extract_private_messages(result: Any) -> list[Message]:
    if isinstance(result, Message):
        candidates = [result]
    elif isinstance(result, (list, tuple)) and result and all(isinstance(x, Message) for x in result):
        candidates = list(result)
    else:
        return []
    out: list[Message] = []
    for msg in candidates:
        if msg.chat and msg.chat.type == "private" and msg.chat.id > 0 and msg.message_id:
            out.append(msg)
    return out


class MessageTrackerMiddleware(BaseRequestMiddleware):
    """Tự động lưu mọi tin nhắn bot gửi ra trong chat riêng để admin xóa lại sau này."""

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        response = await make_request(bot, method)
        try:
            # Bỏ qua nếu response là bool (vd deleteMessage) hoặc lỗi
            raw_res = getattr(response, "result", None)
            msgs = _extract_private_messages(raw_res)
            for msg in msgs:
                if msg.chat.id in _ephemeral_chat_ids:
                    continue
                msg_ts = int(msg.date.timestamp()) if getattr(msg, "date", None) else int(time.time())
                await record_message(msg.chat.id, msg.message_id, sender="bot", created_ts=msg_ts)
        except Exception as e:  # noqa: BLE001
            log.debug("MessageTrackerMiddleware skipped: %s", e)
        return response


async def get_user_message_stats(uid: int) -> dict[str, Any]:
    cutoff = int(time.time()) - SAFE_DELETE_WINDOW_SEC
    row = await db.fetchone(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN created_ts >= ? THEN 1 ELSE 0 END), 0) AS deletable,
            COALESCE(SUM(CASE WHEN created_ts < ? THEN 1 ELSE 0 END), 0) AS expired,
            COALESCE(SUM(CASE WHEN sender = 'bot' THEN 1 ELSE 0 END), 0) AS bot_count,
            COALESCE(SUM(CASE WHEN sender = 'user' THEN 1 ELSE 0 END), 0) AS user_count,
            MAX(message_id) AS last_message_id,
            MAX(created_at) AS last_at
        FROM chat_messages
        WHERE chat_id = ?
        """,
        (cutoff, cutoff, int(uid)),
    )
    if not row:
        return {
            "total": 0,
            "deletable": 0,
            "expired": 0,
            "bot_count": 0,
            "user_count": 0,
            "last_message_id": None,
            "last_at": None,
        }
    return row


async def get_global_message_stats() -> dict[str, int]:
    cutoff = int(time.time()) - SAFE_DELETE_WINDOW_SEC
    row = await db.fetchone(
        """
        SELECT
            COUNT(DISTINCT chat_id) AS users_with_msgs,
            COUNT(*) AS total_msgs,
            COALESCE(SUM(CASE WHEN created_ts >= ? THEN 1 ELSE 0 END), 0) AS deletable_msgs,
            COALESCE(SUM(CASE WHEN created_ts < ? THEN 1 ELSE 0 END), 0) AS expired_msgs
        FROM chat_messages
        """,
        (cutoff, cutoff),
    )
    return row or {
        "users_with_msgs": 0,
        "total_msgs": 0,
        "deletable_msgs": 0,
        "expired_msgs": 0,
    }


async def list_users_with_message_counts(page: int = 0, per_page: int = 10) -> tuple[list[dict[str, Any]], int]:
    cutoff = int(time.time()) - SAFE_DELETE_WINDOW_SEC
    total_users = await db.fetchval("SELECT COUNT(*) FROM users", default=0)
    safe_page = max(0, int(page))
    offset = safe_page * per_page
    rows = await db.fetchall(
        """
        SELECT
            u.user_id,
            u.username,
            u.full_name,
            u.is_banned,
            COALESCE(m.total_msgs, 0) AS total_msgs,
            COALESCE(m.deletable_msgs, 0) AS deletable_msgs,
            m.last_ts
        FROM users u
        LEFT JOIN (
            SELECT
                chat_id,
                COUNT(*) AS total_msgs,
                SUM(CASE WHEN created_ts >= ? THEN 1 ELSE 0 END) AS deletable_msgs,
                MAX(created_ts) AS last_ts
            FROM chat_messages
            GROUP BY chat_id
        ) m ON m.chat_id = u.user_id
        ORDER BY COALESCE(m.deletable_msgs, 0) DESC, COALESCE(m.total_msgs, 0) DESC, u.created_at DESC
        LIMIT ? OFFSET ?
        """,
        (cutoff, per_page, offset),
    )
    return rows, int(total_users or 0)


async def _delete_single_message(bot: Bot, chat_id: int, message_id: int) -> bool:
    for _ in range(3):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 0.5)
        except (TelegramBadRequest, TelegramForbiddenError):
            return False
        except Exception as e:  # noqa: BLE001
            log.debug("delete_message(%s, %s) error: %s", chat_id, message_id, e)
            return False
    return False


async def _delete_chunk(bot: Bot, chat_id: int, msg_ids: list[int]) -> tuple[int, int]:
    """Xóa 1 lô message_id trong chat_id. Fallback xóa từng tin nếu lô gặp lỗi 400."""
    if not msg_ids:
        return 0, 0
    for _ in range(3):
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=msg_ids)
            return len(msg_ids), 0
        except TelegramRetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 0.5)
        except TelegramForbiddenError:
            return 0, len(msg_ids)
        except TelegramBadRequest:
            break
        except Exception as e:  # noqa: BLE001
            log.debug("delete_messages(%s) error: %s", chat_id, e)
            break

    deleted = 0
    failed = 0
    for mid in msg_ids:
        ok = await _delete_single_message(bot, chat_id, mid)
        if ok:
            deleted += 1
        else:
            failed += 1
        await asyncio.sleep(0.025)
    return deleted, failed


async def _remove_tracked_rows(chat_id: int, msg_ids: list[int]) -> int:
    if not msg_ids:
        return 0
    removed = 0
    async with db.tx() as c:
        for i in range(0, len(msg_ids), 400):
            chunk = msg_ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            cur = await c.execute(
                f"DELETE FROM chat_messages WHERE chat_id = ? AND message_id IN ({placeholders})",
                (int(chat_id), *chunk),
            )
            removed += cur.rowcount or 0
            await cur.close()
    return removed


async def clear_user_tracked_messages(
    bot: Bot,
    uid: int,
    *,
    exclude_message_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Xóa toàn bộ tin nhắn đã ghi nhận của 1 user (giữ nguyên dữ liệu đơn hàng/số dư)."""
    chat_id = int(uid)
    excluded = {int(x) for x in (exclude_message_ids or set())}
    cutoff = int(time.time()) - SAFE_DELETE_WINDOW_SEC

    rows = await db.fetchall(
        "SELECT message_id, created_ts FROM chat_messages WHERE chat_id = ? ORDER BY message_id DESC",
        (chat_id,),
    )
    deletable_ids: list[int] = []
    expired_ids: list[int] = []
    for r in rows:
        mid = int(r["message_id"])
        if mid in excluded:
            continue
        if int(r["created_ts"] or 0) >= cutoff:
            deletable_ids.append(mid)
        else:
            expired_ids.append(mid)

    deleted = 0
    failed = 0
    for i in range(0, len(deletable_ids), BATCH_SIZE):
        chunk = deletable_ids[i : i + BATCH_SIZE]
        d, f = await _delete_chunk(bot, chat_id, chunk)
        deleted += d
        failed += f
        if i + BATCH_SIZE < len(deletable_ids):
            await asyncio.sleep(0.06)

    cleaned_ids = deletable_ids + expired_ids
    cleaned_db = await _remove_tracked_rows(chat_id, cleaned_ids)

    return {
        "uid": chat_id,
        "total": len(cleaned_ids),
        "deletable": len(deletable_ids),
        "deleted": deleted,
        "failed": failed,
        "expired": len(expired_ids),
        "cleaned_db": cleaned_db,
        "attempted_ids": set(deletable_ids),
    }


async def sweep_user_recent_messages(
    bot: Bot,
    uid: int,
    count: int = DEFAULT_SWEEP_COUNT,
    *,
    exclude_message_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Xóa cả tin đã lưu lẫn quét lùi N message_id gần nhất (dành cho tin cũ trước khi bật tracking)."""
    chat_id = int(uid)
    safe_count = max(10, min(MAX_SWEEP_COUNT, int(count or DEFAULT_SWEEP_COUNT)))
    excluded = {int(x) for x in (exclude_message_ids or set())}

    tracked_res = await clear_user_tracked_messages(bot, chat_id, exclude_message_ids=excluded)
    attempted = tracked_res.pop("attempted_ids", set())

    probe_id: int | None = None
    blocked = False
    _ephemeral_chat_ids.add(chat_id)
    try:
        probe = await bot.send_message(
            chat_id=chat_id,
            text="🧹",
            disable_notification=True,
        )
        probe_id = probe.message_id
        await _delete_single_message(bot, chat_id, probe_id)
    except TelegramForbiddenError:
        blocked = True
    except TelegramBadRequest as e:
        log.info("probe user %s failed: %s", chat_id, e)
    except Exception as e:  # noqa: BLE001
        log.warning("probe user %s unexpected error: %s", chat_id, e)
    finally:
        _ephemeral_chat_ids.discard(chat_id)

    sweep_ids: list[int] = []
    if probe_id is not None:
        start_id = probe_id - 1
        stop_id = max(1, probe_id - safe_count)
        sweep_ids = [
            mid
            for mid in range(start_id, stop_id - 1, -1)
            if mid not in attempted and mid not in excluded
        ]

    swept_batches = 0
    if sweep_ids:
        for i in range(0, len(sweep_ids), BATCH_SIZE):
            chunk = sweep_ids[i : i + BATCH_SIZE]
            try:
                await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
                swept_batches += len(chunk)
            except TelegramRetryAfter as e:
                await asyncio.sleep(float(e.retry_after) + 0.5)
                try:
                    await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
                    swept_batches += len(chunk)
                except Exception:  # noqa: BLE001
                    pass
            except TelegramForbiddenError:
                blocked = True
                break
            except Exception as e:  # noqa: BLE001
                log.debug("sweep chunk(%s) error: %s", chat_id, e)
            await asyncio.sleep(0.08)

    return {
        **tracked_res,
        "sweep_requested": safe_count,
        "sweep_scanned": swept_batches,
        "probe_ok": probe_id is not None,
        "blocked": blocked,
    }


async def clear_all_users_tracked_messages(
    bot: Bot,
    *,
    exclude_chat_id: int | None = None,
    exclude_message_ids: set[int] | None = None,
    progress_cb: Callable[[int, int, int], Awaitable[None]] | None = None,
) -> dict[str, int]:
    """Xóa toàn bộ tin nhắn đã lưu của tất cả user."""
    rows = await db.fetchall("SELECT DISTINCT chat_id FROM chat_messages ORDER BY chat_id")
    chat_ids = [int(r["chat_id"]) for r in rows]
    total_users = len(chat_ids)
    total_deleted = 0
    total_failed = 0
    total_expired = 0
    total_cleaned = 0

    for idx, cid in enumerate(chat_ids, 1):
        excl = exclude_message_ids if exclude_chat_id == cid else None
        res = await clear_user_tracked_messages(bot, cid, exclude_message_ids=excl)
        total_deleted += res["deleted"]
        total_failed += res["failed"]
        total_expired += res["expired"]
        total_cleaned += res["cleaned_db"]
        if progress_cb and (idx % 10 == 0 or idx == total_users):
            try:
                await progress_cb(idx, total_users, total_deleted)
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.08)

    return {
        "users": total_users,
        "deleted": total_deleted,
        "failed": total_failed,
        "expired": total_expired,
        "cleaned_db": total_cleaned,
    }
