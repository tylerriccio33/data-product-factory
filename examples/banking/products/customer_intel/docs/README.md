# customer_intel

## Purpose

The single trusted description of each active retail customer. It joins the core system of record,
payment activity, digital sessions, and servicing cases, so that consumers don't each re-derive
balances and activity windows with subtly different rules.

## Grain

`customer_profile` has one row per customer whose relationship is still open. `product_holdings`
has one row per customer in `customer_profile` and product type that they hold in a non-closed
account.

## Usage

Find checking customers with no credit card, for a cross-sell campaign:

```sql
SELECT p.customer_id, p.deposit_balance
FROM product.customer_intel.customer_profile AS p
WHERE p.open_account_count > 0
  AND p.card_limit = 0
```

`customer_profile.card_utilization` is NULL, rather than zero, for customers with no card limit.
Average it only across customers who actually have a card.

All windows (`customer_profile.spend_90d_amount`, `customer_profile.session_count_30d`) are
measured back from the build's logical clock, not from when you query the table.

## Limitations

- Pending and reversed transactions are excluded, so very recent spend is understated.
- Cases with a blank customer reference can't be attributed and don't count as complaints.
- `customer_profile.age_band` is derived from date of birth, so it is pii, and must not be used in credit decisions.
- Balances reflect the nightly core load, while activity columns are fresher.
