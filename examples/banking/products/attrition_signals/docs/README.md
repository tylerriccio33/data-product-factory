# attrition_signals

## Purpose

Explainable signals that a customer may be leaving, for retention outreach and as attrition model
inputs. Each signal is a plain boolean, so anyone can see why a customer was flagged.

## Grain

`attrition_features` has one row per customer in `customer_intel`, which means one row per customer
whose relationship is still open.

## Usage

Find high-risk customers with meaningful deposits:

```sql
SELECT customer_id, deposit_balance, warning_sign_count
FROM product.attrition_signals.attrition_features
WHERE attrition_band = 'high'
  AND deposit_balance >= 10000
```

## Limitations

- `attrition_features.attrition_band` is a transparent rule, not a calibrated probability.
- It must not be used for credit or pricing decisions, and it deliberately has no demographics.
- A customer who never transacted has NULL in `attrition_features.days_since_last_txn`, and is
  still flagged as dormant.
