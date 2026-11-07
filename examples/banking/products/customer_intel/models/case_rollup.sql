-- Complaints in the 180 days before the logical clock, from typed case data.
SELECT
  customer_id,
  count(*) AS complaint_count_180d
FROM stg_cases
WHERE
  is_complaint
  AND customer_id IS NOT NULL
  AND opened_at >= date_add('day', -180, dpf_as_of())
  AND opened_at < dpf_as_of()
GROUP BY customer_id
