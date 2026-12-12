import os
import sys
from pathlib import Path

os.environ["TOOLS_LATENCY_MS"] = "0"
os.environ["TOOLS_TIMEOUT_RATE"] = "0"
os.environ["AGENT_TRACE_DIR"] = str(Path(__file__).resolve().parent / ".traces")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
