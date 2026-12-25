"""Domain-independent instance-scoped tool registry and DAG executor."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .adapter import ToolSpec


class ValidationError(ValueError):
    """Raised on invalid DAG topology, references, or tool arguments."""


class AuthorizationError(PermissionError):
    """Raised when a caller lacks permission for a requested tool or tenant."""


class UnsupportedError(NotImplementedError):
    """Raised when a request cannot be satisfied by registered capabilities."""


@dataclass(frozen=True)
class DAGTask:
    id: int
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    dependencies: tuple[int, ...] = ()


@dataclass(frozen=True)
class ExecutionResult:
    outputs: dict[int, Any]
    order: tuple[int, ...]


class ToolRegistry:
    """Instance-scoped (non-global) registry built per DomainAdapter."""

    def __init__(self, tools: tuple[ToolSpec, ...] = ()):
        self._tools: dict[str, ToolSpec] = {}
        for spec in tools:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValidationError(f"duplicate tool registration: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        if name not in self._tools:
            raise UnsupportedError(f"unregistered tool: {name}")
        return self._tools[name]

    def names(self) -> frozenset[str]:
        return frozenset(self._tools)

    def invoke(self, name: str, raw_args: dict[str, Any], session: Any, permissions: frozenset[str]):
        spec = self.get(name)
        if spec.permission not in permissions:
            raise AuthorizationError(f"missing permission '{spec.permission}' for tool '{name}'")
        validated = spec.input_model.model_validate(raw_args)
        return spec.handler(session, validated)


def _toposort(tasks: tuple[DAGTask, ...]) -> tuple[DAGTask, ...]:
    by_id: dict[int, DAGTask] = {}
    for t in tasks:
        if t.id in by_id:
            raise ValidationError(f"duplicate task id: {t.id}")
        by_id[t.id] = t
    indeg: dict[int, int] = {t.id: 0 for t in tasks}
    adj: dict[int, list[int]] = {t.id: [] for t in tasks}
    for t in tasks:
        for dep in t.dependencies:
            if dep not in by_id:
                raise ValidationError(f"task {t.id} references unknown dependency {dep}")
            indeg[t.id] += 1
            adj[dep].append(t.id)
    queue = deque(tid for tid, d in indeg.items() if d == 0)
    ordered: list[DAGTask] = []
    while queue:
        tid = queue.popleft()
        ordered.append(by_id[tid])
        for nxt in adj[tid]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if len(ordered) != len(tasks):
        raise ValidationError("cycle detected in task DAG")
    return tuple(ordered)


def _resolve_refs(value: Any, outputs: dict[int, Any]) -> Any:
    """Resolve typed scalar references of the form ``{"$ref": "task_id.field"}``."""
    if isinstance(value, dict) and set(value.keys()) == {"$ref"}:
        ref = value["$ref"]
        if not isinstance(ref, str) or "." not in ref:
            raise ValidationError(f"invalid reference: {ref}")
        tid_s, key = ref.split(".", 1)
        tid = int(tid_s)
        if tid not in outputs:
            raise ValidationError(f"reference to unavailable task {tid}")
        parent = outputs[tid]
        if isinstance(parent, dict) and key in parent:
            return parent[key]
        if hasattr(parent, key):
            return getattr(parent, key)
        raise ValidationError(f"reference field '{key}' missing on task {tid}")
    if isinstance(value, dict):
        return {k: _resolve_refs(v, outputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_refs(v, outputs) for v in value]
    return value


def execute_dag(
    tasks: tuple[DAGTask, ...],
    registry: ToolRegistry,
    session: Any,
    *,
    permissions: frozenset[str] = frozenset({"read"}),
) -> ExecutionResult:
    """Validate topology, resolve typed references, and execute tasks in order."""
    ordered = _toposort(tasks)
    outputs: dict[int, Any] = {}
    for task in ordered:
        resolved_args = _resolve_refs(task.arguments, outputs)
        outputs[task.id] = registry.invoke(task.tool, resolved_args, session, permissions)
    return ExecutionResult(outputs=outputs, order=tuple(t.id for t in ordered))
