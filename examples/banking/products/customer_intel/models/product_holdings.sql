-- One row per customer and product type they currently hold, for cross-sell and basket analysis.
-- Only customers in customer_profile (open relationship) appear: a closed customer can still own
-- an account that was never closed, and that must not leak a customer_id the profile lacks.
SELECT
  customer_id,
  product_type,
  CAST(COUNT(*) AS BIGINT) AS account_count,
  CAST(SUM(current_balance) AS DECIMAL(18, 2)) AS total_balance,
  CAST(MIN(opened_at) AS TIMESTAMP(6)) AS first_opened_at
FROM source.core.accounts
WHERE status <> 'closed'
  AND customer_id IN (SELECT customer_id FROM customer_profile)
GROUP BY customer_id, product_type
