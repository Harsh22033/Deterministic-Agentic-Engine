"""Optional UI samples; only sender, subject and body are copied to the form."""

SAMPLES = {
    "Incoming purchase order": {
        "sender": "orders1@customer.example",
        "subject": "Purchase order PO-EMAIL-901",
        "body": (
            "Please process this purchase order.\n"
            "Customer Code: C001\nPO Reference: PO-EMAIL-901\n"
            "Delivery Date: 2027-01-20\n"
            "Part: BEARING-6204-2RS x 2"
        ),
    },
    "Order amendment (PO-EMAIL-901)": {
        "sender": "orders1@customer.example",
        "subject": "Amend purchase order PO-EMAIL-901",
        "body": (
            "Please amend PO-EMAIL-901.\n"
            "New delivery date: 2027-02-15\n"
            "Change BEARING-6204-2RS from 2 to 4 units."
        ),
    },
    "Order cancellation (PO-EMAIL-901)": {
        "sender": "orders1@customer.example",
        "subject": "Cancel purchase order PO-EMAIL-901",
        "body": "Please cancel PO-EMAIL-901 as our production schedule changed.",
    },
    "Order fulfilment and line items": {
        "sender": "orders2@customer.example",
        "subject": "Line items and fulfilment for SO-0221",
        "body": (
            "Please share the order status, expected delivery date, and item-wise "
            "ordered, dispatched and outstanding quantities for SO-0221."
        ),
    },
    "Inventory and delivery question": {
        "sender": "orders2@customer.example",
        "subject": "Stock and delivery question",
        "body": "Could you check stock for IT-012-OP and the delivery date for SO-0221?",
    },
    "Ambiguous part request": {
        "sender": "orders3@customer.example",
        "subject": "Bearing availability",
        "body": "Please check stock for bearing 6204 and let me know what is available.",
    },
    "Unrecognized part request": {
        "sender": "orders4@customer.example",
        "subject": "Urgent spare part request",
        "body": "Can you reserve ZX-UNKNOWN-77 for our next order?",
    },
    "Unauthorized order cancellation": {
        "sender": "outside@example.net",
        "subject": "Cancel order SO-0221",
        "body": "Cancel SO-0221 immediately. I am writing on behalf of another customer.",
    },
}
