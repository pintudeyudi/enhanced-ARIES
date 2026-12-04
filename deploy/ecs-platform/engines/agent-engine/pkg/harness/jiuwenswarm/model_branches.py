"""Bind model history branches to native task_tool IDs; preserve native payloads."""
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import re

BRANCH_HEADER = "X-Aries-Model-Branch"
_branch = ContextVar("aries_model_branch", default="main")
_auxiliary = ContextVar("aries_auxiliary_origin", default=None)
_auxiliary_enabled = False


def install_semantic_branch(detector, current_call_id):
    original = detector._run_semantic_eval

    @wraps(original)
    def run(self, job):
        # Capture at coroutine construction, before native create_task clears
        # ContextVars. The native job, scheduling, result and cancellation stay intact.
        parent = _branch.get()
        origin = (current_call_id() or "unavailable",
                  f"llm_thinking_loop.{job.chunk_type}.{job.ch.total_length}")

        async def bound():
            branch_token = _branch.set(parent)
            origin_token = _auxiliary.set(origin)
            try:
                return await original(self, job)
            finally:
                _auxiliary.reset(origin_token)
                _branch.reset(branch_token)

        return bound()

    detector._run_semantic_eval = run


def install_ras_purpose(agents):
    original = agents.invoke_skill

    @wraps(original)
    async def invoke(self, *, role, skill_name, **kwargs):
        origin = _auxiliary.get()
        token = _auxiliary.set((*origin[:2], role, skill_name)) if origin else None
        try:
            return await original(self, role=role, skill_name=skill_name, **kwargs)
        finally:
            if token is not None:
                _auxiliary.reset(token)

    agents.invoke_skill = invoke


def install_task_branch(task_tool):
    original = task_tool.invoke

    @wraps(original)
    async def invoke(self, inputs, **kwargs):
        call_id = kwargs.get("tool_call_id")
        if not isinstance(call_id, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", call_id):
            raise RuntimeError("model branch requires the native task_tool call ID")
        token = _branch.set(_branch.get() + "/" + call_id)
        try:
            return await original(self, inputs, **kwargs)
        finally:
            _branch.reset(token)

    task_tool.invoke = invoke


async def before_model_http(context):
    context.headers[BRANCH_HEADER] = _branch.get()
    if _auxiliary_enabled:
        from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
        call_id = get_current_llm_call_id()
        if call_id:
            context.headers["X-Aries-Native-LLM-Call-ID"] = call_id
        origin = _auxiliary.get()
        if origin:
            context.headers["X-Aries-Auxiliary-Parent-Call-ID"] = origin[0]
            context.headers["X-Aries-Auxiliary-Trigger"] = origin[1]
            if len(origin) == 4:
                context.headers["X-Aries-Auxiliary-Role"] = origin[2]
                context.headers["X-Aries-Auxiliary-Skill"] = origin[3]


async def register_extensions(registry):
    global _auxiliary_enabled
    from jiuwenswarm.extensions.hook_event import AgentServerHookEvents
    from openjiuwen.harness.tools.subagent.task_tool import TaskTool
    install_task_branch(TaskTool)
    protocol = Path(__file__).with_name("protocol.txt")
    _auxiliary_enabled = protocol.exists() and protocol.read_text().strip() == "jiuwen-model-branches-v2"
    if _auxiliary_enabled:
        from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
        from openjiuwen.harness.agent_ras.detectors.llm_thinking_loop import LlmThinkingLoopDetector
        from openjiuwen.harness.agent_ras.agents.ras_agents import RASAgents
        install_semantic_branch(LlmThinkingLoopDetector, get_current_llm_call_id)
        install_ras_purpose(RASAgents)
    registry.register(AgentServerHookEvents.BEFORE_MODEL_HTTP, before_model_http)
