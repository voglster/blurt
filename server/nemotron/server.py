"""Cache-aware streaming STT server for NVIDIA nemotron-speech-streaming (blurt's backend).

Protocol: ws://host:9201/?att_context=6&boost=word1,word2&boost_alpha=1.0
  att_context: right-context frames (0,1,6,13 = 80/160/560/1120 ms chunks) or full "70,6"
  client -> binary s16le mono 16 kHz PCM frames, then text {"type":"end"}
  server -> {"type":"partial","text":...} on every hypothesis change,
            {"type":"final","text":...} after end, then close.
"""

import asyncio
import json
import logging
import os
import re
import time
from urllib.parse import parse_qs, urlparse

import numpy as np
import torch
import websockets

import nemo.collections.asr as nemo_asr
from omegaconf import open_dict

log = logging.getLogger("nemotron-stt")
LANG_TAG = re.compile(r"\s*<[a-z]{2,3}(?:-[A-Za-z]{2,4})?>")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

MODEL_NAME = os.environ.get("MODEL", "nvidia/nemotron-speech-streaming-en-0.6b")
DEFAULT_ATT_CONTEXT = [int(v) for v in os.environ.get("ATT_CONTEXT", "6").split(",")]  # "R" or "L,R"
LANG = os.environ.get("LANG_PROMPT", "en-US")  # only used by prompt-conditioned (multilingual) models
DEFAULT_BOOST_ALPHA = float(os.environ.get("BOOST_ALPHA", "1.0"))
PORT = int(os.environ.get("PORT", "9201"))
SAMPLE_RATE = 16000
HOP = 160
WIN_HALF = 256  # n_fft // 2: a centered STFT frame i needs samples up to i*HOP + WIN_HALF
EDGE_FRAMES = 3  # frames at the left edge of a recomputed window that see padding / preemphasis edge
DTYPE = torch.bfloat16 if os.environ.get("BF16", "1") == "1" else torch.float32
BOOST_CONTEXT_SCORE = float(os.environ.get("BOOST_CONTEXT_SCORE", "1.0"))
END_PAD_SECONDS = float(os.environ.get("END_PAD_SECONDS", "0.5"))
# The model serves one utterance at a time, so a client that goes quiet without
# sending "end" would hold the GPU lock and block everyone behind it.
IDLE_TIMEOUT_S = float(os.environ.get("IDLE_TIMEOUT_S", "15"))


def load_model():
    model = nemo_asr.models.ASRModel.from_pretrained(MODEL_NAME, map_location="cpu")
    model.eval()
    n_params = sum(p.numel() for p in model.parameters())
    log.info("params=%.1fM", n_params / 1e6)
    if DTYPE != torch.float32:
        model.to(dtype=DTYPE)
        model.preprocessor.float()
    model = model.cuda()
    model.preprocessor.featurizer.dither = 0.0
    model.preprocessor.featurizer.pad_to = 0
    normalize = model.cfg.preprocessor.get("normalize", None)
    log.info("preprocessor normalize=%s", normalize)
    log.info("supported att_context_size=%s", model.encoder.att_context_size_all)
    if hasattr(model, "set_inference_prompt"):
        model.set_inference_prompt(LANG)
        log.info("language prompt=%s", LANG)
    return model


def resolve_att_context(att):
    """Accept [L,R] or just [R] (left context taken from the model's supported list)."""
    supported = [list(a) for a in MODEL.encoder.att_context_size_all]
    if len(att) == 1:
        att = [supported[0][0], att[0]]
    return att if att in supported else None


class Decoding:
    """Tracks which decoding config (boost list) the shared model currently has."""

    def __init__(self, model):
        self.model = model
        self.current = None

    def apply(self, boost_phrases, alpha):
        key = (tuple(boost_phrases), alpha)
        if key == self.current:
            return
        cfg = self.model.cfg.decoding
        with open_dict(cfg):
            cfg.strategy = "greedy_batch"
            cfg.greedy.boosting_tree = {"key_phrases_list": list(boost_phrases) or None,
                                        "context_score": BOOST_CONTEXT_SCORE, "depth_scaling": 2.0}
            cfg.greedy.boosting_tree_alpha = alpha if boost_phrases else 0.0
            cfg.greedy.use_cuda_graph_decoder = False
        self.model.change_decoding_strategy(cfg, verbose=False)
        self.current = key
        log.info("decoding set: boost=%s alpha=%s", boost_phrases, alpha)


class Session:
    """One utterance stream: incremental mel features + cache-aware encoder/decoder steps."""

    def __init__(self, model, att_context):
        self.model = model
        model.encoder.set_default_att_context_size(att_context)
        model.encoder.setup_streaming_params()
        self.cfg = model.encoder.streaming_cfg
        self.audio = np.zeros(0, dtype=np.float32)
        self.feats = None  # (n_mels, n_stable_frames) on GPU, float32
        self.buffer_idx = 0
        self.step_num = 0
        c = model.encoder.get_initial_cache_state(batch_size=1)
        self.cache_last_channel, self.cache_last_time = c[0].to(DTYPE), c[1].to(DTYPE)
        self.cache_last_channel_len = c[2]
        self.prev_hyps = None
        self.pred_out = None
        self.text = ""

    @staticmethod
    def _pick(v, first):
        return (v[0] if first else v[1]) if isinstance(v, list) else v

    def add_audio(self, pcm_bytes):
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
        self.audio = np.concatenate([self.audio, samples])

    def _mel(self, audio):
        t = torch.from_numpy(audio).unsqueeze(0).cuda()
        n = torch.tensor([t.shape[1]], device="cuda")
        with torch.inference_mode():
            feats, _ = self.model.preprocessor(input_signal=t, length=n)
        return feats[0].float()

    def _recompute_aligned(self, n_have, n_stable):
        # Recompute from a hop-aligned sample a few frames back so new frames see real left context.
        back = 4
        start_frame = max(0, n_have - back)
        seg = self.audio[start_frame * HOP :]
        new = self._mel(np.ascontiguousarray(seg))
        first_new = n_have - start_frame
        want = n_stable - start_frame
        new = new[:, first_new : min(want, new.shape[1])]
        return new if self.feats is None else torch.cat([self.feats, new], dim=1)

    def _step(self, keep_all_outputs):
        first = self.buffer_idx == 0
        chunk_size = self._pick(self.cfg.chunk_size, first)
        shift_size = self._pick(self.cfg.shift_size, first)
        pre_cache = self._pick(self.cfg.pre_encode_cache_size, first)
        chunk = self.feats[:, self.buffer_idx : self.buffer_idx + chunk_size]
        start = max(0, self.buffer_idx - pre_cache)
        cache = self.feats[:, start : self.buffer_idx]
        if cache.shape[1] < pre_cache:
            pad = torch.zeros(chunk.shape[0], pre_cache - cache.shape[1], device=chunk.device)
            cache = torch.cat([pad, cache], dim=1)
        x = torch.cat([cache, chunk], dim=1).unsqueeze(0)
        x_len = torch.tensor([x.shape[-1]], device=x.device)
        drop = 0 if self.step_num == 0 else self.cfg.drop_extra_pre_encoded
        with torch.inference_mode():
            (
                self.pred_out,
                hyps,
                self.cache_last_channel,
                self.cache_last_time,
                self.cache_last_channel_len,
                self.prev_hyps,
            ) = self.model.conformer_stream_step(
                processed_signal=x.to(dtype=DTYPE),
                processed_signal_length=x_len,
                cache_last_channel=self.cache_last_channel,
                cache_last_time=self.cache_last_time,
                cache_last_channel_len=self.cache_last_channel_len,
                keep_all_outputs=keep_all_outputs,
                previous_hypotheses=self.prev_hyps,
                previous_pred_out=self.pred_out,
                drop_extra_pre_encoded=drop,
                return_transcription=True,
            )
        self.buffer_idx += shift_size
        self.step_num += 1
        h = hyps[0]
        if h is not None and isinstance(h.text, str):
            self.text = LANG_TAG.sub("", h.text).strip()

    def _ready_chunk(self):
        chunk_size = self._pick(self.cfg.chunk_size, self.buffer_idx == 0)
        return self.feats is not None and self.feats.shape[1] >= self.buffer_idx + chunk_size

    def process(self):
        """Run every full chunk available. Returns the current transcript."""
        self._refresh_aligned(final=False)
        while self._ready_chunk():
            self._step(keep_all_outputs=False)
        return self.text

    def _refresh_aligned(self, final):
        n_samples = len(self.audio)
        n_have = 0 if self.feats is None else self.feats.shape[1]
        n_stable = n_samples // HOP + 1 if final else max(0, (n_samples - WIN_HALF) // HOP + 1)
        if n_stable > n_have:
            self.feats = self._recompute_aligned(n_have, n_stable)

    def finish(self):
        pad = np.zeros(int(END_PAD_SECONDS * SAMPLE_RATE), dtype=np.float32)
        self.audio = np.concatenate([self.audio, pad])
        self._refresh_aligned(final=True)
        while self._ready_chunk():
            self._step(keep_all_outputs=False)
        if self.feats.shape[1] > self.buffer_idx:
            self._step(keep_all_outputs=True)
        return self.text


MODEL = None
DECODING = None
GPU_LOCK = asyncio.Lock()


def parse_options(path):
    q = parse_qs(urlparse(path).query)
    att = DEFAULT_ATT_CONTEXT
    if "att_context" in q:
        att = [int(v) for v in q["att_context"][0].replace("[", "").replace("]", "").split(",")]
    boost = [p.strip() for p in q.get("boost", [""])[0].split(",") if p.strip()]
    alpha = float(q.get("boost_alpha", [DEFAULT_BOOST_ALPHA])[0])
    return att, boost, alpha


async def handle(ws):
    try:
        await serve_utterance(ws)
    except websockets.ConnectionClosed:
        log.info("client %s went away mid-utterance", ws.remote_address)
    except TimeoutError:
        log.warning("client %s idle for %.0fs; dropped", ws.remote_address, IDLE_TIMEOUT_S)
        await ws.close(code=1008, reason="idle")


async def next_message(ws):
    async with asyncio.timeout(IDLE_TIMEOUT_S):
        return await ws.recv()


async def serve_utterance(ws):
    path = ws.request.path if hasattr(ws, "request") else ws.path
    att, boost, alpha = parse_options(path)
    requested, att = att, resolve_att_context(att)
    if att is None:
        await ws.send(json.dumps({"type": "error", "text": f"unsupported att_context {requested}; "
                                  f"supported: {MODEL.encoder.att_context_size_all}"}))
        await ws.close()
        return
    async with GPU_LOCK:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, DECODING.apply, boost, alpha)
        session = await loop.run_in_executor(None, Session, MODEL, att)
        log.info("connection %s att_context=%s boost=%s", ws.remote_address, att, boost)
        t0 = time.monotonic()
        last_sent = ""
        work = None

        async def flush():
            nonlocal last_sent
            text = await loop.run_in_executor(None, session.process)
            if text != last_sent:
                last_sent = text
                await ws.send(json.dumps({"type": "partial", "text": text}))

        try:
            while True:
                msg = await next_message(ws)
                if isinstance(msg, bytes):
                    session.add_audio(msg)
                    if work is None or work.done():
                        work = asyncio.ensure_future(flush())
                    continue
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                if data.get("type") == "end":
                    if work is not None:
                        await work
                    text = await loop.run_in_executor(None, session.finish)
                    await ws.send(json.dumps({"type": "final", "text": text}))
                    log.info("final after %.2fs audio=%.2fs: %s", time.monotonic() - t0,
                             len(session.audio) / SAMPLE_RATE, text)
                    await ws.close()
                    break
        finally:
            # A recognition step may still be running on the executor thread. The
            # lock must outlive it, or the next utterance resets the shared model
            # mid-step.
            if work is not None:
                await asyncio.wait([work])
                if not work.cancelled() and work.exception() is not None:
                    log.info("partial send after disconnect: %s", work.exception())


async def main():
    global MODEL, DECODING
    MODEL = load_model()
    DECODING = Decoding(MODEL)
    DECODING.apply([], 0.0)
    default_att = resolve_att_context(DEFAULT_ATT_CONTEXT)
    assert default_att, f"ATT_CONTEXT {DEFAULT_ATT_CONTEXT} unsupported: {MODEL.encoder.att_context_size_all}"
    warm = Session(MODEL, default_att)
    warm.add_audio(np.zeros(SAMPLE_RATE, dtype="<i2").tobytes())
    warm.process()
    warm.finish()
    log.info("ready on :%d model=%s default att_context=%s vram_alloc=%.2fGB", PORT, MODEL_NAME,
             default_att, torch.cuda.memory_allocated() / 1e9)
    async with websockets.serve(handle, "0.0.0.0", PORT, max_size=None):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
