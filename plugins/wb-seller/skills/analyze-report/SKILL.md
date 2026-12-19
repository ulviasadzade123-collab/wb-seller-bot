---
name: analyze-report
description: >
  This skill should be used when the user uploads or pastes a CSV/Excel file or text from the WB Telegram bot
  (/profit, /stock, /logistics, /queries, /usn) or a Wildberries export, or asks to "analyze this report",
  "bu faylı analiz et", "niyə gəlir düşdü", "which products lose money", "what to restock",
  "compare months", "make a chart/dashboard from the report".
metadata:
  version: "0.1.0"
---

# Analyze a bot / WB report

Turn a report into a short list of decisions with money attached. Use the `wb-shop-context` skill for
shop facts and formulas, and `references/bot-commands.md` there for column names.

## Steps

1. **Identify the report.** Match the header row to a bot CSV (profit, stock_plan, logistics, queries) or a WB
   export («Поисковые запросы на WB», «Индекс цен», отчёт о реализации). CSV: `;` separator, decimal comma,
   UTF-8 BOM. State the period and number of products.
2. **Load and clean** with Python/pandas when available: convert decimal commas, drop empty rows,
   keep article + nmId as strings.
3. **Compute the essentials** for the report type:
   - Profit: total net profit, margin, top 10 by profit, all loss-makers, share of profit from top 3
     (concentration risk), products without cost price, profit per pair.
   - Stock: what runs out within the lead time (10 days) and in 2 weeks, restock list grouped by article
     with sizes («37×12, 38×20»), overstock (>120 days), dead stock, FBS share.
   - Logistics: logistics + reverse as % of реализация, products where logistics > 25% of price,
     reverse-logistics leaders (likely size problems), FBS vs FBW cost per unit.
   - Queries: high-volume WB queries without own products, positions >30, clicks without carts.
   - Two periods (two files): change per product and the 5 biggest movers up/down, with the reason column
     that moved most (price, units, logistics, returns).
4. **Explain causes**, not just numbers: e.g. negative margin + high reverse logistics → returns/size;
   negative margin + low price vs competitor → price; high logistics % + FBS far buyers → keep hits on WB warehouses.
5. **Recommend 3–7 actions** ranked by monthly money impact. For each: product, action, expected effect in ₽,
   and the bot command that does it (`/prices`, `/stock`, `/returns`, `/seo_card <артикул>`, `/ads`).
6. **Visualize on request**: bar chart of profit by product, stacked costs per pair, stock days-left chart.
   Keep charts simple and label rubles.

## Output format

- Language: Azerbaijani; product names and WB terms as in the file.
- Start with 2–3 lines of headline numbers, then the action list, then details/tables if useful.
- Never invent numbers that are not in the file; if something is missing, name the bot command that provides it.
