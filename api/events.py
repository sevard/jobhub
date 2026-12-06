"""Events shared between all workers through PostgreSQL LISTEN/NOTIFY.

Each worker process keeps its own WebSocket clients in memory, so an event must
reach every worker, not just the one that handled the request. A route calls
`publish_event` (a NOTIFY, delivered when its transaction commits) and every
worker, including the sender, runs `listen_for_events`, which hands each
notification to a callback such as `ConnectionManager.broadcast`.

Notifications are not stored: a worker that is disconnected from the database
misses them. When its connection is re-established the listener therefore sends
a `resync` event, so that clients reload their data.
"""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

import psycopg
from psycopg import Connection, sql

from api.config import DATABASE_URL_UNPOOLED

logger = logging.getLogger(__name__)

CHANNEL = "ride_events"
LISTENER_NAME = "jobhub-listener"  # application_name of the listening connection
# PostgreSQL limits a notification payload to just under 8000 bytes
MAX_PAYLOAD_BYTES = 7900
RECONNECT_MIN_SECONDS = 0.5
RECONNECT_MAX_SECONDS = 30.0
RESYNC_EVENT = json.dumps({"type": "resync"})

type EventHandler = Callable[[str], Awaitable[None]]


def publish_event(connection: Connection, event: dict) -> None:
    """Send an event to every worker when the connection's transaction commits.

    The event is JSON and must stay small, so send an event type and ids, not
    whole records. Nothing is sent if the transaction is rolled back.
    """
    payload = json.dumps(event, separators=(",", ":"))
    if len(payload.encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"The event is larger than {MAX_PAYLOAD_BYTES} bytes.")
    connection.execute("SELECT pg_notify(%s, %s)", (CHANNEL, payload))


async def _deliver(on_event: EventHandler, payload: str) -> None:
    # A failing handler must not break the listening connection
    try:
        await on_event(payload)
    except Exception:
        logger.exception("Event handler failed")


async def listen_for_events(
    on_event: EventHandler, ready: asyncio.Event | None = None
) -> None:
    """Pass every event to `on_event` until cancelled, reconnecting when the connection drops.

    The listener has its own connection, not one from the pool, because it stays
    open for as long as the app runs. `ready` is set each time LISTEN is active.
    """
    delay = RECONNECT_MIN_SECONDS
    connected_before = False
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                DATABASE_URL_UNPOOLED,
                autocommit=True,
                application_name=LISTENER_NAME,
                # detect a silently dead connection instead of waiting on it forever
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            ) as connection:
                await connection.execute(sql.SQL("LISTEN {}").format(sql.Identifier(CHANNEL)))
                delay = RECONNECT_MIN_SECONDS
                if connected_before:
                    await _deliver(on_event, RESYNC_EVENT)
                connected_before = True
                logger.info("Listening for events on %s", CHANNEL)
                if ready is not None:
                    ready.set()
                async for notice in connection.notifies():
                    await _deliver(on_event, notice.payload)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("Event listener disconnected (%s); retrying in %.1fs", error, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_SECONDS)
