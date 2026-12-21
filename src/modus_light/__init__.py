"""
Modus Light — Sovereign Agentic OS Runtime (Community Edition)
==============================================================
Lightweight, zero-dependency agent operating system kernel with durable SQLite
WAL state, Google Zanzibar ReBAC capability leases, algorithmic FinOps Step 5
kill switches, reactive topological DAGs, and OTP-pattern fault isolation.
"""

__version__ = "2.1.0"
__author__ = "Modus Labs AI"
__license__ = "Apache-2.0"

from .client import ModusLight
from .compressor import ASTSkeletonizer, TitansSurpriseGate
from .dag import CycleDetectedError, ReactiveDAGEngine
from .finops import FinOpsGateway
from .guardian import PolicyGuardian, ToolKernel
from .linda import TupleSpace
from .rebac import ZanzibarReBAC
from .storage import KernelStore
from .supervisor import OtpSupervisor
from .token_shield import TokenShield
from .workers import WorkerNode
from .types import (
    ActorSpec,
    AttenuationLevel,
    AuditReport,
    CapabilityLease,
    DAGNode,
    DAGReport,
    LifecyclePolicy,
    ModelTier,
    TaskTuple,
    ToolResult,
    VettingVerdict,
)
from .exceptions import (
    ActorCrashError,
    AuthorizationDeniedError,
    CircuitBreakerTrippedError,
    ConfigurationError,
    DualCustodyRequiredError,
    MemoryPoisoningError,
    ModusError,
    ReservationCeilingBreachedError,
    SpendCapExceededError,
)

__all__ = [
    "ModusLight",
    "KernelStore",
    "TokenShield",
    "FinOpsGateway",
    "ZanzibarReBAC",
    "TupleSpace",
    "OtpSupervisor",
    "PolicyGuardian",
    "ToolKernel",
    "ReactiveDAGEngine",
    "CycleDetectedError",
    "TitansSurpriseGate",
    "ASTSkeletonizer",
    "WorkerNode",
    "TaskTuple",
    "CapabilityLease",
    "ActorSpec",
    "AuditReport",
    "AttenuationLevel",
    "ModelTier",
    "VettingVerdict",
    "LifecyclePolicy",
    "DAGNode",
    "DAGReport",
    "ToolResult",
    "ModusError",
    "AuthorizationDeniedError",
    "SpendCapExceededError",
    "ReservationCeilingBreachedError",
    "MemoryPoisoningError",
    "DualCustodyRequiredError",
    "ActorCrashError",
    "CircuitBreakerTrippedError",
    "ConfigurationError",
]
