-- Types the raw case export. Blank customer references become NULL and are excluded downstream.
SELECT
  CAST(case_ref AS VARCHAR) AS case_id,
  CAST(NULLIF(TRIM(cust_ref), '') AS VARCHAR) AS customer_id,
  TRY_CAST(opened_ts AS TIMESTAMP(6)) AS opened_at,
  CAST(LOWER(TRIM(topic)) AS VARCHAR) AS topic,
  CAST(UPPER(TRIM(is_complaint)) = 'Y' AS BOOLEAN) AS is_complaint
FROM source.servicing.raw_cases
