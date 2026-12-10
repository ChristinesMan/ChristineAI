"""
Continuous ALSA playback for Broca, built on pyalsaaudio.

WHY THIS EXISTS
---------------
Christine's speaker chain is Pi -> HiFiBerry DAC (PCM5102A) -> amp. Two things
make that chain click:

1. Stopping and starting the PCM stream. When the stream stops, the I2S clock
   stops, and when it starts again the DAC/amp make a small but audible click
   (only when standing near her - which is exactly when you notice breathing).
2. Letting the buffer underrun. pyalsaaudio's PCM.write() returns -EPIPE (-32)
   on the first write after an underrun, and THAT CHUNK IS DISCARDED while the
   stream is re-prepared. So an underrun is a dropped chunk plus a stream
   restart, i.e. a click and a glitch. See
   https://larsimmisch.github.io/pyalsaaudio/libalsaaudio.html

THE DESIGN
----------
One writer thread owns the PCM and writes forever, one period at a time:
real audio when a sound is playing, silence otherwise. The stream is never
stopped, never drained, never re-opened between sounds, so there is no clock
transient. write() blocks until the hardware has room, so the writer thread
IS the audio clock; nothing else needs to pace it.

Everything else (the shuttlecraft control loop, wav decoding, volume scaling,
pipe polling) happens on other threads and can be as slow as it likes as long
as it never touches the PCM. The only things that can cause an underrun are the
writer thread being starved of CPU or the GIL, so:

- the buffer is several periods deep (default 4 x 1024 frames = 93 ms),
- the writer thread asks for SCHED_FIFO (falls back quietly if not permitted),
- the writer thread does almost nothing per period (slice + write).

Silence is written as zeros by default. The PCM5102A auto-mutes after ~1024
consecutive zero samples and un-mutes when data resumes; that ramp is normally
inaudible, but `silence_dither_lsb` is there if it ever is not: it fills the
gaps with +/- N LSB of noise so the DAC never sees digital zero.

This module imports no Christine code and no hardware libraries at import time
(pyalsaaudio is imported lazily), so it can be exercised off-Pi with a fake PCM.
"""

import array
import audioop
import logging
import os
import random
import threading
import time

LOG = logging.getLogger("alsa_player")

SAMPLE_WIDTH = 2  # S16_LE
CHANNELS = 1


def convert_to_pcm16_mono(frames: bytes, sampwidth: int, channels: int, rate: int, target_rate: int) -> bytes:
    """Convert raw wav frames to mono signed 16-bit at target_rate.

    The old PyAudio path assumed every wav was already 44.1 kHz mono 16-bit and
    fed the bytes straight through, so anything else played at the wrong speed
    or pitch. Normalising here makes that impossible. For the normal case
    (already in the right format) this is a no-op that returns the same bytes.
    """

    if sampwidth != SAMPLE_WIDTH:
        frames = audioop.lin2lin(frames, sampwidth, SAMPLE_WIDTH)

    if channels == 2:
        frames = audioop.tomono(frames, SAMPLE_WIDTH, 0.5, 0.5)
    elif channels != 1:
        raise ValueError(f"unsupported channel count: {channels}")

    if rate != target_rate:
        frames, _ = audioop.ratecv(frames, SAMPLE_WIDTH, 1, rate, target_rate, None)

    # whole frames only
    if len(frames) % SAMPLE_WIDTH:
        frames = frames[:-1]

    return frames


class ContinuousPlayer:
    """Owns one ALSA PCM and keeps it fed with a gap-free stream forever."""

    def __init__(
        self,
        device: str,
        rate: int = 44100,
        period_frames: int = 1024,
        periods: int = 4,
        silence_dither_lsb: int = 0,
        realtime_priority: int = 20,
        pcm_factory=None,
        logger=None,
    ):
        self.device = device
        self.rate = rate
        self.period_frames = period_frames
        self.periods = periods
        self.period_bytes = period_frames * SAMPLE_WIDTH * CHANNELS
        self.realtime_priority = realtime_priority
        self._pcm_factory = pcm_factory
        self.log = logger or LOG

        # seconds of audio that can be queued inside ALSA ahead of "now". A
        # sound handed to play() starts at worst this long from now, and ends
        # this long after the last chunk is written.
        self.buffer_seconds = (period_frames * periods) / rate

        self._lock = threading.Lock()
        self._current = None          # memoryview of the sound being played, or None
        self._offset = 0
        self._sound_id = 0            # bumped for every play(), so finished is per-sound
        self._finished_id = 0         # id of the last sound fully handed to ALSA
        self._fade_out = False        # stop() asked for a short fade instead of a hard cut
        self._finished = threading.Event()
        self._finished.set()

        self._closing = threading.Event()
        self._thread = None
        self._pcm = None
        self.writer_alive = False

        # counters, for logs and tests
        self.xruns = 0
        self.reopens = 0
        self.periods_written = 0
        self.silence_periods_written = 0

        self._silence = b"\x00" * self.period_bytes
        self._dither = self._make_dither(silence_dither_lsb)
        self._dither_pos = 0

    # ---- setup -----------------------------------------------------------

    def _make_dither(self, lsb: int):
        """One second of triangular-PDF noise at +/- lsb, as whole periods."""
        if lsb <= 0:
            return None
        rng = random.Random()
        n = self.period_frames * (self.rate // self.period_frames or 1)
        samples = array.array("h", (rng.randint(-lsb, lsb) + rng.randint(-lsb, lsb) for _ in range(n)))
        raw = samples.tobytes()
        return [raw[i:i + self.period_bytes] for i in range(0, len(raw) - self.period_bytes + 1, self.period_bytes)]

    def _open_pcm(self):
        if self._pcm_factory is not None:
            return self._pcm_factory()
        import alsaaudio  # lazy: not installed everywhere

        return alsaaudio.PCM(
            type=alsaaudio.PCM_PLAYBACK,
            mode=alsaaudio.PCM_NORMAL,
            device=self.device,
            channels=CHANNELS,
            rate=self.rate,
            format=alsaaudio.PCM_FORMAT_S16_LE,
            periodsize=self.period_frames,
            periods=self.periods,
        )

    def start(self):
        """Open the device and start the writer. Raises if the device can't be opened."""
        self._pcm = self._open_pcm()
        self._thread = threading.Thread(target=self._writer_main, name="AlsaWriter", daemon=True)
        self.writer_alive = True
        self._thread.start()

    def close(self):
        self._closing.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            if self._pcm is not None:
                self._pcm.close()
        except Exception:  # pylint: disable=broad-except
            pass

    # ---- control API (called from the shuttlecraft control thread) -------

    def play(self, pcm_bytes: bytes) -> float:
        """Start playing mono s16 samples at self.rate, replacing anything playing.
        Returns the sound's duration in seconds."""
        if len(pcm_bytes) % SAMPLE_WIDTH:
            pcm_bytes = pcm_bytes[:-1]
        with self._lock:
            self._sound_id += 1
            self._current = memoryview(pcm_bytes)
            self._offset = 0
            self._fade_out = False
            if len(pcm_bytes) == 0:
                self._current = None
                self._finished_id = self._sound_id
                self._finished.set()
            else:
                self._finished.clear()
        return len(pcm_bytes) / (SAMPLE_WIDTH * self.rate)

    def is_playing(self) -> bool:
        with self._lock:
            return self._current is not None

    def stop(self):
        """Interrupt the current sound. It fades to silence over the next period
        rather than being cut mid-wave (a hard cut is itself a click). The stream
        keeps running. Returns True if something was playing."""
        with self._lock:
            if self._current is None:
                return False
            self._fade_out = True
            return True

    def wait(self, timeout: float) -> bool:
        """Block up to `timeout` seconds for the current sound to be fully handed
        to ALSA. True when finished (or nothing playing). Also returns True if the
        writer died, so a dead audio device cannot wedge the caller forever -
        check `writer_alive` to tell the difference."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if self._finished.wait(timeout=min(0.05, max(0.0, remaining))):
                return True
            if not self.writer_alive:
                return True
            if remaining <= 0:
                return False

    # ---- writer thread ---------------------------------------------------

    def _next_chunk(self) -> bytes:
        """Produce exactly one period of audio. Called only by the writer thread."""
        with self._lock:
            cur = self._current
            if cur is None:
                return self._silence_chunk()

            start = self._offset
            end = min(start + self.period_bytes, len(cur))
            chunk = bytes(cur[start:end])
            self._offset = end

            fading = self._fade_out
            done = fading or end >= len(cur)

            if done:
                self._current = None
                self._fade_out = False
                self._finished_id = self._sound_id
                self._finished.set()

        if fading:
            chunk = self._fade_to_zero(chunk)

        if len(chunk) < self.period_bytes:
            # Short tail of a sound: top the period up with silence so we always
            # write a whole period (and so the next sound starts on a boundary).
            chunk += self._silence_chunk()[: self.period_bytes - len(chunk)]

        return chunk

    def _silence_chunk(self) -> bytes:
        self.silence_periods_written += 1
        if self._dither is None:
            return self._silence
        chunk = self._dither[self._dither_pos]
        self._dither_pos = (self._dither_pos + 1) % len(self._dither)
        return chunk

    @staticmethod
    def _fade_to_zero(chunk: bytes) -> bytes:
        """Linear ramp to zero across the chunk, so an interruption does not click."""
        n = len(chunk) // SAMPLE_WIDTH
        if n < 2:
            return b"\x00" * len(chunk)
        steps = 16
        seg = max(1, n // steps)
        out = bytearray()
        for i in range(steps):
            a = i * seg
            b = n if i == steps - 1 else (i + 1) * seg
            factor = 1.0 - (i + 0.5) / steps
            out += audioop.mul(chunk[a * SAMPLE_WIDTH:b * SAMPLE_WIDTH], SAMPLE_WIDTH, factor)
        return bytes(out)

    def _try_realtime(self):
        if not self.realtime_priority:
            return
        try:
            # pid 0 = the calling thread on Linux, so only the writer is promoted
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(self.realtime_priority))
            self.log.info("AlsaWriter running SCHED_FIFO priority %s", self.realtime_priority)
        except (PermissionError, OSError, AttributeError) as ex:
            self.log.warning("AlsaWriter could not get realtime priority (%s); continuing without", ex)

    def _writer_main(self):
        self._try_realtime()
        chunk = None
        consecutive_failures = 0

        try:
            while not self._closing.is_set():
                if chunk is None:
                    chunk = self._next_chunk()

                try:
                    written = self._pcm.write(chunk)
                except Exception as ex:  # pylint: disable=broad-except
                    consecutive_failures += 1
                    self.log.error("PCM write raised %s: %s", type(ex).__name__, ex)
                    if not self._reopen(consecutive_failures):
                        return
                    continue  # retry the same chunk on the new PCM

                if written is not None and written < 0:
                    # -EPIPE (-32) = underrun. ALSA already re-prepared the stream
                    # but threw this chunk away; write it again so no audio is lost.
                    self.xruns += 1
                    self.log.warning("ALSA underrun (write returned %s), xrun #%s - retrying chunk", written, self.xruns)
                    consecutive_failures += 1
                    if consecutive_failures >= 50:
                        if not self._reopen(consecutive_failures):
                            return
                    continue

                consecutive_failures = 0
                self.periods_written += 1
                chunk = None
        finally:
            self.writer_alive = False
            self._finished.set()  # release anyone blocked in wait()

    def _reopen(self, attempt: int) -> bool:
        """Last-ditch recovery: reopen the PCM. Gives up (writer dies) after a few tries."""
        if attempt > 5 or self._closing.is_set():
            self.log.error("Giving up on audio device %s after %s failures", self.device, attempt)
            return False
        time.sleep(0.2 * attempt)
        try:
            try:
                self._pcm.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self._pcm = self._open_pcm()
            self.reopens += 1
            self.log.warning("Reopened audio device %s (reopen #%s)", self.device, self.reopens)
            return True
        except Exception as ex:  # pylint: disable=broad-except
            self.log.error("Reopen failed: %s", ex)
            return True  # stay alive; the next loop iteration will fail and call us again
