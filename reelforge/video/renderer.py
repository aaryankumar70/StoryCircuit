"""Unified 2D animated scene + FFmpeg subtitle/loudness mux renderer."""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional

from reelforge import config
from reelforge.models import StoryPlan, WordTiming
from reelforge.video.captions import write_word_synced_ass
from reelforge.visuals.scene2d import render_2d_scene_video

logger = logging.getLogger("reelforge.video.renderer")


def _measure_two_pass_loudnorm(
    narration_wav: Path,
    bgm_wav: Path,
    *,
    music_vol: float = 0.14,
) -> Optional[Dict[str, str]]:
    """Measure integrated loudness of the mixed audio so pass 2 applies constant linear gain."""
    fc = (
        f"[0:a]volume=1.0[narr];"
        f"[1:a]volume={music_vol:.3f}[mus];"
        f"[narr][mus]amix=inputs=2:duration=first:normalize=0,"
        f"loudnorm=I={config.TARGET_LUFS}:TP={config.MAX_TRUE_PEAK_DB}:LRA=8:print_format=json[aout]"
    )
    res = subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(narration_wav),
            "-i", str(bgm_wav),
            "-filter_complex", fc,
            "-map", "[aout]",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        return None
    matches = re.findall(r"\{\s*\"input_i\"\s*:[\s\S]*?\}", res.stderr or "")
    if not matches:
        return None
    try:
        stats = json.loads(matches[-1])
        required = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
        for key in required:
            val = float(stats[key])
            if not math.isfinite(val):
                return None
        return {k: str(stats[k]) for k in required}
    except Exception:
        return None


def render_short_video(
    plan: StoryPlan,
    narration_wav: Path,
    bgm_wav: Path,
    words: List[WordTiming],
    work_dir: Path,
    output_mp4: Path,
    duration_sec: Optional[float] = None,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> Path:
    """Render 30 FPS 2D world + character animation, burn word-synced captions, and normalize audio."""
    width = int(plan.target_width or config.VIDEO_WIDTH)
    height = int(plan.target_height or config.VIDEO_HEIGHT)
    est_dur = float(duration_sec or max((b.end_sec for b in plan.beats), default=10.0))

    video_only = work_dir / "video_silent.mp4"

    def _on_2d(done: int, total: int, desc: str) -> None:
        if on_progress:
            on_progress(done, total + 1, desc)

    render_2d_scene_video(
        plan=plan,
        words=words,
        work_dir=work_dir,
        out_mp4=video_only,
        duration_sec=est_dur,
        on_progress=_on_2d,
    )

    ass_path = write_word_synced_ass(
        words,
        work_dir / "captions.ass",
        style=plan.style,
        width=width,
        height=height,
    )
    ass_escaped = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")

    mux_timeout = max(300, int(est_dur * 5))
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    music_vol = 0.14
    ln_stats = _measure_two_pass_loudnorm(narration_wav, bgm_wav, music_vol=music_vol)
    if ln_stats is not None:
        loudnorm_filter = (
            f"loudnorm=I={config.TARGET_LUFS}:TP={config.MAX_TRUE_PEAK_DB}:LRA=8:"
            f"measured_I={ln_stats['input_i']}:measured_TP={ln_stats['input_tp']}:"
            f"measured_LRA={ln_stats['input_lra']}:measured_thresh={ln_stats['input_thresh']}:"
            f"offset={ln_stats['target_offset']}:linear=true"
        )
    else:
        loudnorm_filter = f"loudnorm=I={config.TARGET_LUFS}:TP={config.MAX_TRUE_PEAK_DB}:LRA=8"

    filter_complex = (
        f"[0:v]noise=alls=4:allf=t+u,subtitles='{ass_escaped}',format=yuv420p[vout];"
        f"[1:a]volume=1.0[narr];"
        f"[2:a]volume={music_vol:.3f}[mus];"
        f"[narr][mus]amix=inputs=2:duration=first:normalize=0,"
        f"{loudnorm_filter},"
        f"alimiter=limit=0.89[aout]"
    )

    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_only),
        "-i", str(narration_wav),
        "-i", str(bgm_wav),
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", config.VIDEO_ENCODE_PRESET,
        "-crf", str(config.VIDEO_CRF),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",
        "-ac", "2",
        "-movflags", "+faststart",
        "-shortest",
        str(output_mp4),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=mux_timeout)
    if on_progress:
        on_progress(100, 100, "Final mux & loudness")
    return output_mp4


render_video = render_short_video
