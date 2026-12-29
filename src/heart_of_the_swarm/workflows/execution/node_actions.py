from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy

from langgraph.types import Command, interrupt

from heart_of_the_swarm.approval_grants import (
    CapabilityApprovalInterruptResponse,
    CapabilityApprovalRequest,
    CapabilityApprovalResume,
)
from heart_of_the_swarm.capability_authorization import CapabilityApprovalRequired
from heart_of_the_swarm.workflows.configs import (
    HumanApprovalNodeConfig,
    SupervisorNodeConfig,
    SupervisorTargetConfig,
)
from heart_of_the_swarm.workflows.execution.errors import (
    WorkflowExecutionError,
    WorkflowExecutionIssue,
)
from heart_of_the_swarm.workflows.execution.graph_state import (
    GraphState,
    ParallelBranchFrame,
)
from heart_of_the_swarm.workflows.execution.node_runner import WorkflowNodeRunner
from heart_of_the_swarm.workflows.execution.parallel import (
    ParallelRuntimeBranch,
    ParallelRuntimeRegion,
    merge_parallel_states,
)
from heart_of_the_swarm.workflows.interruptions import ApprovalResponse
from heart_of_the_swarm.workflows.spec import ValidatedWorkflowNode, WorkflowEdge
from heart_of_the_swarm.workflows.state import StatePathError, set_path
from heart_of_the_swarm.workflows.supervisors import FinishDecision, HandoffDecision


def graph_node_id(node_id: str) -> str:
    """Namespace public node IDs away from LangGraph state and reserved identifiers."""
    return f"workflow_node__{node_id}"


def node_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    outgoing_edges: list[WorkflowEdge],
) -> Callable[[GraphState], Awaitable[GraphState]]:
    """Adapt one product node to the LangGraph state-update contract."""

    async def execute(state: GraphState) -> GraphState:
        result = await runner.run(
            node,
            outgoing_edges,
            state["data"],
            tuple(state.get("executed_nodes", ())),
        )
        update: GraphState = {
            "data": result.state,
            "executed_nodes": result.executed_nodes,
        }
        if result.selected_target is not None:
            update["selected_target"] = result.selected_target
            selected_edge = next(
                edge for edge in outgoing_edges if edge.target == result.selected_target
            )
            if selected_edge.loop is not None:
                iterations = dict(state.get("loop_iterations", {}))
                next_iteration = iterations.get(selected_edge.loop.id, 0) + 1
                if next_iteration > selected_edge.loop.max_iterations:
                    raise WorkflowExecutionError(
                        WorkflowExecutionIssue(
                            code="workflow.execution.iteration_limit",
                            message=(
                                f"Loop '{selected_edge.loop.id}' exceeded its limit of "
                                f"{selected_edge.loop.max_iterations} iterations."
                            ),
                            workflow_id=runner.workflow.id,
                            node_id=node.id,
                            node_type=node.type,
                        )
                    )
                iterations[selected_edge.loop.id] = next_iteration
                update["loop_iterations"] = iterations
        if result.is_output:
            update["output"] = result.output
        return update

    return execute


def human_approval_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
) -> Callable[[GraphState], Awaitable[GraphState]]:
    """Suspend through LangGraph and write state only after a future valid resume."""
    config = node.config
    if not isinstance(config, HumanApprovalNodeConfig):
        raise TypeError(f"Node '{node.id}' has an inconsistent approval configuration.")

    async def execute(state: GraphState) -> GraphState:
        await runner.record_started(node)
        response = interrupt(
            {
                "kind": "approval",
                "node_id": node.id,
                "prompt": config.prompt,
            },
            response_schema=ApprovalResponse,
        )
        approval = ApprovalResponse.model_validate(response)
        updated = deepcopy(state["data"])
        set_path(updated, config.output.to_state, approval.approved)
        runner.validate_state(node, updated)
        await runner.record_completed(node)
        return {
            "data": updated,
            "executed_nodes": (*tuple(state.get("executed_nodes", ())), node.id),
        }

    return execute


def connector_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    outgoing_edges: list[WorkflowEdge],
) -> Callable[[GraphState], Awaitable[GraphState]]:
    """Suspend an approval-required connector and consume its grant on resume."""

    async def execute(state: GraphState) -> GraphState:
        executed_nodes = tuple(state.get("executed_nodes", ()))
        try:
            result = await runner.run(
                node,
                outgoing_edges,
                state["data"],
                executed_nodes,
            )
        except CapabilityApprovalRequired as pending:
            request = CapabilityApprovalRequest(
                authorization=pending.request,
                arguments_fingerprint=pending.arguments_fingerprint,
            )
            response = interrupt(
                {
                    "kind": "capability_approval",
                    "node_id": node.id,
                    "prompt": f"Allow {pending.request.resource} for this request?",
                    "request": request.model_dump(mode="json"),
                },
                response_schema=CapabilityApprovalInterruptResponse,
            )
            approval = CapabilityApprovalResume.model_validate(
                response.model_dump()
                if isinstance(response, CapabilityApprovalInterruptResponse)
                else response
            )
            if not approval.approved or approval.grant_id is None:
                issue = WorkflowExecutionIssue(
                    code="workflow.execution.capability_approval_rejected",
                    message=f"Capability approval for connector '{node.id}' was rejected.",
                    workflow_id=runner.workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
                await runner.record_failed(
                    node,
                    error_code=issue.code,
                    safe_message=issue.message,
                )
                raise WorkflowExecutionError(issue) from pending
            result = await runner.resume_connector(
                node,
                state["data"],
                executed_nodes,
                approval.grant_id,
            )
        return {
            "data": result.state,
            "executed_nodes": result.executed_nodes,
        }

    return execute


def supervisor_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    graph_node_ids: Mapping[str, str],
    nodes_by_id: Mapping[str, ValidatedWorkflowNode],
    finish_target: str,
    max_handoffs: int,
) -> Callable[[GraphState], Awaitable[Command]]:
    """Translate one validated supervisor decision into a native LangGraph command."""
    config = node.config
    if not isinstance(config, SupervisorNodeConfig):
        raise TypeError(f"Node '{node.id}' has an inconsistent supervisor configuration.")

    async def execute(state: GraphState) -> Command:
        active_target = state.get("active_target")
        if active_target is not None and state.get("active_supervisor") == node.id:
            await runner.record_event(
                "handoff.completed",
                nodes_by_id[active_target],
                {
                    "supervisor_node_id": node.id,
                    "target_node_id": active_target,
                    "handoff_index": int(state.get("handoff_index", 0)),
                },
            )
        result = await runner.run(
            node,
            [],
            state["data"],
            tuple(state.get("executed_nodes", ())),
        )
        decision = result.supervisor_decision
        if decision is None:
            raise TypeError(f"Supervisor node '{node.id}' returned no decision.")
        if isinstance(decision.root, FinishDecision):
            updated = deepcopy(result.state)
            set_path(updated, config.finish_output.to_state, deepcopy(decision.root.result))
            runner.validate_state(node, updated)
            return Command(
                update={
                    "data": updated,
                    "executed_nodes": result.executed_nodes,
                    "handoff_task": None,
                    "active_supervisor": None,
                    "active_target": None,
                },
                goto=graph_node_ids[finish_target],
            )

        if not isinstance(decision.root, HandoffDecision):
            raise TypeError(f"Supervisor node '{node.id}' returned an unknown decision.")
        handoff_index = int(state.get("handoff_index", 0)) + 1
        event_data = {
            "supervisor_node_id": node.id,
            "target_node_id": decision.root.target,
            "handoff_index": handoff_index,
        }
        if handoff_index > max_handoffs:
            await runner.record_event("handoff.limit_reached", node, event_data)
            raise WorkflowExecutionError(
                WorkflowExecutionIssue(
                    code="workflow.execution.handoff_limit_reached",
                    message=f"Supervisor '{node.id}' exceeded {max_handoffs} handoffs.",
                    workflow_id=runner.workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
            )
        await runner.record_event("handoff.started", node, event_data)
        return Command(
            update={
                "data": result.state,
                "executed_nodes": result.executed_nodes,
                "handoff_index": handoff_index,
                "handoff_task": decision.root.task,
                "active_supervisor": node.id,
                "active_target": decision.root.target,
            },
            goto=graph_node_ids[decision.root.target],
        )

    return execute


def delegated_agent_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    supervisor: ValidatedWorkflowNode,
    target_config: SupervisorTargetConfig,
    supervisor_graph_node_id: str,
) -> Callable[[GraphState], Awaitable[Command]]:
    """Execute one delegated agent task and return control to its supervisor."""

    async def execute(state: GraphState) -> Command:
        handoff_index = int(state.get("handoff_index", 0))
        event_data = {
            "supervisor_node_id": supervisor.id,
            "target_node_id": node.id,
            "handoff_index": handoff_index,
        }
        try:
            result = await runner.run(
                node,
                [],
                state["data"],
                tuple(state.get("executed_nodes", ())),
                event_data,
                {target_config.task_field: state["handoff_task"]},
            )
        except Exception:
            await runner.record_event("handoff.failed", node, event_data)
            raise
        return Command(
            update={
                "data": result.state,
                "executed_nodes": result.executed_nodes,
            },
            goto=supervisor_graph_node_id,
        )

    return execute


def parallel_node_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    outgoing_edges: list[WorkflowEdge],
    branch: ParallelRuntimeBranch,
) -> Callable[[GraphState], Awaitable[GraphState]]:
    """Execute one node against its branch-local state frame."""

    async def execute(state: GraphState) -> GraphState:
        frame = state.get("parallel_branches", {}).get(branch.id, {})
        result = await runner.run(
            node,
            outgoing_edges,
            frame.get("data", deepcopy(state["data"])),
            tuple(frame.get("executed_nodes", ())),
            {"branch_id": branch.id},
        )
        updated: ParallelBranchFrame = {
            "data": result.state,
            "executed_nodes": result.executed_nodes,
        }
        if result.selected_target is not None:
            updated["selected_target"] = result.selected_target
        return {"parallel_branches": {branch.id: updated}}

    return execute


def parallel_join_action(
    runner: WorkflowNodeRunner,
    node: ValidatedWorkflowNode,
    outgoing_edges: list[WorkflowEdge],
    region: ParallelRuntimeRegion,
) -> Callable[[GraphState], Awaitable[GraphState]]:
    """Merge completed branch frames, then execute the public all-join node once."""

    async def execute(state: GraphState) -> GraphState:
        frames = state.get("parallel_branches", {})
        missing = [branch.id for branch in region.branches if branch.id not in frames]
        if missing:
            raise WorkflowExecutionError(
                WorkflowExecutionIssue(
                    code="workflow.execution.parallel_branch_missing",
                    message="Parallel join is missing completed branches: " + ", ".join(missing),
                    workflow_id=runner.workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
            )
        branch_states = {branch.id: frames[branch.id]["data"] for branch in region.branches}
        branch_nodes = {
            branch.id: tuple(frames[branch.id].get("executed_nodes", ()))
            for branch in region.branches
        }
        try:
            merged = merge_parallel_states(
                state["data"],
                region,
                branch_states,
                branch_nodes,
            )
        except (StatePathError, TypeError, ValueError) as exc:
            raise WorkflowExecutionError(
                WorkflowExecutionIssue(
                    code="workflow.execution.parallel_reduction_failed",
                    message=f"Parallel state reduction failed at join '{node.id}': {exc}.",
                    workflow_id=runner.workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
            ) from exc
        executed_nodes = tuple(state.get("executed_nodes", ())) + tuple(
            node_id for branch in region.branches for node_id in branch_nodes[branch.id]
        )
        result = await runner.run(node, outgoing_edges, merged, executed_nodes)
        update: GraphState = {
            "data": result.state,
            "executed_nodes": result.executed_nodes,
        }
        if result.selected_target is not None:
            update["selected_target"] = result.selected_target
        if result.is_output:
            update["output"] = result.output
        return update

    return execute


async def parallel_branch_completed(_state: GraphState) -> GraphState:
    """Mark one branch endpoint for LangGraph's grouped all-join edge."""
    return {}


def parallel_selected_target(branch_id: str) -> Callable[[GraphState], str]:
    """Read a condition route from one isolated branch frame."""

    def selected(state: GraphState) -> str:
        return state["parallel_branches"][branch_id]["selected_target"]

    return selected


def selected_target(state: GraphState) -> str:
    """Return the route selected by the condition node that just executed."""
    return state["selected_target"]
