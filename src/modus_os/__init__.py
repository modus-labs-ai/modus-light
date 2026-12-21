"""
Modus OS — Drop-In OpenAI-Compatible Agentic OS Gateway & Control Plane
=======================================================================
Pure-stdlib HTTP server bridging standard AI clients (`OPENAI_BASE_URL`)
to the Modus Light kernel (TokenShield, Zanzibar ReBAC, Step 5 FinOps,
Linda TupleSpace, and OTP Supervisor).
"""

__all__ = ["ModusGatewayServer", "create_gateway_server", "serve_gateway"]

from .gateway import ModusGatewayServer, create_gateway_server, serve_gateway
