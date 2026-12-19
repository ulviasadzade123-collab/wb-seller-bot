---
name: card-copy
description: >
  This skill should be used when the user asks to write or improve a Wildberries product card:
  "название карточки", "описание", "SEO", "kart mətni yaz", "размерная сетка", "инфографика тексты",
  answers to reviews or questions ("ответ на отзыв", "rəyə cavab"), or a message to WB support.
metadata:
  version: "0.1.0"
---

# Card texts, reviews and WB support messages

All output that goes to Wildberries is written in **Russian**; explanations to the owner in Azerbaijani.

## Card title and description

1. Collect: subject (предмет), current title, characteristics (material, season, sizes, colour, insulation),
   photos if provided, and search queries (from the WB queries file or `/queries` CSV).
2. Use only queries that truly describe the product. Never add properties the product does not have
   («утепленные», «натуральная кожа», «детские», «ортопедические») — false claims cause returns and WB penalties.
3. Title: up to 60 characters, no brand, no CAPS, no repeated words; type + for whom + key feature
   (season / material / insulation): «Сапоги резиновые женские утепленные высокие».
4. Description: 1000–1800 characters of natural text for the buyer: what it is, material, fit and size advice,
   season/temperature, care, where to wear. Weave in the fitting queries naturally; no keyword lists.
5. Size advice: if returns or reviews say «маломерит», add «рекомендуем брать на размер больше» and the
   insole length per size if known; if «большемерит» — the opposite.
6. Show the result as: new title, description, list of queries used, queries rejected with the reason.
   Mention that `/seo_card <артикул>` in the bot can apply it to WB after ✅.

## Review and question replies

- Polite, short (2–4 sentences), personal: thank, address the exact point, give a concrete tip
  (size, care, how to use), invite to the shop. No templates that ignore the review text.
- Negative review: apologise without arguing, explain the fix (size advice, replacement via WB return),
  never ask to change the rating, never share contacts outside WB.
- Questions about size: answer with insole length / «в размер» / «на размер больше» from the card data.

## Messages to WB support

Formal Russian, facts first: order / nmId / task number, what was done (API method, request without token),
what happened, what is expected, one clear question. Never include API tokens or passwords.
