"""
services/diarization_service.py
───────────────────────────────
Acoustic speaker diarization using pyannote.audio (4.x compatible).
Preloads 16kHz PCM WAV audio into a Torch waveform dict to avoid Windows
torchcodec FFmpeg DLL issues, and aligns acoustic clusters back onto real
Google Meet DOM speaker names when available.
"""

import os
import threading
import wave
from pathlib import Path

import numpy as np

from config import DIARIZATION_MODEL, HF_TOKEN

_pipeline = None
_pipeline_lock = threading.Lock()
_warned_no_token = False


def is_configured() -> bool:
    """Return True when HF_TOKEN is set and pyannote.audio is importable."""
    token = (os.getenv("HF_TOKEN") or HF_TOKEN or "").strip()
    if not token:
        return False
    try:
        import pyannote.audio  # noqa: F401
        return True
    except ImportError:
        return False


def _get_pipeline():
    """Lazy-load and cache the PyAnnote diarization pipeline."""
    global _pipeline, _warned_no_token
    if _pipeline is not None:
        return _pipeline

    token = (os.getenv("HF_TOKEN") or HF_TOKEN or "").strip()
    if not token:
        if not _warned_no_token:
            print("[Diarization] HF_TOKEN not set -- skipping acoustic diarization.")
            _warned_no_token = True
        return None

    with _pipeline_lock:
        if _pipeline is not None:
            return _pipeline

        import torch
        from pyannote.audio import Pipeline

        model_id = (os.getenv("DIARIZATION_MODEL") or DIARIZATION_MODEL).strip()
        print(f"[Diarization] Loading pipeline: {model_id}...")
        pipeline = Pipeline.from_pretrained(model_id, token=token)
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        pipeline.to(device)
        _pipeline = pipeline
        print(f"[Diarization] Pipeline ready on {device}.")
        return _pipeline


def _load_wav_as_waveform(wav_path: str) -> dict | None:
    """Load a PCM WAV file via stdlib wave -> {'waveform': Tensor, 'sample_rate': int}."""
    import torch

    with wave.open(wav_path, "rb") as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        if nframes == 0 or framerate <= 0:
            return None
        duration = nframes / float(framerate)
        if duration < 0.5:
            return None
        raw = wf.readframes(nframes)

    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if nchannels > 1:
        samples = samples.reshape(-1, nchannels).T
    else:
        samples = samples.reshape(1, -1)

    return {
        "waveform":    torch.from_numpy(np.ascontiguousarray(samples)),
        "sample_rate": framerate,
    }


def _extract_annotation(output):
    """Handle both pyannote 4.x DiarizeOutput and 3.x Annotation objects."""
    if hasattr(output, "exclusive_speaker_diarization") and output.exclusive_speaker_diarization is not None:
        return output.exclusive_speaker_diarization
    if hasattr(output, "speaker_diarization") and output.speaker_diarization is not None:
        return output.speaker_diarization
    return output


def diarize_audio(
    wav_path: str,
    num_speakers: int | None = None,
    min_speakers: int | None = None,
    max_speakers: int | None = None,
) -> list[dict]:
    """
    Run PyAnnote speaker diarization on a WAV file and return ordered speaker turns:
    [{"start": float, "end": float, "speaker": "SPEAKER_00"}, ...]
    """
    if not Path(wav_path).exists():
        return []

    pipeline = _get_pipeline()
    if pipeline is None:
        return []

    audio_input = _load_wav_as_waveform(wav_path)
    if audio_input is None:
        return []

    kwargs = {}
    if num_speakers is not None:
        kwargs["num_speakers"] = num_speakers
    if min_speakers is not None:
        kwargs["min_speakers"] = min_speakers
    if max_speakers is not None:
        kwargs["max_speakers"] = max_speakers

    output = pipeline(audio_input, **kwargs)
    annotation = _extract_annotation(output)

    turns: list[dict] = []
    for turn, _, label in annotation.itertracks(yield_label=True):
        turns.append({
            "start":   round(float(turn.start), 2),
            "end":     round(float(turn.end), 2),
            "speaker": str(label),
        })
    return turns


def _find_best_cluster(seg_start: float, seg_end: float, turns: list[dict]) -> str | None:
    """Find the acoustic speaker cluster with largest overlap (or closest within 1s)."""
    best_label = None
    best_overlap = 0.0

    for turn in turns:
        overlap = min(seg_end, turn["end"]) - max(seg_start, turn["start"])
        if overlap > best_overlap:
            best_overlap = overlap
            best_label = turn["speaker"]

    if best_label is not None:
        return best_label

    seg_mid = (seg_start + seg_end) / 2.0
    nearest_dist = 1.0
    for turn in turns:
        if turn["start"] <= seg_mid <= turn["end"]:
            return turn["speaker"]
        dist = min(abs(seg_mid - turn["start"]), abs(seg_mid - turn["end"]))
        if dist < nearest_dist:
            nearest_dist = dist
            best_label = turn["speaker"]

    return best_label


def align_speakers(segments: list[dict], turns: list[dict]) -> list[dict]:
    """
    Reconcile acoustic diarization turns (`SPEAKER_00`, `SPEAKER_01`, ...) with
    existing transcript segments:
      - Preserves and propagates real DOM speaker names onto matching clusters.
      - Replaces remaining acoustic clusters / 'unknown' labels with 'Speaker 1', 'Speaker 2', ...
    """
    if not segments or not turns:
        return [dict(s) for s in segments]

    seg_clusters: list[str | None] = []
    cluster_order: list[str] = []
    dom_votes: dict[tuple[str, str], float] = {}

    for seg in segments:
        s_start = float(seg.get("start", 0.0))
        s_end = max(s_start + 0.1, float(seg.get("end", s_start)))
        cluster = _find_best_cluster(s_start, s_end, turns)
        seg_clusters.append(cluster)

        if cluster and cluster not in cluster_order:
            cluster_order.append(cluster)

        dom_spk = (seg.get("speaker") or "unknown").strip()
        if cluster and dom_spk and dom_spk.lower() != "unknown":
            duration = s_end - s_start
            key = (cluster, dom_spk)
            dom_votes[key] = dom_votes.get(key, 0.0) + duration

    # 1-to-1 greedy assignment: strongest overlap pairs each DOM name to a cluster
    cluster_to_name: dict[str, str] = {}
    used_names: set[str] = set()
    for (cluster, dom_spk), _score in sorted(dom_votes.items(), key=lambda x: x[1], reverse=True):
        if cluster not in cluster_to_name and dom_spk not in used_names:
            cluster_to_name[cluster] = dom_spk
            used_names.add(dom_spk)

    # Number any remaining unmapped acoustic clusters cleanly ("Speaker 1", "Speaker 2", ...)
    next_num = 1
    for cluster in cluster_order:
        if cluster not in cluster_to_name:
            while f"Speaker {next_num}" in used_names:
                next_num += 1
            label = f"Speaker {next_num}"
            cluster_to_name[cluster] = label
            used_names.add(label)
            next_num += 1

    aligned: list[dict] = []
    for seg, cluster in zip(segments, seg_clusters):
        updated = dict(seg)
        if cluster and cluster in cluster_to_name:
            updated["speaker"] = cluster_to_name[cluster]
        aligned.append(updated)
    return aligned
