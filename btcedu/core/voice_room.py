"""Put the synthetic narration into a studio, so it stops sounding like a booth.

ElevenLabs returns a dry close-microphone take: no room, no air, nothing
between the words. Next to a presenter standing in a studio that sounds as if
she was dubbed. The render therefore passes every chapter's narration through
a broadcast chain before it is laid under the picture:

* high-pass and a small cut in the boxy low mids, a little presence;
* gentle compression, as a desk microphone channel would have;
* a short small-room reflection (synthetic impulse response, RT60 ~0.3 s)
  mixed in quietly;
* a very low room tone, so the pauses are not digital silence;
* loudness back to the level the TTS stage normalised to.

The chain never changes the length of the audio, so word timings, key facts
and subtitles stay where they are. The output is an intermediate under
``render/voice/`` and is rebuilt only when the source or the settings change.
"""

from __future__ import annotations

import array
import hashlib
import json
import logging
import math
import random
import subprocess
import sys
import wave
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

VOICE_ROOM_VERSION = "1"
SAMPLE_RATE = 44100


@dataclass(frozen=True)
class VoiceRoomConfig:
    enabled: bool = False
    #: Share of the room reflection mixed under the direct voice.
    room_mix: float = 0.22
    #: Reverberation time of the synthetic room in seconds.
    room_seconds: float = 0.32
    #: Room tone amplitude (pink noise, linear). 0.0025 is about -58 dBFS.
    room_tone: float = 0.0025
    #: Integrated loudness of the result; the TTS stage levels takes to -15.
    target_lufs: float = -15.0

    @classmethod
    def from_render_config(cls, raw: dict | None) -> VoiceRoomConfig:
        data = dict((raw or {}).get("voice_room") or {})
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


def _impulse_response(path: Path, seconds: float) -> None:
    """A small studio: the direct sound, 8 ms of nothing, then a dark tail."""
    rng = random.Random(7)
    length = int(SAMPLE_RATE * (seconds + 0.15))
    tail = [
        rng.gauss(0.0, 1.0) * math.exp(-6.91 * (i / SAMPLE_RATE) / seconds) for i in range(length)
    ]
    for _ in range(3):
        tail = [
            0.25 * (tail[i - 1] if i else 0.0)
            + 0.5 * tail[i]
            + 0.25 * (tail[i + 1] if i + 1 < length else 0.0)
            for i in range(length)
        ]
    pre_delay = int(SAMPLE_RATE * 0.008)
    ir = [0.0] * (length + pre_delay)
    ir[0] = 1.0
    for i, v in enumerate(tail):
        ir[pre_delay + i] += v * 0.035
    peak = max(abs(v) for v in ir)
    pcm = array.array("h", (int(v / peak * 32000) for v in ir))
    if sys.byteorder == "big":
        pcm.byteswap()
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm.tobytes())


def filter_graph(config: VoiceRoomConfig, duration: float) -> str:
    return (
        f"[0:a]aformat=sample_rates={SAMPLE_RATE}:channel_layouts=mono,"
        "highpass=f=90,equalizer=f=250:t=q:w=1:g=-2,"
        "equalizer=f=3200:t=q:w=1.2:g=1.5,deesser=i=0.3,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=120:makeup=1.5,"
        "asplit[direct][send];"
        f"[1:a]aformat=sample_rates={SAMPLE_RATE}:channel_layouts=mono[ir];"
        "[send][ir]afir=dry=0:wet=10:irgain=1[room];"
        f"[direct][room]amix=inputs=2:weights=1 {config.room_mix}:normalize=0"
        ":duration=first[voice];"
        f"anoisesrc=color=pink:amplitude={config.room_tone}:sample_rate={SAMPLE_RATE}"
        ":seed=24,lowpass=f=6000[tone];"
        "[voice][tone]amix=inputs=2:weights=1 1:normalize=0:duration=first,"
        f"loudnorm=I={config.target_lufs}:TP=-1.5:LRA=11,"
        f"aresample={SAMPLE_RATE},asetpts=N/SR/TB,apad=whole_dur={duration:.6f},"
        f"atrim=duration={duration:.6f}[out]"
    )


def _duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    try:
        return float(json.loads(out.stdout)["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def studio_voice(source: Path, out_dir: Path, config: VoiceRoomConfig) -> Path:
    """The narration *source* as heard in the studio, or *source* if disabled.

    Any failure falls back to the dry narration: a missing room is a cosmetic
    loss, a missing bulletin is not.
    """
    from btcedu.core.render_guard import UnknownRenderInputError
    from btcedu.services.ffmpeg_service import _run_ffmpeg

    source = Path(source)
    if not config.enabled or not source.is_file():
        return source
    digest = hashlib.sha256()
    digest.update(source.read_bytes())
    digest.update(json.dumps([VOICE_ROOM_VERSION, asdict(config)], sort_keys=True).encode())
    target = Path(out_dir) / f"{source.stem}.{digest.hexdigest()[:16]}.wav"
    if target.is_file() and target.stat().st_size > 0:
        return target
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        ir = out_dir / f"room_{config.room_seconds:.2f}.wav"
        if not ir.is_file():
            _impulse_response(ir, config.room_seconds)
        partial = target.with_name(f".{target.name}")
        before = _duration(source)
        if before <= 0:
            raise RuntimeError("source duration unknown")
        code, stderr = _run_ffmpeg(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(source),
                "-i",
                str(ir),
                "-filter_complex",
                filter_graph(config, before),
                "-map",
                "[out]",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                str(partial),
            ],
            timeout=600,
        )
        if code != 0:
            raise RuntimeError(stderr.strip()[-300:] or f"ffmpeg exit {code}")
        after = _duration(partial)
        if abs(before - after) > 0.01:
            raise RuntimeError(f"length changed from {before:.3f}s to {after:.3f}s")
        partial.replace(target)
        return target
    except UnknownRenderInputError:
        raise
    except Exception as exc:  # noqa: BLE001 - the dry take is still a bulletin
        logger.warning("Studio voice for %s failed, using the dry take: %s", source.name, exc)
        return source
