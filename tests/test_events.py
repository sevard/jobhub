import asyncio
import json
from unittest.mock import patch

import psycopg
import pytest

import api.events as events
import api.ws as ws
from api.config import DATABASE_URL
from tests.helpers import DatabaseMixin


class PublishEventTests(DatabaseMixin):
    @pytest.fixture(autouse=True)
    def _listener(self, _use_connection):
        """A second connection listening on the channel, like a worker would."""
        with psycopg.connect(DATABASE_URL, autocommit=True) as listener:
            listener.execute(f"LISTEN {events.CHANNEL}")
            self.listener = listener
            yield

    def received(self, wait=1.0):
        return [n.payload for n in self.listener.notifies(timeout=wait)]

    def test_an_event_is_delivered_once_the_transaction_commits(self):
        events.publish_event(self.connection, {"type": "ride_created", "id": 7})

        assert self.received(wait=0.3) == []

        self.connection.commit()

        assert [json.loads(p) for p in self.received()] == [{"type": "ride_created", "id": 7}]

    def test_nothing_is_delivered_when_the_transaction_is_rolled_back(self):
        events.publish_event(self.connection, {"type": "ride_created", "id": 7})

        self.connection.rollback()

        assert self.received() == []

    def test_the_payload_is_compact_json(self):
        events.publish_event(self.connection, {"type": "ride_taken", "id": 1})
        self.connection.commit()

        assert self.received() == ['{"type":"ride_taken","id":1}']

    def test_an_event_that_is_too_large_is_refused_and_sends_nothing(self):
        with pytest.raises(ValueError):
            events.publish_event(self.connection, {"type": "x", "text": "y" * 8000})
        self.connection.commit()

        assert self.received() == []


class FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send_text(self, message):
        self.sent.append(message)


async def collect(into, payload):
    into.append(payload)


async def until(condition, timeout=5.0):
    """Wait for a condition that another task makes true."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.02)


class ListenerTests:
    """The listener is what every worker runs; each test starts and stops its own."""

    @pytest.fixture(autouse=True)
    def _database(self, database):
        self.database = database

    def publish(self, event):
        with self.database.pool.connection() as connection:
            events.publish_event(connection, event)
            connection.commit()

    async def start(self, handler):
        ready = asyncio.Event()
        task = asyncio.create_task(events.listen_for_events(handler, ready))
        await asyncio.wait_for(ready.wait(), 5)
        return task

    @staticmethod
    async def stop(task):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    def test_events_reach_the_handler(self):
        received = []

        async def handler(payload):
            received.append(json.loads(payload))

        async def scenario():
            task = await self.start(handler)
            await asyncio.to_thread(self.publish, {"type": "ride_created", "id": 1})
            await asyncio.to_thread(self.publish, {"type": "ride_created", "id": 2})
            await until(lambda: len(received) == 2)
            await self.stop(task)

        asyncio.run(scenario())

        assert received == [{"type": "ride_created", "id": 1}, {"type": "ride_created", "id": 2}]

    def test_events_reach_the_connected_clients_through_the_manager(self):
        manager = ws.ConnectionManager()
        first, second = FakeWebSocket(), FakeWebSocket()
        manager.active_connections.update({first, second})  # ty: ignore[invalid-argument-type]

        async def scenario():
            task = await self.start(manager.broadcast)
            await asyncio.to_thread(self.publish, {"type": "ride_created", "id": 9})
            await until(lambda: first.sent and second.sent)
            await self.stop(task)

        asyncio.run(scenario())

        assert first.sent == second.sent == ['{"type":"ride_created","id":9}']

    def test_two_listeners_both_get_every_event(self):
        # two workers: each has its own listener, and its own clients behind it
        one, two = [], []

        async def scenario():
            tasks = [
                await self.start(lambda payload: collect(one, payload)),
                await self.start(lambda payload: collect(two, payload)),
            ]
            await asyncio.to_thread(self.publish, {"type": "ride_created", "id": 3})
            await until(lambda: one and two)
            for task in tasks:
                await self.stop(task)

        asyncio.run(scenario())

        assert one == two == ['{"type":"ride_created","id":3}']

    def test_a_failing_handler_does_not_stop_the_listener(self):
        received = []

        async def handler(payload):
            received.append(payload)
            if len(received) == 1:
                raise RuntimeError("boom")

        async def scenario():
            task = await self.start(handler)
            await asyncio.to_thread(self.publish, {"type": "a"})
            await asyncio.to_thread(self.publish, {"type": "b"})
            await until(lambda: len(received) == 2)
            await self.stop(task)

        asyncio.run(scenario())

        assert received == ['{"type":"a"}', '{"type":"b"}']

    def test_a_dropped_connection_is_re_established_and_clients_are_told_to_resync(self):
        received = []

        async def handler(payload):
            received.append(payload)

        def drop_listener_connection():
            with self.database.pool.connection() as connection:
                connection.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE application_name = %s",
                    (events.LISTENER_NAME,),
                )

        async def scenario():
            task = await self.start(handler)
            await asyncio.to_thread(drop_listener_connection)
            await until(lambda: events.RESYNC_EVENT in received)
            await asyncio.to_thread(self.publish, {"type": "after"})
            await until(lambda: '{"type":"after"}' in received)
            await self.stop(task)

        with patch.object(events, "RECONNECT_MIN_SECONDS", 0.05):
            asyncio.run(scenario())

        assert received == [events.RESYNC_EVENT, '{"type":"after"}']

    def test_the_first_connection_does_not_send_a_resync(self):
        received = []

        async def handler(payload):
            received.append(payload)

        async def scenario():
            task = await self.start(handler)
            await asyncio.sleep(0.2)
            await self.stop(task)

        asyncio.run(scenario())

        assert received == []

    def test_cancelling_closes_the_listening_connection(self):
        async def handler(payload):
            pass

        def listeners():
            with self.database.pool.connection() as connection:
                row = connection.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                    (events.LISTENER_NAME,),
                ).fetchone()
                return row[0] if row else None

        async def scenario():
            task = await self.start(handler)
            during = await asyncio.to_thread(listeners)
            await self.stop(task)
            await asyncio.sleep(0.2)
            return during, await asyncio.to_thread(listeners)

        assert asyncio.run(scenario()) == (1, 0)
