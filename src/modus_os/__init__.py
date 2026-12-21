"""
Modus OS — Drop-In OpenAI-Compatible Agentic OS Gateway & Control Plane
=======================================================================
Pure-stdlib HTTP/MCP servers and multi-turn bounded agent runtime bridging
standard AI clients (`OPENAI_BASE_URL`) and MCP hosts to ModusLight.
"""

__all__ = [
    "ModusGatewayServer",
    "ModusMCPServer",
    "ModelRouter",
    "create_gateway_server",
    "run_agentic_loop",
    "serve_gateway",
]

from .agent import run_agentic_loop
from .gateway import ModusGatewayServer, create_gateway_server, serve_gateway
from .mcp_server import ModusMCPServer
from .providers import ModelRouter
