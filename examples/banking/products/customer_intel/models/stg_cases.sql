-- Types the raw case export. Blank customer references become NULL and are excluded downstream.
SELECT
  cast(case_ref AS VARCHAR) AS case_id,
  cast(nullif(trim(cust_ref), '') AS VARCHAR) AS customer_id,
  try_cast(opened_ts AS TIMESTAMP(6)) AS opened_at,
  cast(lower(trim(topic)) AS VARCHAR) AS topic,
  cast(upper(trim(is_complaint)) = 'Y' AS BOOLEAN) AS is_complaint
FROM source.servicing.raw_cases
