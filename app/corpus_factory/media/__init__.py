"""Media engine subpackage."""

from corpus_factory.media.base import (
    KeyframeRecord,
    MediaProbeInfo,
    MediaProvider,
    OcrPageResult,
    TrackProcessingResult,
    TranscriptionResult,
)
from corpus_factory.media.ffmpeg_tools import (
    MediaDecodeError,
    NoAudioTrackError,
    extract_wav_16k_mono,
    probe_media_info,
)
from corpus_factory.media.router import process_work_four_tracks
from corpus_factory.media.visual_sampler import (
    build_spatial_weight_mask,
    compute_grid_delta_metrics,
    compute_masked_dhash,
    resolve_frame_budget,
    sample_video_steady_keyframes,
    select_steady_keyframes_from_sequence,
)
from corpus_factory.media.whisper_engine import (
    build_whisper_transcribe_kwargs,
    should_route_visual_only,
    transcribe_wav_with_vad,
)

__all__ = [
    "KeyframeRecord",
    "MediaDecodeError",
    "MediaProbeInfo",
    "MediaProvider",
    "NoAudioTrackError",
    "OcrPageResult",
    "TrackProcessingResult",
    "TranscriptionResult",
    "build_spatial_weight_mask",
    "build_whisper_transcribe_kwargs",
    "compute_grid_delta_metrics",
    "compute_masked_dhash",
    "extract_wav_16k_mono",
    "probe_media_info",
    "process_work_four_tracks",
    "resolve_frame_budget",
    "sample_video_steady_keyframes",
    "select_steady_keyframes_from_sequence",
    "should_route_visual_only",
    "transcribe_wav_with_vad",
]
