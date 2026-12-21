import os
import re
import json
import gzip
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

# EPG წყაროების ჯგუფები პრიორიტეტისა და სარეზერვო სარკეების (mirror) მიხედვით:
# თითოეულ ჯგუფში თუ პირველი ლინკი გაითიშება ან ცარიელია (მაგ. ორშაბათის განახლებისას),
# სკრიპტი ავტომატურად გადადის იმავე ჯგუფის სარეზერვო სარკეზე.
EPG_SOURCE_GROUPS = [
    # 1) Only4tv / 1lot.tv (ქართული არხები — Televizo-ს აქტიური HTTPS წყარო + სარკეები)
    [
        "https://1lot.tv/epg/epg.xml",
        "http://only4.tv/epg/epg.xml",
        "http://1lot.tv/epg/epg.xml",
    ],
    # 2) TV.Team (Televizo-ს აქტიური tvteam.3.1.xml + fallback)
    [
        "http://epg.team/tvteam.3.1.xml",
        "http://epg.team/3.1.xml.gz",
    ],
    # 3) Gabbarit (ავსებს დაკარგულ სპორტულ/რუსულ არხებს: Okko, Матч!, Megogo)
    [
        "http://gabbarit.drm-play.com/epg_14.xml.gz",
        "http://gabbarit.epg.one/epg_1.xml.gz",
    ],
    # 4) IPTVX.one სრული (ავსებს დარჩენილ match-football1..3, okko-sport, megogo-sport, viju ID-ებს)
    [
        "https://iptvx.one/epg/epg.xml.gz",
        "http://epg.it999.ru/edem.xml.gz",
    ],
]

OUT_DIR = "epg_data"
KEEP_PAST_DAYS = 4
KEEP_FUTURE_DAYS = 3
GRID_PAST_SEC = 7200       # 2 საათი უკან (მიმდინარე გრძელი ფილმი/მატჩი)
GRID_FUTURE_SEC = 86400    # 24 საათი წინ (მიმდინარე + მომდევნო გადაცემები)
GRID_MAX_PER_CH = 28       # კომპაქტური ზომა სწრაფი პარსინგისთვის Smart TV-ზე
MIN_CHANNELS_SAFETY = 50   # დაცვა: თუ ყველა წყარო დროებით გათიშულია, ძველი ბაზა არ წაიშლება

CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"
}


def parse_xmltv_time(ts_str: str) -> int:
    if not ts_str or len(ts_str) < 14:
        return 0
    try:
        dt = datetime.strptime(ts_str[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        rest = ts_str[14:].strip()
        if len(rest) >= 5 and rest[0] in ("+", "-"):
            sign = 1 if rest[0] == "+" else -1
            hours = int(rest[1:3])
            mins = int(rest[3:5])
            offset = timedelta(hours=hours, minutes=mins) * sign
            dt = dt - offset
        return int(dt.timestamp())
    except Exception:
        return 0


def sanitize_filename(ch_id: str) -> str:
    safe = "".join(c if (c.isascii() and (c.isalnum() or c in "-_.")) else "_" for c in ch_id.strip())
    return safe[:120]


def is_valid_safe_id(safe_id: str) -> bool:
    if not safe_id:
        return False
    if re.fullmatch(r"[_.-]+", safe_id) or safe_id.startswith("___"):
        return False
    return True


def normalize_alias_key(name: str) -> str:
    if not name:
        return ""
    s = re.sub(r"^epg_ch:", "", name.strip(), flags=re.IGNORECASE).lower()
    s = re.sub(r"^[a-z]{2,3}\s*:\s*", "", s)
    s = re.sub(r"\b(fhd|uhd|4k|hd|sd|orig|hevc|50fps|60fps)\b", "", s)
    s = re.sub(r"[\s\-_!.,:+()]+", "", s)
    return s.strip()


def has_georgian_text(text: str) -> bool:
    if not text:
        return False
    for ch in text:
        if "\u10a0" <= ch <= "\u10ff":
            return True
    return False


def translit_cyr_to_lat(text: str) -> str:
    if not text:
        return ""
    out = []
    has_cyr = False
    for ch in text.lower():
        if ch in CYR_TO_LAT:
            has_cyr = True
            out.append(CYR_TO_LAT[ch])
        else:
            out.append(ch)
    return "".join(out) if has_cyr else ""


def download_stream(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "OTT-Play/1.0"})
    resp = urllib.request.urlopen(req, timeout=75)
    is_gz = url.lower().endswith(".gz") or (resp.headers.get("Content-Encoding") or "").lower() == "gzip"
    if is_gz:
        return gzip.GzipFile(fileobj=resp), resp
    return resp, resp


MAX_DESC_LEN = 2500


JUNK_DESC_RE = re.compile(
    r"(?:"
    r"описание\s+отсутствует|нет\s+описания|без\s+описания|информация\s+отсутствует|анонс\s+отсутствует|"
    r"no\s+description|description\s+(?:not\s+available|unavailable)|"
    r"донат|gabbarit|юmoney|yoomoney|сбермир|сбербанк|webmoney|qiwi|"
    r"поддержать\s+проект|помощь\s+проекту|кошел[её]к|реквизиты|"
    r"epg\.one|epg\.it|teleguide|t\.me/|https?://|www\.|"
    r"\b4100\s*\d{4}|\b2202\s*\d{4}|\b[ZRE]\d{11,13}\b"
    r")",
    re.IGNORECASE,
)


def is_junk_desc(text: str) -> bool:
    if not text:
        return True
    return bool(JUNK_DESC_RE.search(text))


def clean_desc_text(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s or is_junk_desc(s):
        return ""
    return s


def normalize_prog_title(title: str) -> str:
    s = (title or "").lower().strip()
    s = re.sub(r'^\s*(?:х/ф|м/ф|д/ф|т/с|м/с|к/ф|ф-м|фильм|сериал|мультфильм)[\s.:!"«-]+', "", s)
    s = re.sub(r"\(\s*\d+\+\s*\)|\b\d+\+", " ", s)
    s = re.sub(r"[^a-z0-9\u0400-\u04ff\u10a0-\u10ff]+", "", s)
    return s if len(s) >= 4 else ""


def build_compact_desc(desc: str, year: str, cats: list, director: str, actors: list) -> str:
    parts = []
    meta = []
    desc_clean = clean_desc_text(desc)
    desc_low = desc_clean.lower()
    if year and year not in desc_clean:
        meta.append(year)
    if cats:
        uniq_cats = []
        for c in cats:
            c_clean = clean_desc_text(c)
            if c_clean and c_clean.lower() not in [u.lower() for u in uniq_cats] and c_clean.lower() not in desc_low:
                uniq_cats.append(c_clean)
            if len(uniq_cats) >= 2:
                break
        if uniq_cats:
            meta.append(", ".join(uniq_cats))
    if meta:
        parts.append(" • ".join(meta))
    if desc_clean:
        parts.append(desc_clean)
    if director and director.lower() not in desc_low:
        parts.append("რეჟისორი: " + director)
    if actors:
        kept_actors = []
        for a in actors:
            a_clean = clean_desc_text(a)
            if a_clean and a_clean.lower() not in desc_low and a_clean.lower() not in [x.lower() for x in kept_actors]:
                kept_actors.append(a_clean)
            if len(kept_actors) >= 10:
                break
        if kept_actors:
            parts.append("მსახიობები: " + ", ".join(kept_actors))
    full = " — ".join(parts[:2]) if (meta and desc_clean) else (parts[0] if parts else "")
    extra = parts[2:] if (meta and desc_clean) else parts[1:]
    if extra:
        full = (full + " | " + " • ".join(extra)) if full else " • ".join(extra)
    if len(full) > MAX_DESC_LEN:
        full = full[:MAX_DESC_LEN - 1].rstrip(" ,;:-•|") + "…"
    return full


def dedupe_and_normalize_programmes(progs: list) -> list:
    """Sort by start time and guarantee non-overlapping, monotonic intervals for O(log N) client binary search."""
    if not progs:
        return []
    progs.sort(key=lambda x: (x[0], -x[1], -(1 if len(x) > 3 and x[3] else 0)))
    deduped = []
    for p in progs:
        st, en, ti = p[0], p[1], p[2]
        ds = p[3] if len(p) > 3 and p[3] else ""
        if st <= 0 or en <= st or not ti:
            continue
        item = [st, en, ti, ds] if ds else [st, en, ti]
        if not deduped:
            deduped.append(item)
            continue
        prev = deduped[-1]
        if st == prev[0]:
            if ds and len(prev) == 3:
                prev.append(ds)
            continue
        if st < prev[1]:
            # If completely enclosed inside previous programme, skip duplicate/stale overlap
            if en <= prev[1]:
                continue
            # Otherwise trim previous programme's stop time to keep strict non-overlapping order
            prev[1] = st
            if prev[1] <= prev[0]:
                deduped.pop()
        deduped.append(item)
    return deduped


def ingest_source(url: str, channels_programs: dict, channel_aliases: dict, live_covered_cids: set, desc_by_alias_start: dict, desc_by_title: dict, now_utc: int, min_stop: int, max_start: int):
    print(f"Downloading {url} ...")
    # ვბლოკავთ მხოლოდ იმ არხებს, რომლებსაც წინა წყაროდან უკვე აქვთ მიმდინარე/მომდევნო (ცოცხალი) გადაცემები!
    # ყველა ჩანაწერი ჯერ დროებით ბუფერში იკრიბება და მთავარ ბაზაში ემატება მხოლოდ XML-ის სრული, უშეცდომო წაკითხვის შემდეგ.
    locked_cids = set(live_covered_cids)
    src_programs = {}
    src_aliases = {}
    src_live = set()
    src_desc_alias = {}
    src_desc_title = {}

    stream, raw_resp = download_stream(url)
    try:
        context = ET.iterparse(stream, events=("end",))
        for event, elem in context:
            tag = elem.tag.split("}")[-1]
            if tag == "channel":
                cid = (elem.attrib.get("id") or "").strip()
                if cid:
                    aliases = src_aliases.setdefault(cid, set())
                    aliases.add(cid)
                    aliases.add(cid.lower())
                    for child in elem:
                        if child.tag.split("}")[-1] == "display-name" and child.text and child.text.strip():
                            name_clean = child.text.strip()
                            aliases.add(name_clean)
                            aliases.add(name_clean.lower())
                elem.clear()

            elif tag == "programme":
                cid = (elem.attrib.get("channel") or "").strip()
                if cid:
                    start = parse_xmltv_time(elem.attrib.get("start", ""))
                    stop = parse_xmltv_time(elem.attrib.get("stop", ""))
                    if start > 0 and stop > start and stop >= min_stop and start <= max_start:
                        is_locked = cid in locked_cids
                        title = ""
                        title_is_ka = False
                        desc = ""
                        desc_is_ka = False
                        year = ""
                        cats = []
                        director = ""
                        actors = []
                        for child in elem:
                            ctag = child.tag.split("}")[-1]
                            if ctag == "title" and child.text and child.text.strip():
                                cand_title = child.text.strip()
                                lang = (child.attrib.get("lang") or "").lower()
                                is_ka = lang in ("ka", "ge", "geo", "kat") or has_georgian_text(cand_title)
                                if (is_ka and not title_is_ka) or not title:
                                    title = cand_title
                                    if is_ka:
                                        title_is_ka = True
                            elif ctag == "desc" and child.text and child.text.strip():
                                cand_desc = child.text.strip()
                                lang = (child.attrib.get("lang") or "").lower()
                                is_ka = lang in ("ka", "ge", "geo", "kat") or has_georgian_text(cand_desc)
                                if (is_ka and not desc_is_ka) or not desc:
                                    desc = cand_desc
                                    if is_ka:
                                        desc_is_ka = True
                            elif ctag == "date" and child.text and not year:
                                m_yr = re.search(r"(19|20)\d{2}", child.text)
                                if m_yr:
                                    year = m_yr.group(0)
                            elif ctag == "category" and child.text and child.text.strip() and len(cats) < 3:
                                cats.append(child.text.strip())
                            elif ctag == "credits":
                                for cr in child:
                                    cr_tag = cr.tag.split("}")[-1]
                                    if cr_tag == "director" and cr.text and cr.text.strip() and not director:
                                        director = cr.text.strip()
                                    elif cr_tag == "actor" and cr.text and cr.text.strip() and len(actors) < 12:
                                        actors.append(cr.text.strip())
                        if title:
                            compact_desc = build_compact_desc(desc, year, cats, director, actors)
                            if compact_desc:
                                # Save for cross-source enrichment (e.g. 1lot.tv has title only, gabbarit/tvteam has full synopsis & actors)
                                sb = round(start / 300)
                                for al in src_aliases.get(cid, {cid}):
                                    nk = normalize_alias_key(al)
                                    if nk:
                                        prev_d = src_desc_alias.get((nk, sb))
                                        if not prev_d or len(compact_desc) > len(prev_d):
                                            src_desc_alias[(nk, sb)] = compact_desc
                                nt = normalize_prog_title(title)
                                if nt:
                                    prev_t = src_desc_title.get(nt)
                                    if not prev_t or len(compact_desc) > len(prev_t):
                                        src_desc_title[nt] = compact_desc
                            if not is_locked:
                                entry = [start, stop, title, compact_desc] if compact_desc else [start, stop, title]
                                src_programs.setdefault(cid, []).append(entry)
                                if stop > now_utc:
                                    src_live.add(cid)
                elem.clear()
    finally:
        try:
            if stream is not raw_resp:
                stream.close()
        except Exception:
            pass
        try:
            raw_resp.close()
        except Exception:
            pass

    # Commit atomically only after full XML parse succeeded
    for cid, alias_set in src_aliases.items():
        channel_aliases.setdefault(cid, set()).update(alias_set)
    for cid, plist in src_programs.items():
        channels_programs.setdefault(cid, []).extend(plist)
    for k_as, v_as in src_desc_alias.items():
        if k_as not in desc_by_alias_start or len(v_as) > len(desc_by_alias_start[k_as]):
            desc_by_alias_start[k_as] = v_as
    for k_t, v_t in src_desc_title.items():
        if k_t not in desc_by_title or len(v_t) > len(desc_by_title[k_t]):
            desc_by_title[k_t] = v_t
    live_covered_cids.update(src_live)

    print(f"  -> +{len(src_programs)} channels updated ({len(src_live)} live) from {url} (total live-covered: {len(live_covered_cids)})")
    return len(src_programs), len(src_live)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    now_utc = int(time.time())
    min_stop = now_utc - KEEP_PAST_DAYS * 86400
    max_start = now_utc + KEEP_FUTURE_DAYS * 86400
    grid_min_stop = now_utc - GRID_PAST_SEC
    grid_max_start = now_utc + GRID_FUTURE_SEC

    channels_programs = {}
    channel_aliases = {}
    live_covered_cids = set()
    desc_by_alias_start = {}
    desc_by_title = {}

    for group in EPG_SOURCE_GROUPS:
        group_ok = False
        for src in group:
            try:
                added, live_added = ingest_source(src, channels_programs, channel_aliases, live_covered_cids, desc_by_alias_start, desc_by_title, now_utc, min_stop, max_start)
                if live_added >= 20:
                    group_ok = True
                    break
                print(f"  -> Only {live_added} live channels from {src} (added={added}), trying fallback mirror for Monday/rollover coverage...")
            except Exception as e:
                print(f"Error processing {src}: {e}")
        if not group_ok and len(group) > 1:
            print(f"Warning: all mirrors in group failed or yielded <20 live channels: {group}")

    if len(channels_programs) < MIN_CHANNELS_SAFETY:
        print(f"Safety guard triggered: only {len(channels_programs)} channels fetched (< {MIN_CHANNELS_SAFETY}). Keeping existing {OUT_DIR} intact.")
        return

    # წინასწარ ვამზადებთ სრულ მონაცემებს მეხსიერებაში, რომ ცარიელი live grid-ის შემთხვევაში ძველი ბაზა არ წაიშალოს
    prepared_files = {}
    now_grid = {}
    ka_grid_ids = set()
    alias_pending = []

    enriched_count = 0
    for cid, progs in channels_programs.items():
        deduped = dedupe_and_normalize_programmes(progs)
        if not deduped:
            continue
        cid_norm_aliases = []
        for raw_a in channel_aliases.get(cid, {cid}):
            na = normalize_alias_key(raw_a)
            if na and na not in cid_norm_aliases:
                cid_norm_aliases.append(na)
        for prog_item in deduped:
            if len(prog_item) >= 4 and prog_item[3]:
                continue
            sb = round(prog_item[0] / 300)
            found_d = ""
            for na in cid_norm_aliases:
                found_d = desc_by_alias_start.get((na, sb)) or desc_by_alias_start.get((na, sb - 1)) or desc_by_alias_start.get((na, sb + 1)) or ""
                if found_d:
                    break
            if not found_d:
                nt = normalize_prog_title(prog_item[2])
                if nt:
                    found_d = desc_by_title.get(nt, "")
            if found_d:
                prog_item.append(found_d)
                enriched_count += 1

        safe_id = sanitize_filename(cid)
        if not is_valid_safe_id(safe_id):
            continue

        payload = json.dumps(deduped, ensure_ascii=False, separators=(",", ":"))
        prepared_files[safe_id + ".json"] = payload

        low_safe = sanitize_filename(cid.lower())
        if is_valid_safe_id(low_safe) and low_safe != safe_id and (low_safe + ".json") not in prepared_files:
            prepared_files[low_safe + ".json"] = payload

        # 2. კომპაქტური 24-საათიანი სლოტი _now_grid.json-ისთვის (1 მოთხოვნა მთელი ფლეილისტისთვის!)
        # არ ვწერთ low_safe დუბლიკატს _now_grid.json-ში, რადგან კლიენტი _aliases.json/obj.a-ით პოულობს ზუსტ safe_id-ს.
        g_slice = [[p[0], p[1], p[2]] for p in deduped if p[1] >= grid_min_stop and p[0] <= grid_max_start][:GRID_MAX_PER_CH]
        has_ka = any(has_georgian_text(p[2]) for p in g_slice) if g_slice else False
        if g_slice:
            now_grid[safe_id] = g_slice
            if has_ka:
                ka_grid_ids.add(safe_id)

        alias_pending.append((cid, safe_id, bool(g_slice), has_ka))

    # ორშაბათის დაცვა: თუ წინა _now_grid.json-ში არხს ჯერ კიდევ აქვს ცოცხალი გადაცემები,
    # მაგრამ წყაროს დროებითი განახლების გამო ამ გაშვებაში გამოტოვა — შევინარჩუნოთ ძველი ცოცხალი პროგრამა და მისი ალიასები!
    preserved_grid = 0
    preserved_ids = set()
    preserved_files = set()
    prev_aliases = {}
    prev_grid_path = os.path.join(OUT_DIR, "_now_grid.json")
    if os.path.exists(prev_grid_path):
        try:
            with open(prev_grid_path, "r", encoding="utf-8") as pf:
                prev_obj = json.load(pf)
            prev_g = prev_obj.get("g") if isinstance(prev_obj, dict) else None
            if isinstance(prev_obj, dict) and isinstance(prev_obj.get("a"), dict):
                prev_aliases = prev_obj.get("a")
            if isinstance(prev_g, dict):
                for prev_id, prev_slots in prev_g.items():
                    if prev_id in now_grid or not is_valid_safe_id(prev_id) or not isinstance(prev_slots, list):
                        continue
                    still_live = [s for s in prev_slots if isinstance(s, list) and len(s) >= 3 and s[1] > now_utc and s[0] <= grid_max_start][:GRID_MAX_PER_CH]
                    if still_live:
                        now_grid[prev_id] = still_live
                        preserved_ids.add(prev_id)
                        preserved_files.add(prev_id + ".json")
                        preserved_grid += 1
        except Exception as e:
            print(f"Warning: could not read previous _now_grid.json for carryover: {e}")

    if preserved_grid > 0:
        print(f"Carryover protection: preserved {preserved_grid} live channels from previous EPG grid.")

    if len(now_grid) < MIN_CHANNELS_SAFETY:
        print(f"Safety guard triggered: only {len(now_grid)} live grid channels (< {MIN_CHANNELS_SAFETY}). Keeping existing {OUT_DIR} intact.")
        return

    # ძველი ფაილების გასუფთავება (არ ვშლით შენარჩუნებულ ცოცხალ ფაილებს და _expirations.json-ს)
    for old_f in os.listdir(OUT_DIR):
        if old_f.endswith(".json") and old_f not in preserved_files and old_f != "_expirations.json":
            try:
                os.remove(os.path.join(OUT_DIR, old_f))
            except Exception:
                pass

    written = 0
    for fname, payload in prepared_files.items():
        with open(os.path.join(OUT_DIR, fname), "w", encoding="utf-8") as f:
            f.write(payload)
        written += 1

    # 3. ალიასების ინდექსი — უპირატესობა ენიჭება ცოცხალ პროგრამებს და ქართულენოვან EPG-ს!
    alias_index = {}
    for cid, safe_id, has_live, has_ka in alias_pending:
        for raw_alias in channel_aliases.get(cid, {cid}):
            for cand_k in (normalize_alias_key(raw_alias), normalize_alias_key(translit_cyr_to_lat(raw_alias))):
                if not cand_k:
                    continue
                prev = alias_index.get(cand_k)
                if (
                    not prev
                    or (has_live and prev not in now_grid)
                    or (has_live and has_ka and prev not in ka_grid_ids)
                ):
                    alias_index[cand_k] = safe_id

    # Carryover ალიასების აღდგენა მხოლოდ შენარჩუნებული ცოცხალი არხებისთვის (თუ ახალმა ბაზამ არ გადაფარა)
    restored_aliases = 0
    if preserved_ids and prev_aliases:
        for ak, av in prev_aliases.items():
            if av in preserved_ids and ak not in alias_index:
                alias_index[ak] = av
                restored_aliases += 1
    if restored_aliases > 0:
        print(f"Carryover protection: restored {restored_aliases} aliases for preserved live channels.")

    # _aliases.json (მსუბუქი ცალკე ინდექსი)
    with open(os.path.join(OUT_DIR, "_aliases.json"), "w", encoding="utf-8") as f:
        json.dump(alias_index, f, ensure_ascii=False, separators=(",", ":"))

    # _now_grid.json (ერთიანი სწრაფი EPG + ალიასები jsDelivr CDN-ისთვის)
    grid_obj = {"ts": now_utc, "a": alias_index, "g": now_grid}
    grid_path = os.path.join(OUT_DIR, "_now_grid.json")
    with open(grid_path, "w", encoding="utf-8") as f:
        json.dump(grid_obj, f, ensure_ascii=False, separators=(",", ":"))

    grid_kb = os.path.getsize(grid_path) / 1024.0
    print(f"Done! {written} archive JSONs, {len(now_grid)} live grid channels, {len(alias_index)} aliases, +{enriched_count} enriched descriptions (_now_grid.json = {grid_kb:.1f} KB).")


if __name__ == "__main__":
    main()
