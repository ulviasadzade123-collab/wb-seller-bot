# WB Seller Bot

Telegram bot for semi-automatic Wildberries replies.

- Cavabsız rəyləri Telegram-a gətirir.
- Cavabsız sualları Telegram-a gətirir.
- Cavabları rus dilində təklif edir.
- Yalnız `✅ Отправить` düyməsinə basdıqdan sonra Wildberries-ə göndərir.
- `✏️ Изменить` ilə cavabı əvvəlcə dəyişmək olar.

## Setup
1. `.env.example` faylını `.env` kimi kopyala.
2. Telegram token, WB API token və Telegram user ID-ni yaz.
3. `pip install -r requirements.txt`
4. `python bot.py`

Bütün dəyişənlərin siyahısı və default dəyərləri — `.env.example`.

### Xəta bildirişləri
Komanda və ya düymə işlənəndə gözlənilməz xəta olsa, bot admin-ə qısa mesaj göndərir (xətanın növü, faylı və sətri).
Eyni xəta 10 dəqiqədə bir dəfədən çox gəlmir; fon yoxlamaları (rəylər, FBS, КИЗ) üçün — 3 saatda bir.
Telegram-ın müvəqqəti şəbəkə xətaları göndərilmir. Tam traceback server loqlarındadır.

### Testlər
```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q tests
```
Mənfəət (`profit.py`), УСН (`usn.py`), partiya maya dəyəri və Mini App imzası yoxlanılır.
GitHub-a hər push-da testlər avtomatik işləyir (`.github/workflows/tests.yml`).

## Rəqib axtarışı: eyni məhsullar (brauzer skripti)
Məqsəd — sizin məhsulun **eynisini** (eyni foto/model, başqa satıcı) tapmaq.

1. Botda `/rival_script` — bot `wb_rival_similar.js` göndərir (`/rival_script yeni` — yalnız nəticəsizlər,
   `/rival_script search` — köhnə ad üzrə axtarış).
2. Kompüterdə www.wildberries.ru → Ctrl+Shift+J → skripti yapışdırıb Enter.
3. **Öz istənilən məhsulunuzun kartını** açıb aşağı «Похожие товары»-ya qədər sürüşdürün — skript WB-nin öz
   şəkil əsaslı blok(lar)ının sorğusunu tutur və hər məhsulunuz üçün təkrarlayır (açar bitəndə yenidən kart açmağı istəyir).
4. Yüklənən `wb_rivals.json`-u bota göndərin. Bot satıcı fotolarını **pHash** ilə müqayisə edir (kənarlar kəsilir,
   güzgü də yoxlanır, rəy fotoları istifadə olunmur): 🟢 тот же товар (≤8/64), 🟡 очень похож (≤14/64).
   Öz mağazanızın kartları çıxarılır. `/rivals_track` yalnız 🟢/🟡-ni izləməyə əlavə edir.

## Avtomatik rəqib axtarışı (`/find_rivals`) — proksisiz işləyir
`/find_rivals` serverdən (Railway), proksisiz işləyir: bot hər öz məhsulu üçün WB-nin «похожие» və axtarış
mənbələrindən namizədləri növbə ilə yoxlayır və şəkil, ad və parametrlərə görə qiymətləndirir.

- `/find_rivals` — bütün məhsullar üçün (fonda işləyir, nəticə ayrıca mesajla gəlir)
- `/find_rivals <nmId və ya link>` — bir məhsul üçün
- `/rivals_of <nmId>` — saxlanmış nəticələr, `/rivals_track` — tapılanları gündəlik izləməyə əlavə etmək
- `/rival_probe` — serverdən hansı WB mənbələrinin hazırda əlçatan olduğunu göstərir (✅/❌)

WB mənbələrdən birini bağlasa, bot o birilərini sınayır. Hamısı ❌ olsa — `/rival_script` (brauzer skripti, yuxarıda) həmişə işləyir.

## WB-nin ictimai xidmətləri (proksi lazım deyil)
Axtarışda mövqelər (`/positions`) və `/rival_script` **brauzer skriptləri** ilə işləyir — skript sizin kompüterinizdə,
istənilən ölkədən www.wildberries.ru açıqkən işləyir.
Kartların məlumatı və fotolar WB-nin CDN-indən (basket) birbaşa götürülür — gündəlik rəqib yoxlaması serverdə işləyir.
Satıcı API-ləri (rəylər, kartlar, FBS, statistika) tokenlə istənilən yerdən işləyir.

## Məlumatın saxlanması (vacib)
Bütün məlumat (maya dəyəri, vergi, xərclər, rəqiblər) `BOT_DATA_DIR` (default `/data`) qovluğundadır.
Railway-də bu qovluğa **Volume** qoşulmalıdır (New Volume → Mount path `/data`), yoxsa hər deploy-da silinir.
Volume yoxdursa, bot işə düşəndə xəbərdarlıq göndərir.

- `/cost_ask` — bot hər məhsulun satıcı artikulunu bir-bir göstərir, siz qiyməti yazırsınız (`-` ötür, `стоп` dayan).
- `/cost_template` — bütün məhsulların satıcı artikulu ilə şablon (`ARTİKUL = qiymət  # ad`); `/cost_template yeni` — yalnız qiyməti olmayanlar.
- `/cost_import` — doldurulmuş şablonu, `nmId qiymət` siyahısını və ya CSV faylı göndərmək.
- `/cost_export` — maya dəyərlərini CSV kimi yükləmək (ehtiyat nüsxə).

## Artikullar üzrə gündəlik voronka (23:30)
Hər gün 23:30-da (Yekaterinburq, `FUNNEL_REPORT_HOUR`/`FUNNEL_REPORT_MINUTE`) bot hər satıcı artikulu üçün
**перешли в карточку / добавили в корзину / заказали** göstəricilərini saxlayır və göndərir:
dünənlə və 7 günlük ortalama ilə müqayisə, ən çox artan/azalan artikullar, 3 gün dalbadal artan/düşən sifarişlər,
baxılan amma sifariş edilməyən artikullar. Mənbə: WB sales-funnel v3 (`WB_SEO_API_TOKEN`).
**Sifarişlər** statistika API-dən (`/api/v1/supplier/orders`) götürülür və keçmiş günlərin **eyni saatına qədəri** ilə müqayisə olunur
(WB tətbiqindəki kimi). Bot «Статистика» icazəsi olan tokeni mövcud tokenlər arasında özü axtarır; yoxdursa `WB_API_TOKEN_ALL` (bütün icazələr) və ya `WB_STATS_API_TOKEN` əlavə edin.

- `/funnel` — hesabatı indi almaq (ilk dəfə 8 günlük tarixçə yüklənir, ~3 dəq.)
- `/funnel_art <artikul>` — artikulun son 8 gün üzrə cədvəli

## Səsli hesabatlar (rus dili)
Hesabatlar (voronka, rəylər, maliyyə, tələb, rəqiblər) mətnlə yanaşı **səsli mesaj** kimi də gəlir.
Mətn danışıq dilinə çevrilir (emojisiz, linksiz; ▲/▼ → «рост/падение на N процентов», tarixlər → «16 октября»)
və Microsoft Edge səsləndirməsi (`edge-tts`, pulsuz) ilə oxunur; o işləməsə Google (`gTTS`) istifadə olunur. Xidmət əlçatmaz olsa, mətn hesabatlar adi qaydada gəlir.

- `/voice on` / `/voice off` — açmaq/söndürmək, `/voice test` — sınaq
- Hər səsli mesaj «Докладываю генеральному директору.» ilə başlayır (`VOICE_GREETING` ilə dəyişmək olar, boş — müraciətsiz).
- **Ən təbii səs — Yandex SpeechKit:** `YANDEX_TTS_API_KEY` (servis hesabının API açarı) əlavə olunsa, əvvəl o işlədilir;
  səs `YANDEX_TTS_VOICE` (default `alena`; həmçinin `jane`, `marina`, `dasha`, `filipp`...). Sıra: Yandex → Microsoft → Google.
- `VOICE_NAME` — `ru-RU-SvetlanaNeural` (qadın, default) və ya `ru-RU-DmitryNeural` (kişi); `VOICE_RATE` — sürət (`+5%`)

## Hər выкуп üçün bildiriş
Hər `SALES_POLL_MINUTES` (default 10) dəqiqədən bir bot WB statistikasından (`/supplier/sales`) yeni satışları götürür
və FBS sifarişləri kimi bir mesajda siyahı göndərir: `• Выкуп №N — artikul ölçü — qiymət — tarix saat`
(N — günün neçənci выкупu), qaytarılmalar `• Возврат …`, sonda günün yekunu. İlk işə salmada köhnə satışlar göndərilmir.
`/buyouts` — status və bugünkü yekun, `/buyouts on|off` — açmaq/söndürmək. Token: «Статистика» icazəli (`WB_API_TOKEN_ALL`).

## УСН 6% — vergi rüblər üzrə

`/usn_check` — gəliri həftə-həftə yoxlayır: hər həftəlik WB hesabatının «Продажа − Возврат» cəmini satış statistikası ilə tutuşdurur (son 12 həftə), fərq varsa ⚠️ göstərir. Yeniləmədən sonra bot bu yoxlamanı və `/usn` hesabını bir dəfə özü göndərir.

Yalnız **bitmiş kvartallar** hesablanır (məs. 18.10-da 1–3 kv.); gedən kvartal bitəndən sonra əlavə olunur.

`/usn` (və ya `/tax` → «🧮 Расчёт УСН по кварталам»): hər rüb üçün gəlir, 6% vergi, sığorta haqları ilə azalma
və ödəniləcək avans (son tarixi ilə). Gəlir WB-nin satış hesabatından götürülür (продажи − возвраты, «Вайлдберриз реализовал»: sənin endirimli qiymətin,
WB-nin öz hesabına etdiyi endirimdən əvvəl; WB-nin köçürdüyü məbləğ deyil);
hesabatda hələ olmayan son günlər satış statistikasından təxmini əlavə olunur.

Bot hər səhər 10:00-da yoxlayır və vaxta 5 gün və 1 gün qalmış xatırladır: уведомление (25.04/25.07/25.10),
avans (28.04/28.07/28.10), фиксированные взносы (28.12), декларация və illik vergi (25.04/28.04), 1% (01.07).

Ödədiyin avansı `/tax` → kvartal düyməsi ilə qeyd et — hesabatda ✅ görünəcək.
Railway Variables (istəyə görə): `USN_RATE` (6), `USN_FIXED_CONTRIB` (57390), `USN_EMPLOYEES` (0/1),
`USN_VAT_LIMIT` (20000000).

## Risklər: штрафы, возвраты, отмены (`/risks`)

- **Hər yeni ləğv edilmiş sifariş** (отмена) — hər 30 dəqiqədə yoxlanır, siyahı kimi gəlir.
- **Hər yeni штраф / удержание** — hər gün 10:00-da (Yekaterinburq) WB отчёт реализации-dan yoxlanır, ayrıntıları ilə gəlir:
  məhsul, artikul, nmId, ölçü, səbəb, məbləğ (qəpiklə), sifariş tarixi, anbar, сборочное задание, стикер, hesabat nömrəsi
  və nə etmək lazımdır (məs. qabarit штрафında — paketi ölçüb kartda «Габариты упаковки»-nı düzəltmək).
  Həftəlik və gündəlik hesabatlar birlikdə yoxlanır; eyni штраф ikisində olsa, bir dəfə gəlir.
  Yeni штраф yoxdursa, 10:00 hesabatının əvvəlində «✅ Новых штрафов нет» yazılır. Reklam və abunə удержаниеləri göstərilmir.
- **Возвраты** — hər qaytarma artıq выкуп bildirişlərində gəlir.
- **Hər gün 10:00 hesabat** (və `/risks [gün]`, ən çox 45): son 30 gündə отмен % və возвратов %, əvvəlki 30 günlə müqayisə, штрафlar səbəb üzrə, «рискованные» artikullar (возвраты ≥ 10% və ya отмены ≥ 20%, ən az 3 hal).
- `/risks off` — ani bildirişləri söndürür (gündəlik hesabat qalır), `/risks on` — yandırır.
- İlk işə düşəndə köhnə ləğvlər və штрафlar göndərilmir, yalnız yeniləri.

## Eyni məhsul — süni intellektlə (ИИ)

Rəqib axtarışında bot fotonun piksellərini yox, **fotodakı məhsulun özünü** tutuşdurur: model, forma, detallar
(bağlama, tikiş, altlıq, furnitura), naxış və rəng. Fon, bucaq, model/manekən, üstündəki yazılar fərqli ola bilər.
Hər öz məhsulu üçün WB-nin «Похожие» siyahısından ən yaxşı 16 namizədi Claude yoxlayır; yalnız əmin olduğu
(≥ 85%) eyni məhsullar 🟢 göstərilir.

Railway Variables: `ANTHROPIC_API_KEY` (console.anthropic.com → API Keys). Açar yoxdursa, bot köhnə qayda ilə
(foto eyniliyi) işləyir. Təxmini xərc: 92 məhsulun tam yoxlanışı ~5–10 $.
İstəyə görə: `RIVAL_AI_MIN_CONF` (85), `RIVAL_AI_CANDIDATES` (16), `RIVAL_AI_MODEL`.

## Fotoların təkmilləşdirilməsi (`/photos`)
- `/photos` — 92 kartın hamısını yoxlayır: foto azdır (<5), 8-dən az, video yoxdur, əsas foto 3:4 deyil və ya
  700×900-dən kiçikdir, «перешли в карточку → корзина» konversiyası mağaza ortasının 60%-dən aşağıdır
  (`/funnel` məlumatı, son 14 gün). Siyahı ən çox ehtiyacı olandan başlayır.
- `/photos <артикул>` — ИИ kartın bütün fotolarına baxır: əsas foto (axtarışda kiçik görünəndə), hər slayd,
  hansı slaydlar çatmır və dizayner üçün hazır tapşırıq.
- `/photo_fix <артикул> [№]` — bot fotonu özü redaktə edir: 3:4 (məhsulu kəsmədən), 1200×1600, işıq, kontrast,
  kəskinlik. `PHOTOROOM_API_KEY` varsa: məhsulu ağ fona çıxarır, ИИ işıq və kölgə əlavə edir;
  `… фон <təsvir>` — ИИ fon (məs. «фон светлая ванная»). `/photo_fix top [N]` — ən zəif N məhsulun əsas fotosu.
  `… инфо` — инфографика: fotonun üstünə başlıq və 3–4 üstünlük (mətni Claude kartın məlumatlarından yazır,
  ANTHROPIC_API_KEY lazımdır). Öz mətniniz: `/photo_fix <artikul> [№] инфо Başlıq; üstünlük 1; üstünlük 2`.
- `/card_boost <artikul> [rəqib nmId …]` — kartı ən yaxşı rəqibə (ən çox rəyi olan) oxşadır:
  boş xarakteristikaları rəqiblərin və öz kartın/fotoların məlumatı ilə doldurur (dolu sahələrə toxunmur,
  fərqləri ayrıca göstərir) və bütün fotoları rəqibin üslubunda (plaşka rəngləri, slayd rolları) yaxşılaşdırıb
  yazı əlavə edir. `… харак` — yalnız xarakteristikalar, `… фото` — yalnız fotolar. Rəqiblər verilməsə —
  `/find_rivals` nəticələri və «Индекс цен» hesabatı. WB-də heç nə «✅» düyməsiz dəyişmir.
  Hər nəticə «ДО / ПОСЛЕ» gəlir, WB-yə yalnız «✅ Заменить на WB» düyməsindən sonra yüklənir;
  orijinal saxlanır, «↩️ Вернуть оригинал» ilə qaytarılır. Claude yoxlayır ki, yeni fotoda məhsul dəyişməyib.

## Məhsul üzrə xalis gəlir (`/profit`)
- `/profit` — bu ay; `/profit prev` — keçən ay; `/profit сентябрь` / `2026-08` / `08.2026` — istənilən ay;
  `/profit q` / `q3` — rüb; `/profit год` — 1 yanvardan, aylar üzrə cədvəllə; `/profit 30` — son 30 gün.
  Ən gəlirli 10 məhsul, zərərdə olanlar, себестоимость-u olmayanlar + bütün məhsullar CSV faylında.
- `/profit <артикул> [dövr]` — bir məhsul üzrə tam hesab:
  реализация + СПП (WB ödəyir) − komissiya (tarif) − эквайринг = forPay − logistika − geri logistika −
  saxlama − qəbul − cərimə − tutulmalar − себестоимость − УСН 6% (реализация-dan) = xalis gəlir.
  nmId-siz WB xərcləri (ümumi saxlama və s.) məhsullar arasında реализация payına görə bölünür.
- `/top` — ən çox satılan və ən çox xalis gəlir gətirən məhsullar (default son 30 gün;
  `/top prev` — keçən ay, `/top ноябрь`, `/top q3` və s. — `/profit` ilə eyni dövrlər).
  Göstərir: satış topu (ədəd, pay %, реализация, gəlir), gəlir topu (pay %, ₽/ədəd, marja),
  🏅 hər iki topda olanlar (qalıqda saxla), ⚠️ çox satılıb gəlirsiz olanlar, себестоимость-u olmayanlar.
  Qalıqlarla müqayisə: 🚫 gəlirli, amma qalığı bitmiş məhsullar — ayda nə qədər gəlir itirilir
  (dövrdəki satış 30 günə × bir ədədin gəliri); ⏳ tədarük çatana qədər (`STOCK_LEAD_DAYS`) bitəcəklər;
  📏 gəlirli, amma sifariş olunan ölçüləri bitmiş məhsullar.
  Hər ayın 1-i saat 10:10 (Yekaterinburq) keçən ayın topu avtomatik gəlir; söndürmək: `TOP_MONTHLY=off`.

## КИЗ: avtomatik xəbərdarlıq
WB API ilə yazılan КИЗ-i yoxlamır («Без проверки»): imtinada məhsul satıcıya qayıdır. Ona görə bot kodu özü yazmır.
Hər 15 dəqiqədən bir (`KIZ_WATCH_MINUTES`) yığımdakı sifarişlərə baxır, 91 quyruğu olan yeni КИЗ görəndə
qısa kodu kopyalanan formada göndərir — kabinetdə yapışdırıb «Сохранить» basmaq qalır. Söndürmək: `KIZ_WATCH=off`.
`/kiz_fix full <задание>` — tam kod GS ilə; `/kiz_fix curl <задание>` — WB dəstəyi üçün sorğu.

## Axtarış sorğuları: WB vs sənin məhsulların (`/queries`)
- Kabinetdən «Поисковые запросы на WB» faylını (xlsx və ya zip) bota göndər — bot sənin kartlarının
  predmetləri (сапоги, сабо, галоши…) üzrə sorğuları saxlayır və trendləri göstərir.
- `/queries [gün]` — bot WB API-dən sənin məhsullarının sorğularını çəkir (Джем + `WB_SEO_API_TOKEN`) və müqayisə edir:
  🔴 WB-də populyar, sən yoxsan; 🟡 30-cu yerdən aşağı; 💸 klik var, səbət yox; 🟢 sifariş gətirən. CSV-də hamısı.
- `/queries_test` — WB API cavabının diaqnostikası.

## FBW: qəbul slotları
- `/slots [anbar]` — anbarda/SC-də qarşıdakı 14 gün üçün qəbul əmsalları (default «Коледино», Короба + Монопаллеты; `супер`, `qr`, `короб`, `паллет` — növ seçmək):
  hansı gün yer var, pulsuz (0) və ya pullu (×N). Saxta tədarük yaratmağa ehtiyac yoxdur.
- `/slots_watch <anbar> [maks. əmsal]` — saatda bir yoxlayır (baza token üçün WB limiti — saatda 1 sorğu), yeni tarix açılan kimi yazır
  (default pullu da daxil olmaqla istənilən qəbul; `бесплатно` — yalnız pulsuz, rəqəm — maks. əmsal). `/slots_watch off` — söndür.
- Mənbə: WB «Тарифы» API — `common-api…/api/tariffs/v1/acceptance/coefficients` (köhnə supplies-api ünvanı söndürülüb, ehtiyat kimi qalır).
- Railway Variables: `WB_SUPPLY_TOKEN` (`WB_SUPPLIES_API_TOKEN` da olar) və `WB_API_TOKEN` — növbə ilə yoxlanılır.
  `SLOTS_WATCH_MINUTES` — yoxlama intervalı (default 60). Bütün anbarlar bir sorğu ilə alınır və 55 dəq keşdə saxlanılır.
- Hər gün saat 11:00-da (Yekaterinburq) bot `/slots` hesabatını özü göndərir: `SLOTS_DAILY_HOUR` (default 11, `off` — söndür).


## Stok və tədarük planı (`/stock`)
- `/stock` — hansı məhsul/ölçü bitəcək, WB-yə neçə cüt göndərmək lazımdır, artıq və satılmayan stok (+ CSV).
- `/stock <артикул>` — ölçülər üzrə: qalıq, 7/28 gün sifariş, neçə günə çatır, nə göndərmək, anbarlar.
- Hər gün 9:30 (Yekaterinburq) təcili siyahı: tədarük çatana qədər bitəcək ölçülər (`STOCK_DAILY=off`).
- Satış sürəti = 0,6 × son 7 gün + 0,4 × son 28 gün; lazım = sürət × (`STOCK_LEAD_DAYS`=10 + `STOCK_COVER_DAYS`=30) − qalıq.

## Logistika (`/logistics [gün]`)
- Hər məhsul üzrə: bir cütə düşən logistika + geri logistika, qiymətin neçə %-i, anbar əmsalı (×2.25 və s.).
- Qiymətin `LOGISTICS_WARN_PCT` (25%) faizindən çox logistika olan məhsullar.
- Lokalizasiya indeksi: sifarişlərin neçə %-i alıcının öz federal dairəsindəki anbardan göndərilib.
- Dairələr üzrə: sifariş %-i və stok %-i — hansı anbarlara göndərmək lazımdır.

## Qabaritlər (`/dims`, `/dims_set`)
- `/dims [gün]` — hər məhsulun kartdakı həcmi (litr), bir çatdırılmanın qiyməti və выкуп; həcmi oxşar məhsullardan böyük olanları qeyd edir.
- `/dims_set <артикул> <Д> <Ш> <В> [вес кг]` — kartda qabaritləri dəyişir (sm, qablaşdırma ilə çəki kq-la).
  Bir neçə məhsul — vergüllə: `/dims_set Вега-1,Вега-2 30 20 3 0.35`. Əvvəlcə «было → стало» göstərir, «✅ Сохранить в WB» basanda göndərir.
  Kart WB-də yenidən yoxlamaya gedir: Честный знак məhsulunda (corab, ayaqqabı) yalnız WB баркод-ları (20…) varsa, kart bloklana bilər — bot xəbərdarlıq edir; əvvəlcə kartda GTIN баркод-u (GTIN-in əvvəlindəki 0 olmadan) əlavə edin.

## Баркод = GTIN (Честный знак) (`/barcodes`, `/barcode_add`)
- Markalanan məhsulda (ayaqqabı, corab) kartda Честный знак GTIN-i ilə eyni баркод olmalıdır, yoxsa WB kartı bloklayır
  («Код GTIN не заполнен…»). GTIN 14 rəqəmdir (0 ilə başlayır), WB-də баркод — həmin rəqəmlər 0-sız.
- `/barcodes <артикул>` — ölçülər və баркод-lar; GTIN-i olmayan ölçülər ⚠️ ilə.
- `/barcode_add <артикул> <ölçü>=<GTIN> …` — ölçülərə GTIN баркод-u əlavə edir (köhnə `20…` qalır — anbardakı mal onunla).
  Ölçü — satıcı ölçüsü və ya rus ölçüsü: `/barcode_add Вега-2 23=04601234567890 25=04601234567891`.
  Qabaritlərlə bir yerdə (kart bir dəfə yoxlamaya gedir): `/barcode_add 4321 41=0460… 42=0460… габ 33 22 12 0.9`.
  GTIN-in nəzarət rəqəmi yoxlanır, başqa kartdakı баркод və təkrar əlavə edilmir; «было → стало» + təsdiq.

## Qaytarmalar və ölçü (`/returns [gün]`)
- Hər məhsul və ölçü üzrə qaytarma faizi (90 gün), rəylərdə «маломерит/большемерит» səsləri (WB `matchingSize` + sözlər).
- Nəticə: «маломерит — kartda "берите на размер больше" yazın», problemli ölçülər (qaytarma ≥15%).

## Qiymətlər (`/prices [gün]`)
- Real vahid iqtisadiyyatı (`/profit` ilə eyni hesab) + WB-dəki cari qiymətlər + «Индекс цен» faylı.
- 🔴 zərərli / marjası `PRICE_MIN_MARGIN` (15%) altında — normal marja üçün qiymət (bir dəfədə ≤30%);
  🟠 «Дорого», amma marja böyükdür — rəqibin qiymətinə endirmək olar.
- Hər təklifin altında «✅ Поставить N ₽» — WB-də qiymət yalnız düymədən sonra dəyişir (endirim faizi saxlanır).
- Token: «Цены и скидки» icazəsi olan token (`WB_PRICES_API_TOKEN` və ya `WB_API_TOKEN_ALL`).

## Reklam (`/ads [gün]`)
- WB «Продвижение» API: hər kampaniya üzrə xərc, klik, sifariş, ДРР.
- Reklamdan xalis nəticə = sifarişlər × bir cütün xalis gəliri (`/profit`) − reklam xərci.
- 🔴 reklam gəliri yeyir → «⏸ Остановить» düyməsi (yalnız basanda dayanır); 🟢 özünü artıqlaması ilə ödəyir.
- `/ads_test` — API cavabının diaqnostikası. Token: «Продвижение» icazəli (`WB_ADV_API_TOKEN` və ya `WB_API_TOKEN_ALL`).

## Kart SEO (`/seo_card <артикул>`)
- Bota yüklənmiş «Поисковые запросы на WB» faylından kartın predmeti üzrə 60 sorğu + kartın fotoları/xüsusiyyətləri.
- Claude yalnız məhsula uyğun sorğuları seçir (olmayan xüsusiyyət əlavə etmir), yeni ad (≤60 simvol) və təsvir yazır.
- «✅ Применить» — WB-də yenilənir; uyğun olmayan sorğular səbəbi ilə göstərilir.

## Səhər brifinqi (`/brief`, hər gün 9:45)
- Bot özü bütün məlumatlara baxır: dünənki sifarişlər, bitən stok, 14 günlük xalis gəlir və zərərli məhsullar,
  qiymət təklifləri; bazar ertəsi — logistika və qaytarmalar.
- Claude bunları 5–7 konkret addıma çevirir (hansı məhsul, nə qədər, hansı əmrlə). Bot özü heç nəyi dəyişmir.
- `BRIEF=off` — söndürmək (onda `/stock`-un təcili siyahısı ayrıca 9:30-da gəlir); `BRIEF_HOUR`/`BRIEF_MINUTE`.
- FBS: sifarişlərin payı, öz anbarının dairəsi (anbar adından və ya `FBS_OKRUG`, məs. `Уральский`), alıcıların dairələri,
  FBS və FBW çatdırılmasının 1 ədədə qiyməti və tez-tez uzağa gedən hit məhsullar (bir hissəsini WB anbarında saxlamaq + aylıq qənaət).

## Axtarışda mövqelər (`/positions [N] [söz]`, «Джем» olmadan)

WB axtarışı yalnız real brauzerə cavab verir (wbaas qoruması: serverdən, proksidən, hətta evdən curl ilə 403).
Ona görə yoxlama brauzerdə gedir, `/rival_script` kimi:
1. `/positions` (və ya `/positions 50`, `/positions сапоги`) — bot N sorğu (default 30) üçün skript göndərir:
   hər predmetinizdən, kartınız çox olan predmetlərdən daha çox; söz yazsanız — yalnız o sözlə olan sorğular;
   artikul yazsanız (`/positions 1001-1`) — yalnız o mal, öz predmetinin sorğuları, başqa cins/uşaq sorğuları çıxılır.
2. www.wildberries.ru → Ctrl+Shift+J → skripti yapışdırın → saytda istənilən sözü axtarın.
3. Skript ilk 300 nəticədə sizin kartları tapır və `wb_positions.json` yükləyir → faylı bota göndərin.
4. Bot: mövqe, keçən yoxlamadan dəyişiklik (↑/↓), malınız olmayan tez-tez axtarılan sorğular + CSV.

Başqa brendlərin və başqa malların sorğuları çıxarılır (nordman, hunter, kari, болотники…); siyahını artırmaq: `POSITIONS_EXCLUDE=söz1,söz2`.
**Bir düymə ilə (`/positions_auto`):** Tampermonkey skripti — wildberries.ru-da sağ altda «🔎 Позиции» düyməsi;
basanda planı botdan götürür, saytda axtarışı özü açır, mövqeləri yoxlayır və nəticəni birbaşa bota göndərir
(Console və fayl lazım deyil). Linkdə gizli açar var; `/positions_auto new` — yeni açar. Panel (`WEBAPP_URL`) qurulmuş olmalıdır.
`/positions_titles` — növbəti düymə basışı hər kartı öz adı ilə axtarır: hər məhsul öz adında neçənci yerdədir.
Hər düymə: ən vacib `POSITIONS_CORE` (40) sorğu 3 səhifə + növbəti sorğular 1 səhifə (ilk 100), cəmi `POSITIONS_BATCH` (500);
növbəti basış qaldığı yerdən davam edir — bütün sorğular bir neçə basışda yoxlanır (WB robot saymasın deyə).
Əsas predmetlər əvvəl yoxlanır: `POSITIONS_FOCUS` (default `сапоги,галоши,носки,сабо`), aralarında son 28 günün sifarişinə görə.
Dəyişənlər: `POSITIONS_QUERIES` (80), `POSITIONS_PAGES` (3 səhifə × 100).

## Səsli planyorka — ИИ-əməkdaşlarla (`/meet`)
Noutbukda Chrome və ya Yandex Brauzerdə canlı səsli iclas. `/meet` → bot link göndərir (12 saat keçərlidir, heç kimə göndərməyin).
Linki açın, kamera və mikrofona icazə verin, «Начать планёрку» basın: hamı birlikdə «Доброе утро» deyir və sizin sözünüzü gözləyir.
Əməkdaşlar yalnız siz söz verəndə danışır: kafelinə basın və ya adını deyin («Логист, докладывайте»); 📋 — hamı növbə ilə.
Suala yalnız mövzunun sahibi cavab verir (reklam — marketoloq, stok — logist…). Başqasının vacib əlavəsi varsa, o danışmır —
kafelində ✋ görünür; kafelə basın və ya «Логист, говорите» deyin. Açıq qərarı olan əməkdaş planyorkanın əvvəlində ✋ qaldırır.
Danışığı brauzerin özü tanıyır (pulsuz).
- Аналитик — satış, gəlir, zərərli məhsullar, qiymətlər
- Логист — stok, nə bitir, nə göndərmək lazımdır, штрафы
- Маркетолог — WB reklamı: hansı kampaniya özünü ödəyir (son 7 gün)
- Клиентский менеджер — son 7 günün отзывları, şikayətlər
- Трендовик — axtarış sorğuları (`/queries` faylı yüklənibsə)

Əməkdaşlar WB-də özləri heç nəyi dəyişmir. Açıq desəniz («поставь цену 1001 на 2990», «выключи кампанию …»), dəyişikliyi
Telegram-a təsdiqə göndərirlər (`/mcp` ilə eyni alətlər və limitlər) — yalnız «✅ Применить» basanda WB-də dəyişir. Lazımdır: `WEBAPP_URL` (`/app` üçün olduğu kimi)
və işləyən `ANTHROPIC_API_KEY` (`/ai_test`). Səslər — Microsoft Edge (pulsuz); alınmasa, brauzerin öz səsi.
Məlumatlar 15 dəqiqə yadda saxlanır; ilk açılış 1–3 dəqiqə çəkə bilər.

**Məhsullar kamera ilə:** məhsulu kameraya göstərib «Запомни 1001» deyin (və ya 📸) — bot 4 kadr çəkib
`BOT_DATA_DIR/product_shots/<nmID>/` qovluğunda saxlayır (məhsula ən çox 8 kadr) və WB kartının fotosu ilə yoxlayır.
Sonra «Что это?» / «Сколько этого осталось?» (və ya 🔍) — Claude kadrı yadda saxlanan kadrlar və kart fotoları ilə
müqayisə edib artikulu tapır, əməkdaşlar həmin məhsul üzrə (stok ölçülər üzrə, qiymət) cavab verir.

**Planyorkanın yaddaşı (`/decisions`):** «Завершить» basanda Claude söhbətdən qərarları (kim, nə, nə vaxta) çıxarır,
saxlayır və Telegram-a «✅» düymələri ilə göndərir. Açıq qərarlar növbəti planyorkaya düşür — əməkdaşlar «edildimi?» soruşur.

## Qabarit cərimələrindən qoruma (`/dims_guard`)
Son 30 günün «заниженные габариты» cərimələri hansı kartlardadır, eyni modelin (və ya predmetin) düzgün ölçülü kartından
hansı qabariti qoymaq lazımdır — düymə → `/dims_set` təsdiqi. Həmçinin predmetin medianından çox kiçik qabaritli kartlar (risk).
Hər gün 10:20 (ЕКБ) yeni cərimə gələndə və ya bazar ertəsi göndərir; `DIMS_GUARD=off` — söndürür.

## Tədarük siyahısı Excel-də (`/supply_list`)
`/stock` hesabı əsasında yalnız göndərilməli ölçülər: artikul, ölçü, barkod (əvvəl GTIN), WB və öz anbar (FBS) stoku,
gündə satış, neçə günə çatır, nə qədər göndərmək, öz anbardan nə qədər götürmək, nə qədər sifariş etmək. Təcili sətirlər qırmızıdır.

## Həftəlik hesabat (`/week`, hər bazar ertəsi 11:15)
Keçən həftə (B.e.–Bazar) əvvəlki həftə ilə: xalis gəlir, gəlir, satılan say, sifarişlər, ən yaxşı/zərərli məhsullar,
ən çox artan/düşən, həftənin cərimələri və reklam xərci. `WEEKLY=off` — avtomatik göndərməni söndürür.

## Trend xəbərdarlıqları (`/trends`, hər bazar ertəsi 11:40)
«Поисковые запросы на WB» faylından (`/queries`): `TREND_RATIO` dəfə (default 1.5) artan və ən az `TREND_MIN` (500) sorğusu olan
sorğular, yeni sorğular və 30%+ artan predmetlər. Fayl yüklənəndə dərhal göndərir; fayl 14 gündən köhnədirsə, təzəsini yükləməyi xatırladır.
`TRENDS=off` — söndürür.

## Claude üçün mağaza konnektoru — MCP (`/mcp`)
claude.ai-dən (veb, desktop, telefon) mağazanı oxumaq və dəyişiklik təklif etmək. `/mcp` → bot ünvanı göndərir:
claude.ai → Settings → Connectors → Add custom connector → ad «WB магазин» və həmin ünvan. Ünvan = mağazaya giriş, heç kimə göndərməyin;
ləğv etmək üçün Railway-də yeni `MCP_SECRET` dəyişəni verin (verilməyibsə, bot tokenindən hesablanır).

- **Oxuma (dərhal):** mağaza xülasəsi, məhsul kartı, stok, xalis gəlir, reklam, штрафы, cavabsız отзыв/suallar, axtarış sorğuları, FBS anbarları.
- **Dəyişiklik (yalnız Telegram təsdiqi ilə):** qiymət/endirim (bir dəfəyə ±`MCP_MAX_PRICE_CHANGE`, default 30%), reklamı dayandırmaq/başlatmaq,
  ставка (≤ `MCP_MAX_BID`, default 300 ₽), kartın adı/təsviri/xarakteristikaları, qabaritlər, barkod (GTIN), FBS stoku, отзыв və suallara cavab.
  Claude dəyişikliyi təklif edir → bot Telegram-a «✅ Применить / ✖️ Отмена» göndərir → yalnız basanda WB-də dəyişir (2 saat keçərli).
- Kartı silmək yoxdur. Bot yenidən başladılsa, təsdiqlənməmiş təkliflər silinir.

## Rəqiblərin rəyləri (`/rival_reviews <nmID və ya link> …`)
Rəqib məhsulun açıq rəyləri (hər məhsula 300-ə qədər) → Claude: əsas şikayətlər (faiz və sitatla), nəyi bəyənirlər,
ölçü necə oturur, bizim kartda nə yazmaq, fabrikdən nə istəmək. Arqumentsiz — `/rival_list`-dəki rəqiblər (5-ə qədər).
Öz nmID-nizi də əlavə etsəniz — «biz onlara qarşı» müqayisəsi.

## WB-nin borcu: kompensasiya (`/compensation [gün]`, default 90)
- FBW tədarüklərində qəbulda çatışmazlıq (elan edilib > qəbul edilib), qəbul videosu ilə; dəyər — maya dəyəri ilə.
- Подмена və səhv vloženiya üçün tutulmalar (WB fotoları ilə) — razı deyilsinizsə, etiraz edin.
- WB-nin artıq ödədiyi kompensasiyalar (iki dəfə tələb etməmək üçün).
Hər hal üçün hazır müraciət mətni: ЛК → «Поддержка» → yapışdırın. Tutulmalar üçün «Аналитика» icazəli token lazımdır
(`WB_ANALYTICS_TOKEN` və ya `WB_API_TOKEN_ALL`).

## Минус-фразы (`/minus [gün]`, default 14; hər çərşənbə axşamı 11:05)
Reklam kampaniyalarında ≥ `MINUS_MIN_SPEND` ₽ (150) xərcləyib sifariş gətirməyən axtarış klasterləri. Səbətə atılanlar
ayrıca göstərilir və minusa təklif edilmir. «➖ В минус» düyməsi frazaları mövcud minus-frazalara əlavə edir
(köhnələr saxlanır) — düyməsiz heç nə dəyişmir. Avtomatik mesaj — boşa ≥ `MINUS_ALERT` ₽ (300) gedibsə; `MINUS=off` — söndürür.

## Panel (Telegram Mini App, `/app`)

Botun içində telefonda açılan panel, 5 tab:
- **Сегодня** — bugünkü/7 günlük sifarişlər, 28 günlük qrafik və **«Что сделать»**: pul dəyərinə görə sıralanmış işlər
  (stok bitir → nə qədər sifariş; zərərli mal; aşağı satınalma; şübhəli qabarit; maya dəyəri yoxdur; reklam oxunmur).
- **Прибыль** — bu ay / keçən ay: təmiz mənfəət (reklam və `/expenses` çıxılmaqla), proqnoz və hədəf, top və zərərlilər.
- **Товары** — axtarış, sıralama (mənfəət, zərər, satış, logistika, satınalma), filtrlər. Mala basanda: mənfəətin tam
  açılışı (реализация → komissiya → logistika → УСН → maya dəyəri), satınalma, qutu həcmi, axtarış mövqeyi, ölçülər üzrə stok.
- **Остатки** — stok neçə günə çatır, nə sifariş etmək, öz anbar (FBS) xətası olsa göstərir.
- **Штрафы** — отчёт реализации-dan штраф və удержаниеlər: 30 və 7 gün üzrə cəm (keçən 30 günlə müqayisə), səbəblər
  (hər birinə məsləhət), məhsullar və 90 günün hər штрафı ayrıntıları ilə (ölçü, sifariş tarixi, anbar, сборочное задание,
  стикер, hesabat №). Məlumat botun bazasından götürülür (WB-yə sorğu yoxdur); «проверить сейчас» hesabatları dərhal
  yoxlayır, yeni штрафlar həm də çata gəlir. Malın səhifəsində də o malın штрафları; «Сегодня»-də 7 günün штрафları.

**Paneldən əməliyyatlar:** malın səhifəsində düymələr — SEO (ad/təsvir), xarakteristikaları doldur, foto lider kimi,
əsas fotonu yaxşılaşdır, mövqelər, tədarük planı, mənfəət ətraflı; «Сегодня»-də hər işin yanında düymə və hesabatlar
(reklam, qiymətlər, qaytarmalar, qabaritlər). Düymə botun eyni əmrini admin adından işə salır — nəticə və «✅ Применить» çata gəlir.

Yalnız admin açır (Telegram imzası yoxlanır). Qurmaq: Railway → Settings → Networking → **Generate Domain** (port 8080),
Variables → `PORT=8080`, `WEBAPP_URL=https://…up.railway.app`. `PROFIT_GOAL` — aylıq hədəf (məs. 300000).
WB məlumatı 30 dəqiqəlik keşlənir, «обновить» yenidən hesablayır.
