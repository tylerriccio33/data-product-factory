-- Posted activity in the 90 days before the logical clock. Pending and reversed rows are ignored.
SELECT
  customer_id,
  count(*) AS txn_count_90d,
  sum(CASE WHEN direction = 'debit' THEN amount ELSE 0 END) AS spend_90d,
  sum(CASE WHEN direction = 'credit' THEN amount ELSE 0 END) AS inflow_90d,
  max(event_at) AS last_txn_at
FROM source.payments.transactions
WHERE
  status = 'posted'
  AND event_at >= date_add('day', -90, dpf_as_of())
  AND event_at < dpf_as_of()
GROUP BY customer_id
