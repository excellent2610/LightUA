# Source-level schedule audit

**Snapshot:** 2026-11-28 13:20 Europe/Kyiv

The subsequent code-stabilization pass made no live HTTP requests; counts and
URLs below remain the dated snapshot, not a new availability check.

This audit distinguishes page reachability from schedules accepted by the
production parser. It does not claim that a source is independently operated
or independently collects data unless the public evidence establishes that.
The BezSvitla robots and sitemap index/region/kyiv sitemap metadata were
rechecked at 2026-11-28 13:24 Europe/Kyiv; those discovery endpoints are not
counted as schedule pages.

## Counting rules

- A checked page is one distinct schedule URL. A homepage probe is counted
  separately from a schedule URL. Repeat requests to the same URL do not
  increase the distinct-page count.
- A current adapter-valid schedule must have a successful response, today's
  date in `Europe/Kyiv`, the requested region/operator/queue, and normalized
  intervals covering the complete day. HTTP 200, a queue card, a sitemap entry,
  or a fixture alone is not enough.
- If one regional HTML page supplies multiple queue targets, both page count
  and queue-target count are reported.
- “Safe bot targets” additionally require the bot to be able to select the
  correct operator. Parser output with a missing or ambiguous operator is not
  counted as a safe target.
- e-grafik and BezSvitla live checks are dated 2026-11-28. The e-grafik
  sitemap and all 12 schedule pages were checked sequentially. No new request
  was made to alerts.energy after its HTTP 429 or to Alerts.org.ua after its
  HTTP 403. Historical fixtures are not current live evidence.

## Counts by source

| Source | Distinct pages checked | HTTP 200 / current schedule pages | Raw queue results parsed | Strict safe bot targets | Unsupported / rejected |
|---|---:|---|---|---:|---|
| [e-grafik](https://e-grafik.pp.ua/) | 12 schedule pages | 12/12 HTTP 200; all exposed `2026-11-28` data | 188/188 observed queue cards parsed with full-day intervals | 0/188 | No page exposes a source-verified operator ID; the manager rejects operatorless results. |
| [MapaSvitla](https://mapasvitla.com.ua/) | 294 schedule URLs | 290/294 queue pages had current, context-matching schedules | 290 current page results | 288 | Two Dnipropetrovsk pages have valid schedules but no operator-selection step; Chernivtsi 1.1 had no schedule; Donetsk, Kherson, and Luhansk explicitly had no published schedule. |
| [BezSvitla](https://bezsvitla.com.ua/) | 25 regional pages | 25/25 HTTP 200; 22 pages had current schedule cards, 3 had none | 326 queue cards showed current-date, full-day intervals | 12/326 | Only Cherkasy is bound to an exact region and official operator link. The other 314 cards lack a supported operator mapping. |
| [alerts.energy](https://alerts.energy/) | 2 URLs: historical schedule and homepage probe | 0 current schedules; fixture dated 2026-10-17; homepage HTTP 429 | 0 | 0 | No revalidation after 429. The shadow-manager URL differs from the previously checked route. |
| [Alerts.org.ua](https://alerts.org.ua/) | 1 homepage URL | 0 current schedules; HTTP 403 | 0 | 0 | No retry after 403 and no exact regional schedule page validated. |
| [KolySvitlo](https://kolysvitlo.com/schedule/cherkasy_oblenergo) (shadow only) | 1 schedule URL | 0/1 adapter-valid schedules; page date `2026-11-28` | 0 | 0 | Live HTML has 12 queue rows but no `.ks-bar[title]` intervals expected by the adapter. |

Page-level outcomes, separate from queue-card counts:

| Source | Current schedule pages | Stale | No schedule / unavailable | Blocked (403/429) | Unresolved identity / invalid |
|---|---:|---:|---:|---:|---|
| e-grafik | 12 | 0 | 0 | 0 | 12 pages have no source-verified operator ID |
| MapaSvitla | 290 queue pages | 0 | 4 | 0 | 2 Dnipropetrovsk pages cannot be selected by operator in the bot |
| BezSvitla | 22 | 0 | 3 | 0 | 21 schedule-bearing pages lack a supported operator mapping |
| alerts.energy | 0 | 1 stale historical schedule fixture | 0 | 1 homepage probe (429) | Route identity differs between configured and previously checked URLs |
| Alerts.org.ua | 0 | 0 | 0 | 1 homepage (403) | No regional schedule URL validated |
| KolySvitlo (shadow only) | 1 dated page, but invalid | 0 | 0 | 0 | 1 page rejected: adapter found no valid interval rows |

These are not additive with the queue-target totals: a single regional page can
contain many queue cards, and blocked homepage probes are not schedule pages.

### e-grafik details

The sitemap contains 12 schedule URLs. All returned HTTP 200 without redirects
and exposed `data-date=2026-11-28` with `data-status=ok`. Their `statusBar`
timestamps were within the manager's 36-hour freshness limit at 13:20
Europe/Kyiv.

The 10 pages represented in `SOURCE_REGION_TARGETS` contain 158 queue cards:
eight pages with 12 cards each, two Khmelnytskyi cards, and 60 Kyiv-city cards.
The adapter parsed all 158 into full-day intervals. The current live HTML
exposes region and queue data but no operator ID or operator attribute. The
previous implementation echoed `cherkasyoblenergo` from target configuration
for Cherkasy; that was not evidence from the source page, so none of these
results is safe for the manager.

The sitemap additionally lists two distinct Dnipropetrovsk URLs. `dnipro-cek`
has 12 cards (`1.1`–`6.2`) and the page title names ЦЕК; `dnipro-dnem` has 18
cards (`1.1`–`18.1`) and the title names ДнЕМ. The adapter parsed all 30 cards,
but neither page exposes a machine-readable operator ID and neither is
configured as a bot target. Their overlapping queue IDs must not be merged.

Counts: 12 pages, 12 with current dated data, 188 queue-card parses, 0 stale,
0 blocked, and 188 operator-unbound queue results. The manager rejects these
operatorless results.

Exact page URLs and queue IDs are listed in
[`REGIONAL_COVERAGE.md`](./REGIONAL_COVERAGE.md#e-grafik-routes).

### MapaSvitla details

The 294 URLs comprise 288 configured queue routes (19 oblasts × 12 plus Kyiv
city × 60), two Dnipropetrovsk operator-specific queue pages, one Chernivtsi
queue page, and three region-only pages for Donetsk, Kherson, and Luhansk.
All returned HTTP 200 in the 2026-11-28 audit. The 288 configured routes and
the two Dnipropetrovsk pages had current schedule data with matching route,
region, operator, queue, date, and full-day intervals. The two Dnipropetrovsk
results are still not bot-selectable because the bot has no operator choice.
The other four pages had no valid queue schedule.

Exact regional URLs, queue ranges, and exception reasons are in
[`REGIONAL_COVERAGE.md`](./REGIONAL_COVERAGE.md#mapasvitla-routes).

### BezSvitla details

The sitemap inventory contains 25 region landing pages (24 oblasts and Kyiv).
Twenty-three pages were fetched in the sequential crawl; Vinnytsia and
Cherkasy had already been checked earlier on the same date. All 25 unique
pages returned HTTP 200 without redirects. Twenty-two contained a current
`2026-11-28` schedule, queue cards, and full-day intervals; Donetsk, Luhansk,
and Kherson had no queue cards or schedule date.

The regional pages expose 266 oblast queue cards and 60 Kyiv-city cards. The
queue sitemap lists 326 queue-specific URLs, but those child URLs were
inventoried, not individually fetched; the parser uses the regional page and
selects its exact queue card. The 22 schedule-bearing pages contain 326 cards:
12 for Cherkasy, 12 for Vinnytsia, 24 for Dnipropetrovsk, 14 for Ternopil,
60 for Kyiv, and 12 each for the other 17 schedule-bearing oblasts.

The old adapter assigned `cherkasyoblenergo` to every page and did not verify
the region. That made its apparent non-Cherkasy successes invalid. The revised
adapter requires the requested source-region slug, a matching page region,
the exact queue label, an explicit `on`/`off` state, a timezone-aware source
update timestamp, and an official source link that maps to the configured
operator ID. Only the Cherkasy page contains the tested official link
`https://www.cherkasyoblenergo.com/off`; all 12 of its queue cards pass the
adapter and the manager fixture check. The other 314 cards are not safe
targets, even where an external operator link is present, because no exact
supported queue-to-operator mapping is configured. The three no-schedule
pages are also not supported.

`sitemap-main-pages.xml` and `sitemap-rems.xml` were inventoried (1,432 and
210 URL entries respectively) but their city/district pages were not crawled.
The exact 326 queue-specific URLs from the sitemap remain individually
unverified.

The count is therefore 25 distinct landing pages, 25 HTTP 200, 22 with current
schedule data, 326 raw queue-card parses, 12 strict operator-bound queue
targets, 314 operator-unbound queue cards, 3 pages with no schedule, 0 stale
schedule dates, and 0 blocked pages.

### alerts.energy route discrepancy

The regional coverage route is
`https://alerts.energy/cherkaska-oblast/schedule/cherkaska-oblast-oblenergo/4.2`.
The shadow manager instead targets
`https://alerts.energy/cherkaska-oblast/schedule/cherkaska_oblast_uz/4.2`.
The adapter derives the operator ID from that path, so the two URLs do not
produce the same identity. The first route has only historical
2026-10-17 fixture evidence; the source homepage returned HTTP 429 on
2026-11-28. No request was made after the 429, and no operator identity or
current schedule is inferred for the shadow-manager route.

## Upstream and independence

| Source | What public evidence establishes |
|---|---|
| e-grafik | No machine-readable operator ID was found on the 12 checked pages; upstream acquisition is unknown |
| MapaSvitla | Operator-specific routes are visible; independent data acquisition is not established |
| BezSvitla | Cherkasy explicitly links to Cherkasyoblenergo; upstream acquisition is not established |
| alerts.energy | Historical page identifies queue and update text; upstream relationship is unknown |
| Alerts.org.ua | Current page could not be inspected after HTTP 403; upstream relationship is unknown |
| KolySvitlo | The page attributes its data to Cherkasyoblenergo; it is not independent of that operator. Whether it shares an upstream feed with another aggregator is unknown |

No undocumented or protected API was called. The public KolySvitlo HTML
contains inline request code, but this audit did not infer or call an endpoint
from it. No CAPTCHA, authentication, Cloudflare, or rate limit was bypassed.

## Conclusion

**NOT_READY.** MapaSvitla has 288 current, adapter-validated, operator-bound
queue routes, and BezSvitla adds 12 context- and operator-bound Cherkasy queue
targets from one regional page. e-grafik yielded 188 raw schedule parses but
zero operator-bound results, so the manager rejects them. Five oblasts still
lack safe bot mappings. alerts.energy is stale/rate-limited with a route
identity discrepancy, Alerts.org.ua is blocked, and KolySvitlo's current page
is rejected by its adapter. Page reachability and configured routes do not
close these gaps; do not enable a user-facing canary or e-grafik fallback.
