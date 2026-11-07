-- One row per customer and product type they currently hold, for cross-sell and basket analysis.
SELECT
  customer_id,
  product_type,
  CAST(COUNT(*) AS BIGINT) AS account_count,
  CAST(SUM(current_balance) AS DECIMAL(18, 2)) AS total_balance,
  CAST(MIN(opened_at) AS TIMESTAMP(6)) AS first_opened_at
FROM source.core.accounts
WHERE status <> 'closed'
GROUP BY customer_id, product_type
