"""
Modus Light — PolicyGuardian & Sandboxed ToolKernel
==================================================
Deterministic command vetting, symlink-safe workspace path jails, and
capability-gated tool execution (with optional Bubblewrap OS isolation).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .exceptions import AuthorizationDeniedError, DualCustodyRequiredError
from .rebac import ZanzibarReBAC
from .types import AttenuationLevel, CapabilityLease, ToolResult, VettingVerdict

LETHAL_PATTERNS = [
    re.compile(r"\brm\s+-(?:r[fF]|f[rR])\s+(?:/|~|\$HOME|\*|\.\.)(?:\s|$|/)", re.IGNORECASE),
    re.compile(r">\s*/dev/(?:sd[a-z]|nvme[0-9]n[0-9]|mem|kmem)\b", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.IGNORECASE),
    re.compile(r"\b(?:mkfs|dd\s+if=.*of=/dev/|shutdown|reboot|poweroff)\b", re.IGNORECASE),
    re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)", re.IGNORECASE),
]

GUARDED_PATTERNS = [
    re.compile(r"\bgit\s+push\s+(?:--force|-f)\b", re.IGNORECASE),
    re.compile(r"\bDROP\s+(?:DATABASE|SCHEMA|TABLE|COLUMN)\b", re.IGNORECASE),
    re.compile(r"\bTRUNCATE\s+(?:TABLE)?\b", re.IGNORECASE),
    re.compile(r"\bsystemctl\s+(?:stop|disable|mask|restart)\b", re.IGNORECASE),
    re.compile(r"\brm\s+-[rRfF]+\b", re.IGNORECASE),
]

SENSITIVE_SYSTEM_ROOTS = (
    Path("/etc"),
    Path("/boot"),
    Path("/sys"),
    Path("/dev"),
    Path("/proc"),
)


class PolicyGuardian:
    """Deterministic Policy Decision Point (0 LLM wire tokens)."""

    def __init__(self, allowed_paths: Optional[List[str | Path]] = None):
        roots = allowed_paths or [os.getcwd()]
        self.allowed_paths = [Path(p).expanduser().resolve() for p in roots]

    def vet_command(self, cmd: str) -> Tuple[VettingVerdict, str]:
        """Evaluates shell command safety using deterministic FastPath rules."""
        cleaned = (cmd or "").strip()
        if not cleaned:
            return VettingVerdict.DENY, "PolicyGuardian: empty command refused."

        for pattern in LETHAL_PATTERNS:
            if pattern.search(cleaned):
                return (
                    VettingVerdict.DENY,
                    f"PolicyGuardian: lethal command pattern blocked ({pattern.pattern}).",
                )

        for pattern in GUARDED_PATTERNS:
            if pattern.search(cleaned):
                return (
                    VettingVerdict.CONFIRM_WITH_USER,
                    f"PolicyGuardian: guarded operation requires explicit confirmation ({cleaned}).",
                )

        return VettingVerdict.ALLOW, "Command approved by PolicyGuardian FastPath."

    def vet_file_access(
        self, target_path: str | Path, is_write: bool = False
    ) -> Tuple[VettingVerdict, str]:
        """Enforces symlink-resolved workspace path jail boundaries."""
        try:
            resolved = Path(target_path).expanduser().resolve()
        except OSError as exc:
            return VettingVerdict.DENY, f"Invalid path: {exc}"

        if is_write:
            for root in SENSITIVE_SYSTEM_ROOTS:
                if resolved == root or root in resolved.parents:
                    return (
                        VettingVerdict.DENY,
                        f"PolicyGuardian: writes under system root '{root}' are prohibited.",
                    )

        in_workspace = any(
            resolved == allowed or allowed in resolved.parents
            for allowed in self.allowed_paths
        )
        if not in_workspace:
            return (
                VettingVerdict.DENY,
                f"PolicyGuardian: path '{resolved}' escapes allowed workspace boundaries.",
            )
        return VettingVerdict.ALLOW, f"Path '{resolved}' within workspace jail."


class ToolKernel:
    """
    Capability-gated local tool execution kernel.

    Every tool invocation passes:
    1. Zanzibar ReBAC authorization (and single-use lease redemption if supplied).
    2. PolicyGuardian deterministic command/path vetting.
    3. Isolated execution (Bubblewrap jail if available and requested, or bounded subprocess).
    """

    def __init__(
        self,
        rebac: ZanzibarReBAC,
        guardian: Optional[PolicyGuardian] = None,
        workdir: Optional[str | Path] = None,
        timeout_seconds: float = 30.0,
    ):
        self.rebac = rebac
        self.workdir = Path(workdir or os.getcwd()).expanduser().resolve()
        self.guardian = guardian or PolicyGuardian(allowed_paths=[self.workdir])
        self.timeout_seconds = timeout_seconds

    _bwrap_probe_cache: Optional[bool] = None

    @staticmethod
    def has_bwrap() -> bool:
        return shutil.which("bwrap") is not None

    @classmethod
    def bwrap_usable(cls) -> bool:
        """Returns True only when bwrap exists AND user namespaces work here."""
        if cls._bwrap_probe_cache is not None:
            return cls._bwrap_probe_cache
        if not cls.has_bwrap():
            cls._bwrap_probe_cache = False
            return False
        try:
            probe = subprocess.run(
                ["bwrap", "--unshare-net", "--ro-bind", "/", "/", "/bin/true"],
                capture_output=True,
                timeout=3.0,
                shell=False,
            )
            cls._bwrap_probe_cache = probe.returncode == 0
        except OSError:
            cls._bwrap_probe_cache = False
        return cls._bwrap_probe_cache

    def _authorize_tool(
        self,
        subject: str,
        sector: str,
        required_level: AttenuationLevel,
        lease: Optional[CapabilityLease],
    ) -> None:
        if lease is not None:
            if lease.subject.strip().lower() != subject.strip().lower():
                raise AuthorizationDeniedError(
                    f"Capability lease belongs to '{lease.subject}', not '{subject}'."
                )
            if lease.object_resource.strip().lower() not in (
                sector.strip().lower(),
                "*",
            ):
                raise AuthorizationDeniedError(
                    f"Capability lease is scoped to '{lease.object_resource}', not '{sector}'."
                )
            if (
                self.rebac.ATTENUATION_RANK[lease.attenuation_level]
                < self.rebac.ATTENUATION_RANK[required_level]
            ):
                raise AuthorizationDeniedError(
                    f"Lease level {lease.attenuation_level} is below required {required_level}."
                )
            if not self.rebac.consume_lease(lease):
                raise AuthorizationDeniedError(
                    "Capability lease is invalid, expired, or already redeemed."
                )
            return

        self.rebac.authorize(
            subject=subject,
            relation="can_execute",
            object_resource=sector,
            required_level=required_level,
        )

    def run_shell(
        self,
        command: str,
        *,
        subject: str,
        sector: str = "shell",
        required_level: AttenuationLevel = AttenuationLevel.L2_STANDARD_OPERATOR,
        lease: Optional[CapabilityLease] = None,
        allow_guarded: bool = False,
        sandbox: str = "auto",
    ) -> ToolResult:
        """Executes a shell command after ReBAC, PolicyGuardian, and sandbox checks."""
        t0 = time.perf_counter()
        self._authorize_tool(subject, sector, required_level, lease)

        verdict, reason = self.guardian.vet_command(command)
        if verdict == VettingVerdict.DENY:
            raise AuthorizationDeniedError(reason)
        if verdict == VettingVerdict.CONFIRM_WITH_USER and not allow_guarded:
            raise DualCustodyRequiredError(reason)

        use_bwrap = sandbox == "bwrap" or (sandbox == "auto" and self.bwrap_usable())
        if sandbox == "bwrap" and not self.bwrap_usable():
            raise RuntimeError("Bubblewrap ('bwrap') requested but unusable in this kernel/namespace.")

        if use_bwrap:
            cmd_argv = [
                "bwrap",
                "--unshare-net",
                "--ro-bind",
                "/",
                "/",
                "--bind",
                str(self.workdir),
                str(self.workdir),
                "--tmpfs",
                "/tmp",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--chdir",
                str(self.workdir),
                "/bin/sh",
                "-c",
                command,
            ]
            sandbox_mode = "bwrap"
        else:
            cmd_argv = ["/bin/sh", "-c", command]
            sandbox_mode = "process_jail"

        try:
            proc = subprocess.run(
                cmd_argv,
                cwd=str(self.workdir),
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                shell=False,
            )
            return ToolResult(
                tool_name="shell",
                allowed=proc.returncode == 0,
                sandbox_mode=sandbox_mode,
                output=proc.stdout.strip(),
                error=proc.stderr.strip() or None,
                exit_code=proc.returncode,
                duration_seconds=round(time.perf_counter() - t0, 4),
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool_name="shell",
                allowed=False,
                sandbox_mode=sandbox_mode,
                output="",
                error=f"Command timed out after {self.timeout_seconds}s",
                exit_code=124,
                duration_seconds=round(time.perf_counter() - t0, 4),
            )

    def read_file(
        self,
        path: str | Path,
        *,
        subject: str,
        sector: str = "filesystem",
        lease: Optional[CapabilityLease] = None,
    ) -> ToolResult:
        """Reads a file strictly inside the PolicyGuardian workspace jail."""
        t0 = time.perf_counter()
        self._authorize_tool(
            subject, sector, AttenuationLevel.L1_READ_ONLY, lease
        )
        verdict, reason = self.guardian.vet_file_access(path, is_write=False)
        if verdict != VettingVerdict.ALLOW:
            raise AuthorizationDeniedError(reason)
        resolved = Path(path).expanduser().resolve()
        content = resolved.read_text(encoding="utf-8", errors="replace")
        return ToolResult(
            tool_name="read_file",
            allowed=True,
            sandbox_mode="path_jail",
            output=content,
            duration_seconds=round(time.perf_counter() - t0, 4),
        )

    def write_file(
        self,
        path: str | Path,
        content: str,
        *,
        subject: str,
        sector: str = "filesystem",
        lease: Optional[CapabilityLease] = None,
        verify_python_ast: bool = False,
    ) -> ToolResult:
        """Writes a file inside the workspace jail with optional Python AST gate."""
        t0 = time.perf_counter()
        self._authorize_tool(
            subject, sector, AttenuationLevel.L2_STANDARD_OPERATOR, lease
        )
        verdict, reason = self.guardian.vet_file_access(path, is_write=True)
        if verdict != VettingVerdict.ALLOW:
            raise AuthorizationDeniedError(reason)

        if verify_python_ast or str(path).endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:
                return ToolResult(
                    tool_name="write_file",
                    allowed=False,
                    sandbox_mode="ast_gate",
                    error=f"Python AST verification failed: {exc}",
                    exit_code=1,
                    duration_seconds=round(time.perf_counter() - t0, 4),
                )

        resolved = Path(path).expanduser().resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        return ToolResult(
            tool_name="write_file",
            allowed=True,
            sandbox_mode="path_jail",
            output=f"Wrote {len(content)} bytes to {resolved}",
            duration_seconds=round(time.perf_counter() - t0, 4),
        )

    def execute_callable(
        self,
        name: str,
        fn: Callable[..., Any],
        *args: Any,
        subject: str,
        sector: str = "runtime",
        required_level: AttenuationLevel = AttenuationLevel.L2_STANDARD_OPERATOR,
        lease: Optional[CapabilityLease] = None,
        **kwargs: Any,
    ) -> Any:
        """Capability-gates an arbitrary Python tool function."""
        self._authorize_tool(subject, sector, required_level, lease)
        return fn(*args, **kwargs)
