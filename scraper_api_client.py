#!/usr/bin/env python3
"""
andieswim-scraper — 2captcha Scraper API edition (fourth engine)
================================================================

Fetches an andieswim.com address through 2captcha's Scraper API — a hosted
browser that returns rendered content over plain HTTPS — and parses it with
the same `product_parser` the three local engines use. No browser to
install, no driver, no Chromium download.

When this path is the right one, and when it is not
----------------------------------------------------
Say it plainly rather than selling it. **Nothing on this
store is gated.** Measured 2026-09-18 from a datacenter address: every route
answered HTTP 200 with a browser User-Agent, with `curl`, with
`python-urllib`, with a crawler UA and with no User-Agent header at all, and
twenty rapid requests all returned 200. So this client is not a way IN —
nothing is keeping you out.

What it is genuinely good for:

  * **No local browser.** A CI runner, a lambda, a container that cannot
    install Chromium.
  * **Rendering without driving.** One HTTPS call instead of a browser
    lifecycle.

What it cannot do, and this one matters on this site:

  * **It cannot choose a MARKET by exit.** This store sets prices per market
    and the market is a PATH PREFIX, so ask for the one you want directly —
    `/en-gb/…` rather than a British exit. That works from any address,
    which is the useful half of this site being ungated. (A browser on an
    HTML page IS geo-moved by the theme's client-side app after load, which
    is exactly why this repo reads JSON endpoints instead; see
    product_parser's note on currency.)

Usage
-----
    python3 scraper_api_client.py \
        --url "https://andieswim.com/collections/one-pieces" \
        --pages 1

    # The key is read from $TWOCAPTCHA_KEY and the CDP endpoint from
    # $ANDIESWIM_CDP_ENDPOINT, so neither needs to be typed — a secret in
    # argv is readable by anything that can run `ps`.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from typing import Optional

import requests

import product_parser
from product_parser import (BOT_CHALLENGE_MARKERS, PAGE_SIZE,
                            collection_from_url, detect_bot_challenge,
                            endpoint_for, is_product_url, is_supported_url,
                            load_payload, locale_from_url,
                            parse_product_detail, parse_products,
                            payload_currency)
from output_writer import finish_run, EXIT_BLOCKED
import env_config
import page_flow

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("scraper_api_client")

API_BASE = "https://scraper.2captcha.com"
SYNC_ENDPOINT = f"{API_BASE}/tasks/sync"

# The API caps `timeout` at 120s and rejects bodies over 10,000 bytes.
MAX_API_TIMEOUT = 120

# Exit codes. Kept distinct from 2 (bad usage) on purpose: a remote API
# failing is not the operator passing wrong arguments, and a harness that
# lumps them together sends you looking in the wrong place. An early run
# reported `exit=2` for an HTTP 422 from the API — which reads as "you called
# it wrong".
#
# Imported rather than redefined: the browser engines return the same code for
# a Scraping Browser that will not accept a connection, and two definitions
# of one exit code is how a family's contract drifts.
from output_writer import EXIT_API_ERROR  # noqa: E402

def _mask_credentials(url: str) -> str:
    """Never print a username:password embedded in a ws://... or http://... URL."""
    if "@" not in url:
        return url
    scheme_sep = url.find("://")
    if scheme_sep == -1:
        return url
    scheme, rest = url[:scheme_sep + 3], url[scheme_sep + 3:]
    _, _, host_part = rest.partition("@")
    return f"{scheme}***:***@{host_part}"


# Credentials embedded ANYWHERE in a blob of text, not just in a string that
# is entirely a URL — and every occurrence, not the first. A masker that
# handles one occurrence prints the password the other four times and looks
# like it is working.
_CREDS_IN_TEXT_RE = re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s'\"@]+@", re.IGNORECASE)
# Same shape as captcha_solver's and fingerprint_client's. A third copy is
# one too many and they should be unified in a family pass; reaching into
# another module's private name to avoid it would be worse.
_KEY_IN_TEXT_RE = re.compile(
    r"((?:client)?key|token|api[_-]?key)=([^&\s'\"]{6,})", re.IGNORECASE)


def _redact_debug_header(value: str) -> str:
    """The x-debug header, safe to log.

    SECURITY.md names this header as one of three places credentials reach a
    log unmasked, and it was logged verbatim: the API echoes back the task it
    ran, so a run driven through a credentialed CDP endpoint put that
    endpoint's username and password into the log, and a key passed as a
    query parameter would go the same way.

    Redaction rather than an allowlist of fields, deliberately: the header is
    the API's own metadata and its shape is not ours to pin, so an allowlist
    would silently drop the cost and timing figures this is logged FOR the
    first time the API adds a field.
    """
    return _KEY_IN_TEXT_RE.sub(r"\1=***",
                               _CREDS_IN_TEXT_RE.sub(r"\1***:***@", value))


def _build_wait_for(args) -> Optional[dict]:
    """`waitFor` is an OBJECT. Measured 2026-09-23 against the live
    /tasks/sync endpoint: the JSON-encoded string form this client used to
    send was answered with HTTP 422 ("params.waitFor must be an object")
    and was still billed ($0.0005); the same request with an object
    answered HTTP 200. The earlier note here, that the API wanted a
    double-encoded string, no longer describes the API.

    Default (no flag): wait for the DOM. On a challenge-protected page
    that resolves instantly against the challenge page itself — which is
    exactly the trap documented in this module's docstring, so
    --wait-text/--wait-element exist to wait on something only the real
    page can contain."""
    if args.wait_text:
        return {"text": args.wait_text}
    if args.wait_element:
        return {"element": args.wait_element, "checkVisible": True}
    if args.wait_state:
        return {"state": args.wait_state}
    return None


# The API's own "try again" answers. 503 {"error":"Service overloaded"} was
# measured 2026-11-29 answering in 0.1-0.2 s with `price: 0` while the very
# next request passed, so a retry is free and is worth a few seconds. 422
# (a bad cdpurl) and 402 (no balance) are NOT here: they would fail again.
API_RETRY_STATUSES = (429, 502, 503, 504)
API_BUSY_RETRIES = 3
API_BUSY_PAUSE_CAP_S = 30.0


def _busy_pause(resp, args, attempt: int) -> float:
    """Seconds before re-asking an overloaded API: Retry-After if it sent
    one, else --retry-delay stepped by attempt; always capped."""
    try:
        stated = float(resp.headers.get("retry-after"))
        if stated >= 0:
            return min(stated, API_BUSY_PAUSE_CAP_S)
    except (TypeError, ValueError, AttributeError):
        pass
    return min(max(0.0, float(args.retry_delay)) * attempt,
               API_BUSY_PAUSE_CAP_S)


def fetch_html(args, target: Optional[str] = None) -> str:
    # The ENDPOINT, not the page the user typed. Everything this repo reads
    # is published as JSON beside the human URL, and the human URL publishes
    # none of it: a collection page's markup holds no product grid and a
    # product page no Product JSON-LD (see product_parser). Fetching the page
    # here would spend a paid request to get five recommendation-widget links.
    if target is None:
        target = endpoint_for(args.url)
    if target != args.url:
        logger.info("Fetching the store's own endpoint rather than the page: "
                    "%s", target)
    payload = {
        "task_type": "scrape",
        "url": target,
        "data_format": "raw",   # the body verbatim; product_parser does the rest
        "format": "json",       # {"status": verdict, "http_code": target status, "headers", "body"}
        "timeout": min(args.timeout, MAX_API_TIMEOUT),
    }

    wait_for = _build_wait_for(args)
    if wait_for:
        payload["waitFor"] = wait_for
        logger.info("waitFor: %s", json.dumps(wait_for))

    if args.cdp_url:
        payload["cdpurl"] = args.cdp_url
        logger.info("Routing through an existing browser session: %s",
                    _mask_credentials(args.cdp_url))

    for busy_attempt in range(API_BUSY_RETRIES + 1):
        logger.info("POST %s (url=%s)", SYNC_ENDPOINT, target)
        resp = requests.post(
            SYNC_ENDPOINT,
            headers={"Authorization": f"Bearer {args.key}", "Content-Type": "application/json"},
            json=payload,
            # Give the HTTP call more headroom than the API-side task timeout,
            # otherwise a task that legitimately runs the full 120s looks like
            # a client-side network failure.
            timeout=min(args.timeout, MAX_API_TIMEOUT) + 30,
        )
        if (resp.status_code in API_RETRY_STATUSES
                and busy_attempt < API_BUSY_RETRIES):
            pause = _busy_pause(resp, args, busy_attempt + 1)
            logger.warning("The Scraper API answered HTTP %d (%s) — it is "
                           "busy, not refusing. Asking again in %.0fs "
                           "(%d/%d); such an answer is not billed.",
                           resp.status_code, resp.text[:80].strip(), pause,
                           busy_attempt + 1, API_BUSY_RETRIES)
            time.sleep(pause)
            continue
        break

    # The API returns its own per-task metadata (price, timings, status)
    # in an x-debug header — worth logging, it's the only place the real
    # cost of the call shows up.
    debug = resp.headers.get("x-debug")
    if debug:
        logger.info("x-debug: %s", _redact_debug_header(debug))

    if resp.status_code != 200:
        # 422 = task ran but errored (this is what a bad/unreachable
        # cdpurl produces: "CDP connect failed (user cdpurl) after N
        # attempts"); 402 = out of balance; 408 = sync wait exceeded.
        raise RuntimeError(
            f"Scraper API returned HTTP {resp.status_code}: {resp.text[:500]}"
        )

    body = resp.json()
    html = body.get("body") or ""
    # The TARGET's HTTP status is `http_code`. `status` is the API's own
    # verdict string ("success"), measured 2026-09-23 -- passing it on
    # handed the page classifier a string, so a target 403/503 was never
    # seen. Fall back to `status` only if it is itself an integer.
    upstream_status = body.get("http_code")
    if not isinstance(upstream_status, int):
        legacy = body.get("status")
        upstream_status = legacy if isinstance(legacy, int) and not isinstance(legacy, bool) else None
    logger.info("Upstream page HTTP status %s, %d bytes of HTML.", upstream_status, len(html))
    # The STATUS is returned alongside the HTML, not thrown away. It used to
    # be, and that cost this engine the family's central distinction. On this
    # site a refusal carries no markup at all — nothing a challenge check
    # on it, so the challenge check below finds nothing and the run fell
    # through to "0 products" and exit 4. A pipeline branching on the exit
    # code then reads a block as an empty category. See detect_page_state,
    # which the three browser engines already reach through page_flow.
    return html, upstream_status


def main() -> int:
    args = parse_args()

    if not args.key:
        logger.error("No 2captcha API key. Pass --key, or better, export TWOCAPTCHA_KEY.")
        return 2

    # A challenge page is not necessarily final (see _run_once), so a
    # single attempt is not evidence. Each retry is a fresh billable task —
    # $0.0005 at the observed rate — so the default is deliberately low.
    attempts = max(1, args.retries + 1)
    for attempt in range(1, attempts + 1):
        rc = _run_once(args, attempt, attempts)
        if rc != 3 or attempt == attempts:
            return rc
        logger.info("Challenge page on attempt %d/%d — retrying in %gs.",
                    attempt, attempts, args.retry_delay)
        time.sleep(args.retry_delay)
    return rc


def _run_once(args, attempt: int = 1, attempts: int = 1) -> int:
    if attempts > 1:
        logger.info("Attempt %d/%d", attempt, attempts)

    try:
        html, upstream_status = fetch_html(args)
    except requests.RequestException as e:
        logger.error("Network error talking to the Scraper API: %s", e)
        return EXIT_API_ERROR
    except RuntimeError as e:
        # HTTP 4xx/5xx from the API, including the 422 that a busy or
        # unreachable cdpurl produces.
        logger.error("%s", e)
        return EXIT_API_ERROR

    if args.dump_html:
        with open(args.dump_html, "w", encoding="utf-8") as f:
            f.write(html)
        logger.info("Raw HTML written to %s", args.dump_html)

    # The SAME classifier the browser engines use, called the way they call
    # it: it returns (state, detail). This used to compare the whole tuple to
    # the string "blocked", which is never equal, so a 403 "Verify your
    # browser" page from Shopify fell through to the parser, parsed to zero
    # rows and ended as exit 4 — an empty catalogue — with no retry.
    state, detail = page_flow.classify_with_reason(
        html, upstream_status, args.url)
    if state in ("blocked", "captcha", "throttled"):
        dump = f"{args.out}_scraperapi_debug.html"
        with open(dump, "w", encoding="utf-8") as f:
            f.write(html)
        logger.error(
            "The store did not serve the Scraper API's request: %s (%s; "
            "upstream HTTP %s, %d bytes) — saved to %s. A refusal here is "
            "not final: retry (--retries), or route through a Scraping "
            "Browser session with --cdp-url. This is exit 3, distinct from "
            "an empty result (exit 4).",
            state, detail, upstream_status, len(html), dump)
        return EXIT_BLOCKED

    vendor = detect_bot_challenge(html)
    if vendor:
        logger.error(
            "The Scraper API returned a %s bot-challenge page (%d bytes), not real content.",
            vendor, len(html),
        )
        logger.error("A challenge page is not a final answer — retry before "
                     "concluding anything (--retries): pass --cdp-url to "
                     "route through a Scraping Browser session, or use "
                     "playwright_scraper.py / puppeteer_scraper.py directly.")
        return EXIT_BLOCKED

    market = product_parser.market_from_url(args.url)
    collection = collection_from_url(args.url)
    if args.mode == "product":
        # One row per VARIANT — the same shape the local engines produce, so
        # downstream code does not branch on which engine fetched. The
        # product document carries its own price_currency.
        products = parse_product_detail(html, args.url, mode=args.mode)
    else:
        products = parse_products(html, args.url, mode=args.mode,
                                  collection=collection)
    if args.category:
        for row in products:
            row.category = args.category
    logger.info("Parsed %d row(s).", len(products))

    if not products:
        dump = f"{args.out}_scraperapi_debug.html"
        with open(dump, "w", encoding="utf-8") as f:
            f.write(html)
        logger.warning("0 rows parsed — saved the raw response to %s so "
                       "you can see what actually came back.", dump)
        if not args.allow_empty:
            return 4

    currency, currency_source = None, None
    if products and args.mode != "product":
        currency = _resolve_currency(args, products[0].handle, market)
        if currency:
            currency_source = "price_currency"
            for row in products:
                if row.currency is None:
                    row.currency = currency

    if args.mode == "product":
        stop_reason = "single_page_mode"
    elif args.mode == "search":
        stop_reason = "page_cap_reached"      # one response, no page 2
    elif len(products) >= PAGE_SIZE:
        # This client fetches page 1 only. A full page may be followed by
        # more, so that is a partial run, not a complete one.
        stop_reason = "single_page_only"
        logger.warning("Page 1 came back full (%d rows) and this client "
                       "reads page 1 only; the listing may continue. Use a "
                       "browser engine with --pages for the rest.",
                       len(products))
    else:
        stop_reason = "completed"

    extra = None
    if args.mode != "product":
        extra = {"total_results": None, "pages_available": None,
                 "page_size": PAGE_SIZE,
                 "locale": locale_from_url(args.url),
                 "currency": currency, "currency_source": currency_source,
                 "collection": collection, "catalog_count": None,
                 "sort_applied": product_parser.SITE_DEFAULT_SORT,
                 "sort_is_configurable": False,
                 "capped_by_site": args.mode == "search"}
    return finish_run(products, args.out, args.format, args.allow_empty,
                      blocked=False, stop_reason=stop_reason,
                      pages_requested=1, pages_completed=1,
                      pages_failed=[], mode=args.mode,
                      start_url=args.url, final_url=args.url, extra=extra)


def _resolve_currency(args, handle: Optional[str], market) -> Optional[str]:
    """The market's currency, read from the store's own product document.

    One extra API task (the listing payload states no currency). A failure
    leaves it None and says so: rows carry null rather than a guessed code.
    """
    if not handle:
        return None
    doc = product_parser.product_json_endpoint(handle, market)
    try:
        text, _ = fetch_html(args, target=doc)
    except (requests.RequestException, RuntimeError) as e:
        logger.warning("Could not read the market's currency (%s). Rows "
                       "will carry currency: null.", _mask_credentials(str(e)))
        return None
    code = payload_currency(load_payload(text))
    if not code:
        logger.warning("The market's currency could not be read (the "
                       "product document carried no price_currency). Rows "
                       "will carry currency: null.")
    return code


def parse_args():
    p = argparse.ArgumentParser(
        description="Andie Swim scraper — 2captcha Scraper API edition (no "
                    "local browser). Useful when you cannot install "
                    "Chromium; not a way past anything, because this store "
                    "serves an ordinary datacenter address with no key and "
                    "no proxy. Pick the MARKET with the locale in the URL "
                    "rather than with an exit.")
    # NOT required: prefer the TWOCAPTCHA_KEY env var. A key passed on the
    # command line is visible to anyone who can run `ps`, and it lands in
    # shell history and in any log that echoes the command line.
    p.add_argument("--key", default=os.environ.get("TWOCAPTCHA_KEY"),
                   help="2captcha.com API key (sent as a Bearer token). "
                        "Defaults to $TWOCAPTCHA_KEY, which is the safer way to pass it.")
    p.add_argument("--url", default=None,
                   help="An andieswim.com URL — a collection listing, a search, "
                        "or one product page with --mode product. Required, "
                        "unless ANDIESWIM_URL is set in the environment or "
                        "in .env.")
    p.add_argument("--mode", choices=["listing", "search", "product"],
                   default="listing",
                   help="Same three modes as the browser engines, and the "
                        "same default. product emits one row per variant, "
                        "read from the store's /products/{handle}.json.")
    p.add_argument("--category", default=None, help="Label to tag output rows with. Defaults to the category segment of the URL, so the column is never empty just because the flag was omitted.")
    p.add_argument("--format", choices=["json", "csv", "both"], default="both")
    p.add_argument("--out", default="andieswim_products_scraperapi", help="Output file prefix")
    p.add_argument("--timeout", type=int, default=60,
                   help=f"API-side task timeout in seconds (1-{MAX_API_TIMEOUT}, default 60)")
    p.add_argument("--cdp-url", default=None,
                   help="Route the fetch through an existing browser session over CDP "
                        "(sent as the API's `cdpurl` param), e.g. ws://user:pass@host:port")
    wait = p.add_mutually_exclusive_group()
    wait.add_argument("--wait-text", default=None,
                      help="Wait until this string appears on the page, e.g. '$'. Use this "
                           "on protected sites — a DOM/load wait is satisfied instantly by "
                           "the challenge page itself.")
    wait.add_argument("--wait-element", default=None,
                      help="Wait until this CSS selector is visible, e.g. 'a[href*=\"-item-\"]'")
    wait.add_argument("--wait-state", choices=["load", "domcontentloaded"], default=None,
                      help="Wait for a page load state instead of specific content")
    p.add_argument("--allow-empty", action="store_true",
                   help="Write output files even when 0 products were parsed. Off by "
                        "default so a failed fetch can't overwrite a good result.")
    p.add_argument("--retries", type=page_flow.EXTRA_ATTEMPTS, default=1,
                   help="Extra attempts if a bot-challenge page comes back. One retry is "
                        "usually worth it. Each attempt is a separate billable task, so "
                        "this defaults to 1.")
    p.add_argument("--retry-delay", type=page_flow.SECONDS, default=10,
                   help="Seconds between retries (default 10)")
    p.add_argument("--dump-html", default=None,
                   help="Also write the raw returned HTML to this path (always, even on success)")
    args = p.parse_args()
    # An EXPLICIT empty --cdp-url means "no CDP, whatever .env says". The
    # flag's default is None, so "" can only have been typed; env_config
    # treats any falsy value as unset and would refill it from .env.
    cdp_cleared = args.cdp_url == ""
    # This client uses --key and --cdp-url rather than --twocaptcha-key and
    # --cdp-endpoint, so the env mapping is spelled out instead of defaulted.
    env_config.apply(args, keys={
        "TWOCAPTCHA_KEY": "key",
        "ANDIESWIM_CDP_ENDPOINT": "cdp_url",
        "ANDIESWIM_URL": "url",
    })
    if cdp_cleared:
        args.cdp_url = None
    if not args.url:
        p.error("no --url given, and ANDIESWIM_URL is not set in the environment "
                "or in .env.")
    # Refused BEFORE any paid call, exactly as the browser engines do. The
    # endpoint builder re-addresses whatever host it is given to this
    # store, so a typo'd host used to cost two billed requests and then
    # report an empty collection.
    supported, why = is_supported_url(args.url)
    if not supported:
        p.error(f"{args.url!r} {why}.")
    if args.mode == "product" and not is_product_url(args.url):
        p.error(f"--mode product expects a /products/{{handle}} URL; "
                f"{args.url!r} is not one.")
    if args.mode != "product" and is_product_url(args.url):
        p.error(f"{args.url!r} is a single product page. Use --mode product "
                f"for it, or pass a category or /search URL.")
    return args


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
