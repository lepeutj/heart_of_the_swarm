from copy import deepcopy
from typing import Any

from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from heart_of_the_swarm.workflows.execution.models import ExecutionInterruption, ExecutionResult
from heart_of_the_swarm.workflows.execution.node_runner import WorkflowNodeRunner
from heart_of_the_swarm.workflows.spec import ValidatedWorkflowSpec
from heart_of_the_swarm.workflows.state import WorkflowState


class WorkflowGraph:
    """Executable LangGraph workflow with a domain-level invocation contract."""

    def __init__(
        self,
        workflow: ValidatedWorkflowSpec,
        graph: CompiledStateGraph,
        runner: WorkflowNodeRunner,
        checkpointing: bool,
    ) -> None:
        self.workflow = workflow
        self.graph = graph
        self.runner = runner
        self.checkpointing = checkpointing

    async def ainvoke(
        self,
        workflow_input: WorkflowState | None,
        *,
        recursion_limit: int | None = None,
        thread_id: str | None = None,
        checkpoint_id: str | None = None,
        resume_value: dict[str, Any] | None = None,
        interrupt_after: tuple[str, ...] = (),
    ) -> ExecutionResult:
        """Run the graph, resuming the current thread head when a checkpoint is selected."""
        if workflow_input is not None and not isinstance(workflow_input, dict):
            entrypoint = next(
                node for node in self.workflow.nodes if node.id == self.workflow.entrypoint
            )
            self.runner.reject_non_object_input(entrypoint)
        if checkpoint_id is not None and (thread_id is None or not self.checkpointing):
            raise ValueError("checkpoint resume requires a checkpointed execution thread")
        configurable: dict[str, Any] = {}
        if thread_id is not None:
            configurable["thread_id"] = thread_id
        config: dict[str, Any] = {"configurable": configurable}
        if recursion_limit is not None:
            config["recursion_limit"] = recursion_limit
        graph_input = None
        if resume_value is not None:
            if checkpoint_id is None:
                raise ValueError("workflow resume value requires a checkpoint")
            graph_input = Command(resume=resume_value)
        elif workflow_input is not None:
            graph_input = {
                "data": deepcopy(workflow_input),
                "executed_nodes": (),
                "loop_iterations": {},
                "handoff_index": 0,
            }
        result = await self.graph.ainvoke(
            graph_input,
            config=config,
            interrupt_after=[f"workflow_node__{node_id}" for node_id in interrupt_after],
        )
        snapshot_config = {"configurable": {"thread_id": thread_id}}
        snapshot = (
            await self.graph.aget_state(snapshot_config)
            if thread_id is not None and self.checkpointing
            else None
        )
        values = snapshot.values if snapshot is not None else result
        saved_config = snapshot.config.get("configurable", {}) if snapshot is not None else {}
        interruption = self._execution_interruption(snapshot.interrupts if snapshot else ())
        return ExecutionResult(
            workflow_id=self.workflow.id,
            output=deepcopy(values.get("output")),
            state=deepcopy(values["data"]),
            executed_nodes=tuple(values["executed_nodes"]),
            interrupted=bool(snapshot and snapshot.next),
            checkpoint_id=saved_config.get("checkpoint_id"),
            interruption=interruption,
            loop_iterations=dict(values.get("loop_iterations", {})),
        )

    @staticmethod
    def _execution_interruption(interruptions: tuple[Any, ...]) -> ExecutionInterruption | None:
        """Project one LangGraph interrupt into the portable runtime result."""
        if not interruptions:
            return None
        if len(interruptions) != 1:
            raise RuntimeError("V2.5a supports exactly one active workflow interruption")
        item = interruptions[0]
        value = item.value
        if not isinstance(value, dict):
            raise RuntimeError("workflow interruption payload is not an object")
        return ExecutionInterruption(
            interrupt_id=item.id,
            kind=value.get("kind"),
            node_id=value.get("node_id"),
            prompt=value.get("prompt"),
            response_schema=item.response_schema or {},
            request=value.get("request"),
        )
