from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import re
import shlex
import signal
import subprocess
from collections.abc import AsyncIterator
from enum import Enum
from pathlib import Path

from blurt import clipboard
from blurt.audio import AudioCapture
from blurt.cleanup_client import CleanupClient
from blurt.config import load as load_config
from blurt.corrections import load as load_corrections
from blurt.hotkey import ActionEvent, Event, HotkeyListener, KeyEvent
from blurt.injector import make_typer
from blurt.mic_check import MicMonitor, MicProblem
from blurt.overlay import Overlay, OverlayConfig
from blurt.session import is_wayland
from blurt.tray import Tray, TrayState
from blurt.watchdog import Watchdog
from blurt.whisper_client import (
    NemotronServer,
    WhisperLiveServer,
    WhisperSession,
    WyomingServer,
)

log = logging.getLogger(__name__)

# Starting a session is a handful of local calls; it finishes in milliseconds or
# it is stuck on something that will never finish.
_SESSION_START_TIMEOUT_S = 5.0

# Distinct from any exit we choose deliberately, so `Restart=on-failure` brings
# the daemon back and the journal says why.
_WEDGED_EXIT_CODE = 70


def _notify(summary: str, body: str) -> None:
    try:
        subprocess.run(
            ["notify-send", "-a", "blurt", summary, body],
            check=False, timeout=1.0,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        log.warning("notify-send unavailable")


def _default_mic_name() -> str:
    try:
        out = subprocess.run(
            ["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"],
            capture_output=True, text=True, timeout=1.0,
        ).stdout
    except (FileNotFoundError, subprocess.SubprocessError):
        return "the mic"
    match = re.search(r'node\.description = "([^"]+)"', out)
    return match.group(1) if match else "the mic"


def _mic_warning(problem: MicProblem) -> str:
    mic = _default_mic_name()
    return {
        MicProblem.SILENT: f"Mic problem: no sound from {mic}. Muted or unplugged?",
        MicProblem.QUIET: f"Mic problem: {mic} is very quiet. Turn the gain up or move closer.",
        MicProblem.CLIPPING: f"Mic problem: {mic} is clipping. Turn the gain down.",
    }[problem]


class State(Enum):
    IDLE = "idle"
    RECORDING = "recording"
    FINALIZING = "finalizing"


class Outcome(Enum):
    COMMIT = "commit"
    COPY = "copy"
    CANCEL = "cancel"
    ACTION = "action"


def _xdotool_get_active_window() -> int | None:
    try:
        out = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True, text=True, check=True, timeout=1.0,
        )
        return int(out.stdout.strip())
    except (subprocess.SubprocessError, ValueError) as exc:
        log.warning("getactivewindow failed: %s", exc)
        return None


class Daemon:
    def __init__(self) -> None:
        self._cfg = load_config()
        self._corrections = load_corrections(Path(self._cfg.corrections.file).expanduser())
        self._cleanup = CleanupClient(
            base_url=f"http://{self._cfg.cleanup.host}:{self._cfg.cleanup.port}",
            model=self._cfg.cleanup.model,
            timeout_ms=self._cfg.cleanup.timeout_ms,
            vocabulary=self._cfg.stt.hotwords,
        )
        if self._cfg.whisper.backend == "nemotron":
            self._whisper_server = NemotronServer(
                host=self._cfg.nemotron.host,
                port=self._cfg.nemotron.port,
                att_context=self._cfg.nemotron.att_context,
                hotwords=self._cfg.stt.hotwords,
                boost_alpha=self._cfg.nemotron.boost_alpha,
            )
        elif self._cfg.whisper.backend == "whisperlive":
            self._whisper_server = WhisperLiveServer(
                host=self._cfg.whisper.host,
                port=self._cfg.whisper.port,
                model=self._cfg.whisper.model,
                use_vad=self._cfg.whisper.use_vad,
                initial_prompt=self._cfg.stt.initial_prompt,
                hotwords=self._cfg.stt.hotwords,
            )
        else:
            self._whisper_server = WyomingServer(
                host=self._cfg.whisper.host,
                port=self._cfg.whisper.port,
            )
        self._hotkey = HotkeyListener(bindings=self._cfg.hotkeys, actions=self._cfg.actions)
        self._overlay = Overlay(OverlayConfig(
            enabled=self._cfg.overlay.enabled,
            position=self._cfg.overlay.position,
            width_fraction=self._cfg.overlay.width_fraction,
            min_height_px=self._cfg.overlay.min_height_px,
            max_height_fraction=self._cfg.overlay.max_height_fraction,
            opacity=self._cfg.overlay.opacity,
            font=self._cfg.overlay.font,
            monitor=self._cfg.overlay.monitor,
            corner_radius=self._cfg.overlay.corner_radius,
        ))
        self._tray = (
            Tray(
                on_quit=self._request_stop,
                on_copy_last=self._on_copy_last,
                on_toggle_pause=self._on_toggle_pause,
            )
            if self._cfg.tray.enabled else None
        )
        self._type_at_window = make_typer()
        self._clipboard_copy = clipboard.make_copy()
        # Wayland has no global window activation, so there's nothing to
        # capture or restore — the overlay (hidden before we type) returns
        # focus to the previously-focused app on its own.
        self._get_active_window = (
            (lambda: None) if is_wayland() else _xdotool_get_active_window
        )
        self._notify_error = lambda msg: _notify("blurt: whisper error", msg)

        self._state = State.IDLE
        self._session_task: asyncio.Task[None] | None = None
        self._audio: AudioCapture | None = None
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._target_window: int | None = None
        self._last_text: str = ""
        self._current_text: str = ""
        self._paused: bool = False
        self._outcome: Outcome | None = None
        self._action_tasks: set[asyncio.Task[None]] = set()
        self._session_error: Exception | None = None
        self._watchdog = Watchdog(
            timeout_s=_SESSION_START_TIMEOUT_S, on_wedge=self._on_wedge
        )

    # --- callbacks (may be invoked from tray thread) ---

    def _request_stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._stop_event.set)
        else:
            self._stop_event.set()

    def _on_copy_last(self) -> None:
        if self._last_text:
            self._clipboard_copy(self._last_text)

    def _on_toggle_pause(self) -> None:
        self._paused = not self._paused
        self._hotkey.set_paused(self._paused)
        if self._tray is not None:
            self._tray.set_paused(self._paused)

    def _set_tray(self, state: State) -> None:
        if self._tray is None:
            return
        mapping = {
            State.IDLE: TrayState.IDLE,
            State.RECORDING: TrayState.RECORDING,
            State.FINALIZING: TrayState.PROCESSING,
        }
        self._tray.set_state(mapping[state])

    # --- session ---

    def _on_wedge(self, label: str) -> None:
        """Last resort when the event loop is stuck on a lock.

        Nothing can safely unblock the stuck thread, and a graceful shutdown
        would have to wait on it, so dump every thread's stack for diagnosis and
        let systemd start a daemon that works.
        """
        log.error("wedged in %s — dumping thread stacks and exiting to restart", label)
        faulthandler.dump_traceback(all_threads=True)
        _notify("blurt wedged", f"stuck in {label}; restarting")
        os._exit(_WEDGED_EXIT_CODE)

    async def _start_session(self) -> None:
        log.info("session start")
        # Everything up to the device grab is synchronous UI work on the event
        # loop thread. It has no business blocking, but it talks to the tray, Tk
        # and X — so if it ever does, nothing else in the process can notice.
        with self._watchdog.guard("start-session"):
            self._state = State.RECORDING
            self._set_tray(self._state)
            self._target_window = self._get_active_window()
            self._current_text = ""
            self._session_error = None
            self._outcome = None
            self._overlay.show(target_window=self._target_window)
            self._overlay.set_text("")
            self._hotkey.set_recording(True)
        self._audio = AudioCapture()
        await self._audio.start()
        self._session_task = asyncio.create_task(self._run_session())

    async def _run_session(self) -> None:
        assert self._audio is not None
        session = WhisperSession(server=self._whisper_server)
        try:
            async for event in session.run(self._watch_mic(self._audio.chunks())):
                self._current_text = event.text
                self._overlay.set_text(event.text)
                if event.is_final:
                    break
        except Exception as exc:
            log.warning("session error: %s", exc)
            self._session_error = exc
            asyncio.get_event_loop().call_soon(
                lambda: asyncio.create_task(self._auto_finalize_on_error())
            )

    async def _watch_mic(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Pass audio through to the STT server, flagging a mic that can't be
        dictated through on the overlay while the user is still talking."""
        monitor = MicMonitor()
        shown: MicProblem | None = None
        async for chunk in chunks:
            problem = monitor.feed(chunk)
            if problem is not shown:
                shown = problem
                log.info("mic check: %s", problem.value if problem else "ok")
                self._overlay.set_warning(None if problem is None else _mic_warning(problem))
            yield chunk

    async def _auto_finalize_on_error(self) -> None:
        """Triggered when _run_session errors. Releases the device grab and
        hides the overlay so the user isn't locked out."""
        if self._state == State.RECORDING:
            await self._finalize(Outcome.CANCEL)

    def _dispatch_action(self, command: str, text: str) -> None:
        """Hand `text` to `command` on stdin without waiting for it.

        A sink may take seconds (a network round-trip); _finalize still holds the
        keyboard grab, so the child runs as a task and the grab is released on
        the normal schedule."""
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            self._notify_error(f"action command {command!r} is unparsable: {exc}")
            return
        if not argv:
            self._notify_error(f"action command is empty: {command!r}")
            return
        # asyncio keeps only a weak reference to a running task; drop ours and
        # the sink can be collected mid-flight.
        task = asyncio.create_task(self._feed_action(argv, text))
        self._action_tasks.add(task)
        task.add_done_callback(self._action_tasks.discard)

    async def _feed_action(self, argv: list[str], text: str) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._notify_error(f"action {argv[0]!r} failed to start: {exc}")
            return
        try:
            await proc.communicate(text.encode())
        except OSError as exc:
            log.warning("action %r failed while writing transcript: %s", argv[0], exc)

    async def _finalize(
        self, outcome: Outcome, with_return: bool = False, command: str | None = None
    ) -> None:
        """Terminal transition out of RECORDING. Always returns daemon to IDLE.

        Fast-path: snapshot whatever the overlay was showing and act on that
        immediately. We do NOT wait for WhisperLive's "official final" — the
        user already accepted the displayed text by pressing commit.

        `with_return` appends an Enter keystroke after typing, used when the
        user committed via Enter (matches "Enter = submit" expectation).
        """
        import time as _time
        t0 = _time.monotonic()
        def _ms(label: str) -> None:
            log.info("finalize step %s @ +%dms", label, int((_time.monotonic() - t0) * 1000))

        log.info("finalize outcome=%s", outcome)
        self._state = State.FINALIZING
        self._set_tray(self._state)

        # Stopping the audio ends the stream, which is what lets a streaming
        # backend flush its look-ahead and send the final transcript.
        if self._audio is not None:
            await self._audio.stop()
            self._audio = None
        _ms("audio-stopped")
        if outcome != Outcome.CANCEL:
            await self._await_final_transcript()
            _ms("final-awaited")

        # What the overlay shows now is what the user committed to.
        text = self._current_text

        if self._session_task is not None and not self._session_task.done():
            self._session_task.cancel()
        self._session_task = None
        _ms("session-task-cancelled")

        if self._session_error is not None:
            self._notify_error(str(self._session_error))
            self._session_error = None

        # Cleanup + corrections apply to every outcome that consumes the text
        # (not CANCEL) — an action sink gets what a human would have seen.
        if outcome in (Outcome.COMMIT, Outcome.COPY, Outcome.ACTION) and text:
            if self._cfg.cleanup.enabled:
                cleaned = await self._cleanup.cleanup(text)
                if cleaned:
                    text = cleaned
            text = self._corrections.apply(text)
        _ms("text-processed")

        self._overlay.hide()
        _ms("overlay-hide-issued")

        # Type FIRST, ungrab AFTER. If the user is still holding Enter (or any
        # other recording-mode key) when we'd otherwise have ungrabbed, the
        # release event would leak to the focused app — e.g. terminal sees an
        # Enter right after the typed text. Holding the grab through the type
        # call ensures any lingering events are absorbed.
        if outcome == Outcome.COMMIT:
            self._type_at_window(self._target_window, text, append_return=with_return)
            _ms("typed")
        elif outcome == Outcome.COPY:
            self._clipboard_copy(text)
            _ms("clipboard-copied")
        elif outcome == Outcome.ACTION and command is not None:
            # Nothing is typed: the sink, not the focused window, is the target.
            self._dispatch_action(command, text)
            _ms("action-dispatched")
        # CANCEL: do nothing.

        self._hotkey.set_recording(False)
        _ms("hotkey-ungrabbed")

        self._last_text = text
        self._state = State.IDLE
        self._set_tray(self._state)
        self._target_window = None
        _ms("done")

    async def _await_final_transcript(self) -> None:
        """Give the backend up to `final_wait_s` to replace the trailing partial
        with its final transcript; on timeout the last partial stands."""
        wait_s = self._whisper_server.final_wait_s
        task = self._session_task
        if wait_s <= 0 or task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        except asyncio.TimeoutError:
            log.info("final transcript not back within %.0fms; using last partial", wait_s * 1000)
        except Exception:
            pass

    async def _handle_key(self, ke: Event) -> None:
        if self._state == State.IDLE:
            if ke == KeyEvent.TOGGLE:
                await self._start_session()
            return

        if self._state == State.RECORDING:
            if ke == KeyEvent.TOGGLE:
                await self._finalize(Outcome.COMMIT, with_return=False)
            elif ke == KeyEvent.COMMIT:
                await self._finalize(Outcome.COMMIT, with_return=True)
            elif ke == KeyEvent.COPY:
                await self._finalize(Outcome.COPY)
            elif ke == KeyEvent.CANCEL:
                await self._finalize(Outcome.CANCEL)
            elif isinstance(ke, ActionEvent):
                await self._finalize(Outcome.ACTION, command=ke.command)
            return

        log.info("key %s ignored in state=%s", ke, self._state)

    # --- main loop ---

    async def run(self) -> int:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        # `kill -USR1 $(systemctl --user show -p MainPID --value blurt)` prints
        # every thread's Python stack to the journal — the one thing that turns
        # "it's frozen" into an answer without needing to attach a debugger.
        faulthandler.enable()
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)
        self._watchdog.start()
        log.info(
            "session: wayland=%s, input backend=%s",
            is_wayland(),
            type(self._type_at_window).__name__,
        )
        self._overlay.start()
        if self._tray is not None:
            self._tray.start()
        self._set_tray(self._state)

        self._loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._loop.add_signal_handler(sig, self._request_stop)

        events = self._hotkey.events()
        try:
            while not self._stop_event.is_set():
                next_event = asyncio.create_task(events.__anext__())
                stop_task = asyncio.create_task(self._stop_event.wait())
                done, pending = await asyncio.wait(
                    {next_event, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if stop_task in done:
                    break
                try:
                    ke = next_event.result()
                except StopAsyncIteration:
                    break
                await self._handle_key(ke)
        finally:
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
                try:
                    await self._session_task
                except (asyncio.CancelledError, Exception):
                    pass
            self._hotkey.set_recording(False)
            if self._audio is not None:
                await self._audio.stop()
            await self._cleanup.aclose()
            self._overlay.stop()
            if self._tray is not None:
                self._tray.stop()
            self._watchdog.stop()
        return 0


def run() -> int:
    return asyncio.run(Daemon().run())
