"""Deterministic extraction and conservative intent routing."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import get_args

from . import schemas
from .business_terms import interpret

MAX_READ_TASKS = 8

PART = re.compile(
    r"(?<![A-Za-z0-9-])\b(?:BEARING-\d+[A-Z0-9-]*|IT-\d+-[A-Z]+|SH-\d+|BFP-\d+|(?!SO-|PO-|CUST-|SHIP-|PROD-|PUR-|TRK-|WH-)[A-Z]{2,8}-[A-Z]{2,8}-\d{1,6}|(?!SO-|PO-|CUST-|SHIP-|PROD-|PUR-|TRK-|WH-)[A-Z]{2,5}-\d{3,6})\b"
)
CUSTOMER = re.compile(r"\b(?:C\d{3}|CUST-[A-Za-z0-9-]+)\b", re.IGNORECASE)
ORDER = re.compile(r"\bSO-\d{4}\b")
PO = re.compile(r"\bPO-(?:[A-Za-z0-9]+-)*\d{3,8}\b", re.IGNORECASE)
PRODUCTION_ORDER = re.compile(r"\bPROD-\d{3,8}\b", re.IGNORECASE)
SHIPMENT = re.compile(r"\bSHIP-\d{4,8}\b", re.IGNORECASE)
SUPPLIER = re.compile(r"\bS\d{3}\b", re.IGNORECASE)
ISO_DATE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")
QUANTITY = re.compile(
    r"\b(?:for|need|quantity)\s+(\d+(?:\.\d{1,3})?)\s+(?:units?|pieces?)\b",
    re.IGNORECASE,
)
_STOCK_FIELD = r"on[ _-]hand|available|reserved"
_COMPARISON = (
    r"\s*(?:is\s*)?(at least|no less than|at or above|at most|no more than|at or below|"
    r"less than or equal to|greater than or equal to|below|under|fewer than|less than|"
    r"above|over|more than|greater than|exceeds?|>=|<=|<|>|exactly|equals?)\s*"
    r"(\d+(?:\.\d{1,3})?)"
)


NUMERIC_FILTER_PATTERN = re.compile(
    rf"\b((?:{_STOCK_FIELD})(?:\s+(?:stock|quantity|inventory))?|quantity|stock)\b" + _COMPARISON,
    re.IGNORECASE,
)
# The measure can be absent when a semantic term supplies inventory context.
THRESHOLD_PATTERN = re.compile(r"(?:(?<![\w-])|(?=[<>]))" + _COMPARISON, re.IGNORECASE)


def _comparison_operator(operator_phrase):
    return (
        "gte" if operator_phrase in {"at least", "no less than", "at or above", ">="}
        else "lte" if operator_phrase in {"at most", "no more than", "at or below", "less than or equal to", "<="}
        else "lt" if operator_phrase in {"below", "under", "fewer than", "less than", "<"}
        else "gt" if operator_phrase in {"above", "over", "more than", "greater than", "exceed","exceeds", ">"}
        else "eq"
    )


def numeric_conditions(text: str) -> tuple[tuple[str, str, Decimal], ...]:
    """Extract supported inventory quantity constraints in canonical form."""
    text = text.casefold()
    conditions = []
    for field_phrase, operator_phrase, number in NUMERIC_FILTER_PATTERN.findall(text):
        field = "available" if "available" in field_phrase else "reserved" if "reserved" in field_phrase else "on_hand"
        operator = _comparison_operator(operator_phrase)
        conditions.append((field, operator, Decimal(number)))
    return tuple(conditions)

STATUS_VALUES = {
    "orders": frozenset(get_args(schemas.OrderStatus)) | {"pending"},
    "purchase_orders": frozenset(get_args(schemas.PurchaseOrderStatus)),
    "shipments": frozenset(get_args(schemas.ShipmentStatus)),
    "production_orders": frozenset(get_args(schemas.ProductionStatus)) | {"pending"},
}
STATUS_ALIASES = {
    "cancelled": ("cancelled", "canceled", "void", "voided"),
    "pending": ("pending", "awaiting", "not yet fulfilled"),
    "amended": ("amended", "revised"),
    "received": ("received",),
    "open": ("open", "new"),
    "reserved": ("reserved", "allocated"),
    "partial": ("partial", "partially fulfilled", "partially shipped"),
    "fulfilled": ("fulfilled", "complete", "completed", "shipped in full"),
    "completed": ("completed", "complete", "finished"),
    "delayed": ("delayed", "late", "overdue"),
    "in_transit": ("in transit", "in-transit", "shipped"),
    "delivered": ("delivered", "received by customer"),
    "planned": ("planned", "scheduled"),
    "in_progress": ("in progress", "underway", "currently in production", "in production"),
    "on_hold": ("on hold", "paused"),
}
PRODUCTION_ORDER_PATTERN = (
    r"\b(?:production(?:\s+orders?)?|orders?\s+in\s+production|"
    r"manufacturing(?:\s+orders?)?|work orders?)\b"
)


def _status_filter(entity: str, lower: str) -> str | None:
    for canonical, aliases in STATUS_ALIASES.items():
        if canonical not in STATUS_VALUES.get(entity, ()):
            continue
        if canonical == "reserved" and re.search(r"\breserved\s+(?:quantity|stock)\b", lower):
            continue
        if any(re.search(rf"\b{re.escape(alias)}\b", lower) for alias in aliases):
            return canonical
    return None


def explicit_transaction_request(text: str) -> bool:
    """Recognize commands to change business state, not requests to inspect it."""
    # Neutralize informational phrases like "update me on" or "an update on"
    # so read-only status inquiries are never misclassified as mutations.
    cleaned = re.sub(
        r"\bupdate\s+(?:(?:me|us)\s+)?(?:on|about|regarding)\b",
        "status",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(?:an?|any|the|latest|delivery|status|order)\s+updates?\b",
        "status",
        cleaned,
        flags=re.IGNORECASE,
    )
    lower = cleaned.casefold()
    action = r"(?:create|place|submit|amend|modify|change|update|bump|reserve|release|ship|process|delete|remove|terminate)"
    cancel_action = r"(?:cancel|void|abort|withdraw|call\s+off)"
    cancel_target = (
        r"(?:(?:the|my|our|this|that|sales|purchase|procurement)\s+){0,2}"
        r"(?:orders?|purchase\s+orders?|pos?|shipments?|so-\d{4}|po-(?:[a-z0-9]+-)*\d{3,8}|ship-\d{4,8}|it|that|this|them|those|both|the\s+same)"
    )
    connector = r"(?:^|\n|,|;|\b(?:and|then|also|plus|next|subsequently|after\s+that|afterwards)\b)\s*(?:(?:please|kindly|also|then|just)\s+)*"
    return bool(
        re.search(
            r"(?:^|\n|,|;|\b(?:please|kindly|then|and|also)\s+)(?:reorder|restock|replenish|dispatch)\s+(?:the |my |our )?(?:items?|parts?|stock|inventory|orders?|[a-z]+-\d|it|them)",
            lower,
        )
        or re.search(rf"(?:^|\n)\s*(?:please\s+|kindly\s+)?{action}\b", lower)
        or re.search(
            rf"\b(?:please|kindly|can you|could you|would you|i need to|i want to|we need to|we want to|i'd like to|we'd like to)\s+{action}\b",
            lower,
        )
        or re.search(rf"\b(?:need|want|would like|request(?:ing)?)\s+to\s+{action}\b", lower)
        or re.search(rf"{connector}{action}\b", lower)
        or re.search(rf"{connector}{cancel_action}\s+{cancel_target}\b", lower)
        or re.search(
            rf"\b(?:please|kindly|can you|could you|would you|i need to|i want to|we need to|we want to|i'd like to|we'd like to)\s+{cancel_action}\s+{cancel_target}\b",
            lower,
        )
        or re.search(
            rf"\b(?:need|want|would like|request(?:ing)?)\s+to\s+{cancel_action}\s+{cancel_target}\b",
            lower,
        )
        or re.search(
            r"\brequest(?:ing)?\s+(?:cancellation|amendment|modification|deletion|reversal)\s+(?:of|for)\s+"
            + cancel_target
            + r"\b",
            lower,
        )
    )


def _entity_in(lower: str):
    patterns = (
        ("purchase_orders", r"\b(?:purchase orders?|pos?)\b"),
        ("shipments", r"\bshipments?\b"),
        ("production_orders", PRODUCTION_ORDER_PATTERN),
        ("orders", r"\b(?:sales orders?|(?<!purchase )orders?)\b"),
        ("customers", r"\b(?:customers?|clients?)\b"),
        ("suppliers", r"\b(?:suppliers?|vendors?)\b"),
        ("inventory", r"\b(?:inventory|stock|parts?|skus?)\b"),
    )
    return next((entity for entity, pattern in patterns if re.search(pattern, lower)), None)


def _entity_mentions(lower: str):
    return {
        entity
        for entity, pattern in (
            ("purchase_orders", r"\b(?:purchase orders?|pos?)\b"),
            ("shipments", r"\bshipments?\b"),
            ("production_orders", PRODUCTION_ORDER_PATTERN),
            ("orders", r"\b(?:sales orders?|(?<!purchase )orders?)\b"),
            ("customers", r"\bcustomers?\b(?!\s+(?:orders?|pos?|po-\d|purchase\s+orders?))|\bclients?\b"),
            ("suppliers", r"\b(?:suppliers?|vendors?)\b"),
            ("inventory", r"\b(?:inventory|stock|parts?|skus?)\b"),
        )
        if re.search(pattern, lower)
    }


def _status_spans(lower: str, entity: str | None = None) -> list[tuple[int, int, str, str]]:
    """Return non-overlapping longest-match canonical status spans.

    Prevents multi-word aliases like 'partially fulfilled' or 'not yet fulfilled'
    from also matching their shorter substring 'fulfilled'.
    """
    candidates = [
        (alias, canonical)
        for canonical, aliases in STATUS_ALIASES.items()
        if entity is None or canonical in STATUS_VALUES.get(entity, ())
        for alias in aliases
    ]
    candidates.sort(key=lambda item: len(item[0]), reverse=True)
    spans: list[tuple[int, int, str, str]] = []
    for alias, canonical in candidates:
        for match in re.finditer(rf"\b{re.escape(alias)}\b", lower):
            start, end = match.start(), match.end()
            # Block only strictly shorter nested substrings (e.g. 'fulfilled'
            # inside 'partially fulfilled'), preserving equal-span aliases
            # that map to distinct entity statuses (e.g. 'completed').
            if any(
                a <= start and end <= b and (a, b) != (start, end)
                for a, b, _, _ in spans
            ):
                continue
            spans.append((start, end, canonical, alias))
    spans.sort()
    return spans


def status_expectations(text: str) -> dict[str, set[str]]:
    """Bind canonical status words to their nearest mentioned business entity."""
    lower = interpret(text)[0].casefold()
    patterns = {
        "purchase_orders": r"\b(?:purchase orders?|pos?)\b",
        "shipments": r"\bshipments?\b",
        "production_orders": PRODUCTION_ORDER_PATTERN,
        "orders": r"\b(?:sales orders?|(?<!purchase )orders?)\b",
        "customers": r"\b(?:customers?|clients?)\b",
        "suppliers": r"\b(?:suppliers?|vendors?)\b",
        "inventory": r"\b(?:inventory|stock|parts?|skus?)\b",
    }
    anchors = [
        (match.start(), match.end(), entity)
        for entity, pattern in patterns.items()
        for match in re.finditer(pattern, lower)
    ]
    # A nested “orders” token belongs to the named production or purchase
    # collection, not a second sales-order filter.
    anchors = [
        (start, end, entity) for start, end, entity in anchors
        if entity != "orders" or not any(
            kind in {"production_orders", "purchase_orders"} and a <= start and end <= b
            for a, b, kind in anchors
        )
    ]
    result = {}
    for start, _end, canonical, matching_alias in _status_spans(lower):
        if canonical == "fulfilled" and re.search(
            r"\b(?:can|could|would|may|might)\s+be\s+$",
            lower[max(0, start - 24):start],
        ):
            continue
        choices = [
            (entity, a, b)
            for a, b, entity in anchors
            if canonical in STATUS_VALUES.get(entity, ())
        ]
        if not choices:
            continue
        entity = (
            "production_orders"
            if canonical == "in_progress"
            and "production" in matching_alias
            and any(choice[0] == "production_orders" for choice in choices)
            else min(
                choices,
                key=lambda item: min(abs(start - item[1]), abs(_end - item[2])),
            )[0]
        )
        result.setdefault(entity, set()).add(canonical)
    if re.search(r"\breserved\s+(?:quantity|stock)\b", lower):
        result.get("orders", set()).discard("reserved")
        result.get("purchase_orders", set()).discard("reserved")
    return result


def _collection_route(question: str, entities: Entities) -> Route | None:
    """Compose only filters representable by an existing bounded read tool."""
    lower = question.casefold()
    entity = _entity_in(lower)
    if entity is None or entity == "production_orders":
        return None
    if (
        entity == "orders"
        and entities.customers
        and re.search(r"\bfulfil(?:l)?ment\b", lower)
    ):
        return None
    if re.search(
        r"\b(?:excluding|except|without|non-|never|undelivered|unshipped|"
        r"hasn['’]t|haven['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|"
        r"wasn['’]t|weren['’]t|won['’]t|can['’]t|couldn['’]t|wouldn['’]t)\b|"
        r"\b(?:who|that|which)\s+(?:have|has|had|do\s+not\s+have|don['’]t\s+have)\s+no\b|"
        r"\bno\s+(?:pending|open|reserved|partial|fulfilled|cancelled|canceled|delayed|active)\b|"
        r"\bnot\s+(?:pending|open|reserved|partial|fulfilled|cancelled|canceled|delayed|active|in_transit|in\s+transit|delivered|arrived|shipped|received)\b",
        lower,
    ):
        return Route(
            "clarify", reason="ambiguous_filter", intent="negated_filter",
            entities=entities, operation="list", entity=entity, scope="collection",
        )
    if re.search(r"\bunfulfilled\s+value\b|\bshortages?\b", lower):
        return Route(
            "planner", reason="analytical_query_requires_supported_tool",
            intent="multi_step_read", entities=entities, operation="list",
            entity=entity, scope="collection",
        )
    mentions = _entity_mentions(lower)
    if len(mentions) > 1 and not (
        mentions == {"orders", "customers"} and entity == "orders"
        or mentions == {"purchase_orders", "suppliers"} and entity == "purchase_orders"
        or mentions == {"shipments", "customers"} and entity == "shipments"
        or (
            mentions == {"shipments", "orders"}
            and entity == "shipments"
            and bool(entities.orders)
            and not _status_filter("orders", lower)
        )
    ):
        return Route(
            "planner", reason="multiple_business_entities", intent="multi_intent",
            entities=entities, operation="list", entity=entity, scope="multi_step",
        )
    status = _status_filter(entity, lower)
    all_status_mentions = {
        canonical
        for _, _, canonical, _ in _status_spans(lower)
        if not (canonical == "reserved" and re.search(r"\breserved\s+(?:quantity|stock)\b", lower))
    }
    matched_statuses = {
        canonical
        for _, _, canonical, _ in _status_spans(lower, entity)
        if not (canonical == "reserved" and re.search(r"\breserved\s+(?:quantity|stock)\b", lower))
    }
    if not matched_statuses and all_status_mentions:
        return Route(
            "planner", reason="status_not_supported_for_entity", intent="multi_step_read",
            entities=entities, operation="list", entity=entity, scope="collection",
        )
    if len(matched_statuses) > 1:
        return Route(
            "planner", reason="multiple_status_filters_not_supported_by_one_read",
            intent="multi_step_read", entities=entities, operation="list",
            entity=entity, scope="collection",
        )
    cues = re.search(
        r"\b(?:all|every|list|listing|show|display|browse|which|what are|how many|count|number of|total|sum|group|breakdown|aggregate|search|find|orders? that are|orders? with)\b",
        lower,
    )
    explicit_collection = bool(
        re.search(
            r"\b(?:all|every|list|listing|show|display|browse|which|what are|how many|count|number of|total|sum|group|breakdown|aggregate|search|find)\b",
            lower,
        )
    )
    plural_entity = bool(
        re.search(
            r"\b(?:orders|purchase orders|pos|shipments|customers|clients|suppliers|vendors|parts|skus)\b",
            lower,
        )
    )
    has_exact_entity_id = bool(
        (entity == "orders" and entities.orders)
        or (entity == "purchase_orders" and entities.po_refs)
        or (entity == "shipments" and entities.shipments)
        or (entity == "customers" and entities.customers)
        or (entity == "suppliers" and entities.suppliers)
        or (entity == "inventory" and entities.parts)
    )
    collection_scope = bool(cues or status or plural_entity)
    if entity == "orders" and entities.orders and re.search(r"\b(?:lines?|items?)\b", lower):
        return None
    if has_exact_entity_id and not (explicit_collection or status or plural_entity):
        return None
    if not collection_scope:
        return None
    operation = (
        "aggregate"
        if re.search(r"\b(?:group(?:ed)? by|breakdown|(?:count|total(?:\s+number)?|number\s+of)\s+.+\s+by\s+(?:status|category|active(?:\s+status)?))\b", lower)
        else "count"
        if re.search(r"\b(?:how many|count|number of|total number)\b", lower)
        else "search"
        if re.search(r"\b(?:search|find|matching|containing)\b", lower)
        else "aggregate"
        if re.search(r"\b(?:average|sum|group(?:ed)? by|breakdown)\b", lower)
        else "list"
    )
    # A numeric predicate is a typed collection filter even when phrased with
    # "find"; it is not a free-text search over names or identifiers.
    if operation == "search" and (numeric_conditions(lower) or status or "out of stock" in lower):
        operation = "list"
    if operation == "aggregate":
        group_by = (
            "status" if re.search(r"\bby status\b", lower)
            else "active" if re.search(r"\bby active status\b", lower)
            else "category" if entity == "inventory" and re.search(r"\bby category\b", lower)
            else "none"
        )
        metric = (
            "available" if entity == "inventory" and re.search(r"\bavailable\b", lower)
            else "reserved" if entity == "inventory" and re.search(r"\breserved\b", lower)
            else "on_hand" if entity == "inventory" and re.search(r"\b(?:on.hand|stock|quantity)\b", lower)
            else "count"
        )
        supported_group = (
            group_by == "none"
            or group_by == "status" and entity in {"orders", "purchase_orders", "shipments"}
            or group_by == "active" and entity in {"customers", "suppliers"}
            or group_by == "category" and entity == "inventory"
        )
        aggregation_requested = bool(
            re.search(r"\b(?:count|how many|number of|sum|total|group(?:ed)? by|breakdown)\b", lower)
        )
        sum_requested = bool(re.search(r"\bsum\b", lower))
        if (
            supported_group
            and aggregation_requested
            and (not sum_requested or entity == "inventory")
            and not entities.dates
            and not entities.customers
            and not entities.suppliers
            and not entities.orders
            and not entities.po_refs
            and not entities.shipments
            and (metric == "count" or entity == "inventory")
        ):
            return Route(
                "direct", "aggregate_business_records",
                {"entity": entity, "metric": metric, "group_by": group_by},
                reason="safe_registered_collection_aggregation", intent="aggregate",
                entities=entities, operation="aggregate", entity=entity, scope="collection",
            )
        return Route(
            "planner", reason="aggregate_or_comparison_not_fully_representable",
            intent="multi_step_read", entities=entities, operation=operation,
            entity=entity, scope="collection",
        )
    if re.search(r"\b(?:compare|versus|\bvs\b)\b", lower):
        return Route(
            "planner", reason="aggregate_or_comparison_not_fully_representable",
            intent="multi_step_read", entities=entities, operation=operation,
            entity=entity, scope="collection",
        )
    if entity == "inventory" and re.search(r"\b(?:out of stock|stockout|zero stock)\b", lower):
        arguments = {"entity": "inventory", "out_of_stock": True}
    else:
        arguments = {"entity": entity}
    if status:
        arguments["status"] = status
    if entity in {"customers", "suppliers"} and re.search(r"\b(?:active|enabled)\b", lower):
        arguments["active"] = True
    if entity in {"customers", "suppliers"} and re.search(r"\b(?:inactive|disabled)\b", lower):
        arguments["active"] = False
    if entity == "shipments" and status == "delayed":
        arguments["delayed_only"] = True
        arguments.pop("status")

    identifiers = {
        "customers": ("customer_code", entities.customers),
        "suppliers": ("supplier_code", entities.suppliers),
        "orders": ("order_id", entities.orders),
        "purchase_orders": ("purchase_order_id", entities.po_refs),
        "shipments": ("shipment_id", entities.shipments),
        "inventory": ("part_code", entities.parts),
    }
    identifier_field, identifier_values = identifiers[entity]
    if len(identifier_values) > 1:
        return Route("planner", reason="multiple_exact_identifiers", intent="multi_step_read", entities=entities)
    if identifier_values:
        arguments[identifier_field] = identifier_values[0]
    allowed_extra = {
        "orders": {"customer_code"},
        "purchase_orders": {"supplier_code"},
        "shipments": {"customer_code", "order_id"},
    }.get(entity, set())
    unrelated_ids = any(
        values and field != identifier_field and field not in allowed_extra
        for field, values in (
            ("customer_code", entities.customers),
            ("supplier_code", entities.suppliers),
            ("order_id", entities.orders),
            ("purchase_order_id", entities.po_refs),
            ("shipment_id", entities.shipments),
            ("part_code", entities.parts),
        )
    )
    if unrelated_ids:
        return Route("planner", reason="cross_entity_identifiers", intent="multi_step_read", entities=entities)
    if entity == "orders" and entities.customers:
        arguments["customer_code"] = entities.customers[0]
    if entity == "purchase_orders" and entities.suppliers:
        arguments["supplier_code"] = entities.suppliers[0]
    if entity == "shipments":
        if entities.customers:
            arguments["customer_code"] = entities.customers[0]
        if entities.orders:
            arguments["order_id"] = entities.orders[0]

    if operation == "search" and not identifier_values:
        search_match = re.search(
            r"\b(?:named|matching|containing|about|for)\s+([A-Za-z0-9][A-Za-z0-9 ._-]{0,49})",
            lower,
        )
        if entity not in {"customers", "suppliers", "inventory"} or not search_match:
            return Route(
                "planner", reason="search_not_supported_by_registered_collection_tool",
                intent="search", entities=entities, operation="search",
                entity=entity, scope="collection",
            )
        term = re.split(r"\b(?:and|with|from|where|whose)\b", search_match.group(1))[0].strip()
        if not term:
            return Route("clarify", reason="search_term_missing", intent="search", entities=entities)
        arguments["query"] = term

    date_values = entities.dates
    if date_values:
        if len(date_values) > 2:
            return Route("clarify", reason="too_many_date_bounds", intent="date_filter", entities=entities)
        has_from = bool(re.search(r"\b(?:after|since|from|on or after)\b", lower))
        has_to = bool(re.search(r"\b(?:before|until|through|on or before)\b", lower))
        if entity not in {"orders", "purchase_orders", "shipments"}:
            return Route("planner", reason="date_filter_not_supported_for_entity", intent="multi_step_read", entities=entities)
        if len(date_values) > 1 and date_values[0] > date_values[1]:
            return Route("clarify", reason="date_range_reversed", intent="date_filter", entities=entities)
        if len(date_values) > 1 and not (
            re.search(r"\bbetween\b", lower) or has_from and has_to
        ):
            return Route("clarify", reason="date_range_ambiguous", intent="date_filter", entities=entities)
        if len(date_values) > 1 and (
            re.search(r"\bbetween\b", lower) or has_from and has_to
        ):
            arguments["date_from"], arguments["date_to"] = (
                date_values[0].isoformat(),
                date_values[1].isoformat(),
            )
        elif has_from:
            arguments["date_from"] = date_values[0].isoformat()
        elif has_to:
            arguments["date_to"] = date_values[-1].isoformat()
        else:
            arguments["date_from"] = arguments["date_to"] = date_values[0].isoformat()
        arguments["date_field"] = "requested" if entity == "orders" else "expected"

    numeric_matches = numeric_conditions(lower)
    # Strip already-parsed ISO date-range clauses so "between YYYY-MM-DD and YYYY-MM-DD"
    # is never miscounted as an unrepresentable numeric comparison.
    numeric_scan = re.sub(
        r"\bbetween\s+20\d{2}-\d{2}-\d{2}\s+and\s+20\d{2}-\d{2}-\d{2}\b",
        " ",
        lower,
    )
    generic_numeric_conditions = re.findall(
        r"\b(?:between|at least|no less than|at or above|at most|no more than|at or below|"
        r"less than or equal to|greater than or equal to|below|under|fewer than|less than|"
        r"above|over|more than|greater than|exactly|equals?)\b|(?:>=|<=|(?<![A-Za-z])[<>](?![A-Za-z]))",
        numeric_scan,
    )
    if len(numeric_matches) > 1 or len(generic_numeric_conditions) > len(numeric_matches):
        return Route(
            "planner", reason="numeric_conditions_not_fully_representable", intent="multi_step_read",
            entities=entities, operation=operation, entity=entity, scope="collection",
        )
    numeric = numeric_matches[0] if numeric_matches else None
    if numeric:
        if entity != "inventory":
            return Route(
                "unsupported", reason="numeric_filter_not_supported_for_entity",
                intent="numeric_filter", entities=entities, operation=operation,
                entity=entity, scope="collection",
            )
        field, operator, number = numeric
        arguments.update(quantity_field=field, quantity_operator=operator, quantity_value=number)

    sort_by = "default"
    descending = False
    if re.search(r"\b(?:newest|most recent|latest)\b", lower):
        sort_by, descending = "date", True
    elif re.search(r"\b(?:oldest|earliest)\b", lower):
        sort_by = "date"
    elif re.search(r"\b(?:highest|most)\s+(?:stock|quantity|on.hand)\b", lower):
        sort_by, descending = "quantity", True
    elif re.search(r"\b(?:lowest|least)\s+(?:stock|quantity|on.hand)\b", lower):
        sort_by = "quantity"
    elif re.search(r"\b(?:sort|order|sorted)\s+by\s+status\b", lower):
        sort_by = "status"
    elif re.search(r"\b(?:sort|order|sorted)\s+by\s+(?:date|newest|oldest)\b", lower):
        sort_by = "date"
        descending = "newest" in lower or "descending" in lower
    elif re.search(r"\b(?:sort|order|sorted)\s+by\s+(?:quantity|stock|on.hand|available(?:\s+(?:stock|quantity))?|reserved(?:\s+(?:stock|quantity))?)\b", lower):
        sort_by = "quantity"
        descending = "descending" in lower or "highest" in lower
    elif re.search(r"\b(?:sort|order|sorted)\s+by\s+(?:code|id|identifier)\b", lower):
        sort_by = "code"
        descending = "descending" in lower
    if sort_by != "default":
        if (
            (sort_by == "status" and entity not in {"orders", "purchase_orders", "shipments"})
            or (sort_by == "date" and entity not in {"orders", "purchase_orders", "shipments"})
            or (sort_by == "quantity" and entity != "inventory")
        ):
            return Route(
                "planner", reason="sort_not_supported_for_entity", intent="multi_step_read",
                entities=entities, operation=operation, entity=entity, scope="collection",
            )
        arguments.update(sort_by=sort_by, descending=descending)
        if sort_by == "quantity" and entity == "inventory":
            if re.search(r"\b(?:available|free)\s+(?:stock|quantity)\b", lower):
                arguments["sort_quantity_field"] = "available"
            elif re.search(r"\breserved\s+(?:stock|quantity)\b", lower):
                arguments["sort_quantity_field"] = "reserved"
            elif re.search(r"\bon.hand\s+(?:stock|quantity)\b", lower):
                arguments["sort_quantity_field"] = "on_hand"
    page_size = re.search(
        r"\b(?:top|first|limit(?:ed to)?)\s+(\d{1,3})\b|\b(?:the\s+)?(\d{1,3})\s+(?:newest|latest|most recent|orders?|records?|results?)\b",
        lower,
    )
    page_number = re.search(r"\bpage\s+(\d{1,5})\b", lower)
    requested_limit = int(page_size.group(1) or page_size.group(2)) if page_size else 200
    if requested_limit < 1 or requested_limit > 200:
        return Route("clarify", reason="page_size_out_of_range", intent=operation, entities=entities)
    if page_number and int(page_number.group(1)) < 1:
        return Route("clarify", reason="page_number_out_of_range", intent=operation, entities=entities)
    limit = requested_limit
    offset = (int(page_number.group(1)) - 1) * limit if page_number and int(page_number.group(1)) > 0 else 0
    if offset > 100000:
        return Route("clarify", reason="page_offset_out_of_range", intent=operation, entities=entities)
    arguments.update(limit=limit, offset=offset)

    # Fail-closed guard: never silently drop an unresolved proper-name qualifier
    # (e.g. "of Prime Cement Works") and return all unfiltered records.
    if not any(
        arguments.get(k)
        for k in (
            "customer_code",
            "supplier_code",
            "part_code",
            "order_id",
            "purchase_order_id",
            "shipment_id",
            "query",
        )
    ):
        unresolved_name = re.search(
            r"(?i:\b(?:for|from|of|placed\s+by|belonging\s+to|named|called)\s+)([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*)+)",
            question,
        )
        if unresolved_name:
            return Route(
                "clarify",
                reason="unresolved_entity_filter",
                intent=operation,
                entities=entities,
            )

    from .registry import TOOLS

    if "list_business_records" not in TOOLS:
        return None
    return Route(
        "direct", "list_business_records", arguments,
        reason="complete_collection_intent_supported_by_registered_tool",
        intent="listing" if operation == "list" else operation,
        entities=entities, operation=operation,
        entity=entity, scope="collection", filters={k: v for k, v in arguments.items() if k not in {"entity", "limit", "offset"}} or None,
    )


@dataclass(frozen=True)
class Entities:
    parts: tuple[str, ...] = ()
    customers: tuple[str, ...] = ()
    orders: tuple[str, ...] = ()
    po_refs: tuple[str, ...] = ()
    production_orders: tuple[str, ...] = ()
    suppliers: tuple[str, ...] = ()
    shipments: tuple[str, ...] = ()
    quantities: tuple[Decimal, ...] = ()
    dates: tuple[date, ...] = ()
    invalid_dates: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentSpec:
    operation: str
    entity: str
    scope: str
    identifiers: dict[str, str]
    filters: dict
    requested_output: tuple[str, ...]
    tool: str
    arguments: dict
    dependencies: tuple[int, ...] = ()
    foreach: dict | None = None


@dataclass(frozen=True)
class Route:
    path: str
    tool: str | None = None
    arguments: dict | None = None
    reason: str | None = None
    intent: str = "unknown"
    entities: Entities = Entities()
    operation: str = "unknown"
    entity: str | None = None
    scope: str = "single"
    filters: dict | None = None
    workflow: str | None = None
    intents: tuple[IntentSpec, ...] = ()


def extract(question: str) -> Entities:
    valid_dates = []
    invalid_dates = []
    for value in ISO_DATE.findall(question):
        try:
            valid_dates.append(date.fromisoformat(value))
        except ValueError:
            invalid_dates.append(value)
    return Entities(
        parts=tuple(dict.fromkeys(PART.findall(question))),
        customers=tuple(dict.fromkeys(CUSTOMER.findall(question))),
        orders=tuple(dict.fromkeys(ORDER.findall(question))),
        po_refs=tuple(dict.fromkeys(PO.findall(question))),
        production_orders=tuple(dict.fromkeys(PRODUCTION_ORDER.findall(question))),
        suppliers=tuple(dict.fromkeys(SUPPLIER.findall(question))),
        shipments=tuple(dict.fromkeys(SHIPMENT.findall(question))),
        quantities=tuple(Decimal(x) for x in QUANTITY.findall(question)),
        dates=tuple(valid_dates),
        invalid_dates=tuple(invalid_dates),
    )


def order_customer_read(question: str, entities: Entities) -> bool:
    """Restrict automatic scalar joins to fully understood relationship reads."""
    if not entities.orders or any((
        entities.customers, entities.parts, entities.shipments, entities.suppliers,
        entities.po_refs, entities.production_orders, entities.dates, entities.invalid_dates,
    )):
        return False
    words = set(re.findall(r"\w+", ORDER.sub("", question).casefold()))
    return bool(words & {"customer", "customers", "client", "clients"}) and words <= {
        "show", "display", "retrieve", "get", "find", "give", "tell", "identify", "compare",
        "look", "up", "me", "us", "please", "can", "could", "you", "who", "is",
        "are", "what", "which", "the", "a", "an", "s", "its", "their", "each",
        "customer", "customers", "client", "clients", "contact", "contacts",
        "details", "detail", "information", "info", "name", "names", "email",
        "emails", "code", "codes", "for", "of", "on", "with", "and", "to",
        "associated", "linked", "placed", "belongs", "belong", "from", "these",
        "sales", "order", "orders", "id", "ids", "number", "numbers", "status",
        "pending", "list", "all", "then", "this", "other",
    }


def _exact_read_terms(question: str, ids: tuple[str, ...]) -> set[str]:
    """Remove only complete identifiers and neutral request words for exact reads."""
    for identifier in ids:
        question = re.sub(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", " ", question)
    return set(re.findall(r"[\w-]+|[^\s,.?]", question.casefold())) - {
        "give", "me", "please", "find", "show", "tell", "get", "the", "of", "for", "and", "what", "is", "are"
    }


def independent_party_and_stock(question: str, entities: Entities) -> bool:
    """Only authorize automatic binding for a fully described, bounded pair of reads."""
    # Reuse the verified customer relationship for an independent stock lookup.
    # Unknown qualifiers or an implicit part relationship require deeper analysis.
    combined = False
    if entities.orders and entities.parts:
        terms = _exact_read_terms(question, entities.orders + entities.parts)
        if (
            terms & {"customer", "client"}
            and terms & {"stock", "inventory"}
            and terms <= {"customer", "client", "its", "their", "s", "'", "contact", "details",
                          "identify", "then", "check", "stock", "inventory", "sales", "order", "part", "sku"}
        ):
            combined = not any((entities.customers, entities.suppliers, entities.production_orders,
                                entities.shipments, entities.po_refs, entities.dates, entities.invalid_dates))
    return combined and 2 * len(entities.orders) + len(entities.parts) <= MAX_READ_TASKS


def recognized_intents(question: str, entities: Entities | None = None) -> tuple[IntentSpec, ...]:
    """Extract structured read goals even when an identifier needs an upstream reference."""
    entities = entities or extract(question)
    lower = question.casefold()
    intents = []

    combined = independent_party_and_stock(question, entities)
    if combined or order_customer_read(question, entities):
        for order_id in entities.orders:
            key = {"order_id": order_id}
            intents.append(IntentSpec(
                "lookup", "orders", "record", key, {}, ("customer_code", "status"),
                "get_order_status", key,
            ))
        from .domain_catalog import executable_edges

        customer, = executable_edges("sales_orders", "customers")
        orders, = executable_edges("customers", "sales_orders")
        for source in range(1, len(entities.orders) + 1):
            intents.append(IntentSpec(
                "lookup", "customers", "record", {}, {}, ("code", "name", "email", "active"),
                customer.target_tool, {customer.target_arg: {"$ref": f"{source}.data.{customer.source_key_field}"}},
                dependencies=(source,),
            ))
            if re.search(r"\bpending\b", lower):
                order_args = {
                    orders.target_arg: {"$ref": f"{source}.data.{customer.source_key_field}"},
                    "status": "pending",
                }
                order_filters = {"status": "pending"}
                if re.search(r"\bother\b", lower):
                    order_args["exclude_order_id"] = entities.orders[source - 1]
                    order_filters["exclude_order_id"] = entities.orders[source - 1]
                intents.append(IntentSpec(
                    "list", "orders", "collection", {}, order_filters, ("id", "status"),
                    orders.target_tool, order_args,
                    dependencies=(source,),
                ))
            elif re.search(r"\bother\s+orders?\b", lower):
                order_args = {
                    orders.target_arg: {"$ref": f"{source}.data.{customer.source_key_field}"},
                    "exclude_order_id": entities.orders[source - 1],
                }
                intents.append(IntentSpec(
                    "list", "orders", "collection", {}, {"exclude_order_id": entities.orders[source - 1]}, ("id", "status"),
                    orders.target_tool, order_args,
                    dependencies=(source,),
                ))
        if combined:
            for part in entities.parts:
                key = {"part_code": part}
                intents.append(IntentSpec(
                    "lookup", "inventory", "record", key, {}, ("on_hand", "reserved", "available"),
                    "check_inventory", key,
                ))
        return tuple(intents)

    customer_order_inventory = bool(
        entities.customers
        and re.search(r"\borders?\b", lower)
        and re.search(r"\b(?:inventory|stock|available)\b", lower)
        and re.search(r"\b(?:sufficien\w*|enough|fulfil\w*|fulfill\w*)\b", lower)
    )
    if customer_order_inventory:
        source_id = len(intents) + 1
        status = _status_filter("orders", interpret(question)[0].casefold())
        arguments = {"customer_code": entities.customers[0]}
        if status:
            arguments["status"] = status
        intents.append(IntentSpec(
            operation="list", entity="orders", scope="collection",
            identifiers={"customer_code": entities.customers[0]},
            filters={"status": status} if status else {},
            requested_output=("id", "status"),
            tool="get_customer_orders", arguments=arguments,
        ))
        intents.append(IntentSpec(
            operation="assess", entity="order_inventory", scope="dependent_collection",
            identifiers={}, filters={"assessment_scope": "single_order_current_snapshot"},
            requested_output=("order_id", "sufficient", "lines"),
            tool="check_order_inventory_sufficiency",
            arguments={"order_id": {"$item": "id"}},
            dependencies=(source_id,),
            foreach={"collection": {"$ref": f"{source_id}.data"}, "max_items": 32},
        ))
        if re.search(r"\b(?:delivery\s+dates?|eta|arrival)\b", lower):
            intents.append(IntentSpec(
                operation="lookup", entity="orders", scope="dependent_collection",
                identifiers={}, filters={},
                requested_output=("requested_date", "expected_date", "delivered_date"),
                tool="get_delivery_date",
                arguments={"order_id": {"$item": "id"}},
                dependencies=(source_id,),
                foreach={"collection": {"$ref": f"{source_id}.data"}, "max_items": 32},
            ))
        if re.search(r"\b(?:order\s+lines?|line\s+items?|lines?)\b", lower):
            intents.append(IntentSpec(
                operation="list", entity="sales_order_lines", scope="dependent_collection",
                identifiers={}, filters={},
                requested_output=("part_code", "quantity", "shipped"),
                tool="get_order_lines",
                arguments={"order_id": {"$item": "id"}},
                dependencies=(source_id,),
                foreach={"collection": {"$ref": f"{source_id}.data"}, "max_items": 32},
            ))
        return tuple(intents)

    status_question = bool(
        re.search(r"\b(?:status|state)\b", lower)
        or re.search(r"\bwhere(?:'s| is)\s+(?:my|our|the)\s+(?:sales\s+)?orders?\b", lower)
        or re.search(
            r"\b(?:whether|if|has|have|is|are|was|were|been)\b.{0,80}"
            r"\b(?:completed|complete|fulfilled|cancelled|canceled|open|pending|reserved|delayed|delivered)\b",
            lower,
        )
    )
    _, concepts = interpret(question)
    if status_question and (not concepts & {"dispatch", "fulfilment"} or re.search(r"\border status\b", lower)):
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="lookup", entity="orders", scope="record",
                identifiers={"order_id": order_id}, filters={},
                requested_output=("status",), tool="get_order_status",
                arguments={"order_id": order_id},
            ))
    elif entities.orders and re.search(r"\b(?:customer|client)\b", lower):
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="lookup", entity="orders", scope="record",
                identifiers={"order_id": order_id}, filters={},
                requested_output=("customer_code",), tool="get_order_status",
                arguments={"order_id": order_id},
            ))
    if re.search(r"\b(?:delivery|deliver(?:ed|ing)?|eta|arrival)\b", lower):
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="lookup", entity="orders", scope="record",
                identifiers={"order_id": order_id}, filters={},
                requested_output=("requested_date", "expected_date", "delivered_date"),
                tool="get_delivery_date", arguments={"order_id": order_id},
            ))
    if re.search(r"\b(?:stock|inventory|available|availability|balance|usable|on.hand)\b", lower) or re.search(r"\b(?:can|could|do|does) we (?:use|allocate)\b", lower):
        for part_code in entities.parts:
            intents.append(IntentSpec(
                operation="lookup", entity="inventory", scope="record",
                identifiers={"part_code": part_code}, filters={},
                requested_output=("on_hand", "reserved", "available"),
                tool="check_inventory", arguments={"part_code": part_code},
            ))
    if re.search(r"\b(?:contact|details?|email|name)\b", lower) or (
        re.search(r"\bcustomer\b", lower)
        and not re.search(r"\b(?:orders?|inventory|stock|availability)\b", lower)
    ):
        for customer_code in entities.customers:
            intents.append(IntentSpec(
                operation="lookup", entity="customers", scope="record",
                identifiers={"customer_code": customer_code}, filters={},
                requested_output=("name", "email", "active"), tool="get_customer",
                arguments={"customer_code": customer_code},
            ))
    if concepts & {"fulfilment", "dispatch"} and not entities.customers and not re.search(
        r"\b(?:compare|risk|versus|sufficien\w*)\b", lower
    ):
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="lookup", entity="orders", scope="record",
                identifiers={"order_id":order_id}, filters={}, requested_output=("shipped","outstanding"),
                tool="check_order_fulfilment", arguments={"order_id":order_id},
            ))
    if re.search(r"\b(?:track|tracking|shipment status|shipment)\b", lower):
        for shipment_id in entities.shipments:
            intents.append(IntentSpec(
                operation="lookup", entity="shipments", scope="record",
                identifiers={"shipment_id": shipment_id}, filters={},
                requested_output=("status", "tracking_code"), tool="get_shipment_status",
                arguments={"shipment_id": shipment_id},
            ))
    if re.search(r"\b(?:supplier|vendor)\b", lower):
        for supplier_code in entities.suppliers:
            intents.append(IntentSpec(
                operation="lookup", entity="suppliers", scope="record",
                identifiers={"supplier_code": supplier_code}, filters={},
                requested_output=("name", "email"), tool="get_supplier_details",
                arguments={"supplier_code": supplier_code},
            ))
    if (
        re.search(r"\b(?:part|sku|item)\b", lower)
        and re.search(r"\b(?:look\s*up|details?|info|information|price|supplier|category|lead|show|get|find)\b", lower)
        and not re.search(r"\b(?:stock|inventory|available|availability|balance|usable|on.hand)\b", lower)
    ):
        for part_code in entities.parts:
            intents.append(IntentSpec(
                operation="lookup", entity="parts", scope="record",
                identifiers={"part_code": part_code}, filters={},
                requested_output=("code", "name", "category", "unit_price"),
                tool="get_part", arguments={"part_code": part_code},
            ))
    order_line_requested = bool(
        re.search(
            r"\b(?:parts?|line items?|items?)\s+(?:required|needed|on|in|for)\b|"
            r"\b(?:required|needed)\s+parts?\b|"
            r"\border\s+lines?\b|"
            r"\bline\s+items?\b|"
            r"\blines?\s+(?:for|on|of|in)\b|"
            r"\band\s+lines?\b",
            lower,
        )
    )
    lines_by_order = {}
    if order_line_requested:
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="list", entity="orders", scope="record",
                identifiers={"order_id": order_id}, filters={},
                requested_output=("part_code", "quantity", "shipped"),
                tool="get_order_lines", arguments={"order_id": order_id},
            ))
            lines_by_order[order_id] = len(intents)
    inventory_sufficiency_requested = bool(
        re.search(
            r"\b(?:available inventory|inventory|stock)\b.{0,50}\b(?:sufficien\w*|enough)\b|"
            r"\b(?:sufficien\w*|enough)\b.{0,50}\b(?:available inventory|inventory|stock)\b",
            lower,
        )
    )
    if entities.orders and re.search(r"\bshortages?\b", lower):
        inventory_sufficiency_requested = True
    if order_line_requested and inventory_sufficiency_requested:
        intents = [intent for intent in intents if intent.tool != "get_order_lines"]
        for order_id in entities.orders:
            intents.append(IntentSpec(
                operation="assess", entity="order_inventory", scope="record",
                identifiers={"order_id": order_id}, filters={"inventory_basis": "current"},
                requested_output=(
                    "part_code", "ordered", "shipped", "outstanding",
                    "reserved_for_order", "available", "shortage", "sufficient",
                ),
                tool="check_order_inventory_sufficiency",
                arguments={"order_id": order_id},
            ))
        lines_by_order.clear()
    elif inventory_sufficiency_requested:
        for order_id in entities.orders:
            if order_id in lines_by_order:
                intents.append(IntentSpec(
                    operation="compare", entity="inventory", scope="dependent_collection",
                    identifiers={},
                    filters={
                        "fan_out_source": "get_order_lines",
                        "part_code_from": "part_code",
                        "quantity_from": "quantity",
                    },
                    requested_output=("part_code", "available", "enough"),
                    tool="check_part_availability", arguments={},
                    dependencies=(lines_by_order[order_id],),
                ))
            else:
                intents.append(IntentSpec(
                    operation="assess", entity="order_inventory", scope="record",
                    identifiers={"order_id": order_id}, filters={"inventory_basis": "current"},
                    requested_output=(
                        "part_code", "ordered", "shipped", "outstanding",
                        "reserved_for_order", "available", "shortage", "sufficient",
                    ),
                    tool="check_order_inventory_sufficiency",
                    arguments={"order_id": order_id},
                ))
    if entities.orders and not entities.customers and re.search(r"\b(?:customer|client)\b", lower):
        source_id = next(
            (index for index, spec in enumerate(intents, start=1)
             if spec.entity == "orders" and spec.identifiers.get("order_id") == entities.orders[0]),
            None,
        )
        if source_id is not None:
            intents.append(IntentSpec(
                operation="lookup", entity="customers", scope="record",
                identifiers={}, filters={}, requested_output=("name", "email", "active"),
                tool="get_customer", arguments={}, dependencies=(source_id,),
            ))
    if re.search(
        r"\b(?:compare|versus|\bvs\b|then|associated|who (?:supplies|placed)|supplier for|customer of)\b",
        lower,
    ):
        # Retain the discovered intent objects for tracing, but mark a contextual
        # dependency when present; route choice is made by deterministic_intents.
        return tuple(intents)
    return tuple(intents)


def deterministic_intents(question: str, entities: Entities | None = None) -> tuple[IntentSpec, ...]:
    """Select complete exact reads and typed order-to-customer joins.

    Also accepts collection-fanout plans where every dependency is a fully
    static foreach reference (the downstream tool and argument mapping are
    known at compile time, not resolved from a runtime value).
    """
    entities = entities or extract(question)
    lower = question.casefold()
    intents = recognized_intents(question, entities)
    if order_customer_read(question, entities):
        return intents

    # Exact comparisons are independent only when every measure applies to every ID.
    terms = _exact_read_terms(question, entities.orders)
    if (
        1 < len(entities.orders) <= MAX_READ_TASKS
        and terms & {"compare", "versus", "vs"}
        and terms <= {"compare", "versus", "vs", "with", "sales", "order", "orders", "status", "state",
                      "inventory", "stock", "shortage", "shortages", "delivery", "expected", "dates", "date", "eta"}
        and (not terms & {"stock", "inventory"} or terms & {"shortage", "shortages"})
        and (not terms & {"expected", "date", "dates"} or terms & {"delivery", "eta"})
    ):
        tools = set()
        if terms & {"status", "state"}:
            tools.add("get_order_status")
        if terms & {"delivery", "eta"}:
            tools.add("get_delivery_date")
        if terms & {"shortages", "shortage"}:
            tools.add("check_order_inventory_sufficiency")
        pairs = {(i.tool, i.arguments.get("order_id")) for i in intents}
        if tools and len(intents) <= MAX_READ_TASKS and pairs == {
            (tool, oid) for tool in tools for oid in entities.orders
        }:
            return intents

    # The source tool returns the entire customer collection. It has no
    # paging, sorting, date or exclusion arguments.
    if any(i.foreach for i in intents) and (
        entities.dates or len(status_expectations(question).get("orders", ())) > 1
        or re.search(r"\b(page|offset|limit|first|last|top|bottom|sort|except|excluding|not|only the|skip)\b", interpret(question)[0], re.IGNORECASE)
    ):
        return ()

    def _is_static(intent: IntentSpec, index: int) -> bool:
        if not intent.foreach:
            return bool(intent.arguments) and not intent.dependencies
        if len(intent.dependencies) != 1:
            return False
        source = intent.dependencies[0]
        return (
            0 < source < index
            and intent.foreach.get("collection") == {"$ref": f"{source}.data"}
            and any(isinstance(v, dict) and "$item" in v for v in intent.arguments.values())
        )

    single_exact_lookup = (
        len(intents) == 1
        and intents[0].tool in {
            "check_order_inventory_sufficiency",
            "get_supplier_details",
            "get_part",
            "get_shipment_status",
        }
        and (
            intents[0].tool == "check_order_inventory_sufficiency"
            or (
                bool(intents[0].arguments)
                and not intents[0].dependencies
                and not intents[0].foreach
                and not (
                    intents[0].tool == "get_supplier_details"
                    and re.search(r"\bdetails?\b", lower)
                )
                and not re.search(
                    r"\b(?:or|not|except|excluding|compare|versus|vs|top|bottom|average|avg|sum|count|group|pending|delayed|fulfilled|cancelled|partial|overdue|out\s+of\s+stock|stock|inventory|available|quantity|units?|price|email|phone|orders?|lines?|fulfilment|delivery|date)\b",
                    lower,
                )
            )
        )
    )
    if (
        len(intents) < 2
        and not single_exact_lookup
    ) or any(not _is_static(intent, index) for index, intent in enumerate(intents, 1)) or re.search(
        r"\b(?:compare|versus|\bvs\b|then|associated|who (?:supplies|placed)|supplier for|customer of)\b",
        lower,
    ):
        return ()
    intent_domains = {
        "order_id": "orders",
        "part_code": "parts",
        "customer_code": "customers",
        "shipment_id": "shipments",
        "supplier_code": "suppliers",
    }
    all_ids = {
        *(('orders', value) for value in entities.orders),
        *(('parts', value) for value in entities.parts),
        *(('customers', value) for value in entities.customers),
        *(('shipments', value) for value in entities.shipments),
        *(('suppliers', value) for value in entities.suppliers),
        *(('purchase_orders', value) for value in entities.po_refs),
        *(('production_orders', value) for value in entities.production_orders),
    }
    # Collection fanout intents have no literal identifier (the order IDs come
    # from the upstream collection at runtime).  Skip the identifier coverage
    # check for them — coverage is guaranteed by the source intent.
    static_intents = [i for i in intents if not i.foreach]
    static_covered = {
        (intent_domains[kind], identifier)
        for intent in static_intents
        for kind, identifier in intent.identifiers.items()
    }
    if all_ids != static_covered:
        return ()
    return intents


def _normalize_entity_typos(text: str) -> str:
    """Correct close typos on reviewed entity nouns without touching identifiers."""
    from difflib import get_close_matches

    targets = (
        "production", "warehouse", "warehouses", "inventory",
        "shipment", "shipments", "supplier", "suppliers",
        "customer", "customers", "purchase", "products", "product",
    )
    safe_words = frozenset(
        {
            "customer", "customers", "supplier", "suppliers", "shipment", "shipments",
            "warehouse", "warehouses", "production", "product", "products", "produce",
            "produces", "produced", "producing", "purchase", "purchased", "purchasing",
            "shipping", "shipped", "inventory", "supplies", "supplied", "supplying",
            "delivered", "delivery", "deliveries", "delivering", "ordering", "ordered",
            "consumer", "consumers", "customs", "tracking", "category", "quantity",
        }
    )

    def fix_word(match):
        word = match.group(0)
        low = word.casefold()
        if len(low) < 7 or low in safe_words or not low.isalpha():
            return word
        hit = get_close_matches(low, targets, n=1, cutoff=0.82)
        return hit[0] if hit else word

    return re.sub(r"\b[A-Za-z]{7,}\b", fix_word, text)


def _relational_warehouse_or_production_route(question: str, entities: Entities) -> Route | None:
    """Catalog-driven interpreter for relational filters, distincts, and groupings.

    Resolves source entity, authorized attributes, predicates, grouping,
    aggregations, sorting, and pagination from RELATIONAL_CATALOG metadata
    instead of matching complete sentences. Preserves single-location
    unsupported guards for multi-warehouse stock allocation/comparison and
    non-WH-01 stock lookups.
    """
    from .relational_query import RELATIONAL_CATALOG

    text = _normalize_entity_typos(question.strip())
    lower = text.casefold()
    if explicit_transaction_request(question) or entities.invalid_dates:
        return None

    # Helper: parse optional limit/offset pagination and count/list intent
    counting = bool(re.search(r"\b(?:count|how\s+many|number\s+of|total(?:\s+number)?)\b", lower))
    page_size_m = re.search(r"\b(?:top|first|limit(?:ed\s+to)?)\s+(\d{1,3})\b", lower)
    page_num_m = re.search(r"\bpage\s+(\d{1,5})\b", lower)
    limit_val = int(page_size_m.group(1)) if page_size_m else 50
    limit_val = max(1, min(200, limit_val))
    offset_val = (int(page_num_m.group(1)) - 1) * limit_val if page_num_m and int(page_num_m.group(1)) > 0 else 0
    descending = bool(re.search(r"\b(?:desc(?:ending)?|highest|most|newest|latest|largest)\b", lower))

    # 1. Explicit warehouse code filter on a business entity (MUST precede bare
    #    'unique warehouse codes' so 'List orders with warehouse code WH-01'
    #    never drops sales_orders or WH-01!).
    wh_match = re.search(r"\b(WH-\d+)\b", text, re.IGNORECASE)
    if wh_match and not re.search(r"\b(?:stock|inventory|available|on[ -]hand)\b", lower):
        wh_code = wh_match.group(1).upper()
        # Resolve target entity from catalog aliases (excluding warehouses itself)
        target_entity = None
        if re.search(r"\bpurchase\s+orders?\b", lower):
            target_entity = "purchase_orders"
        elif re.search(r"\b(?:sales\s+)?orders?\b", lower) and not re.search(PRODUCTION_ORDER_PATTERN, lower):
            target_entity = "sales_orders"
        elif re.search(r"\breservations?\b", lower):
            target_entity = "inventory_reservations"
        if target_entity and "warehouse_code" in RELATIONAL_CATALOG[target_entity].columns:
            pred: dict = {
                "entity": target_entity,
                "field": "warehouse_code",
                "operator": "eq",
                "value": wh_code,
            }
            # Preserve optional status filter (AND-combined with warehouse_code)
            status_entity = "orders" if target_entity == "sales_orders" else target_entity
            status_val = _status_filter(status_entity, lower) if target_entity in {"sales_orders", "purchase_orders"} else None
            where_clause: dict = pred
            if status_val:
                status_pred = (
                    {"entity": target_entity, "field": "status", "operator": "in", "value": ["open", "reserved"]}
                    if target_entity == "sales_orders" and status_val == "pending"
                    else {"entity": target_entity, "field": "status", "operator": "eq", "value": status_val}
                )
                where_clause = {"logic": "and", "items": [pred, status_pred]}
            if counting:
                payload: dict = {
                    "source_entity": target_entity,
                    "metrics": [{"function": "count", "entity": target_entity, "alias": "count"}],
                    "where": where_clause,
                }
                return Route(
                    "direct", "query_relational", payload,
                    reason="relational_count_for_warehouse",
                    intent="count", operation="count",
                    entity="orders" if target_entity == "sales_orders" else target_entity,
                    scope="collection", entities=entities,
                )
            sort_field = (
                f"{target_entity}.requested_date"
                if target_entity == "sales_orders" and re.search(r"\b(?:sort|order)(?:ed)?\s+by\s+date\b|\bnewest\b|\blatest\b|\boldest\b", lower)
                else f"{target_entity}.status"
                if re.search(r"\b(?:sort|order)(?:ed)?\s+by\s+status\b", lower)
                else f"{target_entity}.id"
            )
            payload = {
                "source_entity": target_entity,
                "where": where_clause,
                "order_by": [{"target": sort_field, "descending": descending}],
                "limit": limit_val,
                "offset": offset_val,
            }
            return Route(
                "direct", "query_relational", payload,
                reason="relational_orders_for_warehouse",
                intent="listing", operation="list",
                entity="orders" if target_entity == "sales_orders" else target_entity,
                scope="collection", entities=entities,
            )

    # 2. Ambiguous numeric warehouse references like "warehouse 1" — never guess WH-01
    if re.search(r"\bwarehouse\s+\d+\b", lower) and not wh_match:
        return Route(
            "clarify",
            reason="ambiguous_warehouse_code",
            intent="clarification",
            operation="clarify",
            entity="warehouses",
            entities=entities,
        )

    from .relational_query import compile_semantic_relational

    semantic = compile_semantic_relational(question)
    if semantic is not None:
        rel_query, rel_reason = semantic
        return Route(
            "direct",
            "query_relational",
            rel_query.model_dump(mode="json", exclude_none=True),
            reason=rel_reason,
            intent="aggregate" if rel_query.metrics else "listing",
            operation="aggregate" if rel_query.metrics else "list",
            entity="orders" if rel_query.source_entity == "sales_orders" else rel_query.source_entity,
            scope="collection",
            entities=entities,
        )

    # 3. Generalized GROUP BY aggregation directly from RELATIONAL_CATALOG
    #    Handles ANY entity + authorized group column (status, warehouse_code,
    #    category, supplier_code, customer_code, active, part_code, product).
    group_m = re.search(
        r"\b(?:grouped?\s+by|broken\s+down\s+by|breakdown\s+by|per|by)\s+"
        r"(status|warehouse(?:\s+code)?|category|supplier(?:\s+code)?|customer(?:\s+code)?|active(?:\s+status)?|part(?:\s+code)?|product)\b",
        lower,
    )
    if (
        group_m
        and not entities.orders
        and not entities.customers
        and not entities.parts
        and not entities.shipments
        and not entities.suppliers
        and not entities.po_refs
        and not re.search(r"\b(?:unfulfilled|outstanding)\s+(?:order\s+)?value\b", lower)
        and re.search(r"\b(?:count|how\s+many|number\s+of|total|sum|avg|average|min|max|group(?:ed)?|breakdown)\b", lower)
    ):
        raw_grp = group_m.group(1)
        col_map = {
            "status": "status",
            "warehouse": "warehouse_code",
            "warehouse code": "warehouse_code",
            "category": "category",
            "supplier": "supplier_code",
            "supplier code": "supplier_code",
            "customer": "customer_code",
            "customer code": "customer_code",
            "active": "active",
            "active status": "active",
            "part": "part_code",
            "part code": "part_code",
            "product": "product",
        }
        grp_col = col_map[raw_grp]
        src_entity = (
            "production_orders" if re.search(PRODUCTION_ORDER_PATTERN, lower)
            else "purchase_orders" if re.search(r"\bpurchase\s+orders?\b", lower)
            else "shipments" if re.search(r"\bshipments?\b", lower)
            else "inventory" if re.search(r"\binventory\b", lower)
            else "parts" if re.search(r"\b(?:parts?|skus?)\b", lower)
            else "sales_orders" if re.search(r"\b(?:sales\s+)?orders?\b", lower)
            else "customers" if re.search(r"\b(?:customers?|clients?)\b", lower)
            else "suppliers" if re.search(r"\b(?:suppliers?|vendors?)\b", lower)
            else None
        )
        # Keep existing aggregate_business_records path for simple status/active/category
        # counts where Phase 7/FA tests assert exact tool name.
        if (
            src_entity
            and grp_col in RELATIONAL_CATALOG[src_entity].columns
            and (
                grp_col == "warehouse_code"
                or src_entity in {"production_orders", "parts"}
                or re.search(r"\b(?:average|avg|min|max|minimum|maximum|having|more\s+than|at\s+least|over|greater\s+than)\b", lower)
            )
        ):
            # Support optional HAVING on group count (e.g. "with more than 5 orders")
            agg_func = "count"
            metric_field = None
            metric_alias = "count"
            if src_entity == "inventory" and grp_col == "warehouse_code":
                metric_alias = "record_count"
            elif src_entity == "sales_orders" and grp_col == "warehouse_code":
                metric_alias = "order_count"
            if re.search(r"\b(?:avg|average)\b", lower) and src_entity == "parts":
                agg_func, metric_field, metric_alias = "avg", "unit_price", "avg_unit_price"
            elif re.search(r"\b(?:min|minimum)\b", lower) and src_entity == "parts":
                agg_func, metric_field, metric_alias = "min", "unit_price", "min_unit_price"
            elif re.search(r"\b(?:max|maximum)\b", lower) and src_entity == "parts":
                agg_func, metric_field, metric_alias = "max", "unit_price", "max_unit_price"
            elif re.search(r"\bsum\b", lower) and src_entity == "inventory":
                agg_func = "sum"
                metric_field = (
                    "available" if "available" in lower
                    else "reserved" if "reserved" in lower
                    else "on_hand"
                )
                metric_alias = f"sum_{metric_field}"
            metric_spec: dict = {"function": agg_func, "entity": src_entity, "alias": metric_alias}
            if metric_field:
                metric_spec["field"] = metric_field
            payload = {
                "source_entity": src_entity,
                "metrics": [metric_spec],
                "group_by": [{"entity": src_entity, "field": grp_col, "alias": grp_col}],
                "order_by": [{"target": metric_alias if descending else grp_col, "descending": descending}],
                "limit": limit_val,
                "offset": offset_val,
            }
            having_m = re.search(
                r"\b(?:having|with\s+count|more\s+than|greater\s+than|at\s+least|over|above)\s+(\d+)\b",
                lower,
            )
            if having_m and agg_func == "count":
                op = "gte" if "at least" in having_m.group(0) else "gt"
                payload["having"] = [{"metric_alias": metric_alias, "operator": op, "value": int(having_m.group(1))}]
            reason_map = {
                ("production_orders", "status"): "relational_production_status_count",
                ("inventory", "warehouse_code"): "relational_inventory_by_warehouse",
                ("sales_orders", "warehouse_code"): "relational_orders_by_warehouse",
            }
            return Route(
                "direct", "query_relational", payload,
                reason=reason_map.get((src_entity, grp_col), "relational_grouped_aggregate"),
                intent="aggregate", operation="aggregate",
                entity="orders" if src_entity == "sales_orders" else src_entity,
                scope="collection", entities=entities,
            )

    # 4. Generalized DISTINCT attribute listing (only when NO entity filter value is set)
    if re.search(r"\b(?:unique|distinct)\b", lower) and not wh_match and not entities.orders and not entities.customers and not entities.parts:
        distinct_specs = (
            ("warehouses", "code", "warehouse_code", r"\bwarehouses?\b", r"\bcodes?\b"),
            ("parts", "category", "category", r"\b(?:parts?|skus?)\b", r"\bcategor(?:y|ies)\b"),
            ("sales_orders", "status", "status", r"\b(?:sales\s+)?orders?\b", r"\bstatus(?:es)?\b"),
            ("purchase_orders", "status", "status", r"\bpurchase\s+orders?\b", r"\bstatus(?:es)?\b"),
            ("shipments", "status", "status", r"\bshipments?\b", r"\bstatus(?:es)?\b"),
            ("production_orders", "status", "status", PRODUCTION_ORDER_PATTERN, r"\bstatus(?:es)?\b"),
        )
        for src_entity, field_name, alias, ent_re, col_re in distinct_specs:
            if re.search(ent_re, lower) and re.search(col_re, lower):
                return Route(
                    "direct",
                    "query_relational",
                    {
                        "source_entity": src_entity,
                        "select": [{"entity": src_entity, "field": field_name, "alias": alias}],
                        "distinct": True,
                        "order_by": [{"target": alias, "descending": descending}],
                        "limit": limit_val,
                        "offset": offset_val,
                    },
                    reason="relational_unique_warehouse_codes" if src_entity == "warehouses" else "relational_distinct_values",
                    intent="listing", operation="list",
                    entity="orders" if src_entity == "sales_orders" else src_entity,
                    scope="collection", entities=entities,
                )

    return None


def _route(question: str) -> Route:
    text = _normalize_entity_typos(question.strip())
    entities = extract(text)
    if not text:
        return Route("clarify", reason="empty_request", entities=entities)
    if entities.invalid_dates:
        return Route("clarify", reason="invalid_calendar_date", intent="date_filter", entities=entities)
    lower = text.lower()
    intent_words = re.findall(
        r"\b(stock|inventory|status|delivery|ship|customer|contact|details?|fulfilment|orders?)\b",
        lower,
    )
    explicit_mutation = explicit_transaction_request(text)
    if explicit_mutation:
        return Route(
            "workflow",
            reason="transaction_requires_fixed_approval_flow",
            intent="transaction",
            entities=entities,
        )
    rel_route = _relational_warehouse_or_production_route(text, entities)
    if rel_route is not None:
        return rel_route
    if re.search(r"\b(?:warehouses?|locations?|WH-\d+)\b", text, re.IGNORECASE):
        return Route(
            "unsupported",
            reason="single_default_inventory_location",
            intent="unsupported_location_request",
            entities=entities,
        )
    production_request = bool(re.search(PRODUCTION_ORDER_PATTERN, lower))
    if production_request:
        cross_entity = bool(
            entities.orders
            or entities.customers
            or re.search(r"\b(?:sales|customer|shipment|supplier|compare|relationship|associated)\b", lower)
        )
        if cross_entity:
            return Route(
                "planner",
                reason="complex_production_analysis",
                intent="multi_step_read",
                entities=entities,
            )
        if entities.production_orders:
            if len(entities.production_orders) == 1:
                return Route(
                    "direct",
                    "search_production_orders",
                    {"query": entities.production_orders[0]},
                    reason="exact_production_order_search",
                    intent="lookup",
                    entities=entities,
                )
            return Route(
                "planner",
                reason="multiple_production_order_ids",
                intent="multi_step_read",
                entities=entities,
            )
        status = _status_filter("production_orders", lower)
        delayed = bool(re.search(r"\bdelayed\b", lower))
        production_filters = {"delayed_only": delayed}
        if status:
            production_filters["status"] = status
        if entities.dates:
            date_values = entities.dates
            if len(date_values) > 2:
                return Route("clarify", reason="too_many_date_bounds", intent="date_filter", entities=entities)
            if len(date_values) > 1 and date_values[0] > date_values[1]:
                return Route("clarify", reason="date_range_reversed", intent="date_filter", entities=entities)
            if len(date_values) > 1 and not re.search(r"\b(?:between|from)\b", lower):
                return Route("clarify", reason="date_range_ambiguous", intent="date_filter", entities=entities)
            lower_range = "start_date_from" if re.search(r"\b(?:started|start date)\b", lower) else "due_date_from"
            upper_range = lower_range.replace("_from", "_to")
            if len(date_values) > 1:
                production_filters[lower_range], production_filters[upper_range] = date_values[:2]
            elif re.search(r"\b(?:after|since|from)\b", lower):
                production_filters[lower_range] = date_values[0]
            elif re.search(r"\b(?:before|until|through)\b", lower):
                production_filters[upper_range] = date_values[0]
            else:
                production_filters[lower_range] = production_filters[upper_range] = date_values[0]
        production_numeric_pattern = (
            r"\b(planned quantity|completed quantity|planned|completed)\b\s*(?:is\s*)?(at least|no less than|>=|at most|no more than|<=|under|less than|<|over|more than|>|exactly|equals?)\s*(\d+(?:\.\d{1,3})?)"
        )
        production_numeric_matches = list(re.finditer(production_numeric_pattern, lower))
        production_numeric_cues = re.findall(
            r"\b(?:between|at least|no less than|at most|no more than|under|less than|over|more than|exactly|equals?)\b|(?:>=|<=|(?<![A-Za-z])[<>](?![A-Za-z]))",
            lower,
        )
        if len(production_numeric_matches) > 1 or len(production_numeric_cues) > len(production_numeric_matches):
            return Route("planner", reason="numeric_conditions_not_fully_representable", intent="multi_step_read", entities=entities)
        numeric = production_numeric_matches[0] if production_numeric_matches else None
        if numeric:
            field_phrase, operator_phrase, number = numeric.groups()
            operator = (
                "gte" if operator_phrase in {"at least", "no less than", ">="}
                else "lte" if operator_phrase in {"at most", "no more than", "<="}
                else "lt" if operator_phrase in {"under", "less than", "<"}
                else "gt" if operator_phrase in {"over", "more than", ">"}
                else "eq"
            )
            field = "completed_quantity" if "completed" in field_phrase else "planned_quantity"
            production_filters.update(
                quantity_field=field,
                quantity_operator=operator,
                quantity_value=Decimal(number),
            )
        production_sort = "default"
        if re.search(r"\b(?:sort|order)\s+by\s+status\b", lower):
            production_sort = "status"
        elif re.search(r"\b(?:sort|order)\s+by\s+start date\b", lower):
            production_sort = "start_date"
        elif re.search(r"\b(?:sort|order)\s+by\s+(?:due date|completion date)\b", lower):
            production_sort = "expected_completion_date"
        elif re.search(r"\b(?:sort|order)\s+by\s+planned quantity\b", lower):
            production_sort = "planned_quantity"
        elif re.search(r"\b(?:sort|order)\s+by\s+completed quantity\b", lower):
            production_sort = "completed_quantity"
        production_filters["sort_by"] = production_sort
        production_filters["descending"] = bool(re.search(r"\bdescending\b", lower))
        page_size = re.search(r"\b(?:top|first|limit(?:ed to)?)\s+(\d{1,3})\b", lower)
        page_number = re.search(r"\bpage\s+(\d{1,5})\b", lower)
        requested_page_limit = int(page_size.group(1)) if page_size else 200
        if requested_page_limit < 1 or requested_page_limit > 200:
            return Route("clarify", reason="page_size_out_of_range", intent="listing", entities=entities)
        if page_number and int(page_number.group(1)) < 1:
            return Route("clarify", reason="page_number_out_of_range", intent="listing", entities=entities)
        page_limit = requested_page_limit
        page_offset = (int(page_number.group(1)) - 1) * page_limit if page_number and int(page_number.group(1)) > 0 else 0
        if page_offset > 100000:
            return Route("clarify", reason="page_offset_out_of_range", intent="listing", entities=entities)
        counting = bool(re.search(r"\b(?:how many|count|number of|total)\b", lower))
        search_match = re.search(
            r"\b(?:search|find)\s+(?:all\s+)?production orders?\s+(?:for|matching|about)\s+([^?!.]+)",
            text,
            re.IGNORECASE,
        )
        if search_match and not status and not delayed:
            return Route(
                "direct",
                "search_production_orders",
                {"query": search_match.group(1).strip()},
                reason="production_search",
                intent="search",
                entities=entities,
            )
        listing = bool(
            re.search(r"\b(?:all|list|show|display|browse|which|what are|tell me)\b", lower)
        ) or bool(status or delayed)
        if counting:
            if any(
                key in production_filters
                for key in (
                    "start_date_from", "start_date_to", "due_date_from", "due_date_to",
                    "quantity_field", "sort_by",
                )
                if key != "sort_by" or production_sort != "default"
            ):
                return Route(
                    "direct", "filter_production_orders",
                    production_filters | {"limit": 1, "offset": 0},
                    reason="filtered_production_count", intent="count",
                    entities=entities,
                )
            return Route(
                "direct",
                "count_production_orders",
                {"delayed_only": delayed, **({"status": status} if status else {})},
                reason="production_count",
                intent="count",
                entities=entities,
            )
        if listing and (status or delayed or len(production_filters) > 4):
            return Route(
                "direct",
                "filter_production_orders",
                production_filters | {"limit": page_limit, "offset": page_offset},
                reason="production_filter",
                intent="filter",
                entities=entities,
            )
        if listing:
            return Route(
                "direct",
                "list_production_orders",
                {
                    "limit": page_limit,
                    "offset": page_offset,
                    "sort_by": production_sort,
                    "descending": bool(re.search(r"\bdescending\b", lower)),
                },
                reason="production_listing",
                intent="listing",
                entities=entities,
            )
        return Route(
            "planner",
            reason="complex_production_query",
            intent="production_analysis",
            entities=entities,
        )
    intents = deterministic_intents(text, entities)
    if intents and order_customer_read(text, entities):
        if len(intents) > MAX_READ_TASKS:
            return Route("clarify", reason="too_many_order_lookups", entities=entities)
        return Route(
            "direct", reason="exact_order_customer_relationship", intent="multi_intent",
            entities=entities, operation="lookup", entity="customers",
            scope="multi_step", intents=intents,
        )
    if (
        not intents
        and len(entities.orders) == 1
        and not entities.customers
        and not entities.parts
        and not entities.shipments
        and not entities.po_refs
        and not entities.suppliers
        and interpret(text)[1] & {"dispatch", "fulfilment"}
    ):
        goals = recognized_intents(text, entities)
        if len(goals) == 1 and goals[0].tool == "check_order_fulfilment":
            return Route(
                "direct",
                goals[0].tool,
                goals[0].arguments,
                intent="dispatch" if "dispatch" in interpret(text)[1] else "fulfilment",
                entity="orders",
                entities=entities,
            )
    if intents:
        if len(intents) == 1 and intents[0].tool == "check_order_inventory_sufficiency":
            return Route(
                "direct",
                reason="registered_set_based_order_inventory_assessment",
                intent="fulfilment_assessment",
                entities=entities,
                operation="assess",
                entity="order_inventory",
                scope="record",
                intents=intents,
            )
        return Route(
            "direct",
            reason="all_independent_exact_read_intents_are_registered",
            intent="multi_intent",
            entities=entities,
            operation="multi_intent",
            entity="multi_entity",
            scope="multi_step",
            intents=intents,
        )
    collection_route = _collection_route(text, entities)
    if collection_route is not None:
        return collection_route
    ids = sum(
        map(
            len,
            (
                entities.parts,
                entities.customers,
                entities.orders,
                entities.po_refs,
                entities.production_orders,
                entities.suppliers,
                entities.shipments,
            ),
        )
    )
    customer_fulfilment = (
        len(entities.customers) == 1
        and re.search(r"\borders?\b", lower)
        and re.search(r"\bfulfil(?:l)?ment\b", lower)
    )
    if ids == 1 and entities.orders and set(intent_words) <= {"delivery","order","orders"}:
        from .domain_catalog import projected_fields
        if projected_fields("get_delivery_date",text) and not entities.dates:
            return Route("direct","get_delivery_date",{"order_id":entities.orders[0]},intent="delivery",entities=entities)
    if ids == 1 and entities.customers:
        terms = _exact_read_terms(text, entities.customers)
        if terms <= {"customer", "client", "details", "information", "contact", "name", "email"} and terms & {"details", "information", "contact", "name", "email"}:
            return Route("direct", "get_customer", {"customer_code": entities.customers[0]},
                         intent="customer", entities=entities)
    if ids > 1 or (len(set(intent_words)) > 1 and not customer_fulfilment):
        return Route(
            "planner",
            reason="multiple_identifiers_or_intents",
            intent="multi_intent",
            entities=entities,
        )
    if customer_fulfilment:
        status = "pending" if "pending" in lower else None
        return Route(
            "direct",
            "get_customer_order_fulfilment",
            {"customer_code": entities.customers[0], "status": status},
            intent="multi_step_read",
            entities=entities,
        )
    if (
        re.search(r"\b(bearing|pump|seal|motor|valve|sensor)\s+\d{3,8}\b", lower)
        and not entities.parts
    ):
        return Route(
            "clarify",
            reason="part_suffix_required",
            intent="inventory",
            entities=entities,
        )
    listing = bool(re.search(r"\b(all|list|show|display|browse)\b", lower))
    counting = bool(re.search(r"\b(how many|count|number of)\b", lower))
    if (listing or counting) and re.search(r"\bcustomers?\b", lower):
        return Route(
            "direct",
            "list_business_records",
            {"entity": "customers", "limit": 200, "offset": 0},
            intent="count" if counting else "listing",
            entities=entities,
        )
    if (listing or counting) and re.search(
        r"\b(pending orders?|pending sales orders?)\b", lower
    ):
        return Route(
            "direct",
            "list_business_records",
            {"entity": "orders", "status": "pending", "limit": 200, "offset": 0},
            intent="listing",
            entities=entities,
        )
    if re.search(r"\b(out of stock|stockout|zero stock)\b", lower):
        return Route(
            "direct",
            "list_business_records",
            {"entity": "inventory", "out_of_stock": True, "limit": 200, "offset": 0},
            intent="filter",
            entities=entities,
        )
    if listing and re.search(r"\b(delayed shipments?)\b", lower):
        return Route(
            "direct",
            "list_business_records",
            {"entity": "shipments", "delayed_only": True, "limit": 200, "offset": 0},
            intent="filter",
            entities=entities,
        )
    if entities.parts and re.search(
        r"\b(stock|inventory|available|availability|on[ -]hand|enough)\b", lower
    ):
        # Mask exact part identifiers before extracting a requested quantity so
        # digits inside SKUs (e.g. BEARING-6204-2RS) are never mistaken for quantities.
        masked = lower
        for p_code in entities.parts:
            masked = re.sub(re.escape(p_code.casefold()), " ", masked)
        qty_m = re.search(
            r"(?<!\w)(?P<qty>-?\d+(?:\.\d+)?)\s*(?:units?|pcs?|pieces?|qty|ea|each)\b"
            r"|\b(?:availability|enough|stock|need|require|want|for|of)\s+(?:of\s+)?(?P<qty2>-?\d+(?:\.\d+)?)(?!\s*(?:%|days?|weeks?|months?|hours?|dollars?|usd|\$))\b",
            masked,
        )
        if qty_m and len(entities.parts) == 1 and not entities.orders and not entities.customers:
            raw_qty = qty_m.group("qty") or qty_m.group("qty2")
            from decimal import InvalidOperation

            try:
                qty_val = Decimal(raw_qty)
            except InvalidOperation:
                return Route(
                    "clarify",
                    None,
                    {},
                    reason="invalid_quantity",
                    intent="availability",
                    entities=entities,
                )
            if qty_val <= 0 or qty_val > Decimal(1000000000) or not qty_val.is_finite():
                return Route(
                    "clarify",
                    None,
                    {},
                    reason="invalid_quantity",
                    intent="availability",
                    entities=entities,
                )
            return Route(
                "direct",
                "check_part_availability",
                {"part_code": entities.parts[0], "quantity": format(qty_val.normalize(), "f")},
                intent="availability",
                entities=entities,
            )
        return Route(
            "direct",
            "check_inventory",
            {"part_code": entities.parts[0]},
            intent="inventory",
            entities=entities,
        )
    if entities.orders and re.search(
        r"\b(status|state)\b"
        r"|\bwhere(?:'s| is)\s+(?:my|our|the)\s+(?:sales\s+)?orders?\b"
        r"|\b(?:has|have|is|are|was|were)\b.{0,80}\b(?:completed|complete|fulfilled|cancelled|canceled|open|pending|reserved|delayed|delivered)\b",
        lower,
    ):
        return Route(
            "direct",
            "get_order_status",
            {"order_id": entities.orders[0]},
            intent="order_status",
            entities=entities,
        )
    if entities.orders and re.search(r"\b(?:lines?|items?)\b", lower):
        return Route(
            "direct",
            "get_order_lines",
            {"order_id": entities.orders[0]},
            reason="exact_order_line_lookup",
            intent="lookup",
            entities=entities,
        )
    if entities.orders and re.search(r"\b(delivery|deliver|eta|arrive)\b", lower):
        return Route(
            "direct",
            "get_delivery_date",
            {"order_id": entities.orders[0]},
            intent="delivery",
            entities=entities,
        )
    if entities.customers and re.search(
        r"\b(customer|contact|details?|email)\b", lower
    ):
        return Route(
            "direct",
            "get_customer",
            {"customer_code": entities.customers[0]},
            intent="customer",
            entities=entities,
        )
    if re.search(r"\b(weather|payroll|night shift|forecast steel)\b", lower):
        return Route(
            "unsupported",
            reason="outside_business_tool_scope",
            intent="unsupported",
            entities=entities,
        )
    return Route(
        "planner",
        reason="no_confident_direct_route",
        intent="unknown",
        entities=entities,
    )


_THRESHOLD_RULES = {
    "understock": ("missing_minimum", {"lt", "lte"}),
    "overstock": ("missing_maximum", {"gt", "gte"}),
    "replenishment": ("missing_replenishment", {"lt", "lte"}),
}


def business_route(question: str) -> Route | None:
    """Bind recognized business conditions before generic listing or dynamic planning."""
    text, concepts = interpret(question)
    lower = text.casefold()
    entities = extract(question)
    numbers = numeric_conditions(lower)
    if (
        explicit_transaction_request(question)
        or entities.invalid_dates
        or re.search(r"\b(?:warehouses?|locations?|WH-\d+)\b", question, re.IGNORECASE)
    ):
        return None
    overdue = "overdue" in concepts or re.search(
        r"\blate (?:sales |purchase )?orders?\b", lower
    )
    if re.search(r"\d+\.\d{4,}", lower) and (
        numbers or concepts & _THRESHOLD_RULES.keys()
    ):
        return Route(
            "clarify",
            reason="ambiguous_filter",
            entity="inventory",
            intent="numeric_filter",
            entities=entities,
        )
    if not concepts and not numbers and not overdue:
        if re.search(
            r"\b(?:not|exclude|except)\s+(?:below|above|under|over|less than|more than)\b",
            lower,
        ):
            return Route(
                "clarify",
                reason="ambiguous_filter",
                intent="negated_filter",
                entity=_entity_in(lower),
                entities=entities,
            )
        if re.search(
            r"\b[a-z]+stock(?:ed)?\b|\b(?:inventory|stock)\s+(?:tagged|classified as|marked)\s+[a-z]+\b",
            lower,
        ):
            return Route(
                "clarify", reason="unknown_term", entity="inventory", entities=entities
            )
        return None

    def stop(reason, intent, entity="inventory", path="clarify"):
        return Route(
            path,
            reason=reason,
            intent=intent,
            entity=entity,
            entities=entities,
            operation="filter" if entity == "inventory" else "lookup",
        )

    inventory = concepts & (_THRESHOLD_RULES.keys() | {"stockout"})
    if re.search(
        r"\b(?:not|never|except|excluding|exclude|without|don't|isn't|aren't)\b", lower
    ):
        return stop(
            "ambiguous_filter",
            "negated_filter",
            _entity_in(lower) or ("inventory" if inventory else "orders"),
        )
    if overdue and _entity_in(lower) not in {"shipments", "production_orders"}:
        return stop(
            "missing_overdue_rule",
            "overdue",
            _entity_in(lower) or "orders",
            "unsupported",
        )
    if "dispatch" in concepts and (
        not re.search(
            r"\b(?:status|quantities|quantity|progress|how many|how much)\b", lower
        )
        or re.search(r"\b(?:date|time|when|eta)\b", question, re.IGNORECASE)
    ):
        return stop("missing_dispatch_date", "dispatch", "shipments", "unsupported")
    if ("dispatch" in concepts and not (entities.orders or entities.shipments)) or (
        "fulfilment" in concepts
        and not (entities.orders or entities.customers or entities.shipments)
    ):
        return stop(
            "missing_order_reference",
            "fulfilment" if "fulfilment" in concepts else "dispatch",
            "orders",
        )

    thresholds = concepts & _THRESHOLD_RULES.keys()
    if len(thresholds) > 1 or (thresholds and "stockout" in concepts):
        return stop("ambiguous_filter", "inventory_filter")
    if thresholds:
        term = next(iter(thresholds))
        reason, operators = _THRESHOLD_RULES[term]
        # A condition can supply the cutoff without naming the stock basis.
        # Reuse the comparison grammar without implicitly assigning on-hand stock.
        comparisons = list(THRESHOLD_PATTERN.finditer(lower))
        if not comparisons:
            return stop(reason, term)
        if len(comparisons) != 1:
            return stop("ambiguous_filter", term)
        operator_phrase, value = comparisons[0].groups()
        operator = _comparison_operator(operator_phrase)
        if operator not in operators:
            return stop("ambiguous_filter", term)
        comparison = NUMERIC_FILTER_PATTERN.search(lower)
        if not comparison or not comparison[1].startswith(("available", "on", "reserved")):
            if re.search(r"\b(?:or|and|plus|except)\b", THRESHOLD_PATTERN.sub("", lower)):
                return stop("ambiguous_filter", term)
            return replace(stop("missing_stock_basis", term), filters={
                "quantity_operator": operator, "quantity_value": value,
            })
        if len(numbers) != 1 or numbers[0][1] != operator:
            return stop("ambiguous_filter", term)

    if inventory and "pending" in concepts and re.search(r"\borders?\b", lower):
        # Defer compositional relationship queries ("suppliers whose parts are out of stock",
        # "customers with more than five pending orders") to the relational compiler.
        if re.search(r"\b(?:whose|with|having|that\s+have|who\s+have|which\s+have)\b", lower):
            return None
        # Independent collection requests can share the existing direct DAG.
        clauses = re.split(r"\s+(?:and|plus)\s+", text, flags=re.IGNORECASE)
        if len(clauses) == 2 and not re.search(r"\b(?:or|compare|then)\b", lower):
            intents = []
            for clause in clauses:
                _, terms = interpret(clause)
                if terms not in (inventory, {"pending"}):
                    break
                sub = classify(clause)
                if sub.path != "direct" or sub.tool != "list_business_records":
                    break
                intents.append(
                    IntentSpec(
                        sub.operation,
                        sub.entity,
                        sub.scope,
                        {},
                        sub.filters or {},
                        (),
                        sub.tool,
                        sub.arguments,
                    )
                )
            if len(intents) == 2:
                return Route(
                    "direct",
                    intent="multi_intent",
                    operation="multi_intent",
                    entity="multi_entity",
                    scope="multi_step",
                    entities=entities,
                    intents=tuple(intents),
                )
        return stop("ambiguous_filter", "multi_intent")

    if inventory or (numbers and _entity_in(lower) in (None, "inventory")):
        if (
            re.search(
                r"\b(?:or|except|excluding)\b", NUMERIC_FILTER_PATTERN.sub("", lower)
            )
            or len(entities.parts) > 1
        ):
            return stop("ambiguous_filter", "inventory_filter")
        if not entities.parts and re.search(
            r"\b(?:bearing|pump|seal|motor|valve|sensor)\s+\d+", lower
        ):
            return Route(
                "clarify",
                reason="part_suffix_required",
                entities=entities,
                intent="inventory",
                entity="inventory",
            )
        if (
            _entity_mentions(lower) - {"inventory"}
            or entities.orders
            or entities.customers
            or entities.shipments
        ):
            # Allow multi-table relational filtering (e.g. suppliers whose parts are out of stock,
            # or suppliers that have more than three parts out of stock).
            if re.search(r"\b(?:whose|with|having|that\s+have|who\s+have|which\s+have|have|has)\b", lower) and not re.search(
                r"\b(?:and|or)\s+(?:out\s+of\s+stock|stockout|zero\s+stock)\b", lower
            ):
                return None
            if inventory:
                return stop("ambiguous_filter", "multi_intent")
            return None
        # Only vocabulary and list scope are normalized. Filter values and IDs
        # still have to validate against the original request.
        collection = _collection_route("list inventory " + text, entities)
        if (
            collection
            and collection.path == "direct"
            and collection.tool == "list_business_records"
        ):
            return replace(
                collection,
                intent=next(iter(inventory), "numeric_filter"),
                operation="count" if collection.operation == "count" else "list",
            )
        if inventory:
            return stop("ambiguous_filter", next(iter(inventory)))
    if (
        "dispatch" in concepts
        and len(entities.shipments) == 1
        and not entities.orders
        and not entities.parts
        and not entities.customers
    ):
        return Route(
            "direct",
            "get_shipment_status",
            {"shipment_id": entities.shipments[0]},
            intent="dispatch",
            operation="lookup",
            entities=entities,
            entity="shipments",
        )
    return None


def classify(question: str) -> Route:
    from .named_reads import named_scope
    scoped = named_scope(question)
    return scoped[0] if scoped else classify_base(question)


def classify_base(question: str) -> Route:
    """Classify a query by execution, operation, entity, scope and extracted filters."""
    mapped = analytical_route(question) or business_route(question)
    if mapped:
        return mapped
    normalized, concepts = interpret(question)
    if "overdue" in concepts and re.search(
        PRODUCTION_ORDER_PATTERN, normalized, re.IGNORECASE
    ):
        normalized = re.sub(r"\boverdue\b", "delayed", normalized)
    result = _route(question if explicit_transaction_request(question) else normalized)
    if result.intents:
        return result
    if result.intent == "multi_intent":
        return replace(
            result,
            operation="multi_intent",
            entity="multi_entity",
            scope="multi_step",
            intents=recognized_intents(question, result.entities),
        )
    lower = question.lower()
    args = result.arguments or {}
    entity = (
        args.get("entity")
        or result.entity
        or (
            "production_orders"
            if re.search(PRODUCTION_ORDER_PATTERN, lower)
            else _entity_in(lower)
        )
    )
    if entity is None:
        entity = (
            "orders" if result.entities.orders
            else "customers" if result.entities.customers
            else "purchase_orders" if result.entities.po_refs
            else "shipments" if result.entities.shipments
            else "suppliers" if result.entities.suppliers
            else "production_orders" if result.entities.production_orders
            else "inventory" if result.entities.parts
            else None
        )
    if entity is None:
        entity = next(
            (
                key
                for phrase, key in (
                    ("customer", "customers"),
                    ("production", "production_orders"),
                    ("manufacturing", "production_orders"),
                    ("work order", "production_orders"),
                    ("order", "orders"),
                    ("shipment", "shipments"),
                    ("purchase order", "purchase_orders"),
                    ("supplier", "suppliers"),
                    ("inventory", "inventory"),
                    ("stock", "inventory"),
                    ("part", "parts"),
                )
                if phrase in lower
            ),
            None,
        )
    operation = (
        "transaction"
        if result.path == "workflow"
        else "aggregate"
        if result.tool == "aggregate_business_records"
        else "count"
        if re.search(r"\b(how many|count|number of|total)\b", lower)
        else "lookup"
        if result.path == "direct"
        and result.tool
        not in {
            "aggregate_business_records",
            "search_parts",
            "search_production_orders",
            "list_business_records",
            "list_production_orders",
            "filter_production_orders",
            "count_production_orders",
        }
        else "search"
        if result.tool in {"search_parts", "search_production_orders"}
        or result.tool == "list_business_records" and "query" in args
        else "list"
        if result.tool in {"list_business_records", "list_production_orders", "filter_production_orders", "count_production_orders"}
        or re.search(r"\b(all|list|listing|show|display|browse|which|what are)\b", lower)
        else "lookup"
        if result.path == "direct"
        else "lookup"
        if result.path == "direct"
        else "lookup"
        if result.path == "clarify"
        else "compare"
        if re.search(r"\b(compare|comparison|versus| vs )\b", lower)
        else "aggregate"
        if re.search(r"\b(average|sum|maximum|minimum|aggregate)\b", lower)
        else "unknown"
    )
    scope = (
        "multi_step"
        if result.intent == "multi_intent"
        else "collection"
        if operation in {"list", "count", "aggregate", "search"}
        else "cross_entity"
        if operation == "compare"
        else "single"
    )
    return replace(
        result,
        operation=operation,
        entity=entity,
        scope=scope,
        filters={k: v for k, v in args.items() if k not in {"entity", "limit", "offset"}}
        or None,
        workflow="approval_required" if result.path == "workflow" else None,
    )


def route(question: str) -> Route:
    """Compatibility entry point; all routing uses the centralized classifier."""
    return classify(question)


# Correct vocabulary only. Never autocorrect a business identifier.
_EMAIL_TOPICS = (
    (
        "dispatch_lookup",
        r"(?:dispatch|despatch|dispactch|disptach|dispath|dipatch|dispach|dispacth|despach|disptch|disatch)(?:ed|ing)?|ship|shipping|shipped|shiped",
    ),
    (
        "shipment_status_lookup",
        r"(?:shipment|shipement|shipmnt|shipmant|shippment|shiment)s?|tracking|track|transit",
    ),
    (
        "delivery_date_lookup",
        r"delivery|deliveries|deliver|delivered|delivry|delvery|delievery|delivary|deliverry|dilevery|deilvery|delieverd|delivred|arrive|arrival|eta",
    ),
)
_EMAIL_REFERENCE = re.compile(
    r"(?<![\w-])(?:PO|SO|SHIP)-[\w+/-]+(?:\.[\w+/-]+)*", re.IGNORECASE
)


def classify_email(payload) -> Route:
    """Keep historical references as context and resolve customer reads before planning."""
    question = f"{payload.subject}\n{payload.body}"
    # "Update me on" asks for information. "Update my order" remains a command.
    wording = re.sub(
        r"\bupdate(?=\s+(?:(?:me|us)\s+)?(?:on|about|regarding)\b)",
        "status",
        question,
        flags=re.IGNORECASE,
    )
    wording = re.sub(r"\bship(?=\s+date\b)", "dispatch", wording, flags=re.IGNORECASE)
    base = classify(wording)
    if base.path == "workflow":
        return base
    refs = tuple(dict.fromkeys(_EMAIL_REFERENCE.findall(question)))
    orders = tuple(r for r in refs if r.upper().startswith("SO-"))
    pos = tuple(r for r in refs if r.upper().startswith("PO-"))
    shipments = tuple(r for r in refs if r.upper().startswith("SHIP-"))
    entities = replace(base.entities, orders=orders, po_refs=pos, shipments=shipments)
    body = payload.body.casefold()
    text = question.casefold()
    # A stock + exact-order inquiry still uses the validated composed read DAG.
    if (
        orders
        and orders == base.entities.orders
        and not pos
        and not shipments
        and base.path == "direct"
        and any(t.tool == "check_inventory" for t in base.intents)
    ):
        return base
    if not refs and (
        entities.production_orders or re.search(PRODUCTION_ORDER_PATTERN, text)
    ):
        return base

    def topics_in(value):
        return [
            name
            for name, words in _EMAIL_TOPICS
            if re.search(rf"\b(?:{words})\b", _EMAIL_REFERENCE.sub(" ", value))
        ]

    topics = topics_in(body) or topics_in(text)
    unresolved_reference = bool(
        re.search(
            r"\b(?:po|so|ship)\s*(?:#|:|no\.?|number)?\s*\d+|\b(?:po|so|ship)-(?=\s|$)",
            _EMAIL_REFERENCE.sub(" ", text),
        )
    )
    if not (
        refs
        or unresolved_reference
        or re.search(
            r"\b(?:(?:my|our|the|this|that)\s+(?:sales\s+)?(?:orders?|ordr|oder|orrder|pos?|purchase\s+orders?|shipments?)|"
            r"(?:pending|open|reserved|partial|partially\s+fulfilled|fulfilled|cancelled|canceled|delayed)\s+(?:sales\s+)?(?:orders?|shipments?)|"
            r"(?:order|shipment|delivery|dispatch)\s+(?:status|update|date|dates|eta|details?|summary|info|information|tracking|history|lines?|items?|progress)|"
            r"status\s+of\s+(?:my|our|the|this|that)?\s*(?:sales\s+)?(?:orders?|shipments?)|"
            r"(?:when|where)\s+(?:will|is|was|are|were)\s+(?:my|our|the|this|that)\s+(?:sales\s+)?(?:orders?|shipments?|delivery)|"
            r"has\s+(?:my|our|the)\s+(?:sales\s+)?orders?\s+been\s+(?:shipped|dispatched|delivered|fulfilled|cancelled)|"
            r"(?:list|show|summari[sz]e|check|track)\s+(?:my|our|all|the)\s+(?:sales\s+)?(?:orders?|shipments?))\b",
            text,
        )
        or (
            topics
            and re.search(
                r"\b(?:my|our|order|ordr|oder|orrder|status|when|where|track|eta|confirm|pending|open|partial|delayed)\b",
                text,
            )
            and not re.search(
                r"\b(?:policy|international|normally|usually|hours|close|nda|contract|document|meeting|tomorrow's\s+meeting)\b",
                text,
            )
        )
    ):
        if base.path == "planner" and base.reason == "no_confident_direct_route" and not any(
            (entities.parts, entities.customers, entities.orders, entities.po_refs,
             entities.production_orders, entities.suppliers, entities.shipments)
        ):
            return Route(
                "clarify",
                reason="unclear_email",
                intent="clarification",
                entities=entities,
                operation="clarify",
                scope="single",
            )
        return base
    if shipments and not topics:
        topics.append("shipment_status_lookup")
    if re.search(
        r"\b(?:line\s+items?|order\s+lines?|lines?|items?|item[- ]wise|quantities?|ordered\s+quantit|dispatched\s+quantit|outstanding\s+quantit|outstanding|breakdown)\b",
        _EMAIL_REFERENCE.sub(" ", text),
    ) and "order_lines_lookup" not in topics:
        topics.append("order_lines_lookup")
    if re.search(
        r"\b(?:fulfil(?:l)?ment|allocat(?:ed|ion))\b",
        _EMAIL_REFERENCE.sub(" ", text),
    ) and "fulfilment_lookup" not in topics:
        topics.append("fulfilment_lookup")
    if not topics or re.search(
        r"\b(?:complete[d]?|fulfilled|cancelled|canceled|order status|status of (?:my |our )?order)\b",
        body,
    ):
        topics.insert(0, "order_status_lookup")
    if (
        topics == ["order_status_lookup", "delivery_date_lookup"]
        and len(orders) == 1
        and ORDER.fullmatch(orders[0])
        and not pos
        and not shipments
        and base.path == "direct"
        and {t.tool for t in base.intents} == {"get_order_status", "get_delivery_date"}
    ):
        return base
    summary = bool(
        re.search(
            r"\b(?:list|show|summari[sz]e|summary|all|which|what are|status of)\b", text
        )
        and re.search(r"\borders\b", text)
    ) or len(orders) > 1 or len(pos) > 1
    status = next(
        (
            word
            for word in (
                "pending",
                "open",
                "reserved",
                "partial",
                "fulfilled",
                "cancelled",
            )
            if re.search(
                rf"\b{word}\s+(?:sales\s+)?orders?\b|"
                rf"\borders?\s+(?:that\s+)?(?:are\s+|is\s+)?(?:still\s+)?{word}\b",
                text,
            )
        ),
        None,
    )
    return Route(
        "direct",
        intent=topics[0],
        operation="customer_order_inquiry",
        entity="orders",
        entities=entities,
        scope="collection" if summary else "single",
        filters={
            "topics": topics,
            "status": status,
            "unresolved_reference": unresolved_reference,
            "future_dispatch": "dispatch_lookup" in topics
            and bool(re.search(r"\b(?:will|expected|scheduled)\b", body)),
        },
        reason="verify_sender_and_resolve_customer_order",
    )


def analytical_route(question):
    """Bind portfolio measures and party roles only for supported scopes."""
    e = extract(question)
    text = interpret(question)[0].lower()
    if explicit_transaction_request(question) or e.invalid_dates:
        return None
    def stop(reason):
        return Route("unsupported", reason=reason, entities=e)
    def read(tool, args, operation):
        return Route("direct", tool, args, intent=operation, operation=operation, entities=e)
    if re.search(PRODUCTION_ORDER_PATTERN, text) and re.search(r"\b(component|components|bom|bill of materials)\b", text):
        return stop("missing_components")
    if (e.parts or e.shipments) and not any((e.orders,e.po_refs,e.customers,e.suppliers,e.production_orders,e.dates)):
        from .domain_catalog import CATALOG, scalar_path

        roots = [(entity, tool, key, code)
                 for entity,tool,key,codes in (("parts","get_part","part_code",e.parts),
                                               ("shipments","get_shipment_status","shipment_id",e.shipments))
                 for code in codes]
        targets = [name for name in ("customers","suppliers")
                   if any(re.search(rf"\b{alias}s?\b",text) for alias in CATALOG[name].aliases)]
        if len(targets)==1 and len(roots)==1 and not re.search(
            r"\b(not|except|stock|inventory|quantity|pending|value|count|price|phone|address|orders|balance|delay|delayed|dispatch|production)\b",text
        ):
            entity,tool,key,code = roots[0]
            path = scalar_path(entity,tool,targets[0])
            if path:
                intents = [IntentSpec("lookup",entity,"record",{key:code},{},(),tool,{key:code})]
                for edge in path:
                    source = len(intents)
                    intents.append(IntentSpec("traverse",edge.target_entity,"record",{},{},(),
                        edge.target_tool,{edge.target_arg:{"$ref":f"{source}.data.{edge.source_key_field}"}},(source,)))
                return Route("direct",intent="relationship",operation="traverse",entities=e,intents=tuple(intents))
    if len(e.orders) > 1 and "outstanding" in text and re.search(r"sufficien|enough",text):
        if len(e.orders)>MAX_READ_TASKS or any((e.parts,e.customers,e.po_refs,e.shipments,e.suppliers,e.dates,e.production_orders)) or re.search(r"\b(jointly|simultaneously|combined|except|not|total)\b",text):
            return stop("unsupported_scope")
        return Route("direct", intent="comparison", operation="compare",entities=e,
            intents=tuple(IntentSpec("assess","orders","record",{"order_id":oid},{},("lines","sufficient"),
                                     "check_order_inventory_sufficiency",{"order_id":oid}) for oid in e.orders))
    if (e.po_refs or e.orders or e.customers or e.suppliers) and re.search(
        r"\b(?:private|personal|password|salary|bank|tax id|mobile|phone|fax|credit|home address|postal address)\b", text
    ):
        return stop("unavailable_attribute")
    if e.po_refs and re.search(r"\b(customer|client|supplier|vendor|procurement)\b", text):
        if len(e.po_refs)!=1 or len(e.customers)>1 or e.orders or e.parts or e.suppliers or e.shipments or e.production_orders or e.dates:
            return stop("unsupported_scope")
        roles = re.sub(r"\bcustomer\s+(?=(?:purchase order|po)\b)", "", text)
        supplier = bool(re.search(r"\b(supplier|vendor)\b", roles))
        customer = bool(re.search(r"\b(customer|client)\b", roles))
        if supplier and customer:
            return Route("clarify",reason="party_role",entities=e)
        if not supplier and not customer:
            if re.search(r"\bcustomer\s+(?:purchase\s+order|po)(?:-|\s)", text):
                customer = True
            else:
                return None
        from .domain_catalog import projected_fields
        outputs = projected_fields("resolve_po_party", text)
        if re.search(r"\b(except|not|status|value|quantity|lines?|date|address|phone|delivery|inventory|count|shipment|payment|balance)\b", re.sub(r"e-?mail address","email",text)):
            return stop("unsupported_scope")
        namespace = ("procurement" if re.search(r"\b(procurement|internal|purchasing)\b",text)
                     else "customer" if e.customers or re.search(r"\bcustomer (po|purchase order)\b",text) else "either")
        args = {"po_reference": e.po_refs[0], "namespace": namespace, "target": "supplier" if supplier else "customer"}
        if "email" in outputs:
            args["include_email"] = True
        if e.customers:
            if namespace == "procurement":
                return stop("unsupported_scope")
            args["customer_code"]=e.customers[0]
        return read("resolve_po_party",args,"traverse")
    if not e.orders and not e.customers and not e.parts and not e.po_refs and (
        re.search(r"\borders?\b", text)
        or (re.search(r"\b(?:unfulfilled|outstanding)\b", text) and "value" in text)
    ):
        pass
    else:
        return None
    metric = None
    if re.search(r"\b(?:unfulfilled|outstanding)\b", text) and "value" in text and re.search(r"customers?|clients?", text):
        metric = "outstanding_value"
    elif "pending" in text:
        if re.search(r"common|shared|recurring", text) and "short" in text:
            metric = "common_shortages"
        elif re.search(r"customers?|clients?", text) and re.search(r"cannot|can't|unable|insufficient|shortage", text):
            metric = "blocked_customers"
    if not metric:
        return None
    if e.dates or e.suppliers or e.production_orders or e.shipments or re.search(r"\b(except|exclude|bottom|lowest|page|offset|over|below|above|not|jointly|simultaneously|total|region|warehouse|production|purchase)\b", text):
        return stop("unsupported_scope")
    args = {"metric": metric}
    if re.search(r"\d|[<>]=?", re.sub(r"\btop\s+\d+\b", "", text)) or re.search(
        r"\b(?:before|after|since|between|excluding|without|under|least|more|less|only|limit|first|last|sort|ascending|descending|cancelled|delivered|completed|phone|address|email)\b", text
    ) or (metric == "outstanding_value" and "pending" in text):
        return stop("unsupported_scope")
    match = re.search(r"\btop\s+(\w+)", text)
    if match:
        words = [
            "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
            "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
            "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
        ]
        token = match[1]
        n = words.index(token) if token in words else int(token) if token.isdecimal() and len(token) <= 3 else 0
        if not 1 <= n <= 100:
            return stop("unsupported_scope")
        args["limit"] = n
    return read("order_portfolio", args, "group")
