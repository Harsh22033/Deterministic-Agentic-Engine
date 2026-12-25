"""Reviewed vocabulary for reads. Configuration supplies literal terms only."""

import json
import re
from pathlib import Path

VOCABULARY = Path(__file__).with_name("business_terms.json")
# A spelling or synonym can never introduce a tool, identifier, value or permission.
CANONICAL = {
    "understock": "understock",
    "overstock": "overstock",
    "replenishment": "replenishment",
    "stockout": "out of stock",
    "pending": "pending",
    "overdue": "overdue",
    "dispatch": "dispatch",
    "fulfilment": "fulfilment",
}


def compile_terms(config):
    if config.keys() != CANONICAL.keys():
        raise ValueError("Unrecognized or missing business concept")
    aliases = {}
    for concept, names in config.items():
        if not isinstance(names, list) or not names:
            raise ValueError("Expected nonempty business vocabulary")
        for name in names:
            if not re.fullmatch(r"[a-z]+(?:[ -][a-z]+)*", name) or name in aliases:
                raise ValueError("Invalid or duplicate business term")
            aliases[name] = concept
    choices = "|".join(
        re.escape(word) for word in sorted(aliases, key=len, reverse=True)
    )
    pattern = re.compile(
        r"(?<![\w/+-])(?:" + choices + r")(?![\w/+-])", re.IGNORECASE | re.ASCII
    )

    def interpret(text):
        concepts = set()

        def substitute(match):
            concept = aliases[match.group().casefold()]
            concepts.add(concept)
            return CANONICAL[concept]

        return pattern.sub(substitute, text), frozenset(concepts)

    return interpret


interpret = compile_terms(json.loads(VOCABULARY.read_text(encoding="utf-8")))

MESSAGES = {
    "too_many_order_lookups": "Please request customer details for up to four sales orders at a time.",
    "missing_minimum": "No minimum stock or reorder levels are configured. Should I use available or on-hand stock, and what cutoff should I use?",
    "missing_maximum": "No maximum stock levels are configured. Which quantity and upper limit should I use?",
    "missing_replenishment": "There is no configured replenishment policy or reorder point. Please specify a stock measure and cutoff to list candidates.",
    "missing_overdue_rule": "There is no overdue rule for these orders. Please specify a date field, cutoff and applicable statuses. A requested delivery date alone does not establish lateness.",
    "missing_dispatch_date": "Dispatch timestamps are unavailable. I can check shipped quantities for an exact sales order or the recorded status of a shipment.",
    "missing_order_reference": "Please provide an exact sales order ID for this check.",
    "ambiguous_filter": "I cannot apply all these filters unambiguously. Please specify a positive condition for each requested list, including the quantity field and comparison where applicable.",
    "unknown_term": "I don't recognize that inventory term. Please describe the stock measure or condition you want to check.",
}

MESSAGES.update({
    "missing_components": "Component impact requires a bill of materials and component requirements per production order. These links are unavailable.",
    "unsupported_scope": "This read cannot apply all requested filters or attributes. Specify one PO and party role, or an unfiltered portfolio measure.",
    "party_role": "Do you mean the supplier of a procurement PO or the customer on a sales order?"
})
MESSAGES["name_scope"] = "I cannot apply all of these constraints to a named collection. Please specify the exact code and filters."
MESSAGES["unavailable_attribute"] = "That field is unavailable for this read. I can look up registered business names, codes and business email addresses."
MESSAGES["unclear_email"] = "Could you clarify what you need help with? Please include an exact sales order ID (SO-XXXX), purchase order reference (PO-XXXX), shipment ID (SHIP-XXXX), or part code if asking about an order or stock."
MESSAGES["ambiguous_warehouse_code"] = "Please specify the exact warehouse code (for example, WH-01). Warehouse numbers like 'warehouse 1' are not assumed automatically."
