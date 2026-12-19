---
name: wb-shop-context
description: >
  This skill should be used whenever the user talks about their Wildberries shop, WB, "мой магазин",
  products, prices, commission, СПП, logistics, FBS, FBW, УСН, КИЗ / Честный знак,
  returns, or asks "why did profit drop", "is this product profitable", "what should I do on WB".
  It provides the facts about the shop and how WB money actually works, so answers use real numbers.
metadata:
  version: "0.2.0"
---

# Wildberries shop — shop context

Load this context before answering any question about the shop. Answer the owner in **Azerbaijani**;
keep WB terms, product articles and anything meant for WB (card texts, support messages) in **Russian**.

## The shop

- Shop on Wildberries selling footwear and some clothing: сапоги ЭВА, резиновые сапоги, сабо, шлепанцы, галоши, носки.
  Product names, brand and warehouse are described by the owner, not stored here.
- Works mainly **FBS** (ships from own warehouse),
  part of stock on WB warehouses (FBW). Typical FBS share of orders is high — check before advising.
- Tax: **УСН 6% «доходы»**. Tax base = «Вайлдберриз реализовал» (retailAmount: sales − returns),
  **not** the bank payout (forPay). Advance payments by 28.04 / 28.07 / 28.10, only for closed quarters.
- Strong seasonality: autumn/winter queries for сапоги, галоши утепленные, угги, дутики grow 3–10×;
  сабо / шлепанцы fall 70–80% after summer. Always look at the season before suggesting stock or ads.
- Telegram bot (Railway) produces the data: see `references/bot-commands.md`.

## Owner's goals and current numbers

Not stored here. Take live numbers from the bot (`/profit`, `/top`, `/stock`) or the MCP tools
(get_profit, get_stock, get_ads) — never guess them.

## How WB money works (verified on real report rows)

For one sale (example: price 990 ₽, СПП 41.52%, commission 37.5%, acquiring 23.16 ₽):

```
Цена продавца (со скидкой продавца)   990.00   retailPriceWithDisc
СПП — скидка WB покупателю           −411.00   WB pays it, not the seller
Покупатель заплатил (реализация)      579.00   retailAmount  ← УСН base
Комиссия WB 37.5% × 990               371.25   commissionPercent × retailPriceWithDisc
Эквайринг                              23.16   acquiringFee
К перечислению                        595.59   forPay = 990 − 371.25 − 23.16
```

- The report field `ppvzSalesCommission` is **commission minus СПП** — it can be near zero or negative.
  Never call it "the commission"; the real cost is commission by tariff (~30–38% of the seller price).
- Then from forPay subtract: логистика (deliveryService), обратная логистика (returns/cancels),
  хранение, приёмка, перемещение, штрафы, удержания; add доплаты.
- Net profit per product = forPay − WB costs − себестоимость × (sold − returned) − УСН 6% × реализация.
- Margin = net profit ÷ реализация. Benchmarks: >30% very good, 15–30% normal, 0–15% weak, <0 loss.
- Logistics is the biggest cost (recently ~38% of реализация; warehouse coefficient ×1.6–1.7).
  Reverse logistics from returns is the second leak — returns are usually a **size** problem.

## Rules of thumb for advice

1. Base every recommendation on numbers from the bot's reports; if a number is missing, say which
   bot command to run (`/profit`, `/stock`, `/logistics`, `/returns`, `/prices`, `/queries`).
2. Rank actions by money: stock-outs in season > loss-making products > returns/size > logistics > SEO.
3. Never suggest changing prices, cards or ads without showing the expected profit per pair after the change.
4. A product losing money "at any price" (commission + logistics > price) → reduce cost/logistics or delist.
5. КИЗ: WB leaves codes written via API «Без проверки»; the owner fixes codes by hand with «Сохранить»
   (bot sends the short code `01+GTIN+21+serial`). Do not suggest writing КИЗ through the API.
6. Stock planning: rate = 0.6 × orders/day (7 days) + 0.4 × orders/day (28 days);
   restock = rate × (10 days lead + 30 days cover) − (WB stock + own FBS stock).

Detailed glossary of report fields: `references/wb-fields.md`.
