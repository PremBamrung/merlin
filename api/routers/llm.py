"""Local/Cloud LLM source — the rail toggle and the Settings page's status.

Thin pass-throughs to `merlin.services.llm_source`. A bad mode (or Local with no
endpoint configured) is a 400 (the service's ValueError).
"""

from __future__ import annotations

from fastapi import APIRouter

from merlin.services import llm_source

from ..schemas import LlmModeRequest, LlmStatus

router = APIRouter(prefix="/api/llm", tags=["llm"])


@router.get("/status", response_model=LlmStatus)
def status():
    return llm_source.status()


@router.put("/mode", response_model=LlmStatus)
def set_mode(body: LlmModeRequest):
    return llm_source.set_mode(body.mode)


@router.post("/probe", response_model=LlmStatus)
def probe():
    return llm_source.probe()
