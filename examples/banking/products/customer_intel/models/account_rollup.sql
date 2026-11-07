-- Open-account position per customer. Closed accounts don't count toward any balance.
SELECT
  customer_id,
  count_if(status <> 'closed') AS open_account_count,
  sum(CASE
    WHEN product_type IN ('checking', 'savings') AND status <> 'closed'
      THEN current_balance
    ELSE 0
  END) AS deposit_balance,
  sum(CASE
    WHEN product_type IN ('mortgage', 'personal_loan') AND status <> 'closed'
      THEN current_balance
    ELSE 0
  END) AS loan_balance,
  sum(CASE
    WHEN product_type = 'credit_card' AND status <> 'closed'
      THEN current_balance
    ELSE 0
  END) AS card_balance,
  sum(CASE
    WHEN product_type = 'credit_card' AND status <> 'closed'
      THEN credit_limit
    ELSE 0
  END) AS card_limit
FROM source.core.accounts
GROUP BY customer_id
