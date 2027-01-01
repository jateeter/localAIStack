from fastapi import APIRouter, Header
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from config import get_settings
from core import lane_tls, llm_drift

router = APIRouter(prefix="/chat", tags=["chat"])

# Worst band wins over the measures in scope (data/health/health_bands.json), so
# a state does not say which measure drove it; the hints must not guess.
_HEALTH_HINTS: dict[str, str] = {
    "thriving": "The user's health measures are all in nominal range. They are rested, recovered, and at full capacity.",
    "balanced": "One of the user's health measures, most often sleep, is slightly outside its nominal range. A gentle nudge is enough; they may benefit from an early wind-down today.",
    "watch": "Several of the user's health measures are slightly outside their nominal ranges, which often means incomplete recovery. Consider recommending lighter activities and extra rest.",
    "attention": "At least one of the user's health measures is well outside its nominal range. Do not diagnose; gently recommend a check-in with a healthcare provider if this persists.",
}


class Message(BaseModel):
    role: str  # "user" | "assistant" | "system"
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
    model: str | None = None
    temperature: float | None = 0.7
    stream: bool | None = False
    # Set to True to inject the current RE health state into the system prompt.
    # Overrides the global health_context_enabled setting for this request.
    # Set to False to explicitly disable even when health_context_enabled=True.
    health_context: bool | None = None


def _to_lc_messages(messages: list[Message]):
    mapping = {"user": HumanMessage, "assistant": AIMessage, "system": SystemMessage}
    return [mapping.get(m.role, HumanMessage)(content=m.content) for m in messages]


def _inject_health_context(
    lc_messages: list,
    health_state: str,
) -> list:
    """Prepend or append the health hint to the existing system message."""
    hint = _HEALTH_HINTS.get(health_state)
    if not hint:
        return lc_messages

    health_snippet = f"[Health context: {hint}]"
    sys_idx = next(
        (i for i, m in enumerate(lc_messages) if isinstance(m, SystemMessage)),
        None,
    )
    if sys_idx is not None:
        existing = lc_messages[sys_idx].content
        lc_messages[sys_idx] = SystemMessage(content=f"{existing}\n\n{health_snippet}")
    else:
        lc_messages = [SystemMessage(content=health_snippet)] + lc_messages
    return lc_messages


@router.post("")
async def chat(
    req: ChatRequest,
    x_health_context: str | None = Header(None),
):
    s = get_settings()
    model = req.model or s.llm_model
    llm = ChatOllama(
        base_url=s.ollama_base_url,
        model=model,
        temperature=req.temperature,
        client_kwargs=lane_tls.ollama_client_kwargs(),
    )
    lc_messages = _to_lc_messages(req.messages)

    # Resolve whether health context injection is active for this request.
    # Priority: per-request body field > X-Health-Context header > global setting.
    if req.health_context is not None:
        inject_health = req.health_context
    elif x_health_context is not None:
        inject_health = x_health_context.lower() == "enabled"
    else:
        inject_health = s.health_context_enabled

    if inject_health:
        from core.reality_bridge import current_health_state

        health_state = await run_in_threadpool(current_health_state)
        if health_state:
            lc_messages = _inject_health_context(lc_messages, health_state)

    if req.stream:

        async def _stream():
            async for chunk in llm.astream(lc_messages):
                yield chunk.content

        return StreamingResponse(_stream(), media_type="text/plain")

    response = await run_in_threadpool(llm.invoke, lc_messages)  # off the event loop (#173)
    # Engine-initiated chats each get their own generation; record the drift
    # between engines asking the same thing (core/llm_drift). A streamed reply is
    # not observed: it reaches the engine before it is complete.
    llm_drift.observe(
        "chat",
        {
            "messages": [m.model_dump() for m in req.messages],
            "model": model,
            "temperature": req.temperature,
            "healthContext": inject_health,
        },
        {"content": response.content},
    )
    return {"role": "assistant", "content": response.content, "model": model}
