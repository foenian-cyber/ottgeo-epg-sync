import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Dict, Optional, Tuple

import requests
from bs4 import BeautifulSoup

# Pillow 10+ compatibility shim for ddddocr (if an older ddddocr release references Image.ANTIALIAS)
try:
    from PIL import Image

    if not hasattr(Image, "ANTIALIAS") and hasattr(Image, "Resampling"):
        Image.ANTIALIAS = Image.Resampling.LANCZOS  # type: ignore[attr-defined]
except ImportError:
    pass

import ddddocr

BASE_URL = "https://1cent.tv"
LOGIN_URL = f"{BASE_URL}/index.php"
CAPTCHA_URL = f"{BASE_URL}/secCode2.php"
USERS_URL = f"{BASE_URL}/dealer_iptv.php?action=adminUsers"

KV_KEY = "USER_EXPIRATIONS"
MIN_USERS_SAFETY = 500
MAX_CAPTCHA_ATTEMPTS = 10
MAX_PAGES = 50
REQUEST_TIMEOUT = 30

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def create_ocr_client():
    try:
        return ddddocr.DdddOcr(show_ad=False)
    except TypeError:
        return ddddocr.DdddOcr()


def solve_captcha(ocr_client, image_bytes: bytes) -> str:
    raw = ocr_client.classification(image_bytes)
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits


def is_login_page(html: str) -> bool:
    if not html:
        return True
    return ('name="secCode2"' in html) or ("name='secCode2'" in html) or ('name="userPass"' in html)


def login_and_fetch_first_page(session: requests.Session, cent_user: str, cent_pass: str) -> str:
    ocr_client = create_ocr_client()

    init_resp = session.get(LOGIN_URL, timeout=REQUEST_TIMEOUT)
    init_resp.raise_for_status()

    for attempt in range(1, MAX_CAPTCHA_ATTEMPTS + 1):
        cap_resp = session.get(
            CAPTCHA_URL,
            headers={"Referer": LOGIN_URL},
            timeout=REQUEST_TIMEOUT,
        )
        cap_resp.raise_for_status()

        code = solve_captcha(ocr_client, cap_resp.content)
        if len(code) != 5:
            print(f"[Attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}] OCR returned non-5-digit code (len={len(code)}), retrying...")
            time.sleep(1.0)
            continue

        payload = {
            "userName": cent_user,
            "userPass": cent_pass,
            "loginIn": "ok",
            "secCode2": code,
        }
        login_resp = session.post(
            LOGIN_URL,
            data=payload,
            headers={"Referer": LOGIN_URL, "Origin": BASE_URL},
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
        login_resp.raise_for_status()
        login_resp.encoding = "utf-8"

        if is_login_page(login_resp.text):
            print(f"[Attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}] Login rejected (captcha or credentials), retrying...")
            time.sleep(1.5)
            continue

        users_resp = session.get(
            USERS_URL,
            headers={"Referer": LOGIN_URL},
            timeout=REQUEST_TIMEOUT,
        )
        users_resp.raise_for_status()
        users_resp.encoding = "utf-8"

        if is_login_page(users_resp.text):
            print(f"[Attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}] Session not authenticated on adminUsers, retrying...")
            time.sleep(1.5)
            continue

        print(f"Authenticated to 1cent.tv on attempt {attempt}.")
        return users_resp.text

    raise RuntimeError(f"Failed to authenticate to 1cent.tv after {MAX_CAPTCHA_ATTEMPTS} captcha attempts.")


def parse_users_html(html: str) -> Tuple[Dict[str, str], int]:
    soup = BeautifulSoup(html, "html.parser")
    users: Dict[str, str] = {}
    skipped_inactive = 0

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 7:
            continue

        login_link = tds[2].find("a")
        if not login_link:
            continue

        login = login_link.get_text(strip=True).lower()
        if not login:
            continue

        col7_text = tds[6].get_text(" ", strip=True)
        match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", col7_text)
        if not match:
            skipped_inactive += 1
            continue

        date_str = match.group(1)
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            skipped_inactive += 1
            continue

        users[login] = date_str

    return users, skipped_inactive


def has_pagination_page(html: str, page_num: int) -> bool:
    return bool(re.search(rf"[?&]page={page_num}\b", html))


def scrape_all_users(session: requests.Session, first_page_html: str) -> Tuple[Dict[str, str], int]:
    all_users, total_skipped = parse_users_html(first_page_html)
    print(f"Page 1 parsed: {len(all_users)} active users, {total_skipped} without expiration date (e.g. 'нет').")

    if not has_pagination_page(first_page_html, 2):
        return all_users, total_skipped

    for page in range(2, MAX_PAGES + 1):
        page_url = f"{USERS_URL}&page={page}"
        resp = session.get(page_url, headers={"Referer": USERS_URL}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        resp.encoding = "utf-8"

        if is_login_page(resp.text):
            raise RuntimeError(f"Session expired while fetching page {page}.")

        page_users, page_skipped = parse_users_html(resp.text)
        if not page_users:
            break

        before_count = len(all_users)
        all_users.update(page_users)
        added = len(all_users) - before_count
        total_skipped += page_skipped
        print(f"Page {page} parsed: +{added} new active users (total={len(all_users)}).")

        if added == 0 or not has_pagination_page(resp.text, page + 1):
            break

    return all_users, total_skipped


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sync_to_cloudflare_kv(
    users: Dict[str, str],
    account_id: str,
    namespace_id: str,
    api_token: str,
) -> bool:
    payload_json = json.dumps(users, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    new_hash = sha256_hex(payload_json)

    kv_url = (
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
        f"/storage/kv/namespaces/{namespace_id}/values/{KV_KEY}"
    )
    headers = {"Authorization": f"Bearer {api_token}"}

    get_resp = requests.get(kv_url, headers=headers, timeout=REQUEST_TIMEOUT)
    existing_hash: Optional[str] = None

    if get_resp.status_code == 200:
        existing_hash = sha256_hex(get_resp.text)
    elif get_resp.status_code == 404:
        print(f"KV key '{KV_KEY}' does not exist yet; initializing.")
    else:
        raise RuntimeError(
            f"Cloudflare KV GET failed with HTTP {get_resp.status_code}: {get_resp.text[:300]}"
        )

    if existing_hash == new_hash:
        print(f"No changes detected (SHA-256={new_hash[:12]}...). Skipping KV PUT to save Free Tier quota.")
        return False

    put_headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    put_resp = requests.put(
        kv_url,
        headers=put_headers,
        data=payload_json.encode("utf-8"),
        timeout=REQUEST_TIMEOUT,
    )
    if put_resp.status_code != 200:
        raise RuntimeError(
            f"Cloudflare KV PUT failed with HTTP {put_resp.status_code}: {put_resp.text[:300]}"
        )

    cf_body = put_resp.json()
    if not cf_body.get("success", False):
        raise RuntimeError(f"Cloudflare KV PUT returned success=false: {cf_body}")

    print(
        f"Updated KV key '{KV_KEY}' successfully "
        f"({len(users)} users, {len(payload_json)} bytes, SHA-256={new_hash[:12]}...)."
    )
    return True


def main() -> int:
    cent_user = require_env("CENT_USER")
    cent_pass = require_env("CENT_PASS")
    cf_account_id = require_env("CF_ACCOUNT_ID")
    cf_kv_namespace_id = require_env("CF_KV_NAMESPACE_ID")
    cf_api_token = require_env("CF_API_TOKEN")

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        }
    )

    first_page_html = login_and_fetch_first_page(session, cent_user, cent_pass)
    users, skipped = scrape_all_users(session, first_page_html)

    if len(users) < MIN_USERS_SAFETY:
        print(
            f"SAFETY ABORT: Parsed only {len(users)} active users (minimum required: {MIN_USERS_SAFETY}, skipped: {skipped}). "
            "Cloudflare KV was NOT modified.",
            file=sys.stderr,
        )
        return 1

    sync_to_cloudflare_kv(users, cf_account_id, cf_kv_namespace_id, cf_api_token)
    return 0


if __name__ == "__main__":
    sys.exit(main())