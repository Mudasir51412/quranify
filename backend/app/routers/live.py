"""Authenticated PCM streaming; microphone reception continues during inference."""
import asyncio
import json
import logging
import time
from dataclasses import asdict, replace
from typing import Literal

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from ..ai.guided import GuidedRecitation
from ..ai.live import LiveRecitation, StableWords
from ..ai.recitation_difficulty import DEFAULT_DIFFICULTY, MAX_DIFFICULTY, MIN_DIFFICULTY
from ..ai.reference import load_reference
from ..config import settings
from ..db import get_db
from ..models import MistakeRecord, RecitationSession
from ..security import get_current_user
from ..services.recitation_trace import RecitationTrace
from .analyze import get_transcriber

router = APIRouter(tags=["live recitation"])
logger = logging.getLogger(__name__)
SAMPLE_RATE = 16000
UPDATE_SAMPLES = 5600  # 350 ms of new audio, never an ayah boundary.
UPDATE_INTERVAL_SECONDS = 0.35
MAX_BUFFER_SAMPLES = SAMPLE_RATE * 20
BASE_RMS_THRESHOLD = 0.008


class StartRecitation(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    surah: int = Field(ge=1, le=114, strict=True)
    from_ayah: int = Field(ge=1, le=286, strict=True)
    guided: bool = False
    gate: Literal["word", "ayah", "continuous"] = "word"
    difficulty: int = Field(default=DEFAULT_DIFFICULTY, ge=MIN_DIFFICULTY, le=MAX_DIFFICULTY, strict=True)


class AudioBuffer:
    def __init__(self):
        self.pcm = bytearray()
        self.offset = 0
        self.received = 0
        self.voice_end = 0
        self.stopped = False
        self.discard_retry = False
        self.noise_floor = BASE_RMS_THRESHOLD
        self.last_rms = 0.0
        self.speech_active = False
        self.changed = asyncio.Event()

    def append(self, frame: bytes):
        if not frame or len(frame) % 2 or len(frame) > SAMPLE_RATE * 2:
            raise ValueError("Send 16 kHz mono PCM16 frames of at most one second")
        if len(self.pcm) + len(frame) > MAX_BUFFER_SAMPLES * 2:
            raise ValueError("Recognition cannot keep up. Stop and retry on a faster backend.")
        self.pcm.extend(frame)
        self.received += len(frame) // 2
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768
        rms = float(np.sqrt(np.mean(samples * samples)))
        self.last_rms = rms
        # Adapt to steady ambient room/fan noise while staying sensitive to quiet speech.
        speech_threshold = max(BASE_RMS_THRESHOLD, self.noise_floor * 2.5)
        is_speech = rms > speech_threshold
        if not is_speech and rms > 0.001:
            alpha = 0.25 if rms < self.noise_floor else 0.05
            self.noise_floor = max(0.004, min(0.04, (1 - alpha) * self.noise_floor + alpha * rms))
        elif rms <= 0.001:
            self.noise_floor = max(0.004, 0.9 * self.noise_floor + 0.1 * BASE_RMS_THRESHOLD)
        self.speech_active = is_speech
        if is_speech:
            self.voice_end = self.received
        self.changed.set()

    @property
    def mic_level(self) -> float:
        return round(min(1.0, self.last_rms / 0.12), 3)

    def retire(self, through_seconds: float):
        # Keep one second of context before the last committed word. Audio that
        # has not been processed is never overwritten, even on a slow CPU.
        if len(self.pcm) <= SAMPLE_RATE * 4 * 2:
            return
        cut = max(0, int((through_seconds - 1.0) * SAMPLE_RATE) - self.offset)
        cut = min(cut, len(self.pcm) // 2)
        del self.pcm[:cut * 2]
        self.offset += cut

    def retire_silence(self, analyzed_through: int):
        """Long pauses must not exhaust the bounded audio buffer."""
        cut = max(0, analyzed_through - SAMPLE_RATE // 2 - self.offset)
        del self.pcm[:cut * 2]
        self.offset += cut


def _expected_window(tracker: LiveRecitation) -> tuple[list[str], int]:
    if isinstance(tracker, GuidedRecitation) and tracker.retry_index is not None:
        ayah_end = tracker.ayah_ends[tracker.active_ayah]
        start = max(tracker.ayah_start, tracker.retry_index - 9)
        end = min(ayah_end, start + 14)
        return [w.text for w in tracker.words[start:end]], tracker.retry_index - start
    anchor = tracker.replay[0] if tracker.replay is not None else tracker.cursor
    start = max(0, anchor - 4)
    return [w.text for w in tracker.words[start:anchor + 10]], anchor - start


def transcribe_voiced_window(
    transcriber,
    audio: np.ndarray,
    offset: float,
    voice_end: float,
    *,
    vad_checked: bool = False,
    tracker: LiveRecitation | None = None,
    stable_end: float = 0.0,
    final: bool = False,
    diagnostics: dict | None = None,
):
    # Whisper can append plausible words to the end of a decoded phrase.
    # A token starting entirely in trailing silence cannot anchor a skip.
    guided_fn = getattr(transcriber, "transcribe_guided_words", None)
    if guided_fn is not None and tracker is not None:
        expected_words, context_before = _expected_window(tracker)
        trace_options = {}
        from ..services.hybrid_transcriber import HybridTranscriber

        if isinstance(transcriber, HybridTranscriber):
            if diagnostics is not None:
                trace_options["diagnostics"] = diagnostics
            if isinstance(tracker, GuidedRecitation) and tracker.retry_index is not None:
                trace_options["retry_target"] = context_before
        words, used_ctc = guided_fn(
            audio, expected_words, context_before=context_before,
            difficulty=getattr(tracker, "difficulty", DEFAULT_DIFFICULTY),
            final=final, apply_vad=False if vad_checked else None,
            **trace_options,
        )
        if diagnostics is not None:
            diagnostics.update(decoder="ctc" if used_ctc else "whisper", reference=expected_words,
                               context_before=context_before)
    elif vad_checked:
        try:
            words = transcriber.transcribe_words(audio, apply_vad=False)
        except TypeError:
            words = transcriber.transcribe_words(audio)
    else:
        words = transcriber.transcribe_words(audio)
    if diagnostics is not None:
        diagnostics.setdefault("decoder", getattr(transcriber, "engine", "unknown"))
        diagnostics["raw_candidates"] = [asdict(w) for w in words]
    return [replace(w, start=w.start + offset, end=w.end + offset)
            for w in words if w.start + offset < voice_end]


async def run_recognition(socket: WebSocket, buffer: AudioBuffer,
                          tracker: LiveRecitation, transcriber, trace: RecitationTrace | None = None):
    if isinstance(tracker, GuidedRecitation) and tracker.difficulty <= 2:
        stable = StableWords(gentle_vocabulary=tracker.vocabulary, gentle_level=tracker.difficulty)
    else:
        stable = StableWords()
    analyzed = 0
    last_started = 0.0
    last_inference_ms = 0
    final_audio = None
    final_offset = 0.0
    final_voice_end = 0.0

    def evaluate(candidates, committed, *, final, stage, diagnostics=None):
        cursor_before = tracker.cursor
        if not buffer.discard_retry:
            tracker.accept(committed, final=final)
        if trace is not None:
            trace.event("decision", stage=stage, final=final, discarded=buffer.discard_retry,
                        cursor_before=cursor_before, cursor_after=tracker.cursor,
                        candidates=[asdict(w) for w in candidates],
                        committed=[asdict(w) for w in committed],
                        feedback=tracker.snapshot(), decode=diagnostics)

    while True:
        await buffer.changed.wait()
        buffer.changed.clear()
        if not buffer.stopped and buffer.received - analyzed < UPDATE_SAMPLES:
            continue
        if not buffer.stopped:
            await asyncio.sleep(max(0, UPDATE_INTERVAL_SECONDS - (time.perf_counter() - last_started)))
        end = buffer.received
        # Silence doesn't cause transcription or missing-word judgments. Allow
        # a short trailing silence to stabilize the last spoken word first.
        has_speech = buffer.voice_end > buffer.offset and not (
            analyzed >= buffer.voice_end + SAMPLE_RATE and end > analyzed)
        vad_active = buffer.speech_active and has_speech
        if end > analyzed and has_speech:
            offset = buffer.offset / SAMPLE_RATE
            audio = np.frombuffer(bytes(buffer.pcm), dtype="<i2").astype(np.float32) / 32768
            # When the transcriber provides Silero VAD, reject background noise
            # bursts and snap voice_end to actual speech end so pauses still flush.
            speech_probe = getattr(transcriber, "speech_bounds", None)
            bounds = await asyncio.to_thread(speech_probe, audio) if speech_probe is not None else (0.0, len(audio) / SAMPLE_RATE)
            if trace is not None:
                trace.event("speech_window", start_sample=buffer.offset, end_sample=end,
                            speech_bounds=bounds, mic_level=buffer.mic_level)
            if bounds is None:
                has_speech = False
                vad_active = False
            else:
                speech_start_s, speech_end_s = bounds
                if speech_probe is not None:
                    buffer.voice_end = min(buffer.voice_end, int((offset + speech_end_s) * SAMPLE_RATE))
                    trailing_silence_s = (len(audio) / SAMPLE_RATE) - speech_end_s
                    vad_active = trailing_silence_s < 0.40
                else:
                    trailing_silence_s = 0.0
                final_audio, final_offset = audio, offset
                final_voice_end = buffer.voice_end / SAMPLE_RATE
                pause_flush = (buffer.stopped and end == buffer.received) or (
                    speech_probe is not None and trailing_silence_s >= 0.65
                )
                # Decode the finished word before flushing the pause so a
                # stop-specific pronunciation verdict can be corroborated.
                finish_words = pause_flush or (speech_probe is not None and trailing_silence_s >= 0.30)
                last_started = time.perf_counter()
                diagnostics = ({"start_sample": buffer.offset, "end_sample": end,
                                "voice_end_seconds": final_voice_end, "finish_words": finish_words}
                               if trace is not None else None)
                absolute = await asyncio.to_thread(
                    transcribe_voiced_window, transcriber, audio, offset, final_voice_end,
                    vad_checked=speech_probe is not None,
                    tracker=tracker, stable_end=stable.end, final=finish_words,
                    diagnostics=diagnostics)
                last_inference_ms = round((time.perf_counter() - last_started) * 1000)
                target = tracker.retry_index if isinstance(tracker, GuidedRecitation) and tracker.retry_index is not None else tracker.cursor
                expected_word = tracker.words[target].normalized if target < len(tracker.words) else None
                committed = stable.update(absolute, final=pause_flush, expected_word=expected_word)
                evaluate(absolute, committed, final=pause_flush, stage="window", diagnostics=diagnostics)
                buffer.retire(stable.end)
        if not has_speech:
            # A natural pause ends the spoken phrase, not the reference ayah.
            # Flush its last hypothesis before retiring silence, just as Stop
            # would; otherwise a final word seen only once could be lost.
            committed = stable.flush()
            evaluate([], committed, final=True, stage="silence")
            buffer.retire(stable.end)
        if not has_speech and end - buffer.voice_end > SAMPLE_RATE * 2:
            buffer.retire_silence(end)
        analyzed = end
        await socket.send_json({
            "type": "feedback", **tracker.snapshot(),
            "inference_ms": last_inference_ms,
            "audio_backlog_ms": round((buffer.received - end) / SAMPLE_RATE * 1000),
            "mic_level": buffer.mic_level,
            "vad_active": vad_active,
            "tentative_words": [w.text for w in stable.previous],
            "device": getattr(transcriber, "device", "test"),
        })
        if buffer.discard_retry or (isinstance(tracker, GuidedRecitation) and tracker.segment_done):
            return
        if buffer.stopped and analyzed == buffer.received:
            # Stop may arrive without new samples; finish the existing stable
            # hypothesis, never score the unrecited reference tail.
            committed = stable.flush()
            evaluate([], committed, final=True, stage="stop")
            if final_audio is not None and tracker.cursor < len(tracker.words):
                # Recheck the last bounded speech window with its full context.
                # It may contain a word which an earlier partial decode omitted;
                # silence retirement must not destroy the chance to recover it.
                diagnostics = ({"start_sample": round(final_offset * SAMPLE_RATE),
                                "end_sample": round(final_offset * SAMPLE_RATE) + len(final_audio),
                                "voice_end_seconds": final_voice_end}
                               if trace is not None else None)
                absolute = await asyncio.to_thread(
                    transcribe_voiced_window, transcriber, final_audio, final_offset, final_voice_end,
                    tracker=tracker, stable_end=stable.end, final=True, diagnostics=diagnostics)
                committed = stable.update(absolute, final=True)
                evaluate(absolute, committed, final=True, stage="stop_recheck", diagnostics=diagnostics)
            return
        if buffer.received > analyzed:
            buffer.changed.set()


async def run_guided_session(socket: WebSocket, tracker: GuidedRecitation, transcriber,
                             trace: RecitationTrace | None = None):
    buffer = None
    worker = None
    receiver = None

    def start_capture():
        nonlocal buffer, worker
        buffer = AudioBuffer()
        if trace is not None:
            target = tracker.words[tracker.retry_index] if tracker.retry_index is not None else None
            trace.start_segment(ayah=tracker.active_ayah, target_word=target.text if target else None,
                                target_word_index=target.index if target else None)
        worker = asyncio.create_task(run_recognition(socket, buffer, tracker, transcriber, trace))

    async def end_capture(*, pausing: bool = False):
        nonlocal buffer, worker
        if worker is not None:
            buffer.discard_retry = pausing and tracker.retry_index is not None
            buffer.stopped = True
            buffer.changed.set()
            await worker
            buffer = worker = None
        if trace is not None:
            trace.end_segment()
        tracker.end_segment()

    async def respond(kind: str):
        await socket.send_json({"type": kind, **tracker.snapshot()})

    start_capture()
    try:
        while True:
            receiver = asyncio.create_task(asyncio.wait_for(socket.receive(), timeout=60))
            if worker is not None and not worker.done():
                await asyncio.wait((receiver, worker), return_when=asyncio.FIRST_COMPLETED)
            if worker is not None and worker.done():
                worker.result()
            message = await receiver
            receiver = None
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message.get("code", 1000))
            if message.get("bytes") is not None:
                accepted = buffer is not None and worker is not None and not worker.done()
                if trace is not None:
                    trace.frame(message["bytes"], accepted=accepted)
                if accepted:
                    buffer.append(message["bytes"])
                continue
            control = json.loads(message.get("text") or "null")
            if not isinstance(control, dict):
                raise ValueError("Unknown stream command")
            action = control.get("type")
            if action == "ping":
                continue
            if trace is not None:
                values = {key: control[key] for key in ("ayah", "word_index", "replay_ayah")
                          if key in control and type(control[key]) in (int, bool)}
                trace.event("control", action=action if action in ("stop", "pause", "resume") else "unknown",
                            **values)
            if action == "stop":
                await end_capture()
                return
            if action == "pause":
                await end_capture(pausing=True)
                await respond("paused")
                continue
            if action != "resume":
                raise ValueError("Unknown stream command")
            try:
                if worker is not None:
                    raise ValueError("Pause the current audio before resuming.")
                if tracker.completed:
                    raise ValueError("This passage is complete.")
                ayah = control.get("ayah")
                word_index = control.get("word_index")
                replay_ayah = control.get("replay_ayah", False)
                if (ayah is not None and type(ayah) is not int
                        or word_index is not None and type(word_index) is not int
                        or type(replay_ayah) is not bool
                        or (word_index is not None or replay_ayah) and ayah is None
                        or word_index is not None and replay_ayah):
                    raise ValueError("Invalid retry selection.")
                if tracker.blocked and tracker.retry_index is None and word_index is None:
                    raise ValueError("Tap a flagged word to retry.")
                tracker.begin_segment(ayah=ayah, word_index=word_index, replay_ayah=replay_ayah)
            except ValueError as exc:
                if trace is not None:
                    trace.event("control_rejected", reason=str(exc))
                await socket.send_json({"type": "control_error", "message": str(exc)})
                continue
            start_capture()
            await respond("resumed")
    finally:
        tasks = [task for task in (worker, receiver) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def save_review(db: Session, user, surah: int, from_ayah: int, tracker: LiveRecitation):
    review = tracker.snapshot()
    if not review["confirmed_words"]:
        return {"session_id": None, **review}
    session = RecitationSession(
        user_id=user.id, surah=surah, ayah=from_ayah, mode="continuous",
        status=review["status"],
        transcription=review["transcription"], total_words=review["confirmed_words"],
        correct_words=review["matched_words"])
    db.add(session)
    db.flush()
    for m in review["mistakes"]:
        # Preserve the original kind and correction status without requiring a
        # schema migration on existing installations. History decodes the tag.
        kind = "harakat" if m["reason"] == "harakat" else m["type"]
        if m["corrected"]:
            kind = f"fixed_{kind}"
        detail = (m.get("harakat_errors") or [{}])[0]
        db.add(MistakeRecord(session_id=session.id, type=kind, ayah=m["ayah"],
                             word_index=m["word_index"], reference_word=m["word"],
                             letter=detail.get("letter", ""),
                             expected_vowel=detail.get("expected_vowel", ""),
                             heard_vowel=detail.get("heard_vowel", "")))
    user.last_surah = surah
    user.last_ayah = review["current_ayah"]
    db.commit()
    return {"session_id": session.id, **review}


@router.websocket("/recite/live")
async def recite_live(socket: WebSocket, db: Session = Depends(get_db),
                      transcriber=Depends(get_transcriber)):
    await socket.accept()
    tasks = []
    trace = None
    try:
        start = StartRecitation.model_validate(
            await asyncio.wait_for(socket.receive_json(), timeout=10))
        user = get_current_user(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=start.token), db)
        corpus = load_reference()
        reference = corpus.get(start.surah, {})
        if start.from_ayah not in reference:
            raise ValueError("Unknown starting ayah")
        if not (hasattr(transcriber, "transcribe_words") or hasattr(transcriber, "transcribe_guided_words")):
            raise ValueError("This backend does not support live speech recognition")
        window = {a: row["text"] for a, row in reference.items() if a >= start.from_ayah}
        if start.guided:
            if settings.recitation_trace:
                try:
                    trace = RecitationTrace(SAMPLE_RATE)
                except OSError:
                    logger.exception("Could not start local recitation trace")
            vocabulary = None if start.difficulty == MAX_DIFFICULTY else {
                word for verses in corpus.values() for row in verses.values() for word in row["words"]
            }
            tracker = GuidedRecitation(
                window, difficulty=start.difficulty, vocabulary=vocabulary, gate_mode=start.gate,
                trace_event=trace.event if trace else None,
            )
        else:
            tracker = LiveRecitation(window)
        # The client keeps its microphone off until the model has loaded.
        device = await asyncio.to_thread(transcriber.prepare_stream)
        await socket.send_json({"type": "ready", "device": device, "sample_rate": SAMPLE_RATE,
                                "engine": getattr(transcriber, "engine", "test"),
                                "guided": start.guided,
                                "difficulty": start.difficulty})
        if isinstance(tracker, GuidedRecitation):
            if trace is not None:
                trace.event("session_started", surah=start.surah, ayah=start.from_ayah,
                            difficulty=start.difficulty, gate=start.gate, device=device,
                            engine=getattr(transcriber, "engine", "unknown"), sample_rate=SAMPLE_RATE)
            await run_guided_session(socket, tracker, transcriber, trace)
            review = save_review(db, user, start.surah, start.from_ayah, tracker)
            if trace is not None:
                trace.event("finished", review=review)
            await socket.send_json({"type": "finished", **review})
            await socket.close()
            return
        buffer = AudioBuffer()

        async def receive_audio():
            while True:
                message = await asyncio.wait_for(socket.receive(), timeout=60)
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code", 1000))
                if message.get("bytes") is not None:
                    buffer.append(message["bytes"])
                elif message.get("text"):
                    control = json.loads(message["text"])
                    if not isinstance(control, dict) or control.get("type") != "stop":
                        raise ValueError("Unknown stream command")
                    buffer.stopped = True
                    buffer.changed.set()
                    return

        receiver = asyncio.create_task(receive_audio())
        recognizer = asyncio.create_task(run_recognition(socket, buffer, tracker, transcriber))
        tasks = [receiver, recognizer]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # Surface disconnects and worker failures immediately.
        await recognizer
        review = save_review(db, user, start.surah, start.from_ayah, tracker)
        await socket.send_json({"type": "finished", **review})
        await socket.close()
    except WebSocketDisconnect:
        if trace is not None:
            trace.event("disconnected")
    except (ValueError, ValidationError, HTTPException, asyncio.TimeoutError) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        if trace is not None:
            trace.event("session_error", error_type=type(exc).__name__)
        await socket.send_json({"type": "error", "message": detail or "Recitation connection timed out"})
        await socket.close(code=1008)
    except Exception:
        if trace is not None:
            trace.event("session_error", error_type="unexpected")
        logger.exception("Live recitation failed")
        await socket.send_json({"type": "error", "message": "Speech service unavailable. Check the backend and try again."})
        await socket.close(code=1011)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if trace is not None:
            trace.close()
