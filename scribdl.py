#!/usr/bin/env python3

from bs4 import BeautifulSoup
import img2pdf
import os
import requests
import sys
import argparse
import re

IMAGES = []
TOTAL_PAGES = None

IMAGES_DIR = "scribd/images"
PDF_DIR = "scribd"


def ensure_dirs():
    os.makedirs(IMAGES_DIR, exist_ok=True)
    os.makedirs(PDF_DIR, exist_ok=True)


def get_arguments():
    parser = argparse.ArgumentParser(
        description="Download documents or text from Scribd"
    )

    parser.add_argument(
        "url", metavar="URL", type=str, help="Scribd document URL to download"
    )
    parser.add_argument(
        "-i",
        "--images",
        help="Download document as images",
        action="store_true",
        default=False,
    )

    return parser.parse_args()


def fix_encoding(query):
    if sys.version_info > (3, 0):
        return query
    else:
        return query.encode("utf-8")


def get_total_pages(url):
    response = requests.get(url).text
    soup = BeautifulSoup(response, "html.parser")
    span = soup.find("span", {"data-e2e": "total-pages"})
    if span:
        total_pages = span.get_text().replace("/", "").strip()
        return int(total_pages)
    return None


def save_text(jsonp, filename):
    """Extract text from .jsonp and append to a text file."""
    response = requests.get(jsonp).text
    page_no = response[11:12]
    response_head = (
        response.replace(f'window.page{page_no}_callback(["', "")
        .replace("\\n", "")
        .replace("\\", "")
        .replace('"]);', "")
    )
    soup_content = BeautifulSoup(response_head, "html.parser")

    with open(filename, "a", encoding="utf-8") as feed:
        for x in soup_content.find_all("span", {"class": "a"}):
            feed.write(f"{fix_encoding(x.get_text())}\n")


def sanitize_title(title):
    forbidden_chars = r" *\"/\\<>:|(),"
    for ch in forbidden_chars:
        title = title.replace(ch, "_")
    return title


def convert_to_pdf(title):
    """Convert images in IMAGES_DIR to PDF in PDF_DIR."""
    ensure_dirs()
    if not IMAGES:
        return

    sorted_images = sorted(
        IMAGES, key=lambda x: int(os.path.splitext(os.path.basename(x))[0])
    )
    pdf_path = os.path.join(PDF_DIR, f"{title}.pdf")
    with open(pdf_path, "wb") as f:
        f.write(img2pdf.convert(sorted_images))


def get_scribd_images_playwright(url):
    """Use Playwright to screenshot each document page, capturing text overlays.

    Scribd virtualizes its page renderer: only pages near the viewport are
    visible in the DOM.  We therefore capture each page during a single
    top-to-bottom scroll pass rather than trying to revisit hidden elements.
    """
    from playwright.sync_api import sync_playwright

    global IMAGES, TOTAL_PAGES
    ensure_dirs()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # Use a tall viewport so full document pages (typically 1000-1600 px tall)
        # fit without being clipped when we take a screenshot clip.
        vp_w, vp_h = 1280, 4000
        context = browser.new_context(
            viewport={"width": vp_w, "height": vp_h},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        # Pre-set consent cookies so the GDPR dialog is suppressed on load
        context.add_cookies([
            {"name": "gdpr_consent", "value": "1", "domain": ".scribd.com", "path": "/"},
            {"name": "cookie_consent", "value": "1", "domain": ".scribd.com", "path": "/"},
        ])

        pw_page = context.new_page()

        # Block known consent-management-platform scripts so their overlays
        # (which also use the absimg class) never appear in the DOM.
        cmp_pattern = re.compile(
            r"(cookielaw\.org|onetrust\.com|cookiebot\.com|trustarc\.com|quantcast\.mgr)"
        )
        pw_page.route(cmp_pattern, lambda route: route.abort())

        pw_page.goto(url, wait_until="domcontentloaded", timeout=60000)

        try:
            pw_page.wait_for_selector("img.absimg", timeout=15000)
        except Exception:
            print("Warning: could not find page images, proceeding anyway")

        pw_page.wait_for_timeout(2000)

        # Also try clicking any lingering accept button
        for selector in [
            "button:has-text('Accept all')",
            "button:has-text('Accept')",
            "button:has-text('Agree')",
        ]:
            try:
                btn = pw_page.query_selector(selector)
                if btn and btn.is_visible():
                    btn.click()
                    pw_page.wait_for_timeout(1000)
                    break
            except Exception:
                pass

        pw_page.wait_for_timeout(1000)
        title = sanitize_title(pw_page.title())

        # Determine total page count from the page indicator if available
        total_el = pw_page.query_selector("span[data-e2e='total-pages']")
        if total_el:
            try:
                TOTAL_PAGES = int(total_el.inner_text().replace("/", "").strip())
            except ValueError:
                pass

        captured = {}  # Maps img index → saved image path
        pw_page.evaluate("window.scrollTo(0, 0)")
        pw_page.wait_for_timeout(1000)

        scroll_step = 3000  # px per step — large enough to reveal new pages
        max_steps = 300

        for _ in range(max_steps):
            imgs = pw_page.query_selector_all("img.absimg")
            # Filter to only Scribd CDN images and track them by a stable key
            # (their DOM order among Scribd-only imgs so page numbers stay sequential)
            scribd_imgs = []
            for img in imgs:
                src = img.get_attribute("src") or ""
                if not src or re.search(r"scribd(assets)?\.com", src):
                    scribd_imgs.append(img)

            if TOTAL_PAGES is None and scribd_imgs:
                TOTAL_PAGES = len(scribd_imgs)

            for j, img in enumerate(scribd_imgs):
                if j in captured:
                    continue

                # bounding_box() returns None when the element is invisible
                bbox = img.bounding_box()
                if not bbox or bbox["height"] == 0:
                    continue

                # Grab the parent container's rect (holds the text overlay too)
                parent_rect = pw_page.evaluate(
                    """el => {
                        const p = el.parentElement;
                        if (!p) return null;
                        const r = p.getBoundingClientRect();
                        return {x: r.x, y: r.y, width: r.width, height: r.height};
                    }""",
                    img,
                )

                if not parent_rect or parent_rect["width"] == 0:
                    parent_rect = bbox  # fall back to img bounds

                # Clamp clip to viewport so Playwright doesn't reject it
                cx = max(0.0, parent_rect["x"])
                cy = max(0.0, parent_rect["y"])
                cw = min(float(vp_w), parent_rect["x"] + parent_rect["width"]) - cx
                ch = min(float(vp_h), parent_rect["y"] + parent_rect["height"]) - cy

                if cw <= 0 or ch <= 0:
                    continue

                image_path = os.path.join(IMAGES_DIR, f"{j + 1}.jpg")
                pw_page.screenshot(
                    path=image_path,
                    type="jpeg",
                    quality=92,
                    clip={"x": cx, "y": cy, "width": cw, "height": ch},
                )
                captured[j] = image_path
                print(f"Downloaded page {j + 1}/{TOTAL_PAGES or '?'}")

            if TOTAL_PAGES and len(captured) >= TOTAL_PAGES:
                break

            prev_scroll = pw_page.evaluate("window.scrollY")
            pw_page.evaluate(f"window.scrollBy(0, {scroll_step})")
            pw_page.wait_for_timeout(1200)
            if pw_page.evaluate("window.scrollY") == prev_scroll:
                break  # reached the bottom

        IMAGES = [captured[k] for k in sorted(captured)]

        if not IMAGES:
            print("No pages were captured. The document may require a login.")
        else:
            print(f"Captured {len(IMAGES)} pages total")

        browser.close()

    if IMAGES:
        convert_to_pdf(title)


def get_scribd_document(url, images=False):
    """Download Scribd document as images or text and convert images to PDF."""
    if images:
        get_scribd_images_playwright(url)
        return

    response = requests.get(url).text
    global TOTAL_PAGES
    TOTAL_PAGES = get_total_pages(url)
    soup = BeautifulSoup(response, "html.parser")

    title = sanitize_title(soup.find("title").get_text())

    page_num = 1
    js_text = soup.find_all("script", type="text/javascript")
    for opening in js_text:
        script_content = opening.string
        if not script_content:
            continue
        matches = re.findall(r"https://.*?\.jsonp", script_content)
        for jsonp in matches:
            if jsonp:
                save_text(jsonp, f"{title}.txt")
                page_num += 1


def command_line():
    args = get_arguments()
    get_scribd_document(args.url, images=args.images)


if __name__ == "__main__":
    command_line()
