-- The wide table: one row per customer who has not closed their relationship.
SELECT
  c.customer_id,
  c.full_name,
  c.email,
  c.state,
  c.segment,
  cast(
    CASE
      WHEN date_diff('year', c.date_of_birth, cast(dpf_as_of() AS DATE)) < 30 THEN 'under_30'
      WHEN date_diff('year', c.date_of_birth, cast(dpf_as_of() AS DATE)) < 50 THEN '30_to_49'
      WHEN date_diff('year', c.date_of_birth, cast(dpf_as_of() AS DATE)) < 65 THEN '50_to_64'
      WHEN c.date_of_birth IS NOT NULL THEN '65_plus'
    END AS VARCHAR
  ) AS age_band,
  cast(date_diff('day', c.onboarded_at, dpf_as_of()) AS INTEGER) AS tenure_days,
  cast(coalesce(a.open_account_count, 0) AS BIGINT) AS open_account_count,
  cast(coalesce(a.deposit_balance, 0) AS DECIMAL(18, 2)) AS deposit_balance,
  cast(coalesce(a.loan_balance, 0) AS DECIMAL(18, 2)) AS loan_balance,
  cast(coalesce(a.card_balance, 0) AS DECIMAL(18, 2)) AS card_balance,
  cast(coalesce(a.card_limit, 0) AS DECIMAL(18, 2)) AS card_limit,
  cast(
    CASE
      WHEN a.card_limit > 0 THEN cast(a.card_balance AS DOUBLE) / cast(a.card_limit AS DOUBLE)
    END
    AS DOUBLE
  ) AS card_utilization,
  cast(coalesce(t.txn_count_90d, 0) AS BIGINT) AS txn_count_90d,
  cast(coalesce(t.spend_90d, 0) AS DECIMAL(18, 2)) AS spend_90d_amount,
  cast(coalesce(t.inflow_90d, 0) AS DECIMAL(18, 2)) AS inflow_90d_amount,
  t.last_txn_at,
  cast(coalesce(d.session_count_30d, 0) AS BIGINT) AS session_count_30d,
  d.last_session_at,
  cast(coalesce(s.complaint_count_180d, 0) AS BIGINT) AS complaint_count_180d
FROM source.core.customers AS c
LEFT JOIN account_rollup AS a ON a.customer_id = c.customer_id
LEFT JOIN transaction_rollup AS t ON t.customer_id = c.customer_id
LEFT JOIN digital_rollup AS d ON d.customer_id = c.customer_id
LEFT JOIN case_rollup AS s ON s.customer_id = c.customer_id
WHERE c.closed_at IS NULL
