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
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from .exceptions import AuthorizationDeniedError, DualCustodyRequiredError
from .rebac import ZanzibarReBAC
from .types import AttenuationLevel, CapabilityLease, ToolResult, VettingVerdict

LETHAL_PATTERNS = [
    re.compile(
        r"\brm\s+(?:-[rRfF]+|--recursive|--force)(?:\s+(?:-[rRfF]+|--recursive|--force))*\s+"
        r"(?:/|~|\$HOME|\*|\.\.)(?:\s|$|/)",
        re.IGNORECASE,
    ),
    re.compile(r">\s*/dev/(?:sd[a-z]|nvme[0-9]n[0-9]|mem|kmem)\b", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.IGNORECASE),
    re.compile(r"\b(?:mkfs|dd\s+if=.*of=/dev/|shutdown|reboot|poweroff)\b", re.IGNORECASE),
    re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)", re.IGNORECASE),
    re.compile(
        r"(?:base64\s+(?:-d|--decode)|curl\s+.*|wget\s+.*)\|\s*(?:/bin/)?(?:ba|da|z)?sh\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bpython(?:\d+(?:\.\d+)*)?\s+-c\s+.*(?:shutil\.rmtree|os\.system|subprocess\.)", re.IGNORECASE),
]

GUARDED_PATTERNS = [
    re.compile(r"\bgit\s+push\s+(?:--force|-f)\b", re.IGNORECASE),
    re.compile(r"\bDROP\s+(?:DATABASE|SCHEMA|TABLE|COLUMN)\b", re.IGNORECASE),
    re.compile(r"\bTRUNCATE\s+(?:TABLE)?\b", re.IGNORECASE),
    re.compile(r"\bsystemctl\s+(?:stop|disable|mask|restart)\b", re.IGNORECASE),
    re.compile(r"\brm\s+-[rRfF]+\b", re.IGNORECASE),
]

_SAFE_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")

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
        """Evaluates shell command safety including backslash-dequoted obfuscations."""
        cleaned = (cmd or "").strip()
        if not cleaned:
            return VettingVerdict.DENY, "PolicyGuardian: empty command refused."

        # Strip single-character shell backslash obfuscations (e.g. `r\m -rf /`).
        candidates = [cleaned]
        de_escaped = re.sub(r"\\([A-Za-z0-9_/-])", r"\1", cleaned)
        if de_escaped != cleaned:
            candidates.append(de_escaped)
        try:
            tokens = shlex.split(de_escaped)
            if tokens:
                candidates.append(" ".join(tokens))
        except ValueError as exc:
            return (
                VettingVerdict.DENY,
                f"PolicyGuardian: malformed shell quoting refused ({exc}).",
            )

        for cand in candidates:
            for pattern in LETHAL_PATTERNS:
                if pattern.search(cand):
                    return (
                        VettingVerdict.DENY,
                        f"PolicyGuardian: lethal command pattern blocked ({pattern.pattern}).",
                    )

        for cand in candidates:
            for pattern in GUARDED_PATTERNS:
                if pattern.search(cand):
                    return (
                        VettingVerdict.CONFIRM_WITH_USER,
                        f"PolicyGuardian: guarded operation requires explicit confirmation ({cleaned}).",
                    )

        return VettingVerdict.ALLOW, "Command approved by PolicyGuardian FastPath."

    @staticmethod
    def verify_python_ast(
        source: str, *, reject_placeholders: bool = False
    ) -> Tuple[bool, Optional[str]]:
        """Parses Python source and optionally detects placeholder/slop patterns."""
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            return False, f"Python AST verification failed: {exc}"

        if reject_placeholders:
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    return False, "AST gate rejected bare 'except:' handler"
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    body = node.body
                    if len(body) == 1 and isinstance(body[0], ast.Pass):
                        return False, f"AST gate rejected empty stub function '{node.name}'"
                    if len(body) == 1 and isinstance(body[0], ast.Raise):
                        exc_node = body[0].exc
                        if (
                            isinstance(exc_node, ast.Call)
                            and isinstance(exc_node.func, ast.Name)
                            and exc_node.func.id == "NotImplementedError"
                        ):
                            return (
                                False,
                                f"AST gate rejected NotImplementedError stub '{node.name}'",
                            )
        return True, None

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
        strict_sandbox: bool = False,
    ):
        self.rebac = rebac
        self.workdir = Path(workdir or os.getcwd()).expanduser().resolve()
        self.guardian = guardian or PolicyGuardian(allowed_paths=[self.workdir])
        self.timeout_seconds = timeout_seconds
        self.strict_sandbox = strict_sandbox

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
                [
                    "bwrap",
                    "--clearenv",
                    "--unshare-net",
                    "--unshare-pid",
                    "--unshare-ipc",
                    "--unshare-uts",
                    "--die-with-parent",
                    "--new-session",
                    "--ro-bind",
                    "/",
                    "/",
                    "/bin/true",
                ],
                capture_output=True,
                timeout=3.0,
                shell=False,
            )
            cls._bwrap_probe_cache = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            cls._bwrap_probe_cache = False
        return cls._bwrap_probe_cache

    def _authorize_tool(
        self,
        subject: str,
        sector: str,
        required_level: AttenuationLevel,
        lease: Optional[CapabilityLease],
        relation: str = "can_execute",
    ) -> None:
        if lease is not None:
            if lease.subject.strip().lower() != subject.strip().lower():
                raise AuthorizationDeniedError(
                    f"Capability lease belongs to '{lease.subject}', not '{subject}'."
                )
            if lease.relation.strip().lower() != relation.strip().lower():
                raise AuthorizationDeniedError(
                    f"Capability lease relation '{lease.relation}' does not match '{relation}'."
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
        strict_sandbox: Optional[bool] = None,
    ) -> ToolResult:
        """Executes a shell command after ReBAC, PolicyGuardian, and sandbox checks."""
        t0 = time.perf_counter()
        self._authorize_tool(subject, sector, required_level, lease)

        verdict, reason = self.guardian.vet_command(command)
        if verdict == VettingVerdict.DENY:
            raise AuthorizationDeniedError(reason)
        if verdict == VettingVerdict.CONFIRM_WITH_USER and not allow_guarded:
            raise DualCustodyRequiredError(reason)

        require_bwrap = self.strict_sandbox if strict_sandbox is None else strict_sandbox
        use_bwrap = sandbox == "bwrap" or (sandbox == "auto" and self.bwrap_usable())
        if (sandbox == "bwrap" or require_bwrap) and not self.bwrap_usable():
            raise RuntimeError(
                "Bubblewrap ('bwrap') isolation is required but unusable in this kernel/namespace."
            )

        clean_env = {k: os.environ[k] for k in _SAFE_ENV_ALLOWLIST if k in os.environ}
        if "PATH" not in clean_env:
            clean_env["PATH"] = "/usr/local/bin:/usr/bin:/bin"

        if use_bwrap:
            # Mount `--tmpfs /tmp` BEFORE `--bind workdir` so test tempdirs under `/tmp` remain reachable.
            path_env = clean_env["PATH"]
            cmd_argv = [
                "bwrap",
                "--clearenv",
                "--unshare-net",
                "--unshare-pid",
                "--unshare-ipc",
                "--unshare-uts",
                "--die-with-parent",
                "--new-session",
                "--setenv",
                "PATH",
                path_env,
                "--setenv",
                "HOME",
                str(self.workdir),
                "--ro-bind",
                "/",
                "/",
                "--tmpfs",
                "/tmp",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--bind",
                str(self.workdir),
                str(self.workdir),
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
                env=clean_env,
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
        raw_path = Path(path)
        resolved = (raw_path if raw_path.is_absolute() else (self.workdir / raw_path)).expanduser().resolve()
        verdict, reason = self.guardian.vet_file_access(resolved, is_write=False)
        if verdict != VettingVerdict.ALLOW:
            raise AuthorizationDeniedError(reason)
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
        reject_placeholders: bool = False,
    ) -> ToolResult:
        """Writes a file inside the workspace jail with optional Python AST & anti-slop gate."""
        t0 = time.perf_counter()
        self._authorize_tool(
            subject, sector, AttenuationLevel.L2_STANDARD_OPERATOR, lease
        )
        raw_path = Path(path)
        resolved = (raw_path if raw_path.is_absolute() else (self.workdir / raw_path)).expanduser().resolve()
        verdict, reason = self.guardian.vet_file_access(resolved, is_write=True)
        if verdict != VettingVerdict.ALLOW:
            raise AuthorizationDeniedError(reason)

        if verify_python_ast or str(path).endswith(".py"):
            ok, ast_err = self.guardian.verify_python_ast(
                content, reject_placeholders=reject_placeholders
            )
            if not ok:
                return ToolResult(
                    tool_name="write_file",
                    allowed=False,
                    sandbox_mode="ast_gate",
                    error=ast_err,
                    exit_code=1,
                    duration_seconds=round(time.perf_counter() - t0, 4),
                )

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
