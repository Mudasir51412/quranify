"""Benchmark v1 — Accuracy, Noise Resilience, Error Detection & Streaming Latency.

Evaluates the live recognition stack across:
1. Clean studio Ayahs (Al-Ikhlas 112:1-4 & Al-Fatiha 1:5-7)
2. Noisy phone-like recordings (10 dB / 5 dB additive noise, -18 dB quiet mic)
3. Pure background noise negative controls (verifies Silero VAD / noise gate)
4. Live WebSocket streaming latency (inference_ms p50/p95, audio_backlog_ms max, TTFB)

Run from the repository root:
  backend\\.venv\\Scripts\\python.exe scripts\\benchmark_v1.py
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
import wave

import httpx
import numpy as np
from websockets.asyncio.client import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.ai.normalization import fix_whisper  # noqa: E402
from app.ai.reference import load_reference  # noqa: E402
from app.config import settings  # noqa: E402
from app.services.fast_transcriber import FasterWhisperTranscriber  # noqa: E402
from app.services.tajweed_ctc import TajweedCTCVerifier  # noqa: E402


def _load_audio(path: Path, ffmpeg: str = "ffmpeg") -> np.ndarray:
    if path.suffix.lower() == ".wav":
        with wave.open(str(path)) as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "clip.wav"
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-ar", "16000", "-ac", "1", str(wav)],
            check=True,
        )
        with wave.open(str(wav)) as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0


def _edit_distance(a: list, b: list) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _wer(ref: str, hyp: str) -> float:
    r, h = fix_whisper(ref).split(), fix_whisper(hyp).split()
    return _edit_distance(r, h) / max(len(r), 1)


def _add_noise(clean: np.ndarray, snr_db: float, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    sig_power = float(np.mean(clean * clean)) + 1e-12
    noise_power = sig_power / (10 ** (snr_db / 10.0))
    # Colored low-mid noise (closer to fan/AC/room noise than flat white noise)
    raw = rng.normal(0.0, 1.0, len(clean)).astype(np.float32)
    kernel = np.ones(5, dtype=np.float32) / 5.0
    colored = np.convolve(raw, kernel, mode="same")
    colored *= np.sqrt(noise_power / (float(np.mean(colored * colored)) + 1e-12))
    return np.clip(clean + colored, -1.0, 1.0).astype(np.float32)


def _bench_offline_conditions(transcriber: FasterWhisperTranscriber, ffmpeg: str) -> dict:
    ref = load_reference()
    cache = ROOT / "benchmarks" / "audio_cache"
    cases = [
        (112, 1, cache / "112001.wav"),
        (112, 2, cache / "112002.wav"),
        (112, 3, cache / "112003.wav"),
        (112, 4, cache / "112004.wav"),
        (1, 5, cache / "fatiha-001005.mp3"),
        (1, 6, cache / "fatiha-001006.mp3"),
        (1, 7, cache / "fatiha-001007.mp3"),
    ]
    loaded = [(s, a, ref[s][a]["text"], _load_audio(p, ffmpeg)) for s, a, p in cases if p.exists()]
    conditions = {
        "clean": lambda x: x,
        "quiet_mic_-18dB": lambda x: (x * 0.125).astype(np.float32),
        "noisy_10dB_SNR": lambda x: _add_noise(x, 10.0, seed=10),
        "noisy_5dB_SNR": lambda x: _add_noise(x, 5.0, seed=5),
    }
    summary = {}
    for name, transform in conditions.items():
        wers, times_ms = [], []
        rows = []
        for s, a, expected, audio in loaded:
            sample = transform(audio)
            t0 = time.perf_counter()
            words = transcriber.transcribe_words(sample)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            hyp = " ".join(w.text for w in words)
            w = round(_wer(expected, hyp), 4)
            wers.append(w)
            times_ms.append(elapsed_ms)
            rows.append({"surah": s, "ayah": a, "ms": elapsed_ms, "wer_norm": w, "hyp": hyp})
        summary[name] = {
            "mean_wer_norm": round(statistics.mean(wers), 4),
            "median_ms": round(statistics.median(times_ms), 1),
            "p95_ms": round(max(times_ms), 1),
            "rows": rows,
        }

    # Negative control: 3 seconds of room/fan noise should produce 0 speech words
    rng = np.random.default_rng(99)
    noise_only = np.convolve(rng.normal(0.0, 0.02, 16000 * 3).astype(np.float32),
                             np.ones(5, dtype=np.float32) / 5.0, mode="same")
    noise_detected = transcriber.has_speech(noise_only)
    noise_words = transcriber.transcribe_words(noise_only) if noise_detected else []
    summary["negative_control_noise"] = {
        "vad_triggered": noise_detected,
        "false_words": len(noise_words),
    }
    return summary


def _bench_ctc_conditions(ctc: TajweedCTCVerifier, ffmpeg: str) -> dict:
    ref = load_reference()
    cache = ROOT / "benchmarks" / "audio_cache"
    cases = [
        (112, 1, cache / "112001.wav"),
        (112, 2, cache / "112002.wav"),
        (112, 3, cache / "112003.wav"),
        (112, 4, cache / "112004.wav"),
        (1, 5, cache / "fatiha-001005.mp3"),
        (1, 6, cache / "fatiha-001006.mp3"),
        (1, 7, cache / "fatiha-001007.mp3"),
    ]
    loaded = [(s, a, ref[s][a]["text"].split(), _load_audio(p, ffmpeg)) for s, a, p in cases if p.exists()]
    conditions = {
        "clean": lambda x: x,
        "quiet_mic_-18dB": lambda x: (x * 0.125).astype(np.float32),
        "noisy_10dB_SNR": lambda x: _add_noise(x, 10.0, seed=10),
        "noisy_5dB_SNR": lambda x: _add_noise(x, 5.0, seed=5),
    }
    summary = {}
    for name, transform in conditions.items():
        false_flags, times_ms, total_words = 0, [], 0
        for s, a, words, audio in loaded:
            sample = transform(audio)
            t0 = time.perf_counter()
            verdicts = ctc.verify_phrase(words, sample)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            times_ms.append(elapsed_ms)
            total_words += len(words)
            if verdicts is None:
                false_flags += len(words)
            else:
                false_flags += sum(1 for v in verdicts if any(n["severity"] == "jali" for n in v["notes"]))
        summary[name] = {
            "word_false_error_rate": round(false_flags / max(total_words, 1), 4),
            "median_ms": round(statistics.median(times_ms), 1),
            "p95_ms": round(max(times_ms), 1),
        }
    return summary


async def _bench_live_stream(ffmpeg: str) -> dict:
    cache = ROOT / "benchmarks" / "audio_cache"
    clips = []
    for ayah in range(1, 5):
        wav = cache / f"11200{ayah}.wav"
        with wave.open(str(wav)) as source:
            clips.append(source.readframes(source.getnframes()))
        clips.append(bytes(16000 // 4 * 2))
    pcm = b"".join(clips)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="quranify-bench-v1-", ignore_cleanup_errors=True) as directory:
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{Path(directory) / 'bench.db'}",
                   HF_HUB_OFFLINE="1", QURANIFY_DEVICE="auto")
        with open(Path(directory) / "server.log", "w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=ROOT / "backend", env=env, stdout=log, stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                base = f"http://127.0.0.1:{port}"
                async with httpx.AsyncClient() as client:
                    for _ in range(120):
                        try:
                            if (await client.get(f"{base}/health")).status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.25)
                    auth = await client.post(f"{base}/auth/register", json={
                        "email": f"bench-{uuid.uuid4()}@test.local", "password": str(uuid.uuid4())})
                    auth.raise_for_status()
                    token = auth.json()["token"]
                async with connect(base.replace("http", "ws") + "/recite/live", max_size=2**20) as ws:
                    await ws.send(json.dumps({
                        "token": token, "surah": 112, "from_ayah": 1, "guided": True, "difficulty": 5
                    }))
                    ready = json.loads(await asyncio.wait_for(ws.recv(), 120))
                    started = time.perf_counter()
                    updates = []

                    async def send():
                        for offset in range(0, len(pcm), 3200):
                            await ws.send(pcm[offset:offset + 3200])
                            await asyncio.sleep(0.1)
                        for _ in range(12):
                            await ws.send(bytes(3200))
                            await asyncio.sleep(0.1)
                        await ws.send(json.dumps({"type": "stop"}))

                    sender = asyncio.create_task(send())
                    review = None
                    async for msg in ws:
                        ev = json.loads(msg)
                        if ev["type"] == "feedback":
                            updates.append({
                                "at_s": round(time.perf_counter() - started, 3),
                                "scored_words": ev["scored_words"],
                                "inference_ms": ev["inference_ms"],
                                "audio_backlog_ms": ev["audio_backlog_ms"],
                                "vad_active": ev.get("vad_active"),
                                "tentative_words": ev.get("tentative_words", []),
                            })
                        elif ev["type"] == "finished":
                            await sender
                            review = ev
                            break
                    infer_nonzero = [u["inference_ms"] for u in updates if u["inference_ms"] > 0]
                    first_tentative = next((u["at_s"] for u in updates if u["tentative_words"] or u["scored_words"] > 0), None)
                    first_scored = next((u["at_s"] for u in updates if u["scored_words"] > 0), None)
                    sorted_inf = sorted(infer_nonzero)
                    p95_inf = sorted_inf[min(len(sorted_inf) - 1, int(len(sorted_inf) * 0.95))] if sorted_inf else 0
                    return {
                        "ready": ready,
                        "first_tentative_s": first_tentative,
                        "first_scored_s": first_scored,
                        "inference_median_ms": round(statistics.median(infer_nonzero), 1) if infer_nonzero else 0,
                        "inference_p95_ms": p95_inf,
                        "inference_max_ms": max(infer_nonzero) if infer_nonzero else 0,
                        "max_backlog_ms": max((u["audio_backlog_ms"] for u in updates), default=0),
                        "mistakes": review["mistakes"] if review else [],
                        "matched_words": review["matched_words"] if review else 0,
                        "scored_words": review["scored_words"] if review else 0,
                    }
            finally:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    proc.terminate()
                proc.wait(timeout=10)
                time.sleep(0.5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--output", default=str(ROOT / "benchmarks" / "v1_model_benchmark.json"))
    args = parser.parse_args()

    transcriber = FasterWhisperTranscriber(
        settings.optimized_model_dir, settings.inference_device,
        compute_type=settings.compute_type, use_vad=settings.live_vad,
    )
    transcriber.warmup()
    offline = _bench_offline_conditions(transcriber, args.ffmpeg)
    print("Offline Whisper done:", json.dumps({k: {m: v for m, v in vals.items() if m != "rows"} for k, vals in offline.items()}, ensure_ascii=False), flush=True)
    del transcriber
    ctc_summary = None
    if (Path(settings.ctc_model_dir) / ".ready").is_file():
        ctc = TajweedCTCVerifier(settings.ctc_model_dir)
        ctc.warmup()
        ctc_summary = _bench_ctc_conditions(ctc, args.ffmpeg)
        print("Offline CTC done:", json.dumps(ctc_summary, ensure_ascii=False), flush=True)
        del ctc
    live = asyncio.run(_bench_live_stream(args.ffmpeg))
    report = {
        "model": settings.model_id,
        "engine": live["ready"].get("engine", "faster-whisper"),
        "compute_type": settings.compute_type,
        "live_vad": settings.live_vad,
        "offline_conditions": offline,
        "offline_ctc_conditions": ctc_summary,
        "live_stream": live,
    }
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "offline": {k: {m: v for m, v in vals.items() if m != "rows"} for k, vals in offline.items()},
        "offline_ctc": ctc_summary,
        "live_stream": live,
    }, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
