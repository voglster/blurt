from array import array

from blurt.mic_check import MicMonitor, MicProblem

RATE = 16000


def chunk(amplitude: int, clipped: int = 0, n: int = 1600) -> bytes:
    """100 ms of a square-ish wave at `amplitude`, with `clipped` full-scale samples."""
    samples = [amplitude if i % 2 else -amplitude for i in range(n)]
    for i in range(clipped):
        samples[i] = 32767
    return array("h", samples).tobytes()


def feed(monitor: MicMonitor, c: bytes, seconds: float) -> MicProblem | None:
    problem = None
    for _ in range(int(seconds * 10)):
        problem = monitor.feed(c)
    return problem


def dbfs(level: float) -> int:
    return int(32768 * 10 ** (level / 20))


def test_healthy_speech_raises_nothing() -> None:
    assert feed(MicMonitor(), chunk(dbfs(-16)), 6) is None


def test_no_warning_in_the_first_second_even_in_silence() -> None:
    assert feed(MicMonitor(), chunk(0), 1.2) is None


def test_silence_is_flagged_within_two_seconds() -> None:
    assert feed(MicMonitor(), chunk(0), 1.7) is MicProblem.SILENT


def test_a_soft_start_is_not_called_too_quiet_early() -> None:
    assert feed(MicMonitor(), chunk(dbfs(-48)), 3.5) is None


def test_a_voice_that_never_gets_loud_is_too_quiet() -> None:
    assert feed(MicMonitor(), chunk(dbfs(-48)), 4.5) is MicProblem.QUIET


def test_speaking_up_clears_a_quiet_warning() -> None:
    m = MicMonitor()
    assert feed(m, chunk(0), 4.5) is MicProblem.SILENT
    assert feed(m, chunk(dbfs(-18)), 0.3) is None


def test_sustained_clipping_warns_at_once_and_stays() -> None:
    m = MicMonitor()
    assert feed(m, chunk(dbfs(-6), clipped=10), 0.7) is MicProblem.CLIPPING
    assert feed(m, chunk(dbfs(-20)), 2) is MicProblem.CLIPPING


def test_an_isolated_pop_is_not_clipping() -> None:
    m = MicMonitor()
    m.feed(chunk(dbfs(-16), clipped=1))
    assert feed(m, chunk(dbfs(-16)), 5) is None


def test_the_click_pw_cat_records_at_startup_does_not_hide_a_dead_mic() -> None:
    m = MicMonitor()
    m.feed(chunk(0, clipped=1))
    assert feed(m, chunk(0), 4.5) is MicProblem.SILENT


def test_a_few_loud_clicks_do_not_count_as_a_voice() -> None:
    m = MicMonitor()
    feed(m, chunk(0), 1)
    m.feed(chunk(0, clipped=1))
    assert feed(m, chunk(0), 3.5) is MicProblem.SILENT
