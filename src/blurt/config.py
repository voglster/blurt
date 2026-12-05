from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class WhisperConfig:
    backend: str = "wyoming"   # "wyoming", "whisperlive", or "nemotron" (see [nemotron])
    host: str = "localhost"
    port: int = 10300
    model: str = "small.en"    # whisperlive only
    # No-op: WhisperLive takes VAD as a server launch flag and ignores this field.
    use_vad: bool = True


@dataclass(frozen=True)
class NemotronConfig:
    """blurt's Nemotron streaming server (server/nemotron/). Boosts `[stt] hotwords`."""
    host: str = "localhost"
    port: int = 9201
    # Look-ahead in 80 ms frames: 0, 1, 6, 13 = 80 ms, 160 ms, 560 ms, 1.12 s.
    # More look-ahead punctuates better; less makes live text trail speech less.
    att_context: int = 6
    boost_alpha: float = 2.0


@dataclass(frozen=True)
class SttConfig:
    initial_prompt: str = ""
    hotwords: str = ""


@dataclass(frozen=True)
class CleanupConfig:
    enabled: bool = True
    host: str = "localhost"
    port: int = 11434
    model: str = "qwen2.5:1.5b"
    timeout_ms: int = 500


@dataclass(frozen=True)
class HotkeyConfig:
    keycode: str = "KEY_CALC"
    device: str = "auto"


@dataclass(frozen=True)
class ActionConfig:
    """A key that hands the transcript to `command` on stdin instead of typing it."""
    keycode: str
    command: str


@dataclass(frozen=True)
class CorrectionsConfig:
    file: str = "~/.config/blurt/corrections.yaml"


@dataclass(frozen=True)
class TrayConfig:
    enabled: bool = True


@dataclass(frozen=True)
class OverlayConfig:
    enabled: bool = True
    position: str = "center"
    width_fraction: float = 0.75
    min_height_px: int = 200
    max_height_fraction: float = 0.33
    opacity: float = 0.85
    font: str = "monospace 22"
    monitor: str = "primary"   # "primary", an output name (e.g. "DP-4"), or "pointer"
    corner_radius: int = 14    # 0 for square corners


@dataclass(frozen=True)
class ClipboardConfig:
    tool: str = "xclip"


@dataclass(frozen=True)
class Config:
    whisper: WhisperConfig = field(default_factory=WhisperConfig)
    nemotron: NemotronConfig = field(default_factory=NemotronConfig)
    stt: SttConfig = field(default_factory=SttConfig)
    cleanup: CleanupConfig = field(default_factory=CleanupConfig)
    hotkeys: tuple[HotkeyConfig, ...] = (HotkeyConfig(),)
    actions: tuple[ActionConfig, ...] = ()
    corrections: CorrectionsConfig = field(default_factory=CorrectionsConfig)
    tray: TrayConfig = field(default_factory=TrayConfig)
    overlay: OverlayConfig = field(default_factory=OverlayConfig)
    clipboard: ClipboardConfig = field(default_factory=ClipboardConfig)

    @property
    def hotkey(self) -> HotkeyConfig:
        """The first binding. Kept so single-hotkey callers still read naturally."""
        return self.hotkeys[0]


DEFAULT_PATH = Path.home() / ".config" / "blurt" / "config.toml"


def _hotkeys(data: dict) -> tuple[HotkeyConfig, ...]:
    """Read `[[hotkeys]]`, falling back to the singular `[hotkey]` table.

    The array form pairs each keycode with its own device, which matters when two
    keyboards use different keys — capability lists are over-declared, so a
    keycode alone cannot identify the device that emits it.
    """
    entries = data.get("hotkeys")
    if isinstance(entries, list) and entries:
        return tuple(HotkeyConfig(**entry) for entry in entries)
    return (HotkeyConfig(**data.get("hotkey", {})),)


def load(path: Path | None = None) -> Config:
    path = path or DEFAULT_PATH
    if not path.exists():
        return Config()
    with path.open("rb") as f:
        data = tomllib.load(f)
    return Config(
        whisper=WhisperConfig(**data.get("whisper", {})),
        nemotron=NemotronConfig(**data.get("nemotron", {})),
        stt=SttConfig(**data.get("stt", {})),
        cleanup=CleanupConfig(**data.get("cleanup", {})),
        hotkeys=_hotkeys(data),
        actions=tuple(ActionConfig(**entry) for entry in data.get("actions", [])),
        corrections=CorrectionsConfig(**data.get("corrections", {})),
        tray=TrayConfig(**data.get("tray", {})),
        overlay=OverlayConfig(**data.get("overlay", {})),
        clipboard=ClipboardConfig(**data.get("clipboard", {})),
    )
