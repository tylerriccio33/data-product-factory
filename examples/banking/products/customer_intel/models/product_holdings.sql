-- One row per customer and product type they currently hold, for cross-sell and basket analysis.
SELECT
  customer_id,
  product_type,
  cast(count(*) AS BIGINT) AS account_count,
  cast(sum(current_balance) AS DECIMAL(18, 2)) AS total_balance,
  cast(min(opened_at) AS TIMESTAMP(6)) AS first_opened_at
FROM source.core.accounts
WHERE status <> 'closed'
GROUP BY customer_id, product_type
