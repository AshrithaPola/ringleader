"""The call-ended event (D37): once a call's transcript is saved, start its post-call workflow.

It is started by name, so the runtime needs only Temporal's client, not the worker's code. The
workflow id is derived from the call id, so a repeated event joins the running workflow or finds
the finished one: one workflow per call. Started inside the call's span with Temporal's tracing
interceptor, so the post-call spans land in the call's own trace.

Without TEMPORAL_ADDRESS nothing is started: local runs and tests don't need Temporal. With it,
payloads are encrypted (D49): TEMPORAL_PAYLOAD_KEY is required, checked at server startup.
"""

from collections.abc import Mapping
from typing import Protocol

from loguru import logger
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.converter import DataConverter
from temporalio.exceptions import WorkflowAlreadyStartedError

from postcall_models import TASK_QUEUE, WORKFLOW, CallEnded, workflow_id
from postcall_models.codec import encrypted_data_converter


class CallEvents(Protocol):
    async def call_ended(self, ev: CallEnded) -> None: ...


class NoCallEvents:
    async def call_ended(self, ev: CallEnded) -> None:
        logger.debug("TEMPORAL_ADDRESS not set; no post-call workflow")


class TemporalCallEvents:
    def __init__(
        self,
        address: str | None = None,
        namespace: str = "default",
        *,
        client: Client | None = None,
        task_queue: str = TASK_QUEUE,
        data_converter: DataConverter | None = None,
    ) -> None:
        self.address = address
        self.data_converter = data_converter
        self.namespace = namespace
        self.task_queue = task_queue
        self._client = client

    async def client(self) -> Client:
        if self._client is None:
            assert self.address and self.data_converter
            self._client = await Client.connect(
                self.address,
                namespace=self.namespace,
                data_converter=self.data_converter,
                interceptors=[TracingInterceptor()],
            )
        return self._client

    async def call_ended(self, ev: CallEnded) -> None:
        client = await self.client()
        try:
            await client.start_workflow(
                WORKFLOW,
                ev,
                id=workflow_id(ev.call_id),
                task_queue=self.task_queue,
                # Running: join it. Failed: a new event may retry it. Completed: done.
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            logger.info("post-call workflow already completed for this call")
            return
        logger.info("post-call workflow started")


_events: dict[str, CallEvents] = {}


def call_events(env: Mapping[str, str]) -> CallEvents:
    """One per address for the process (the client holds a connection)."""
    address = env.get("TEMPORAL_ADDRESS", "").strip()
    if not address:
        return NoCallEvents()
    if address not in _events:
        _events[address] = TemporalCallEvents(
            address,
            env.get("TEMPORAL_NAMESPACE", "default"),
            data_converter=encrypted_data_converter(env),
        )
    return _events[address]
