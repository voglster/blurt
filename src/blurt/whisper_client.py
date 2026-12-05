from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TranscriptEvent:
    text: str
    is_final: bool


class TranscriptAccumulator:
    """Rebuilds the whole transcript from WhisperLive's trailing segment window.

    The server only ever sends its last ``send_last_n_segments`` completed segments
    plus the one still in flight, so earlier segments fall off the wire while the
    user keeps talking. Keying completed segments by ``start`` makes re-sends
    idempotent and keeps anything already seen after it leaves the window.
    """

    def __init__(self) -> None:
        self._completed: dict[str, str] = {}
        self._in_flight: tuple[str, str] | None = None

    def absorb(self, segments: list[dict]) -> str:
        self._in_flight = None
        for segment in segments:
            start = segment.get("start")
            if start is None:
                continue
            text = segment.get("text", "").strip()
            if segment.get("completed"):
                self._completed[start] = text
            else:
                self._in_flight = (start, text)
        return self.text

    @property
    def text(self) -> str:
        ordered = sorted(self._completed.items(), key=lambda item: float(item[0]))
        if self._in_flight is not None:
            ordered.append(self._in_flight)
        return " ".join(text for _, text in ordered if text).strip()


class WhisperServer(Protocol):
    # How long committing may wait for the server's final transcript before typing
    # the last partial instead. Zero for servers whose final arrives too late to wait on.
    final_wait_s: float

    def stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[TranscriptEvent]: ...


class WhisperSession:
    def __init__(self, server: WhisperServer) -> None:
        self._server = server

    async def run(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[TranscriptEvent]:
        async for event in self._server.stream(audio_chunks):
            yield event


class WyomingServer:
    """Production WhisperServer: speaks Wyoming to a remote faster-whisper instance."""

    final_wait_s = 0.0

    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port

    async def stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[TranscriptEvent]:
        from wyoming.asr import Transcribe, Transcript
        from wyoming.audio import AudioChunk, AudioStart, AudioStop
        from wyoming.client import AsyncTcpClient

        async with AsyncTcpClient(self._host, self._port) as client:
            await client.write_event(Transcribe(language="en").event())
            await client.write_event(AudioStart(rate=16000, width=2, channels=1).event())

            async def send_audio() -> None:
                try:
                    async for chunk in audio_chunks:
                        await client.write_event(
                            AudioChunk(rate=16000, width=2, channels=1, audio=chunk).event()
                        )
                except Exception as exc:
                    log.info("audio stream ended: %s", exc)
                finally:
                    try:
                        await client.write_event(AudioStop().event())
                    except Exception:
                        pass

            send_task = asyncio.create_task(send_audio())
            try:
                while True:
                    event = await client.read_event()
                    if event is None:
                        break
                    if Transcript.is_type(event.type):
                        t = Transcript.from_event(event)
                        is_final = bool(getattr(t, "is_final", True))
                        yield TranscriptEvent(text=t.text or "", is_final=is_final)
                        if is_final:
                            break
            finally:
                send_task.cancel()
                try:
                    await send_task
                except (asyncio.CancelledError, Exception):
                    pass


class WhisperLiveServer:
    """WhisperServer that streams to a Collabora WhisperLive instance over WebSocket.

    Emits interim TranscriptEvents as segments update, then a final event when
    no new segments arrive for ``QUIET_GAP_SECONDS`` after the audio source EOFs.

    NOTE: WhisperLive's faster_whisper backend disconnects immediately on
    END_OF_AUDIO without flushing, and its STT loop only processes audio when
    >=1s is buffered. We therefore (a) send a few seconds of silence after the
    real audio ends to push the buffer past the threshold, and (b) detect end
    of transcription via a quiet-gap timeout rather than END_OF_AUDIO.
    """

    final_wait_s = 0.0
    SILENCE_PADDING_SECONDS = 1.5
    QUIET_GAP_SECONDS = 0.5  # no text changes for this long after audio EOF → final
    RECV_POLL_SECONDS = 0.15
    NO_SEGMENTS_DEADLINE_SECONDS = 4.0

    def __init__(
        self,
        host: str,
        port: int,
        model: str = "small.en",
        language: str = "en",
        use_vad: bool = True,
        initial_prompt: str | None = None,
        hotwords: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._model = model
        self._language = language
        self._use_vad = use_vad
        self._initial_prompt = initial_prompt or None
        self._hotwords = hotwords or None

    async def stream(
        self, audio_chunks: AsyncIterator[bytes]
    ) -> AsyncIterator[TranscriptEvent]:
        import struct

        from websockets.asyncio.client import connect

        uri = f"ws://{self._host}:{self._port}"
        uid = str(uuid.uuid4())

        async with connect(uri, max_size=2**24) as ws:
            # use_vad reaches faster-whisper as vad_filter. Off, silence gets decoded
            # into invented text that completes and therefore gets typed.
            await ws.send(json.dumps({
                "uid": uid,
                "language": self._language,
                "task": "transcribe",
                "model": self._model,
                "use_vad": self._use_vad,
                "send_last_n_segments": 10,
                "initial_prompt": self._initial_prompt,
                "hotwords": self._hotwords,
            }))

            ready = False
            audio_sent_done = asyncio.Event()
            send_task: asyncio.Task[None] | None = None
            silence_chunk = struct.pack(f"<{1600}f", *([0.0] * 1600))  # 100ms

            async def send_audio() -> None:
                try:
                    async for chunk in audio_chunks:
                        n = len(chunk) // 2
                        if n == 0:
                            continue
                        samples = struct.unpack(f"<{n}h", chunk[: n * 2])
                        f32 = struct.pack(f"<{n}f", *(s / 32768.0 for s in samples))
                        await ws.send(f32)
                except Exception as exc:
                    log.info("audio stream ended: %s", exc)
                # Pad with silence to flush WhisperLive's >=1s buffer threshold.
                try:
                    n_silent = int(WhisperLiveServer.SILENCE_PADDING_SECONDS * 10)
                    for _ in range(n_silent):
                        await ws.send(silence_chunk)
                        await asyncio.sleep(0.05)
                except Exception:
                    pass
                audio_sent_done.set()

            loop = asyncio.get_running_loop()
            accumulator = TranscriptAccumulator()
            last_text_change_time = 0.0
            last_text = ""
            audio_done_time: float | None = None

            try:
                while True:
                    try:
                        raw = await asyncio.wait_for(
                            ws.recv(), timeout=WhisperLiveServer.RECV_POLL_SECONDS
                        )
                    except asyncio.TimeoutError:
                        if audio_sent_done.is_set() and audio_done_time is None:
                            audio_done_time = loop.time()
                        # Text has settled → final. We compare against TEXT CHANGES, not
                        # message arrival, because the server keeps re-sending the same
                        # completed segments while idle.
                        if audio_sent_done.is_set() and last_text:
                            if loop.time() - last_text_change_time > WhisperLiveServer.QUIET_GAP_SECONDS:
                                yield TranscriptEvent(text=last_text, is_final=True)
                                break
                        # Audio sent but transcription never produced anything.
                        if audio_done_time is not None and not last_text:
                            if loop.time() - audio_done_time > WhisperLiveServer.NO_SEGMENTS_DEADLINE_SECONDS:
                                log.info("whisperlive: no segments after audio sent; closing")
                                break
                        continue
                    except Exception as exc:
                        log.info("whisperlive socket closed: %s", exc)
                        break

                    if isinstance(raw, bytes):
                        continue
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("uid") != uid:
                        continue

                    if msg.get("message") == "SERVER_READY" and not ready:
                        ready = True
                        send_task = asyncio.create_task(send_audio())
                        continue

                    if msg.get("status") in ("ERROR", "WARNING", "WAIT"):
                        log.warning("whisperlive status: %s", msg)
                        continue

                    segments = msg.get("segments")
                    if segments is None:
                        continue
                    text = accumulator.absorb(segments)
                    if text and text != last_text:
                        last_text = text
                        last_text_change_time = loop.time()
                        yield TranscriptEvent(text=text, is_final=False)
            finally:
                if send_task is not None:
                    send_task.cancel()
                    try:
                        await send_task
                    except (asyncio.CancelledError, Exception):
                        pass


class NemotronServer:
    """WhisperServer for blurt's Nemotron streaming server (server/nemotron/).

    Audio streams in as raw 16 kHz s16le frames and text comes back word by word
    while the user is still talking. When the audio source ends, the server flushes
    its look-ahead and sends a final transcript within ~100 ms, which is why this
    backend, unlike WhisperLive, is worth waiting on at commit time.
    """

    final_wait_s = 0.5

    def __init__(
        self,
        host: str,
        port: int,
        att_context: int = 6,
        hotwords: str = "",
        boost_alpha: float = 2.0,
    ) -> None:
        self._host = host
        self._port = port
        self._att_context = att_context
        self._boost = ",".join(w.strip() for w in hotwords.split(",") if w.strip())
        self._boost_alpha = boost_alpha

    def _url(self) -> str:
        from urllib.parse import urlencode

        query = {"att_context": self._att_context}
        if self._boost:
            query |= {"boost": self._boost, "boost_alpha": self._boost_alpha}
        return f"ws://{self._host}:{self._port}/?{urlencode(query)}"

    async def stream(
        self, audio_chunks: AsyncIterator[bytes]
    ) -> AsyncIterator[TranscriptEvent]:
        from websockets.asyncio.client import connect

        async with connect(self._url(), max_size=2**24) as ws:
            async def send_audio() -> None:
                try:
                    async for chunk in audio_chunks:
                        await ws.send(chunk)
                except Exception as exc:
                    log.info("audio stream ended: %s", exc)
                await ws.send(json.dumps({"type": "end"}))

            send_task = asyncio.create_task(send_audio())
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    kind = msg.get("type")
                    if kind == "error":
                        raise RuntimeError(f"nemotron: {msg.get('text')}")
                    if kind == "partial":
                        yield TranscriptEvent(text=msg.get("text", ""), is_final=False)
                    elif kind == "final":
                        yield TranscriptEvent(text=msg.get("text", ""), is_final=True)
                        return
            finally:
                send_task.cancel()
                try:
                    await send_task
                except (asyncio.CancelledError, Exception):
                    pass
