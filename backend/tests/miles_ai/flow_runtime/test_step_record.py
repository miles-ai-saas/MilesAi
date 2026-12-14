"""``flow_runtime.step_record``：step 审计条目与生成物字段。

这个 dict 直接喂给前端调试面板：``child_steps`` 让子流程的中间步骤可展开，
``generative_job`` 让异步视频任务在父流程结束后仍能追踪，``artifacts`` 承载多图
任务的全部产物（只给一张会让前端只渲染第一张，其余静默丢失）。
"""

from typing import Any

import pytest

from miles_ai.flow_runtime.step_record import build_flow_node_step


def _result(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": "image",
        "attachment_id": "a1",
        "mime_type": "image/png",
    }
    payload.update(overrides)
    return payload


def test_preview_is_truncated_and_str_ified():
    step = build_flow_node_step(node_id="n", node_type="LLMCall", result={"output": "x" * 500})

    assert step["output_preview"].startswith("{'output': 'xxx")
    assert len(step["output_preview"]) == 200
    assert step["type"] == "flow_node"
    assert step["engine"] == "langgraph"


def test_engine_can_be_overridden():
    step = build_flow_node_step(node_id="n", node_type="LLMCall", result="ok", engine="legacy")

    assert step["engine"] == "legacy"


@pytest.mark.parametrize("result", [None, "text", 42, ["a"], ("a",)])
def test_non_dict_result_only_carries_preview(result: Any):
    step = build_flow_node_step(node_id="n", node_type="LLMCall", result=result)

    assert set(step) == {"type", "engine", "node_id", "node_type", "output_preview"}


def test_child_flow_metadata_is_forwarded():
    step = build_flow_node_step(
        node_id="n",
        node_type="SubFlow",
        result={
            "child_flow_id": "11111111-1111-1111-1111-111111111111",
            "child_steps": [{"node_id": "inner"}],
            "child_step_count": 7,
        },
    )

    assert step["child_flow_id"] == "11111111-1111-1111-1111-111111111111"
    assert step["child_steps"] == [{"node_id": "inner"}]
    assert step["child_step_count"] == 7


def test_child_flow_ignores_non_list_steps_and_non_int_count():
    """子流程实现可能返回 None/字符串：不能让调试面板的 dict 带脏值。"""
    step = build_flow_node_step(
        node_id="n",
        node_type="SubFlow",
        result={"child_flow_id": "cf", "child_steps": "nope", "child_step_count": "7"},
    )

    assert "child_steps" not in step
    assert "child_step_count" not in step


def test_generative_job_defaults_and_explicit_values():
    pending = build_flow_node_step(node_id="n", node_type="VideoGenerate", result={"generative_job_id": "j1"})
    assert pending["generative_job"] == {"job_id": "j1", "kind": "video", "status": "pending"}

    done = build_flow_node_step(
        node_id="n",
        node_type="VideoGenerate",
        result={"generative_job_id": 99, "kind": "image", "status": "succeeded"},
    )
    assert done["generative_job"] == {"job_id": "99", "kind": "image", "status": "succeeded"}


def test_video_artifact_has_no_extra_list():
    step = build_flow_node_step(
        node_id="n",
        node_type="VideoGenerate",
        result={"kind": "video", "attachment_id": "v1", "attachment_ids": ["v1", "v2"]},
    )

    assert step["artifact"] == {"kind": "video", "attachment_id": "v1", "mime_type": None}
    # 视频只出一条 artifact：attachment_ids 对视频没有多产物语义
    assert "artifacts" not in step


def test_multi_image_result_lists_every_artifact():
    step = build_flow_node_step(
        node_id="n",
        node_type="ImageGenerate",
        result={
            "kind": "image",
            "attachment_id": "a1",
            "mime_type": "image/webp",
            "attachment_ids": ["a1", "a2", None, "a3"],
        },
    )

    # artifacts 是完整产物列表（含主产物）；前端按 kind+attachmentId 去重，重复无副作用
    assert step["artifacts"] == [
        {"kind": "image", "attachment_id": "a1", "mime_type": "image/webp"},
        {"kind": "image", "attachment_id": "a2", "mime_type": "image/webp"},
        {"kind": "image", "attachment_id": "a3", "mime_type": "image/webp"},
    ]
    assert all(item["attachment_id"] for item in step["artifacts"])


@pytest.mark.parametrize("attachment_ids", [None, "a1,a2", [], ["a1"]])
def test_single_image_has_no_extra_artifacts(attachment_ids: Any):
    step = build_flow_node_step(
        node_id="n",
        node_type="ImageGenerate",
        result=_result(attachment_ids=attachment_ids),
    )

    assert step["artifact"]["attachment_id"] == "a1"
    assert "artifacts" not in step


def test_image_without_attachment_id_has_no_artifact():
    step = build_flow_node_step(
        node_id="n",
        node_type="ImageGenerate",
        result={"kind": "image", "attachment_id": None},
    )

    assert "artifact" not in step


def test_unknown_kind_has_no_artifact():
    step = build_flow_node_step(
        node_id="n",
        node_type="FileRead",
        result={"kind": "file", "attachment_id": "f1"},
    )

    assert "artifact" not in step
