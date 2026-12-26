"""MIB — Memory Intelligence Benchmark reference implementation.

Runner, evaluators, calibration harness, and evaluation service for MIB.
``__version__`` tracks the package version in ``pyproject.toml`` and is the
single source for every version string emitted into reports and artifacts.
"""

__version__ = "0.16.1"

# Benchmark specification version, independent of the implementation version.
MIB_VERSION = "0.2"
MEASUREMENT_REVISION = "0.6.1"
PACK_REPORT_VERSION = "0.7.1"
AGENT_PROTOCOL_V1 = "mib-agent/0.1"
AGENT_PROTOCOL_V2 = "mib-agent/0.2"
MEMORY_BACKEND_PROTOCOL_V1 = "mib-memory-backend/0.1"
MEMORY_BACKEND_PROTOCOL_V2 = "mib-memory-backend/0.2"
