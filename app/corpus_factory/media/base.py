"""Abstract MediaProvider contract and data models for four-track media translation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from corpus_factory.models import SubtitleSegment


@dataclass(frozen=True)
class MediaProbeInfo:
    streams: set[str]
    duration_sec: float
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class KeyframeRecord:
    index: int
    timestamp_sec: float
    path: Path
    change_score: float
    dhash_int: int
    ocr_text: str = ""


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    segments: list[SubtitleSegment]
    language: str
    duration_sec: float
    vad_speech_ratio: float
    is_visual_only: bool
    discarded_hallucination: bool = False
    model_id: str = ""
    device_used: str = ""


@dataclass(frozen=True)
class OcrPageResult:
    index: int
    image_path: Path
    text: str
    char_count: int


@dataclass
class TrackProcessingResult:
    content_type: str  # "image_carousel" | "speech_standard" | "visual_demo" | "visual_only"
    subtitle_source: str  # "subtitle_direct" | "whisper" | "skipped" | "discarded_low_vad"
    vad_speech_ratio: float
    transcript_text: str
    transcript_chars: int
    segments: list[SubtitleSegment] = field(default_factory=list)
    keyframes: list[KeyframeRecord] = field(default_factory=list)
    image_pages: list[OcrPageResult] = field(default_factory=list)
    ocr_status: str = "skipped"
    ocr_chars: int = 0
    media_archived_path: Path | None = None
    markdown_body: str = ""
    skipped_audio_video: bool = False
    low_word_filter_exempt: bool = False


class MediaProvider(ABC):
    """Standard interface for local media inspection, VAD ASR, OCR, and visual sampling."""

    @abstractmethod
    def probe_media(self, media_path: Path) -> MediaProbeInfo:
        ...

    @abstractmethod
    def extract_audio_wav(self, video_path: Path, wav_path: Path) -> Path:
        ...

    @abstractmethod
    def transcribe_with_vad(
        self,
        wav_path: Path,
        *,
        language: str = "auto",
        model_id: str = "large-v3-turbo",
    ) -> TranscriptionResult:
        ...

    @abstractmethod
    def sample_steady_keyframes(
        self,
        video_path: Path,
        out_dir: Path,
        *,
        duration_sec: float,
        max_frames: int | None = None,
    ) -> list[KeyframeRecord]:
        ...

    @abstractmethod
    def extract_ocr(self, image_paths: list[Path]) -> list[OcrPageResult]:
        ...

    @abstractmethod
    def compose_contact_sheets(self, keyframes: list[KeyframeRecord], out_dir: Path) -> list[Path]:
        ...
