CREATE TABLE users (
	id INTEGER NOT NULL, 
	telegram_id BIGINT NOT NULL, 
	username VARCHAR, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	full_name VARCHAR, 
	phone VARCHAR, 
	blocked BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (telegram_id), 
	UNIQUE (phone)
);

CREATE TABLE rounds (
	id INTEGER NOT NULL, 
	status VARCHAR NOT NULL, 
	seed VARCHAR NOT NULL, 
	PRIMARY KEY (id)
);

CREATE TABLE wallets (
	user_id INTEGER NOT NULL, 
	balance INTEGER NOT NULL, 
	PRIMARY KEY (user_id), 
	CONSTRAINT ck_wallet_balance CHECK (balance >= 0), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE wallet_ledger (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	delta INTEGER NOT NULL, 
	entry_type VARCHAR NOT NULL, 
	reference_id VARCHAR NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_ledger_type CHECK (entry_type IN ('DEPOSIT_APPROVAL', 'SPEND', 'ADJUSTMENT')), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	UNIQUE (reference_id)
);

CREATE INDEX ix_wallet_ledger_user_id ON wallet_ledger (user_id);

CREATE TRIGGER wallet_ledger_no_update BEFORE UPDATE ON wallet_ledger BEGIN SELECT RAISE(ABORT, 'wallet_ledger is append-only'); END;

CREATE TRIGGER wallet_ledger_no_delete BEFORE DELETE ON wallet_ledger BEGIN SELECT RAISE(ABORT, 'wallet_ledger is append-only'); END;

CREATE TABLE deposit_requests (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	provider VARCHAR NOT NULL, 
	tx_ref VARCHAR NOT NULL, 
	claimed_amount INTEGER NOT NULL, 
	verified_amount INTEGER, 
	proof_file_id VARCHAR, 
	proof_mime VARCHAR, 
	status VARCHAR NOT NULL, 
	reviewed_by VARCHAR, 
	reviewed_at DATETIME, 
	reject_reason VARCHAR, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_deposit_provider_tx UNIQUE (provider, tx_ref), 
	CONSTRAINT ck_deposit_status CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')), 
	CONSTRAINT ck_deposit_claimed CHECK (claimed_amount > 0), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_deposit_requests_user_id ON deposit_requests (user_id);

CREATE INDEX ix_deposit_status ON deposit_requests (status, id);

CREATE TABLE payments (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	kind VARCHAR NOT NULL, 
	amount INTEGER NOT NULL, 
	status VARCHAR NOT NULL, 
	reference VARCHAR NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_payments_user_id ON payments (user_id);

