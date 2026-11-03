CREATE TABLE users (
	id INTEGER NOT NULL, 
	bale_id BIGINT NOT NULL, 
	chat_id BIGINT, 
	first_name VARCHAR(80) NOT NULL, 
	last_name VARCHAR(80) NOT NULL, 
	identity_number VARCHAR(32), 
	phone VARCHAR(16), 
	gender VARCHAR(11), 
	category VARCHAR(17), 
	registered BOOLEAN NOT NULL, 
	approved BOOLEAN NOT NULL, 
	blocked BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (category IS NULL OR category IN ('STUDENT','STAFF','FACULTY','OTHER')), 
	UNIQUE (bale_id), 
	UNIQUE (identity_number), 
	UNIQUE (phone), 
	CONSTRAINT gender CHECK (gender IN ('MALE', 'FEMALE', 'UNDISCLOSED')), 
	CONSTRAINT rolename CHECK (category IN ('SUPER_ADMIN', 'CAFETERIA_MANAGER', 'FINANCIAL_MANAGER', 'CHEF', 'STUDENT', 'STAFF', 'FACULTY', 'OTHER'))
);
CREATE TABLE roles (
	name VARCHAR(17) NOT NULL, 
	PRIMARY KEY (name), 
	CONSTRAINT rolename CHECK (name IN ('SUPER_ADMIN', 'CAFETERIA_MANAGER', 'FINANCIAL_MANAGER', 'CHEF', 'STUDENT', 'STAFF', 'FACULTY', 'OTHER'))
);
CREATE TABLE foods (
	id INTEGER NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	price INTEGER NOT NULL, 
	active BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (price >= 0), 
	UNIQUE (name)
);
CREATE TABLE payment_cards (
	id INTEGER NOT NULL, 
	number VARCHAR(16) NOT NULL, 
	holder VARCHAR(120) NOT NULL, 
	bank VARCHAR(80) NOT NULL, 
	instructions VARCHAR(800) NOT NULL, 
	active BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE settings (
	"key" VARCHAR(80) NOT NULL, 
	value JSON NOT NULL, 
	PRIMARY KEY ("key")
);
CREATE TABLE user_roles (
	user_id INTEGER NOT NULL, 
	role VARCHAR(17) NOT NULL, 
	PRIMARY KEY (user_id, role), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(role) REFERENCES roles (name)
);
CREATE TABLE meal_menus (
	id INTEGER NOT NULL, 
	food_id INTEGER NOT NULL, 
	meal_date DATE NOT NULL, 
	meal VARCHAR(9) NOT NULL, 
	price INTEGER NOT NULL, 
	capacity INTEGER NOT NULL, 
	reserved_count INTEGER NOT NULL, 
	reserve_until DATETIME NOT NULL, 
	cancel_until DATETIME NOT NULL, 
	collection_start DATETIME NOT NULL, 
	collection_end DATETIME NOT NULL, 
	active BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (food_id, meal_date, meal), 
	CHECK (price >= 0 AND capacity >= 0), 
	CHECK (reserved_count >= 0 AND reserved_count <= capacity), 
	CHECK (reserve_until <= collection_start AND cancel_until <= collection_start), 
	CHECK (collection_start < collection_end), 
	FOREIGN KEY(food_id) REFERENCES foods (id), 
	CONSTRAINT meal CHECK (meal IN ('BREAKFAST', 'LUNCH', 'DINNER'))
);
CREATE TABLE tickets (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	sender_id INTEGER NOT NULL, 
	department VARCHAR(17) NOT NULL, 
	subject VARCHAR(150) NOT NULL, 
	status VARCHAR(11) NOT NULL, 
	priority VARCHAR(12) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (priority IN ('NORMAL','HIGH')), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(sender_id) REFERENCES users (id), 
	FOREIGN KEY(department) REFERENCES roles (name), 
	CONSTRAINT ticketstatus CHECK (status IN ('OPEN', 'IN_PROGRESS', 'ANSWERED', 'CLOSED'))
);
CREATE TABLE audit_logs (
	id INTEGER NOT NULL, 
	actor_id INTEGER, 
	action VARCHAR(80) NOT NULL, 
	target VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(actor_id) REFERENCES users (id)
);
CREATE TABLE conversations (
	user_id INTEGER NOT NULL, 
	flow VARCHAR(40) NOT NULL, 
	data JSON NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (user_id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE reservations (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	menu_id INTEGER NOT NULL, 
	status VARCHAR(15) NOT NULL, 
	active_slot VARCHAR(100), 
	amount INTEGER NOT NULL, 
	gender VARCHAR(11) NOT NULL, 
	category VARCHAR(17) NOT NULL, 
	created_at DATETIME NOT NULL, 
	hold_expires_at DATETIME, 
	collected_at DATETIME, 
	staff_verified_at DATETIME, 
	staff_verified_by INTEGER, 
	PRIMARY KEY (id), 
	CHECK (amount >= 0), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(menu_id) REFERENCES meal_menus (id), 
	CONSTRAINT reservationstatus CHECK (status IN ('PENDING_PAYMENT', 'PAYMENT_REVIEW', 'CONFIRMED', 'CANCELLED', 'EXPIRED', 'COLLECTED')), 
	UNIQUE (active_slot), 
	CONSTRAINT gender CHECK (gender IN ('MALE', 'FEMALE', 'UNDISCLOSED')), 
	CONSTRAINT rolename CHECK (category IN ('SUPER_ADMIN', 'CAFETERIA_MANAGER', 'FINANCIAL_MANAGER', 'CHEF', 'STUDENT', 'STAFF', 'FACULTY', 'OTHER')), 
	FOREIGN KEY(staff_verified_by) REFERENCES users (id)
);
CREATE TABLE ticket_messages (
	id INTEGER NOT NULL, 
	ticket_id INTEGER NOT NULL, 
	sender_id INTEGER NOT NULL, 
	body TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	FOREIGN KEY(sender_id) REFERENCES users (id)
);
CREATE TABLE outbox (
	id INTEGER NOT NULL, 
	method VARCHAR(40) NOT NULL, 
	payload JSON NOT NULL, 
	attempts INTEGER NOT NULL, 
	available_at DATETIME NOT NULL, 
	sent_at DATETIME, 
	failed BOOLEAN NOT NULL, 
	actor_id INTEGER, 
	permission VARCHAR(40), 
	ticket_id INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(actor_id) REFERENCES users (id), 
	FOREIGN KEY(ticket_id) REFERENCES tickets (id)
);
CREATE TABLE payments (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	reservation_id INTEGER NOT NULL, 
	card_id INTEGER NOT NULL, 
	expected_amount INTEGER NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	receipt_file_id VARCHAR(512), 
	receipt_hash VARCHAR(64), 
	tracking_number VARCHAR(64), 
	submitted_at DATETIME, 
	reviewed_by INTEGER, 
	reviewed_at DATETIME, 
	rejection_reason VARCHAR(800), 
	needs_refund BOOLEAN NOT NULL, 
	refunded_at DATETIME, 
	refunded_by INTEGER, 
	PRIMARY KEY (id), 
	CHECK (expected_amount > 0), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(reservation_id) REFERENCES reservations (id), 
	FOREIGN KEY(card_id) REFERENCES payment_cards (id), 
	CONSTRAINT paymentstatus CHECK (status IN ('PENDING', 'SUBMITTED', 'APPROVED', 'REJECTED', 'CORRECTION_REQUESTED', 'CANCELLED')), 
	FOREIGN KEY(reviewed_by) REFERENCES users (id), 
	FOREIGN KEY(refunded_by) REFERENCES users (id)
);
CREATE INDEX ix_meal_menus_meal_date ON meal_menus (meal_date);
CREATE INDEX ix_tickets_user_id ON tickets (user_id);
CREATE INDEX ix_tickets_department ON tickets (department);
CREATE INDEX ix_audit_logs_created_at ON audit_logs (created_at);
CREATE INDEX ix_reservations_user_id ON reservations (user_id);
CREATE INDEX ix_reservations_status ON reservations (status);
CREATE INDEX ix_reservations_menu_id ON reservations (menu_id);
CREATE INDEX ix_reservations_hold_expires_at ON reservations (hold_expires_at);
CREATE INDEX ix_ticket_messages_ticket_id ON ticket_messages (ticket_id);
CREATE INDEX ix_outbox_available_at ON outbox (available_at);
CREATE INDEX ix_payments_receipt_hash ON payments (receipt_hash);
CREATE INDEX ix_payments_user_id ON payments (user_id);
CREATE INDEX ix_payments_reservation_id ON payments (reservation_id);
CREATE INDEX ix_payments_tracking_number ON payments (tracking_number);
CREATE INDEX ix_payment_queue ON payments (status, submitted_at, id);