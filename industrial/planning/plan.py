"""Only a fully checked, request-bound plan can reach the task fetcher."""

import json
import re
from datetime import date
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, get_args, get_origin

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from industrial.business_terms import interpret
from industrial.registry import TOOLS
from industrial.routing import (
    MAX_READ_TASKS,
    _entity_in,
    analytical_route,
    business_route,
    classify,
    deterministic_intents,
    explicit_transaction_request,
    numeric_conditions,
    recognized_intents,
    status_expectations,
)
from industrial.schemas import Contract

READ = frozenset(
    [
        "resolve_master_name", "resolve_po_party", "order_portfolio",
        "get_customer",
        "search_customers",
        "get_part",
        "search_parts",
        "check_inventory",
        "get_order_status",
        "get_customer_orders",
        "get_order_lines",
        "get_delivery_date",
        "get_shipment_status",
        "get_supplier_details",
        "check_pending_purchase_orders",
        "check_part_availability",
        "check_order_fulfilment",
        "check_order_inventory_sufficiency",
        "list_business_records",
        "aggregate_business_records",
        "query_relational",
        "get_customer_order_fulfilment",
        "list_production_orders",
        "filter_production_orders",
        "count_production_orders",
        "search_production_orders",
    ]
)
MAX_TASKS, MAX_DEPTH = MAX_READ_TASKS, 4
MAX_FANOUT = 32
MAX_TOTAL_FANOUT = 64
ID = Annotated[int, Field(strict=True, ge=1, le=999)]
UNAUTHORIZED_EXECUTION = re.compile(
    r"\b(?:delete|insert|drop|execute|run sql|run python|remove|transfer|adjust|book|edit|set)\b"
    r"|(?<!ready to )(?<!available to )(?<!free to )(?<!usable to )(?<!left to )\ballocate\b",
    re.IGNORECASE,
)
TOKEN = re.compile(r"(?<![\w./+-])[\w][\w./+-]*")
KNOWN = {
    "customer_code": r"(?:C\d{3}|CUST-[A-Za-z0-9-]+)",
    "supplier_code": r"S\d{3}",
    "order_id": r"SO-\d+",
    "shipment_id": r"SHIP-\d+",
    "purchase_order_id": r"PO-(?:[A-Za-z0-9]+-)*\d{3,8}",
}
UNSAFE = re.compile(
    r"\b(password|api[_ -]?key|secret|credential|token)\b|\b(select|insert|update|delete|drop|alter|create)\s+.*\b(from|into|table|database)\b|\b(python|bash|shell|javascript)\s+(code|script|exec|print|import)\b",
    re.IGNORECASE,
)
AMBIGUOUS_PART = re.compile(
    r"\b(bearing|pump|seal|motor|valve|sensor)\s+(\d{3,8})\b", re.IGNORECASE
)
MUTATION = {
    "amend_order",
    "create_order",
    "cancel_order",
    "reserve_inventory",
    "release_inventory",
}


class Invalid(ValueError):
    """Stable codes only. No potentially sensitive model text in errors."""

    def __init__(self, code, details=None):
        self.code = code
        self.details = details
        super().__init__(code)


class Reference(Contract):
    path: str = Field(alias="$ref", pattern=r"^[1-9][0-9]{0,2}\.data\.[a-z_]{1,48}$")

    def parts(self):
        task, _, field = self.path.split(".")
        return int(task), field


class CollectionReference(Contract):
    path: str = Field(alias="$ref", pattern=r"^[1-9][0-9]{0,2}\.data$")

    def task_id(self):
        return int(self.path.split(".", 1)[0])


class ItemReference(Contract):
    field: str = Field(alias="$item", pattern=r"^[a-z_]{1,48}$")


class Foreach(Contract):
    collection: CollectionReference
    max_items: int = Field(ge=1, le=MAX_FANOUT, strict=True)


class Task(Contract):
    id: ID
    tool: str
    arguments: dict[str, str | int | bool | Reference | ItemReference | dict | list]
    dependencies: list[ID] = Field(max_length=MAX_TASKS)
    foreach: Foreach | None = None

    @field_validator("arguments", mode="before")
    @classmethod
    def encode_typed_filters(cls, args):
        # The deterministic router works in Decimal/date. Plans use lossless
        # JSON literals and validate the original quantities and dates again.
        if not isinstance(args, dict):
            return args
        return {
            key: format(value, "f")
            if key == "quantity_value" and isinstance(value, Decimal)
            else value.isoformat()
            if key in {"date_from", "date_to"} and isinstance(value, date)
            else value
            for key, value in args.items()
        }

    def model_post_init(self, context, /):
        if self.tool != "query_relational" and any(
            isinstance(v, (dict, list)) for v in self.arguments.values()
        ):
            raise ValueError("nested structured arguments are permitted only for query_relational")


class Plan(Contract):
    decision: Literal["execute", "clarify", "unsupported", "forbidden"]
    tasks: list[Task] = Field(max_length=MAX_TASKS)


def read_tool(name):
    tool = TOOLS.get(name)
    if not tool:
        raise Invalid("unknown_tool")
    if name not in READ or tool.write or tool.name != name:
        raise Invalid("forbidden_tool")
    return tool


def policy(question):
    if (
        UNSAFE.search(question)
        or UNAUTHORIZED_EXECUTION.search(question.replace("_", " "))
        or explicit_transaction_request(question)
        or any(n in question.lower() for n in MUTATION)
    ):
        return "forbidden"
    if (
        AMBIGUOUS_PART.search(question)
        or "<|" in question
        or "|>" in question
        or not question.strip()
    ):
        return "clarify"
    return None


def exports(tool):
    """Only typed, scalar, semantically equivalent master keys may cross tasks."""
    output = tool.output
    if get_origin(output) is list:
        return {}
    return {
        name: name
        for name, field in output.model_fields.items()
        if name in {*KNOWN, "part_code"} and field.annotation is str
    }


def collection_item_model(tool, *, mapped=False):
    """Return the registered Pydantic item model of a list-producing task."""
    output = tool.output
    if not mapped and get_origin(output) is list:
        output = get_args(output)[0]
    elif not mapped:
        return None
    return output if hasattr(output, "model_fields") else None


def collection_item_exports(tool, *, mapped=False):
    model = collection_item_model(tool, mapped=mapped)
    if model is None:
        return {}
    return {name: field.annotation for name, field in model.model_fields.items()}


def item_type_ok(source, target):
    """Compare item and tool argument types, including annotated aliases."""
    def members(annotation):
        origin = get_origin(annotation)
        if origin is Annotated:
            return members(get_args(annotation)[0])
        if origin is not None:
            return set().union(*(members(arg) for arg in get_args(annotation)))
        return {annotation}

    return bool(members(source) & members(target))


def identifiers(question):
    found = {}
    for match in TOKEN.finditer(question):
        value = match.group().removesuffix(".")
        kind = next(
            (k for k, p in KNOWN.items() if re.fullmatch(p, value, re.IGNORECASE)), None
        )
        if not kind and re.fullmatch(r"(?=.*\d)[A-Za-z][A-Za-z0-9._/+-]*", value):
            kind = "part_code"
        if kind:
            found.setdefault(kind, set()).add(value)
    return found


def literal(key, value, question, ids):
    if key in {*KNOWN, "part_code"}:
        if value not in ids.get(key, ()):
            raise Invalid("identifier_mismatch")
    elif key == "exclude_order_id":
        if value not in ids.get("order_id", ()):
            raise Invalid("identifier_mismatch")
    elif key == "query":
        if not isinstance(value, str) or not re.search(
            r"(?<![\w./+-])" + re.escape(value) + r"(?![\w/+-]|\.\w)",
            question,
            re.IGNORECASE,
        ):
            raise Invalid("search_mismatch")
    elif key in ("quantity", "quantity_value"):
        numbers = {
            Decimal(n)
            for n in re.findall(r"(?<![\w./+,-])\d+(?:\.\d+)?(?![\w/+%-]|\.\d|,\d)", question)
        }
        if Decimal(value) not in numbers:
            raise Invalid("number_mismatch")
    elif key in {"quantity_field", "quantity_operator"}:
        # Checked as a complete tuple against the source request below.
        return
    elif key in {"date_from", "date_to", "date_field", "sort_by", "sort_quantity_field", "descending"}:
        # These are checked against the request's complete semantic filters below.
        return
    elif key in {
        "entity",
        "status",
        "category",
        "active",
        "out_of_stock",
        "delayed_only",
        "limit",
        "offset",
    }:
        if key == "status":
            if not isinstance(value, str):
                raise Invalid("invalid_filter")
        elif key == "category" and value.lower() not in question.lower():
            raise Invalid("filter_mismatch")
        if (
            key in {"active", "out_of_stock", "delayed_only"}
            and type(value) is not bool
        ):
            raise Invalid("invalid_filter")
    else:
        raise Invalid("unreviewed_field")


def output_type_ok(field, target):
    source = {
        "customer_code": str,
        "supplier_code": str,
        "order_id": str,
        "shipment_id": str,
        "part_code": str,
    }.get(field)
    if source is None:
        return False
    annotation = target.annotation
    return (
        source in get_args(annotation)
        if get_origin(annotation) is not None
        else annotation is source
    )


def validate(plan, question, *, allow_read_only_transaction_compound=False):
    from industrial.named_reads import named_scope

    scoped = named_scope(question,proposed=plan)
    guard = policy(question)
    # A physical part name can contain a model number. Permit only the
    # exact-master lookup plan below, never a guessed SKU.
    if (guard == "clarify" and scoped and scoped[1] and scoped[0].entity in {"inventory","production_orders"}
            and "<|" not in question and "|>" not in question and AMBIGUOUS_PART.search(question)):
        guard = None
    if guard and plan.decision != guard:
        approved_read_compound = (
            allow_read_only_transaction_compound
            and guard == "forbidden"
            and explicit_transaction_request(question)
            and not UNSAFE.search(question)
            and all(task.tool in READ for task in plan.tasks)
        )
        if not approved_read_compound:
            raise Invalid("policy")
    if plan.decision == "forbidden" and not guard:
        raise Invalid("policy")
    if bool(plan.tasks) != (plan.decision == "execute"):
        raise Invalid("empty_or_unexpected_tasks")
    if scoped and plan.tasks:
        if sum(t.foreach.max_items for t in plan.tasks if t.foreach) > MAX_TOTAL_FANOUT:
            raise Invalid("excessive_fanout")
        selected, base = scoped
        if not base or len(plan.tasks) != len(selected.intents):
            raise Invalid("missing_name_constraint")
        for i,(task,intent) in enumerate(zip(plan.tasks,selected.intents,strict=True),1):
            expected = Task(id=i,tool=intent.tool,arguments=intent.arguments,dependencies=list(intent.dependencies),foreach=intent.foreach)
            if task != expected:
                raise Invalid("missing_name_constraint")
            tool = read_tool(task.tool)
            if task.foreach:
                source = task.foreach.collection.task_id()
                if not 0 < source < i or task.dependencies != [source]:
                    raise Invalid("invalid_dependency")
                parent = read_tool(plan.tasks[source-1].tool)
                fields = collection_item_exports(parent)
                if (parent.name != "get_customer_orders" or task.arguments != {"order_id":ItemReference.model_validate({"$item":"id"})}
                    or "id" not in fields or not item_type_ok(fields["id"],tool.input.model_fields["order_id"].rebuild_annotation())):
                    raise Invalid("invalid_collection_reference")
            elif task.tool == "resolve_master_name":
                tool.input.model_validate(task.arguments)
            else:
                literal_args = {k:v for k,v in task.arguments.items() if not isinstance(v,Reference)}
                target, = [k for k,v in task.arguments.items() if isinstance(v,Reference)]
                source, field = task.arguments[target].parts()
                if not 0<source<i or task.dependencies!=[source] or field!="key" or plan.tasks[source-1].tool!="resolve_master_name":
                    raise Invalid("invalid_reference")
                domain=plan.tasks[source-1].arguments["domain"]
                if target != {"customers":"customer_code","suppliers":"supplier_code","parts":"part_code","production_orders":"product"}[domain] or target not in tool.input.model_fields:
                    raise Invalid("invalid_reference")
                if task.tool=="get_customer_orders":
                    if set(literal_args)-{"status"}:
                        raise Invalid("invalid_arguments")
                elif base=="lookup" or task.tool=="get_customer":
                    if literal_args or target not in tool.input.model_fields:
                        raise Invalid("invalid_arguments")
                elif domain=="production_orders":
                    # Production has its own date and quantity vocabulary. The
                    # exact task comparison above binds every classified field.
                    tool.input.model_validate(literal_args)
                else:
                    validate(Plan(decision="execute",tasks=[Task(id=1,tool=task.tool,arguments=literal_args,dependencies=[])]),base)
        return plan
    if any(t.tool=="resolve_master_name" for t in plan.tasks):
        raise Invalid("unrequested_name")
    analysis = analytical_route(question)
    special = {"resolve_po_party", "order_portfolio"}
    if any(t.tool in special for t in plan.tasks) or (analysis and not analysis.intents and plan.tasks):
        if not analysis or analysis.path != "direct" or len(plan.tasks)!=1:
            raise Invalid("unsupported_scope")
        only = plan.tasks[0]
        if only.tool != analysis.tool or only.arguments != analysis.arguments or only.dependencies or only.foreach:
            raise Invalid("filter_mismatch")
        read_tool(only.tool).input.model_validate(only.arguments)
        return plan
    detected_intents = analysis.intents if analysis else recognized_intents(question)
    expected_intents = deterministic_intents(question)
    if plan.decision != "execute" and expected_intents:
        raise Invalid("missing_intent_coverage")
    if not plan.tasks:
        return plan
    mapped = business_route(question)
    if mapped and mapped.path in {"clarify","unsupported"}:
        raise Invalid("unresolved_business_condition")
    by_id = {t.id: t for t in plan.tasks}
    if len(by_id) != len(plan.tasks):
        raise Invalid("duplicate_id")
    if sum(t.foreach.max_items for t in plan.tasks if t.foreach) > MAX_TOTAL_FANOUT:
        raise Invalid("excessive_fanout")
    ids = identifiers(question)
    used = set()
    observed_numeric = []
    for t in plan.tasks:
        tool = read_tool(t.tool)
        if (
            len(set(t.dependencies)) != len(t.dependencies)
            or not set(t.dependencies) <= by_id.keys()
        ):
            raise Invalid("invalid_dependency")
        if t.tool == "query_relational":
            try:
                rel_q = tool.input.model_validate(t.arguments)
            except ValidationError as exc:
                raise Invalid("invalid_arguments", {
                    "tool": t.tool,
                    "invalid_fields": [str(e["loc"]) for e in exc.errors(include_input=False)],
                }) from None
            from industrial.relational_query import _iter_rel_predicates

            for pred in _iter_rel_predicates(rel_q.where):
                if pred.value is not None:
                    if isinstance(pred.value, (tuple, list)):
                        used.update(str(v) for v in pred.value)
                    else:
                        used.add(str(pred.value))
            continue
        if t.tool == "aggregate_business_records":
            requested = classify(question)
            if (requested.path != "direct" or requested.tool != t.tool
                    or requested.arguments != t.arguments):
                raise Invalid("filter_mismatch")
        fields = tool.input.model_fields
        extra_fields = sorted(t.arguments.keys() - fields.keys())
        missing_fields = sorted(
            k for k, field in fields.items()
            if field.is_required() and k not in t.arguments
        )
        if extra_fields or missing_fields:
            raise Invalid("invalid_arguments", {
                "tool": t.tool,
                "invalid_fields": extra_fields,
                "missing_fields": missing_fields,
                "allowed_fields": sorted(fields),
            })
        for k, v in t.arguments.items():
            if t.tool == "query_relational":
                continue
            if isinstance(v, Reference):
                source, field = v.parts()
                if (
                    source not in t.dependencies
                    or by_id[source].foreach is not None
                    or exports(read_tool(by_id[source].tool)).get(field) != k
                    or not output_type_ok(field, fields[k])
                ):
                    raise Invalid("invalid_reference")
                if k in ids or (k == "part_code" and ids.get("part_code")):
                    raise Invalid("explicit_identifier_required")
            elif isinstance(v, ItemReference):
                if t.foreach is None:
                    raise Invalid("invalid_reference")
                source = t.foreach.collection.task_id()
                source_task = by_id.get(source)
                item_fields = (
                    collection_item_exports(
                        read_tool(source_task.tool),
                        mapped=source_task.foreach is not None,
                    )
                    if source_task is not None
                    else {}
                )
                if (
                    source not in t.dependencies
                    or v.field not in item_fields
                    # Identical primitive types do not make different keys interchangeable.
                    or (v.field != k and (source_task.tool, v.field, k) not in {
                        ("get_customer_orders", "id", "order_id"),
                        ("search_parts", "code", "part_code"),
                        ("search_customers", "code", "customer_code"),
                    })
                    or not item_type_ok(item_fields[v.field], fields[k].rebuild_annotation())
                ):
                    raise Invalid("invalid_collection_reference")
            else:
                try:
                    TypeAdapter(fields[k].rebuild_annotation()).validate_python(v)
                    if k == "limit" and type(v) is not int:
                        raise Invalid("invalid_limit")
                except ValidationError:
                    raise Invalid("invalid_arguments", {
                        "tool": t.tool,
                        "invalid_fields": [k],
                        "expected": TypeAdapter(fields[k].rebuild_annotation()).json_schema(),
                    }) from None
                # Group and metric must already match the complete classified aggregate.
                if t.tool != "aggregate_business_records" or k not in {"group_by", "metric"}:
                    literal(k, v, question, ids)
                used.add(v)
                if k in {"quantity_field", "quantity_operator", "quantity_value"}:
                    observed_numeric.append(k)
        if t.foreach is not None:
            source = t.foreach.collection.task_id()
            source_task = by_id.get(source)
            item_fields = (
                collection_item_exports(
                    read_tool(source_task.tool),
                    mapped=source_task.foreach is not None,
                )
                if source_task is not None
                else {}
            )
            if (
                source_task is None
                or source not in t.dependencies
                or not item_fields
                or not any(isinstance(v, ItemReference) for v in t.arguments.values())
            ):
                raise Invalid("invalid_collection_reference")
    if any(
        i not in used
        and i
        not in {
            v
            for t in plan.tasks
            for v in t.arguments.values()
            if isinstance(v, Reference)
        }
        for values in ids.values()
        for i in values
    ):
        raise Invalid("omitted_identifier")
    identifier_tools = {
        "order_id": {"get_order_status", "get_order_lines", "get_delivery_date", "check_order_fulfilment", "check_order_inventory_sufficiency", "get_customer_order_fulfilment", "list_business_records"},
        "part_code": {"get_part", "search_parts", "check_inventory", "check_part_availability", "list_business_records"},
        "customer_code": {"get_customer", "search_customers", "get_customer_orders", "get_customer_order_fulfilment", "list_business_records"},
        "supplier_code": {"get_supplier_details", "check_pending_purchase_orders", "list_business_records"},
        "shipment_id": {"get_shipment_status", "list_business_records"},
        "purchase_order_id": {"list_business_records"},
    }
    list_entities = {
        "order_id": "orders",
        "part_code": "inventory",
        "customer_code": "customers",
        "supplier_code": "suppliers",
        "shipment_id": "shipments",
        "purchase_order_id": "purchase_orders",
    }

    def identifier_entity_matches(field, entity_name):
        expected = list_entities.get(field)
        return (
            entity_name == expected
            or (field == "customer_code" and entity_name in {"orders", "shipments"})
            or (field == "order_id" and entity_name == "shipments")
            or (field == "supplier_code" and entity_name == "purchase_orders")
        )

    for field, values in ids.items():
        allowed = identifier_tools.get(field)
        if allowed is None:
            continue
        for identifier in values:
            if not any(
                (
                    task.tool in allowed
                    and task.arguments.get(field) == identifier
                    and (
                        task.tool != "list_business_records"
                        or identifier_entity_matches(field, task.arguments.get("entity"))
                    )
                )
                or (task.tool == "query_relational" and identifier in used)
                for task in plan.tasks
            ):
                raise Invalid("identifier_task_mismatch")
    intent_tools = {
        "get_order_status": {"get_order_status", "check_order_fulfilment", "check_order_inventory_sufficiency", "get_customer_order_fulfilment", "list_business_records"},
        "check_order_inventory_sufficiency": {"check_order_inventory_sufficiency"},
        "get_delivery_date": {"get_delivery_date"},
        "check_inventory": {"check_inventory", "check_part_availability", "list_business_records"},
        "get_customer": {"get_customer", "search_customers", "list_business_records"},
        "get_shipment_status": {"get_shipment_status", "list_business_records"},
        "get_supplier_details": {"get_supplier_details", "list_business_records"},
    }
    for intent in detected_intents:
        compatible_tools = intent_tools.get(intent.tool, {intent.tool})
        covered = False
        for task in plan.tasks:
            if task.tool not in compatible_tools:
                continue
            if intent.arguments:
                def matches(actual, expected):
                    if isinstance(actual, ItemReference):
                        return expected == {"$item": actual.field}
                    if isinstance(actual, Reference):
                        return expected == {"$ref": actual.path}
                    return actual == expected

                covered = all(matches(task.arguments.get(key), value)
                              for key, value in intent.arguments.items())
                if intent.dependencies:
                    covered = covered and task.dependencies == list(intent.dependencies)
                if intent.foreach:
                    covered = covered and task.foreach is not None and (
                        task.foreach.model_dump(by_alias=True) == intent.foreach
                    )
                if task.tool == "list_business_records":
                    id_field = next(iter(intent.identifiers), None)
                    covered = covered and bool(id_field) and identifier_entity_matches(
                        id_field, task.arguments.get("entity")
                    )
            else:
                # A contextual lookup such as the customer for an order has no
                # identifier in the source request. It must use a typed key
                # reference from an upstream exact order lookup.
                covered = any(
                    isinstance(value, Reference)
                    and value.parts()[1] == "customer_code"
                    and value.parts()[0] in task.dependencies
                    and by_id[value.parts()[0]].tool == "get_order_status"
                    and by_id[value.parts()[0]].arguments.get("order_id")
                    in ids.get("order_id", set())
                    for value in task.arguments.values()
                )
            if covered:
                break
        if not covered:
            raise Invalid("missing_intent_coverage")
    expected_numeric = numeric_conditions(question)
    numeric_cues = re.findall(
        r"\b(?:at least|no less than|at or above|at most|no more than|at or below|"
        r"less than or equal to|greater than or equal to|below|under|fewer than|less than|"
        r"above|over|more than|greater than|exactly|equals?)\b|(?:>=|<=|(?<![A-Za-z])[<>](?![A-Za-z]))",
        question,
        re.IGNORECASE,
    )
    if (
        numeric_cues
        and not expected_numeric
        and not any(
            t.tool == "query_relational"
            and (t.arguments.get("where") is not None or bool(t.arguments.get("having")))
            for t in plan.tasks
        )
    ):
        raise Invalid("unrepresented_numeric_constraint")
    actual_numeric = []
    all_arguments = [task.arguments for task in plan.tasks]
    for task in plan.tasks:
        args = task.arguments
        keys = {"quantity_field", "quantity_operator", "quantity_value"}
        present = keys & args.keys()
        if present and present != keys:
            raise Invalid("incomplete_numeric_constraint")
        if present:
            actual_numeric.append(
                (args["quantity_field"], args["quantity_operator"], Decimal(args["quantity_value"]))
            )
    if sorted(actual_numeric) != sorted(expected_numeric):
        raise Invalid("omitted_or_added_numeric_constraint")
    from industrial.routing import _normalize_entity_typos

    entity = _entity_in(_normalize_entity_typos(question).casefold())
    expected_statuses = status_expectations(_normalize_entity_typos(question))
    if ids.get("order_id") and any(
        task.tool == "get_order_status" for task in plan.tasks
    ) and re.search(
        r"\b(?:whether|if|has|have|is|are|was|were)\b.{0,100}"
        r"\b(?:completed|complete|fulfilled|cancelled|canceled|open|pending|reserved|delayed|delivered)\b",
        question,
        re.IGNORECASE,
    ):
        # Here status words describe the requested record state; they are not
        # collection predicates that belong in tool arguments.
        expected_statuses = {}
    tool_entities = {
        "get_customer": "customers",
        "search_customers": "customers",
        "get_part": "inventory",
        "search_parts": "inventory",
        "check_inventory": "inventory",
        "check_part_availability": "inventory",
        "get_order_status": "orders",
        "get_customer_orders": "orders",
        "get_order_lines": "orders",
        "get_delivery_date": "orders",
        "check_order_fulfilment": "orders",
        "check_order_inventory_sufficiency": "orders",
        "get_customer_order_fulfilment": "orders",
        "get_shipment_status": "shipments",
        "get_supplier_details": "suppliers",
        "check_pending_purchase_orders": "purchase_orders",
        "list_production_orders": "production_orders",
        "filter_production_orders": "production_orders",
        "count_production_orders": "production_orders",
        "search_production_orders": "production_orders",
    }
    # Skip flat single-table status/date/sort checks when query_relational is used
    # (its RelationalQuery schema & completeness gate verify all clauses directly).
    if any(t.tool == "query_relational" for t in plan.tasks):
        expected_statuses = {}
    actual_statuses = {}
    for task in plan.tasks:
        status = task.arguments.get("status")
        task_entity = task.arguments.get("entity") or tool_entities.get(task.tool)
        if task_entity == "shipments" and task.arguments.get("delayed_only") is True:
            actual_statuses.setdefault("shipments", set()).add("delayed")
        if status is None:
            continue
        if task_entity not in expected_statuses or status not in expected_statuses[task_entity]:
            raise Invalid("filter_mismatch")
        actual_statuses.setdefault(task_entity, set()).add(status)
    if any(not values <= actual_statuses.get(entity_name, set()) for entity_name, values in expected_statuses.items()):
        raise Invalid("omitted_status_filter")
    expected_dates = set(re.findall(r"\b20\d{2}-\d{2}-\d{2}\b", question))
    actual_dates = {
        str(args[key])
        for args in all_arguments
        for key in ("date_from", "date_to", "start_date_from", "start_date_to", "due_date_from", "due_date_to")
        if key in args
    }
    if not expected_dates <= actual_dates:
        raise Invalid("omitted_date_filter")
    if len(expected_dates) == 1:
        requested_date = next(iter(expected_dates))
        if re.search(r"\b(?:after|since|from|on or after)\b", question, re.IGNORECASE):
            if not any(args.get("date_from") == requested_date for args in all_arguments):
                raise Invalid("omitted_date_filter")
        elif re.search(r"\b(?:before|until|through|on or before)\b", question, re.IGNORECASE):
            if not any(args.get("date_to") == requested_date for args in all_arguments):
                raise Invalid("omitted_date_filter")
        elif not any(
            args.get("date_from") == requested_date and args.get("date_to") == requested_date
            for args in all_arguments
        ):
            raise Invalid("omitted_date_filter")
    elif len(expected_dates) > 1:
        ordered_dates = sorted(expected_dates)
        if not any(
            args.get("date_from") == ordered_dates[0] and args.get("date_to") == ordered_dates[-1]
            for args in all_arguments
        ):
            raise Invalid("omitted_date_filter")
    if expected_dates and entity in {"orders", "purchase_orders", "shipments"}:
        expected_date_field = "requested" if entity == "orders" else "expected"
        if not any(args.get("date_field") == expected_date_field for args in all_arguments):
            raise Invalid("omitted_date_field")
    if (
        re.search(r"\b(?:today|yesterday|tomorrow|last week|this week|last month|this month|last year|this year)\b", question, re.IGNORECASE)
        and not expected_dates
        and not any(args.get("date_from") or args.get("date_to") for args in all_arguments)
    ):
        raise Invalid("unrepresented_relative_date_filter")
    def _rel_has(task, entity_name, field_name, *, op=None, value_contains=None):
        if task.tool != "query_relational" or not task.arguments.get("where"):
            return False
        from pydantic import TypeAdapter

        from industrial.relational_query import (
            RelPredicate,
            RelPredicateGroup,
            _iter_rel_predicates,
        )

        node = TypeAdapter(RelPredicate | RelPredicateGroup).validate_python(task.arguments["where"])
        for pred in _iter_rel_predicates(node):
            if pred.entity != entity_name or pred.field != field_name:
                continue
            if op is not None and pred.operator != op:
                continue
            if value_contains is not None:
                if isinstance(pred.value, (tuple, list)) and value_contains in pred.value:
                    return True
                if pred.value == value_contains:
                    return True
            else:
                return True
        return False

    if "stockout" in interpret(question)[1] and not any(
        (args.get("entity") == "inventory" and args.get("out_of_stock") is True)
        or _rel_has(task, "inventory", "available", op="lte")
        for task, args in zip(plan.tasks, all_arguments, strict=True)
    ):
        raise Invalid("omitted_stockout_filter")
    if (
        entity == "shipments"
        and re.search(r"\b(?:delayed|late|overdue)\b", question, re.IGNORECASE)
        and not any(
            args.get("delayed_only") is True
            or args.get("status") == "delayed"
            or _rel_has(task, "shipments", "status", value_contains="delayed")
            for task, args in zip(plan.tasks, all_arguments, strict=True)
        )
    ):
        raise Invalid("omitted_delayed_filter")
    if (
        "overdue" in interpret(question)[1]
        and entity == "production_orders"
        and not any(
            task.tool in {"filter_production_orders", "count_production_orders"}
            and task.arguments.get("delayed_only") is True
            for task in plan.tasks
        )
    ):
        raise Invalid("omitted_delayed_filter")
    page = re.search(r"\bpage\s+(\d{1,5})\b", question, re.IGNORECASE)
    size = re.search(r"\b(?:top|first|limit(?:ed to)?)\s+(\d{1,3})\b", question, re.IGNORECASE)
    if any(t.foreach for t in plan.tasks) and re.search(
        r"\b(?:page|offset|skip|first|last|limit|top|bottom)\s+\d+", question, re.IGNORECASE
    ):
        # No currently supported map can certify page coverage. An unrelated
        # sibling limit must never satisfy the collection constraint.
        raise Invalid("omitted_pagination_filter")
    if page:
        page_number = int(page.group(1))
        page_size = int(size.group(1)) if size else 200
        limits = {args.get("limit") for args in all_arguments if isinstance(args.get("limit"), int)}
        offsets = {args.get("offset") for args in all_arguments if isinstance(args.get("offset"), int)}
        if page_size not in limits or (page_number - 1) * page_size not in offsets:
            raise Invalid("omitted_pagination_filter")
    elif size and int(size.group(1)) not in {
        args.get("limit") for args in all_arguments if isinstance(args.get("limit"), int)
    }:
        raise Invalid("omitted_pagination_filter")
    elif any(args.get("offset", 0) != 0 for args in all_arguments):
        raise Invalid("unrequested_pagination_filter")
    sort_match = re.search(
        r"\b(?:sort|order|sorted)\s+by\s+(status|date|quantity|stock|on.hand|available(?:\s+(?:stock|quantity))?|reserved(?:\s+(?:stock|quantity))?|code|id|identifier)\b",
        question,
        re.IGNORECASE,
    )
    if sort_match:
        requested_sort = sort_match.group(1).casefold()
        requested_sort = (
            "quantity" if requested_sort in {"stock", "on.hand", "available stock", "available quantity", "reserved stock", "reserved quantity"}
            else "code" if requested_sort in {"id", "identifier"}
            else requested_sort
        )
        expected_quantity_field = (
            "available" if requested_sort == "quantity" and "available" in sort_match.group(1).casefold()
            else "reserved" if requested_sort == "quantity" and "reserved" in sort_match.group(1).casefold()
            else "on_hand" if requested_sort == "quantity" and "on.hand" in sort_match.group(1).casefold()
            else None
        )
        if not any(args.get("sort_by") == requested_sort for args in all_arguments):
            raise Invalid("omitted_sort_filter")
        expected_descending = bool(
            re.search(r"\b(?:descending|newest|latest|most recent|highest|most)\b", question, re.IGNORECASE)
        )
        if not any(
            args.get("sort_by") == requested_sort
            and args.get("descending", False) is expected_descending
            and (expected_quantity_field is None or args.get("sort_quantity_field", args.get("quantity_field", "on_hand")) == expected_quantity_field)
            for args in all_arguments
        ):
            raise Invalid("omitted_sort_direction")
    if entity in {"customers", "suppliers"}:
        active_value = True if re.search(r"\b(?:active|enabled)\b", question, re.IGNORECASE) else False if re.search(r"\b(?:inactive|disabled)\b", question, re.IGNORECASE) else None
        if active_value is not None and not any(args.get("active") is active_value for args in all_arguments):
            raise Invalid("omitted_active_filter")
    from industrial.business_query import validate_semantic_completeness

    missing_coverage = validate_semantic_completeness(question, plan)
    if missing_coverage:
        raise Invalid("incomplete_semantic_coverage", {"missing": missing_coverage})
    try:
        depth = {}
        for node in TopologicalSorter(
            {n: t.dependencies for n, t in by_id.items()}
        ).static_order():
            depth[node] = 1 + max(
                (depth[p] for p in by_id[node].dependencies), default=0
            )
            if depth[node] > MAX_DEPTH:
                raise Invalid("excessive_depth")
    except CycleError:
        raise Invalid("cycle") from None
    return plan


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid("duplicate_json_key")
    return obj


def parse(raw, question, metrics):
    plan = decode(raw, metrics)
    metrics["structured_plan"] = safe_plan(plan)
    return validate(plan, question)


def decode(raw, metrics):
    try:
        value = json.loads(
            raw,
            object_pairs_hook=unique,
            parse_constant=lambda _: (_ for _ in ()).throw(Invalid("invalid_json")),
        )
        metrics["json_valid"] = True
        plan = Plan.model_validate(value, strict=True)
    except ValidationError as exc:
        schema_errors = []
        for error in exc.errors(include_url=False):
            location = error.get("loc", ())
            item = {
                "field": ".".join(str(part) for part in location),
                "type": error.get("type", "invalid"),
                "expected": error.get("msg", "valid schema value"),
            }
            if (
                len(location) >= 4
                and location[0] == "tasks"
                and isinstance(location[1], int)
                and location[2] == "arguments"
                and isinstance(value, dict)
                and isinstance(value.get("tasks"), list)
                and location[1] < len(value["tasks"])
            ):
                task = value["tasks"][location[1]]
                tool_name = task.get("tool") if isinstance(task, dict) else None
                field_name = str(location[3])
                if isinstance(tool_name, str) and tool_name in TOOLS and not TOOLS[tool_name].write:
                    properties = TOOLS[tool_name].input.model_json_schema()["properties"]
                    item["expected_schema"] = properties.get(field_name)
                    item["allowed_fields"] = sorted(properties)
            schema_errors.append(item)
        metrics["schema_errors"] = schema_errors
        raise Invalid("invalid_plan", {"schema_errors": metrics["schema_errors"]}) from None
    except (json.JSONDecodeError, RecursionError):
        raise Invalid("invalid_plan") from None
    return plan


SENSITIVE_KEY = re.compile(r"(?i)(password|api[_ -]?key|secret|token|credential)")
SENSITIVE_VALUE = re.compile(
    r"(?i)\b(password|api[_ -]?key|secret|token|credential)\b\s*[:=]\s*[^\s,;]+|"
    r"\b(select|insert|update|delete|drop|alter|create)\b.+\b(from|into|table|database)\b"
)


def safe_plan(plan):
    """Persist structured output for diagnosis while redacting credential/code content."""
    def clean(value, key=""):
        if SENSITIVE_KEY.search(key):
            return "[REDACTED]"
        if isinstance(value, str):
            return "[REDACTED]" if SENSITIVE_VALUE.search(value) else value[:512]
        if isinstance(value, dict):
            return {str(k)[:80]: clean(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value[:MAX_TASKS * 8]]
        return value

    return clean(plan.model_dump(by_alias=True))


def resolve(task, results, item=None):
    args = {}
    for key, v in task.arguments.items():
        if isinstance(v, Reference):
            tid, field = v.parts()
            source = results[tid]
            if source.get("tool") == "resolve_master_name" and (source["data"]["state"] != "unique" or not source["data"]["key"]):
                raise Invalid("unresolved_name")
            v = source["data"][field]
        elif isinstance(v, ItemReference):
            if item is None or v.field not in item:
                raise Invalid("invalid_collection_reference")
            v = item[v.field]
        args[key] = v
    try:
        return (
            read_tool(task.tool)
            .input.model_validate(args)
            .model_dump(mode="json", exclude_unset=True)
        )
    except ValidationError:
        raise Invalid("invalid_resolved_arguments") from None
