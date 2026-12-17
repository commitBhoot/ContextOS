"""Ingest: source adapters (Context Mode DB, Claude Code transcripts), redaction and the ingest runner."""
from .context_mode_adapter import (CONTEXT_MODE_ADAPTER_VERSION, CONTEXT_MODE_MAX_SCHEMA, CONTEXT_MODE_MIN_SCHEMA,
                                   ContextModeAdapter, file_identity)
from .ingest import FaultPoint, IngestReport, ingest_source
from .redact import RULESET_ID, DeepRedactResult, Redaction, RedactResult, redact, redact_deep
from .transcript_adapter import (TRANSCRIPT_ADAPTER_VERSION, TranscriptAdapter, TranscriptFileAdapter,
                                 map_transcript_line)
from .contracts import AdapterAnomaly, IngestSource, StreamAdapter, StreamCheck, StreamPullResult

__all__ = [
    "redact", "redact_deep", "RULESET_ID", "Redaction", "RedactResult", "DeepRedactResult",
    "ContextModeAdapter", "CONTEXT_MODE_MAX_SCHEMA", "CONTEXT_MODE_MIN_SCHEMA", "CONTEXT_MODE_ADAPTER_VERSION",
    "file_identity",
    "TranscriptAdapter", "TranscriptFileAdapter", "map_transcript_line", "TRANSCRIPT_ADAPTER_VERSION",
    "ingest_source", "IngestReport", "FaultPoint",
    "IngestSource", "StreamAdapter", "StreamCheck", "StreamPullResult", "AdapterAnomaly",
]
