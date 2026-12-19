# wb-seller — Claude plugin for Wildberries shop

Claude Desktop / Cowork / Claude Code plugin: Claude knows the shop, how WB money works (commission, СПП,
logistics, УСН 6%), reads the Telegram bot's CSV reports and writes card texts.

## Skills

| Skill | When it is used |
|---|---|
| `wb-shop-context` | Any question about the shop, WB fees, profit, FBS/FBW, УСН, КИЗ — loads shop facts and formulas |
| `analyze-report` | A bot CSV (`/profit`, `/stock`, `/logistics`, `/queries`) or WB export is uploaded — headline numbers, causes, ranked actions, charts |
| `card-copy` | Card title/description/size advice, review and question replies, WB support messages (in Russian) |
| `monthly-review` | Month/week review from several reports + next-month plan |

No connectors and no credentials: data comes from files the owner uploads.

## Install

- **Claude Desktop / Cowork:** upload `wb-seller.plugin` (Settings → Plugins) or accept it from the chat.
- **Claude Code:**
  ```
  claude plugin marketplace add ulviasadzade123-collab/wb-seller-bot
  claude plugin install wb-seller@wb-seller-bot
  ```
