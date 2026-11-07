-- One row per customer, with explainable warning signs and a simple rule-based band.
WITH signals AS (
  SELECT
    customer_id,
    deposit_balance,
    CAST(date_diff('day', last_txn_at, dpf_as_of()) AS INTEGER) AS days_since_last_txn,
    CAST(date_diff('day', last_session_at, dpf_as_of()) AS INTEGER) AS days_since_last_session,
    last_txn_at IS NULL OR last_txn_at < date_add('day', -45, dpf_as_of()) AS is_transaction_dormant,
    session_count_30d = 0 AS is_digitally_inactive,
    complaint_count_180d >= 2 AS has_repeat_complaints,
    inflow_90d_amount < spend_90d_amount AS is_net_outflow
  FROM product.customer_intel.customer_profile
)
SELECT
  customer_id,
  CAST(deposit_balance AS DECIMAL(18, 2)) AS deposit_balance,
  days_since_last_txn,
  days_since_last_session,
  CAST(is_transaction_dormant AS BOOLEAN) AS is_transaction_dormant,
  CAST(is_digitally_inactive AS BOOLEAN) AS is_digitally_inactive,
  CAST(has_repeat_complaints AS BOOLEAN) AS has_repeat_complaints,
  CAST(is_net_outflow AS BOOLEAN) AS is_net_outflow,
  CAST(
    IF(is_transaction_dormant, 1, 0) + IF(is_digitally_inactive, 1, 0)
      + IF(has_repeat_complaints, 1, 0) + IF(is_net_outflow, 1, 0)
    AS INTEGER
  ) AS warning_sign_count,
  CAST(
    CASE
      WHEN IF(is_transaction_dormant, 1, 0) + IF(is_digitally_inactive, 1, 0)
        + IF(has_repeat_complaints, 1, 0) + IF(is_net_outflow, 1, 0) >= 3 THEN 'high'
      WHEN IF(is_transaction_dormant, 1, 0) + IF(is_digitally_inactive, 1, 0)
        + IF(has_repeat_complaints, 1, 0) + IF(is_net_outflow, 1, 0) >= 1 THEN 'medium'
      ELSE 'low'
    END AS VARCHAR
  ) AS attrition_band
FROM signals
