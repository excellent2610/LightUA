# Parser regional coverage

## Status and evidence

Checked on 2026-11-28. This is a route and live-data snapshot, not a guarantee
that a schedule remains current. The manager still requires a current Kyiv-date,
matching region/operator/queue context, and a complete parsed day before using
any result.

Statuses:

- `supported` — a safe bot route is configured and all supported queue pages
  have current schedule evidence validated by the adapter.
- `partial` — a route or queue catalog exists, but operator selection,
  normalized queue shape, or per-queue live validation is incomplete.
- `unavailable` — the exact public page answered HTTP 200 and explicitly
  reported no schedule data on the check date. This is not treated as power-on.
- `blocked` — a host-level HTTP 403/429 was observed. It does not confirm a
  regional route or schedule, and no retry is made to bypass the restriction.
- `unknown` — no regional route/operator/queue mapping or host-level result was
  confirmed.

The parser's internal matrix retains its more specific `unsupported` reason;
the audit matrix maps those cases to `partial` or `unknown` as described above.
The route catalog fixtures are
[`egrafik_routes.json`](../tests/fixtures/egrafik_routes.json) and
[`mapasvitla_routes.json`](../tests/fixtures/mapasvitla_routes.json). They
preserve the exact route slugs and queue IDs observed on the public pages and
sitemaps.

## Source-level adapter counts

The source audit counts distinct schedule URLs separately from queue targets
and requires current date, region/operator/queue identity, and full-day
intervals before calling a result adapter-valid. It does not treat HTTP 200,
a queue catalog, or a parser fixture as proof of a current live graph.

| Source | Distinct pages checked | HTTP 200 / current schedule pages | Raw queue results parsed | Strict safe bot targets | Main unsupported reason |
|---|---:|---|---|---:|---|
| e-grafik | 12 | 12/12 pages returned HTTP 200 and dated data | 188 queue cards parsed with full-day intervals | 0/188 | No source page exposes a verified operator ID; the manager rejects operatorless results |
| MapaSvitla | 294 | 290/294 queue pages had current, context-matching schedules | 290 current page results | 288 | Two Dnipropetrovsk operators cannot be selected; four pages have no valid schedule |
| BezSvitla | 25 | 25/25 HTTP 200; 22 pages had current schedules, 3 had none | 326 queue cards with current-date, full-day intervals | 12/326 | Only Cherkasy has a verified region/operator mapping; 314 cards lack a supported operator mapping |
| alerts.energy | 2 | 0 current; homepage probe returned HTTP 429 | 0 | 0 | Exact schedule evidence is stale (2026-10-17); host is rate-limited |
| Alerts.org.ua | 1 | 0 current; homepage returned HTTP 403 | 0 | 0 | No regional page or operator mapping was validated |
| KolySvitlo (shadow only) | 1 | 0; current HTML was rejected by adapter | 0 | No parseable intervals for queue 4.2 |

Counts are based on the 2026-11-28 snapshot. The detailed evidence, exact
exceptions, KolySvitlo adapter result, and source-lineage limits are in
[`SOURCE_AUDIT.md`](./SOURCE_AUDIT.md). KolySvitlo is shadow-only and is not
one of the five production parser sources.

## 24 oblasts × five sources

`partial` means a route exists but not every queue has live schedule evidence,
or the bot cannot safely select the operator/queue model. `unavailable` means
a public regional page explicitly says no schedule is published. `blocked`
means the source host returned HTTP 403/429 without regional route evidence.
`unknown` means no regional route or host-level access result was confirmed.

| Oblast | e-grafik | MapaSvitla | alerts.energy | BezSvitla | Alerts.org.ua |
|---|---|---|---|---|---|
| Вінницька | unknown | supported | blocked | partial | blocked |
| Волинська | unknown | supported | blocked | unknown | blocked |
| Дніпропетровська | partial | partial | blocked | unknown | blocked |
| Донецька | unknown | unavailable | blocked | unknown | blocked |
| Житомирська | partial | supported | blocked | unknown | blocked |
| Закарпатська | unknown | supported | blocked | unknown | blocked |
| Запорізька | partial | supported | blocked | unknown | blocked |
| Івано-Франківська | unknown | supported | blocked | unknown | blocked |
| Київська | unknown | supported | blocked | unknown | blocked |
| Кіровоградська | partial | supported | blocked | unknown | blocked |
| Луганська | unknown | unavailable | blocked | unknown | blocked |
| Львівська | partial | supported | blocked | unknown | blocked |
| Миколаївська | partial | supported | blocked | unknown | blocked |
| Одеська | unknown | supported | blocked | unknown | blocked |
| Полтавська | unknown | supported | blocked | unknown | blocked |
| Рівненська | unknown | supported | blocked | unknown | blocked |
| Сумська | partial | supported | blocked | unknown | blocked |
| Тернопільська | unknown | supported | blocked | unknown | blocked |
| Харківська | partial | supported | blocked | unknown | blocked |
| Херсонська | unknown | unavailable | blocked | unknown | blocked |
| Хмельницька | partial | supported | blocked | unknown | blocked |
| Черкаська | partial | supported | blocked | supported | blocked |
| Чернівецька | unknown | partial | blocked | unknown | blocked |
| Чернігівська | unknown | supported | blocked | unknown | blocked |

### Kyiv city (separate from Kyiv oblast)

| Region | e-grafik | MapaSvitla | alerts.energy | BezSvitla | Alerts.org.ua |
|---|---|---|---|---|---|
| м. Київ (`kyiv`) | partial | supported | blocked | unknown | blocked |

## e-grafik routes

The 12 exact regional pages and queue cards were checked on `2026-11-28` (HTTP
200). The adapter validates the region marker, requested queue, schedule date,
and full-day interval coverage. No checked page exposes a source-verified
operator ID; every observation retains `operator_id=None` and is rejected by
the production manager.

| Region | Exact URL | Queue IDs on page | Operator ID | Live result |
|---|---|---|---|---|
| Черкаська | [page](https://e-grafik.pp.ua/grafik/cherkaska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28`; adapter parses cards but manager rejects missing operator |
| Харківська | [page](https://e-grafik.pp.ua/grafik/kharkivska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| м. Київ | [page](https://e-grafik.pp.ua/grafik/kyiv/) | `1.1`–`60.1` (`.1` only) | not exposed | HTTP 200; current date `2026-11-28` |
| Сумська | [page](https://e-grafik.pp.ua/grafik/sumska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Житомирська | [page](https://e-grafik.pp.ua/grafik/zhytomyrska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Миколаївська | [page](https://e-grafik.pp.ua/grafik/mykolaivska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Кіровоградська | [page](https://e-grafik.pp.ua/grafik/kirovohradska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Запорізька | [page](https://e-grafik.pp.ua/grafik/zaporizka-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Хмельницька | [page](https://e-grafik.pp.ua/grafik/khmelnytska-oblast/) | `1.1`, `5.1` only | not exposed | HTTP 200; current date `2026-11-28` |
| Львівська | [page](https://e-grafik.pp.ua/grafik/lvivska-oblast/) | `1.1`–`6.2` | not exposed | HTTP 200; current date `2026-11-28` |
| Дніпропетровська — ЦЕК | [page](https://e-grafik.pp.ua/grafik/dnipro-cek/) | 12 cards: `1.1`–`6.2` | title names ЦЕК; no machine-readable operator ID | HTTP 200; current date `2026-11-28`; raw schedule parses are not safe manager results |
| Дніпропетровська — ДнЕМ | [page](https://e-grafik.pp.ua/grafik/dnipro-dnem/) | 18 cards: `1.1`–`18.1` | title names ДнЕМ; no machine-readable operator ID | HTTP 200; current date `2026-11-28`; raw schedule parses are not safe manager results |

Queue IDs denote cards present in the page response, not a promise that every
queue currently has an outage.

The two Dnipropetrovsk pages have overlapping queue IDs but different named
operators. The bot stores no operator preference, and the pages expose no
machine-readable operator IDs; neither route is selected automatically.

## MapaSvitla routes

Exact queue routes are listed in the public sitemap. On `2026-11-28`, all 288
configured MapaSvitla queue pages (19 oblasts × 12 queues, plus Kyiv city × 60)
were checked: 265 pages in one sequential pass and 23 previously checked pages
from the same date. Every page returned HTTP 200, and the adapter validated its
canonical route, region, operator, queue/subqueue, Kyiv-local schedule date,
and full-day intervals. Each displayed `2026-11-28`; no CAPTCHA, API, or
rate-limit protection was bypassed. The table gives an exact example URL for
each region; the queue catalog fixture records the full exact route set.

| Region | Exact live URL (`1.1`) | Operator ID | Queue IDs | Live result |
|---|---|---|---|---|
| Черкаська | [queue](https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/1.1) | `cherkasyoblenergo` | `1.1`–`6.2` | 12/12 pages valid; `4.2` included |
| Чернігівська | [queue](https://mapasvitla.com.ua/chernihivska-oblast/chernihivoblenergo/1.1) | `chernihivoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Івано-Франківська | [queue](https://mapasvitla.com.ua/ivano-frankivska-oblast/prykarpattiaoblenergo/1.1) | `prykarpattiaoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Харківська | [queue](https://mapasvitla.com.ua/kharkivska-oblast/kharkivoblenergo/1.1) | `kharkivoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Хмельницька | [queue](https://mapasvitla.com.ua/khmelnytska-oblast/khmelnytskoblenergo/1.1) | `khmelnytskoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Кіровоградська | [queue](https://mapasvitla.com.ua/kirovohradska-oblast/kirovohradoblenergo/1.1) | `kirovohradoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| м. Київ | [queue](https://mapasvitla.com.ua/kyiv/dtek-kem/1.1) | `dtek-kem` | `1.1`–`60.1` (`.1` only) | 60/60 pages valid |
| Київська | [queue](https://mapasvitla.com.ua/kyivska-oblast/dtek-krem/1.1) | `dtek-krem` | `1.1`–`6.2` | 12/12 pages valid |
| Львівська | [queue](https://mapasvitla.com.ua/lvivska-oblast/lvivoblenergo/1.1) | `lvivoblenergo` | `1.1`–`6.2` | 12/12 pages valid, including explicit no-outage state |
| Миколаївська | [queue](https://mapasvitla.com.ua/mykolaivska-oblast/mykolaivoblenergo/1.1) | `mykolaivoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Одеська | [queue](https://mapasvitla.com.ua/odeska-oblast/dtek-oem/1.1) | `dtek-oem` | `1.1`–`6.2` | 12/12 pages valid |
| Полтавська | [queue](https://mapasvitla.com.ua/poltavska-oblast/poltavaoblenergo/1.1) | `poltavaoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Рівненська | [queue](https://mapasvitla.com.ua/rivnenska-oblast/rivneoblenergo/1.1) | `rivneoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Сумська | [queue](https://mapasvitla.com.ua/sumska-oblast/sumyoblenergo/1.1) | `sumyoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Тернопільська | [queue](https://mapasvitla.com.ua/ternopilska-oblast/ternopiloblenergo/1.1) | `ternopiloblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Вінницька | [queue](https://mapasvitla.com.ua/vinnytska-oblast/voe/1.1) | `voe` | `1.1`–`6.2` | 12/12 pages valid |
| Волинська | [queue](https://mapasvitla.com.ua/volynska-oblast/volynoblenergo/1.1) | `volynoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Закарпатська | [queue](https://mapasvitla.com.ua/zakarpatska-oblast/zakarpattiaoblenergo/1.1) | `zakarpattiaoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Запорізька | [queue](https://mapasvitla.com.ua/zaporizka-oblast/zaporizhzhiaoblenergo/1.1) | `zaporizhzhiaoblenergo` | `1.1`–`6.2` | 12/12 pages valid |
| Житомирська | [queue](https://mapasvitla.com.ua/zhytomyrska-oblast/zhytomyroblenergo/1.1) | `zhytomyroblenergo` | `1.1`–`6.2` | 12/12 pages valid |

The other MapaSvitla regional pages returned HTTP 200 but are not safe mappings
for this bot:

| Region | Exact URL | Operator / queues | Status and reason |
|---|---|---|---|
| Дніпропетровська | [ЦЕК queue 1.1](https://mapasvitla.com.ua/dnipropetrovska-oblast/cek/1.1), [ДТЕК ДнЕМ queue 1.1](https://mapasvitla.com.ua/dnipropetrovska-oblast/dtek-dnem/1.1) | `cek`: `1.1`–`6.2`; `dtek-dnem`: `1.1`–`18.1` | both had current schedules dated `2026-11-28`; partial because queue IDs overlap and the bot has no operator selector |
| Чернівецька | [queue 1.1 check](https://mapasvitla.com.ua/chernivetska-oblast/chernivtsioblenergo/1.1) | `chernivtsioblenergo`; regional page lists plain IDs `1`–`12` | partial: queue 1.1 had no data and the bot model requires subqueues; no `.1` values are fabricated |
| Донецька | [region](https://mapasvitla.com.ua/donetska-oblast) | DTEK Donetsk named; no queue IDs or operator ID exposed | unavailable: page says today's schedule has not been published |
| Луганська | [region](https://mapasvitla.com.ua/luhanska-oblast) | no operator or queue IDs exposed | unavailable: page says schedule data is not published |
| Херсонська | [region](https://mapasvitla.com.ua/khersonska-oblast) | no operator or queue IDs exposed | unavailable: page says schedule data is not published |

## Other sources and live checks

| Source | Latest check | Regional mapping state |
|---|---|---|
| alerts.energy | [Cherkasy 4.2](https://alerts.energy/cherkaska-oblast/schedule/cherkaska-oblast-oblenergo/4.2) had prior exact-page evidence; homepage returned HTTP 429 previously. Current fetch failed at transport level. No retry after rate limiting. | Cherkasy route remains configured with historical live evidence; no current regional schedule could be revalidated |
| bezsvitla.com.ua | 25 regional landing pages were fetched on `2026-11-28`; all returned HTTP 200, 22 contained current schedules and 3 explicitly had no schedule. | Only Cherkasy is safe: the page links to Cherkasyoblenergo and all 12 queue cards parse with matching region/operator context. Other regions have no supported queue-to-operator mapping. |
| alerts.org.ua | Homepage returned HTTP 403; no retry. | Legacy fallback only; no regional operator or queue mapping is verified |

BezSvitla regional inventory (all landing pages HTTP 200, no redirect, checked
`2026-11-28`; schedule-bearing pages showed date `2026-11-28` and full-day
intervals; operator IDs are not asserted unless proven):

| Region | Exact regional URL | Observed queue cards | Operator evidence | Live page / parser result |
|---|---|---:|---|---|
| Вінницька | [region](https://bezsvitla.com.ua/vinnytska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Волинська | [region](https://bezsvitla.com.ua/volynska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Дніпропетровська | [region](https://bezsvitla.com.ua/dnipropetrovska-oblast) | 24 | no supported operator/queue mapping | HTTP 200; dated schedule; not a safe bot target |
| Донецька | [region](https://bezsvitla.com.ua/donetska-oblast) | 0 | none | HTTP 200; no schedule date or queue cards |
| Житомирська | [region](https://bezsvitla.com.ua/zhytomyrska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Закарпатська | [region](https://bezsvitla.com.ua/zakarpatska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Запорізька | [region](https://bezsvitla.com.ua/zaporizka-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Івано-Франківська | [region](https://bezsvitla.com.ua/ivano-frankivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Київська | [region](https://bezsvitla.com.ua/kyivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Кіровоградська | [region](https://bezsvitla.com.ua/kirovohradska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Луганська | [region](https://bezsvitla.com.ua/luhanska-oblast) | 0 | none | HTTP 200; no schedule date or queue cards |
| Львівська | [region](https://bezsvitla.com.ua/lvivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Миколаївська | [region](https://bezsvitla.com.ua/mykolaivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Одеська | [region](https://bezsvitla.com.ua/odeska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Полтавська | [region](https://bezsvitla.com.ua/poltavska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Рівненська | [region](https://bezsvitla.com.ua/rivnenska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Сумська | [region](https://bezsvitla.com.ua/sumska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Тернопільська | [region](https://bezsvitla.com.ua/ternopilska-oblast) | 14 | no supported operator/queue mapping | HTTP 200; dated schedule; not a safe bot target |
| Харківська | [region](https://bezsvitla.com.ua/kharkivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Херсонська | [region](https://bezsvitla.com.ua/khersonska-oblast) | 0 | none | HTTP 200; no schedule date or queue cards |
| Хмельницька | [region](https://bezsvitla.com.ua/khmelnytska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Черкаська | [region](https://bezsvitla.com.ua/cherkaska-oblast) | 12 (`1.1`–`6.2`) | official link to `cherkasyoblenergo` | HTTP 200; all 12 cards pass strict parser/manager fixture checks; queue `4.2` individually live-verified |
| Чернівецька | [region](https://bezsvitla.com.ua/chernivetska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| Чернігівська | [region](https://bezsvitla.com.ua/chernihivska-oblast) | 12 (`1.1`–`6.2`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |
| м. Київ | [region](https://bezsvitla.com.ua/kyiv) | 60 (`1.1`–`60.1`) | no verified operator ID | HTTP 200; dated schedule; not a safe bot target |

The route catalog contains 25 region landing pages. The separate queue sitemap
lists 326 queue-specific URLs, but those child URLs were not individually
fetched. The 25-page live crawl found 22 pages with 326 raw queue cards and
three pages without schedules. The adapter can parse cards on those pages,
but 314 are not safe manager targets because their exact operator mapping is
not configured. Do not treat sitemap membership as a successful parse.

Additional public operator checks for regions without a safe queue mapping:

| Region | Operator / ID | Exact URL | HTTP / schedule evidence |
|---|---|---|---|
| Донецька | DTEK Donetsk Electric Networks; operator ID not exposed | [official outage lookup](https://www.dtek-dem.com.ua/ua/shutdowns) | HTTP 200; interactive address-based form, no static queue schedule or schedule date in the fetched page |
| Чернівецька | Chernivtsioblenergo; no site operator ID confirmed | [operator homepage](https://oblenergo.cv.ua/) | HTTP 403; no retry |
| Херсонська | Khersonoblenergo; not confirmed from the inaccessible page | [candidate operator homepage](https://www.ksoe.com.ua/) | transport-level DNS/TLS failure; no retry |
| Луганська | operator and ID not confirmed | [candidate operator homepage](https://energy.lg.ua/) | DNS lookup failure; no retry |

The 288-page check excluded duplicate requests for same-day known-live routes.
Two additional Dnipropetrovsk queue `1.1` pages returned current data but
remain unusable without operator selection. Chernivtsi `1.1` returned HTTP 200
without schedule data. Region-only Donetsk, Luhansk, and Kherson pages returned
HTTP 200 and explicitly reported no schedule. Sitemap membership alone was
not counted as a valid schedule.

The MapaSvitla adapter validates exact canonical URL, region, operator, queue,
Kyiv-local schedule date, and full-day intervals. The new fixture covers an
explicitly empty outage plan as a full-day `on` schedule; generic missing-data
copy remains incomplete and is never treated as power-on. Other queue IDs
are now live-verified in the coverage metadata. The runtime manager continues
to enforce update-age limits when a source exposes an update timestamp.

## Telegram integration audit

The `/start` region-list fallback, region callback token, `/graph` success,
cached and unavailable messages, and `/notify_on` schedule path are covered by
mocked integration tests. No real bot or token was used. `/notify_off` updates
the user's notification flag without requesting a schedule. Registration now
checks configured region/queue routes before advancing or saving a profile;
this is a local mapping check and performs no HTTP request. It prevents
unsupported regions and invented subqueues from being stored as configured
profiles. There is no operator-choice step, so overlapping Dnipropetrovsk
operators remain unavailable in Telegram.
Runtime source selection now requires a live-verified operator and exact queue;
operatorless results are excluded from selection, cache, and consensus. A
cached graph may still be shown as stale by `/graph`, but it cannot update
notification state or generate a `/notify_on` warning. The legacy direct
Alerts.org.ua fallback is gated by a verified operator/queue mapping; none is
currently configured.

## Coverage summary and limitations

- Ten oblasts have at least two source pages with current schedule content:
  Vinnytsia (MapaSvitla + BezSvitla), Cherkasy, Kharkiv, Zhytomyr, Sumy,
  Mykolaiv, Kirovohrad, Zaporizhzhia, Khmelnytskyi, and Lviv. Kyiv city also
  has two such pages. This counts observed schedule content, not usable
  independent sources: e-grafik exposes no source-verified operator ID on any
  of its 12 pages, so Cherkasy is the only oblast with multiple
  region/operator-bound bot sources. Alerts.energy remains configured there
  but is stale/rate-limited.
- Ten oblasts have one configured current MapaSvitla source: Vinnytsia, Volyn,
  Chernihiv, Ivano-Frankivsk, Kyiv oblast, Odesa, Poltava, Rivne, Ternopil,
  and Zakarpattia.
- No safe configured mapping: Dnipropetrovsk (two overlapping operators and no
  selector), Chernivtsi (plain queues `1`–`12` cannot be represented without
  inventing subqueues), Donetsk (no current schedule), Kherson, and Luhansk.
- Kyiv city is distinct from Kyiv oblast. e-grafik uses `.1` queues through
  `60.1`; MapaSvitla's exact live checks include `1.1`, `2.1`, and `60.1`.
- e-grafik does not expose operator IDs on any of its 12 checked pages. All
  188 queue-card observations intentionally retain a null operator and are
  rejected by the production manager rather than inventing operator mappings.
- BezSvitla's Vinnytsia page has a current schedule, but no supported
  queue-to-operator mapping is confirmed. The revised adapter validates region
  and source context; it does not reuse the former hardcoded Cherkasy identity.
- alerts.energy remained rate-limited (HTTP 429); Alerts.org.ua returned HTTP
  403. No CAPTCHA, Cloudflare, authentication, or rate-limit protections were
  bypassed.
- The separately polled KolySvitlo shadow source returned HTTP 200 and a
  current page date, but its adapter rejected queue 4.2 because no valid
  interval data was present in the expected HTML format. It is not counted as
  a current source.
- No live Telegram conversation or deployment was performed. Bot flows were
  checked using mocked tests only.

**Conclusion: NOT_READY.** All configured MapaSvitla queues for 19 oblasts and
Kyiv city passed the page/adapter check, but five oblasts still lack a safe
configured bot mapping. Failover/failback and freshness checks prevent using
unavailable or mismatched schedules; they do not fill missing coverage. A
canary would still expose users in those regions to unavailable schedules.

## First-party coverage evidence ledger (2026-12-04)

This supplemental review distinguishes an observed aggregator route from a
confirmed DSO assignment or an operator-published queue catalog. The
[NEURC licensing register](https://www.nerc.gov.ua/reyestri-nkrekp/licenzijnij-reyestr-nkrekp)
links an XLSX dated 2026-10-31 (page updated 2026-11-04), but the spreadsheet
contents were not available for verification in this review. The register
therefore does not establish any operator-to-region mapping below.

`M` means the operator slug and queue range were observed on MapaSvitla during
the 2026-11-28 audit; it is third-party evidence, not a primary-source
confirmation. `No official groups confirmed` means that no complete queue
catalog was exposed by a reviewed operator source. The official
[Cherkasyoblenergo outage lookup](https://www.cherkasyoblenergo.com/off) was
rechecked on 2026-12-04: it offers schedule lookup by outage type, date and
account, but does not publish a static queue catalog.

| Region | DSO assignment / official schedule source | Groups observed / confirmed | Gap and evidence |
|---|---|---|---|
| Вінницька | Candidate route ID `voe` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/vinnytska-oblast/voe/1.1) |
| Волинська | Candidate `volynoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/volynska-oblast/volynoblenergo/1.1) |
| Дніпропетровська | Candidate routes `cek` and `dtek-dnem` (M); [CEK official site](https://cek.dp.ua/) confirms the enterprise exists, not its complete service territory; DTEK schedule page was inaccessible in this review | M: CEK 12 (`1.1`–`6.2`), DnEM 18 (`1.1`–`18.1`); none confirmed by either operator | Overlapping queue IDs, no bot operator selector, no first-party full queue catalogs; [CEK route](https://mapasvitla.com.ua/dnipropetrovska-oblast/cek/1.1), [DnEM route](https://mapasvitla.com.ua/dnipropetrovska-oblast/dtek-dnem/1.1) |
| Донецька | DTEK Donetsk named by M; [official outage lookup](https://www.dtek-dem.com.ua/ua/shutdowns) is address-based and was blocked by Incapsula during this review | No static groups confirmed | No schedule date or complete group list; [M region page](https://mapasvitla.com.ua/donetska-oblast) |
| Житомирська | Candidate `zhytomyroblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/zhytomyrska-oblast/zhytomyroblenergo/1.1) |
| Закарпатська | Candidate `zakarpattiaoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/zakarpatska-oblast/zakarpattiaoblenergo/1.1) |
| Запорізька | Candidate `zaporizhzhiaoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/zaporizka-oblast/zaporizhzhiaoblenergo/1.1) |
| Івано-Франківська | Candidate `prykarpattiaoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/ivano-frankivska-oblast/prykarpattiaoblenergo/1.1) |
| Київська | Candidate `dtek-krem` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | Distinct from Kyiv city; no reviewed official queue list; [M route](https://mapasvitla.com.ua/kyivska-oblast/dtek-krem/1.1) |
| м. Київ | Candidate `dtek-kem` (M); no first-party assignment confirmed | M: 60 (`1.1`–`60.1`, `.1` only); none confirmed by operator | Distinct from Kyiv oblast; no reviewed official queue list; [M route](https://mapasvitla.com.ua/kyiv/dtek-kem/1.1) |
| Кіровоградська | Candidate `kirovohradoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/kirovohradska-oblast/kirovohradoblenergo/1.1) |
| Луганська | Operator not confirmed; candidate official site was unreachable in the earlier audit | No groups confirmed | No current schedule or operator evidence; [M region page](https://mapasvitla.com.ua/luhanska-oblast) |
| Львівська | Candidate `lvivoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/lvivska-oblast/lvivoblenergo/1.1) |
| Миколаївська | Candidate `mykolaivoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/mykolaivska-oblast/mykolaivoblenergo/1.1) |
| Одеська | Candidate `dtek-oem` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/odeska-oblast/dtek-oem/1.1) |
| Полтавська | Candidate `poltavaoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/poltavska-oblast/poltavaoblenergo/1.1) |
| Рівненська | Candidate `rivneoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/rivnenska-oblast/rivneoblenergo/1.1) |
| Сумська | Candidate `sumyoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/sumska-oblast/sumyoblenergo/1.1) |
| Тернопільська | Candidate `ternopiloblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/ternopilska-oblast/ternopiloblenergo/1.1) |
| Харківська | Candidate `kharkivoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/kharkivska-oblast/kharkivoblenergo/1.1) |
| Херсонська | Candidate Khersonoblenergo not confirmed; its candidate site failed DNS/TLS in the earlier audit | No groups confirmed | No current schedule or primary-source evidence; [M region page](https://mapasvitla.com.ua/khersonska-oblast) |
| Хмельницька | Candidate `khmelnytskoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/khmelnytska-oblast/khmelnytskoblenergo/1.1) |
| Черкаська | Cherkasyoblenergo is the first-party source; official lookup linked above | M: 12 cards (`1.1`–`6.2`); `4.2` individually checked in the source audit; no official static groups confirmed | Official lookup is account-based, not a complete queue catalog; [M route](https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/1.1) |
| Чернівецька | Candidate `chernivtsioblenergo` (M); official operator homepage returned HTTP 403 in the earlier audit | M shows plain groups `1`–`12`; no subqueues confirmed | Queue `1.1` had no schedule; do not infer `.1` subqueues; [M page](https://mapasvitla.com.ua/chernivetska-oblast/chernivtsioblenergo/1.1) |
| Чернігівська | Candidate `chernihivoblenergo` (M); no first-party assignment confirmed | M: 12 (`1.1`–`6.2`); none confirmed by operator | No reviewed official queue list; [M route](https://mapasvitla.com.ua/chernihivska-oblast/chernihivoblenergo/1.1) |

**Result:** the accessible Cherkasy operator lookup does not expose a complete
public queue catalog; the DTEK Donetsk lookup is address-based and was
inaccessible in this review. The other operator names and queue ranges in the
table are route/aggregator observations, not verified DSO assignments. No
region currently has a complete first-party group inventory adequate to
populate or verify the production Manifest. Keep
`COVERAGE_MANIFEST_VERIFIED = False`.
