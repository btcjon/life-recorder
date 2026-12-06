#!/usr/bin/env python3
"""Linux CPU drop-in CLI matching FluidAudio's transcribe & vad-analyze JSON contracts.

Uses onnx-asr (Parakeet TDT 0.6B v3 INT8 + Silero VAD) on CPUExecutionProvider.
No cloud calls after local model cache is populated.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf


def _load_mono_16k(wav_path: Path) -> tuple[np.ndarray, int, float]:
    audio, sr = sf.read(str(wav_path), dtype="float32", always_2d=False)
    if audio.ndim > 1:
        audio = np.mean(audio, axis=1, dtype=np.float32)
    duration = float(len(audio)) / float(sr) if sr > 0 else 0.0
    if sr != 16000 and len(audio) > 0:
        from scipy.signal import resample_poly
        g = math.gcd(16000, int(sr))
        audio = resample_poly(audio, 16000 // g, int(sr) // g).astype(np.float32)
        sr = 16000
    return np.ascontiguousarray(audio, dtype=np.float32), int(sr), duration


def _tokens_to_words(tokens: list[str], timestamps: list[float], duration: float) -> list[dict]:
    """Group subword tokens (SentencePiece/BPE) into word-level timings."""
    if not tokens or not timestamps or len(tokens) != len(timestamps):
        return []
    words: list[dict] = []
    cur_text = ""
    cur_start: float | None = None
    cur_end: float | None = None

    def flush(next_start: float | None = None):
        nonlocal cur_text, cur_start, cur_end
        cleaned = cur_text.strip()
        if cleaned and cur_start is not None:
            end_t = cur_end if cur_end is not None else cur_start
            if next_start is not None and next_start > end_t:
                end_t = min(next_start, cur_start + 2.5)
            end_t = max(end_t, cur_start + 0.04)
            end_t = min(end_t, duration) if duration > 0 else end_t
            words.append({
                "word": cleaned,
                "startTime": round(float(cur_start), 3),
                "endTime": round(float(end_t), 3),
            })
        cur_text = ""
        cur_start = None
        cur_end = None

    for tok, ts in zip(tokens, timestamps):
        ts_val = max(0.0, float(ts))
        if not tok:
            continue
        starts_word = tok.startswith(" ") or tok.startswith("\u2581")
        piece = tok.lstrip(" \u2581")
        if not piece:
            continue
        if starts_word and cur_text:
            flush(ts_val)
        if cur_start is None:
            cur_start = ts_val
        cur_text += piece
        cur_end = ts_val
    flush(duration if duration > 0 else None)
    return words


def _ort_session_options():
    import onnxruntime as ort
    opts = ort.SessionOptions()
    threads = int(os.environ.get("LIFE_RECORDER_ORT_THREADS", "8"))
    opts.intra_op_num_threads = max(1, min(threads, 16))
    opts.inter_op_num_threads = 1
    return opts


def cmd_transcribe(args: argparse.Namespace) -> int:
    import onnx_asr

    wav_path = Path(args.audio)
    out_path = Path(args.output_json)
    if args.model_dir and Path(args.model_dir).is_dir():
        os.environ.setdefault("HF_HOME", str(args.model_dir))
    audio, sr, duration = _load_mono_16k(wav_path)

    t0 = time.monotonic()
    model = onnx_asr.load_model(
        "nemo-parakeet-tdt-0.6b-v3",
        quantization="int8",
        providers=["CPUExecutionProvider"],
        sess_options=_ort_session_options(),
    ).with_timestamps()
    res = model.recognize(audio, sample_rate=sr) if len(audio) > 0 else None
    elapsed = max(0.001, time.monotonic() - t0)

    text = (res.text or "").strip() if res is not None else ""
    tokens = list(getattr(res, "tokens", None) or [])
    timestamps = list(getattr(res, "timestamps", None) or [])
    words = _tokens_to_words(tokens, timestamps, duration)

    payload = {
        "text": text,
        "modelVersion": "parakeet-tdt-0.6b-v3-onnx-int8",
        "mode": "batch-onnx-cpu",
        "durationSeconds": round(duration, 3),
        "processingTimeSeconds": round(elapsed, 3),
        "rtfx": round(duration / elapsed, 3) if duration > 0 else 0.0,
        "timingsConfirmed": bool(words),
        "wordTimings": words,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, out_path)
    return 0


def cmd_vad_analyze(args: argparse.Namespace) -> int:
    import onnx_asr

    wav_path = Path(args.audio)
    out_path = Path(args.output_json)
    audio, sr, duration = _load_mono_16k(wav_path)

    vad = onnx_asr.load_vad(
        "silero",
        providers=["CPUExecutionProvider"],
        sess_options=_ort_session_options(),
    )
    segments = []
    if len(audio) > 0:
        kwargs = {}
        if args.min_speech_ms is not None and args.min_speech_ms > 0:
            kwargs["min_speech_duration_ms"] = float(args.min_speech_ms)
        if args.min_silence_ms is not None and args.min_silence_ms > 0:
            kwargs["min_silence_duration_ms"] = float(args.min_silence_ms)
        if args.pad_ms is not None and args.pad_ms > 0:
            kwargs["speech_pad_ms"] = float(args.pad_ms)
        batch_iter = vad.segment_batch(
            audio[None, :],
            np.array([len(audio)], dtype=np.int64),
            sr,
            **kwargs,
        )
        for start_sample, end_sample in next(batch_iter, ()):
            start_s = max(0.0, float(start_sample) / float(sr))
            end_s = min(duration, float(end_sample) / float(sr))
            if end_s > start_s:
                segments.append({
                    "startTime": round(start_s, 3),
                    "endTime": round(end_s, 3),
                })

    payload = {"backend": "silero", "segments": segments}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, out_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_tr = sub.add_parser("transcribe", help="Transcribe 16 kHz mono WAV with Parakeet TDT v3 ONNX")
    p_tr.add_argument("audio")
    p_tr.add_argument("--model-version", default="v3")
    p_tr.add_argument("--model-dir", default="")
    p_tr.add_argument("--language", default="en")
    p_tr.add_argument("--output-json", required=True)
    p_tr.set_defaults(func=cmd_transcribe)

    p_vad = sub.add_parser("vad-analyze", help="Run Silero VAD on 16 kHz mono WAV")
    p_vad.add_argument("audio")
    p_vad.add_argument("--min-speech-ms", type=float, default=0)
    p_vad.add_argument("--min-silence-ms", type=float, default=800)
    p_vad.add_argument("--pad-ms", type=float, default=0)
    p_vad.add_argument("--output-json", required=True)
    p_vad.set_defaults(func=cmd_vad_analyze)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
