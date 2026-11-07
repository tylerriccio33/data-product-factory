-- Authenticated sessions in the 30 days before the logical clock.
SELECT
  customer_id,
  count(*) AS session_count_30d,
  max(started_at) AS last_session_at
FROM source.digital.sessions
WHERE
  started_at >= date_add('day', -30, dpf_as_of())
  AND started_at < dpf_as_of()
GROUP BY customer_id
