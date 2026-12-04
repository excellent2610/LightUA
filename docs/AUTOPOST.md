# Autopost

Autopost — ізольована підсистема публікації готового загальноукраїнського графіка
для Telegram. Жодне поле та налаштування Autopost не додаються до основних таблиць
LightUA.

## Поточний стан coverage

Manifest підтверджено **лише для Черкаської області** за офіційним
[переліком Черкасиобленерго](https://www.cherkasyoblenergo.com/static/perelik-gpv):
12 документів для груп 1.1–6.2 з періодом дії 01.10.2026–01.04.2027. Preview і
Test проходять той самий STRICT Coverage лише коли Черкаська область вибрана
явно та Reader повертає всі 12 однозначних snapshot-груп. Непідтверджені
області й загальнонаціональна публікація залишаються заблокованими. Live не
вмикається цим Manifest і потребує окремого підтвердження та чинних запобіжників.

PDF групують адреси за офіційними підрозділами, але внутрішній
`schedule_snapshots` має лише `region_slug`, `queue` та `subqueue`, без ключа
підрозділу чи адреси. Тому Manifest фіксує список підрозділів у кожному PDF та
зіставляє сам документ із його чергою/підчергою; адресно-підроздільне
зіставлення з БД не заявляється.

## Архітектура

- `autopost/reader.py` — використовує спільний asyncpg pool основного LightUA `Database`; читає snapshot-и в транзакції `READ ONLY`.
- `autopost/manifest.py`, `coverage.py` — Manifest і STRICT validation.
- `generator.py` — спільний генератор Preview/Test/Live.
- `database.py` — використовує той самий pool; записи та міграції обмежені власними таблицями з префіксом `autopost_`.
- `admin.py` — окремий aiogram router з префіксом callback `autopost:`.
- `scheduler_main.py` — окремий процес планувальника.
- `service.py` — перевірка каналу і Test delivery.

Autopost не запускає основні міграції LightUA. Reader виконує лише SELECT до
`schedule_snapshots` після `SET TRANSACTION READ ONLY`; записи Autopost спрямовані
до власних таблиць `autopost_*`. У процесі основного бота Reader і Writer
використовують уже створений pool основного `Database`, не створюючи додаткових
пулів. Окремий Scheduler є іншим процесом і створює власний pool до того самого
`DATABASE_URL`.

## Власні таблиці в спільній БД

Міграції виконуються автоматично при старті бота або Scheduler та створюють
лише Autopost-таблиці:

- `autopost_schema_version`
- `autopost_settings`
- `autopost_channel`
- `autopost_scheduler`
- `autopost_publication_attempts`
- `autopost_live_history`
- `autopost_test_history`
- `autopost_test_deduplication`
- `autopost_deduplication`
- `autopost_scheduler_leases`
- `autopost_error_history`
- `autopost_uncertain_decisions`

`LIVE` вимкнений у міграції за замовчуванням. Налаштування зберігаються в
PostgreSQL; Telegram secrets і database passwords не зберігаються в таблицях.
Міграції не видаляють основні дані LightUA.

## Environment variables

Змінні для Railway залежать від process type:

| Змінна | Обов'язкова | Де використовується |
| --- | --- | --- |
| `BOT_TOKEN` | Так, для bot і Scheduler | Telegram Bot API |
| `DATABASE_URL` | Так, для bot і Scheduler | Єдина PostgreSQL БД: основні таблиці LightUA та власні таблиці `autopost_*` |
| `AUTOPOST_SCHEDULER_INTERVAL_SECONDS` | Ні | Лише окремий Scheduler; default `300`, мінімум `30` секунд |
| `PORT` | Ні, зазвичай задає платформа | HTTP health/click server; default `10000` |
| `PUBLIC_BASE_URL` | Ні | HTTPS URL для відстеження рекламних кліків |
| `POLL_INTERVAL_SECONDS` | Ні | Інтервал основного LightUA scheduler; default `5` |
| `REQUEST_TIMEOUT_SECONDS` | Ні | HTTP timeout основного parser; default `15` |
| `LOG_LEVEL` | Ні | Logging; default `INFO` |
| `DB_PATH` | Ні | Лише шлях lock-файлу single-instance, не PostgreSQL URL |
| `SHADOW_MODE_ENABLED`, `SHADOW_ALERTS_ENERGY_ENABLED`, `SHADOW_KOLYSVITLO_ENABLED`, `SHADOW_ALERTS_ORG_ENABLED` | Ні | Опційний Shadow monitoring; вимкнено за замовчуванням |
| `SHADOW_REQUEST_TIMEOUT_SECONDS` | Ні | HTTP timeout Shadow sources; default `15` |

`BOT_TOKEN` і `DATABASE_URL` обов'язкові для бота. Для Scheduler потрібні ті самі
дві змінні; `AUTOPOST_SCHEDULER_INTERVAL_SECONDS` необов'язкова (за замовчуванням
300 секунд, мінімум 30) і використовується лише Scheduler. Live лишається
вимкненим за замовчуванням. `AUTOPOST_READ_DATABASE_URL` та
`AUTOPOST_DATABASE_URL` більше не читаються; legacy значення цих змінних не є
fallback-ами. Максимальний вік snapshot залишається фіксованим у генераторі — 24
години.

`ADMINS` і `target_channel_id` не задаються ENV: список адміністраторів
визначений у `bot/config.py`, а цільовий канал зберігається в Autopost PostgreSQL.

`/autopost_enable` і `/autopost_disable` керують master-перемикачем; вимкнення
також вимикає Live. Окреме підтвердження власника керує `live_enabled`, а pause
залишається тимчасовою зупинкою. Наразі Scheduler лише перевіряє стан із
інтервалом `AUTOPOST_SCHEDULER_INTERVAL_SECONDS` (за замовчуванням 5 хвилин).
`cron_hint` — інформаційний рядок, не час публікації; конфігурованого часу
публікації в поточній реалізації немає.

Reader виконує запит у PostgreSQL read-only transaction, а його код містить
лише SELECT. Це захищає саме reader-запит на рівні транзакції. Оскільки бот і
`AutopostDatabase` використовують один `DATABASE_URL`/роль, права PostgreSQL
цієї ролі не розділені: обмеження Autopost-записів таблицями `autopost_*`
дотримується кодом, але не є окремою гарантією GRANT-ів на рівні БД. Для такої
сильної межі знадобиться окрема роль/облікові дані або інший механізм привілеїв;
поточна конфігурація цього не заявляє.

## Запуск

Основний бот запускається без додаткових змін:

```bash
python -m bot.main
```

Autopost підключається до адміністративного router лише якщо задано
`DATABASE_URL`, ініціалізовано pool основного `Database` та успішно виконано
ініціалізацію власних таблиць Autopost. Reader і Writer використовують цей
спільний pool. Окремий Scheduler не
запускається звичайним процесом бота; його можна запускати лише як окремий
процес:

```bash
python -m autopost.scheduler_main
```

На Railway для Scheduler потрібен окремий process/worker з командою вище та
тими самими `BOT_TOKEN` і `DATABASE_URL`; не додавайте його як другий polling
процес бота.

Scheduler не запускає бойову публікацію, доки Live не увімкнений явним
підтвердженням власника. Навіть тоді Manifest і STRICT coverage можуть блокувати
його.

## Адмін-команди

- `/autopost`
- `/autopost_status`
- `/autopost_settings`
- `/autopost_regions` — перегляд і налаштування переліку регіонів публікації
- `/autopost_channel [@username|chat_id]`
- `/autopost_preview`
- `/autopost_test`
- `/autopost_delivery_test` — owner-only smoke test of Telegram delivery using a fixed technical message; does not read or publish schedules
- `/autopost_test_history`
- `/autopost_uncertain`
- `/autopost_close_uncertain <attempt_id> <decision>`
- `/autopost_schedule`
- `/autopost_enable` — увімкнути master-перемикач; Live не вмикається
- `/autopost_disable` — вимкнути master-перемикач і Live
- `/autopost_pause`
- `/autopost_resume`
- `/autopost_history`
- `/autopost_coverage`
- `/autopost_enable_live`
- `/autopost_disable_live`

Усі команди перевіряють поточний авторизаційний список `ADMINS`.
Команди Autopost встановлюються в Telegram лише для приватного меню кожного
адміністратора; стандартне меню користувача зберігає загальні команди й не
містить Autopost. Owner-only команди показуються лише першому ID у `ADMINS`.
Якщо `DATABASE_URL` відсутній або основний PostgreSQL pool недоступний, Autopost
router не реєструється; причина фіксується без виведення DSN. Команда
`/autopost_coverage` показує безпечний стан конфігурації, з'єднання,
snapshot-схеми та перевірки `READ ONLY` разом із Coverage-групами. Якщо Reader
недоступний, групи не оголошуються перевіреними. У цьому разі
адміністраторські handlers не реєструються, а Autopost-команди прибираються з
адміністраторського меню до успішної ініціалізації.

## Канал

Адміністратор задає канал через numeric chat ID, public `@username` або
пересилання повідомлення з каналу. Перед збереженням система викликає
`getChat`/`getChatMember`, перевіряє channel/supergroup, статус бота й право
`can_post_messages`. Неуспішна перевірка зберігає попередній канал.

`/autopost_test` — validation-only: перевіряє фактичні snapshots через Coverage
і Generator та не звертається до Telegram API. Owner-only
`/autopost_delivery_test` є окремою дією з надсиланням фіксованого технічного
повідомлення; вона дозволена лише якщо збережений channel ID збігається з ID,
отриманим для `@teesstt123` перед відправленням.

Успішний `/autopost_test` зберігається зі статусом `VALIDATED` у власній Test
history, але не резервує канал/content key і не створює повідомлення в Telegram.
Delivery smoke test має окрему deduplication-запис і не читає графіки.

## Регіони публікації

`/autopost_regions` відкриває inline-вибір регіонів із точного каталогу
`parsing/regions.py`. Можна вибрати одну або кілька областей (також місто Київ),
очистити вибір, переглянути зміни й окремо підтвердити збереження. Конфігурація
зберігається під ключем `selected_regions` у `autopost_settings`; відсутнє
налаштування означає порожній вибір, а не всі регіони. Невідомі slug відхиляються.

Reader фільтрує `schedule_snapshots` точними slug у своїй `READ ONLY` транзакції.
Preview, Test та Scheduler використовують той самий збережений список; Coverage
перевіряється лише для вибраних регіонів та їхніх підтверджених Manifest-груп.
`/autopost_coverage` показує період джерела, очікувані групи, snapshot status,
невідомі/дубльовані/відсутні групи та всі блокувальні причини. Не вибирайте
непідтверджені області разом із Черкаською: Coverage безпечно заблокує запит.

## Preview, Test і Live

Preview і validation-only Test використовують один generator та нічого не
надсилають. Test створює окремий `VALIDATED` history запис. Live має власну history, deduplication, prepared/
sending/sent/failed/uncertain attempt state та database lease.

Telegram не гарантує ідемпотентність sendMessage. Якщо після початку надсилання
не вдалося підтвердити/записати результат, реалізуйте ручний розгляд записи
`UNCERTAIN`; scheduler не повторює її автоматично.

## Recovery і backup

- Scheduler захоплює lease одним атомарним conditional upsert; одночасні
  процеси не можуть обидва отримати той самий активний lease. Після помилки
  циклу (зокрема тимчасової недоступності БД) помилка фіксується без DSN, а
  Scheduler повторює спробу на наступному polling interval.
- Master `enabled`, `paused` і власницький `live_enabled` мають бути в дозволеному
  стані перед Live pipeline; вимкнення Autopost також очищує Live-прапорець.
- Перезапуск Scheduler отримує новий lease і може продовжити без Live дублювання.
- Дедупlication запобігає повтору стабільного `content_key`.
- Backup Autopost-таблиць зі спільної БД: `pg_dump --format=custom --table='autopost_*' "$DATABASE_URL"`.
- Не виконуйте широке відновлення з `--clean` на спільній БД. Відновлення має бути
  обмежене Autopost-таблицями та заздалегідь перевірене.

## Атомарна deduplication і delivery

Перед Live send система атомарно створює attempt і унікальний reservation
для `content_key` у таблиці `autopost_deduplication`. Другий process або restart
не отримує право повторно надсилати той самий ключ.

`/autopost_test` validation-only не створює deduplication reservation.
`autopost_test_deduplication` залишається для окремих delivery smoke test і
історичних Test send attempts; міграція відновлює блокувальні `SENDING`, `SENT`
та `UNCERTAIN` записи. Невизначений результат після фактичного send автоматично
не повторюється.

Стани attempt: `PREPARED`, `VALIDATED`, `SENDING`, `SENT`, `UNCERTAIN`, `FAILED`.
Telegram не має ідемпотентного send API, тому невизначений після send результат
не автоматично повторюється.

## UNCERTAIN recovery

Команди перегляду та закриття:

```text
/autopost_uncertain
/autopost_close_uncertain <attempt_id> CLOSE_WITHOUT_RESEND
/autopost_close_uncertain <attempt_id> MARK_SENT_AFTER_CHECK
```

`MARK_SENT_AFTER_CHECK` дозволяється лише після ручної перевірки реального стану
повідомлення в Telegram. Ніякий механізм не повторює UNCERTAIN.

## Test history

Кожен `/autopost_test` записується у `autopost_test_history` незалежно від
успіху або помилки. Перегляд:

```text
/autopost_test_history
```

Test не може змінити Live deduplication або Live history.

`/autopost_delivery_test` навмисно відокремлений від графіка та STRICT schedule
Test: відправляє лише явно позначене технічне повідомлення для перевірки доступу
до закритого каналу. Він не читає snapshot-и, не формує national post і не
створює/оновлює Live content key, history або deduplication. Кожен виклик
резервує `delivery-smoke:v1` у `autopost_test_deduplication`; повтор блокується
після `SENT` або `UNCERTAIN`. Помилка до виклику Telegram може лишити `FAILED`,
який дозволяє нову спробу. Вона не використовує Live deduplication і не змінює
Live history. Owner для цієї команди — перший Telegram ID у `ADMINS`; інші
адміністратори не мають доступу до delivery smoke test.
Під час ініціалізації старі `SENDING`, `SENT` і `UNCERTAIN` smoke attempts
відновлюються за точним SHA-256 фіксованого повідомлення та `content_key IS NULL`;
непідтверджений результат не переводиться у `FAILED`.

`MARK_SENT_AFTER_CHECK` у `/autopost_close_uncertain` дозволений лише для LIVE
attempt після ручної перевірки. Для TEST attempt ця дія відхиляється на рівні
database method; TEST закриття без повторної відправки не записує Live history чи
Live deduplication.

## Live confirmation

`/autopost_enable_live` створює одноразовий callback nonce на 5 хвилин.
Повторне натискання або callback іншого адміністратора не активує Live.
`/autopost_disable_live` одразу вимикає Live.

## Europe/Kyiv

Усі входи Generator/Scheduler використовують timezone-aware `Europe/Kyiv`.
Naive datetime блокується. Дедупlication content key не включає час перевірки.

## Коди помилок

Основні: `DATABASE_UNAVAILABLE`, `COVERAGE_MANIFEST_NOT_VERIFIED`,
`COVERAGE_MISSING_GROUPS`, `SNAPSHOT_STALE`, `SNAPSHOT_CANDIDATE_PENDING`,
`SNAPSHOT_INVALID`, `SNAPSHOT_DATE_MISMATCH`, `EMPTY_SCHEDULE_UNCONFIRMED`,
`POST_TOO_LONG`, `CHANNEL_NOT_CONFIGURED`, `CHANNEL_NOT_ACCESSIBLE`,
`BOT_NOT_ADMIN`, `BOT_CANNOT_POST`, `TELEGRAM_SEND_FAILED`,
`PUBLICATION_UNCERTAIN`, `LIVE_DISABLED`, `SCHEDULER_LOCKED`.

## Що потрібно до повного Live

Підтвердити офіційні джерела, групи та mapping для решти областей; додати ці
регіональні каталоги окремо. Кількості parser profiles недостатньо для такого
підтвердження.
