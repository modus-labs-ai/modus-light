#!/usr/bin/env python3
"""
Example 06: Complete End-to-End Agentic OS Loop
===============================================
Runs a real 3-stage agent loop out of the box using:
  1. Durable SQLite WAL state
  2. Capability-leased ToolKernel workspace inspection
  3. Live HTTP `/v1/chat/completions` gateway (`reservation.max_tokens` clamped)
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from modus_light import ModusLight
from modus_os.agent import run_agentic_loop


def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "agent_os.db"
        rt = ModusLight(
            tenant_id="agentic_demo",
            spend_cap_tokens=5000,
            storage_path=db_path,
            workdir=Path(__file__).resolve().parent.parent,
        )
        outcome = run_agentic_loop(
            "Inspect repository layout and propose next hardening step",
            runtime=rt,
            upstream_url="mock",
            max_tokens=96,
        )
        if outcome["status"] != "COMPLETED":
            raise SystemExit(f"Agent loop failed: {outcome}")

        commit_res = outcome["results"]["commit"]["result"]
        print(f"Run ID:       {outcome['run_id']}")
        print(f"Persistence:  {outcome['persistence']} ({db_path.name})")
        print(f"Tuple ID:     #{commit_res['tuple_id']}")
        print(f"Tokens Spent: {outcome['finops']['consumed_tokens']}")
        print(f"Overdraft:    ${outcome['finops']['overdraft_amount']:.2f}")
        print(f"Plan Output:  {commit_res['plan']}")


if __name__ == "__main__":
    main()
