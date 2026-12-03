# Contributing

Bug reports, site-change reports and pull requests are all welcome. This file
covers the few things specific to a scraper, which are not the usual ones.

## Before you open anything

Run the offline suite. It needs no network, no browser and no API key, and takes
about a second:

```bash
pip install -r requirements.txt
python3 smoke_test.py
```

It prints its own check count, and lists any group it had to skip because an
engine library is absent.

**The suite must pass with no engine installed at all.** CI installs only
`requests` (this repo needs no HTML parser — see requirements.txt for the
measurement), so any import of `playwright_scraper`,
`puppeteer_scraper` or `selenium_scraper` in a test has to sit inside
`try/except ImportError` with the skip recorded. This is easy to get wrong
locally, where you almost certainly have an engine installed and an unguarded
import passes.

If the suite fails on a clean clone, that is itself the bug — say so.

## Never commit a credential

`.env` is in `.gitignore`. Keep it there.

The scrapers mask `user:pass@` in their own log lines, but three things are **not**
masked: raw HTML dumps, the Scraper API's `x-debug` response header, and your
shell history. Before pasting any output into an issue or a PR, replace keys,
proxy passwords and full `ws://user:pass@host:9222` endpoints with `***`.

CI fails the build if something that looks like a credential is committed. That
check is a backstop, not a review — a leaked key has to be rotated whether or
not the check caught it.

## Reporting a site change

This is the most useful issue you can open, and the template
(`site_changed.yml`) asks for the two things that make it actionable: the URL
and what the run printed.

**Include the exit code**, because it says which layer moved:

| Exit | What it means here |
|---|---|
| 3 | blocked: the store (or the edge in front of it) refused; see below |
| 4 | zero products: a genuinely empty result under the run's documented contract |
| 5 | nothing gathered and the content was never obtained: a dead proxy, a timeout, a throttle that never cleared, or a collection/product the store does not publish (`unknown_collection` / `unknown_product`) |
| 6 | partial: some pages came back and some did not, or the market's currency was never read (`currency_unresolved`) |

**Exit 3 is the one worth reporting loudest.** Measured 2026-09-18, this
store served an ordinary datacenter address on every route with no key, no
proxy and no User-Agent header at all. Since 2026-11-26, from some addresses,
Shopify's edge has intermittently answered with a "Verify your browser" page
instead of the data; that is exit 3 after retries and worth a report with the
address class you ran from. If a plain run starts coming back blocked every
time, the site has started gating its catalogue and the README's central claim
needs re-measuring the same day.

Four things are most likely to break the parser, in the order they would
actually bite:

1. **The shape of the store's JSON documents.** A listing is
   `{"products": [...]}`, `/products/{h}.json` is `{"product": {...}}`, and
   `/products/{h}.js` is a third shape priced in cents. If a key is renamed
   the run ends with `stop_reason: parser_found_nothing`, never `complete`:
   the store served products and we turned them into nothing.
2. **`variants[].available`.** It is the only honest source of `in_stock`,
   `variants_available` and `variants_total`. `/products/{h}.json` omits it,
   and then `in_stock` is `null`, not `false`. A rename here is the QUIET
   break: rows still write, with the stock columns empty or constant.
3. **`variants[].price_currency` on `/products/{h}.json`.** It is the only
   place the market's currency is stated (the listing publishes none). If it
   goes, every priced row has `currency: null` and the run ends `partial`
   with `stop_reason: currency_unresolved` rather than `complete`.
4. **`?limit=250&page=N` and the end of a listing.** A page past the end is
   HTTP 200 with `{"products": []}`, and the run ends on `no_new_products`.
   If the store starts repeating a page instead of emptying, the dedupe drop
   count goes up sharply; if `/collections/{handle}.json` stops answering 404
   for a missing handle, `unknown_collection` can no longer be told from an
   empty one.

## Before this repository goes public

Read what the HISTORY exposes, not just the working tree — scan every blob
that ever existed (`git rev-list --objects --all`) for credentials, and
remember that a commit on top cannot reach what a published tag or a merged
PR's refs already hold. Decide before publishing; afterwards only a fresh
repository removes it.

Then the rest of the presentation, in the order that matters:

1. `python3 smoke_test.py` green, and the canary dispatched at least once.
   **Both jobs of `canary.yml` run with NO secrets** and are expected to be
   green: that is not a convenience, it is what keeps the README's central
   claim honest. The Scraping Browser job lives apart, in `canary-cdp.yml`,
   so its deliberate failure without a secret cannot colour the free badge;
   dispatch it by hand once with and without the secret.
   Note `workflow_dispatch` requires the workflow to exist on the DEFAULT
   branch: from a feature branch `gh workflow run` answers
   `HTTP 404: workflow canary.yml not found on the default branch`, which
   reads like a typo in the filename. Merge first, dispatch second.
2. The repo description, homepage and topics set. A banned-wording check
   covers the FILES in this repo; a GitHub description is not a file, and a
   phrase that check forbids has reached public repo descriptions in this
   family that way. Check the description, the topics and the release notes
   by hand.

   Note this bullet does not QUOTE the phrase, and the omission is
   deliberate: this file is scanned, so a note explaining the ban would
   itself fail the check. It has happened — a release note quoting the
   offending text failed the check the release was adding. Describe, do not
   quote. The check's own source is where the list lives.
3. Only then the row in the org profile README — and check every row on that
   page with an ANONYMOUS request rather than your own logged-in browser. You
   are a member of the org, so a logged-in view shows you the private repos
   too and the page looks whole to the one person who cannot see the problem.


## Pull requests

**Add a test for the behaviour you are changing.** `smoke_test.py` is a single
file of plain functions with inline HTML/JSON fixtures — no pytest, no
conftest, no fixtures directory. Copy the nearest existing check and edit it.

Properties in this repo exist because they were once absent or were
measured against expectation, and cost real time. Tests pin them, so a PR
that breaks one will fail rather than silently regress:

- **A product document is not a small listing, and each parser must REFUSE
  the other's payload.** They are different documents: `{"products": [...]}`
  against `{"product": {...}}`. A listing parser handed a product would
  otherwise emit one row whose `position` is 1 and whose page arithmetic was
  invented, so the run would look complete. Both directions raise, on the
  document's own evidence, and `smoke_test.py` pins both.

- **`/products/{h}.js` prices in INTEGER CENTS** and every other route in a
  decimal string. Which one a payload is is detected from the payload rather
  than from the URL, because a `--dump-html` replay arrives without one, and
  reading either as the other is a factor of 100 in every price.

- **Options are not positional.** `option1`/`option2` are Color and Size on
  most products (622 of 665 on 2026-09-18), and the store also ships `Rate`, `Length`,
  `Quantity`, `SPF`, `Pack Size`, `Strength` and `Product Size`. Read them by
  the product's own option NAME, or a rate band lands in the size column.

- **`in_stock` means "any size can be bought", and `null` is not `false`.**
  On `one-pieces` the column is genuinely mixed: every size available on 74
  products, some on 129, none on 10 (2026-12-03), so a bare `in_stock: true`
  hides a product down to its last size; `variants_available` against
  `variants_total` is the honest pair. `/products/{h}.json` states no
  availability at all, and a product read from it must not claim to be out of
  stock. The canary asserts `in_stock` is not a constant, because a broken
  availability read would otherwise look like good news.

- **Currency is stated by the store, never inferred.** It is read from
  `price_currency` on a product document and from nothing else; a table
  mapping `en-gb` to GBP would be a fact this repo invented. When the read
  fails the rows keep `currency: null` and the run is `partial`
  (`currency_unresolved`), not `complete`. A client-side geolocation script
  moves a real browser to another market after load, which is why the read
  goes through a JSON endpoint that runs no JavaScript.

- **`price` is the MINIMUM across a product's variants.** `price_max` and
  `price_varies` say when the variants disagree, so a consumer can tell a
  product with one price from one whose cheapest size is quoted.

- **There is no `--sort`, and `sort` records the store's own order.** The JSON
  endpoint ignores `sort_by`, so every row carries `collection-default`.
  `smoke_test.py` asserts the flag stays absent: an editor re-adding it would
  report a sort that was never applied.

- **`hcaptcha` is not a block marker.** This store ships Shopify's
  storefront-forms hCaptcha bundle on **every page it serves**, bound to form
  submits, so a bare `hcaptcha` marker would report every successful run as a
  block — the exact mistake a sibling repo shipped with `akamai`. Neither is
  **`cf-turnstile`**, which is the
  obvious marker for a Turnstile and is measured useless across this family:
  2Captcha's own Scraping Browser auto-solve extension injects its hunters
  into every page it loads. `challenges.cloudflare.com` is kept instead, at 0
  on every served page here.

  `smoke_test.py` pins it in both directions: no marker may fire on any of
  the four known-good fixtures, and the excluded strings must really be
  excluded. **Before adding any marker, count it on a page you know is
  good.**


### If your change needs a live run

Most do not — the suite covers the parser, the writers, the captcha classifier
and the CLI contract against inline fixtures. If yours genuinely needs
andieswim.com, say in the PR what you ran, which mode and URL, from which
exit, and what you got — including the sidecar's `status`, `stop_reason`,
`locale`, `currency`, `currency_source` and `catalog_count`, and the coverage
lines the run prints.

Three things about running this live that are specific to this store:

* **No mode needs a special exit.** All of them answered a plain datacenter
  address on 2026-09-18, so "it worked from my laptop" is reproducible here
  in a way it is not on some sibling repos. Since 2026-11-26 some addresses
  intermittently get Shopify's "Verify your browser" page, so say which exit
  and address class you used, and whether a retry cleared it: that is a
  finding.
* **Say which MARKET you ran.** Prices are set per market, not converted, so
  a number without its locale cannot be checked against anything. One
  variant: 112.00 USD, 195.00 CAD, 110.00 GBP, 175.00 AUD, 130.00 EUR,
  21600 JPY.
* **If you compare against a page you opened in a browser, expect the market
  to differ.** There is no HTTP redirect on this store, but the theme's
  client-side geolocation app moves a real browser to your own market after
  load. The JSON endpoints this repo reads do not run JavaScript and do not
  move, which is why they are what it reads.

**Run more than the primary engine.** "Mirror them exactly" is a design rule,
not a verification: the first live run of the pyppeteer engine crashed on its
FIRST fetch on a signature mismatch that four separate offline checks and 400
green assertions had not caught.

Do not add anything that submits a form or puts anything in a cart. This
store's pages carry an add-to-cart flow, an account area and a returns portal;
this project reads the catalogue and must never touch any of them. The site's
own `robots.txt` asks agents not to complete a checkout automatically, and
this tool does not.

Note that a form submit is also the ONLY place the store's captcha lives (see
the README), so "do not submit forms" and "never meets a captcha" are the
same rule stated twice.

## Scope

This repo scrapes **public catalogue data** on andieswim.com: collection
listings, search results and product documents, exactly as an anonymous
visitor is served them, and via the store's own public JSON endpoints.

Out of scope: anything behind a login, anything that submits a form
(including the cart, the account area and the newsletter), anything that
completes or approaches a checkout, and anything that defeats a protection
rather than passing it the way an ordinary browser does.

Also deliberately out of scope: **customer reviews**. The store carries them
through a third party, and republishing a named person's words is a separate
act from the store showing them on its own page. There is no column for
them and adding one is a product decision rather than a bug fix.

## Licence

MIT. By opening a pull request you agree your contribution ships under it.
