"""LLM tools for a deployment.

Phase 1 has no real tools: appointment requests are recorded as a stub and staff confirm later.
Phase 2 replaces `tools_for` with schemas and handlers backed by the tool gateway; nothing
else in the pipeline needs to change because handlers travel on the schemas.
"""

from typing import Any

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.services.llm_service import FunctionCallParams

from voice_runtime.config import Deployment

BOOKING_TOOLS = {"book_appointment", "reschedule_appointment", "cancel_appointment"}

STUB_REPLY = "I'll confirm that shortly."


async def _record_appointment_request(params: FunctionCallParams) -> None:
    # Arguments hold PHI (name, DOB), so log only which fields arrived, never their values.
    args: dict[str, Any] = dict(params.arguments)
    logger.info(
        "appointment request recorded (stub)",
        action=args.get("action"),
        fields=sorted(k for k, v in args.items() if v),
    )
    await params.result_callback(
        {"status": "pending_staff_confirmation", "tell_caller": STUB_REPLY}
    )


RECORD_APPOINTMENT_REQUEST = FunctionSchema(
    name="record_appointment_request",
    description=(
        "Record a caller's request to book, reschedule or cancel an appointment once you have "
        "their full name, date of birth and what they want. The clinic confirms it later; "
        "after calling this, tell the caller you'll confirm it shortly."
    ),
    properties={
        "action": {"type": "string", "enum": ["book", "reschedule", "cancel"]},
        "full_name": {"type": "string"},
        "date_of_birth": {"type": "string", "description": "As the caller said it."},
        "preferred_time": {"type": "string", "description": "Requested day/time, if any."},
        "reason": {"type": "string", "description": "Visit reason in the caller's words."},
    },
    required=["action", "full_name", "date_of_birth"],
    handler=_record_appointment_request,
)


def tools_for(deployment: Deployment) -> list[FunctionSchema]:
    if BOOKING_TOOLS & set(deployment.tools.enabled):
        return [RECORD_APPOINTMENT_REQUEST]
    return []
