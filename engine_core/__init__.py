"""Domain-independent agentic execution core.

Zero imports from any domain package (e.g. ``industrial.*`` or ``reference_domains.*``).
"""

from .adapter import (
    AuthorizationPolicy,
    DomainAdapter,
    EntitySpec,
    FieldSpec,
    LifecyclePolicy,
    RelationshipSpec,
    ResponseMeta,
    ToolSpec,
)
from .relational import (
    RelationalQuery,
    RelFieldRef,
    RelHaving,
    RelJoin,
    RelMetric,
    RelNotExists,
    RelOrderBy,
    RelPredicate,
    RelPredicateGroup,
    compile_relational_query,
    execute_relational_query,
    shortest_join_path,
)
from .runtime import (
    AuthorizationError,
    DAGTask,
    ExecutionResult,
    ToolRegistry,
    UnsupportedError,
    ValidationError,
    execute_dag,
)
from .semantics import (
    AggregationReq,
    ExclusionReq,
    SemanticContract,
    SourceSpan,
    validate_relational_semantics,
)

__all__ = [
    "AggregationReq",
    "AuthorizationError",
    "AuthorizationPolicy",
    "DAGTask",
    "DomainAdapter",
    "EntitySpec",
    "ExclusionReq",
    "ExecutionResult",
    "FieldSpec",
    "LifecyclePolicy",
    "RelFieldRef",
    "RelHaving",
    "RelJoin",
    "RelMetric",
    "RelNotExists",
    "RelOrderBy",
    "RelPredicate",
    "RelPredicateGroup",
    "RelationalQuery",
    "RelationshipSpec",
    "ResponseMeta",
    "SemanticContract",
    "SourceSpan",
    "ToolRegistry",
    "ToolSpec",
    "UnsupportedError",
    "ValidationError",
    "compile_relational_query",
    "execute_dag",
    "execute_relational_query",
    "shortest_join_path",
    "validate_relational_semantics",
]
