#!/usr/bin/env bash
# Run from the repository root with both virtual environments installed.
set -euo pipefail
export LOOKUP_ROOT="$PWD"
cd benchmarks
# Only replace the warm server command. Ingestion, indexing, the MCP contract,
# query set and scoring are all those of bm-bench's normal bm-local provider.
.venv/bin/python -c '
from pathlib import Path
import os
from unittest.mock import patch
from basic_memory_benchmarks.cli import main
from basic_memory_benchmarks.providers import bm_local
root = Path(os.environ["LOOKUP_ROOT"])
client = bm_local.WarmMcpClient
def lookup_client(*, command, args, env):
    assert args[-1] == "mcp"
    return client(command=str(root / ".venv/bin/python"),
                  args=[str(root / "test-int/semantic/lookup_mcp.py"), "mcp"], env=env)
with patch.object(bm_local, "WarmMcpClient", lookup_client):
    main()
' run retrieval --providers bm-local --strict-providers --dataset-id locomo \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo/docs \
  --queries-path benchmarks/generated/locomo/queries.json \
  --bm-local-path "$LOOKUP_ROOT" --bm-source local-snapshot-lookup "$@"
