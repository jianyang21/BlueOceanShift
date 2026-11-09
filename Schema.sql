CREATE TABLE Alerts(
    alert_id VARCHAR(255) PRIMARY KEY,
    alert_type VARCHAR(255) NOT NULL,
    visible_ppl JSON,
    created_at TIMESTAMP DEFAULT NOW()
);

