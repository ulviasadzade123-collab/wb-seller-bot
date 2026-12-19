# Telegram bot commands (data sources)

| Command | Gives | CSV columns (if any) |
|---|---|---|
| `/profit [prev\|сентябрь\|q3\|год\|30]` | Net profit per product, top / loss-making / no cost price | Артикул; nmId; Продано; Возвраты; Итого шт; Реализация; СПП (платит WB); Комиссия по тарифу; Эквайринг; К перечислению; Логистика; Обратная логистика; Хранение; Приёмка; Перемещение; Штрафы; Удержания; Доплаты; Общие расходы WB; УСН; Себестоимость шт; Себестоимость; Чистая прибыль |
| `/profit <артикул> [период]` | Full calculation for one product | — |
| `/stock [артикул]` | Stock (WB + own FBS), sales rate, days left, restock per size | Артикул; nmId; Размер; Предмет; Остаток WB; Свой склад FBS; Едет от покупателя; Заказов 7 дн.; Заказов 28 дн.; Из них FBS; В день; Хватит дней; Пополнить; Склады |
| `/logistics [дней]` | Logistics per pair, % of price, coefficient, FBS vs FBW delivery cost, districts | Артикул; nmId; Продано; Реализация; Логистика; Обратная логистика; На пару; % от реализации; Средний коэф. склада |
| `/returns [дней]` | Return rate per product/size, «маломерит/большемерит» from reviews | — |
| `/prices [дней]` | Price advice from unit economics + «Индекс цен», ✅ button applies | — |
| `/ads [дней]` | Ad campaigns: spend, orders, ДРР, profit after ads | — |
| `/queries` + WB file | WB search queries vs own products | Запрос; Запросов на WB; Изменение; Предмет; Артикул; nmId; Позиция; Частота; Переходы; В корзину; Заказы |
| `/seo_card <артикул>` | New title/description from WB queries, ✅ applies | — |
| `/photos`, `/photo_fix` | Weak photos, AI photo edit | — |
| `/usn`, `/usn_check` | УСН 6% by quarter, weekly reconciliation | — |
| `/risks` | Penalties, returns, cancellations | — |
| `/brief` | Daily 9:45 brief: today's actions | — |
| `/kiz_fix` | КИЗ list with short codes for manual «Сохранить» | — |

CSV files use `;` as separator, decimal comma, UTF-8 with BOM.
