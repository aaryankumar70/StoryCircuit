"""Tests for continuous speaker-turn TTS synthesis, silence trimming, RMS leveling, and two-pass loudnorm."""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path
from typing import List

import numpy as np

from reelforge.audio import tts
from reelforge.audio.underscore import generate_ambient_underscore
from reelforge.models import BeatSpec, StoryPlan, VisualStyle, WordTiming
from reelforge.video.renderer import _measure_two_pass_loudnorm


def _write_tone_wav(path: Path, *, lead_sil_s: float, tone_s: float, tail_sil_s: float, amp: float) -> None:
    sr = 44100
    lead = np.zeros(int(lead_sil_s * sr), dtype=np.float32)
    t = np.linspace(0.0, tone_s, int(tone_s * sr), endpoint=False, dtype=np.float32)
    body = amp * np.sin(2.0 * np.pi * 240.0 * t)
    tail = np.zeros(int(tail_sil_s * sr), dtype=np.float32)
    samples = np.concatenate([lead, body, tail])
    pcm = np.clip(np.round(samples * 32767.0), -32768, 32767).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def test_single_narrator_synthesizes_one_continuous_turn_and_aligns_beats(tmp_path, monkeypatch):
    plan = StoryPlan(
        title="Continuous Voice Test",
        hook="On May 5, 1945 everything changed.",
        category="history",
        style=VisualStyle.EDITORIAL_DARK,
        beats=[
            BeatSpec(index=0, speaker="narrator", text="On May 5, 1945 everything changed.", visual_prompt="castle"),
            BeatSpec(index=1, speaker="narrator", text="The defense was led by U.S.", visual_prompt="soldiers"),
            BeatSpec(index=2, speaker="narrator", text="Captain Jack Lee held the gate.", visual_prompt="gate"),
        ],
    )

    synth_calls: List[str] = []

    async def fake_synth_turn(text: str, voice: str, rate: str, out_mp3: Path) -> List[WordTiming]:
        synth_calls.append(text)
        # Synthesize a dummy wav & encode to mp3 with 0.4s dead lead + 3.0s speech + 0.5s dead tail
        wav_src = out_mp3.with_suffix(".src.wav")
        _write_tone_wav(wav_src, lead_sil_s=0.40, tone_s=3.0, tail_sil_s=0.50, amp=0.18)
        subprocess.run(["ffmpeg", "-y", "-i", str(wav_src), str(out_mp3)], check=True, capture_output=True)
        # WordBoundary offsets relative to raw MP3 (starting at 0.40s)
        tokens = ["On", "May 5, 1945", "everything", "changed", "The", "defense", "was", "led", "by", "U.S.", "Captain", "Jack", "Lee", "held", "the", "gate"]
        out: List[WordTiming] = []
        t = 0.40
        for tok in tokens:
            out.append(WordTiming(word=tok, start_sec=t, end_sec=t + 0.16))
            t += 0.18
        return out

    monkeypatch.setattr(tts, "_synth_turn_edge", fake_synth_turn)

    narr_wav, words, dur = tts.synthesize_story_audio(plan, tmp_path)

    # All 3 same-speaker beats collapsed into 1 continuous TTS call
    assert len(synth_calls) == 1
    assert narr_wav.exists()
    # Dead lead (0.40s) and dead tail (0.50s) trimmed down cleanly
    assert 3.0 <= dur <= 3.7
    assert plan.beats[0].start_sec == 0.0
    assert plan.beats[0].end_sec == plan.beats[1].start_sec
    assert plan.beats[1].end_sec == plan.beats[2].start_sec
    assert plan.beats[2].end_sec == round(dur, 3)

    # Every beat got its exact words shifted for the trimmed leading silence
    b0_words = [w for w in words if w.start_sec < plan.beats[0].end_sec]
    b1_words = [w for w in words if plan.beats[1].start_sec <= w.start_sec < plan.beats[1].end_sec]
    b2_words = [w for w in words if w.start_sec >= plan.beats[2].start_sec]
    assert [w.word for w in b0_words] == ["On", "May 5, 1945", "everything", "changed"]
    assert [w.word for w in b1_words] == ["The", "defense", "was", "led", "by", "U.S."]
    assert [w.word for w in b2_words] == ["Captain", "Jack", "Lee", "held", "the", "gate"]


def test_speaker_turns_level_volume_and_fallback_cleanly(tmp_path, monkeypatch):
    plan = StoryPlan(
        title="Two Speaker Test",
        hook="Alex speaks then Maya responds.",
        category="mystery",
        style=VisualStyle.GRAPHIC_NOIR,
        beats=[
            BeatSpec(index=0, speaker="primary", text="First sentence by primary.", visual_prompt="a"),
            BeatSpec(index=1, speaker="primary", text="Second sentence by primary.", visual_prompt="b"),
            BeatSpec(index=2, speaker="secondary", text="Third sentence by secondary.", visual_prompt="c"),
        ],
    )

    async def fake_synth_turn(text: str, voice: str, rate: str, out_mp3: Path) -> List[WordTiming]:
        if "secondary" in text:
            raise RuntimeError("Simulated Edge-TTS drop on turn 1")
        wav_src = out_mp3.with_suffix(".src.wav")
        _write_tone_wav(wav_src, lead_sil_s=0.10, tone_s=2.0, tail_sil_s=0.10, amp=0.05)
        subprocess.run(["ffmpeg", "-y", "-i", str(wav_src), str(out_mp3)], check=True, capture_output=True)
        return []

    def fake_espeak(text: str, out_wav: Path) -> None:
        _write_tone_wav(out_wav, lead_sil_s=0.05, tone_s=1.2, tail_sil_s=0.05, amp=0.55)

    monkeypatch.setattr(tts, "_synth_turn_edge", fake_synth_turn)
    monkeypatch.setattr(tts, "_synth_turn_espeak", fake_espeak)

    narr_wav, words, dur = tts.synthesize_story_audio(plan, tmp_path)
    assert narr_wav.exists()
    assert len(words) > 0
    assert dur > 3.0

    # Verify both quiet primary turn (amp=0.05) and loud secondary turn (amp=0.55) leveled to consistent RMS
    with wave.open(str(narr_wav), "rb") as wf:
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    sr = 44100
    t0 = pcm[int(plan.beats[0].start_sec * sr) : int(plan.beats[1].end_sec * sr)]
    t1 = pcm[int(plan.beats[2].start_sec * sr) : int((dur - 0.35) * sr)]
    rms0 = 20.0 * np.log10(float(np.sqrt(np.mean(t0[np.abs(t0) > 0.01] ** 2))))
    rms1 = 20.0 * np.log10(float(np.sqrt(np.mean(t1[np.abs(t1) > 0.01] ** 2))))
    assert abs(rms0 - rms1) < 2.0


def test_two_pass_loudnorm_measurement_succeeds_on_padded_bgm(tmp_path):
    narr = tmp_path / "narr.wav"
    _write_tone_wav(narr, lead_sil_s=0.05, tone_s=3.0, tail_sil_s=0.25, amp=0.18)
    bgm = generate_ambient_underscore(3.3, tmp_path / "bgm.wav", beat_cut_times=[1.5])
    # Padded BGM must be >= narration duration so amix never drops out early
    assert tts._probe_duration(bgm) >= tts._probe_duration(narr)
    stats = _measure_two_pass_loudnorm(narr, bgm)
    assert stats is not None
    assert all(k in stats for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"))
