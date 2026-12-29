from collections.abc import Mapping
from copy import deepcopy
from typing import NoReturn

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from heart_of_the_swarm.workflows.configs import SubworkflowNodeConfig
from heart_of_the_swarm.workflows.execution.errors import (
    WorkflowExecutionError,
    WorkflowExecutionIssue,
)
from heart_of_the_swarm.workflows.execution.graph import WorkflowGraph
from heart_of_the_swarm.workflows.execution.graph_state import (
    ExecutionFrame,
    GraphState,
    ParallelBranchOutput,
)
from heart_of_the_swarm.workflows.execution.node_runner import WorkflowNodeRunner
from heart_of_the_swarm.workflows.execution.parallel import ParallelRuntimeBranch
from heart_of_the_swarm.workflows.spec import ValidatedWorkflowNode, ValidatedWorkflowSpec
from heart_of_the_swarm.workflows.state import StatePathError, get_path, set_path


def raise_subworkflow_error(
    code: str,
    message: str,
    workflow: ValidatedWorkflowSpec,
    node: ValidatedWorkflowNode,
    cause: Exception | None = None,
) -> NoReturn:
    """Raise a normalized execution failure with parent node context."""
    error = WorkflowExecutionError(
        WorkflowExecutionIssue(
            code=code,
            message=message,
            workflow_id=workflow.id,
            node_id=node.id,
            node_type=node.type,
        )
    )
    if cause is None:
        raise error
    raise error from cause


def subworkflow_adapter(
    workflow: ValidatedWorkflowSpec,
    node: ValidatedWorkflowNode,
    child: WorkflowGraph,
    runner: WorkflowNodeRunner,
    *,
    branch: ParallelRuntimeBranch | None = None,
) -> CompiledStateGraph:
    """Build a state-isolating wrapper around one native LangGraph subgraph."""
    config = node.config
    if not isinstance(config, SubworkflowNodeConfig):
        raise TypeError(f"Node '{node.id}' has an inconsistent subworkflow configuration.")
    event_context = {"branch_id": branch.id} if branch is not None else None

    async def enter(state: GraphState) -> GraphState:
        await runner.record_started(node, event_context)
        branch_frame = (
            state.get("parallel_branches", {}).get(branch.id, {}) if branch is not None else {}
        )
        parent_data = branch_frame.get("data", state["data"])
        parent_executed = tuple(
            branch_frame.get("executed_nodes", ())
            if branch is not None
            else state.get("executed_nodes", ())
        )
        try:
            child_input = {
                name: deepcopy(get_path(parent_data, binding.from_state))
                for name, binding in config.inputs.items()
            }
        except StatePathError as exc:
            code = "workflow.execution.subworkflow_input_missing"
            message = f"Input for subworkflow node '{node.id}' could not be resolved."
            await runner.record_failed(
                node,
                error_code=code,
                safe_message=message,
                context=event_context,
            )
            raise_subworkflow_error(code, message, workflow, node, exc)
        frame: ExecutionFrame = {
            "data": deepcopy(parent_data),
            "executed_nodes": parent_executed,
            "loop_iterations": dict(state.get("loop_iterations", {})),
        }
        runner.validate_state(node, child_input)
        return {
            "data": child_input,
            "executed_nodes": (),
            "loop_iterations": {},
            "parent_frames": (*state.get("parent_frames", ()), frame),
        }

    async def exit_child(state: GraphState) -> GraphState:
        child_output = state.get("output")
        if not isinstance(child_output, Mapping):
            code = "workflow.execution.subworkflow_output_invalid"
            message = f"Subworkflow node '{node.id}' did not return an object."
            await runner.record_failed(
                node,
                error_code=code,
                safe_message=message,
                context=event_context,
            )
            raise_subworkflow_error(code, message, workflow, node)
        missing = set(config.outputs) - set(child_output)
        if missing:
            missing_names = ", ".join(sorted(missing))
            code = "workflow.execution.subworkflow_output_missing"
            message = f"Subworkflow node '{node.id}' output is missing: {missing_names}."
            await runner.record_failed(
                node,
                error_code=code,
                safe_message=message,
                context=event_context,
            )
            raise_subworkflow_error(code, message, workflow, node)
        frames = state.get("parent_frames", ())
        if not frames:
            raise_subworkflow_error(
                "workflow.execution.subworkflow_frame_missing",
                f"Subworkflow node '{node.id}' lost its parent execution frame.",
                workflow,
                node,
            )
        frame = frames[-1]
        updated = deepcopy(frame["data"])
        for name, binding in config.outputs.items():
            set_path(updated, binding.to_state, deepcopy(child_output[name]))
        runner.validate_state(node, updated)
        await runner.record_completed(node, event_context)
        if branch is not None:
            return {
                "parallel_branches": {
                    branch.id: {
                        "data": updated,
                        "executed_nodes": (*frame["executed_nodes"], node.id),
                    }
                },
                "parent_frames": frames[:-1],
            }
        return {
            "data": updated,
            "executed_nodes": (*frame["executed_nodes"], node.id),
            "loop_iterations": frame["loop_iterations"],
            "parent_frames": frames[:-1],
        }

    adapter = StateGraph(
        GraphState,
        output_schema=ParallelBranchOutput if branch is not None else None,
    )
    adapter.add_node("enter", enter)
    adapter.add_node("child", child.graph)
    adapter.add_node("exit", exit_child)
    adapter.add_edge(START, "enter")
    adapter.add_edge("enter", "child")
    adapter.add_edge("child", "exit")
    adapter.add_edge("exit", END)
    return adapter.compile(checkpointer=None)
