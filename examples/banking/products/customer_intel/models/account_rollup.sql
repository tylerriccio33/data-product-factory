-- Open-account position per customer. Closed accounts don't count toward any balance.
SELECT
  customer_id,
  COUNT_IF(status <> 'closed') AS open_account_count,
  SUM(CASE WHEN product_type IN ('checking', 'savings') AND status <> 'closed'
    THEN current_balance ELSE 0 END) AS deposit_balance,
  SUM(CASE WHEN product_type IN ('mortgage', 'personal_loan') AND status <> 'closed'
    THEN current_balance ELSE 0 END) AS loan_balance,
  SUM(CASE WHEN product_type = 'credit_card' AND status <> 'closed'
    THEN current_balance ELSE 0 END) AS card_balance,
  SUM(CASE WHEN product_type = 'credit_card' AND status <> 'closed'
    THEN credit_limit ELSE 0 END) AS card_limit
FROM source.core.accounts
GROUP BY customer_id
