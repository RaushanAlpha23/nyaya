"""LangSmith tracing switch. A stub until the agent graphs exist (M5 and M6).

Boundary rule from the spec:
- LangSmith answers "what did the model do" (node runs, LLM calls, tool calls).
- The Postgres audit_log answers "who approved what".
LangSmith is NOT a system of record. Everything must keep working, and the audit log must stay
complete, when tracing is off. That is why tracing is a switch, and why it defaults to off: the
free plan has a monthly trace quota.

Privacy: a trace contains the prompts and tool results it records, and they are sent to
LangSmith's servers. Steps that handle sensitive text must run with tracing off, or after PII
masking, or on the local "data cannot leave" model.

The environment variable names below are the ones LangSmith documents at the time of writing, plus
the older LangChain names. Verify both when the langsmith package is installed in M5.
"""

import os

from nyaya.config import Settings, get_settings

_TRACING_VARS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2")


def configure_tracing(settings: Settings | None = None) -> bool:
    """Apply the tracing switch to the process environment. Returns True if tracing is on."""
    s = settings or get_settings()

    if not s.langsmith_enabled or s.langsmith_api_key is None:
        for name in _TRACING_VARS:
            os.environ[name] = "false"
        return False

    for name in _TRACING_VARS:
        os.environ[name] = "true"
    os.environ["LANGSMITH_API_KEY"] = s.langsmith_api_key.get_secret_value()
    os.environ["LANGSMITH_PROJECT"] = s.langsmith_project
    return True


def trace_config(
    *,
    tenant_id: str,
    case_id: str | None = None,
    prompt_version: str | None = None,
) -> dict[str, object]:
    """Tags and metadata to attach to every agent run, so a trace can be tied to a tenant and case.

    The shape ({"tags": [...], "metadata": {...}}) is what LangChain and LangGraph accept as the
    `config` argument of a run.
    """
    metadata: dict[str, str] = {"tenant_id": tenant_id}
    if case_id:
        metadata["case_id"] = case_id
    if prompt_version:
        metadata["prompt_version"] = prompt_version
    tags = [f"{key}:{value}" for key, value in metadata.items()]
    return {"tags": tags, "metadata": metadata}
