import asyncio
import json
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlparse

import pytest
from websockets.asyncio.server import serve

from blurt.whisper_client import NemotronServer, TranscriptEvent


class ScriptedNemotron:
    """A local stand-in speaking the Nemotron server's wire protocol."""

    def __init__(self, partials: list[str], final: str, error: str | None = None) -> None:
        self.partials = partials
        self.final = final
        self.error = error
        self.audio = bytearray()
        self.query: dict[str, list[str]] = {}
        self.port = 0

    async def handle(self, ws) -> None:
        self.query = parse_qs(urlparse(ws.request.path).query)
        if self.error:
            await ws.send(json.dumps({"type": "error", "text": self.error}))
            return
        pending = list(self.partials)
        async for msg in ws:
            if isinstance(msg, bytes):
                self.audio.extend(msg)
                if pending:
                    await ws.send(json.dumps({"type": "partial", "text": pending.pop(0)}))
            elif json.loads(msg).get("type") == "end":
                await ws.send(json.dumps({"type": "final", "text": self.final}))
                return


async def _collect(server: NemotronServer, chunks: list[bytes]) -> list[TranscriptEvent]:
    async def audio() -> AsyncIterator[bytes]:
        for c in chunks:
            yield c
            await asyncio.sleep(0)

    return [ev async for ev in server.stream(audio())]


async def _run(fake: ScriptedNemotron, **kwargs) -> list[TranscriptEvent]:
    async with serve(fake.handle, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        server = NemotronServer(host="127.0.0.1", port=port, **kwargs)
        return await _collect(server, [b"\x01\x00" * 1600, b"\x02\x00" * 1600])


@pytest.mark.asyncio
async def test_streams_partials_then_a_final_after_audio_ends() -> None:
    fake = ScriptedNemotron(partials=["open", "open GitHub"], final="Open GitHub.")
    events = await _run(fake)

    assert [(e.text, e.is_final) for e in events] == [
        ("open", False), ("open GitHub", False), ("Open GitHub.", True),
    ]
    assert len(fake.audio) == 2 * 3200


@pytest.mark.asyncio
async def test_requests_latency_setting_and_boosts_the_hotwords() -> None:
    fake = ScriptedNemotron(partials=[], final="")
    await _run(fake, att_context=6, hotwords="kubectl, Postgres ,Claude Code", boost_alpha=2.0)

    assert fake.query["att_context"] == ["6"]
    assert fake.query["boost"] == ["kubectl,Postgres,Claude Code"]
    assert fake.query["boost_alpha"] == ["2.0"]


@pytest.mark.asyncio
async def test_sends_no_boost_when_there_are_no_hotwords() -> None:
    fake = ScriptedNemotron(partials=[], final="")
    await _run(fake, hotwords="")

    assert "boost" not in fake.query


@pytest.mark.asyncio
async def test_a_server_error_surfaces_as_an_exception() -> None:
    fake = ScriptedNemotron(partials=[], final="", error="unsupported att_context [9]")
    with pytest.raises(RuntimeError, match="unsupported att_context"):
        await _run(fake, att_context=9)


@pytest.mark.asyncio
async def test_audio_source_dying_mid_stream_still_ends_the_utterance() -> None:
    fake = ScriptedNemotron(partials=["hi"], final="Hi there.")

    async def dying_audio() -> AsyncIterator[bytes]:
        yield b"\x00" * 3200
        raise asyncio.IncompleteReadError(b"", 3200)

    async with serve(fake.handle, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        events = [ev async for ev in NemotronServer("127.0.0.1", port).stream(dying_audio())]

    assert events[-1] == TranscriptEvent(text="Hi there.", is_final=True)
