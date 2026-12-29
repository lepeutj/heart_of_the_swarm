from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence

from langchain_core.callbacks import BaseCallbackHandler
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from heart_of_the_swarm.agent_runtime import AgentRunner
from heart_of_the_swarm.approval_grants import ApprovalGrantConsumer
from heart_of_the_swarm.capability_authorization import CapabilityAuthorizer
from heart_of_the_swarm.observability import RuntimeCallbackHandler
from heart_of_the_swarm.tools import ToolRegistry
from heart_of_the_swarm.workflows.configs import (
    HumanApprovalNodeConfig,
    SubworkflowNodeConfig,
    SupervisorNodeConfig,
    SupervisorTargetConfig,
)
from heart_of_the_swarm.workflows.documents import WorkflowVersionSnapshot
from heart_of_the_swarm.workflows.enums import NodeType
from heart_of_the_swarm.workflows.execution.agent_versions import AgentVersionResolver
from heart_of_the_swarm.workflows.execution.errors import (
    WorkflowExecutionError,
    WorkflowExecutionIssue,
)
from heart_of_the_swarm.workflows.execution.execution_budget import ExecutionBudget
from heart_of_the_swarm.workflows.execution.graph import WorkflowGraph
from heart_of_the_swarm.workflows.execution.graph_state import GraphState
from heart_of_the_swarm.workflows.execution.node_actions import (
    connector_action,
    delegated_agent_action,
    graph_node_id,
    human_approval_action,
    node_action,
    parallel_branch_completed,
    parallel_join_action,
    parallel_node_action,
    parallel_selected_target,
    selected_target,
    supervisor_action,
)
from heart_of_the_swarm.workflows.execution.node_runner import WorkflowNodeRunner
from heart_of_the_swarm.workflows.execution.parallel import (
    ParallelRuntimeRegion,
    build_parallel_runtime_region,
)
from heart_of_the_swarm.workflows.execution.subworkflow import (
    raise_subworkflow_error,
    subworkflow_adapter,
)
from heart_of_the_swarm.workflows.execution.workflow_versions import WorkflowVersionResolver
from heart_of_the_swarm.workflows.spec import (
    ValidatedWorkflowNode,
    ValidatedWorkflowSpec,
    WorkflowEdge,
)
from heart_of_the_swarm.workflows.subworkflows import validate_subworkflow_mappings
from heart_of_the_swarm.workflows.validation import WorkflowValidator


class WorkflowGraphFactory:
    """Translate a validated workflow directly into a LangGraph StateGraph."""

    def __init__(
        self,
        *,
        agent_runner: AgentRunner | None = None,
        agent_versions: AgentVersionResolver | None = None,
        workflow_versions: WorkflowVersionResolver | None = None,
        validator: WorkflowValidator | None = None,
        capabilities: ToolRegistry | None = None,
        capability_authorizer: CapabilityAuthorizer | None = None,
        approval_grants: ApprovalGrantConsumer | None = None,
    ) -> None:
        self.agent_runner = agent_runner
        self.agent_versions = agent_versions
        self.workflow_versions = workflow_versions
        self.validator = validator
        self.capabilities = capabilities
        self.capability_authorizer = capability_authorizer
        self.approval_grants = approval_grants

    def create(
        self,
        workflow: ValidatedWorkflowSpec,
        *,
        callback: RuntimeCallbackHandler | None = None,
        workflow_run_id: str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        event_sink: Callable[[str, ValidatedWorkflowNode, dict], Awaitable[None]] | None = None,
        workflow_version_id: str | None = None,
        execution_path: str = "root",
        max_handoffs: int = 20,
        max_state_bytes: int = 5_000_000,
        agent_callbacks: Sequence[BaseCallbackHandler] = (),
        execution_budget: ExecutionBudget | None = None,
    ) -> WorkflowGraph:
        """Build one graph while resolving registered capabilities up front."""
        if not isinstance(workflow, ValidatedWorkflowSpec):
            raise TypeError("WorkflowGraphFactory requires a ValidatedWorkflowSpec.")
        if any(node.type == NodeType.SUBWORKFLOW for node in workflow.nodes):
            raise RuntimeError("Subworkflow compilation requires WorkflowGraphFactory.acreate().")

        return self._create(
            workflow,
            callback=callback,
            workflow_run_id=workflow_run_id,
            checkpointer=checkpointer,
            event_sink=event_sink,
            workflow_version_id=workflow_version_id,
            execution_path=execution_path,
            runtime_context=None,
            parallel=build_parallel_runtime_region(workflow),
            subworkflows={},
            max_handoffs=max_handoffs,
            max_state_bytes=max_state_bytes,
            agent_callbacks=agent_callbacks,
            execution_budget=execution_budget,
        )

    async def acreate(
        self,
        workflow: ValidatedWorkflowSpec,
        *,
        callback: RuntimeCallbackHandler | None = None,
        workflow_run_id: str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        event_sink: Callable[[str, ValidatedWorkflowNode, dict], Awaitable[None]] | None = None,
        workflow_version_id: str | None = None,
        max_subworkflow_depth: int = 8,
        max_handoffs: int = 20,
        max_state_bytes: int = 5_000_000,
        interrupt_after: tuple[str, ...] = (),
        agent_callbacks: Sequence[BaseCallbackHandler] = (),
        execution_budget: ExecutionBudget | None = None,
    ) -> WorkflowGraph:
        """Resolve immutable child versions and compile them as nested LangGraph graphs."""
        if not isinstance(workflow, ValidatedWorkflowSpec):
            raise TypeError("WorkflowGraphFactory requires a ValidatedWorkflowSpec.")
        version_stack = (workflow_version_id,) if workflow_version_id is not None else ()
        return await self._acreate(
            workflow,
            callback=callback,
            workflow_run_id=workflow_run_id,
            checkpointer=checkpointer,
            event_sink=event_sink,
            workflow_version_id=workflow_version_id,
            execution_path="root",
            depth=0,
            max_depth=max_subworkflow_depth,
            version_stack=version_stack,
            workflow_stack=(str(workflow.id),),
            interrupt_after=interrupt_after,
            runtime_context=None,
            max_handoffs=max_handoffs,
            max_state_bytes=max_state_bytes,
            agent_callbacks=agent_callbacks,
            execution_budget=execution_budget,
        )

    async def _acreate(
        self,
        workflow: ValidatedWorkflowSpec,
        *,
        callback: RuntimeCallbackHandler | None,
        workflow_run_id: str | None,
        checkpointer: BaseCheckpointSaver | None,
        event_sink: Callable[[str, ValidatedWorkflowNode, dict], Awaitable[None]] | None,
        workflow_version_id: str | None,
        execution_path: str,
        depth: int,
        max_depth: int,
        version_stack: tuple[str, ...],
        workflow_stack: tuple[str, ...],
        interrupt_after: tuple[str, ...],
        runtime_context: dict | None,
        max_handoffs: int,
        max_state_bytes: int,
        agent_callbacks: Sequence[BaseCallbackHandler],
        execution_budget: ExecutionBudget | None,
    ) -> WorkflowGraph:
        """Compile one workflow and its immutable dependency tree recursively."""
        subworkflows: dict[str, WorkflowGraph] = {}
        parallel = build_parallel_runtime_region(workflow)
        for node in workflow.nodes:
            if not isinstance(node.config, SubworkflowNodeConfig):
                continue
            child = await self._resolve_child(workflow, node)
            child_version_id = str(child.id)
            child_workflow_id = str(child.workflow_id)
            if child_version_id in version_stack or child_workflow_id in workflow_stack:
                raise_subworkflow_error(
                    "workflow.execution.subworkflow_recursion",
                    f"Subworkflow node '{node.id}' creates a recursive dependency.",
                    workflow,
                    node,
                )
            if depth + 1 > max_depth:
                raise_subworkflow_error(
                    "workflow.execution.subworkflow_depth",
                    f"Subworkflow node '{node.id}' exceeds the maximum depth of {max_depth}.",
                    workflow,
                    node,
                )
            if self.validator is None:
                raise_subworkflow_error(
                    "workflow.execution.subworkflow_validator_unavailable",
                    "Subworkflow validation is not configured for this runtime.",
                    workflow,
                    node,
                )
            if self.capabilities is not None:
                self.capabilities.verify_contracts(child.capability_contracts)
            child_workflow = self.validator.validate(child.spec)
            try:
                validate_subworkflow_mappings(node.config, child_workflow)
            except ValueError as exc:
                raise_subworkflow_error(
                    "workflow.execution.subworkflow_mapping_invalid",
                    f"Subworkflow node '{node.id}' has invalid mappings: {exc}",
                    workflow,
                    node,
                    exc,
                )
            child_context = dict(runtime_context or {})
            branch = parallel.branch_for_node(node.id) if parallel is not None else None
            if branch is not None:
                child_context["branch_id"] = branch.id
            child_graph = await self._acreate(
                child_workflow,
                callback=callback,
                workflow_run_id=workflow_run_id,
                checkpointer=None,
                event_sink=event_sink,
                workflow_version_id=child_version_id,
                execution_path=f"{execution_path}/{node.id}",
                depth=depth + 1,
                max_depth=max_depth,
                version_stack=(*version_stack, child_version_id),
                workflow_stack=(*workflow_stack, child_workflow_id),
                interrupt_after=tuple(
                    path.removeprefix(f"{node.id}/")
                    for path in interrupt_after
                    if path.startswith(f"{node.id}/")
                ),
                runtime_context=child_context,
                max_handoffs=max_handoffs,
                max_state_bytes=max_state_bytes,
                agent_callbacks=agent_callbacks,
                execution_budget=execution_budget,
            )
            subworkflows[node.id] = child_graph

        return self._create(
            workflow,
            callback=callback,
            workflow_run_id=workflow_run_id,
            checkpointer=checkpointer,
            event_sink=event_sink,
            workflow_version_id=workflow_version_id,
            execution_path=execution_path,
            runtime_context=runtime_context,
            parallel=parallel,
            subworkflows=subworkflows,
            max_handoffs=max_handoffs,
            max_state_bytes=max_state_bytes,
            agent_callbacks=agent_callbacks,
            execution_budget=execution_budget,
            compile_interrupt_after=tuple(path for path in interrupt_after if "/" not in path),
        )

    def _create(
        self,
        workflow: ValidatedWorkflowSpec,
        *,
        callback: RuntimeCallbackHandler | None,
        workflow_run_id: str | None,
        checkpointer: BaseCheckpointSaver | None,
        event_sink: Callable[[str, ValidatedWorkflowNode, dict], Awaitable[None]] | None,
        workflow_version_id: str | None,
        execution_path: str,
        runtime_context: dict | None,
        parallel: ParallelRuntimeRegion | None,
        subworkflows: Mapping[str, WorkflowGraph],
        max_handoffs: int,
        max_state_bytes: int,
        agent_callbacks: Sequence[BaseCallbackHandler],
        execution_budget: ExecutionBudget | None,
        compile_interrupt_after: tuple[str, ...] = (),
    ) -> WorkflowGraph:
        """Build one graph from validated nodes and already-compiled child graphs."""
        if not 1 <= max_handoffs <= 100:
            raise ValueError("max_handoffs must be between 1 and 100")

        runner = WorkflowNodeRunner(
            workflow,
            agent_runner=self.agent_runner,
            agent_versions=self.agent_versions,
            capabilities=self.capabilities,
            callback=callback,
            workflow_run_id=workflow_run_id,
            event_sink=event_sink,
            workflow_version_id=workflow_version_id,
            execution_path=execution_path,
            runtime_context=runtime_context,
            capability_authorizer=self.capability_authorizer,
            approval_grants=(self.approval_grants if execution_path == "root" else None),
            max_state_bytes=max_state_bytes,
            agent_callbacks=agent_callbacks,
            execution_budget=execution_budget,
        )
        outgoing = _outgoing_edges(workflow)
        nodes_by_id = {node.id: node for node in workflow.nodes}
        graph_node_ids = {node.id: graph_node_id(node.id) for node in workflow.nodes}
        supervisor_nodes = {
            node.id: node
            for node in workflow.nodes
            if isinstance(node.config, SupervisorNodeConfig)
        }
        delegated_targets: dict[str, tuple[ValidatedWorkflowNode, SupervisorTargetConfig]] = {
            target_id: (supervisor, target_config)
            for supervisor in supervisor_nodes.values()
            for target_id, target_config in supervisor.config.allowed_targets.items()
            if isinstance(supervisor.config, SupervisorNodeConfig)
        }
        branch_by_node = (
            {node_id: branch for branch in parallel.branches for node_id in branch.node_ids}
            if parallel is not None
            else {}
        )
        builder = StateGraph(GraphState)

        for node in workflow.nodes:
            gid = graph_node_ids[node.id]
            edges = outgoing[node.id]
            branch = branch_by_node.get(node.id)
            if isinstance(node.config, SupervisorNodeConfig):
                finish_target = outgoing[node.id][0].target
                builder.add_node(
                    gid,
                    supervisor_action(
                        runner,
                        node,
                        graph_node_ids,
                        nodes_by_id,
                        finish_target,
                        max_handoffs,
                    ),
                    destinations=tuple(
                        graph_node_ids[target]
                        for target in (*node.config.allowed_targets, finish_target)
                    ),
                )
            elif isinstance(node.config, HumanApprovalNodeConfig):
                builder.add_node(gid, human_approval_action(runner, node))
            elif node.type == NodeType.CONNECTOR and branch is None:
                builder.add_node(gid, connector_action(runner, node, edges))
            elif node.id in delegated_targets:
                supervisor, target_config = delegated_targets[node.id]
                builder.add_node(
                    gid,
                    delegated_agent_action(
                        runner,
                        node,
                        supervisor,
                        target_config,
                        graph_node_ids[supervisor.id],
                    ),
                    destinations=(graph_node_ids[supervisor.id],),
                )
            elif parallel is not None and node.id == parallel.join_node_id:
                builder.add_node(gid, parallel_join_action(runner, node, edges, parallel))
            elif isinstance(node.config, SubworkflowNodeConfig):
                builder.add_node(
                    gid,
                    subworkflow_adapter(
                        workflow,
                        node,
                        subworkflows[node.id],
                        runner,
                        branch=branch,
                    ),
                )
            elif branch is not None:
                builder.add_node(gid, parallel_node_action(runner, node, edges, branch))
            else:
                builder.add_node(gid, node_action(runner, node, edges))

        completion_ids: dict[str, str] = {}
        if parallel is not None:
            for index, branch in enumerate(parallel.branches):
                completion_id = f"parallel_complete__{index}"
                completion_ids[branch.id] = completion_id
                builder.add_node(completion_id, parallel_branch_completed)

        for node in workflow.nodes:
            gid = graph_node_ids[node.id]
            edges = outgoing[node.id]
            branch = branch_by_node.get(node.id)
            if isinstance(node.config, SupervisorNodeConfig) or node.id in delegated_targets:
                continue
            if node.type == NodeType.CONDITION:
                targets = {
                    edge.target: (
                        completion_ids[branch.id]
                        if branch is not None
                        and parallel is not None
                        and edge.target == parallel.join_node_id
                        else graph_node_ids[edge.target]
                    )
                    for edge in edges
                }
                selector = (
                    parallel_selected_target(branch.id) if branch is not None else selected_target
                )
                builder.add_conditional_edges(gid, selector, targets)
            elif node.type == NodeType.OUTPUT:
                builder.add_edge(gid, END)
            elif parallel is not None and node.id == parallel.split_node_id:
                for edge in edges:
                    builder.add_edge(gid, graph_node_ids[edge.target])
            elif branch is not None and parallel is not None:
                target = edges[0].target
                builder.add_edge(
                    gid,
                    completion_ids[branch.id]
                    if target == parallel.join_node_id
                    else graph_node_ids[target],
                )
            else:
                builder.add_edge(gid, graph_node_ids[edges[0].target])

        if parallel is not None:
            builder.add_edge(
                [completion_ids[branch.id] for branch in parallel.branches],
                graph_node_ids[parallel.join_node_id],
            )

        builder.add_edge(START, graph_node_ids[workflow.entrypoint])
        return WorkflowGraph(
            workflow,
            builder.compile(
                checkpointer=checkpointer,
                interrupt_after=[graph_node_id(node_id) for node_id in compile_interrupt_after],
            ),
            runner,
            checkpointer is not None,
        )

    async def _resolve_child(
        self,
        workflow: ValidatedWorkflowSpec,
        node: ValidatedWorkflowNode,
    ) -> WorkflowVersionSnapshot:
        """Resolve one exact child version through the injected runtime boundary."""
        if self.workflow_versions is None:
            raise WorkflowExecutionError(
                WorkflowExecutionIssue(
                    code="workflow.execution.subworkflow_resolver_unavailable",
                    message="Subworkflow version resolution is not configured for this runtime.",
                    workflow_id=workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
            )
        config = node.config
        if not isinstance(config, SubworkflowNodeConfig):
            raise TypeError(f"Node '{node.id}' has an inconsistent subworkflow configuration.")
        child = await self.workflow_versions.resolve(config.workflow_version_id)
        if child is None:
            raise WorkflowExecutionError(
                WorkflowExecutionIssue(
                    code="workflow.execution.subworkflow_version_not_found",
                    message=f"Workflow version '{config.workflow_version_id}' was not found.",
                    workflow_id=workflow.id,
                    node_id=node.id,
                    node_type=node.type,
                )
            )
        return child


def _outgoing_edges(workflow: ValidatedWorkflowSpec) -> dict[str, list[WorkflowEdge]]:
    """Group validated edges in their declared order for graph construction."""
    outgoing: dict[str, list[WorkflowEdge]] = defaultdict(list)
    for edge in workflow.edges:
        outgoing[edge.source].append(edge)
    return outgoing
