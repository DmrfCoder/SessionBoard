"""Host-independent, JSON-serializable orchestration contracts."""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, ClassVar, Dict, List, Optional
import time
import uuid


class SideEffectClass(str, Enum):
    READ_ONLY_IDEMPOTENT = "read_only_idempotent"
    LOCAL_ISOLATED_WRITE = "local_isolated_write"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"


class TaskKind(str, Enum):
    RESEARCH = "research"
    PLAN = "plan"
    CODE = "code"
    OPS = "ops"
    REVIEW = "review"
    INTEGRATE = "integrate"


class NodeStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    INTEGRATING = "integrating"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELED = "canceled"
    PAUSED_NEEDS_HUMAN = "paused_needs_human"


class RunStatus(str, Enum):
    PLANNING = "planning"
    RUNNING = "running"
    AWAITING_HUMAN = "awaiting_human"
    AWAITING_ASYNC = "awaiting_async"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELED = "canceled"
    CANCELLED = "canceled"


class DeliveryState(str, Enum):
    IN_PROGRESS = "in_progress"
    PREVIEW_PENDING_REVIEW = "preview_pending_review"
    BLOCKED_BY_REVIEW = "blocked_by_review"
    VERIFIED_DELIVERABLE = "verified_deliverable"
    PAUSED_NEEDS_HUMAN = "paused_needs_human"


class ReviewPolicyTier(str, Enum):
    FAST_PATH_EXEMPT = "fast_path_exempt"
    ASYNC_GATED_MERGE = "async_gated_merge"
    SYNC_BLOCKING = "sync_blocking"


class ControlIntentKind(str, Enum):
    DISPATCH = "dispatch"
    SUBMIT_RESULT = "submit_result"
    WAIT_OR_CONFIRM = "wait_or_confirm"
    CANCEL_OR_REPLAN = "cancel_or_replan"
    PUBLISH_SPEC = "publish_spec"


class RecoveryAction(str, Enum):
    CLAIM_EXISTING = "claim_existing"
    REPLAY_CLEAN = "replay_clean"
    DISPATCH_FRESH = "dispatch_fresh"
    PAUSE_FOR_HUMAN = "pause_for_human"
    NOOP = "noop"


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, JsonRecord):
        return value.to_dict()
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


class JsonRecord:
    _enums: ClassVar[Dict[str, type]] = {}
    _records: ClassVar[Dict[str, type]] = {}
    _record_lists: ClassVar[Dict[str, type]] = {}

    def __post_init__(self) -> None:
        for name, cls in self._enums.items():
            setattr(self, name, cls(getattr(self, name)))
        for name, cls in self._records.items():
            value = getattr(self, name)
            if isinstance(value, dict):
                setattr(self, name, cls.from_dict(value))
        for name, cls in self._record_lists.items():
            setattr(self, name, [cls.from_dict(v) if isinstance(v, dict) else v
                                 for v in getattr(self, name)])

    def to_dict(self) -> Dict[str, Any]:
        return {item.name: _json_value(getattr(self, item.name)) for item in fields(self)}

    @classmethod
    def from_dict(cls, value: Dict[str, Any]):
        if not isinstance(value, dict):
            raise TypeError("record must be an object")
        return cls(**value)


@dataclass
class RunRecord(JsonRecord):
    run_id: str
    root_session_id: str
    status: RunStatus = RunStatus.PLANNING
    delivery_state: DeliveryState = DeliveryState.IN_PROGRESS
    coordinator_role: str = ""
    spec: Dict[str, Any] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    _enums = {"status": RunStatus, "delivery_state": DeliveryState}


@dataclass
class StepReceipt(JsonRecord):
    node_id: str = ""
    status: NodeStatus = NodeStatus.COMPLETED
    summary: str = ""
    outputs: Dict[str, Any] = field(default_factory=dict)
    verdict: str = ""
    findings: List[Dict[str, Any]] = field(default_factory=list)
    external_handle: str = ""
    idempotency_key: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    _enums = {"status": NodeStatus}


@dataclass
class TaskNode(JsonRecord):
    node_id: str
    run_id: str = ""
    parent_node_id: Optional[str] = None
    deps: List[str] = field(default_factory=list)
    task_kind: TaskKind = TaskKind.RESEARCH
    side_effect_class: SideEffectClass = SideEffectClass.READ_ONLY_IDEMPOTENT
    idempotency_key: str = ""
    external_handle: str = ""
    role_id: str = ""
    scope: List[str] = field(default_factory=list)
    work_dir: str = ""
    base_tree_sha: str = ""
    status: NodeStatus = NodeStatus.PENDING
    review_tier: ReviewPolicyTier = ReviewPolicyTier.FAST_PATH_EXEMPT
    receipt: Optional[StepReceipt] = None
    error: str = ""
    session_mode: str = "auto"
    started_at: float = 0.0
    finished_at: float = 0.0
    duration_ms: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    host: str = ""
    attempt: int = 1
    rotation_reason: str = ""
    handoff_id: str = ""
    control_channel: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    _enums = {"task_kind": TaskKind, "side_effect_class": SideEffectClass,
              "status": NodeStatus, "review_tier": ReviewPolicyTier}
    _records = {"receipt": StepReceipt}

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.session_mode not in ("auto", "fresh", "continue"):
            raise ValueError("invalid session_mode")
        if self.control_channel not in ("", "desktop_mcp", "cli_mcp", "legacy_tags", "none"):
            raise ValueError("invalid control_channel")


@dataclass
class OrchestrationEvent(JsonRecord):
    run_id: str
    event_kind: str
    node_id: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    created_at: float = field(default_factory=time.time)


@dataclass
class ControlIntent(JsonRecord):
    kind: ControlIntentKind
    payload: Dict[str, Any] = field(default_factory=dict)
    intent_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    run_id: str = ""
    node_id: str = ""
    role_id: str = ""
    step_token: str = ""
    created_at: float = field(default_factory=time.time)
    _enums = {"kind": ControlIntentKind}


@dataclass
class RecoveryDecision(JsonRecord):
    node_id: str
    action: RecoveryAction
    reason: str = ""
    rebuild_worktree: bool = False
    _enums = {"action": RecoveryAction}


@dataclass
class AdvanceOutcome(JsonRecord):
    run_id: str
    ready_nodes: List[TaskNode] = field(default_factory=list)
    delivery_state: DeliveryState = DeliveryState.IN_PROGRESS
    status: RunStatus = RunStatus.RUNNING
    events: List[OrchestrationEvent] = field(default_factory=list)
    applied: bool = True
    reason: str = ""
    _enums = {"delivery_state": DeliveryState, "status": RunStatus}
    _record_lists = {"ready_nodes": TaskNode, "events": OrchestrationEvent}
