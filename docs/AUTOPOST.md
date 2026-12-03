# Autopost

Autopost — ізольована підсистема публікації готового загальноукраїнського графіка
для Telegram. Жодне поле та налаштування Autopost не додаються до основних таблиць
LightUA.

## Поточний стан coverage

Повний national Manifest **ще не підтверджено**. За замовчуванням
`COVERAGE_MANIFEST_NOT_VERIFIED` блокує Preview повного поста, Test і Live. Це
навмисна поведінка відповідно до STRICT-mode. Реєстр не містить вигаданих груп.

## Архітектура

- `autopost/reader.py` — окремий пул asyncpg до основної БД, тільки SELECT.
- `autopost/manifest.py`, `coverage.py` — Manifest і STRICT validation.
- `generator.py` — спільний генератор Preview/Test/Live.
- `database.py` — власні таблиці та міграції PostgreSQL.
- `admin.py` — окремий aiogram router з префіксом callback `autopost:`.
- `scheduler_main.py` — окремий процес планувальника.
- `service.py` — перевірка каналу і Test delivery.

Основна БД не викликає `Database.init()` з Reader і не змінюється через Reader.

## Власна БД

Міграція виконується автоматично при першому відкритті `AutopostDatabase`:

- `autopost_schema_version`
- `autopost_settings`
- `autopost_channel`
- `autopost_scheduler`
- `autopost_publication_attempts`
- `autopost_live_history`
- `autopost_test_history`
- `autopost_deduplication`
- `autopost_scheduler_leases`
- `autopost_error_history`

`LIVE` вимкнений у міграції за замовчуванням. Налаштування зберігаються в
PostgreSQL; Telegram secrets і database passwords не зберігаються в таблицях.

## Environment variables

Додайте лише у `.env`, не комітьте реальні значення:

```env
BOT_TOKEN=
DATABASE_URL=
AUTOPOST_READ_DATABASE_URL=
AUTOPOST_DATABASE_URL=
AUTOPOST_SNAPSHOT_MAX_AGE_HOURS=24
AUTOPOST_SCHEDULER_INTERVAL_SECONDS=300
```

`AUTOPOST_READ_DATABASE_URL` обов'язково має бути окремою production/staging
read-only адресою. Не покладайтеся на `DATABASE_URL` як fallback reader.

## Read-only PostgreSQL user

Створіть окремого користувача з правом лише читати необхідні snapshot-колонки:

```sql
CREATE ROLE lightua_autopost_reader LOGIN PASSWORD 'replace-in-deployment';
GRANT CONNECT ON DATABASE lightua TO lightua_autopost_reader;
GRANT USAGE ON SCHEMA public TO lightua_autopost_reader;
GRANT SELECT (
    region_slug, queue, subqueue, schedule_json, updated_at,
    logical_date, observed_date, source_schedule_date,
    candidate_json, candidate_count
) ON TABLE public.schedule_snapshots TO lightua_autopost_reader;
```

Не надавайте INSERT/UPDATE/DELETE/DDL.

## Запуск

Основний бот запускається без додаткових змін:

```bash
python -m bot.main
```

Autopost підключається до адміністративного router лише якщо задано
`AUTOPOST_DATABASE_URL`. Незалежний scheduler запускається окремо:

```bash
python -m autopost.scheduler_main
```

Scheduler не запускає бойову публікацію, доки Live не увімкнений явним
підтвердженням власника. Навіть тоді Manifest і STRICT coverage можуть блокувати
його.

## Адмін-команди

- `/autopost`
- `/autopost_status`
- `/autopost_settings`
- `/autopost_channel [@username|chat_id]`
- `/autopost_preview`
- `/autopost_test`
- `/autopost_delivery_test` — owner-only smoke test of Telegram delivery using a fixed technical message; does not read or publish schedules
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
Якщо `AUTOPOST_DATABASE_URL` або `AUTOPOST_READ_DATABASE_URL` не налаштовані
чи Autopost router не вдалося ініціалізувати, адміністраторські handlers не
реєструються; причина записується в логах, а Autopost-команди прибираються з
адміністраторського меню до успішної ініціалізації.

## Канал

Адміністратор задає канал через numeric chat ID, public `@username` або
пересилання повідомлення з каналу. Перед збереженням система викликає
`getChat`/`getChatMember`, перевіряє channel/supergroup, статус бота й право
`can_post_messages`. Неуспішна перевірка зберігає попередній канал.

Test надсилається тільки у поточний target channel. Test не змінює Live
deduplication і не записується в Live history.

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
- Backup окремої БД: `pg_dump --format=custom <AUTOPOST_DATABASE_URL>`.
- Restore: `pg_restore --clean --if-exists`.
- Основна БД не є частиною власного backup формату Autopost.

## Атомарна deduplication і delivery

Перед Live send система атомарно створює attempt і унікальний reservation
для `content_key` у таблиці `autopost_deduplication`. Другий process або restart
не отримує право повторно надсилати той самий ключ.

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
створює/оновлює Live content key, history або deduplication. Кожен виклик створює
окремий запис у Test history. Owner для цієї команди — перший Telegram ID у
`ADMINS`; інші адміністратори не мають доступу до delivery smoke test.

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
