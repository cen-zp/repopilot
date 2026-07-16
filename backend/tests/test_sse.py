from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import Request
from fastapi.testclient import TestClient

from repopilot.api import _event_stream
from repopilot.db import Database


def _parse_sse(body: str) -> list[dict]:
    parsed = []
    for block in body.strip().split("\n\n"):
        fields = {}
        for line in block.splitlines():
            key, value = line.split(": ", 1)
            fields[key] = value
        parsed.append(fields)
    return parsed


def test_stream_replays_events_in_sequence_and_resumes_from_larger_cursor(
    client: TestClient, created_run: dict
) -> None:
    run_id = created_run["id"]
    all_events = client.get(f"/api/runs/{run_id}").json()["events"]
    assert len(all_events) >= 3

    response = client.get(
        f"/api/runs/{run_id}/events/stream?after=1&once=true",
        headers={"Last-Event-ID": "2"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    replayed = _parse_sse(response.text)
    expected = [event for event in all_events if event["sequence"] > 2]
    assert [int(event["id"]) for event in replayed] == [event["sequence"] for event in expected]
    assert [event["event"] for event in replayed] == ["timeline"] * len(expected)
    data = [json.loads(event["data"]) for event in replayed]
    assert [event["sequence"] for event in data] == [event["sequence"] for event in expected]
    assert [event["payload"] for event in data] == [event["payload"] for event in expected]
    assert all(set(event) == set(expected[0]) for event in data)


def test_stream_returns_404_for_unknown_run(client: TestClient) -> None:
    response = client.get("/api/runs/missing/events/stream?once=true")
    assert response.status_code == 404


class _ConnectedRequest:
    async def is_disconnected(self) -> bool:
        return False


async def _take(stream: AsyncIterator[str], count: int) -> list[str]:
    items = []
    async for item in stream:
        items.append(item)
        if len(items) == count:
            await stream.aclose()
            break
    return items


def test_stream_emits_heartbeat_while_waiting(tmp_path) -> None:
    db = Database(tmp_path / "sse.db")
    db.init()
    db.create_run("waiting-run", "requirement", [], "sample_repo", "demo")
    db.update_run("waiting-run", status="awaiting_approval")
    after = db.list_events_after("waiting-run", 0)[-1]["sequence"]
    request = _ConnectedRequest()

    chunks = asyncio.run(
        _take(
            _event_stream(
                request,  # type: ignore[arg-type]
                db,
                "waiting-run",
                after,
                poll_seconds=0.001,
                heartbeat_seconds=0.001,
            ),
            1,
        )
    )

    assert chunks == [": heartbeat\n\n"]


async def _terminal_event_race(db: Database, after: int) -> list[str]:
    request = _ConnectedRequest()
    stream = _event_stream(
        request,  # type: ignore[arg-type]
        db,
        "terminal-race",
        after,
        poll_seconds=0,
        heartbeat_seconds=0,
    )
    heartbeat = await anext(stream)
    db.add_event("terminal-race", "run.completed", None, "Workflow completed")
    terminal_event = await anext(stream)
    try:
        await anext(stream)
    except StopAsyncIteration:
        pass
    else:
        raise AssertionError("stream did not close after observing the terminal event")
    return [heartbeat, terminal_event]


def test_terminal_status_waits_for_persisted_terminal_event(tmp_path) -> None:
    db = Database(tmp_path / "terminal-race.db")
    db.init()
    db.create_run("terminal-race", "requirement", [], "sample_repo", "demo")
    after = db.list_events_after("terminal-race", 0)[-1]["sequence"]

    # Reproduce the transaction gap: status is terminal before run.completed is committed.
    db.update_run("terminal-race", status="completed")
    chunks = asyncio.run(_terminal_event_race(db, after))

    assert chunks[0] == ": heartbeat\n\n"
    assert "event: timeline" in chunks[1]
    assert '"event_type":"run.completed"' in chunks[1]


def test_stream_replays_multiple_database_pages_before_terminal(tmp_path) -> None:
    db = Database(tmp_path / "multi-page.db")
    db.init()
    db.create_run("multi-page", "requirement", [], "sample_repo", "demo")
    for index in range(205):
        db.add_event("multi-page", "progress", "test", f"Progress {index}")
    db.add_event("multi-page", "run.completed", None, "Workflow completed")

    async def collect() -> list[str]:
        return [
            item
            async for item in _event_stream(
                _ConnectedRequest(),  # type: ignore[arg-type]
                db,
                "multi-page",
                0,
                poll_seconds=0,
            )
        ]

    chunks = asyncio.run(collect())
    ids = [int(chunk.splitlines()[0].removeprefix("id: ")) for chunk in chunks]
    assert ids == list(range(1, 208))
    assert '"event_type":"run.completed"' in chunks[-1]
