# How did a 3.20 USDT gain become a 0.15 USDT loss?

[简体中文](TRADE_CHECK.zh-CN.md)

A trade can gain on price and still lose money after fees and funding. Try this two-minute check with the numbers below. You can do it on paper without an account, an API key or a file upload.

## Follow the running total

All amounts are in USDT. This example assumes a fully closed position, one settlement currency and no other cash flows. These illustrative figures do not represent a fee schedule or actual performance.

| Item | Change | Running total |
|---|---:|---:|
| Gross P&L from fill prices | +3.20 | +3.20 |
| Entry fee | −1.50 | +1.70 |
| Exit fee | −1.55 | +0.15 |
| Funding paid | −0.30 | **−0.15** |

The two trading fees cost 3.05 in total. That leaves 0.15 before funding. Paying 0.30 turns the result negative.

**Try changing one detail.** What if you received 0.30 in funding instead?

<details>
<summary>Check your answer</summary>

Add the credit to the subtotal. The result is 0.15 + 0.30 = **+0.45 USDT**. Use the settled funding amount. The quoted rate alone cannot tell you the cash flow.

</details>

## Check a closed trade in AstraQuant

1. In **Trade Ledger**, open a closed trade. Match the instrument, direction, executed quantity and time zone to your statement. Start with a position that has no remaining quantity.
2. Find **Gross PnL**, **Net PnL** and **Fee breakdown**. Check what your statement includes in realized P&L. If it already includes both trading fees and shows +0.15, only the funding payment is missing in this example.
3. Add up the individual fills. If the exit filled in two parts costing 0.60 and 0.95, use their sum of 1.55 **once**. Do not add the order total again. Check each fill for its actual fee and currency.
4. Record costs as negative and credits as positive. Include only settled funding attributable to this position. Keep different currencies separate. Mark missing amounts as unknown.
5. Compare the result with the statement for the same trade. If you started from actual fill prices, slippage is already reflected in those prices.

## If the numbers still differ

| Difference in this example | What to check first |
|---|---|
| 3.05 | Did you deduct both fees from an amount that already included them? |
| 1.55 | Did you count the exit order as well as its individual fills? |
| 0.30 | Did you miss a funding settlement or use a different time window? |
| 0.60 | Did you enter a funding payment as a credit, or vice versa? |

Use these differences as clues. Check the original entries before drawing a conclusion. If you need help, describe the field and use invented numbers. Keep statements, account identifiers, order IDs and keys private.
