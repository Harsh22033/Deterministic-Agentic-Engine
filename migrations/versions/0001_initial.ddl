CREATE TABLE customers (
	code VARCHAR(64) NOT NULL,
	name VARCHAR(128) NOT NULL,
	email VARCHAR(254) NOT NULL,
	active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (code),
	UNIQUE (email)
)
-- next
CREATE INDEX ix_customers_name ON customers (name)
-- next
CREATE TABLE suppliers (
	code VARCHAR(64) NOT NULL,
	name VARCHAR(128) NOT NULL,
	email VARCHAR(254) NOT NULL,
	active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (code),
	UNIQUE (email)
)
-- next
CREATE INDEX ix_suppliers_name ON suppliers (name)
-- next
CREATE TABLE warehouses (
	code VARCHAR(64) NOT NULL,
	name VARCHAR(128) NOT NULL,
	active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (code),
	UNIQUE (name)
)
-- next
CREATE TABLE incoming_emails (
	message_id VARCHAR(254) NOT NULL,
	customer_code VARCHAR(64) NOT NULL,
	sender VARCHAR(254) NOT NULL,
	subject VARCHAR(255) NOT NULL,
	body TEXT NOT NULL,
	attachments JSON NOT NULL,
	status VARCHAR(128) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (message_id),
	CHECK (status IN ('received','review','accepted','rejected')),
	UNIQUE (customer_code, message_id),
	FOREIGN KEY(customer_code) REFERENCES customers (code)
)
-- next
CREATE INDEX ix_incoming_emails_customer_code ON incoming_emails (customer_code)
-- next
CREATE TABLE parts (
	code VARCHAR(64) NOT NULL,
	name VARCHAR(128) NOT NULL,
	category VARCHAR(128) NOT NULL,
	supplier_code VARCHAR(64) NOT NULL,
	unit_price NUMERIC(15, 2) NOT NULL,
	lead_days INTEGER NOT NULL,
	active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (code),
	CHECK (unit_price >= 0 AND lead_days >= 0),
	UNIQUE (supplier_code, code),
	FOREIGN KEY(supplier_code) REFERENCES suppliers (code)
)
-- next
CREATE INDEX ix_parts_category ON parts (category)
-- next
CREATE INDEX ix_parts_name ON parts (name)
-- next
CREATE INDEX ix_parts_supplier_code ON parts (supplier_code)
-- next
CREATE TABLE purchase_orders (
	id VARCHAR(64) NOT NULL,
	supplier_code VARCHAR(64) NOT NULL,
	warehouse_code VARCHAR(64) NOT NULL,
	expected_date DATE NOT NULL,
	version INTEGER NOT NULL,
	status VARCHAR(128) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CHECK (version > 0 AND status IN ('pending','amended','received','cancelled')),
	UNIQUE (id, supplier_code),
	FOREIGN KEY(supplier_code) REFERENCES suppliers (code),
	FOREIGN KEY(warehouse_code) REFERENCES warehouses (code)
)
-- next
CREATE INDEX ix_purchase_orders_expected_date ON purchase_orders (expected_date)
-- next
CREATE INDEX ix_purchase_orders_status ON purchase_orders (status)
-- next
CREATE INDEX ix_purchase_orders_supplier_code ON purchase_orders (supplier_code)
-- next
CREATE INDEX ix_purchase_orders_warehouse_code ON purchase_orders (warehouse_code)
-- next
CREATE TABLE agent_executions (
	id VARCHAR(64) NOT NULL,
	actor VARCHAR(128) NOT NULL,
	status VARCHAR(128) NOT NULL,
	message_id VARCHAR(254),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(message_id) REFERENCES incoming_emails (message_id)
)
-- next
CREATE INDEX ix_agent_executions_message_id ON agent_executions (message_id)
-- next
CREATE TABLE inventory (
	warehouse_code VARCHAR(64) NOT NULL,
	part_code VARCHAR(64) NOT NULL,
	on_hand NUMERIC(15, 3) NOT NULL,
	reserved NUMERIC(15, 3) NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (warehouse_code, part_code),
	CHECK (on_hand >= reserved AND reserved >= 0),
	FOREIGN KEY(warehouse_code) REFERENCES warehouses (code),
	FOREIGN KEY(part_code) REFERENCES parts (code)
)
-- next
CREATE INDEX ix_inventory_part ON inventory (part_code)
-- next
CREATE TABLE purchase_order_lines (
	purchase_id VARCHAR(64) NOT NULL,
	part_code VARCHAR(64) NOT NULL,
	supplier_code VARCHAR(64) NOT NULL,
	quantity NUMERIC(15, 3) NOT NULL,
	unit_price NUMERIC(15, 2) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (purchase_id, part_code),
	FOREIGN KEY(purchase_id, supplier_code) REFERENCES purchase_orders (id, supplier_code),
	FOREIGN KEY(supplier_code, part_code) REFERENCES parts (supplier_code, code),
	CHECK (quantity > 0 AND unit_price >= 0)
)
-- next
CREATE INDEX ix_purchase_part ON purchase_order_lines (part_code)
-- next
CREATE TABLE sales_orders (
	id VARCHAR(64) NOT NULL,
	customer_code VARCHAR(64) NOT NULL,
	warehouse_code VARCHAR(64) NOT NULL,
	customer_po VARCHAR(64) NOT NULL,
	message_id VARCHAR(254),
	requested_date DATE NOT NULL,
	status VARCHAR(128) NOT NULL,
	version INTEGER NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_customer_po UNIQUE (customer_code, customer_po),
	UNIQUE (id, warehouse_code),
	FOREIGN KEY(customer_code, message_id) REFERENCES incoming_emails (customer_code, message_id),
	CHECK (version > 0 AND status IN ('open','reserved','partial','fulfilled','cancelled')),
	FOREIGN KEY(customer_code) REFERENCES customers (code),
	FOREIGN KEY(warehouse_code) REFERENCES warehouses (code),
	UNIQUE (message_id)
)
-- next
CREATE INDEX ix_sales_orders_customer_code ON sales_orders (customer_code)
-- next
CREATE INDEX ix_sales_orders_requested_date ON sales_orders (requested_date)
-- next
CREATE INDEX ix_sales_orders_status ON sales_orders (status)
-- next
CREATE INDEX ix_sales_orders_warehouse_code ON sales_orders (warehouse_code)
-- next
CREATE TABLE sales_order_lines (
	order_id VARCHAR(64) NOT NULL,
	part_code VARCHAR(64) NOT NULL,
	quantity NUMERIC(15, 3) NOT NULL,
	shipped NUMERIC(15, 3) NOT NULL,
	unit_price NUMERIC(15, 2) NOT NULL,
	active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (order_id, part_code),
	CHECK (quantity > 0 AND shipped BETWEEN 0 AND quantity AND unit_price >= 0),
	FOREIGN KEY(order_id) REFERENCES sales_orders (id),
	FOREIGN KEY(part_code) REFERENCES parts (code)
)
-- next
CREATE INDEX ix_sales_line_part ON sales_order_lines (part_code)
-- next
CREATE TABLE shipments (
	id VARCHAR(64) NOT NULL,
	order_id VARCHAR(64) NOT NULL,
	tracking_code VARCHAR(128) NOT NULL,
	status VARCHAR(128) NOT NULL,
	expected_date DATE NOT NULL,
	delivered_date DATE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CHECK (status IN ('planned','in_transit','delayed','delivered','cancelled')),
	CHECK ((status = 'delivered') = (delivered_date IS NOT NULL)),
	FOREIGN KEY(order_id) REFERENCES sales_orders (id),
	UNIQUE (tracking_code)
)
-- next
CREATE INDEX ix_shipments_order_id ON shipments (order_id)
-- next
CREATE INDEX ix_shipments_status ON shipments (status)
-- next
CREATE TABLE tool_executions (
	id VARCHAR(64) NOT NULL,
	agent_id VARCHAR(64) NOT NULL,
	name VARCHAR(128) NOT NULL,
	status VARCHAR(128) NOT NULL,
	error_code VARCHAR(64),
	review_context JSON,
	duration_ms INTEGER NOT NULL,
	attempts INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES agent_executions (id)
)
-- next
CREATE INDEX ix_tool_executions_agent_id ON tool_executions (agent_id)
-- next
CREATE INDEX ix_tool_executions_name ON tool_executions (name)
-- next
CREATE TABLE idempotency_records (
	key VARCHAR(128) NOT NULL,
	tool_run_id VARCHAR(64) NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	response JSON NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (key),
	FOREIGN KEY(tool_run_id) REFERENCES tool_executions (id)
)
-- next
CREATE INDEX ix_idempotency_records_tool_run_id ON idempotency_records (tool_run_id)
-- next
CREATE TABLE inventory_movements (
	id VARCHAR(64) NOT NULL,
	warehouse_code VARCHAR(64) NOT NULL,
	part_code VARCHAR(64) NOT NULL,
	order_id VARCHAR(64),
	tool_run_id VARCHAR(64),
	kind VARCHAR(128) NOT NULL,
	hand_delta NUMERIC(15, 3) NOT NULL,
	reserved_delta NUMERIC(15, 3) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(warehouse_code, part_code) REFERENCES inventory (warehouse_code, part_code),
	FOREIGN KEY(order_id, part_code) REFERENCES sales_order_lines (order_id, part_code),
	FOREIGN KEY(order_id, warehouse_code) REFERENCES sales_orders (id, warehouse_code),
	CHECK (hand_delta <> 0 OR reserved_delta <> 0),
	FOREIGN KEY(tool_run_id) REFERENCES tool_executions (id)
)
-- next
CREATE INDEX ix_inventory_movements_order_id ON inventory_movements (order_id)
-- next
CREATE INDEX ix_inventory_movements_tool_run_id ON inventory_movements (tool_run_id)
-- next
CREATE INDEX ix_movement_stock ON inventory_movements (warehouse_code, part_code, created_at)
-- next
CREATE TABLE inventory_reservations (
	order_id VARCHAR(64) NOT NULL,
	part_code VARCHAR(64) NOT NULL,
	warehouse_code VARCHAR(64) NOT NULL,
	quantity NUMERIC(15, 3) NOT NULL,
	status VARCHAR(128) NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (order_id, part_code),
	FOREIGN KEY(order_id, part_code) REFERENCES sales_order_lines (order_id, part_code),
	FOREIGN KEY(order_id, warehouse_code) REFERENCES sales_orders (id, warehouse_code),
	FOREIGN KEY(warehouse_code, part_code) REFERENCES inventory (warehouse_code, part_code),
	CHECK ((quantity > 0 AND status = 'active') OR (quantity = 0 AND status IN ('released','consumed')))
)
-- next
CREATE INDEX ix_reservation_stock ON inventory_reservations (warehouse_code, part_code)
-- next
CREATE TABLE order_events (
	id VARCHAR(64) NOT NULL,
	order_id VARCHAR(64),
	purchase_id VARCHAR(64),
	tool_run_id VARCHAR(64),
	version INTEGER NOT NULL,
	kind VARCHAR(128) NOT NULL,
	status VARCHAR(128) NOT NULL,
	details JSON NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CHECK ((order_id IS NULL) <> (purchase_id IS NULL) AND version > 0),
	UNIQUE (order_id, version),
	UNIQUE (purchase_id, version),
	FOREIGN KEY(order_id) REFERENCES sales_orders (id),
	FOREIGN KEY(purchase_id) REFERENCES purchase_orders (id),
	FOREIGN KEY(tool_run_id) REFERENCES tool_executions (id)
)
-- next
CREATE INDEX ix_order_events_order_id ON order_events (order_id)
-- next
CREATE INDEX ix_order_events_purchase_id ON order_events (purchase_id)
-- next
CREATE INDEX ix_order_events_tool_run_id ON order_events (tool_run_id)
-- next
CREATE FUNCTION reject_ledger_edit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger is append only' USING ERRCODE = '23514';
END $$
-- next
CREATE TRIGGER immutable_inventory_movements BEFORE UPDATE OR DELETE OR TRUNCATE ON inventory_movements FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_edit()
-- next
CREATE TRIGGER immutable_order_events BEFORE UPDATE OR DELETE OR TRUNCATE ON order_events FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_edit()
-- next
CREATE FUNCTION check_sales_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.version <> OLD.version + 1 OR OLD.status IN ('fulfilled','cancelled')
       OR (NEW.status <> OLD.status AND NOT (
           (OLD.status = 'open' AND NEW.status IN ('reserved','cancelled'))
        OR (OLD.status = 'reserved' AND NEW.status IN ('open','partial','fulfilled','cancelled'))
        OR (OLD.status = 'partial' AND NEW.status = 'fulfilled'))) THEN
        RAISE EXCEPTION 'invalid order version or transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$
-- next
CREATE TRIGGER sales_transition BEFORE UPDATE ON sales_orders FOR EACH ROW EXECUTE FUNCTION check_sales_transition()
-- next
GRANT SELECT ON ALL TABLES IN SCHEMA industrial TO agent_user
-- next
GRANT INSERT ON sales_orders, sales_order_lines, inventory_reservations, inventory_movements, order_events, incoming_emails, agent_executions, tool_executions, idempotency_records TO agent_user
-- next
GRANT UPDATE ON sales_orders, sales_order_lines, inventory_reservations, inventory, shipments TO agent_user
