import os
import re
import json
import logging
from typing import Dict, List, Optional

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

# ----------------------------
# Load env
# ----------------------------
load_dotenv()

BASE_URL = os.getenv("BASE_URL", "https://hiring.idenhq.com").strip()
EMAIL = os.getenv("EMAIL", "").strip()
PASSWORD = os.getenv("PASSWORD", "").strip()
HEADLESS = os.getenv("HEADLESS", "false").lower() == "true"
SLOW_MO_MS = int(os.getenv("SLOW_MO_MS", "200"))

SESSION_FILE = "session.json"
OUTPUT_FILE = os.path.join("output", "products.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")


def ensure_env():
    if not BASE_URL:
        raise ValueError("BASE_URL missing in .env")
    if not EMAIL:
        raise ValueError("EMAIL missing in .env")
    if not PASSWORD:
        raise ValueError("PASSWORD missing in .env")


def wait_network_idle(page, timeout: int = 60000):
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except PWTimeoutError:
        # Some pages keep long-polling; ignore networkidle timeout
        pass


def is_logged_in(page) -> bool:
    # After login we usually see top nav: Instructions / Submit Solution / Sign out
    for txt in ["Instructions", "Submit Solution", "Sign out"]:
        try:
            if page.get_by_text(txt).first.is_visible():
                return True
        except Exception:
            pass
    return False


def do_login(page, context):
    logging.info("Manual login mode: please enter Email + Password and click Sign in.")

    page.goto(BASE_URL, wait_until="domcontentloaded")
    wait_network_idle(page, timeout=60000)

    # If already logged in, skip
    if is_logged_in(page):
        logging.info("Already logged in.")
        return

    # Wait for login inputs to appear
    page.locator("#email").wait_for(state="visible", timeout=60000)
    page.locator("#password").wait_for(state="visible", timeout=60000)

    # ✅ Pause here so you can type manually
    logging.info("Waiting for you to complete login manually... (script will continue after login)")
    page.wait_for_function(
        """() => {
            const nav = document.body.innerText || "";
            return nav.includes("Instructions") || nav.includes("Submit Solution") || nav.includes("Sign out");
        }""",
        timeout=10 * 60 * 1000,  # 10 minutes
    )

    logging.info("Login detected. Saving session...")
    context.storage_state(path=SESSION_FILE)
    logging.info("Session saved.")

def go_to_instructions(page):
    """
    After login, ensure we are on instructions page.
    """
    if "instructions" not in page.url.lower():
        page.goto("https://hiring.idenhq.com/instructions", wait_until="domcontentloaded")
        wait_network_idle(page)

    page.get_by_text("Submission Process").first.wait_for(state="visible", timeout=60000)


def launch_challenge(page):
    """
    Click 'Launch Challenge' from instructions page and land on /challenge.
    """
    logging.info("Launching challenge...")
    # Button exists at bottom of instructions
    btn = page.get_by_role("button", name=re.compile(r"Launch Challenge", re.I)).first
    btn.scroll_into_view_if_needed()
    btn.click(timeout=60000)
    wait_network_idle(page, timeout=60000)

    # Ensure /challenge is loaded
    if "challenge" not in page.url.lower():
        page.goto("https://hiring.idenhq.com/challenge", wait_until="domcontentloaded")
        wait_network_idle(page, timeout=60000)

    page.get_by_text("Product Dashboard").first.wait_for(state="visible", timeout=60000)
    logging.info("On /challenge page.")


def click_continue(page, button_name: str, timeout: int = 60000):
    """
    Click a specific Continue button reliably.
    """
    logging.info(f"Clicking: {button_name}")
    btn = page.get_by_role("button", name=button_name).first
    btn.wait_for(state="visible", timeout=timeout)
    btn.scroll_into_view_if_needed()
    btn.click(timeout=timeout)
    wait_network_idle(page, timeout=timeout)
    page.wait_for_timeout(400)  # allow animation/toast


def navigate_challenge_flow(page):
    """
    EXACT order from your screenshots:
    1) Continue to Inventory
    2) Continue to Catalog
    3) Continue to Data View
    4) View Complete Data
    """
    logging.info("Following challenge steps (exact order from screenshots)...")

    # Step 1
    click_continue(page, "Continue to Inventory")

    # Step 2
    click_continue(page, "Continue to Catalog")

    # Step 3
    click_continue(page, "Continue to Data View")

    # Step 4 (this one is NOT "Continue", it's "View Complete Data")
    logging.info("Clicking: View Complete Data")
    btn = page.get_by_role("button", name=re.compile(r"View Complete Data", re.I)).first
    btn.wait_for(state="visible", timeout=60000)
    btn.scroll_into_view_if_needed()
    btn.click(timeout=60000)
    wait_network_idle(page, timeout=60000)

    # Now the data view/grid should appear
    page.get_by_text("Product Inventory").first.wait_for(state="visible", timeout=60000)
    logging.info("Product Inventory is visible.")


def parse_card_fields(card_text: str) -> dict:
    """
    Parses the card visible text into fields.
    The card text usually contains:
    ID:
    Type
    Guarantee
    Composition
    and their values somewhere in the text.
    """
    # Normalize whitespace
    text = " ".join(card_text.split())

    def find_after(label):
        # matches like "Type Toys" or "Type: Toys"
        m = re.search(rf"{label}\s*[:]*\s*([A-Za-z0-9 ]+?)(?=\s+(ID:|Type|Guarantee|Composition|$))", text, re.I)
        return m.group(1).strip() if m else ""

    # ID value can appear as "ID: 12" or "ID: 12 Type"
    m_id = re.search(r"ID:\s*([0-9]+)", text, re.I)
    pid = m_id.group(1) if m_id else ""

    return {
        "id": pid,
        "type": find_after("Type"),
        "guarantee": find_after("Guarantee"),
        "composition": find_after("Composition"),
    }


import re
from typing import Dict, List

def parse_card(card_text: str) -> Dict:
    """
    Parse one product card into structured fields.
    Works even if values are on next line or right column.
    """
    lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
    if not lines:
        return {}

    name = lines[0]

    # Join with separators to make regex easier
    blob = " | ".join(lines)

    def grab(label: str) -> str:
        # Capture text after label until next label or end
        m = re.search(
            rf"{label}\s*[:]*\s*([A-Za-z0-9 ]+?)(?=\s*\|\s*(ID:|Type|Guarantee|Composition)\b|$)",
            blob,
            re.I,
        )
        return m.group(1).strip() if m else ""

    m_id = re.search(r"\bID:\s*([0-9]+)\b", blob, re.I)
    pid = m_id.group(1) if m_id else ""

    return {
        "id": pid,
        "name": name,
        "type": grab("Type"),
        "guarantee": grab("Guarantee"),
        "composition": grab("Composition"),
        "raw": lines,  # optional: keep raw lines for proof/debug
    }


def find_scroll_container(page):
    candidates = page.locator("div")
    best = None
    best_height = 0
    n = min(candidates.count(), 250)

    for i in range(n):
        el = candidates.nth(i)
        try:
            if not el.is_visible():
                continue
            overflow_y = el.evaluate("e => getComputedStyle(e).overflowY")
            if overflow_y not in ("auto", "scroll"):
                continue
            height = el.evaluate("e => e.getBoundingClientRect().height")
            if height and height > best_height and height > 250:
                best = el
                best_height = height
        except Exception:
            continue
    return best


def extract_all_product_cards_until_end(page) -> List[Dict]:
    """
    Scrolls to the end and keeps waiting for new data to load.
    Stops only when no new products appear for a long time.
    """
    logging.info("Extracting ALL products (scroll to end, wait for new batches)...")

    products_by_id: Dict[str, Dict] = {}
    card_css = "div.rounded-lg.border.bg-card.text-card-foreground.shadow-sm.overflow-hidden"

    scroll_container = find_scroll_container(page)
    if scroll_container:
        logging.info("Found scrollable container. Using container scroll.")
    else:
        logging.info("No scroll container detected. Using window scroll.")

    def collect_visible_cards() -> int:
        cards = page.locator(card_css)
        count = cards.count()

        for i in range(count):
            card = cards.nth(i)
            try:
                name = card.locator("div.h-12").first.inner_text(timeout=3000).strip()

                rows = card.locator("div.p-3 div.text-xs div.flex.items-center.justify-between")
                row_count = rows.count()
                data_map = {}

                for r in range(row_count):
                    row = rows.nth(r)
                    spans = row.locator("span")
                    if spans.count() >= 2:
                        label = spans.nth(0).inner_text().strip().replace(":", "")
                        value = spans.nth(1).inner_text().strip()
                        data_map[label.lower()] = value

                pid = data_map.get("id", "")
                if pid and pid not in products_by_id:
                    products_by_id[pid] = {
                        "id": pid,
                        "name": name,
                        "type": data_map.get("type", ""),
                        "guarantee": data_map.get("guarantee", ""),
                        "composition": data_map.get("composition", ""),
                    }
            except Exception:
                continue

        return count

    def scroll_down():
        if scroll_container:
            scroll_container.evaluate("e => { e.scrollTop = e.scrollTop + e.clientHeight * 0.95; }")
        else:
            page.mouse.wheel(0, 9000)

    def at_bottom() -> bool:
        if not scroll_container:
            # If no container, we can't reliably detect bottom, return False
            return False
        try:
            return scroll_container.evaluate("e => (e.scrollTop + e.clientHeight) >= (e.scrollHeight - 5)")
        except Exception:
            return False

    no_new_rounds = 0
    bottom_rounds = 0

    for step in range(800):  # big cap; exits earlier
        before = len(products_by_id)
        visible = collect_visible_cards()
        after = len(products_by_id)

        logging.info(f"Step {step} | Visible cards: {visible} | Total unique: {after}")

        if after == before:
            no_new_rounds += 1
        else:
            no_new_rounds = 0

        # Scroll down
        scroll_down()
        page.wait_for_timeout(800)

        # If we are at bottom, wait a bit more for "load more" batch to appear
        if at_bottom():
            bottom_rounds += 1
            page.wait_for_timeout(2000)  # extra wait for lazy-load
        else:
            bottom_rounds = 0

        # Stop condition: no new products after many cycles AND we have hit bottom a few times
        if no_new_rounds >= 30 and bottom_rounds >= 3:
            logging.info("No new products after repeated bottom waits. Assuming end reached.")
            break

    result = list(products_by_id.values())
    result.sort(key=lambda x: int(x["id"]))
    return result

def save_json(data: List[Dict], path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    logging.info(f"Saved JSON to: {path}")


def main():
    ensure_env()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            slow_mo=SLOW_MO_MS,
            args=[
                "--disable-extensions",
                "--disable-save-password-bubble",
                "--disable-features=AutofillServerCommunication,AutofillEnableAccountWalletStorage",
            ],
        )

        # Always start with a clean context when session file is empty/invalid
        if os.path.exists(SESSION_FILE) and os.path.getsize(SESSION_FILE) > 30:
            logging.info("Session file found. Reusing session...")
            context = browser.new_context(storage_state=SESSION_FILE)
        else:
            logging.info("No valid session file. Starting fresh context...")
            context = browser.new_context()
            

        page = context.new_page()

        # 1) Login page
        page.goto(BASE_URL, wait_until="domcontentloaded")
        wait_network_idle(page)

        # 2) Login if needed
        if not is_logged_in(page):
            do_login(page, context)
            logging.info("Session saved.")

        # 3) Ensure instructions page
        go_to_instructions(page)

        # 4) Launch challenge -> /challenge
        launch_challenge(page)

        # 5) Follow exact challenge steps
        navigate_challenge_flow(page)

        # 6) Extract all products from card grid
        products = extract_all_product_cards_until_end(page)
        
        logging.info(f"FINAL COUNT = {len(products)}")

        # 7) Save JSON
        save_json(products, OUTPUT_FILE)

        browser.close()
        logging.info("Done.")
        logging.info(f"FINAL COUNT = {len(products)}")


if __name__ == "__main__":
    main()