"""单文件解析器分支：文本解码、音频扩展名归一化、图片 OCR 成功路径。"""

from __future__ import annotations

import io
import sys
import types

import pytest
from PIL import Image

from miles_ai.rag.parse import audio_parser, image_parser, media, text_parser, upload_policy
from miles_ai.rag.parse.upload_policy import kb_upload_accept_attribute, kb_upload_allowed_hint

# ── 纯文本解码 ──────────────────────────────────────────────


def test_utf8_text_decoded():
    assert text_parser.parse_text("你好".encode()) == "你好"


def test_gbk_text_decoded_when_utf8_fails():
    """常见中文 TXT 是 GBK：utf-8 解不出时必须继续尝试而不是直接返回乱码。"""
    assert text_parser.parse_text("你好世界".encode("gbk")) == "你好世界"


def test_undecodable_bytes_fall_back_to_replace():
    """两种多字节编码都失败时用 replace 兜底，不能抛 UnicodeDecodeError 打断入库。"""
    text = text_parser.parse_text(b"\xff\xfe\x00\x01")
    assert isinstance(text, str)


def test_latin1_never_fails():
    assert text_parser.parse_text(b"\xe4\xbd\xa0") is not None


# ── 音频 ────────────────────────────────────────────────────


def _install_whisper(monkeypatch, text: str | None) -> list[str]:
    """注入假 whisper，记录用于转写的临时文件后缀。"""
    suffixes: list[str] = []

    class FakeModel:
        def transcribe(self, path: str, language: str) -> dict:
            suffixes.append(path.rsplit("input", 1)[-1] if "input" in path else path[-8:])
            return {"text": text}

    module = types.ModuleType("whisper")
    module.load_model = lambda name: FakeModel()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "whisper", module)
    return suffixes


def test_audio_transcript_is_wrapped_with_prefix(monkeypatch):
    _install_whisper(monkeypatch, "  这是一段转写  ")

    text = audio_parser.parse_audio(b"\x00" * 32, "会议.wav")

    assert text.startswith("[音频转写 · 会议.wav]")
    assert "这是一段转写" in text
    assert "  这" not in text  # 首尾空白已 strip


def test_audio_unknown_extension_normalised_to_wav(monkeypatch):
    """``.bin`` 之类交给 Whisper 时会导致解码失败，必须归一化。"""
    seen: list[str] = []

    class FakeModel:
        def transcribe(self, path: str, language: str) -> dict:
            seen.append(path)
            return {"text": "ok"}

    module = types.ModuleType("whisper")
    module.load_model = lambda name: FakeModel()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "whisper", module)

    audio_parser.parse_audio(b"\x00" * 32, "录音.bin")

    assert seen and seen[0].endswith(".wav")


def test_audio_empty_transcript_falls_back_to_placeholder(monkeypatch):
    _install_whisper(monkeypatch, "   ")

    text = audio_parser.parse_audio(b"\x00" * 32, "空.wav")

    assert text.startswith("[音频 · 空.wav]")
    assert "未能转写音频内容" in text


def test_audio_extension_less_filename_uses_wav(monkeypatch):
    _install_whisper(monkeypatch, "x")
    assert audio_parser.parse_audio(b"\x00" * 8, "recording").startswith("[音频转写")


# ── 图片 ────────────────────────────────────────────────────


def _png(size: tuple[int, int] = (30, 10), mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, "white").save(buf, format="PNG")
    return buf.getvalue()


def test_image_ocr_success_carries_size_and_text(monkeypatch):
    module = types.ModuleType("pytesseract")
    module.image_to_string = lambda image, lang=None: "发票金额 100 元"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", module)

    text = image_parser.parse_image(_png((30, 10)), "票据.png")

    assert text.startswith("[图片 OCR · 票据.png · 30x10]")
    assert "发票金额 100 元" in text


def test_image_ocr_prefers_chi_sim_lang(monkeypatch):
    calls: list[str | None] = []

    def image_to_string(image, lang=None):  # noqa: ANN001
        calls.append(lang)
        return "文字"

    module = types.ModuleType("pytesseract")
    module.image_to_string = image_to_string  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", module)

    image_parser.parse_image(_png(), "a.png")

    assert calls == ["chi_sim+eng"]


def test_image_ocr_falls_back_to_default_language(monkeypatch):
    """缺 chi_sim 训练数据时回落默认语言，且不应记警告（属正常形态）。"""
    calls: list[str | None] = []

    def image_to_string(image, lang=None):  # noqa: ANN001
        calls.append(lang)
        if lang is not None:
            raise OSError("chi_sim not found")
        return "fallback text"

    module = types.ModuleType("pytesseract")
    module.image_to_string = image_to_string  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", module)

    text = image_parser.parse_image(_png(), "a.png")

    assert calls == ["chi_sim+eng", None]
    assert "fallback text" in text


def test_missing_pillow_raises_actionable_runtime_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)

    with pytest.raises(RuntimeError, match="需要安装 Pillow"):
        image_parser.parse_image(b"not-an-image", "a.png")


def test_corrupt_image_bytes_raise(monkeypatch):
    """损坏的图片字节不能被静默当占位文本吞掉（调用方需要知道文件坏了）。"""
    monkeypatch.setitem(sys.modules, "pytesseract", None)

    with pytest.raises(Exception):  # noqa: B017 - Pillow 的异常类型随版本变化
        image_parser.parse_image(b"definitely-not-an-image", "broken.png")


# ── media 判定 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "mime", "expected"),
    [
        ("a.png", "application/octet-stream", "image"),
        ("a.mp3", "application/octet-stream", "audio"),
        ("a.webm", "application/octet-stream", "video"),
        ("a.mp4", "application/octet-stream", "video"),
        ("a.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "text"),
        ("a", "text/plain", "text"),
    ],
)
def test_vector_type_for_document(filename, mime, expected):
    assert media.vector_type_for_document(filename, mime) == expected


# ── 上传白名单 ──────────────────────────────────────────────


def test_accept_attribute_is_sorted_dotted_extensions():
    accept = kb_upload_accept_attribute()
    parts = accept.split(",")

    assert parts == sorted(parts)
    assert all(p.startswith(".") for p in parts)
    assert ".pdf" in parts and ".docx" in parts


def test_allowed_hint_mentions_docling_and_ffmpeg_requirements():
    hint = kb_upload_allowed_hint()
    assert "docling" in hint and "ffmpeg" in hint


def test_upload_allowed_by_mime_only():
    assert upload_policy.is_kb_upload_allowed("noext", "text/html") is True


def test_upload_allowed_by_extension_fallback():
    assert upload_policy.is_kb_upload_allowed("报告.docx", "application/octet-stream") is True


def test_upload_rejected_for_unknown_type():
    assert upload_policy.is_kb_upload_allowed("a.exe", "application/x-msdownload") is False
