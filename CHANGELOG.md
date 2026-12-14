## Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) (as of version 1.2.0).

## [Unreleased]

### Added

- Expose warc2zim's `--directory-redirect-forms`, so that the forms of a directory URL the crawler did not request (the slash-less path, `index.html`, ...) redirect to the one it did instead of 404'ing (openzim/warc2zim#525)
- Optionally cache crawled chunks in S3 (`--s3-url-with-credentials`), so that a later run resumes from the bucket instead of re-crawling. A chunk is stored only once its crawl exited 0 and its partial captures were repaired, and is keyed on its membership and each seed's opaque `version` ; a crawler upgrade does not invalidate it, so the cache is to be cleared by hand should one call for a re-crawl. A seed file may now be JSONL (`{"url": ..., "version": ...}`), and one living in the configured bucket is fetched as an object rather than over plain HTTP. The cache lives under a key prefix of its own per ZIM name (`zimit-chunk-cache/<name>`), so that one recipe's cache can be cleared alone and recipes never share a chunk crawled with different settings ; the prefix is configurable (`--chunk-cache-prefix`), so a corpus whose chunks are expensive to rebuild can be given its own retention by a bucket lifecycle rule (#628, #649, #650)
- Crawl the seeds in chunks of about 100 (`--chunk-size`, 0 to disable), each into its own collection, so that a failure costs one chunk rather than the whole crawl. Boundaries are content-defined, so adding or removing a seed perturbs one chunk instead of shifting every later one. Each chunk captures everything its pages reference, rather than only what earlier chunks had not already written, so a chunk is a self-contained artifact. Costs about 1.2% of crawl time in browser restarts and one copy of each shared asset in the WARCs, and leaves the ZIM unchanged. `--collection` cannot be combined with a chunked crawl, since each chunk needs its own, and doing so now fails rather than warning (#627)
- Detect pages a crawl captured incompletely and re-crawl just those, before converting. When a page outruns its load budget the crawler skips its behaviors, records it as crawled and exits 0, so nothing signalled that the capture was partial ; `loadState` in `pages.jsonl` does, and a repair round re-crawls exactly those pages with `--depth 0` (#625)
- Run a single-page test crawl and real warc2zim conversion before the full crawl, to catch most warc2zim failures early instead of after a potentially very long crawl (#604)

### Changed

- Upgrade to browsertrix crawler 1.15.5. A crawl which skips every page -- all of them excluded, or disallowed by robots.txt -- now exits 2 (its new `AllPagesSkipped`) instead of 1, and a seed disallowed by robots.txt is logged as an error rather than at debug level ; such a crawl was already fatal for zimit and remains so. Chunks cached by an earlier run are re-crawled once, since the crawler version was dropped from their cache key (#648, #649)
- Move zimit's own exit codes to a dedicated 100+ range so they never collide with Browsertrix Crawler's own exit codes (#604)

### Removed
- Drop `--dedupPolicy` (and `dedup_policy` from `offliner-definition.json`). Browsertrix Crawler only ever handed it to pywb, removed it in 1.6.3 once pywb was gone (webrecorder/browsertrix-crawler#847), and ignores unknown options, so it has had no effect for several crawler releases. Passing it now fails, like any other argument warc2zim does not know (#635)
### Fixed
- Stop passing `--collection` twice to Browsertrix Crawler: it appeared twice in the list of forwarded arguments, and yargs turns a repeated string option into an array, so a non-chunked crawl given `--collection` crashed the crawler with `filename.replace is not a function` (#635)
- Check in the integration tests that every flag zimit forwards to Browsertrix Crawler is one `crawl --help` lists, and is forwarded only once ; the crawler ignores unknown options, so nothing else catches a renamed or dropped one (#635)

- Wait for the previous invocation's redis to be gone before starting the crawler, for every invocation rather than only before a chunk. The crawler starts its own redis but only tries once, while retrying the connection forever, so a crawl launched while the port is still held waits for a server that never arrives ; a repair crawl, launched in the same second as the chunk crawl before it, hung a task for 17 hours (#646)
- Actually drop the crawler's dedup sets between chunks, by removing the redis dump rather than asking a redis-cli: the crawler spawns its own redis-server per crawl and kills it as it exits, so between two chunks nothing was listening and every attempt failed with "connection refused". The sets reach the next chunk through the dump redis writes on its way out, so that is what gets removed, once the server writing it is gone. It is only attempted when a crawl has run since the last time, so a run whose chunks all come from the cache no longer warns at every one of them -- and a warning here now means something went wrong (#644)
- Weigh zimit progress (`--zimit-progress-file`) by chunk instead of converting the crawler's counts as if they described the whole crawl: a chunked crawl restarts them from zero at every chunk, and so does every repair round, so progress dropped back to the start of the crawl at each boundary and its total only ever described one chunk. Progress is now reported on a fixed 0-100 scale, the crawl accounting for the first 90 and the conversion for the rest, never goes backwards, and moves for a chunk restored from the cache, which runs no crawler at all. A page the crawler gave up on now counts as settled, so a crawl whose pages mostly fail no longer looks stalled (#636)
- Update the integration test's expected crawl counts: the test website gained a `/404-response-with-content` route, linked from `http-return-codes.html` and hence crawled, when openzim/warc2zim's `test-website` tag was moved to deploy it (openzim/warc2zim#506)
- Give `chunk_size`, `s3_url_with_credentials` and `chunk_cache_prefix` an `alias` in `offliner-definition.json`. Zimfarm camelCases a key that has no alias, so it was sending `--chunkSize`, `--s3UrlWithCredentials` and `--chunkCachePrefix`, none of which zimit defines ; unknown arguments are forwarded to warc2zim, so a task died in the early warc2zim argument check over an unrecognised argument instead of chunking or caching (#633)
- Drop `replay_viewer_source` from `offliner-definition.json`: it has been offered since the definition's first commit and is implemented in neither zimit nor warc2zim, so setting it could only ever fail the task (#633)
- Pass the seed list to Browsertrix Crawler as a `--seedFile` instead of one `--seeds` argument per seed ; `argv` plus the environment is bounded by `ARG_MAX` (2 MiB on a typical Linux host) and a 25k-seed list already accounted for ~1.8 MB of it, so a larger seed list failed with `E2BIG` and nothing explained why (#626)
- Follow warc2zim's progress file key rename from `written` to `processed`, so that zimit progress keeps being updated during the ZIM creation phase (#440)

## [3.2.0] - 2026-11-24

### Added

- Add support for `--useRobots` (and its `--robots` alias) browsertrix crawler parameter (#565)
- Add regression coverage for WARC revisits redirecting a trailing-slash URL to the same path without the slash (#584)
- Log a periodic heartbeat during ZIM creation so long title-indexing phases are visibly active (#610)

### Changed

- Upgrade to browsertrix crawler 1.15.2 (#592)
- Install Python via `uv` instead of the deadsnakes PPA, to avoid Launchpad mirror outages (#608)
- Upgrade to browsertrix crawler 1.15.4, warc2zim 2.4.0 and other Python / GitHub Actions dependencies (#607)

### Fixed

- Fix crash when stats file has not been created yet (#544)
- Fix `--custom-behaviors` argument not being accepted due to a typo in its alias (#602)
- Fix ZIM paths being corrupted by an incorrect wombat.js replay-prefix computation, via zimscraperlib (#589, openzim/python-scraperlib#396, #408)
- Fix YouTube video support broken by a wombat.js POST→GET fetch bug, via zimscraperlib (#583, openzim/python-scraperlib#379)
- Fix error when passing multiple ZIM languages as a comma-separated string, via warc2zim (#506, openzim/warc2zim#478)

## [3.1.3] - 2026-07-31

### Changed

- Upgrade to browsertrix crawler 1.14.1, warc2zim 2.3.1, zimscraperlib 5.4.1 (#569, #572, #575)

## [3.1.2] - 2025-02-03

### Changed

- Upgrade to browsertrix crawler 1.11.2 (#542)

## [3.1.1] - 2025-01-24

### Changed

- Fix publishing of arm64 Docker image (#534, #538)
- Workaround upstream issue with https://dl.yarnpkg.com/debian public key (#536)

## [3.1.0] - 2025-01-21

### Added

- Added `--overwrite` flag to overwrite existing ZIM file if it exists (#399)

### Changed

- Fix issues preventing interrupted crawls from being resumed. (#499)
  - Ensure build directory is used explicitly instead of a randomized subdirectory when passed, and pre-create it if it does not exist.
  - Use all warc_dirs found instead of just the latest so interrupted crawls use all collected pages across runs when an explicit collections directory is not passed.
  - Don't cleanup an explicitly passed build directory.
- Upgrade to browsertrix crawler 1.11.1 and Python 3.14 + small other Python dep / Github actions upgrades (#532)
- Add back publishing of arm64 Docker image (#463)

## [3.0.5] - 2024-04-11

### Changed

- Upgrade to browsertrix crawler 1.6.0 (#493)

## [3.0.4] - 2024-04-04

### Changed

- Upgrade to browsertrix crawler 1.5.10 (#491)

## [3.0.3] - 2024-02-28

### Changed

- Upgrade to browsertrix crawler 1.5.7 (#483)

## [3.0.2] - 2024-02-27

### Changed

- Upgrade to browsertrix crawler 1.5.6 (#482)

## [3.0.1] - 2024-02-24

### Changed

- Upgrade to browsertrix crawler 1.5.4 (#476)

## [3.0.0] - 2024-02-17

### Changed

- Change solution to report partial ZIM to the Zimfarm and other clients (#304)
- Keep temporary folder when crawler or warc2zim fails, even if not asked for (#468)
- Add many missing Browsertrix Crawler arguments ; drop default overrides by zimit ; drop `--noMobileDevice` setting (not needed anymore) (#433)
- Document all Browsertrix Crawler default arguments values (#416)
- Use preferred Browsertrix Crawler arguments names: (part of #471)
  - `--seeds` instead of `--url`
  - `--seedFile` instead of `--urlFile`
  - `--pageLimit` instead of `--limit`
  - `--pageLoadTimeout` instead of `--timeout`
  - `--scopeIncludeRx` instead of `--include`
  - `--scopeExcludeRx` instead of `--exclude`
  - `--pageExtraDelay` instead of `--delay`
- Remove confusion between zimit, warc2zim and crawler stats filenames (part of #471)
  - `--statsFilename` is now the crawler stats file (since it is the same name, just like other arguments)
  - `--zimit-progress-file` is now the zimit stats location
  - `--warc2zim-progress-file` is the warc2zim stats location
  - all are optional values, if not set and needed temporary files are used

### Fixed

- Do not create the ZIM when crawl is incomplete (#444)

## [2.1.8] - 2024-02-07

### Changed

- Upgrade to browsertrix crawler 1.5.1, Python 3.13 and others (#462 + #464)

## [2.1.7] - 2024-01-10

### Changed

- Upgrade to browsertrix crawler 1.4.2 (#450)
- Upgrade to warc2zim 2.2.0

## [2.1.6] - 2024-11-07

### Changed

- Upgrade to browsertrix crawler 1.3.5 (#426)

## [2.1.5] - 2024-11-01

### Changed

- Upgrade to browsertrix crawler 1.3.4 and warc2zim 2.1.3 (#424)

## [2.1.4] - 2024-10-11

### Changed

- Upgrade to browsertrix crawler 1.3.3 (#411)

## [2.1.3] - 2024-10-08

### Changed

- Upgrade to browsertrix crawler 1.3.2, warc2zim 2.1.2 and other dependencies (#406)

### Fixed

- Fix help (#393)

## [2.1.2] - 2024-09-09

### Changed

- Upgrade to browsertrix crawler 1.3.0-beta.1 (#387) (fixes "Ziming a website with huge assets (e.g. PDFs) is failing to proceed" - #380)

## [2.1.1] - 2024-09-05

### Added

- Add support for uncompressed tar archive in --warcs (#369)

### Changed

- Upgrade to browsertrix crawler 1.3.0-beta.0 (#379), including upgrage to Ubuntu Noble (#307)

### Fixed

- Stream files downloads to not exhaust memory (#373)
- Fix documentation on `--diskUtilization` setting (#375)

## [2.1.0] - 2024-08-09

### Added

- Add `--custom-behaviors` argument to support path/HTTP(S) URL custom behaviors to pass to the crawler (#313)
- Add daily automated end-to-end tests of a page with Youtube player (#330)
- Add `--warcs` option to directly process WARC files (#301)

### Changed

- Make it clear that `--profile` argument can be an HTTP(S) URL (and not only a path) (#288)
- Fix README imprecisions + add back warc2zim availability in docker image (#314)
- Enhance integration test to assert final content of the ZIM (#287)
- Stop fetching and passing browsertrix crawler version as scraperSuffix to warc2zim (#354)
- Do not log number of WARC files found (#357)
- Upgrade dependencies (warc2zim 2.1.0)

### Fixed

- Sort WARC directories found by modification time (#366)

## [2.0.6] - 2024-08-02

### Changed

- Upgraded Browsertrix Crawler to 1.2.6

## [2.0.5] - 2024-07-24

### Changed

- Upgraded Browsertrix Crawler to 1.2.5
- Upgraded warc2zim to 2.0.3

## [2.0.4] - 2024-07-15

### Changed

- Upgraded Browsertrix Crawler to 1.2.4 (fixes retrieve automatically the assets present in a data-xxx tag #316)

## [2.0.3] - 2024-06-24

### Changed

- Upgraded Browsertrix Crawler to 1.2.0 (fixes Youtube videos issue #323)

## [2.0.2] - 2024-06-18

### Changed

- Upgrade dependencies (mainly warc2zim 2.0.2)


## [2.0.1] - 2024-06-13

### Changed

- Upgrade dependencies (especially warc2zim 2.0.1 and browsertrix crawler 1.2.0-beta.0) (#318)

### Fixed

- Crawler is not correctly checking disk size / usage (#305)

## [2.0.0] - 2024-06-04

### Added

- New `--version` flag to display Zimit version (#234)
- New `--logging` flag to adjust Browsertrix Crawler logging (#273)
- Use new `--scraper-suffix` flag of warc2zim to enhance ZIM "Scraper" metadata (#275)
- New `--noMobileDevice` CLI argument
- Publish Docker image for `linux/arm64` (in addition to `linux/amd64`) (#178)

### Changed

- **Use `warc2zim` version 2**, which works without Service Worker anymore (#193)
- Upgraded Browsertrix Crawler to 1.1.3
- Adopt Python bootstrap conventions
- Upgrade to Python 3.12 + upgrade dependencies
- Removed handling of redirects by zimit, they are handled by browsertrix crawler and detected properly by warc2zim (#284)
- Drop initial check of URL in Python (#256)
- `--userAgent` CLI argument overrides again the `--userAgentSuffix` and `--adminEmail` values
- `--userAgent` CLI arguement is not mandatory anymore

### Fixed

- Fix support for Youtube videos (#291)
- Fix crawler `--waitUntil` values (#289)

## [1.6.3] - 2024-01-18

### Changed

- Adapt to new `warc2zim` code structure
- Using browsertrix-crawler 0.12.4
- Using warc2zim 1.5.5

### Added

- New `--build` parameter (optional) to specify the directory holding Browsertrix files ; if not set, `--output`
directory is used ; zimit creates one subdir of this folder per invocation to isolate datasets ; subdir is kept only
if `--keep` is set.

### Fixed

- `--collection` parameter was not working (#252)

## [1.6.2] - 2023-11-17

### Changed

- Using browsertrix-crawler 0.12.3

### Fixed

- Fix logic passing args to crawler to support value '0' (#245)
- Fix documentation about Chrome and headless (#248)

## [1.6.1] - 2023-11-06

### Changed

- Using browsertrix-crawler 0.12.1

## [1.6.0] - 2023-11-02

### Changed

- Scraper fails for all HTTP error codes returned when checking URL at startup (#223)
- User-Agent now has a default value (#228)
- Manipulation of spaces with UA suffix and adminEmail has been modified
- Same User-Agent is used for check_url (Python) and Browsertrix crawler (#227)
- Using browsertrix-crawler 0.12.0

## [1.5.3] - 2023-10-02

### Changed

- Using browsertrix-crawler 0.11.2

## [1.5.2] - 2023-09-19

### Changed

- Using browsertrix-crawler 0.11.1

## [1.5.1] - 2023-09-18

### Changed

- Using browsertrix-crawler 0.11.0
- Scraper stat file is not created empty (#211)
- Crawler statistics are not available anymore (#213)
- Using warc2zim 1.5.4

## [1.5.0] - 2023-08-23

### Added

- `--long-description` param

## [1.4.1] - 2023-08-23

### Changed

- Using browsertrix-crawler 0.10.4
- Using warc2zim 1.5.3

## [1.4.0] - 2023-08-02

### Added

- `--title` to set ZIM title
- `--description` to set ZIM description
- New crawler options: `--maxPageLimit`, `--delay`, `--diskUtilization`
- `--zim-lang` param to set warc2zim's `--lang` (ISO-639-3)

### Changed

- Using browsertrix-crawler 0.10.2
- Default and accepted values for `--waitUntil` from crawler's update
- Using warc2zim 1.5.2
- Disabled Chrome updates to prevent incidental inclusion of update data in WARC/ZIM (#172)
- `--failOnFailedSeed` used inconditionally
- `--lang` now passed to crawler (ISO-639-1)

### Removed

- `--newContext` from crawler's update

## [1.3.1] - 2023-02-06

### Changed

- Using browsertrix-crawler 0.8.0
- Using warc2zim version 1.5.1 with wabac.js 2.15.2

## [1.3.0] - 2023-02-02

### Added

- Initial url check normalizes homepage redirects to standart ports – 80/443 (#137)

### Changed

- Using warc2zim version 1.5.0 with scope conflict fix and videos fix
- Using browsertrix-crawler 0.8.0-beta.1
- Fixed `--allowHashUrls` being a boolean param
- Increased `check_url` timeout (12s to connect, 27s to read) instead of 10s

## [1.2.0] - 2022-06-21

### Added

- `--urlFile` browsertrix crawler parameter
- `--depth` browsertrix crawler parameter
- `--extraHops`, parameter
- `--collection` browsertrix crawler parameter
- `--allowHashUrls` browsertrix crawler parameter
- `--userAgentSuffix` browsertrix crawler parameter
- `--behaviors`, parameter
- `--behaviorTimeout` browsertrix crawler parameter
- `--profile` browsertrix crawler parameter
- `--sizeLimit` browsertrix crawler parameter
- `--timeLimit` browsertrix crawler parameter
- `--healthCheckPort`, parameter
- `--overwrite` parameter

### Changed

- using browsertrix-crawler `0.6.0` and warc2zim `1.4.2`
- default WARC location after crawl changed
from `collections/capture-*/archive/` to `collections/crawl-*/archive/`

### Removed

- `--scroll` browsertrix crawler parameter (see `--behaviors`)
- `--scope` browsertrix crawler parameter (see `--scopeType`, `--include` and `--exclude`)


## [1.1.5]

- using crawler 0.3.2 and warc2zim 1.3.6

## [1.1.4]

- Defaults to `load,networkidle0` for waitUntil param (same as crawler)
- Allows setting combinations of values for waitUntil param
- Updated warc2zim to 1.3.5
- Updated browsertrix-crawler to 0.3.1
- Warc to zim now written to `{temp_root_dir}/collections/capture-*/archive/` where
  `capture-*` is dynamic and includes the datetime. (from browsertrix-crawler)

## [1.1.3]

- allows same first-level-domain redirects
- fixed redirects to URL in scope
- updated crawler to 0.2.0
- `statsFilename` now informs whether limit was hit or not

## [1.1.2]

- added support for --custom-css
- added domains block list (dfault)

## [1.1.1]

- updated browsertrix-crawler to 0.1.4
  - autofetcher script to be injected by defaultDriver to capture srcsets + URLs in dynamically added stylesheets

## [1.0]

- initial version using browsertrix-crawler:0.1.3 and warc2zim:1.3.3
