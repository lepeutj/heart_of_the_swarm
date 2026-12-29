from typing import Annotated, Any, TypedDict

from heart_of_the_swarm.workflows.state import WorkflowState


class ParallelBranchFrame(TypedDict, total=False):
    data: WorkflowState
    executed_nodes: tuple[str, ...]
    selected_target: str


def merge_parallel_branch_frames(
    current: dict[str, ParallelBranchFrame],
    update: dict[str, ParallelBranchFrame],
) -> dict[str, ParallelBranchFrame]:
    """Combine isolated branch frames by stable branch ID."""
    return {**current, **update}


class ExecutionFrame(TypedDict):
    data: WorkflowState
    executed_nodes: tuple[str, ...]
    loop_iterations: dict[str, int]


class GraphState(TypedDict, total=False):
    data: WorkflowState
    executed_nodes: tuple[str, ...]
    selected_target: str
    output: Any
    loop_iterations: dict[str, int]
    parent_frames: tuple[ExecutionFrame, ...]
    handoff_index: int
    handoff_task: str | None
    active_supervisor: str | None
    active_target: str | None
    parallel_branches: Annotated[
        dict[str, ParallelBranchFrame],
        merge_parallel_branch_frames,
    ]


class ParallelBranchOutput(TypedDict):
    parallel_branches: Annotated[
        dict[str, ParallelBranchFrame],
        merge_parallel_branch_frames,
    ]
