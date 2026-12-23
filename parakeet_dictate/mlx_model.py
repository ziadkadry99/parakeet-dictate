"""Parakeet TDT on MLX (Apple Silicon), tuned for short dictations.

parakeet-mlx provides the model and the encoder. These things are done differently here:

  - the decoder runs on the CPU with numpy. It's a tiny network called once per token, and
    parakeet-mlx waits for the GPU several times per call, which took longer than the encoder
    on long dictations. Same weights and decoding rule, so the same text.
  - the encoder is evaluated a few layers at a time, so a speculative run (live.py) can be
    abandoned halfway.
  - the encoder's weights are 8-bit. On 600 LibriSpeech clips that changed 7 of 11,000 words and
    left the error rate the same (2.5%), with 45% less memory for the model.
  - nothing else large stays in memory, because macOS swaps big idle apps out: see _load().
"""

import json
from types import SimpleNamespace

import mlx.core as mx
import mlx.nn as nn
import numpy as np
from huggingface_hub import hf_hub_download
from mlx.utils import tree_flatten
from parakeet_mlx import audio as parakeet_audio
from parakeet_mlx import tokenizer
from parakeet_mlx.audio import get_logmel
from parakeet_mlx.utils import from_config

LAYERS_PER_EVAL = 6  # cancel is noticed this often (24 layers in total)

# MLX keeps freed buffers for reuse, without a limit by default: the app grew to over 4 GB.
CACHE_LIMIT = 32 << 20  # a larger one was no faster
POSITIONS = 512  # encoder frames (~40 s) to precompute positions for; grows when needed


class Cancelled(Exception):
    pass


class MlxParakeet:
    def __init__(self, model_id: str):
        model = _load(model_id)
        self._decoder = GreedyDecoder(model)
        # Not the whole model: the decoder has its own copy of the other weights.
        self._mel_config = model.preprocessor_config
        self._encoder = model.encoder
        self._joint_enc = model.joint.enc

    def __call__(self, audio: np.ndarray, cancelled=lambda: False) -> str:
        """Transcribe 16 kHz float32 audio. Raises Cancelled soon after cancelled() turns true."""
        # Mel features must be computed in float32 (same as parakeet's own load_audio path).
        mel = get_logmel(mx.array(audio, dtype=mx.float32), self._mel_config)
        features = self._encode(mel, cancelled)
        return self._decoder(np.array(features[0]), cancelled).strip()

    def _encode(self, mel: mx.array, cancelled) -> mx.array:
        encoder = self._encoder  # what its own __call__ does, for one unpadded recording
        x, _ = encoder.pre_encode(mel, mx.array([mel.shape[1]]))
        x, pos_emb = encoder.pos_enc(x)
        for i, layer in enumerate(encoder.layers):
            if i % LAYERS_PER_EVAL == 0:
                if cancelled():
                    raise Cancelled
                mx.eval(x)
            x = layer(x, pos_emb=pos_emb)
        x = self._joint_enc(x).astype(mx.float32)  # the joint's per-frame half, all at once
        mx.eval(x)
        return x


def _load(model_id: str):
    """parakeet_mlx.from_pretrained, but 8-bit and without leaving memory behind."""
    with open(hf_hub_download(model_id, "config.json"), encoding="utf-8") as f:
        model_config = json.load(f)
    model_config["encoder"]["pos_emb_max_len"] = POSITIONS
    # parakeet-mlx uses librosa for this one matrix only, and that loads numba (80 MB).
    parakeet_audio.librosa = SimpleNamespace(filters=SimpleNamespace(mel=_mel_filters))
    model = from_config(model_config)
    model.load_weights(hf_hub_download(model_id, "model.safetensors"))
    model.set_dtype(mx.bfloat16)
    for layer in model.encoder.layers:
        for name in ("pointwise_conv1", "pointwise_conv2"):  # the same thing as a linear layer
            setattr(layer.conv, name, _as_linear(getattr(layer.conv, name)))
    nn.quantize(
        model.encoder, bits=8,
        class_predicate=lambda path, m: path.startswith("layers.") and isinstance(m, nn.Linear),
    )
    # Everything above is lazy. Doing the work one weight at a time, without the buffer cache,
    # avoids ~400 MB of GPU memory that is otherwise never given back.
    mx.set_cache_limit(0)
    for _, weight in tree_flatten(model.parameters()):
        mx.eval(weight)
    mx.set_cache_limit(CACHE_LIMIT)
    return model


def _as_linear(conv: nn.Conv1d) -> nn.Linear:
    linear = nn.Linear(1, 1, bias="bias" in conv)
    linear.weight = conv.weight.squeeze(1)
    if "bias" in conv:
        linear.bias = conv.bias
    return linear


def _mel_filters(sr, n_fft, n_mels, fmin, fmax, norm) -> np.ndarray:
    """librosa.filters.mel with norm="slaney"."""
    assert norm == "slaney"
    log_step = np.log(6.4) / 27  # the mel scale is linear up to 1000 Hz (mel 15), then logarithmic

    def to_mel(hz):
        return hz * 3 / 200 if hz < 1000 else 15 + np.log(hz / 1000) / log_step

    mels = np.linspace(to_mel(fmin), to_mel(fmax), n_mels + 2)
    edges = np.where(mels < 15, mels * 200 / 3, 1000 * np.exp(log_step * (mels - 15)))
    ramps = edges[:, None] - np.fft.rfftfreq(n_fft, 1 / sr)
    widths = np.diff(edges)[:, None]
    triangles = np.maximum(0, np.minimum(-ramps[:-2] / widths[:-1], ramps[2:] / widths[1:]))
    return (triangles * (2 / (edges[2:] - edges[:-2]))[:, None]).astype(np.float32)


class GreedyDecoder:
    """parakeet_mlx's ParakeetTDT.decode_greedy, without the per-token confidence."""

    def __init__(self, model):
        def weights(a):
            return np.array(a.astype(mx.float32))

        self._vocabulary = model.vocabulary
        self._blank = len(model.vocabulary)
        self._durations = model.durations
        self._max_symbols = model.max_symbols
        self._embed = weights(model.decoder.prediction["embed"].weight)
        # Input and hidden weights side by side: one matrix product per layer and step.
        self._lstm = [
            (np.concatenate([weights(m.Wx), weights(m.Wh)], axis=1), weights(m.bias))
            for m in model.decoder.prediction["dec_rnn"].lstm
        ]
        self._pred = weights(model.joint.pred.weight), weights(model.joint.pred.bias)
        out = model.joint.joint_net[-1]
        self._out = weights(out.weight), weights(out.bias)
        if type(model.joint.joint_net[0]).__name__ != "ReLU":
            raise ValueError("Only ReLU joint networks are supported")

    def _predict(self, x: np.ndarray, state):
        """One step of the prediction network -> (its half of the joint, new state)."""
        new_state = []
        for (w, b), (h, c) in zip(self._lstm, state):
            i, f, g, o = np.split(w @ np.concatenate([x, h]) + b, 4)
            c = _sigmoid(f) * c + _sigmoid(i) * np.tanh(g)
            x = _sigmoid(o) * np.tanh(c)
            new_state.append((x, c))
        w, b = self._pred
        return w @ x + b, new_state

    def __call__(self, frames: np.ndarray, cancelled=lambda: False) -> str:
        size = self._embed.shape[1]
        zeros = np.zeros(size, dtype=np.float32)
        pred, state = self._predict(zeros, [(zeros, zeros)] * len(self._lstm))
        w, b = self._out
        tokens = []
        step = stuck = 0
        while step < len(frames):
            if cancelled():
                raise Cancelled
            logits = w @ np.maximum(frames[step] + pred, 0) + b
            token = int(np.argmax(logits[: self._blank + 1]))
            duration = self._durations[int(np.argmax(logits[self._blank + 1:]))]
            if token != self._blank:
                tokens.append(token)
                pred, state = self._predict(self._embed[token], state)
            step += duration
            stuck = 0 if duration else stuck + 1
            if self._max_symbols is not None and stuck >= self._max_symbols:
                step += 1
                stuck = 0
        return "".join(tokenizer.decode([t], self._vocabulary) for t in tokens)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-x))
