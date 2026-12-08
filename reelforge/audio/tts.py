"""Continuous speaker-turn TTS synthesis using Edge-TTS with exact WordBoundary alignment and clean fallbacks."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import edge_tts
import numpy as np

from reelforge import config
from reelforge.models import StoryPlan, WordTiming

logger = logging.getLogger("reelforge.audio.tts")

BEAT_GAP_SEC = 0.16
TURN_GAP_SEC = 0.14
TAIL_SILENCE_SEC = 0.35
_SAMPLE_RATE = 44100


@dataclass
class _SpeakerTurn:
    voice: str
    speaker: str
    beat_indices: List[int]


def _clean_tts_text(text: str) -> str:
    """Strip markdown formatting while keeping spoken punctuation intact."""
    cleaned = re.sub(r"[*_`~#]+", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "Story segment."


def _subtokens(text: str) -> List[str]:
    """Normalize text into alphanumeric sub-tokens for Edge-TTS WordBoundary alignment."""
    normalized = re.sub(r"(?<=\d),(?=\d)", "", text or "")
    return re.findall(r"[A-Za-z0-9]+", normalized.lower())


def _probe_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
    return max(0.2, float((res.stdout or "0").strip() or 0.2))


def _group_speaker_turns(plan: StoryPlan) -> List[_SpeakerTurn]:
    """Group consecutive beats sharing the same TTS voice into continuous turns."""
    turns: List[_SpeakerTurn] = []
    for idx, beat in enumerate(plan.beats):
        voice = config.TTS_VOICE_SECONDARY if beat.speaker == "secondary" else config.TTS_VOICE_PRIMARY
        if turns and turns[-1].voice == voice and turns[-1].speaker == beat.speaker:
            turns[-1].beat_indices.append(idx)
        else:
            turns.append(_SpeakerTurn(voice=voice, speaker=beat.speaker, beat_indices=[idx]))
    return turns


async def _synth_turn_edge(
    text: str,
    voice: str,
    rate: str,
    out_mp3: Path,
) -> List[WordTiming]:
    """Synthesize one continuous turn atomically so partial streams never corrupt audio."""
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, boundary="WordBoundary")
    audio_buf = bytearray()
    timings: List[WordTiming] = []
    async for chunk in communicate.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio_buf.extend(chunk["data"])
        elif ctype == "WordBoundary":
            start_s = float(chunk.get("offset", 0)) / 10_000_000.0
            dur_s = max(0.06, float(chunk.get("duration", 0)) / 10_000_000.0)
            word_txt = str(chunk.get("text", "")).strip()
            if word_txt:
                timings.append(WordTiming(word=word_txt, start_sec=start_s, end_sec=start_s + dur_s))
    if len(audio_buf) <= 500:
        raise RuntimeError(f"Edge-TTS returned insufficient audio ({len(audio_buf)} bytes)")
    part_mp3 = out_mp3.with_suffix(".part.mp3")
    part_mp3.write_bytes(bytes(audio_buf))
    part_mp3.replace(out_mp3)
    return timings


async def _synth_all_turns_edge(
    plan: StoryPlan,
    turns: List[_SpeakerTurn],
    audio_dir: Path,
) -> Dict[int, Tuple[bool, List[WordTiming]]]:
    """Synthesize all speaker turns in a single event loop with bounded retries."""
    results: Dict[int, Tuple[bool, List[WordTiming]]] = {}
    for t_idx, turn in enumerate(turns):
        spoken = " ".join(_clean_tts_text(plan.beats[i].text) for i in turn.beat_indices)
        raw_mp3 = audio_dir / f"turn_{t_idx:03d}.mp3"
        ok = False
        raw_words: List[WordTiming] = []
        for attempt in range(3):
            try:
                raw_words = await _synth_turn_edge(spoken, turn.voice, config.TTS_RATE, raw_mp3)
                if raw_mp3.exists() and raw_mp3.stat().st_size > 500:
                    ok = True
                    break
            except Exception as exc:
                logger.warning("Edge-TTS attempt %s failed on turn %s: %s", attempt + 1, t_idx, exc)
                await asyncio.sleep(0.5 * (attempt + 1))
        results[t_idx] = (ok, raw_words)
    return results


def _fallback_proportional_timings(text: str, start_offset: float, duration: float, speaker: str) -> List[WordTiming]:
    words = [w for w in text.split() if w.strip()]
    if not words:
        return []
    weights = [max(2, len(w.strip(".,!?;:\"'"))) for w in words]
    total_w = sum(weights)
    cursor = start_offset
    usable = max(0.2, duration - 0.04)
    out: List[WordTiming] = []
    for w, wt in zip(words, weights):
        seg = usable * (wt / total_w)
        out.append(WordTiming(word=w, start_sec=round(cursor, 3), end_sec=round(cursor + seg, 3), speaker=speaker))
        cursor += seg
    return out


def _synth_turn_espeak(text: str, out_wav: Path) -> None:
    tmp_wav = out_wav.with_suffix(".espeak.wav")
    subprocess.run(
        ["espeak-ng", "-s", "155", "-w", str(tmp_wav), _clean_tts_text(text)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(tmp_wav), "-ar", str(_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(out_wav)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    tmp_wav.unlink(missing_ok=True)


def _trim_and_level_turn_wav(wav_path: Path, *, target_rms_db: float = -18.0) -> Tuple[float, float]:
    """Trim dead leading/trailing silence (preserving breath head/tail) and level active speech RMS.

    Returns (trimmed_leading_sec, final_duration_sec).
    """
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        return 0.0, 0.2

    win = max(1, int(0.01 * sr))  # 10ms energy windows
    trimmed_lead_sec = 0.0
    pad_count = (-len(samples)) % win
    padded = np.pad(samples, (0, pad_count)) if pad_count else samples
    frames = padded.reshape(-1, win)
    rms_per_win = np.sqrt(np.mean(frames * frames, axis=1))
    # -46 dBFS speech presence threshold
    active_idx = np.flatnonzero(rms_per_win > 0.005)

    if active_idx.size > 0:
        lead_keep = int(0.05 * sr)
        tail_keep = int(0.10 * sr)
        start_sample = max(0, int(active_idx[0]) * win - lead_keep)
        end_sample = min(len(samples), (int(active_idx[-1]) + 1) * win + tail_keep)
        if end_sample - start_sample >= int(0.15 * sr):
            trimmed_lead_sec = start_sample / float(sr)
            samples = samples[start_sample:end_sample]

    # Measure active speech RMS (ignoring silent gaps) so every turn/speaker has consistent volume
    active_samples = samples[np.abs(samples) > 0.01]
    if active_samples.size > int(0.05 * sr):
        speech_rms = float(np.sqrt(np.mean(active_samples * active_samples)))
    else:
        speech_rms = float(np.sqrt(np.mean(samples * samples)))

    if speech_rms > 1e-5:
        target_rms = 10.0 ** (target_rms_db / 20.0)
        gain = min(4.0, max(0.25, target_rms / speech_rms))
        samples = samples * gain

    # Soft peak ceiling (-1.5 dBFS) so loud plosives never clip before final mux
    peak = float(np.max(np.abs(samples)))
    max_peak = 0.84
    if peak > max_peak:
        samples = samples * (max_peak / peak)

    pcm = np.clip(np.round(samples * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    return trimmed_lead_sec, len(pcm) / float(sr)


def _assign_turn_words_to_beats(
    plan: StoryPlan,
    turn: _SpeakerTurn,
    turn_words: List[WordTiming],
    turn_start_sec: float,
    turn_dur_sec: float,
) -> List[WordTiming]:
    """Map continuous turn WordBoundary timings back onto each beat in the turn."""
    beat_indices = turn.beat_indices
    if not beat_indices:
        return []

    if not turn_words:
        # Proportional fallback across beats in this turn
        weights = [max(1, len(_clean_tts_text(plan.beats[i].text))) for i in beat_indices]
        total_w = sum(weights)
        cursor = turn_start_sec
        out: List[WordTiming] = []
        for idx_pos, b_idx in enumerate(beat_indices):
            beat = plan.beats[b_idx]
            seg = turn_dur_sec * (weights[idx_pos] / total_w)
            beat.start_sec = round(cursor, 3)
            out.extend(_fallback_proportional_timings(_clean_tts_text(beat.text), cursor, seg, beat.speaker))
            cursor += seg
            beat.end_sec = round(cursor, 3)
        return out

    # Cumulative alphanumeric sub-token alignment across beats
    beat_tok_counts = [max(1, len(_subtokens(_clean_tts_text(plan.beats[i].text)))) for i in beat_indices]
    total_beat_toks = sum(beat_tok_counts)
    wb_tok_counts = [max(1, len(_subtokens(w.word))) for w in turn_words]
    total_wb_toks = sum(wb_tok_counts)
    scale = (total_wb_toks / float(total_beat_toks)) if total_beat_toks > 0 else 1.0

    per_beat_words: List[List[WordTiming]] = [[] for _ in beat_indices]
    wb_cursor = 0
    cum_beat_toks = 0
    cum_wb_toks = 0
    n_wbs = len(turn_words)

    for pos in range(len(beat_indices)):
        cum_beat_toks += beat_tok_counts[pos]
        if pos == len(beat_indices) - 1:
            while wb_cursor < n_wbs:
                per_beat_words[pos].append(turn_words[wb_cursor])
                wb_cursor += 1
            break

        target_wb_cum = cum_beat_toks * scale
        remaining_beats = len(beat_indices) - 1 - pos
        while wb_cursor < n_wbs - remaining_beats:
            next_tok = wb_tok_counts[wb_cursor]
            # Stop before consuming a token that pushes us past the beat boundary more than staying here
            if per_beat_words[pos] and abs((cum_wb_toks + next_tok) - target_wb_cum) > abs(cum_wb_toks - target_wb_cum):
                break
            per_beat_words[pos].append(turn_words[wb_cursor])
            cum_wb_toks += next_tok
            wb_cursor += 1

    # Compute exact beat boundaries at the natural midpoint between consecutive beats' speech
    turn_end_sec = turn_start_sec + turn_dur_sec
    beat_starts: List[float] = [turn_start_sec]
    for pos in range(1, len(beat_indices)):
        prev_words = per_beat_words[pos - 1]
        cur_words = per_beat_words[pos]
        if prev_words and cur_words:
            mid = 0.5 * (prev_words[-1].end_sec + cur_words[0].start_sec)
        elif cur_words:
            mid = max(beat_starts[-1] + 0.15, cur_words[0].start_sec - 0.04)
        elif prev_words:
            mid = min(turn_end_sec - 0.15, prev_words[-1].end_sec + 0.04)
        else:
            mid = beat_starts[-1] + (turn_dur_sec / len(beat_indices))
        mid = max(beat_starts[-1] + 0.15, min(turn_end_sec - 0.15 * (len(beat_indices) - pos), mid))
        beat_starts.append(mid)

    out_words: List[WordTiming] = []
    for pos, b_idx in enumerate(beat_indices):
        beat = plan.beats[b_idx]
        b_start = beat_starts[pos]
        b_end = beat_starts[pos + 1] if pos + 1 < len(beat_indices) else turn_end_sec
        beat.start_sec = round(b_start, 3)
        beat.end_sec = round(b_end, 3)

        b_words = per_beat_words[pos]
        if b_words:
            for w in b_words:
                s = round(max(turn_start_sec, min(w.start_sec, turn_end_sec - 0.05)), 3)
                e = round(max(s + 0.06, min(w.end_sec, turn_end_sec)), 3)
                out_words.append(WordTiming(word=w.word, start_sec=s, end_sec=e, speaker=beat.speaker))
        else:
            out_words.extend(_fallback_proportional_timings(_clean_tts_text(beat.text), b_start, max(0.2, b_end - b_start), beat.speaker))

    return out_words


def synthesize_story_audio(
    plan: StoryPlan,
    work_dir: Path,
) -> Tuple[Path, List[WordTiming], float]:
    """Synthesize continuous speaker-turn narration so voice, pacing, and volume stay consistent.

    Returns (narration_wav_path, word_timings, total_duration_sec).
    """
    audio_dir = work_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    turns = _group_speaker_turns(plan)
    edge_results: Dict[int, Tuple[bool, List[WordTiming]]] = {}
    if config.TTS_ENGINE == "edge" and turns:
        try:
            edge_results = asyncio.run(_synth_all_turns_edge(plan, turns, audio_dir))
        except Exception as exc:
            logger.warning("Edge-TTS batch failed (%s); using espeak-ng fallback.", exc)

    turn_wavs: List[Path] = []
    all_words: List[WordTiming] = []
    cursor_sec = 0.0

    gap_wav: Optional[Path] = None
    if len(turns) > 1:
        gap_wav = audio_dir / "turn_gap.wav"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "lavfi",
                "-i", f"anullsrc=r={_SAMPLE_RATE}:cl=mono",
                "-t", f"{TURN_GAP_SEC:.3f}",
                "-c:a", "pcm_s16le",
                str(gap_wav),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )

    for t_idx, turn in enumerate(turns):
        raw_mp3 = audio_dir / f"turn_{t_idx:03d}.mp3"
        turn_wav = audio_dir / f"turn_{t_idx:03d}.wav"
        spoken = " ".join(_clean_tts_text(plan.beats[i].text) for i in turn.beat_indices)

        ok_edge, raw_words = edge_results.get(t_idx, (False, []))
        used_edge = False
        if ok_edge and raw_mp3.exists():
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", str(raw_mp3),
                        "-ar", str(_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le",
                        str(turn_wav),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=45,
                )
                if _probe_duration(turn_wav) >= 0.2:
                    used_edge = True
            except Exception as exc:
                logger.warning("FFmpeg decode failed for Edge-TTS turn %s: %s", t_idx, exc)

        if not used_edge:
            _synth_turn_espeak(spoken, turn_wav)
            raw_words = []

        lead_trim_sec, dur = _trim_and_level_turn_wav(turn_wav)

        # Shift turn WordBoundary timings to match trimmed WAV and global cursor
        shifted_words: List[WordTiming] = []
        for wt in raw_words:
            s = max(0.0, wt.start_sec - lead_trim_sec)
            e = max(s + 0.06, wt.end_sec - lead_trim_sec)
            if s < dur - 0.03:
                shifted_words.append(
                    WordTiming(
                        word=wt.word,
                        start_sec=round(cursor_sec + s, 3),
                        end_sec=round(cursor_sec + min(e, dur), 3),
                        speaker=turn.speaker,
                    )
                )

        all_words.extend(_assign_turn_words_to_beats(plan, turn, shifted_words, cursor_sec, dur))
        turn_wavs.append(turn_wav)
        cursor_sec += dur
        if t_idx < len(turns) - 1 and gap_wav is not None:
            turn_wavs.append(gap_wav)
            cursor_sec += TURN_GAP_SEC
            plan.beats[turn.beat_indices[-1]].end_sec = round(cursor_sec, 3)

    tail_wav = audio_dir / "tail.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"anullsrc=r={_SAMPLE_RATE}:cl=mono",
            "-t", f"{TAIL_SILENCE_SEC:.3f}",
            "-c:a", "pcm_s16le",
            str(tail_wav),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    turn_wavs.append(tail_wav)
    cursor_sec += TAIL_SILENCE_SEC
    if plan.beats:
        plan.beats[-1].end_sec = round(cursor_sec, 3)

    narration_wav = audio_dir / "narration.wav"
    if len(turn_wavs) == 1:
        narration_wav.write_bytes(turn_wavs[0].read_bytes())
    else:
        concat_txt = audio_dir / "concat.txt"
        concat_txt.write_text(
            "\n".join(f"file '{p.as_posix()}'" for p in turn_wavs),
            encoding="utf-8",
        )
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:a", "pcm_s16le", str(narration_wav)],
            check=True,
            capture_output=True,
            timeout=max(60, len(turn_wavs) * 4),
        )

    total_dur = _probe_duration(narration_wav)
    if plan.beats:
        plan.beats[-1].end_sec = round(total_dur, 3)

    words_json = work_dir / "words.json"
    words_json.write_text(
        json.dumps([w.model_dump() for w in all_words], indent=2),
        encoding="utf-8",
    )
    return narration_wav, all_words, total_dur
