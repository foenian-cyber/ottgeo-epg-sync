import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Dict, Optional, Tuple
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

# Pillow 10+ compatibility shim for ddddocr
try:
    from PIL import Image, ImageOps

    if not hasattr(Image, "ANTIALIAS") and hasattr(Image, "Resampling"):
        Image.ANTIALIAS = Image.Resampling.LANCZOS  # type: ignore[attr-defined]
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

import ddddocr

try:
    import pytesseract
    HAS_TESSERACT = True
except ImportError:
    HAS_TESSERACT = False

BASE_URL = "https://1cent.tv"
LOGIN_URL = f"{BASE_URL}/index.php"
CAPTCHA_URL = f"{BASE_URL}/secCode2.php"
USERS_URL = f"{BASE_URL}/dealer_iptv.php?action=adminUsers"

KV_KEY = "USER_EXPIRATIONS"
MIN_USERS_SAFETY = 500
MAX_CAPTCHA_ATTEMPTS = 25
MAX_PAGES = 50
REQUEST_TIMEOUT = 30

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

OCR_CHAR_MAP = str.maketrans({
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "I": "1", "l": "1", "|": "1", "!": "1",
    "Z": "2", "z": "2",
    "A": "4",
    "S": "5", "s": "5",
    "G": "6", "b": "6",
    "T": "7",
    "B": "8",
    "g": "9", "q": "9",
})


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def create_ocr_clients():
    clients = []
    for kwargs in (
        {"show_ad": False, "beta": True},
        {"show_ad": False},
        {},
    ):
        try:
            client = ddddocr.DdddOcr(**kwargs)
            clients.append(client)
            if len(clients) >= 2:
                break
        except TypeError:
            continue
        except Exception:
            continue
    if not clients:
        clients.append(ddddocr.DdddOcr())
    return clients


def normalize_ocr_digits(raw: str) -> str:
    mapped = str(raw or "").strip().translate(OCR_CHAR_MAP)
    return re.sub(r"\D", "", mapped)


def preprocess_captcha_bytes(image_bytes: bytes) -> list:
    out = []
    if not HAS_PIL:
        return out
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            flat = Image.alpha_composite(bg, rgba).convert("L")
            contrasted = ImageOps.autocontrast(flat, cutoff=2)
            w, h = contrasted.size
            resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
            upscaled = contrasted.resize((max(1, w * 2), max(1, h * 2)), resample)

            buf1 = io.BytesIO()
            upscaled.save(buf1, format="PNG")
            out.append(buf1.getvalue())

            thresh = upscaled.point(lambda p: 255 if p > 150 else 0)
            buf2 = io.BytesIO()
            thresh.save(buf2, format="PNG")
            out.append(buf2.getvalue())

            inv = ImageOps.invert(upscaled)
            buf3 = io.BytesIO()
            inv.save(buf3, format="PNG")
            out.append(buf3.getvalue())
    except Exception:
        pass
    return out


def solve_captcha(ocr_clients, image_bytes: bytes) -> Tuple[str, str]:
    candidates = [image_bytes] + preprocess_captcha_bytes(image_bytes)

    best = ""
    raw_samples = []
    for img_data in candidates:
        for client in ocr_clients:
            try:
                raw_txt = str(client.classification(img_data) or "")
            except Exception as exc:
                raw_txt = f"ERR:{exc}"
            if len(raw_samples) < 4:
                raw_samples.append(raw_txt[:20])
            digits = normalize_ocr_digits(raw_txt)
            if len(digits) == 5:
                return digits, raw_txt
            if len(digits) > len(best):
                best = digits

    if HAS_TESSERACT and HAS_PIL:
        for img_data in candidates[:3]:
            try:
                with Image.open(io.BytesIO(img_data)) as pil_img:
                    for psm in (7, 8):
                        t_txt = pytesseract.image_to_string(
                            pil_img,
                            config=f"--psm {psm} --oem 3 -c tessedit_char_whitelist=0123456789",
                        )
                        if len(raw_samples) < 6:
                            raw_samples.append("T:" + str(t_txt or "").strip()[:16])
                        digits = normalize_ocr_digits(t_txt)
                        if len(digits) == 5:
                            return digits, t_txt.strip()
                        if len(digits) > len(best):
                            best = digits
            except Exception:
                pass

    return best, "|".join(raw_samples)


def is_login_page(html: str) -> bool:
    if not html:
        return True
    return ('name="secCode2"' in html) or ("name='secCode2'" in html) or ('name="userPass"' in html)


def _safe_url_path(url: str) -> str:
    try:
        path = urlsplit(str(url or "")).path or "/"
    except Exception:
        return "invalid"
    return re.sub(r"[\x00-\x1f\x7f]", "", path)[:120]


def _safe_content_type(resp: requests.Response) -> str:
    raw = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    return re.sub(r"[\x00-\x1f\x7f]", "", raw)[:40]


def describe_users_html(html: str, meta: Optional[Dict[str, object]] = None) -> str:
    meta = meta or {}
    soup = BeautifulSoup(html or "", "html.parser")

    title_raw = soup.title.get_text(" ", strip=True) if soup.title else ""
    title_safe = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", title_raw)).strip()[:80]

    trs = soup.find_all("tr")
    max_tds = 0
    rows_7plus = 0
    rows_col3_link = 0
    rows_col7_date = 0
    for tr in trs:
        tds = tr.find_all("td")
        td_count = len(tds)
        if td_count > max_tds:
            max_tds = td_count
        if td_count >= 7:
            rows_7plus += 1
            if tds[2].find("a"):
                rows_col3_link += 1
            if re.search(r"\b(\d{4}-\d{2}-\d{2})\b", tds[6].get_text(" ", strip=True)):
                rows_col7_date += 1

    html_low = (html or "").lower()
    hints = []
    if is_login_page(html):
        hints.append("login_fields")
    if any(tok in html_low for tok in ("logout", "выход")):
        hints.append("logout")
    if any(tok in html_low for tok in ("cf-chl", "just a moment", "attention required", "cloudflare", "captcha")):
        hints.append("challenge")
    if any(tok in html_low for tok in ("fatal error", "mysql", "sql syntax", "access denied", "maintenance", "service unavailable", "temporarily unavailable", "bad gateway")):
        hints.append("error")
    if any(tok in html_low for tok in ("неверн", "ошибка авторизации", "invalid login", "wrong password")):
        hints.append("auth_error")

    return (
        f"DIAG: login_status={meta.get('login_status', 'n/a')} "
        f"login_path={meta.get('login_path', 'n/a')!r} "
        f"login_len={meta.get('login_len', 'n/a')} "
        f"users_status={meta.get('users_status', 'n/a')} "
        f"users_path={meta.get('users_path', 'n/a')!r} "
        f"users_ctype={meta.get('users_ctype', 'n/a')!r} "
        f"users_len={len(html or '')} "
        f"title={title_safe!r} "
        f"tr={len(trs)} max_tds={max_tds} rows_7plus={rows_7plus} "
        f"col3_link={rows_col3_link} col7_date={rows_col7_date} "
        f"hints={hints or ['none']}"
    )


def login_and_fetch_first_page(
    session: requests.Session,
    cent_user: str,
    cent_pass: str,
    meta: Optional[Dict[str, object]] = None,
) -> str:
    ocr_clients = create_ocr_clients()

    init_resp = session.get(LOGIN_URL, timeout=REQUEST_TIMEOUT)
    init_resp.raise_for_status()

    for attempt in range(1, MAX_CAPTCHA_ATTEMPTS + 1):
        cap_resp = session.get(
            CAPTCHA_URL,
            headers={"Referer": LOGIN_URL},
            timeout=REQUEST_TIMEOUT,
        )
        cap_resp.raise_for_status()

        ctype = (cap_resp.headers.get("Content-Type") or "").split(";")[0].strip()
        if not ctype.startswith("image/"):
            snippet = cap_resp.text[:140].replace("\n", " ")
            print(f"[Attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}] Captcha non-image (status={cap_resp.status_code}, type={ctype}, body={snippet!r})")
            time.sleep(2.0)
            continue

        code, raw_dbg = solve_captcha(ocr_clients, cap_resp.content)
        if len(code) != 5:
            print(f"[Attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}] OCR non-5-digit (len={len(code)}, bytes={len(cap_resp.content)}, raw={raw_dbg!r}), retrying...")
            time.sleep(0.8)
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
            time.sleep(1.2)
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
            time.sleep(1.2)
            continue

        if meta is not None:
            meta["login_status"] = login_resp.status_code
            meta["login_path"] = _safe_url_path(login_resp.url)
            meta["login_len"] = len(login_resp.text or "")
            meta["users_status"] = users_resp.status_code
            meta["users_path"] = _safe_url_path(users_resp.url)
            meta["users_ctype"] = _safe_content_type(users_resp)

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
    print(f"Page 1 parsed: {len(all_users)} active users, {total_skipped} without expiration date.")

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

    fetch_meta: Dict[str, object] = {}
    first_page_html = login_and_fetch_first_page(session, cent_user, cent_pass, meta=fetch_meta)
    users, skipped = scrape_all_users(session, first_page_html)

    if len(users) < MIN_USERS_SAFETY:
        print(describe_users_html(first_page_html, fetch_meta), file=sys.stderr)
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
