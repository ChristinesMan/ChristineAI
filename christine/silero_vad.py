"""
Thin Silero VAD wrapper (https://github.com/snakers4/silero-vad).

Runs the official ONNX model directly through onnxruntime. We deliberately do
NOT use the `silero-vad` pip package: it imports torch, which is far too heavy
for a Pi 3B+ with 1 GB of RAM. The ONNX file is ~2.3 MB and onnxruntime is a
~15 MB wheel.

Model contract (v5/v6, 16 kHz):
  * input chunk is exactly 512 samples (32 ms) -- the same size as one of
    Wernicke's blocks, so no re-framing is needed
  * the model wants the last 64 samples of the previous chunk prepended
    ("context"), so the tensor it sees is (1, 576)
  * recurrent state is a (2, 1, 128) float32 array carried between calls
  * output is a single speech probability in [0, 1]

Unlike webrtcvad this gives a real probability per block, so the collector
does not need an EMA to turn binary votes into a probability.
"""

import os

import numpy as np

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 512
CONTEXT_SAMPLES = 64

DEFAULT_MODEL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "models", "silero_vad.onnx"
)


class SileroVAD:
    """Stateful per-block speech probability. One instance per audio stream."""

    def __init__(self, model_path=None, threads=1):
        import onnxruntime as ort

        model_path = model_path or DEFAULT_MODEL_PATH
        if not os.path.isfile(model_path):
            raise FileNotFoundError(
                f"Silero VAD model not found at {model_path}. "
                "Download silero_vad.onnx from "
                "https://github.com/snakers4/silero-vad/tree/master/src/silero_vad/data"
            )

        opts = ort.SessionOptions()
        # Keep it off the other cores: the Pi is also running audio output,
        # the LLM client and the web UI.
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(
            model_path, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self):
        """Clear recurrent state and context (call between unrelated audio)."""
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, CONTEXT_SAMPLES), dtype=np.float32)

    def process(self, block):
        """Return speech probability for one 512-sample 16-bit mono block.

        `block` is raw little-endian int16 bytes (1024 bytes). Short blocks are
        zero-padded; long ones are truncated, so the model never sees a shape
        it wasn't trained on.
        """
        samples = np.frombuffer(block, dtype=np.int16)
        if samples.shape[0] < CHUNK_SAMPLES:
            samples = np.pad(samples, (0, CHUNK_SAMPLES - samples.shape[0]))
        elif samples.shape[0] > CHUNK_SAMPLES:
            samples = samples[:CHUNK_SAMPLES]

        x = (samples.astype(np.float32) / 32768.0).reshape(1, -1)
        x = np.concatenate([self._context, x], axis=1)

        out, self._state = self.session.run(
            None, {"input": x, "state": self._state, "sr": self._sr}
        )
        self._context = x[:, -CONTEXT_SAMPLES:]
        return float(out[0][0])
