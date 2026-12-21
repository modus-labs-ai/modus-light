"""
Modus Light — Data Types & Contracts
====================================
Public domain schemas, types, and capability contracts.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Any, Optional, List
import time


class AttenuationLevel(str, Enum):
    """
    Monotonic capability attenuation levels (L0 to L4).

    A delegated capability is ceilinged by the authority that lent it: reaching a
    resource through a `member_of` edge caps the result at the weakest edge on
    the path, so Level_child <= Level_parent. `ZanzibarReBAC.effective_level()`
    computes this; the ordering is defined by `ZanzibarReBAC.ATTENUATION_RANK`.

    The ceiling binds what the policy engine will authorize. It is not a sandbox:
    code that bypasses the engine and calls a tool directly is not constrained by
    a level, and the subject of a decision is a caller-supplied string, so
    authenticating the caller remains the application's job.
    """
    L0_UNAUTHENTICATED = "L0_UNAUTHENTICATED"
    L1_READ_ONLY = "L1_READ_ONLY"
    L2_STANDARD_OPERATOR = "L2_STANDARD_OPERATOR"
    L3_PRIVILEGED_AGENT = "L3_PRIVILEGED_AGENT"
    L4_SOVEREIGN_ENCLAVE = "L4_SOVEREIGN_ENCLAVE"


class ModelTier(str, Enum):
    """QoS Model Arbitrage Tiers."""
    FLASH_LITE = "flash_lite"      # Fast, deterministic tasks (<= 500 tokens)
    FLASH = "flash"                # Standard generation & tool dispatch (<= 2,000 tokens)
    PRO = "pro"                    # Complex planning & architecture (>= 8,000 tokens)


@dataclass
class CapabilityLease:
    """Cryptographic capability lease granted via Google Zanzibar ReBAC."""
    lease_id: str
    subject: str
    relation: str
    object_resource: str
    attenuation_level: AttenuationLevel
    granted_at: float
    expires_at: float
    signature: str
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_valid(self) -> bool:
        return time.time() < self.expires_at


@dataclass
class TaskTuple:
    """Decoupled Linda coordinate tuple stored in the shared space."""
    id: int
    tenant_id: str
    topic: str
    payload: Dict[str, Any]
    priority: int = 0
    status: str = "PENDING"  # PENDING, LEASED, COMPLETED, FAILED
    lease_owner: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None
    #: When the current lease was taken. A worker that dies mid-task never calls
    #: complete(), so without a timestamp to age the lease against, the tuple
    #: stays LEASED forever and the work is silently dropped — invisible, because
    #: the queue reports it as in progress rather than failed.
    leased_at: Optional[float] = None


@dataclass
class ActorSpec:
    """Specification for an OTP-pattern supervised worker actor."""
    name: str
    role: str
    restart_policy: str = "transient"  # permanent, transient, temporary
    max_restarts: int = 3
    restart_window_seconds: float = 10.0
    depends_on: List[str] = field(default_factory=list)


class VettingVerdict(str, Enum):
    """PolicyGuardian deterministic vetting verdicts."""
    ALLOW = "ALLOW"
    CONFIRM_WITH_USER = "CONFIRM_WITH_USER"
    DENY = "DENY"


class LifecyclePolicy(str, Enum):
    """Adaptive termination policies for bounded DAG execution."""
    SINGLE_TURN_IMMEDIATE = "single_turn_immediate"
    EMPIRICAL_VERIFICATION_BOUNDED = "empirical_verification_bounded"
    HUMAN_INTERACTIVE_HANDOFF = "human_interactive_handoff"
    DECAY_GUARDED_STOP = "decay_guarded_stop"


@dataclass
class DAGNode:
    """Node inside a reactive topological execution DAG."""
    node_id: str
    title: str
    topic: str
    role: str = "worker"
    sector: str = "general"
    depends_on: List[str] = field(default_factory=list)
    lifecycle_policy: LifecyclePolicy = LifecyclePolicy.SINGLE_TURN_IMMEDIATE
    max_attempts: int = 3
    estimated_tokens: int = 100
    priority: int = 0
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DAGReport:
    """Execution summary from ReactiveDAGEngine."""
    run_id: str
    status: str  # COMPLETED, PARTIAL, FAILED
    total_nodes: int
    completed_nodes: int
    failed_nodes: int
    cancelled_nodes: int
    tiers_executed: int
    duration_seconds: float
    results: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class ToolResult:
    """Outcome of a capability-gated tool execution via ToolKernel."""
    tool_name: str
    allowed: bool
    sandbox_mode: str
    output: str = ""
    error: Optional[str] = None
    exit_code: int = 0
    duration_seconds: float = 0.0


@dataclass
class AuditReport:
    """
    Smoke audit verification report.

    Every field is measured at runtime. `findings` carries the name of each
    failed check so a non-PASSED report is actionable.
    """
    timestamp: str
    checks_total: int
    checks_passed: int
    checks_failed: int
    duration_seconds: float
    wire_tokens_consumed: int
    symlink_count: int
    findings: List[str] = field(default_factory=list)
    status: str = "PASSED"
