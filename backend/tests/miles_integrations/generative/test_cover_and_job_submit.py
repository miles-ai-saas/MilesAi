"""视频封面抽帧与异步生成任务建单。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_core.models.model.generative_job import GenerativeJobStatus
from miles_core.tenant import TenantContext
from miles_integrations.generative.jobs.submit import (
    KIND_IMAGE,
    KIND_VIDEO,
    submit_image_generative_job,
    submit_video_generative_job,
)
from miles_integrations.generative.video.cover import extract_video_cover_jpeg

COVER_PATH = "miles_integrations.generative.video.cover"


# ---------------------------------------------------------------- cover.py


def test_cover_skipped_for_tiny_bytes():
    assert extract_video_cover_jpeg(b"") is None
    assert extract_video_cover_jpeg(b"x" * 31) is None


def test_cover_skipped_without_ffmpeg():
    with patch(f"{COVER_PATH}.shutil.which", return_value=None):
        assert extract_video_cover_jpeg(b"x" * 64) is None


def test_cover_returns_jpeg_when_ffmpeg_writes_frame():
    fake_dir = MagicMock()
    fake_dir.__enter__ = MagicMock(return_value="/tmp/fake")
    fake_dir.__exit__ = MagicMock(return_value=None)
    proc = MagicMock(returncode=0, stderr=b"")
    jpeg = b"\xff\xd8\xff" + b"0" * 200

    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.subprocess.run", return_value=proc),
        patch(f"{COVER_PATH}.Path.write_bytes"),
        patch(f"{COVER_PATH}.Path.is_file", return_value=True),
        patch(f"{COVER_PATH}.Path.read_bytes", return_value=jpeg),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) == jpeg


def test_cover_rejects_all_ffmpeg_failed_or_tiny_output():
    fake_dir = MagicMock()
    fake_dir.__enter__ = MagicMock(return_value="/tmp/fake")
    fake_dir.__exit__ = MagicMock(return_value=None)

    # ffmpeg 退出码非 0
    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.subprocess.run", return_value=MagicMock(returncode=1, stderr=b"boom")),
        patch(f"{COVER_PATH}.Path.write_bytes"),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None

    # 退出码 0 但没写出文件
    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.subprocess.run", return_value=MagicMock(returncode=0, stderr=b"")),
        patch(f"{COVER_PATH}.Path.write_bytes"),
        patch(f"{COVER_PATH}.Path.is_file", return_value=False),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None

    # 产出的 JPEG 太小（多半是残缺帧）
    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.subprocess.run", return_value=MagicMock(returncode=0, stderr=b"")),
        patch(f"{COVER_PATH}.Path.write_bytes"),
        patch(f"{COVER_PATH}.Path.is_file", return_value=True),
        patch(f"{COVER_PATH}.Path.read_bytes", return_value=b"\xff\xd8"),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None


def test_cover_swallows_timeout_and_os_errors():
    """回归：写临时文件（磁盘满/TMPDIR 只读）也抛 OSError，曾经不在 try 内 → 500。"""
    fake_dir = MagicMock()
    fake_dir.__enter__ = MagicMock(return_value="/tmp/fake")
    fake_dir.__exit__ = MagicMock(return_value=None)

    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.Path.write_bytes", side_effect=OSError("no space left")),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None

    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", return_value=fake_dir),
        patch(f"{COVER_PATH}.Path.write_bytes"),
        patch(f"{COVER_PATH}.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=60)),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None

    with (
        patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(f"{COVER_PATH}.tempfile.TemporaryDirectory", side_effect=OSError("tmpdir unavailable")),
    ):
        assert extract_video_cover_jpeg(b"x" * 64) is None


def test_cover_uses_real_tempdir_by_default(tmp_path: Path):
    """不打桩 tempfile 的路径也走一遍（ffmpeg 用 /bin/true 假装成功但不出文件）。"""
    with patch(f"{COVER_PATH}.shutil.which", return_value="/usr/bin/true"):
        # 真实 ffmpeg 不存在时返回 None；此处只要求不抛异常
        result = extract_video_cover_jpeg(b"x" * 64)
    assert result is None or isinstance(result, bytes)


# ---------------------------------------------------------------- submit.py


def _ctx() -> TenantContext:
    return TenantContext(
        tenant_id=uuid4(),
        user_id=uuid4(),
        username="tester",
        permissions=frozenset(),
        is_superuser=False,
    )


@pytest.mark.asyncio
async def test_submit_video_job_builds_pending_row():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    ctx = _ctx()
    source_ref = uuid4()

    job = await submit_video_generative_job(
        db,
        ctx,
        params={"prompt": "p"},
        source="chat",
        source_ref_type="agent",
        source_ref_id=source_ref,
        trace_id="trace-1",
    )

    assert job.kind == KIND_VIDEO
    assert job.tenant_id == ctx.tenant_id
    assert job.status == GenerativeJobStatus.PENDING
    assert job.source_ref_id == source_ref
    assert job.progress_percent == 0
    assert job.progress_message == "排队中"
    assert job.trace_id == "trace-1"
    assert job.created_by == ctx.user_id
    db.add.assert_called_once_with(job)
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_submit_image_job_falls_back_to_agent_id():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    ctx = _ctx()
    agent_id = uuid4()

    job = await submit_image_generative_job(
        db,
        ctx,
        params={"prompt": "p"},
        source="tool",
        source_ref_type="agent",
        source_ref_id=None,
        agent_id=agent_id,
    )

    assert job.kind == KIND_IMAGE
    assert job.source_ref_id == agent_id
    assert job.trace_id is None
