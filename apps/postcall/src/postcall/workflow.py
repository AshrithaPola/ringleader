"""One workflow per finished call (D37): load -> redact -> crew -> write results -> warehouse.

Temporal records each step's result in the workflow's history. If a step fails, it is retried
with backoff; if the worker dies, another picks the workflow up and replays the history, so
finished steps are not run again and the workflow resumes at the step that failed. Every step
is also idempotent on its own, so even a step that ran but whose completion was lost does no
harm when it runs again.
"""

from datetime import timedelta

from pydantic import BaseModel
from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from postcall.activities import LoadedCall
    from postcall_models import (
        CREW_ACTIVITY,
        CREW_TASK_QUEUE,
        WORKFLOW,
        CallEnded,
        CrewInput,
        CrewResult,
    )

NOT_RETRYABLE = ["CallNotFound", "UnknownCustomer"]


def retry(attempts: int, first_s: float = 2.0, max_s: float = 60.0) -> RetryPolicy:
    return RetryPolicy(
        initial_interval=timedelta(seconds=first_s),
        backoff_coefficient=2.0,
        maximum_interval=timedelta(seconds=max_s),
        maximum_attempts=attempts,
        non_retryable_error_types=NOT_RETRYABLE,
    )


# step -> (time limit per attempt, retry policy). The crew gets fewer attempts: each costs money.
STEPS = {
    "load_transcript": (timedelta(seconds=30), retry(6)),
    "redact": (timedelta(minutes=5), retry(4)),  # the first run loads spaCy's large model
    CREW_ACTIVITY: (timedelta(minutes=5), retry(3, first_s=10)),
    "write_results": (timedelta(seconds=30), retry(6)),
    "load_warehouse": (timedelta(minutes=2), retry(8, max_s=300)),  # rides out a warehouse blip
}


class PostCallOutcome(BaseModel):
    call_id: str
    qa_score: float | None
    cost_usd: float
    crew_skipped: bool  # an earlier run's result was already stored
    warehouse_rows: int


@workflow.defn(name=WORKFLOW)
class PostCallWorkflow:
    @workflow.run
    async def run(self, ev: CallEnded) -> PostCallOutcome:
        outcomes = workflow.metric_meter().create_counter(
            "postcall_workflows", "Post-call workflows finished, by customer and result"
        )
        try:
            out = await self._steps(ev)
        except Exception:
            outcomes.add(1, {"customer": ev.customer_id, "result": "failed"})
            raise
        outcomes.add(1, {"customer": ev.customer_id, "result": "ok"})
        return out

    async def _steps(self, ev: CallEnded) -> PostCallOutcome:
        loaded = await self._step("load_transcript", ev, LoadedCall)
        crew_input = await self._step("redact", ev, CrewInput)
        result = loaded.existing
        if result is None:
            result = await self._step(CREW_ACTIVITY, crew_input, CrewResult, CREW_TASK_QUEUE)
        await self._step("write_results", result, type(None))
        rows = await self._step("load_warehouse", ev, int)
        return PostCallOutcome(
            call_id=ev.call_id,
            qa_score=result.qa.score,
            cost_usd=result.usage.usd,
            crew_skipped=loaded.existing is not None,
            warehouse_rows=rows,
        )

    async def _step[T](
        self, name: str, arg: BaseModel, result: type[T], queue: str | None = None
    ) -> T:
        timeout, policy = STEPS[name]
        out: T = await workflow.execute_activity(
            name,
            arg,
            result_type=result,
            task_queue=queue,
            start_to_close_timeout=timeout,
            retry_policy=policy,
        )
        return out
