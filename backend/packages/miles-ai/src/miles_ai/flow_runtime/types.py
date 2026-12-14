"""
流程运行时 DTO（画布 ↔ 后端执行）。

``RunContext``
--------------
- ``inputs``：入口变量（如 ``query``），各节点从上游边汇聚的 ``inputs`` 读取
- ``kb_ids``：Agent 绑定知识库 id 列表（字符串），供 KnowledgeSearch 默认检索范围
- ``model_config_id`` / ``system_prompt``：LLMCall 与 PromptTemplate 前缀
- ``media``：调试/对话注入的附图 ``[{attachment_id, detail}]``，供 ``LLMCall`` vision

与 Agent 对话关系：``AgentService.chat`` 发布流程时构造 ``RunContext`` 并 ``get_flow_runtime().run``。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from miles_core.models.model import ModelConfig

#: 画布连线缺省句柄（与 React Flow 导出一致）。
DEFAULT_SOURCE_HANDLE = "output"
DEFAULT_TARGET_HANDLE = "input"


def as_node_id(value: object) -> str:
    """节点/连线端点 id 收敛成非空字符串；非标量（list/dict/None）返回空串。

    ``graph_json`` 由画布编辑器导出，节点 id 理论上恒为字符串，但用户粘贴/脚本
    生成的图里出现过数值 id，也可能整段字段写错（``"source": ["a"]``）。把 id
    直接当 dict key 会抛 ``TypeError: unhashable type``，一路冒成 HTTP 500。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def as_handle(value: object, default: str) -> str:
    """句柄名收敛成字符串；数值句柄 ``1``/``0`` 保留为 ``"1"``/``"0"``。

    条件分支的句柄在 ``normalize_branch_handle`` 里把 ``"1"``/``"0"`` 识别为
    true/false，故数值不能被静默丢成默认 ``output``。
    """
    if isinstance(value, str):
        return value.strip() or default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return str(value)
    return default


def as_list_field(value: object) -> list[Any]:
    """``nodes`` / ``edges`` 只接受数组；其它类型（``"abc"``、``{"a": 1}``）当作空图。"""
    return value if isinstance(value, list) else []


@dataclass
class FlowGraph:
    """nodes + edges，与前端画布导出结构一致。"""

    nodes: list[dict[str, Any]]  # 画布节点列表
    edges: list[dict[str, Any]]  # 节点连线列表

    @classmethod
    def from_dict(cls, data: object) -> "FlowGraph":
        """从前端导出的 graph_json 构造（归一化 id 与句柄，丢弃无法识别的项）。

        画布内容是用户可编辑的自由 JSON：``nodes`` 可能不是数组、元素可能不是对象、
        ``id`` 可能缺失。此处统一收敛成「id 为非空字符串的 dict」，让下游拓扑排序、
        编译与执行不必各自防御。被丢弃的项由 ``validate_graph_for_compile``
        报结构化错误，而不是让用户看到 500。
        """
        payload = data if isinstance(data, dict) else {}
        nodes = [node for node in map(cls._node, as_list_field(payload.get("nodes"))) if node]
        edges = [edge for edge in map(cls._edge, as_list_field(payload.get("edges"))) if edge]
        return cls(nodes=nodes, edges=edges)

    @staticmethod
    def _node(node: object) -> dict[str, Any] | None:
        if not isinstance(node, dict):
            return None
        nid = as_node_id(node.get("id"))
        if not nid:
            return None
        return {**node, "id": nid}

    @staticmethod
    def _edge(edge: object) -> dict[str, Any] | None:
        if not isinstance(edge, dict):
            return None
        src = as_node_id(edge.get("source") or edge.get("source_id"))
        tgt = as_node_id(edge.get("target") or edge.get("target_id"))
        if not src or not tgt:
            return None
        return {
            **edge,
            "source": src,
            "target": tgt,
            "sourceHandle": as_handle(edge.get("sourceHandle"), DEFAULT_SOURCE_HANDLE),
            "targetHandle": as_handle(edge.get("targetHandle"), DEFAULT_TARGET_HANDLE),
        }


@dataclass
class RunContext:
    """单次执行注入：inputs 为入口变量，kb_ids/model 供 RAG/LLM 节点读取。"""

    tenant_id: str  # 租户 ID
    inputs: dict[str, Any] = field(default_factory=dict)  # 入口变量（如 query）
    variables: dict[str, Any] = field(default_factory=dict)  # 运行期中间变量
    kb_ids: list[str] = field(default_factory=list)  # 默认检索知识库 ID 列表
    model_config_id: str | None = None  # 默认大模型配置 ID
    system_prompt: str | None = None  # 系统提示词前缀
    user_id: str | None = None  # 触发运行的用户 ID
    permissions: frozenset[str] = field(default_factory=frozenset)  # 用户权限码
    is_superuser: bool = False  # 是否超级用户
    agent_id: str | None = None  # 绑定智能体 ID（工具/技能鉴权用）
    agent_config: dict[str, Any] = field(default_factory=dict)  # 智能体扩展配置
    media: list[dict[str, Any]] = field(default_factory=list)  # 附图 [{attachment_id, detail}]
    generative_video_async: bool = True  # False 时 VideoGenerate 节点同步阻塞
    generative_image_async: bool = True  # False 时 ImageGenerate 节点同步阻塞
    current_flow_id: str | None = None  # 当前执行的流程 ID
    parent_flow_id: str | None = None  # SubFlow 父流程 ID
    parent_node_id: str | None = None  # SubFlow 父节点 ID
    subflow_depth: int = 0  # 子流程嵌套深度
    executing_node_id: str | None = None  # 当前执行节点（运行时注入）
    run_subflow: Callable[[dict[str, Any], "RunContext"], Awaitable["RunResult"]] | None = None  # 子流程执行回调（由 graph_runner 注入，避免节点层循环引用）
    # 画布 LLM 节点按 model_config_id 解析可用模型的回调（L1 注入；None 表示不支持）
    resolve_model: Callable[[str], Awaitable[ModelConfig]] | None = None
    # 画布 LLM 调用用量记录工厂（L1 注入；签名 (ModelConfig) -> UsageSink；None 表示不记录）。
    # 画布各节点可指定不同模型，故由节点解析后按模型构造 sink，避免归因错误。
    usage_sink_factory: Callable[[ModelConfig], Any] | None = None
    # KB 检索能力载体（L1 注入；None 表示未装配，KnowledgeSearch 节点报错）
    kb_retrieval: Any = None
    # 生图/生视频模型解析回调（L1 注入；签名同
    # ``tenant.models.services.generative_model_resolve.resolve_{image,video}_gen_model``；
    # None 表示未装配，ImageGenerate/VideoGenerate 同步分支直接报错）
    resolve_generative_image: Callable[..., Awaitable[ModelConfig]] | None = None
    resolve_generative_video: Callable[..., Awaitable[ModelConfig]] | None = None
    # 生图/生视频异步 job 提交回调（L1 注入；None 表示 Celery 异步未启用/未装配，
    # ImageGenerate/VideoGenerate 节点落同步 resolver 分支）。新建画布 RunContext
    # 根装配点须随 resolve_generative_* 一并注入（见 chat_rag/flow debug-run）。
    submit_generative_image: Callable[..., Awaitable[Any]] | None = None
    submit_generative_video: Callable[..., Awaitable[Any]] | None = None
    # 画布平台工具执行回调（L1 注入；None 表示未装配，platform_tool 节点报错）。
    # 回调内部完成 TenantContext 构造与短会话工具执行。新建画布 RunContext
    # 根装配点须随 resolve_generative_* 一并注入（见 chat_rag/flow debug-run）。
    invoke_platform_tool: Callable[..., Awaitable[Any]] | None = None
    # 画布 PromptTemplate 节点模板库 live 引用解析回调（L1 注入；
    # 签名 (prompt_template_id, tenant_id) -> content|None；None 表示未装配，
    # 节点引用 prompt_template_id 时报错）。新建画布 RunContext 根装配点
    # 须随 resolve_generative_* 一并注入（见 chat_rag/flow debug-run）。
    resolve_prompt_template: Callable[[str, str], Awaitable[str | None]] | None = None
    # 画布 ComplianceCheck 节点敏感词表加载回调（L1 注入；签名 (tenant_id) -> [(word, action)]；
    # None 表示未装配，节点报错）。新建画布 RunContext 根装配点须随 resolve_generative_*
    # 一并注入（见 chat_rag/flow debug-run）。
    load_scan_words: Callable[[str], Awaitable[Any]] | None = None
    # 画布 SubFlow/LoopNode 子流程图加载回调（L1 注入；签名 (node_data, tenant_id) -> graph_json；
    # None 表示未装配，节点报错）。新建画布 RunContext 根装配点须随 resolve_generative_*
    # 一并注入（见 chat_rag/flow debug-run）。
    load_subflow_graph: Callable[[dict[str, Any], str], Awaitable[dict[str, Any]]] | None = None
    # 画布媒体节点附件读取器（L1 注入，实现 models.media.reader.MediaReader；
    # None 表示未装配，OcrExtract/AudioTranscribe 节点报错）。新建画布 RunContext
    # 根装配点须随 resolve_generative_* 一并注入（见 chat_rag/flow debug-run）。
    media_reader: Any = None
    # 画布同步生图/生视频编排回调（L1 注入，即 orchestration.generate_{image,video}_for_model；
    # 签名 (db, ctx, model, **kwargs) -> Result；None 表示未装配，
    # ImageGenerate/VideoGenerate 同步分支报错）。新建画布 RunContext 根装配点
    # 须随 resolve_generative_* 一并注入（见 chat_rag/flow debug-run）。
    generate_image_sync: Callable[..., Awaitable[Any]] | None = None
    generate_video_sync: Callable[..., Awaitable[Any]] | None = None
    # 对话 WS/A2A 注入：LLMCall 真 token 流式回调（仅答案产出节点使用，见 answer_stream_node_ids）
    on_delta: Callable[[str], Awaitable[None]] | None = None
    # 允许推送 on_delta 的节点 id（通常为终点 LLM 或喂入 TextOutput 的 LLM）；None 表示不限制
    answer_stream_node_ids: frozenset[str] | None = None


@dataclass
class RunResult:
    """流程单次 run 的终点输出与节点 steps 轨迹。"""

    output: Any  # 流程终点输出（文本或结构化）
    steps: list[dict[str, Any]] = field(default_factory=list)  # 节点执行步骤轨迹
