# kukan

Django site behind [kukanjiten.com](https://kukanjiten.com/) — Japanese kanji study material for
the Kanken exam, plus an Anki sync pipeline and three bolted-on utilities (`bustime`, `tempmon`, `brunch`).
Single self-hosted CentOS Stream 9 box, Apache in front of gunicorn, SQLite.
Python 3.12, Django 6.1.

## Apps

| App | What it is |
|---|---|
| `kukan` | The site proper: kanji, 四字熟語, 諺, example sentences, export to Anki |
| `tempmon` | PlayStation session/temperature logger fed by a hardware sensor POSTing to `add_temp_point` |
| `bustime` | Next 白61 bus: tobus.jp plus Toei's open data; public, no login. Its timetable refreshes itself daily, see `bustime/schedule.py` |
| `brunch` | Read-only, searchable copy of GDash's ブランチ・外食 tables, sent from the PC |
| `passkeys` | Login with a passkey (WebAuthn) beside the password |
| `utils_django` | Reusable bits: `FBaseCommand` (locking + logging for cron commands), Dropbox helper |

## Running it

Dependencies are managed by [uv](https://docs.astral.sh/uv/). `pyproject.toml` lists the direct
ones, `uv.lock` pins the full transitive set and is committed — there is no `requirements.txt`.
`uv sync` builds `.venv/`; `uv run` uses it without an activate step.

```bash
uv sync                              # or `uv sync --locked` to fail on a stale lock
uv run manage.py check
uv run manage.py test                # ~800 tests, ~10 s
uv run manage.py test --shuffle      # randomised order; what CI runs
uv run manage.py smoke_urls          # GETs every no-arg URL as a superuser
uv run manage.py runserver
uv run ruff check .                  # and `--fix` to apply
```

## Settings

`kukansite/settings/` is a package, and `DJANGO_SETTINGS_MODULE` picks one:

| Module | Used by | Notes |
|---|---|---|
| `base` | imported by the others | shared only; no `DEBUG`, no `SECRET_KEY` |
| `dev` | `manage.py` default | throwaway credentials, works with no env at all |
| `test` | `manage.py test` (auto) | blocks outbound sockets, MD5 hasher |
| `prod` | `wsgi.py` default | every secret required; raises if one is missing |

`manage.py` never picks `prod` by itself. On the box, source `/etc/kukan/kukan.env` first (it
names the module); `set_cron` writes the module it ran under into each crontab line.

`prod` reads `/etc/kukan/kukan.env` (root:fred 0640) — see `deploy/kukan.env.example`.
For dev, put real values in an uncommitted `.env` and use `uv run --env-file .env manage.py …`.

**Every view requires a login unless it says otherwise.** `LoginRequiredMiddleware` denies by
default; the entire public surface is the eight `@login_not_required` markers (`add_temp_point`,
`brunch.views.sync`, both bustime views, the two passkey login views, `LoginView`, `LogoutView`).
This replaced opting in per view, which had silently failed twice — see
`kukan/tests_access_control.py`.

**Log an error only for something the owner must know.** Errors are mailed, so nothing an anonymous
visitor can cause at will may be logged as one. Failed logins are limited per address, in
`kukan/login_limit.py`.

**`prod` has no fallbacks by design.** It replaced a `try: from settings_prod import * except
ImportError: pass` sitting under a checked-in `DEBUG = True`, which meant any import error inside
that file served full Django debug pages to the internet. If a variable is missing, the process
must not start.

`test` blocks AF_INET/AF_INET6 sockets, so any un-mocked HTTP call fails loudly instead of
silently depending on a third-party site. The two live contract tests are opt-in:

```bash
psn_token=... uv run manage.py test tempmon.tests.TestPsn
KUKAN_LIVE_WEB_TESTS=1 uv run manage.py test kukan.tests.TestDefinitionReal
```

After editing `pyproject.toml`, run `uv lock` and commit the result. CI uses `--locked`, so a
forgotten lock fails the build rather than silently resolving to different versions.

## Deployment

Apache owns :443, TLS, `/static` and `/.well-known`, and proxies everything else to gunicorn on
`127.0.0.1:8000` under systemd. It no longer loads Python. Everything needed is in `deploy/`,
and `deploy/UPGRADE.md` is the runbook.

| File | Installs as |
|---|---|
| `deploy/kukan.service` | `/etc/systemd/system/kukan.service` |
| `deploy/kukanjiten-httpd.conf` | `/etc/httpd/conf.d/kukan.conf` |
| `deploy/kukan.env.example` | `/etc/kukan/kukan.env` (root:fred 0640) |
| `deploy/gunicorn.conf.py` | read in place from the checkout |

The site runs from `/home/fred/kukan-app`, a release built on a PC; `/home/fred/kukan` is the old
site, kept as the way back. A deploy never builds anything on the server:

```bash
deploy/build-release.sh kukan-release.tar.gz                  # on the PC
scp kukan-release.tar.gz fred@kukanjiten.com:
ssh fred@kukanjiten.com bash kukan-app/deploy/live.sh update kukan-release.tar.gz
```

`live.sh` never lets the new code open the live database while the old site runs: WAL's side files
belong to the account that made them, and the two sites run under different ones.

**Memory is the constraint: the server has 451 MB.** Do not import `anki` or `dropbox` at module
level in anything the web application loads (`kukansite.tests_deploy.MemoryTest`), and compile
bytecode with `compileall -j 1`, not `UV_COMPILE_BYTECODE=1`, which uses every core at once.

**`ProxyPass /` must stay below every `Alias`**, each of which needs its own
`ProxyPass <path> !`. mod_proxy takes the first matching rule, so an alias underneath the
catch-all is dead — and for `/.well-known` that means certbot's challenge gets proxied to
Django, 404s, and renewal fails silently until the certificate expires.
`kukansite/tests_deploy.py` asserts the ordering; the staging container proves it at runtime.

**One worker, four threads.** One writer for one SQLite file, and one copy of the
application in memory. `DATABASES['OPTIONS']` therefore carries WAL, `busy_timeout` and
`transaction_mode=IMMEDIATE` — four threads on one file need all three.

The staging container (`Containerfile`) runs `kukansite.settings.prod` against
`deploy/staging.env` and a scrubbed database, and refuses to start until its own checks pass.
It is the only place the production settings module, the proxy and the TLS path get exercised
before the live box. The database arrives on a bind mount at `/data` and is scrubbed by the
image itself (`podman run ... kukan-staging scrub`), so no image ever contains one.
`deploy/REHEARSAL.md` runs it on the production box under a separate account — the only
way to test the `anki==24.11` ceiling, which exists because of that box's glibc 2.34.

`smoke_urls` is the cheap breadth-first net: it proves each view imports, its template compiles
and its queries run. Use it after any dependency or template change.

A development database goes at `db.sqlite3` in this directory (gitignored via `*sqlite*`). Get one
from the nightly Dropbox backup rather than building it from fixtures — several views only show
their interesting behaviour with real data. That copy carries real password hashes, a live PSN
token and live sessions, so strip them before using it anywhere but your own machine:

```bash
uv run manage.py scrub_local_db --yes-i-am-not-in-production
```

## PlayStation Network

`tempmon/psn.py` owns it. `get_psn()` builds the client on first use and keeps it for the life
of the process; `reset_psn(client)` replaces it, which is both how a new npsso token takes
effect and how tests install a fake. It always returns something — a `NullPsnClient` when there
is no usable token — so no caller checks for None.

**`get_current_game()` never raises.** The sensor firmware has no retry buffer, so a
temperature reading `add_temp_point` fails to store is gone. PSN being unreachable costs the
game attribution for those minutes and nothing else.

**PSNAWP is pinned exactly.** 3.x paces requests with `pyrate_limiter`, whose `try_acquire`
blocks indefinitely rather than failing — a drained bucket stalls every sensor POST until the
window rolls. Two defences: `PRESENCE_TTL` (25s, just under the measured 32s sensor interval,
so it collapses bursts without blurring ordinary readings) and `FAILURE_COOLDOWN` (300s, so an
outage does not make every POST pay a network timeout). The token expires every few months;
`/tempmon/psn_npsso_update/` shows the days remaining.

## Brunch

GDash, on the PC, owns the data and is the only place to edit it. `tools/push_brunch.py` runs on
that PC and POSTs `restaurants.json` and `visits.json` to `/brunch/sync/` when they change, with
`BRUNCH_SYNC_KEY` in the `X-Api-Key` header. `brunch/sync.py` then replaces both tables whole, so
anything edited here is lost at the next sync. Rows GDash has not finished with (no id, no date)
are left out and reported; a payload with no usable restaurant is refused.

Search runs on `search_text`, filled in at sync time by `brunch.models.normalise`, which folds
width, case and katakana/hiragana. Changing `normalise` therefore needs a
`push_brunch.py --force` before old rows match.

The pages share nothing with the kanji site: own `brunch/base.html`, no Bulma, all style in
`brunch.css`. Their font (Zen Maru Gothic, OFL) is cut down to kana and JIS level 1 kanji.

To send to the staging container, open its SSH tunnel, then
`python tools/push_brunch.py https://localhost:8443 --insecure` with the key from
`deploy/staging.env` in `BRUNCH_SYNC_KEY`.

## Frontend

Server-rendered HTML plus HTMX + Alpine.js and Bulma 1.x. **Vue 2, Buefy, axios and
`node_modules/` are gone** — Stage 10 replaced them page by page (see PLAN.md); there is no
JavaScript build step and no `package.json` anywhere in the repo.

- **`kukan/templates/base.html`** is the one base template: links the vendored files below,
  includes `ui/toasts.html`, and offers `{% block navbar %}`, `{% block extra_head %}` and
  `{% block body %}`. `base_ext.html` adds the fixed navbar and a container;
  `tempmon/base.html` adds the PSN-status hero and its own favicons.
- **`kukan/static/vendor/`** holds htmx, Alpine.js, Bulma, ECharts and the MDI webfont as
  fetched, minified files. `kukan/static/vendor/VERSIONS.md` has exact versions and the
  `curl` to bump one. `kukan/tests_templates.py` fails the build if a template ever links a
  CDN again.
- **`kukan/static/css/legacy-parity.css` must load after Bulma.** The old site never loaded
  Bulma directly — it loaded `buefy.css`, which bundles its own Bulma build with Buefy's
  palette *and component behaviour* on top. Swapping in stock `bulma.min.css` reverted
  everything Buefy had been supplying to Bulma's defaults. This file pins it back, in two
  parts, from values read out of `buefy.css` on `stage-8-psnawp` rather than by eye:
  - **Palette, radius, type.** Buefy's primary is purple `#7957d5`, not Bulma's turquoise
    `#00d1b2`, and its `link` is the same purple. Bulma 1.x also tints every grey
    `hsl(221, 14%, …)` where Buefy's were pure neutral, and rounds corners 4px → 6px. The
    overrides go on Bulma's `-h`/`-s`/`-l` custom properties, which its whole ramp — hover,
    active, light, dark, invert — is derived from; overriding a composed `--bulma-primary`
    would not work. `*-invert-l` is pinned too: Bulma derives text-on-colour from the
    colour's own lightness, which gives dark text on the purple where the old site had white.
  - **Mobile dropdowns.** `<b-dropdown>` defaulted to `mobile-modal`, so under 1088px every
    dropdown became a centred, scrollable sheet. Bulma's `.dropdown` does not, so a filter
    chip near the right edge opened a menu off-viewport and the bushu grid ran off the bottom
    with the 適用 button unreachable. Only the filter bar uses `.dropdown`; the navbar uses
    `.navbar-dropdown` and is untouched.
- **The stroke-order font is woff2, and cached for a year.** `KanjiStrokeOrders_v4.005.woff2`
  is 8406 glyphs at 6.6 MB, against the 17.2 MB v4.002 `.ttf` the old site shipped — woff2 is
  Brotli-compressed, TrueType is not. v4.005 also covers six kanji v4.002 did not
  (噓 嚙 姸 屛 幷 搔). **134 of the site's 6186 kanji still have no stroke-order glyph** and
  fall back to the body font with no indication; there is no free source for them, KanjiVG
  included. It is only fetched on kanji detail pages,
  because that is the only place `div.kanji` renders, and it carries `font-display: swap` so
  the glyph is visible in the fallback face rather than blank while 6.6 MB arrives.
  `deploy/kukanjiten-httpd.conf` pins fonts to `max-age=31536000, immutable`, overriding the
  one-hour `ExpiresDefault` that otherwise re-downloaded the whole file every hour. That is
  safe only because the filename carries the version, so a new font is a new URL.
- **`data-theme="light"` on `<html>` is load-bearing.** Bulma 1.x ships an automatic
  `prefers-color-scheme: dark`; Bulma 0.9.4 did not. Removing the attribute turns the whole
  site black for anyone whose OS is set to dark, with no stylesheet here having changed.
- **`kukan/listview.py: FilteredListView`** serves all nine list pages. A normal request
  gets the full page; an htmx one gets a fragment chosen on the `HX-Target` header —
  `ui/_filter_results.html` (filter bar *and* rows) when the filter form applies, or
  `ui/_table.html` (rows only) for a sort header or page link.
  `TableData` and `FFilter.add_to_query()` are reused unchanged. `kukan/templates/ui/filters/`
  has one template per `FFilter.kind` (`string`, `checkbox`, `yomi-simple`, `min-max`, `yomi`,
  `bushu`, `daterange`), dispatched by `{% render_filter %}` — adding a filter type to a page
  means adding a row to `FILTER_TEMPLATES` in `kukan/templatetags/util_tags.py`, not editing
  that page's template.
- **Two table partials, on purpose.** `ui/_table.html` is the list-view one and owns
  `#results`, the hx-get sort links and `page_obj`. `ui/_static_table.html` is for pages
  holding several small tables at once (kanji_detail's tabs) and has none of that.
- **`ui/_filter_bar.html` is chips, not a stacked form.** A filter is hidden until
  `ﾌｨﾙﾀｰ追加` adds it; each active one is a chip whose dropdown holds its widget and its own
  適用; **nothing applies until 適用 or Enter**. Applying re-renders the bar as well as the
  rows, so which chips are up and what they hold always comes from the query string —
  filters carrying a value, plus `_show` for ones added but not yet filled in. That is
  deliberate: keeping it in Alpine and swapping only the table means two copies of the
  filter state that have to agree. `_show` is display state and must never reach
  `FFilter.add_to_query`.
- **Pagination elides.** `page_window` comes from `Paginator.get_elided_page_range`, wrapped
  in `list()` because it is a generator and the template would consume it. kanji_list is 310
  pages, and the first version of `_table.html` emitted 310 links.
- **`kukan/forms.py: BulmaModelForm`** gives every field a Bulma class, a placeholder (its
  own label, prefixed `（任意）` when optional) and `x-model`. Rendered through
  `{% render_single_field %}` → `ui/_field.html`. A `<select>` gets neither class nor
  placeholder: Bulma styles the wrapping `div.select`, which `ui/_field_control.html` adds.
- **`window.toast(message, type)`** is the client-side toast API; it shares
  `ui/toasts.html`'s region with Django's `messages`. `MESSAGE_TAGS` in `settings/base.py`
  maps message levels onto Bulma's colours (`error` → `is-danger`; Bulma has no `.error`).
- **`kukan/middleware.py: HtmxLoginRedirectMiddleware`** turns a `LoginRequiredMiddleware`
  redirect into an `HX-Redirect` header for htmx requests — otherwise htmx swaps the login
  page's HTML into whatever element made the request instead of navigating the browser
  there. Must sit after `django_htmx.middleware.HtmxMiddleware` and after
  `LoginRequiredMiddleware` in `MIDDLEWARE`.
- **`example_update.html` is a client-side component, deliberately.** Its five ajax endpoints
  return *values* — a definition for a textarea, reading options for a select, furigana to
  insert at the caret — not markup, and htmx swaps markup. It is Alpine + `fetch`, near-1:1
  with the Vue it replaced, and `/ajax/…` stays JSON. `kotowaza_update.html` is the small
  version of the same thing.
- **`{% load icons %}{% icon 'check' %}`** renders a Bulma `.icon` span around an MDI glyph.

### Template gotchas that have bitten more than once

- **`{# ... #}` is single-line only.** Django matches the comment token without `DOTALL`, so
  a `{#` whose `#}` is on a later line is not a comment: every line renders as page text.
  Silent — the page still loads. Use `{% comment %}`. `kukan/tests_templates.py` fails the
  build on it, after three separate occurrences.
- **`{{ value|default:True }}` substitutes on any falsy value**, including an explicit
  `False`, so it cannot express a boolean default. Default in Python at the call site.
- **Explanatory comments about the old stack belong in `{% comment %}`, not `//`.** A JS
  comment ships, and `test_no_vue_or_buefy_remains` checks rendered bytes.
- **Model methods that emit HTML return `SafeString`** (`format_html`, or `join_html` in
  `kukan/models.py` for joining already-safe fragments). `'、'.join()` over SafeStrings
  returns a plain `str`, which the template then escapes — the anchors render as visible
  tags.

## Things that will bite you
- **`add_temp_point` is a hardware contract.** The sensor firmware is not in this repo and has no
  retry buffer. Never change its URL, method, the `API_KEY` body key, the `{'result':'OK'}`
  response, `@csrf_exempt`, or the fact that it *always* returns 200 — even on error.
- **Single-reading play sessions are noise**, from the console powering the sensor for a few
  seconds as it shuts down. The sessions list hides them, and `PlaySession.add_point` deletes
  those over a day old when a new session starts (`PlaySessionQuerySet.blips`).
- **`PlaySession.data_points` is a pickled dict in a `BinaryField`.** Do not "clean it up".
- **Model methods that emit HTML must keep using `format_html`.** `Kanji.basic_info2`,
  `Reading.get_list_ex2`, `Example.dictionary_link` and friends build anchors that
  `kanji_detail.html` and `AnkiReadTable.html` render. They used string concatenation and
  returned plain `str`, which was invisible while Vue's `v-html` was the only consumer.
- **`kukan/fixtures/`** holds a 26 MB and a 12 MB JSON fixture. Do not regenerate them — several
  tests assert against their exact contents.

## Tests

Plain `django.test.TestCase` with fixtures, `override_settings` and `Client`. No pytest.
`tempmon.tests.TestPsn` is a live contract test against the PlayStation Network and is skipped
unless the `psn_token` environment variable is set.

Each app's original tests live in `tests.py`; the characterisation tests added before the
dependency upgrades are in `tests_<topic>.py` alongside them (Django's default `test*.py`
discovery picks both up). Coverage is 91%; measure it with:

```bash
uv run coverage run manage.py test && uv run coverage report
```

Two conventions worth keeping:

- **Known-defect tests** assert the buggy behaviour and say so in the docstring, so the suite
  stays green while the defect stays visible. Fixing the defect is meant to turn them red.
  Currently: the tempmon duration filter (`tempmon/tests_views.py`). The empty-filter-value
  one is gone — `FFilter.filter` now guards on falsiness, because the htmx bar submits every
  chip that is up whether or not it holds a value, which turned that latent defect into an
  empty list any time a filter was added and left blank.
- **Recorded web pages** for the scrapers go under `fixtures/Web/` as raw HTML. The older
  `FixWebKukan` helper pickles a `requests.Response`, which stops loading when `requests` is
  upgraded — don't add new fixtures in that format.

## Conventions

Follow what is already in the file you are editing. Broadly: 4-space indent, single quotes,
~100 column lines, `logging.getLogger(__name__)` per module, class-based views.
