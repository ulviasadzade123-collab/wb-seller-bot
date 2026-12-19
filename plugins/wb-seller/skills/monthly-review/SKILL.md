---
name: monthly-review
description: >
  This skill should be used when the user asks for a monthly or weekly business review of the WB shop:
  "ayın yekunu", "итоги месяца", "monthly review", "what to do next month", "plan for the season",
  or uploads several bot CSVs (profit + stock + logistics) at once.
metadata:
  version: "0.1.0"
---

# Monthly review and next-month plan

Combine the bot's reports into one decision document. Use `wb-shop-context` for formulas and
`analyze-report` for reading each file.

## Inputs (ask for what is missing, by bot command)

- `/profit prev` CSV (last month) and, if available, the month before — for change.
- `/stock` CSV — current stock and restock.
- `/logistics` text/CSV — logistics %, FBS vs FBW, far-travelling hits.
- Optional: `/returns` text, `/queries` CSV, `/usn` result (tax due for the quarter).

## Structure of the review (Azerbaijani)

1. **Yekun** — реализация, net profit, margin, change vs previous month; top 3 products and their share.
2. **Pul itkisi** — loss-making products with cause (price / returns / logistics / no cost price) and ₽ lost.
3. **Xərclər** — logistics and reverse logistics % of реализация, storage, penalties; what changed.
4. **Mövsüm və stok** — what will run out in the season, restock list by article/size, what not to restock.
5. **Növbəti ay üçün plan** — 5–8 actions ranked by expected ₽ per month, each with the bot command,
   and a short weekly checklist (Monday: `/brief` + `/stock`; Wednesday: `/kiz_fix`, reviews; Friday: `/profit`).
6. **Vergi** — if the quarter closes this month, remind УСН advance and the amount from `/usn`.

Keep it to one screen of text plus optional tables; no generic advice without numbers.
