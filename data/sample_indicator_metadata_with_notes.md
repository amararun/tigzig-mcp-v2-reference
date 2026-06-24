# Sample: what `list_indicators_in_category` returns

Live snapshot from a real call to `https://api.tigzig.com/v2/categories/us_credit/indicators?compact=false`. Shows the per-row shape including the **`notes`** field where the agent-relevant gotchas live.

## Response shape (per indicator)

```json
{
  "indicator_id": "us_bank_nco_other_qtr",
  "name": "Other Loans Net Charge-Offs",
  "country": "US",
  "source_category": "delinquency",
  "frequency": "quarterly",
  "unit": "thousands_usd",
  "source": "FDIC",
  "source_series_id": "NTLNLSOTHR",
  "seasonally_adjusted": false,
  "first_date": "2011-03-31",
  "last_date": "2025-12-31",
  "record_count": 60,
  "notes": "QUARTERLY (in-period, NOT YTD-cumulative) net charge-offs, $ in thousands. To compute annualized charge-off RATE as a percent: rate_pct = (this_value * 4 / corresponding_loan_balance) * 100. Example: ..."
}
```

## Why the `notes` field is the most important one

`name`, `unit`, `frequency` are not enough to compute correctly. The agent ALSO needs to know:

- Is this value already annualized, or do I need to multiply by 4?
- Is this YTD-cumulative (resets every Q1) or per-period?
- What's the base year? Did the source rebase recently?
- Is this a stock measure (end-of-period) or a flow (in-period)?
- Does the source publish this SA or NSA?
- Has the methodology changed at some point in the series?

The `notes` field is where we capture these. An agent that reads them BEFORE computing is one that doesn't silently misreport. An agent that skips them often produces plausible-looking-but-wrong numbers.

## Real `notes` examples from the live API

`us_bank_nco_other_qtr`:
> QUARTERLY (in-period, NOT YTD-cumulative) net charge-offs, $ in thousands. To compute annualized charge-off RATE as a percent: rate_pct = (this_value * 4 / corresponding_loan_balance) * 100.

`in_net_fdi`:
> India NET Foreign Direct Investment, millions USD, monthly. NEGATIVE value = net OUTFLOW (Indian residents invested abroad exceeded foreigners investing in India). 6+ month publication lag is normal.

`us_yield_curve_10y_2y`:
> 10Y minus 2Y Treasury spread, percentage points, daily. Negative = inverted = classic recession leading indicator (typically 12-18 months ahead).

`us_real_gdp`:
> US Real GDP, billions of chained 2017 USD, quarterly SAAR (Seasonally Adjusted ANNUAL Rate). Already annualized - do NOT multiply by 4.

`in_nifty50_pe`:
> Nifty 50 trailing P/E ratio, daily. METHODOLOGY BREAK: standalone earnings basis pre-April 2021, consolidated earnings basis thereafter (creates a structural step in the series).

`us_manheim_used_vehicle_index`:
> Manheim Used Vehicle Value Index, SA, monthly. Index where Jan 1995=100. Leading indicator for CPI used cars (~2-3 months ahead). Subject to seasonal-factor revisions over a 3-month lookback.

Five different categories of caveat: annualization-recipe, sign convention, leading-indicator behavior, SAAR vs raw, methodology break. None of these are visible from the `name` field alone.

## Where notes live + how to maintain

In the live Tigzig deployment, notes are a column on the `indicator_config` table:

```sql
CREATE TABLE indicator_config (
    indicator       TEXT PRIMARY KEY,
    display_name    TEXT,
    visible         BOOLEAN,
    notes           TEXT,        -- <-- this column
    ...
);
```

Updates are simple SQL:

```sql
UPDATE indicator_config
SET notes = '...'
WHERE indicator = 'us_some_indicator';
```

Single source of truth. One place to edit. Flows through the API automatically.

## Compact mode

Pass `?compact=true` and you get a stripped-down row for token-saving on big categories:

```json
{
  "indicator_id": "us_bank_nco_other_qtr",
  "name": "Other Loans Net Charge-Offs",
  "frequency": "quarterly",
  "last_date": "2025-12-31"
}
```

No notes, no unit, no source. Use this when an agent is searching for indicator ids and will follow up with a full-mode call for the few it actually cares about.
