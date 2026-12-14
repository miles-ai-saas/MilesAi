"""视频解析的合并/降级：音轨与关键帧任一失败都不应打断入库。"""

from __future__ import annotations

import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from miles_ai.rag.parse import audio_parser, video_parser

_REAL_TIMEOUT = subprocess.TimeoutExpired


def _fake_subprocess(run):
    """subprocess 替身：必须带 TimeoutExpired，否则 except 分支取属性就 AttributeError。"""
    return SimpleNamespace(run=run, TimeoutExpired=_REAL_TIMEOUT)


def _patch_which(monkeypatch, available: set[str]) -> None:
    monkeypatch.setattr(
        video_parser,
        "shutil",
        SimpleNamespace(which=lambda name: f"/usr/bin/{name}" if name in available else None),
    )


def _patch_extractors(monkeypatch, *, audio: bytes | None = None, frames: list[bytes] | None = None) -> list[list[str]]:
    """替换抽音轨/抽帧，记录传入的 ext（用于验证扩展名归一化）。"""
    seen: list[list[str]] = []

    def fake_audio(data: bytes, ext: str) -> bytes | None:
        seen.append(["audio", ext])
        return audio

    def fake_frames(data: bytes, ext: str, *, max_frames: int) -> list[bytes]:
        seen.append(["frames", ext])
        return frames or []

    monkeypatch.setattr(video_parser, "_extract_audio_wav", fake_audio)
    monkeypatch.setattr(video_parser, "_extract_key_frames", fake_frames)
    return seen


def test_unknown_extension_is_normalised_to_mp4(monkeypatch):
    seen = _patch_extractors(monkeypatch)
    video_parser.parse_video(b"\x00", "clip.avi")
    assert seen == [["audio", ".mp4"], ["frames", ".mp4"]]


def test_extension_less_filename_defaults_to_mp4(monkeypatch):
    seen = _patch_extractors(monkeypatch)
    video_parser.parse_video(b"\x00", "clip")
    assert seen[0][1] == ".mp4"


def test_known_extension_is_kept(monkeypatch):
    seen = _patch_extractors(monkeypatch)
    video_parser.parse_video(b"\x00", "clip.MKV")
    assert seen[0][1] == ".mkv"


def test_audio_and_frames_are_merged(monkeypatch):
    _patch_extractors(monkeypatch, audio=b"wav-bytes", frames=[b"jpeg-1", b"jpeg-2"])

    with (
        patch.object(audio_parser, "parse_audio", return_value="[音频转写 · x]\n\n讲的是退货流程"),
        patch.object(video_parser, "parse_image", side_effect=lambda data, name: f"文字-{name}"),
    ):
        text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert "讲的是退货流程" in text
    assert "[视频关键帧 1 · demo.mp4]" in text
    assert "[视频关键帧 2 · demo.mp4]" in text
    # 音轨在前、关键帧在后，用空行分隔
    assert text.index("讲的是退货流程") < text.index("视频关键帧 1")


def test_audio_placeholder_is_dropped(monkeypatch):
    _patch_extractors(monkeypatch, audio=b"wav-bytes")

    with patch.object(audio_parser, "parse_audio", return_value="[音频 · demo.mp4]\n未能转写音频内容。"):
        text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert text.startswith("[视频 · demo.mp4]")


def test_frame_placeholder_is_dropped(monkeypatch):
    _patch_extractors(monkeypatch, frames=[b"jpeg-1"])

    with patch.object(video_parser, "parse_image", return_value="[图片 · f]\n未能识别图中文字。x"):
        text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert text.startswith("[视频 · demo.mp4]")


def test_transcription_failure_keeps_frames(monkeypatch, caplog):
    """缺 Pillow / Whisper 异常只丢该来源，关键帧文字仍要入库。"""
    _patch_extractors(monkeypatch, audio=b"wav-bytes", frames=[b"jpeg-1"])

    with (
        patch.object(audio_parser, "parse_audio", side_effect=RuntimeError("whisper 崩了")),
        patch.object(video_parser, "parse_image", return_value="画面文字"),
        caplog.at_level(logging.WARNING),
    ):
        text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert "画面文字" in text
    assert any("音轨转写失败" in r.getMessage() for r in caplog.records)
    assert any(r.exc_info for r in caplog.records)


def test_frame_ocr_failure_keeps_other_frames_and_audio(monkeypatch, caplog):
    """单帧 OCR 异常（如未装 Pillow 抛 RuntimeError）不能中断整段视频。"""
    _patch_extractors(monkeypatch, audio=b"wav-bytes", frames=[b"bad", b"good"])

    def fake_parse_image(data: bytes, name: str) -> str:
        if data == b"bad":
            raise RuntimeError("图片解析需要安装 Pillow")
        return "第二帧文字"

    with (
        patch.object(audio_parser, "parse_audio", return_value="音轨文字"),
        patch.object(video_parser, "parse_image", side_effect=fake_parse_image),
        caplog.at_level(logging.WARNING),
    ):
        text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert "音轨文字" in text
    assert "第二帧文字" in text
    assert any("关键帧 OCR 失败" in r.getMessage() for r in caplog.records)


def test_no_parts_falls_back_to_placeholder(monkeypatch):
    _patch_extractors(monkeypatch)
    _patch_which(monkeypatch, {"ffmpeg"})

    text = video_parser.parse_video(b"\x00", "demo.mp4")

    assert text.startswith("[视频 · demo.mp4]")
    assert "日志" in text


# ── _extract_audio_wav 失败形态 ─────────────────────────────


def test_audio_extract_returns_none_without_ffmpeg(monkeypatch):
    _patch_which(monkeypatch, set())
    assert video_parser._extract_audio_wav(b"\x00", ".mp4") is None


def test_audio_extract_returns_none_for_empty_data(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})
    assert video_parser._extract_audio_wav(b"", ".mp4") is None


def test_audio_extract_timeout_is_swallowed(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: (_ for _ in ()).throw(_REAL_TIMEOUT("ffmpeg", 300))),
    )
    assert video_parser._extract_audio_wav(b"\x00", ".mp4") is None


def test_audio_extract_oserror_on_spawn_is_swallowed(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: (_ for _ in ()).throw(OSError("no exec"))),
    )
    assert video_parser._extract_audio_wav(b"\x00", ".mp4") is None


def test_audio_extract_oserror_on_write_is_swallowed(monkeypatch):
    """临时目录不可写（配额/只读）时也不能冒出去。"""
    _patch_which(monkeypatch, {"ffmpeg"})
    monkeypatch.setattr(video_parser, "tempfile", SimpleNamespace(TemporaryDirectory=_broken_tmpdir))
    assert video_parser._extract_audio_wav(b"\x00", ".mp4") is None


def test_audio_extract_short_wav_is_discarded(monkeypatch):
    """只有 WAV 头（≤44 字节）说明没有音频流。"""
    _patch_which(monkeypatch, {"ffmpeg"})

    def run(args, **kwargs):  # noqa: ANN001
        from pathlib import Path

        Path(args[-1]).write_bytes(b"RIFF" + b"\x00" * 40)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(video_parser, "subprocess", _fake_subprocess(run))
    assert video_parser._extract_audio_wav(b"\x00", ".mp4") is None


def test_audio_extract_returns_wav_payload(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})

    def run(args, **kwargs):  # noqa: ANN001
        from pathlib import Path

        Path(args[-1]).write_bytes(b"RIFF" + b"\x00" * 100)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(video_parser, "subprocess", _fake_subprocess(run))
    wav = video_parser._extract_audio_wav(b"\x00", ".mp4")

    assert wav is not None and len(wav) == 104


# ── _probe_duration 失败形态 ────────────────────────────────


def test_probe_returns_none_without_ffprobe(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_probe_parses_duration(monkeypatch):
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: SimpleNamespace(returncode=0, stdout="12.5\n", stderr="")),
    )
    assert video_parser._probe_duration(b"\x00", ".mp4") == pytest.approx(12.5)


def test_probe_nonzero_returncode_returns_none(monkeypatch):
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=b"bad")),
    )
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_probe_blank_stdout_returns_none(monkeypatch):
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: SimpleNamespace(returncode=0, stdout="  \n", stderr="")),
    )
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_probe_unparsable_stdout_returns_none(monkeypatch):
    """ffprobe 有时输出 ``N/A``，float() 失败必须回落首帧而不是抛 ValueError。"""
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: SimpleNamespace(returncode=0, stdout="N/A\n", stderr="")),
    )
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_probe_timeout_returns_none(monkeypatch):
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(
        video_parser,
        "subprocess",
        _fake_subprocess(lambda *a, **k: (_ for _ in ()).throw(_REAL_TIMEOUT("ffprobe", 60))),
    )
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_probe_oserror_on_write_returns_none(monkeypatch):
    _patch_which(monkeypatch, {"ffprobe"})
    monkeypatch.setattr(video_parser, "tempfile", SimpleNamespace(TemporaryDirectory=_broken_tmpdir))
    assert video_parser._probe_duration(b"\x00", ".mp4") is None


def test_key_frames_oserror_on_write_returns_empty(monkeypatch):
    _patch_which(monkeypatch, {"ffmpeg"})
    monkeypatch.setattr(video_parser, "tempfile", SimpleNamespace(TemporaryDirectory=_broken_tmpdir))
    assert video_parser._extract_key_frames(b"\x00", ".mp4", max_frames=3) == []


def _broken_tmpdir(*args, **kwargs):
    """返回一个不存在的目录，使写入临时文件时抛 OSError。"""

    class _Ctx:
        def __enter__(self):
            return "/nonexistent-milesai-test-dir/xyz"

        def __exit__(self, *exc):
            return False

    return _Ctx()
