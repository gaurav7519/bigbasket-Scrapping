import asyncio
import re
import sys
import json
import time
import os
from datetime import datetime
from urllib.parse import urlparse, urlencode, urljoin
import pandas as pd
from playwright.async_api import async_playwright, Page, Request


# ── helpers ──────────────────────────────────────────────────────────────────

def extract_product_info(product_url: str) -> tuple[str, str]:
    """Return (product_id, slug) from a BigBasket product or review URL."""
    # review URL:  /product-reviews/{id}/{slug}/
    # product URL: /pd/{id}/{slug}/
    m = re.search(r"/(?:pd|product-reviews)/(\d+)/([^/?#]+)", product_url)
    if not m:
        print("[ERROR] Could not parse product ID and slug from URL.")
        sys.exit(1)
    return m.group(1), m.group(2)


def build_review_url(product_id: str, slug: str, page: int = 1) -> str:
    return f"https://www.bigbasket.com/product-reviews/{product_id}/{slug}/?page={page}"


def parse_reviews_from_state(state_json: str) -> list[dict]:
    """Parse reviews embedded in window.__PRELOADED_STATE__ JSON string."""
    reviews = []
    try:
        # The value is a JSON-encoded string (double-escaped)
        data = json.loads(state_json)
        rnr = data.get("rnr", {})
        for section in ("top_reviews", "reviews"):
            for r in rnr.get(section, []):
                reviews.append(r)
    except Exception:
        pass
    return reviews


def normalise_review(r: dict) -> dict:
    return {
        "Review ID":      r.get("review_id", ""),
        "Rating":         r.get("rating", ""),
        "Title":          r.get("review_title", "").strip(),
        "Review":         r.get("review_description", "").strip(),
        "Reviewer":       r.get("reviewer_name", "").strip(),
        "City":           r.get("city_name") or "",
        "Submitted On":   r.get("submitted_on", ""),
        "Published On":   r.get("published_on", ""),
        "Likes":          r.get("likes_count", 0),
        "Source":         r.get("source", ""),
    }


# ── interceptor to catch the reviews API call ─────────────────────────────────

class ReviewAPICapture:
    """Listens to network requests on the review page and captures review JSON."""

    def __init__(self):
        self.api_calls: list[dict] = []          # raw JSON bodies captured
        self.api_url_pattern: str | None = None  # the API endpoint template

    def on_request(self, request: Request):
        url = request.url
        # BigBasket fetches reviews from endpoints containing these keywords
        if re.search(r"(review|rnr)", url, re.IGNORECASE) and "bigbasket.com" in url:
            if url not in [c.get("url") for c in self.api_calls]:
                self.api_calls.append({"url": url, "headers": dict(request.headers)})

    async def on_response(self, response):
        url = response.url
        if re.search(r"(review|rnr)", url, re.IGNORECASE) and "bigbasket.com" in url:
            try:
                body = await response.json()
                self.api_calls_with_body = getattr(self, "api_calls_with_body", [])
                self.api_calls_with_body.append({"url": url, "body": body})
                print(f"  [API] Captured: {url[:100]}")
            except Exception:
                pass


# ── main scraper ──────────────────────────────────────────────────────────────

async def scrape_all_reviews(product_url: str) -> list[dict]:
    product_id, slug = extract_product_info(product_url)
    start_url = build_review_url(product_id, slug, page=1)
    print(f"\n[INFO] Product ID : {product_id}")
    print(f"[INFO] Slug       : {slug}")
    print(f"[INFO] Review URL : {start_url}\n")

    capture = ReviewAPICapture()
    capture.api_calls_with_body = []

    all_reviews: dict[int, dict] = {}  # keyed by review_id to deduplicate

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)   # visible so BigBasket won't block
        ctx = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page: Page = await ctx.new_page()

        # Wire up network listeners BEFORE navigation
        page.on("request", capture.on_request)
        page.on("response", capture.on_response)

        # ── Step 1: load page 1 ───────────────────────────────────────────
        print("[STEP 1] Loading review page …")
        await page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(3000)

        # ── Step 2: extract initial reviews from __PRELOADED_STATE__ ──────
        state_str = await page.evaluate("""
            () => {
                try { return window.__PRELOADED_STATE__ || '{}'; }
                catch(e) { return '{}'; }
            }
        """)
        try:
            initial_data = json.loads(state_str)
            rnr = initial_data.get("rnr", {})
            total_count = rnr.get("reviewsTopTotalCount", 0)
            print(f"[INFO] Total reviews reported: {total_count}")
            for r in rnr.get("top_reviews", []):
                all_reviews[r["review_id"]] = normalise_review(r)
            print(f"[INFO] Pre-loaded reviews: {len(all_reviews)}")
        except Exception as e:
            print(f"[WARN] Could not parse __PRELOADED_STATE__: {e}")
            total_count = 0

        # ── Step 3: scroll loop – keep scrolling until no new reviews ────
        print("[STEP 3] Scrolling to load all reviews …")
        stale_rounds = 0
        max_stale   = 5   # stop after 5 rounds with no new reviews

        while stale_rounds < max_stale:
            prev_count = len(all_reviews)

            # Scroll to bottom
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            # Wait for loading spinner to appear and then disappear
            try:
                # wait for a loader to appear (short timeout – it might not appear)
                await page.wait_for_selector(
                    "[class*='loader'], [class*='Loader'], [class*='loading'], [class*='spinner']",
                    state="visible", timeout=4000
                )
                # then wait for it to vanish
                await page.wait_for_selector(
                    "[class*='loader'], [class*='Loader'], [class*='loading'], [class*='spinner']",
                    state="hidden", timeout=20_000
                )
            except Exception:
                # loader not found – just wait a bit
                await page.wait_for_timeout(2000)

            # Wait a little longer for DOM to update
            await page.wait_for_timeout(1500)

            # ── collect whatever API responses were captured ───────────────
            for entry in capture.api_calls_with_body:
                body = entry["body"]
                # BigBasket may return reviews under different keys
                candidate_lists = []
                if isinstance(body, dict):
                    for key in ("reviews", "top_reviews", "review_list", "data"):
                        val = body.get(key)
                        if isinstance(val, list):
                            candidate_lists.extend(val)
                    # nested: body["rnr"]["reviews"]
                    rnr_block = body.get("rnr", {})
                    if isinstance(rnr_block, dict):
                        for key in ("reviews", "top_reviews"):
                            candidate_lists.extend(rnr_block.get(key, []))
                elif isinstance(body, list):
                    candidate_lists = body

                for r in candidate_lists:
                    if isinstance(r, dict) and "review_id" in r:
                        all_reviews[r["review_id"]] = normalise_review(r)

            # ── also try extracting from page DOM directly ─────────────────
            dom_reviews = await page.evaluate("""
                () => {
                    try {
                        const state = JSON.parse(window.__PRELOADED_STATE__ || '{}');
                        const rnr = state.rnr || {};
                        return (rnr.reviews || []).concat(rnr.top_reviews || []);
                    } catch(e) { return []; }
                }
            """)
            for r in (dom_reviews or []):
                if isinstance(r, dict) and "review_id" in r:
                    all_reviews[r["review_id"]] = normalise_review(r)

            new_count = len(all_reviews)
            added = new_count - prev_count
            print(f"  Scroll round: {new_count} reviews collected (+{added})")

            if added == 0:
                stale_rounds += 1
            else:
                stale_rounds = 0  # reset on progress

            # Safety: if we already have all reviews, stop early
            if total_count and new_count >= total_count:
                print("[INFO] Collected all reported reviews.")
                break

        # ── Step 4: try the captured API URL directly for remaining pages ──
        # If we captured an API endpoint, use requests to fetch remaining pages
        if capture.api_calls_with_body:
            print("\n[STEP 4] Detected review API – fetching remaining pages via HTTP …")
            import requests as req_lib

            # Grab cookies from browser for authenticated requests
            cookies = await ctx.cookies()
            cookie_dict = {c["name"]: c["value"] for c in cookies}

            sample_entry = capture.api_calls_with_body[0]
            sample_url   = sample_entry["url"]
            sample_hdrs  = next(
                (e["headers"] for e in capture.api_calls if e["url"] == sample_url),
                {}
            )
            # Determine base API URL and page parameter
            # Try to find the page param and iterate
            page_param_match = re.search(r"[?&](pg|page|p)=(\d+)", sample_url)
            if page_param_match:
                param_name = page_param_match.group(1)
                current_api_page = int(page_param_match.group(2))
                base_api = re.sub(r"([?&])" + param_name + r"=\d+", "", sample_url)
                sep = "&" if "?" in base_api else "?"

                api_page = current_api_page + 1
                consecutive_empty = 0
                while consecutive_empty < 3:
                    url_to_fetch = f"{base_api}{sep}{param_name}={api_page}"
                    try:
                        resp = req_lib.get(
                            url_to_fetch,
                            headers={
                                "User-Agent": (
                                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/124.0.0.0 Safari/537.36"
                                ),
                                "Referer": start_url,
                                "X-Requested-With": "XMLHttpRequest",
                                **{k: v for k, v in sample_hdrs.items()
                                   if k.lower() in ("accept", "accept-language", "x-channel")},
                            },
                            cookies=cookie_dict,
                            timeout=30,
                        )
                        if resp.status_code != 200:
                            print(f"  Page {api_page}: HTTP {resp.status_code} – stopping.")
                            break
                        body = resp.json()
                        page_reviews = []
                        if isinstance(body, dict):
                            for key in ("reviews", "top_reviews", "review_list", "data"):
                                val = body.get(key)
                                if isinstance(val, list):
                                    page_reviews.extend(val)
                            rnr_block = body.get("rnr", {})
                            if isinstance(rnr_block, dict):
                                for key in ("reviews", "top_reviews"):
                                    page_reviews.extend(rnr_block.get(key, []))
                        elif isinstance(body, list):
                            page_reviews = body

                        added = 0
                        for r in page_reviews:
                            if isinstance(r, dict) and "review_id" in r:
                                rid = r["review_id"]
                                if rid not in all_reviews:
                                    all_reviews[rid] = normalise_review(r)
                                    added += 1

                        print(f"  API page {api_page}: {added} new reviews (total {len(all_reviews)})")
                        consecutive_empty = 0 if added else consecutive_empty + 1
                        api_page += 1
                        time.sleep(0.5)

                        if total_count and len(all_reviews) >= total_count:
                            break
                    except Exception as e:
                        print(f"  API page {api_page} error: {e}")
                        break

        await browser.close()

    return list(all_reviews.values())


# ── entry point ───────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) > 1:
        product_url = sys.argv[1].strip()
    else:
        product_url = input("Enter BigBasket product URL: ").strip()

    if not product_url:
        print("No URL provided.")
        sys.exit(1)

    reviews = asyncio.run(scrape_all_reviews(product_url))

    if not reviews:
        print("\n[WARN] No reviews were collected.")
        sys.exit(0)

    print(f"\n[DONE] Total reviews collected: {len(reviews)}")

    # ── save to Excel ──────────────────────────────────────────────────────
    product_id, slug = extract_product_info(product_url)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = f"reviews_{product_id}_{slug[:30]}_{timestamp}.xlsx"
    reviews_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reviews")
    os.makedirs(reviews_dir, exist_ok=True)
    output_path = os.path.join(reviews_dir, output_file)

    df = pd.DataFrame(reviews)
    # Sort by published date descending
    if "Published On" in df.columns:
        df["Published On"] = pd.to_datetime(df["Published On"], errors="coerce", utc=True)
        df = df.sort_values("Published On", ascending=False)
        df["Published On"] = df["Published On"].dt.strftime("%Y-%m-%d %H:%M")

    df.to_excel(output_path, index=False, engine="openpyxl")
    print(f"[SAVED] {output_path}")


if __name__ == "__main__":
    main()
