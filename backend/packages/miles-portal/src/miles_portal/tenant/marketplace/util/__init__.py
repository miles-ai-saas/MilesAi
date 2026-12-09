"""市场安装/升级共用的流程模板加载与 manifest 取值。"""

from miles_ai.flow_runtime.templates.registry import load_flow_template_graph

__all__ = ["load_flow_template_graph", "manifest_resources", "spec_of"]


def manifest_resources(manifest: object) -> dict:
    """从 manifest 取 ``resources``；兼容「resources 与资源键平铺」的旧格式。

    manifest 是发布方上传的 JSON，形状不可信：非 dict 一律视为空，
    避免安装/升级链路上 ``.get`` 抛 AttributeError 变成 500。
    """
    if not isinstance(manifest, dict):
        return {}
    resources = manifest.get("resources")
    if isinstance(resources, dict) and resources:
        return resources
    return manifest


def spec_of(resources: dict, key: str) -> dict:
    """取单个资源规格；非 dict（如 ``"flow": true``）视为未提供。"""
    raw = resources.get(key) if isinstance(resources, dict) else None
    return raw if isinstance(raw, dict) else {}
