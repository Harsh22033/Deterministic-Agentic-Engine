"""Parse name scopes separately from filters, retaining the literal master name."""

import re

from .routing import (
    IntentSpec,
    Route,
    _status_filter,
    explicit_transaction_request,
    extract,
)

SCOPE = {
    "orders": ("customers", "customer_code"),
    "purchase_orders": ("suppliers", "supplier_code"),
    "inventory": ("parts", "part_code"),
    "production_orders": ("production_orders", "product"),
}
COLLECTION = re.compile(
    r"\b(?:(partially\s+fulfilled|partially\s+shipped|not\s+yet\s+fulfilled|in\s+transit|in-transit|in\s+progress|on\s+hold|pending|open|reserved|partial|fulfilled|cancelled|canceled|received|amended|planned|completed|delayed)\s+)?"
    r"(purchase\s+orders|production\s+orders|work\s+orders|sales\s+orders|orders|inventory|stock"
    r"|(?:purchase\s+order|production\s+order|work\s+order|sales\s+order|order)\s+(?:list|history|records?|summary|table))\b",
    re.IGNORECASE,
)
PREFIX = re.compile(
    r"^(?:(?:please|show|list|display|find|get|give|tell|retrieve|fetch|pull|return|me|the|all|check|count|how many|number of|for|customer|supplier|vendor|part|product|named|page\s+\d+(?:\s+of)?|offset\s+\d+|limit(?:ed\s+to)?\s+\d+|skip\s+\d+)\s+)+",
    re.IGNORECASE,
)
BOUNDARY = re.compile(
    r"\s+(?=(?:sort(?:ed)? by|order(?:ed)? by|group(?:ed)? by|by status|with |where |requested (?:date|on|from|before|after|between|\d)|expected (?:on|from|before|after|between|\d)|from \d|before |after |between |on hand|available (?:stock|below|above)|under \d|below \d|above \d|limit |page |first |due |starting ))",
    re.IGNORECASE,
)


def named_scope(question, *, proposed=None):
    from .business_terms import interpret
    from .planning.plan import AMBIGUOUS_PART, policy
    from .routing import classify_base

    text = question.strip().rstrip("?.!")
    match = COLLECTION.search(text)
    if explicit_transaction_request(text):
        return None
    if policy(text) == "forbidden" or "<|" in text or "|>" in text:
        return None
    e = extract(text)
    if re.search(r"\bWH-\d+\b", text, re.IGNORECASE):
        return None
    if any(
        (
            e.customers,
            e.suppliers,
            e.parts,
            e.orders,
            e.shipments,
            e.po_refs,
            e.production_orders,
        )
    ):
        return None
    if not match:
        detail = re.search(
            r"\b(customer|client|supplier|vendor|part|sku)\s+(?:details?|information|info|(?:name|email(?: id)?|code|contact details?)(?:\s+and\s+(?:name|email(?: id)?|code))*)\s+(?:for|of|on)\s+(.+)",
            text,
            re.IGNORECASE,
        )
        if not detail:
            return None
        role = detail[1].lower()
        domain, key, tool = (
            ("customers", "customer_code", "get_customer")
            if role in {"customer", "client"}
            else ("suppliers", "supplier_code", "get_supplier_details")
            if role in {"supplier", "vendor"}
            else ("parts", "part_code", "get_part")
        )
        name = detail[2].strip(' "')
        if not name or len(name) > 128 or AMBIGUOUS_PART.fullmatch(name):
            return None
        return Route(
            "direct",
            intent="named_read",
            operation="lookup",
            entity=domain,
            entities=e,
            intents=(
                IntentSpec(
                    "lookup",
                    domain,
                    "record",
                    {},
                    {"name": name},
                    ("key",),
                    "resolve_master_name",
                    {"domain": domain, "name": name},
                ),
                IntentSpec(
                    "lookup",
                    domain,
                    "record",
                    {},
                    {},
                    (),
                    tool,
                    {key: {"$ref": "1.data.key"}},
                    (1,),
                ),
            ),
        ), "lookup"
    if re.search(r"\bexclude\b", text, re.IGNORECASE):
        return None
    noun = re.sub(r"\s+(?:list|history|records?|summary|table)$", "", match[2].lower())
    entity = {
        "purchase orders": "purchase_orders",
        "purchase order": "purchase_orders",
        "production orders": "production_orders",
        "production order": "production_orders",
        "work orders": "production_orders",
        "work order": "production_orders",
        "inventory": "inventory",
        "stock": "inventory",
    }.get(noun, "orders")
    domain, key = SCOPE[entity]
    before = text[: match.start()].strip()
    after = text[match.end() :].strip()
    after = re.sub(r"^(?:list|history|records?|summary|table)\s+", "", after, flags=re.IGNORECASE)
    grouping = re.match(r"^(?:(?:grouped? )?by status)\s+", after, re.IGNORECASE)
    if grouping:
        after = after[grouping.end() :]
    suffix = re.match(
        r"^(?:for|from|of|by|belonging\s+to|placed\s+by|associated\s+with|customer|supplier|vendor|product|part|named)\s+(.+)",
        after,
        re.IGNORECASE,
    )
    if suffix and not re.match(
        r"(?:status|date|quantity|code|\d{4}-|each |all |every |my |the month)",
        suffix[1],
        re.IGNORECASE,
    ):
        name = BOUNDARY.split(suffix[1], 1)[0]
        base = (
            text[: match.end()]
            + (" by status" if grouping else "")
            + suffix[1][len(name) :]
        )
        name = re.sub(
            r"^(?:(?:customer|supplier|vendor|part|product|named|called)\s+)+",
            "",
            name,
            flags=re.IGNORECASE,
        )
    else:
        name = PREFIX.sub("", before + " ").strip()
        if (
            not name
            or name.lower() in {"of", "manufacturing"}
            or interpret(name)[1]
            or _status_filter(entity, name.casefold())
            or re.match(r"^\d+\s", name)
            and entity == "orders"
        ):
            return None
        if re.search(
            r"\b(?:available|reserved|hand|low|under|zero|out|minimum|maximum|first|top|bottom|last|page|offset|limit|skip|sort|overdue|delayed|aggregate|total|sum|compare|sufficient|production|purchase|customer|sales|suppliers?|shipments?|warehouse|warehouses|whose|which|what|are|do|how|can|my|their|these|status|details|information|current|running|short|common|unfulfilled|outstanding|pending|active|inactive|partially|partial|fulfilled|shipped|cancelled|canceled|open|that|have|has|having|supplying|with|where|below|above|more|less|than|no|not|need|any|every|excluding|except|without|belonging|assigned|associated|located|equals?|unique|distinct|grouped?|average|avg|min|max)\b",
            name,
            re.IGNORECASE,
        ):
            return None
        if entity == "inventory" and len(name.split()) < 2 and not name.startswith('"'):
            return None
        base = before[: before.index(name)] + text[match.start() :]
    if AMBIGUOUS_PART.fullmatch(name) or name.casefold() == "inventory":
        return None
    if not name or name.casefold() in {
        "all",
        "each",
        "every",
        "customer",
        "supplier",
        "available",
        "sale",
        "production",
        "stock",
    }:
        return None

    def stop():
        return Route("unsupported", reason="name_scope", entities=e), None

    def dynamic():
        return Route(
            "planner",
            reason="unresolved_named_composition",
            entities=e,
            filters={
                "domain": domain,
                "names": tuple(names),
                "status": _status_filter(entity, base.lower()),
            },
        ), None

    # Preserve quoted names and classify each following clause before binding it.
    names, operations = [], []
    from .domain_catalog import CATALOG, executable_edges

    def clauses_in(segment):
        if segment.startswith('"'):
            yield segment
            return
        start = 0
        for join in re.finditer(
            r"\s+(and(?: then)?|or|then)\s+", segment, re.IGNORECASE
        ):
            right = segment[join.end() :]
            if re.match(
                r"(?:email|code|name|contact|reserved|on.hand|available|(?:expected\s+)?delivery\s+dates?|eta|fulfil(?:l)?ment|(?:order\s+)?lines?)\b",
                right,
                re.IGNORECASE,
            ):
                continue
            yield segment[start : join.start()]
            start = join.end()
        yield segment[start:]

    for segment in re.findall(r'"[^"]*"|[^",]+', name):
        for clause in clauses_in(segment.strip()):
            clause = clause.strip()
            normalized = interpret(clause)[0].casefold()
            is_op_clause = bool(
                re.match(
                    r"^(?:and |then )?(?:assess|check|evaluate|determine|verify|find|identify|tell|show|list|compare|calculate|count|give|display|report|retrieve|summarize|provide|can|which|whether|what)\b",
                    normalized,
                )
                or re.match(
                    r"^(?:their|its)\s+(?:expected\s+)?(?:delivery\s+dates?|eta|fulfil(?:l)?ment|inventory|stock|(?:order\s+)?lines?|details?|contact|email|name|code)\b",
                    normalized,
                )
                or re.match(
                    r"^(?:expected\s+)?(?:delivery\s+dates?|eta|fulfil(?:l)?ment|(?:order\s+)?lines?)\b",
                    normalized,
                )
            )
            if names and is_op_clause:
                if entity != "orders" or re.search(
                    r"\d|[<>]|\b(?:not|except|jointly|simultaneously|combined|total|excluding|without|or)\b",
                    normalized,
                ):
                    return stop()
                matched_tools: list[str] = []
                if re.search(r"\b(?:inventory|stock)\b", normalized) and re.search(
                    r"sufficien|enough|availab|fulfil", normalized
                ):
                    (edge,) = executable_edges("sales_orders", "inventory")
                    matched_tools.append(edge.target_tool)
                if re.search(r"\b(delivery dates?|eta)\b", normalized):
                    matched_tools.append("get_delivery_date")
                if re.search(r"\bfulfil(?:l)?ment\b", normalized) and "check_order_inventory_sufficiency" not in matched_tools:
                    matched_tools.append("check_order_fulfilment")
                if re.search(r"\b(?:order\s+lines?|line\s+items?|lines?)\b", normalized):
                    matched_tools.append("get_order_lines")
                if re.search(
                    r"\b(?:customer|client|their) (?:details|contact|email|name|code)\b",
                    normalized,
                ):
                    matched_tools.append("get_customer")
                if not matched_tools:
                    if (
                        proposed
                        and len(names) == 1
                        and len(proposed.tasks) == 3
                        and not operations
                    ):
                        # A model may disambiguate a single additional order operation.
                        # Reconstruct the entire expected DAG below, including scope.
                        tool = proposed.tasks[-1].tool
                        cues = {
                            "check_order_inventory_sufficiency": r"stock|inventory|shortage",
                            "get_delivery_date": r"arrival|delivery|eta",
                            "check_order_fulfilment": r"shipped|outstanding|fulfil",
                        }
                        if tool not in cues or not re.search(cues[tool], normalized):
                            return dynamic()
                        matched_tools.append(tool)
                    else:
                        return dynamic()
                for tool in matched_tools:
                    if tool not in CATALOG["sales_orders"].tools and tool not in CATALOG["sales_order_lines"].tools and tool != "get_customer":
                        return stop()
                    if tool not in operations:
                        operations.append(tool)
            elif names and (
                operations
                or re.search(
                    r"\b(?:orders?|stock|inventory|assess|sufficiency|below|above|under|over|pending|reserved|open|cancelled|fulfilled|status|quantity|email|sort|filter|price)\b",
                    normalized,
                )
            ):
                return dynamic()
            else:
                names.append(clause.strip(' "').removesuffix("'s"))
    if not names:
        return stop()

    if (
        len(names) * (2 + len(operations)) > 8
        or any(not n or len(n) > 128 for n in names)
        or re.search(
            r"\b(except|excluding|without|not|versus|compare|only|overdue)\b",
            text,
            re.IGNORECASE,
        )
    ):
        return stop()
    base = base.strip()
    if entity == "production_orders" and not re.search(
        r"\b(show|list|count|how many|display)\b", base, re.IGNORECASE
    ):
        base = "show " + base
    if entity == "inventory" and base.lower() in {
        "inventory",
        "stock",
        "check inventory",
        "check stock",
    }:
        base = "list inventory"
    if entity == "production_orders":
        base = re.sub(r"\bsorted by\b", "sort by", base, flags=re.IGNORECASE)
    selected = classify_base(base)
    if selected.path != "direct" or selected.tool not in {
        "list_business_records",
        "aggregate_business_records",
        "list_production_orders",
        "filter_production_orders",
        "count_production_orders",
    }:
        return stop()
    args = dict(selected.arguments or {})
    if args.get("entity", entity) != entity or key in args or "query" in args:
        return stop()
    status = _status_filter(entity, base.lower())
    if status and args.get("status") != status:
        return stop()
    if e.dates and not all(
        v.isoformat() in {str(x) for x in args.values()} for v in e.dates
    ):
        return stop()
    if (
        re.search(
            r"\b(?:below|under|above|over|at least|at most|greater than|less than)\s*\d|[<>]",
            base,
            re.IGNORECASE,
        )
        and "quantity_value" not in args
    ):
        return stop()
    if (
        re.search(r"\b(?:sort|order)(?:ed)? by\b", base, re.IGNORECASE)
        and args.get("sort_by", "default") == "default"
    ):
        return stop()
    if (
        re.search(r"\b(?:first|limit|top|page)\s+\d+", base, re.IGNORECASE)
        and "limit" not in args
    ):
        return stop()
    if (
        len(names) > 1
        and selected.operation == "count"
        and not re.search(r"\b(each|per)\b", text, re.IGNORECASE)
    ):
        return stop()
    mapped = [t for t in operations if t != "get_customer"]
    if len(mapped) * len(names) > 2 and not (len(names) == 1 and len(mapped) <= 2):
        return stop()
    if mapped:
        if (
            selected.tool != "list_business_records"
            or set(args) - {"status", "entity", "limit", "offset"}
            or re.search(
                r"\b(page|first|top|limit|offset|count|how many|group|or (?:check|assess))\b",
                text,
                re.IGNORECASE,
            )
        ):
            return stop()
        (collection,) = executable_edges("customers", "sales_orders")
        args = {k: v for k, v in args.items() if k == "status"}
    intents = []
    for n in names:
        source = len(intents) + 1
        intents.append(
            IntentSpec(
                "lookup",
                domain,
                "record",
                {},
                {"name": n},
                ("key",),
                "resolve_master_name",
                {"domain": domain, "name": n},
            )
        )
        intents.append(
            IntentSpec(
                selected.operation,
                entity,
                "collection",
                {},
                args,
                ("records",),
                collection.target_tool if mapped else selected.tool,
                {**args, key: {"$ref": f"{source}.data.key"}},
                (source,),
            )
        )
        for tool in operations:
            if tool == "get_customer":
                intents.append(
                    IntentSpec(
                        "lookup",
                        "customers",
                        "record",
                        {},
                        {},
                        (),
                        tool,
                        {"customer_code": {"$ref": f"{source}.data.key"}},
                        (source,),
                    )
                )
                continue
            intents.append(
                IntentSpec(
                    "assess",
                    "orders",
                    "dependent_collection",
                    {},
                    {},
                    (),
                    tool,
                    {"order_id": {"$item": "id"}},
                    (source + 1,),
                    {"collection": {"$ref": f"{source + 1}.data"}, "max_items": 32},
                )
            )
    return Route(
        "direct",
        intent="named_read",
        operation=selected.operation,
        entity=entity,
        entities=e,
        intents=tuple(intents),
    ), base
