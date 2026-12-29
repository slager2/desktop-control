"""The server driven through a real MCP client over in-memory streams (no display, fake backend):
tool calls run on one worker thread, and notifications/cancelled stops a running batch."""
from __future__ import annotations

import threading
import time

import anyio
import pytest
from conftest import FakeBackend
from mcp.server.fastmcp.tools.base import Tool
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CancelledNotification, CancelledNotificationParams, ClientNotification

import desktop_control.server as server

TOOLS = ["screenshot", "zoom", "find_text", "cursor_position", "click", "move_mouse", "drag", "scroll",
         "type_text", "key", "list_windows", "focus_window", "window_action", "clipboard", "launch", "ui_find", "ui_click", "ui_set_text",
         "read_text", "batch", "wait", "wait_for", "resume", "doctor"]


@pytest.fixture
def live_fake():
    """A FakeBackend with real sleeps (cancellation is about time passing)."""
    b = FakeBackend()
    server.set_backend(b)
    yield b
    server.set_backend(None)


def registered():
    return {t.name: t for t in server.mcp._tool_manager.list_tools()}


def test_tools_stay_plain_functions_with_unchanged_schemas_but_for_titles():
    tools = registered()
    assert sorted(tools) == sorted(TOOLS)
    for name in TOOLS:
        fn = getattr(server, name)
        assert callable(fn) and fn.__name__ == name
        plain = Tool.from_function(fn, name=name)
        t = tools[name]
        assert t.parameters == server.untitled(plain.parameters), name
        assert t.output_schema is None, name  # it would only send every reply twice
        assert t.description == plain.description, name
        assert t.is_async, f"{name}: must not block the event loop"


def test_untitled_keeps_a_parameter_that_is_called_title():
    schema = {"title": "clickArguments", "properties": {"title": {"title": "Title", "type": "string"}}, "type": "object"}
    assert server.untitled(schema) == {"properties": {"title": {"type": "string"}}, "type": "object"}


async def call_in_background(client, tg, name, args, out):
    rid = client._request_id  # the id the next request gets

    async def go():
        try:
            out["result"] = await client.call_tool(name, args)
        except Exception as e:  # the cancelled request ends with an error response
            out["error"] = e

    tg.start_soon(go)
    return rid


async def until(cond, timeout=5.0):
    with anyio.fail_after(timeout):
        while not cond():
            await anyio.sleep(0.02)


def test_cancel_stops_batch_and_releases_input(live_fake):
    clicks = lambda: [c for c in live_fake.calls if c[0] == "click"]  # noqa: E731
    out: dict = {}
    timing: dict = {}

    async def main():
        async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
            async with anyio.create_task_group() as tg:
                rid = await call_in_background(client, tg, "batch", {"look": False, "actions": [
                    {"tool": "click", "x": 10, "y": 10},
                    {"tool": "wait", "seconds": 8},
                    {"tool": "click", "x": 20, "y": 20},
                    {"tool": "click", "x": 30, "y": 30},
                ]}, out)
                await until(lambda: len(clicks()) == 1)
                await anyio.sleep(0.3)  # inside the long wait now
                timing["cancel"] = time.monotonic()
                timing["done_before"] = len(clicks())
                await client.send_notification(ClientNotification(
                    CancelledNotification(params=CancelledNotificationParams(requestId=rid))))
                await until(lambda: ("release_all",) in live_fake.calls)
                timing["released"] = time.monotonic()
                await until(lambda: out)

    anyio.run(main)
    assert len(clicks()) - timing["done_before"] <= 1  # at most one started step completes after cancel
    assert len(clicks()) == 1  # here: the wait was cut short, no later click ran
    assert timing["released"] - timing["cancel"] < 2.0  # not after the full 8 s wait
    assert "error" in out or out["result"].isError


def test_tool_calls_run_one_at_a_time_on_one_thread(live_fake, monkeypatch):
    seen = []

    def cursor():
        start = time.monotonic()
        time.sleep(0.15)
        seen.append((threading.get_ident(), start, time.monotonic()))
        return (100, 200)

    monkeypatch.setattr(live_fake, "cursor", cursor)
    out1: dict = {}
    out2: dict = {}

    async def main():
        async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
            async with anyio.create_task_group() as tg:
                await call_in_background(client, tg, "cursor_position", {}, out1)
                await call_in_background(client, tg, "cursor_position", {}, out2)

    anyio.run(main)
    assert not out1["result"].isError and not out2["result"].isError, (out1, out2)
    assert len(seen) == 2 and seen[0][0] == seen[1][0] != threading.get_ident()
    (_, s1, e1), (_, s2, e2) = sorted(seen, key=lambda r: r[1])
    assert e1 <= s2  # no overlap
