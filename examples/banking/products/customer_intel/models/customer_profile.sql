-- The wide table: one row per customer who has not closed their relationship.
SELECT
  c.customer_id,
  c.full_name,
  c.email,
  c.state,
  c.segment,
  CAST(
    CASE
      WHEN date_diff('year', c.date_of_birth, CAST(dpf_as_of() AS DATE)) < 30 THEN 'under_30'
      WHEN date_diff('year', c.date_of_birth, CAST(dpf_as_of() AS DATE)) < 50 THEN '30_to_49'
      WHEN date_diff('year', c.date_of_birth, CAST(dpf_as_of() AS DATE)) < 65 THEN '50_to_64'
      WHEN c.date_of_birth IS NOT NULL THEN '65_plus'
    END AS VARCHAR
  ) AS age_band,
  CAST(date_diff('day', c.onboarded_at, dpf_as_of()) AS INTEGER) AS tenure_days,
  CAST(COALESCE(a.open_account_count, 0) AS BIGINT) AS open_account_count,
  CAST(COALESCE(a.deposit_balance, 0) AS DECIMAL(18, 2)) AS deposit_balance,
  CAST(COALESCE(a.loan_balance, 0) AS DECIMAL(18, 2)) AS loan_balance,
  CAST(COALESCE(a.card_balance, 0) AS DECIMAL(18, 2)) AS card_balance,
  CAST(COALESCE(a.card_limit, 0) AS DECIMAL(18, 2)) AS card_limit,
  CAST(
    CASE WHEN a.card_limit > 0 THEN CAST(a.card_balance AS DOUBLE) / CAST(a.card_limit AS DOUBLE) END
    AS DOUBLE
  ) AS card_utilization,
  CAST(COALESCE(t.txn_count_90d, 0) AS BIGINT) AS txn_count_90d,
  CAST(COALESCE(t.spend_90d, 0) AS DECIMAL(18, 2)) AS spend_90d_amount,
  CAST(COALESCE(t.inflow_90d, 0) AS DECIMAL(18, 2)) AS inflow_90d_amount,
  t.last_txn_at,
  CAST(COALESCE(d.session_count_30d, 0) AS BIGINT) AS session_count_30d,
  d.last_session_at,
  CAST(COALESCE(s.complaint_count_180d, 0) AS BIGINT) AS complaint_count_180d
FROM source.core.customers AS c
LEFT JOIN account_rollup AS a ON a.customer_id = c.customer_id
LEFT JOIN transaction_rollup AS t ON t.customer_id = c.customer_id
LEFT JOIN digital_rollup AS d ON d.customer_id = c.customer_id
LEFT JOIN case_rollup AS s ON s.customer_id = c.customer_id
WHERE c.closed_at IS NULL
