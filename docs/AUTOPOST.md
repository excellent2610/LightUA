# Autopost

Autopost — ізольована підсистема публікації готового загальноукраїнського графіка
для Telegram. Жодне поле та налаштування Autopost не додаються до основних таблиць
LightUA.

## Поточний стан coverage

Повний national Manifest **ще не підтверджено**. За замовчуванням
`COVERAGE_MANIFEST_NOT_VERIFIED` блокує Preview повного поста, Test і Live. Це
навмисна поведінка відповідно до STRICT-mode. Реєстр не містить вигаданих груп.

## Архітектура

- `autopost/reader.py` — окремий пул до тієї самої PostgreSQL БД; читає snapshot-и в транзакції `READ ONLY`.
- `autopost/manifest.py`, `coverage.py` — Manifest і STRICT validation.
- `generator.py` — спільний генератор Preview/Test/Live.
- `database.py` — власні таблиці з префіксом `autopost_` і міграції в тій самій PostgreSQL БД.
- `admin.py` — окремий aiogram router з префіксом callback `autopost:`.
- `scheduler_main.py` — окремий процес планувальника.
- `service.py` — перевірка каналу і Test delivery.

Autopost не запускає основні міграції LightUA. Reader виконує лише SELECT до
`schedule_snapshots` після `SET TRANSACTION READ ONLY`; записи Autopost спрямовані
до власних таблиць `autopost_*`.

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
`DATABASE_URL` і успішно відкриті обидва Autopost-пули. Окремий Scheduler не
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
Якщо `DATABASE_URL` відсутній або Autopost router не вдалося ініціалізувати,
адміністраторські handlers не
реєструються; причина записується в логах, а Autopost-команди прибираються з
адміністраторського меню до успішної ініціалізації.

## Канал

Адміністратор задає канал через numeric chat ID, public `@username` або
пересилання повідомлення з каналу. Перед збереженням система викликає
`getChat`/`getChatMember`, перевіряє channel/supergroup, статус бота й право
`can_post_messages`. Неуспішна перевірка зберігає попередній канал.

`/autopost_test` надсилає лише якщо збережений channel ID збігається з ID,
отриманим для `@teesstt123` безпосередньо перед відправленням. Інший збережений
канал блокується; поведінка Live-каналу не змінюється. Owner-only
`/autopost_delivery_test` має ту саму перевірку адресата.

`/autopost_test` атомарно резервує `(channel_id, content_key)` в окремій
`autopost_test_deduplication`; конкурентний чи повторний запит блокується для
станів `SENDING`, `SENT` і `UNCERTAIN`. Передумовна помилка до send не резервує
ключ; після початку виклику Telegram будь-яка помилка лишає його `UNCERTAIN`.
Під час міграції блокувальні записи відновлюються з наявних Test history та
publication attempts. Live deduplication не використовується і не змінюється.

## Регіони публікації

`/autopost_regions` відкриває inline-вибір регіонів із точного каталогу
`parsing/regions.py`. Можна вибрати одну або кілька областей (також місто Київ),
очистити вибір, переглянути зміни й окремо підтвердити збереження. Конфігурація
зберігається під ключем `selected_regions` у `autopost_settings`; відсутнє
налаштування означає порожній вибір, а не всі регіони. Невідомі slug відхиляються.

Reader фільтрує `schedule_snapshots` точними slug у своїй `READ ONLY` транзакції.
Preview, Test та Scheduler використовують той самий збережений список; Coverage
перевіряється лише для вибраних регіонів і не вважається успішним без
підтвердженого Manifest. Поки Manifest не підтверджено, Preview/Test/Live
залишаються заблокованими незалежно від конфігурації регіонів.

## Preview, Test і Live

Три режими використовують один generator. Preview нічого не надсилає. Test
створює окрему test history. Live має власну history, deduplication, prepared/
sending/sent/failed/uncertain attempt state та database lease.

Telegram не гарантує ідемпотентність sendMessage. Якщо після початку надсилання
не вдалося підтвердити/записати результат, реалізуйте ручний розгляд записи
`UNCERTAIN`; scheduler не повторює її автоматично.

## Recovery і backup

- Перезапуск Scheduler отримує новий lease і може продовжити без Live дублювання.
- Дедупlication запобігає повтору стабільного `content_key`.
- Backup Autopost-таблиць зі спільної БД: `pg_dump --format=custom --table='autopost_*' "$DATABASE_URL"`.
- Не виконуйте широке відновлення з `--clean` на спільній БД. Відновлення має бути
  обмежене Autopost-таблицями та заздалегідь перевірене.

## Атомарна deduplication і delivery

Перед Live send система атомарно створює attempt і унікальний reservation
для `content_key` у таблиці `autopost_deduplication`. Другий process або restart
не отримує право повторно надсилати той самий ключ.

Для `/autopost_test` діє окрема унікальність `(channel_id, content_key)` у
`autopost_test_deduplication`. Міграція відновлює попередні `SENDING`, `SENT`
і `UNCERTAIN` ключі з Test history/attempts; `FAILED` може бути зарезервований
повторно лише після помилки до фактичного виклику Telegram. Будь-яка помилка
після початку send лишається блокувальним `UNCERTAIN`.

Стани attempt: `PREPARED`, `SENDING`, `SENT`, `UNCERTAIN`, `FAILED`.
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

Підтвердити повний Manifest усіх необхідних адміністративних одиниць, операторів,
черг і підчерг. Для кожної групи зафіксувати джерело підтвердження й catalog
version. Потім змінити `COVERAGE_MANIFEST_VERIFIED` у коді через перевірене
поповнення Manifest. Не робіть цього лише на підставі кількості parser profiles.
