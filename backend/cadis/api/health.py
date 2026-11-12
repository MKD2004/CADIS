from fastapi import APIRouter

from cadis.answer import llm
from cadis.config import get_settings

router = APIRouter(tags=["health"])


@router.get("/health")
def health():
    return {"status": "ok", "service": get_settings().health_name, "llm": llm.llm_status()}
