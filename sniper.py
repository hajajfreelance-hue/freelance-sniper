import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

import hashlib
import html
import io
import json
import os
import re
import time
import ast
import zipfile
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai

# ==============================================================================
# 1. Runtime Configuration & Strict Manual-Only TEST_MODE Guard
# ==============================================================================
START_MONO = time.monotonic()
MAX_RUNTIME_SECONDS = 480
MAX_BATCH_SIZE = 10
MAX_ALERTS_PER_RUN = 2
MAX_GEMINI_CALLS_PER_RUN = 5
MAX_GEMINI_CALLS_PER_DAY = 20
GEMINI_USAGE_FILE = "gemini_usage.json"
GEMINI_CALLS_THIS_RUN = 0
GEMINI_CALLS_TODAY = 0
GEMINI_USAGE_DATE = datetime.now(timezone.utc).strftime("%Y-%m-%d")
MAX_SEEN_CAP = 1500
MIN_SCORE_TO_SEND = 10
GOLD_SCORE_THRESHOLD = 9
SEEN_FILE = "seen_jobs.json"

GITHUB_EVENT_NAME = os.getenv("GITHUB_EVENT_NAME", "").strip().lower()
INPUT_TEST_MODE = os.getenv("INPUT_TEST_MODE", "false").strip().lower()
RUN_MODE = os.getenv("INPUT_RUN_MODE", "legacy") if GITHUB_EVENT_NAME == "workflow_dispatch" else "legacy"
TEST_MODE = (GITHUB_EVENT_NAME == "workflow_dispatch" and INPUT_TEST_MODE == "true")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
DISCORD_WEBHOOK_GOLD = os.getenv("DISCORD_WEBHOOK_GOLD", "").strip()
DISCORD_WEBHOOK_NORMAL = os.getenv("DISCORD_WEBHOOK_NORMAL", "").strip() or DISCORD_WEBHOOK_GOLD

TIER_BADGES = {
    1: "🥇 المستوى 1 — سوق عربي/خليجي",
    2: "🥈 المستوى 2 — عملاء مباشرين",
    3: "🥉 المستوى 3 — عقود تقنية عن بُعد",
}

# ==============================================================================
# 2. Gemini Dynamic Discovery, Priority Chains & DEAD_MODELS Memory
# ==============================================================================
# Exact candidate IDs derived from the owner's free-tier dashboard; runtime
# discovery must confirm the ID and generateContent capability before any call.
LIGHT_PRIORITY = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
HEAVY_PRIORITY = ["gemini-3.8-flash", "gemini-3.6-flash"]
# Conservative internal limits below the observed provider limits.
MODEL_LIMITS = {name: (10, 400) for name in LIGHT_PRIORITY}
MODEL_LIMITS.update({name: (3, 15) for name in HEAVY_PRIORITY})
QUOTA_ZONE = ZoneInfo("America/Los_Angeles")
MODEL_STATE = {}
VERIFIED_MODELS = set()
DEAD_MODELS = set()
PENDING_FILE = "pending_jobs.json"
MAX_PENDING = 100
PENDING_TTL = 48 * 3600

# ==============================================================================
# 3. Local Zero-Cost Filter Keywords (100% AI-Solvable Niches)
# ==============================================================================
STRONG_NICHE_KEYWORDS = [
    "python", "automation", "automate", "scraping", "scraper", "web scrape",
    "crawler", "excel", "vba", "macro", "macros", "power bi", "powerbi",
    "dax", "power query", "sql", "data cleaning", "data clean", "dashboard",
    "pandas", "api", "webhook", "json", "csv", "bot", "script", "scripting",
    "etl", "google sheets", "apps script", "selenium", "playwright",
    "beautifulsoup", "regex", "xml", "report automation",
    "أتمتة", "اتمتة", "أتمته", "بايثون", "إكسل", "اكسل", "ماكرو",
    "باور بي آي", "باور بي", "تحليل بيانات", "استخراج بيانات", "سحب بيانات",
    "تنظيف بيانات", "كشط", "سكربت", "داشبورد", "لوحة تحكم", "برمجة",
    "بوت", "جداول", "تقارير", "معادلات", "بيانات", "مخزون", "جرد",
]

REMOTE_CONTRACT_KEYWORDS = [
    "python", "automation", "data", "excel", "power bi", "scraping",
    "scraper", "sql", "analytics", "etl", "pandas", "script", "contract",
    "freelance", "api", "dashboard", "vba",
]

EXCLUDE_KEYWORDS = [
    "on-site", "onsite", "relocation", "in-person", "video editing",
    "video editor", "premiere pro", "after effects", "voiceover", "voice over",
    "graphic logo", "logo design", "photoshop", "illustrator",
    "physical delivery", "cold calling", "telemarketing", "door to door",
    "interior design", "3d character", "unity game", "unreal engine",
    "tiktok dance", "ugc creator", "field engineer", "driving license",
    "تصميم شعار", "مونتاج فيديو", "تعليق صوتي", "فوتوشوب", "حضور ميداني",
    "عمل مكتبي حضوري", "توصيل طلبات", "مبيعات ميدانية", "تصميم معماري",
    "ديكور داخلي", "مكالمات مبيعات",
    "full-time", "full time", "permanent position", "permanent role",
    "employee position", "employment opportunity", "annual salary",
    "monthly salary", "career opportunity", "staff position",
]



def quota_date(now=None):
    return datetime.fromtimestamp(time.time() if now is None else now, QUOTA_ZONE).date().isoformat()


def atomic_json(path, data):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def save_gemini_usage():
    atomic_json(GEMINI_USAGE_FILE, {"version": 2, "date": GEMINI_USAGE_DATE,
                "calls": GEMINI_CALLS_TODAY, "daily_limit": MAX_GEMINI_CALLS_PER_DAY,
                "models": MODEL_STATE})


def load_gemini_usage():
    global GEMINI_CALLS_TODAY, GEMINI_USAGE_DATE, MODEL_STATE
    GEMINI_USAGE_DATE = quota_date()
    GEMINI_CALLS_TODAY = 0
    MODEL_STATE = {}
    try:
        with open(GEMINI_USAGE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") != 2:
            # Old UTC ledger cannot establish per-model Pacific-day usage.
            # Reserve the entire local allowance for the migration day.
            GEMINI_CALLS_TODAY = MAX_GEMINI_CALLS_PER_DAY
            save_gemini_usage()
            return
        MODEL_STATE = data["models"]
        if not isinstance(MODEL_STATE, dict):
            raise ValueError("invalid model ledger")
        if data["date"] == GEMINI_USAGE_DATE:
            GEMINI_CALLS_TODAY = int(data["calls"])
        else:
            for state in MODEL_STATE.values():
                state["calls"] = 0
        if GEMINI_CALLS_TODAY < 0:
            raise ValueError("invalid counter")
    except FileNotFoundError:
        pass
    except Exception:
        GEMINI_CALLS_TODAY = MAX_GEMINI_CALLS_PER_DAY
        MODEL_STATE = {}
        print("[GEMINI] Invalid usage ledger; fail closed.")


def model_available(name, now):
    if name not in VERIFIED_MODELS or name not in MODEL_LIMITS:
        return False
    if now < MODEL_STATE.get("_global", {}).get("until", 0):
        return False
    state = MODEL_STATE.get(name, {})
    rpm, rpd = MODEL_LIMITS[name]
    recent = [t for t in state.get("recent", []) if now - t < 60]
    return (state.get("calls", 0) < rpd and len(recent) < rpm
            and now >= state.get("until", 0)
            and (not recent or now - max(recent) >= 60 / rpm))


def record_gemini_call(name, now):
    global GEMINI_CALLS_TODAY, GEMINI_CALLS_THIS_RUN
    state = MODEL_STATE.setdefault(name, {})
    state["calls"] = state.get("calls", 0) + 1
    state["recent"] = [t for t in state.get("recent", []) if now - t < 60] + [now]
    GEMINI_CALLS_TODAY += 1
    GEMINI_CALLS_THIS_RUN += 1
    save_gemini_usage()


def load_pending():
    try:
        with open(PENDING_FILE, encoding="utf-8") as fh:
            records = json.load(fh)
        return {k: v for k, v in records.items()
                if time.time() - v["first_seen"] < PENDING_TTL}
    except FileNotFoundError:
        return {}
    except Exception:
        raise RuntimeError("Pending ledger unreadable; refusing to overwrite")


def save_pending(records):
    atomic_json(PENDING_FILE, records)


SOURCE_POLL_FILE = "source_poll_state.json"
SOURCE_POLL_INTERVALS = {
    "Mostaql": 15,
    "Khamsat": 15,
    "Nafezly": 15,
    "Reddit": 30,
    "Hacker News": 60,
    "RemoteOK": 60,
    "We Work Remotely": 60,
    "Himalayas": 1440,
    "Jobicy": 60,
}


def load_source_poll_state() -> dict:
    try:
        with open(SOURCE_POLL_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[SOURCES] Poll-state file unreadable; polling all sources: {exc}")
        return {}


SOURCE_HEALTH = {}
SOURCE_ERRORS = []


SOURCE_RETRY_SECONDS = 0


def poll_source(name: str, fetcher, state: dict) -> list:
    global SOURCE_RETRY_SECONDS
    SOURCE_ERRORS.clear()
    SOURCE_RETRY_SECONDS = 0
    interval = SOURCE_POLL_INTERVALS[name]
    now = datetime.now(timezone.utc)
    key = "_backoff_" + name
    record = state.get(key, {})
    if not isinstance(record, dict):
        record = {}
    try:
        if now < datetime.fromisoformat(record.get("until", "")):
            SOURCE_HEALTH[name] = {"status": "backoff", "count": 0}
            return []
    except (ValueError, TypeError):
        pass
    try:
        last = datetime.fromisoformat(str(state.get(name, "")).replace("Z", "+00:00"))
        if (now - last).total_seconds() < interval * 60:
            SOURCE_HEALTH[name] = {"status": "skipped_interval", "count": 0}
            return []
    except (TypeError, ValueError):
        pass
    try:
        jobs = fetcher() or []
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        jobs = []
    state[name] = now.isoformat()
    if SOURCE_ERRORS:
        failures = min(10, int(record.get("failures", 0)) + 1)
        delay = max(interval * 60, min(86400, 900 * 2 ** failures), SOURCE_RETRY_SECONDS)
        if any(e in ("HTTP 403", "HTTP 202") for e in SOURCE_ERRORS):
            delay = max(delay, 86400)
        state[key] = {"failures": failures, "until": (now + timedelta(seconds=delay)).isoformat()}
    else:
        state.pop(key, None)
    status = ("partial" if jobs else "degraded") if SOURCE_ERRORS else ("ok" if jobs else "empty")
    SOURCE_HEALTH[name] = {"status": status, "count": len(jobs), "errors": list(SOURCE_ERRORS)}
    return jobs


def public_json(url, params=None):
    global SOURCE_RETRY_SECONDS
    response = requests.get(url, params=params, timeout=10,
                            headers={"User-Agent": "AHJ-Freelance-Sniper/2.0"})
    if response.status_code != 200:
        SOURCE_ERRORS.append(f"HTTP {response.status_code}")
        hint = response.headers.get("Retry-After")
        if hint:
            try:
                delay = float(hint)
            except ValueError:
                try:
                    delay = (parsedate_to_datetime(hint) - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError):
                    delay = 0
            SOURCE_RETRY_SECONDS = max(SOURCE_RETRY_SECONDS, min(604800, max(0, delay)))
        return None
    return response.json()


def fetch_jobicy_jobs():
    data = public_json("https://jobicy.com/api/jobs", {"count": 50, "type": "contract"})
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        if not SOURCE_ERRORS:
            SOURCE_ERRORS.append("invalid_schema")
        return []
    jobs = []
    for row in data["jobs"]:
        if not isinstance(row, dict):
            continue
        types = row.get("jobType", [])
        if isinstance(types, str):
            types = [types]
        if not isinstance(types, list) or not any(str(t).lower() in ("contract", "freelance") for t in types):
            continue
        url = str(row.get("url", ""))
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "jobicy.com" or not row.get("id"):
            continue
        title = clean_html_text(str(row.get("jobTitle") or ""))
        desc = clean_html_text(str(row.get("jobDescription") or ""))
        if not title or not desc:
            continue
        jobs.append({"id": "jobicy-" + str(row["id"]), "platform": "Jobicy",
                     "priority_tier": 3, "title": title, "url": url,
                     "description": "Location: " + str(row.get("jobGeo") or "Unknown") + "\n" + desc,
                     "budget": "Contract; verify compensation on Jobicy", "lang": "en"})
    return jobs


def fetch_hn_official_jobs():
    base = "https://hacker-news.firebaseio.com/v0/"
    profile = public_json(base + "user/whoishiring.json")
    if not isinstance(profile, dict):
        return []
    thread = None
    for item_id in profile.get("submitted", [])[:12]:
        if not has_time_budget(25):
            SOURCE_ERRORS.append("runtime_budget")
            break
        item = public_json(base + f"item/{item_id}.json")
        if SOURCE_ERRORS:
            break
        if isinstance(item, dict) and item.get("by") == "whoishiring" and not item.get("dead") and not item.get("deleted") and "seeking freelancer" in str(item.get("title", "")).lower():
            thread = item
            break
    if not thread:
        if not SOURCE_ERRORS:
            SOURCE_ERRORS.append("thread_not_found")
        return []
    if time.time() - thread.get("time", 0) > 35 * 86400:
        SOURCE_ERRORS.append("stale_thread")
        return []
    jobs = []
    for item_id in thread.get("kids", [])[:60]:
        if not has_time_budget(25):
            SOURCE_ERRORS.append("runtime_budget")
            break
        item = public_json(base + f"item/{item_id}.json")
        if SOURCE_ERRORS:
            break
        if not isinstance(item, dict) or item.get("dead") or item.get("deleted") or item.get("parent") != thread.get("id"):
            continue
        desc = clean_html_text(str(item.get("text") or ""))
        if not re.match(r"^SEEKING FREELANCER\b", desc, re.I):
            continue
        desc = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[contact removed]", desc)
        jobs.append({"id": "hn-official-" + str(item_id), "platform": "Hacker News",
                     "priority_tier": 2, "title": desc[:120],
                     "url": f"https://news.ycombinator.com/item?id={item_id}",
                     "description": desc, "budget": "Freelance; see original post", "lang": "en"})
    return jobs


def save_source_poll_state(state: dict) -> None:
    with open(SOURCE_POLL_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)



def time_remaining() -> float:
    return MAX_RUNTIME_SECONDS - (time.monotonic() - START_MONO)


def has_time_budget(min_seconds: float = 25.0) -> bool:
    rem = time_remaining()
    if rem < min_seconds:
        print(f"[GUARD] Runtime budget low ({rem:.1f}s left). Stopping gracefully.")
        return False
    return True


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def short_hash(value: str) -> str:
    return hashlib.md5(value.encode("utf-8", errors="ignore")).hexdigest()[:12]


# ==============================================================================
# 4. Persistence (seen_jobs.json with Rolling Cap of 1,500 IDs)
# ==============================================================================
def load_seen_ids() -> list:
    if not os.path.exists(SEEN_FILE):
        return []
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            raw_list = data.get("seen")
            if not isinstance(raw_list, list):
                raw_list = data.get("seen_ids", [])
            return [str(x) for x in raw_list if x]
        if isinstance(data, list):
            return [str(x) for x in data if x]
        return []
    except Exception as exc:
        print(f"[STATE] Could not read {SEEN_FILE}: {exc}")
        return []


def save_seen_ids(seen_list: list) -> None:
    deduped = list(dict.fromkeys(str(x) for x in seen_list if x))
    trimmed = deduped[-MAX_SEEN_CAP:]
    payload = {
        "seen": trimmed,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"[STATE] Persisted {len(trimmed)} IDs to {SEEN_FILE} (cap={MAX_SEEN_CAP}).")


# ==============================================================================
# 5. Dynamic Model Discovery & Tiered Gemini Caller
# ==============================================================================
def discover_models(client):
    VERIFIED_MODELS.clear()
    try:
        for model in client.models.list():
            name = (getattr(model, "name", "") or "").removeprefix("models/")
            actions = (getattr(model, "supported_actions", None)
                       or getattr(model, "supported_generation_methods", None) or [])
            if name in MODEL_LIMITS and any(str(x).lower() == "generatecontent" for x in actions):
                VERIFIED_MODELS.add(name)
    except Exception as exc:
        print(f"[GEMINI] Discovery failed: {type(exc).__name__}")
        VERIFIED_MODELS.clear()
    return ([n for n in LIGHT_PRIORITY if n in VERIFIED_MODELS],
            [n for n in HEAVY_PRIORITY if n in VERIFIED_MODELS])


def extract_json_robust(raw_text: str):
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def call_gemini_json(client, models, tier_label, prompt):
    if not models:
        return None, None
    for name in models:
        now = time.time()
        # Stop at a day boundary; next run reloads the ledger.
        if quota_date(now) != GEMINI_USAGE_DATE:
            return None, None
        if (not has_time_budget(30) or GEMINI_CALLS_THIS_RUN >= MAX_GEMINI_CALLS_PER_RUN
                or GEMINI_CALLS_TODAY >= MAX_GEMINI_CALLS_PER_DAY):
            return None, None
        if not model_available(name, now):
            continue
        # Reserve and persist before network use; failed attempts count too.
        record_gemini_call(name, now)
        try:
            response = client.models.generate_content(model=name, contents=prompt)
            parsed = extract_json_robust(getattr(response, "text", "") or "")
            if parsed is not None:
                print(f"[GEMINI] OK {tier_label}: {name}")
                return parsed, name
            print(f"[GEMINI] Invalid JSON: {name}")
            return None, None
        except Exception as exc:
            code = getattr(exc, "code", None)
            status = str(getattr(exc, "status", "")).upper()
            err = str(exc).lower()
            delay = 900
            if code == 404 or "not found" in err or "404" in err:
                delay = 86400
            elif code == 429 or "429" in err or "resource_exhausted" in err or "quota" in err:
                # Unknown quota scope: do not fan out to other models this run.
                delay = 3600
                if "perday" in err or "per day" in err or "daily" in err:
                    tomorrow = datetime.fromtimestamp(now, QUOTA_ZONE).date() + timedelta(days=1)
                    delay = max(delay, datetime.combine(tomorrow, datetime.min.time(), QUOTA_ZONE).timestamp() - now)
                MODEL_STATE[name]["until"] = now + delay
                MODEL_STATE["_global"] = {"until": now + delay}
                save_gemini_usage()
                print(f"[GEMINI] {name}: quota/rate limit; cooldown {int(delay)}s")
                return None, None
            elif code in (401, 403) or "permission_denied" in err:
                delay = 86400
                MODEL_STATE[name]["until"] = now + delay
                MODEL_STATE["_global"] = {"until": now + delay}
                save_gemini_usage()
                print(f"[GEMINI] {name}: authorization failure")
                return None, None
            MODEL_STATE[name]["until"] = now + delay
            save_gemini_usage()
            print(f"[GEMINI] {name}: {type(exc).__name__}, code={code if isinstance(code, int) else 'unknown'}; cooldown {delay}s")
    return None, None


# ==============================================================================
# 6. ALL 7 FREE JOB SOURCES (3 Priority Tiers — Isolated try/except + Timeouts)
# ==============================================================================
def fetch_mostaql_jobs() -> list:
    """Tier 1: Scrape Mostaql across development, data-science, business, engineering."""
    print("[TIER 1] Fetching Mostaql (مستقل) across 4 categories...")
    urls = [
        "https://mostaql.com/projects?category=development",
        "https://mostaql.com/projects?category=data-science",
        "https://mostaql.com/projects?category=business",
        "https://mostaql.com/projects?category=engineering-architecture",
    ]
    found = {}

    for url in urls:
        if not has_time_budget(45.0):
            SOURCE_ERRORS.append("runtime_budget")
            break
        try:
            resp = cffi_requests.get(
                url,
                impersonate="chrome",
                headers={"Accept-Language": "ar,en;q=0.8"},
                timeout=16,
            )
            body_low = resp.text.lower()
            if resp.status_code != 200 or "just a moment" in body_low or "cf-browser-verification" in body_low:
                SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
                print(f"[TIER 1] Mostaql Cloudflare/HTTP {resp.status_code} on {url}; skipping gracefully.")
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            rows = soup.select("tr.project-row") or soup.select(".project-row, article")

            for row in rows[:15]:
                anchor = row.select_one("h2 a[href*='/project/'], a[href*='/project/']")
                if not anchor:
                    continue
                href = (anchor.get("href") or "").strip()
                if href.startswith("/"):
                    href = "https://mostaql.com" + href
                title = anchor.get_text(" ", strip=True)
                if not title or not href:
                    continue

                id_match = re.search(r"/project/(\d+)", href)
                jid = f"mq_{id_match.group(1)}" if id_match else f"mq_{short_hash(href)}"
                if jid in found:
                    continue

                brief = row.select_one("p.project__brief, .project__brief, p")
                desc = brief.get_text(" ", strip=True) if brief else title

                budget_el = row.select_one("[data-type='budget'], .budget, span[dir='ltr']")
                budget = budget_el.get_text(" ", strip=True) if budget_el else "غير محددة (مستقل)"

                found[jid] = {
                    "id": jid,
                    "platform": "مستقل (Mostaql)",
                    "priority_tier": 1,
                    "title": title,
                    "url": href,
                    "description": desc[:2200],
                    "budget": budget,
                    "lang": "ar",
                }
        except Exception as exc:
            SOURCE_ERRORS.append(type(exc).__name__)
            print(f"[TIER 1] Mostaql error on {url}: {exc}")

    jobs = list(found.values())
    print(f"[TIER 1] Mostaql collected {len(jobs)} unique projects.")
    return jobs


def fetch_khamsat_requests() -> list:
    """Tier 1: Scrape latest buyer requests from Khamsat community requests."""
    print("[TIER 1] Fetching Khamsat Requests (طلبات خمسات)...")
    url = "https://khamsat.com/community/requests"
    found = {}
    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            headers={"Accept-Language": "ar,en;q=0.8"},
            timeout=16,
        )
        body_low = resp.text.lower()
        if resp.status_code != 200 or "just a moment" in body_low or "cf-browser-verification" in body_low:
            SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
            print(f"[TIER 1] Khamsat blocked/HTTP {resp.status_code}; skipping gracefully.")
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select("tr.forum_post, .forum_post, tbody tr, article")

        for row in rows[:25]:
            anchor = row.select_one("h3 a[href*='/community/requests/'], a[href*='/community/requests/']")
            if not anchor:
                continue
            href = (anchor.get("href") or "").strip()
            if href.startswith("/"):
                href = "https://khamsat.com" + href
            title = anchor.get_text(" ", strip=True)
            if not title or not href:
                continue

            id_match = re.search(r"/requests/(\d+)", href)
            jid = f"kh_{id_match.group(1)}" if id_match else f"kh_{short_hash(href)}"
            if jid in found:
                continue

            snippet_el = row.select_one("p, .details, .post_content")
            snippet = snippet_el.get_text(" ", strip=True) if snippet_el else title

            found[jid] = {
                "id": jid,
                "platform": "خمسات (Khamsat Requests)",
                "priority_tier": 1,
                "title": title,
                "url": href,
                "description": snippet[:2200],
                "budget": "طلب مشتري (خمسات)",
                "lang": "ar",
            }
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        print(f"[TIER 1] Khamsat error: {exc}")

    jobs = list(found.values())
    print(f"[TIER 1] Khamsat collected {len(jobs)} buyer requests.")
    return jobs


def fetch_nafezly_jobs() -> list:
    """Tier 1: Scrape latest open projects from Nafezly."""
    print("[TIER 1] Fetching Nafezly (نفّذلي) open projects...")
    url = "https://nafezly.com/projects"
    found = {}
    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            headers={"Accept-Language": "ar,en;q=0.8"},
            timeout=16,
        )
        body_low = resp.text.lower()
        if resp.status_code != 200 or "just a moment" in body_low or "cf-browser-verification" in body_low:
            SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
            print(f"[TIER 1] Nafezly blocked/HTTP {resp.status_code}; skipping gracefully.")
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select(".project-box, .project-card, article, div[class*='project']")
        if not cards:
            cards = soup.select("a[href*='/project/']")

        for card in cards[:30]:
            anchor = card if card.name == "a" else card.select_one("a[href*='/project/']")
            if not anchor:
                continue
            href = (anchor.get("href") or "").strip()
            if not href or "/projects" in href and "/project/" not in href:
                continue
            if href.startswith("/"):
                href = "https://nafezly.com" + href
            title = anchor.get_text(" ", strip=True)
            if not title or len(title) < 6:
                continue

            id_match = re.search(r"/project/(\d+)", href)
            jid = f"nz_{id_match.group(1)}" if id_match else f"nz_{short_hash(href)}"
            if jid in found:
                continue

            card_text = card.get_text(" ", strip=True)
            budget_match = re.search(r"(\$\s?\d[\d,]*(?:\s?-\s?\$?\d[\d,]*)?|\d[\d,]*\s?(?:دولار|ريال|\$))", card_text)
            budget = budget_match.group(1) if budget_match else "غير محددة (نفّذلي)"

            desc_el = card.select_one("p, .description, .project-description") if card.name != "a" else None
            desc = desc_el.get_text(" ", strip=True) if desc_el else card_text

            found[jid] = {
                "id": jid,
                "platform": "نفّذلي (Nafezly)",
                "priority_tier": 1,
                "title": title[:200],
                "url": href,
                "description": desc[:2200],
                "budget": budget,
                "lang": "ar",
            }
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        print(f"[TIER 1] Nafezly error: {exc}")

    jobs = list(found.values())
    print(f"[TIER 1] Nafezly collected {len(jobs)} open projects.")
    return jobs


def fetch_reddit_jobs() -> list:
    """Tier 2: Poll 5 Reddit RSS feeds for direct client hiring/task posts."""
    print("[TIER 2] Fetching Reddit RSS (5 subreddits)...")
    feeds = [
        ("r/forhire", "https://www.reddit.com/r/forhire/new.rss?limit=20", True),
        ("r/hiring", "https://www.reddit.com/r/hiring/new.rss?limit=20", True),
        ("r/freelance_forhire", "https://www.reddit.com/r/freelance_forhire/new.rss?limit=20", True),
        ("r/slavelabour", "https://www.reddit.com/r/slavelabour/new.rss?limit=20", True),
        ("r/excel", "https://www.reddit.com/r/excel/new.rss?limit=15", False),
    ]
    headers = {"User-Agent": "python:ai-freelance-sniper-v3:1.0 (automated RSS monitor)"}
    found = {}

    for sub, feed_url, require_tag in feeds:
        if not has_time_budget(40.0):
            SOURCE_ERRORS.append("runtime_budget")
            break
        try:
            resp = requests.get(feed_url, headers=headers, timeout=15)
            if resp.status_code != 200:
                SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
                print(f"[TIER 2] Reddit {sub} HTTP {resp.status_code}; skipping.")
                continue
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:20]:
                title = (entry.get("title") or "").strip()
                low_title = title.lower()
                if "[for hire]" in low_title or "[offer]" in low_title:
                    continue
                if require_tag and not any(t in low_title for t in ("[hiring]", "[task]", "hiring")):
                    continue

                link = (entry.get("link") or "").strip()
                raw_id = entry.get("id") or link or title
                jid = f"rd_{short_hash(raw_id)}"
                if jid in found:
                    continue

                summary = clean_html_text(entry.get("summary") or "")
                budget_match = re.search(
                    r"(\$\s?\d[\d,]*(?:\s?[-–]\s?\$?\d[\d,]*)?(?:\s?/hr|\s?/hour)?)",
                    f"{title} {summary}",
                    re.IGNORECASE,
                )
                budget = budget_match.group(1) if budget_match else "مذكورة بالمنشور"

                found[jid] = {
                    "id": jid,
                    "platform": f"Reddit ({sub})",
                    "priority_tier": 2,
                    "title": title,
                    "url": link,
                    "description": (summary or title)[:2200],
                    "budget": budget,
                    "lang": "en",
                }
        except Exception as exc:
            SOURCE_ERRORS.append(type(exc).__name__)
            print(f"[TIER 2] Reddit {sub} warning: {exc}")

    jobs = list(found.values())
    print(f"[TIER 2] Reddit collected {len(jobs)} direct posts.")
    return jobs


def fetch_hn_jobs() -> list:
    """Tier 2: Poll Hacker News Freelance / Contract RSS."""
    print("[TIER 2] Fetching Hacker News Freelance RSS...")
    url = "https://hnrss.org/whoishiring/jobs?q=freelance+OR+contract+OR+python+OR+automation"
    headers = {"User-Agent": "python:ai-freelance-sniper-v3:1.0"}
    found = {}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
            print(f"[TIER 2] HN RSS HTTP {resp.status_code}; skipping.")
            return []
        parsed = feedparser.parse(resp.content)
        for entry in parsed.entries[:20]:
            title = (entry.get("title") or "").strip()
            link = (entry.get("link") or "").strip()
            raw_id = entry.get("id") or link or title
            jid = f"hn_{short_hash(raw_id)}"
            if jid in found:
                continue
            summary = clean_html_text(entry.get("summary") or "")
            found[jid] = {
                "id": jid,
                "platform": "Hacker News (Who's Hiring)",
                "priority_tier": 2,
                "title": title or summary[:110],
                "url": link,
                "description": (summary or title)[:2200],
                "budget": "عقد / حر (HN)",
                "lang": "en",
            }
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        print(f"[TIER 2] HN RSS warning: {exc}")

    jobs = list(found.values())
    print(f"[TIER 2] Hacker News collected {len(jobs)} items.")
    return jobs


def fetch_remoteok_jobs() -> list:
    """Tier 3: Fetch RemoteOK JSON API and pre-filter locally for automation/data/contract."""
    print("[TIER 3] Fetching RemoteOK API...")
    url = "https://remoteok.com/api"
    headers = {"User-Agent": "python:ai-freelance-sniper-v3:1.0 (RemoteOK monitor)"}
    found = {}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
            print(f"[TIER 3] RemoteOK HTTP {resp.status_code}; skipping.")
            return []
        items = resp.json()
        if not isinstance(items, list) or len(items) <= 1:
            return []

        for item in items[1:45]:
            if not isinstance(item, dict):
                continue
            rid = item.get("id") or item.get("slug")
            if not rid:
                continue
            title = (item.get("position") or "").strip()
            company = (item.get("company") or "").strip()
            tags = " ".join(str(t) for t in (item.get("tags") or []))
            desc = clean_html_text(item.get("description") or "")
            blob = f"{title} {tags} {desc}".lower()

            if not any(k in blob for k in REMOTE_CONTRACT_KEYWORDS):
                continue

            jid = f"rok_{rid}"
            link = (item.get("url") or item.get("apply_url") or f"https://remoteok.com/remote-jobs/{rid}").strip()
            sal_min = item.get("salary_min")
            sal_max = item.get("salary_max")
            if sal_min and sal_max:
                budget = f"${sal_min:,}-${sal_max:,}"
            elif sal_min:
                budget = f"${sal_min:,}+"
            else:
                budget = "عن بُعد (RemoteOK)"

            found[jid] = {
                "id": jid,
                "platform": "RemoteOK",
                "priority_tier": 3,
                "title": f"{title} — {company}" if company else title,
                "url": link,
                "description": f"Tags: {tags}\n{desc}"[:2200],
                "budget": budget,
                "lang": "en",
            }
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        print(f"[TIER 3] RemoteOK warning: {exc}")

    jobs = list(found.values())
    print(f"[TIER 3] RemoteOK collected {len(jobs)} matching listings.")
    return jobs



def fetch_himalayas_contract_jobs() -> list:
    """Tier 3: Free public RSS; keep only clearly contract/freelance/part-time roles."""
    print("[TIER 3] Fetching Himalayas public RSS (contract/freelance filter)...")
    url = "https://himalayas.app/jobs/rss"
    headers = {"User-Agent": "AI-Freelance-Sniper/1.0 (public RSS monitor)"}
    contract_terms = ("freelance", "contract", "contractor", "part-time", "part time", "project-based")
    found = {}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
            print(f"[TIER 3] Himalayas RSS HTTP {resp.status_code}; skipping.")
            return []
        parsed = feedparser.parse(resp.content)
        for entry in parsed.entries[:100]:
            title = (entry.get("title") or "").strip()
            summary = clean_html_text(entry.get("summary") or entry.get("content", [{}])[0].get("value", ""))
            blob = f"{title} {summary}".lower()
            if not any(term in blob for term in contract_terms):
                continue
            if not any(k in blob for k in REMOTE_CONTRACT_KEYWORDS):
                continue
            link = (entry.get("link") or entry.get("id") or "").strip()
            if not link:
                continue
            raw_id = entry.get("id") or link
            jid = f"him_{short_hash(raw_id)}"
            found[jid] = {
                "id": jid,
                "platform": "Himalayas (contract/freelance RSS)",
                "priority_tier": 3,
                "title": title,
                "url": link,
                "description": (summary or title)[:2200],
                "budget": "Remote contract (budget not listed)",
                "lang": "en",
            }
    except Exception as exc:
        SOURCE_ERRORS.append(type(exc).__name__)
        print(f"[TIER 3] Himalayas RSS warning: {exc}")
    jobs = list(found.values())
    print(f"[TIER 3] Himalayas collected {len(jobs)} contract-like listings.")
    return jobs



def fetch_wwr_jobs() -> list:
    """Tier 3: Fetch We Work Remotely Programming & Data RSS feeds."""
    print("[TIER 3] Fetching We Work Remotely RSS (Programming & Data)...")
    feeds = [
        ("WWR Programming", "https://weworkremotely.com/categories/remote-programming-jobs.rss"),
        ("WWR Data", "https://weworkremotely.com/categories/remote-data-jobs.rss"),
    ]
    headers = {"User-Agent": "python:ai-freelance-sniper-v3:1.0"}
    found = {}

    for label, feed_url in feeds:
        if not has_time_budget(40.0):
            SOURCE_ERRORS.append("runtime_budget")
            break
        try:
            resp = requests.get(feed_url, headers=headers, timeout=15)
            if resp.status_code != 200:
                SOURCE_ERRORS.append(f"HTTP {resp.status_code}")
                print(f"[TIER 3] {label} HTTP {resp.status_code}; skipping.")
                continue
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:20]:
                title = (entry.get("title") or "").strip()
                summary = clean_html_text(entry.get("summary") or "")
                blob = f"{title} {summary}".lower()
                if not any(k in blob for k in REMOTE_CONTRACT_KEYWORDS):
                    continue

                link = (entry.get("link") or "").strip()
                raw_id = entry.get("id") or link or title
                jid = f"wwr_{short_hash(raw_id)}"
                if jid in found:
                    continue

                found[jid] = {
                    "id": jid,
                    "platform": f"We Work Remotely ({label})",
                    "priority_tier": 3,
                    "title": title,
                    "url": link,
                    "description": (summary or title)[:2200],
                    "budget": "عن بُعد (WWR)",
                    "lang": "en",
                }
        except Exception as exc:
            SOURCE_ERRORS.append(type(exc).__name__)
            print(f"[TIER 3] {label} warning: {exc}")

    jobs = list(found.values())
    print(f"[TIER 3] We Work Remotely collected {len(jobs)} matching listings.")
    return jobs


# ==============================================================================
# 7. Zero-Cost Local Pre-Filter & Priority Sorting
# ==============================================================================
def prefilter_jobs(jobs: list, seen_set: set, diagnostics=None) -> tuple:
    candidates = []
    rejected_ids = []
    counts = {"raw": len(jobs), "seen": 0, "duplicate_in_run": 0,
              "excluded": 0, "not_project": 0, "no_niche": 0,
              "deferred": 0, "selected": 0}
    current_ids = set()
    project_board_markers = ("mostaql", "khamsat", "nafezly", "reddit")
    project_pattern = re.compile(
        r"\b(?:freelance|freelancer|project[- ]based|fixed[- ]price|one[- ]off|gig|"
        r"small project|single project|contract|contractor|temporary|short[- ]term)\b"
    )
    for job in jobs:
        jid = job["id"]
        if jid in current_ids:
            counts["duplicate_in_run"] += 1
            continue
        current_ids.add(jid)
        if not TEST_MODE and jid in seen_set:
            counts["seen"] += 1
            continue
        blob = f"{job['title']} {job['description']}".lower()
        metadata = f"{blob} {job.get('budget', '')}".lower()
        platform = str(job.get("platform", "")).lower()
        if any(bad in metadata for bad in EXCLUDE_KEYWORDS) or re.search(r"\bpart[- ]time\b", metadata):
            counts["excluded"] += 1
            rejected_ids.append(jid)
            continue
        if not any(marker in platform for marker in project_board_markers):
            if not project_pattern.search(metadata):
                counts["not_project"] += 1
                rejected_ids.append(jid)
                continue
        hits = sum(1 for kw in STRONG_NICHE_KEYWORDS if kw in blob)
        if hits < 1:
            counts["no_niche"] += 1
            rejected_ids.append(jid)
            continue
        enriched = dict(job)
        enriched["keyword_hits"] = hits
        candidates.append(enriched)
    candidates.sort(key=lambda j: (j["priority_tier"], -j["keyword_hits"]))
    selected = candidates[:3 if TEST_MODE else MAX_BATCH_SIZE]
    counts["selected"] = len(selected)
    counts["deferred"] = len(candidates) - len(selected)
    if diagnostics is not None:
        diagnostics.update(counts)
    return selected, ([] if TEST_MODE else rejected_ids)


# ==============================================================================
# 8. Two-Stage AI Funnel (100% AI-Solvable Scoring -> Proposal + Solver Prompt)
# ==============================================================================
def batch_score_jobs(client: genai.Client, light_models: list, candidates: list) -> dict:
    compact = [{"id": j["id"], "platform": j["platform"], "title": j["title"],
                "budget": j["budget"], "description": j["description"]} for j in candidates]
    prompt = f"""You are a strict gatekeeper for a freelancer who will personally deliver finished work to paying clients.

ACCEPT ONLY a clearly scoped one-off digital project that Gemini can complete NOW using ONLY information in the listing.
Every required input, schema, sample, URL, business rule and acceptance criterion must already be present.
Reject if it needs client files/data/credentials, private accounts, paid tools, deployment, live system access, external human work, meetings, clarification, ongoing support, or binary design deliverables.
Reject vague tasks, employee roles, full-time/part-time jobs, retainers, massive systems, and anything where a starting template is not the complete requested result.
If ANY doubt or missing requirement exists, reject. Never infer missing details.

Score 10 and eligible=true ONLY if ALL conditions are demonstrably met. Otherwise score 1-9 and eligible=false.
Return one object for EVERY input job in a JSON array, and ONLY JSON:
[
 {{"id":"exact id","score":10,"eligible":true,"all_inputs_present":true,
  "one_off_project":true,"deliverable_can_be_created_now":true,
  "external_dependencies":false,"blockers":[],"language":"ar or en",
  "reason":"Concise Arabic reason"}}
]
For rejected jobs, eligible=false and list concrete blockers.
Jobs:
{json.dumps(compact, ensure_ascii=False)}
"""
    parsed, used_model = call_gemini_json(client, light_models, "STRICT-ELIGIBILITY", prompt)
    scores = {}
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if str(item["id"]) not in {str(j["id"]) for j in candidates}:
                continue
            if type(item.get("eligible")) is not bool or any(type(item.get(k)) is not bool for k in ("all_inputs_present", "one_off_project", "deliverable_can_be_created_now", "external_dependencies")) or not isinstance(item.get("blockers"), list):
                continue
            try:
                score = int(item.get("score", 0))
            except (TypeError, ValueError):
                score = 0
            eligible = (item.get("eligible") is True and item.get("all_inputs_present") is True
                        and item.get("one_off_project") is True
                        and item.get("deliverable_can_be_created_now") is True
                        and item.get("external_dependencies") is False
                        and item.get("blockers") == [] and score == 10)
            scores[str(item["id"])] = {
                "score": 10 if eligible else min(9, max(1, score)),
                "eligible": eligible,
                "language": str(item.get("language", "en")).lower(),
                "reason": str(item.get("reason", "لم يجتز شروط التسليم الكامل")).strip(),
                "blockers": item.get("blockers", []),
                "model": used_model or "unknown",
            }
    return scores


ALLOWED_DELIVERABLE_EXTENSIONS = {
    ".py", ".sql", ".md", ".txt", ".json", ".csv", ".html", ".css",
    ".js", ".ts", ".xml", ".yaml", ".yml", ".bas", ".vba", ".dax",
    ".ps1", ".sh", ".r", ".ipynb",
}
PLACEHOLDER_PATTERN = re.compile(
    r"(?i)(TODO|TBD|FIXME|YOUR_API_KEY|INSERT_YOUR|REPLACE_ME|<your_[^>]+>|\[CLIENT TO PROVIDE\])"
)


def build_deliverable_zip(files: list, readme: str, qa_checks: list) -> tuple:
    if not isinstance(files, list) or not 1 <= len(files) <= 8:
        return None, "Invalid deliverable file count"
    total = 0
    normalized = []
    for item in files:
        if not isinstance(item, dict):
            return None, "Invalid file record"
        filename = str(item.get("filename", "")).strip()
        content = item.get("content")
        if (not filename or filename != os.path.basename(filename)
                or filename in {".", ".."} or "/" in filename or "\\" in filename):
            return None, "Unsafe filename"
        ext = os.path.splitext(filename)[1].lower()
        if ext not in ALLOWED_DELIVERABLE_EXTENSIONS:
            return None, f"Unsupported extension: {ext}"
        if not isinstance(content, str) or not content.strip():
            return None, f"Empty file: {filename}"
        encoded = content.encode("utf-8")
        total += len(encoded)
        if len(encoded) > 80000 or total > 180000:
            return None, "Deliverable exceeds size limit"
        if PLACEHOLDER_PATTERN.search(content):
            return None, f"Placeholder detected in {filename}"
        if ext == ".py":
            try:
                ast.parse(content)
            except SyntaxError as exc:
                return None, f"Python syntax error in {filename}: {exc}"
        if ext == ".json":
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON in {filename}: {exc}"
        normalized.append((filename, content))
    if any(name.lower() in {"readme.md", "quality_checks.md"} for name, _ in normalized):
        return None, "Reserved package filename"
    if len({name.lower() for name, _ in normalized}) != len(normalized):
        return None, "Duplicate filenames"
    if not isinstance(readme, str) or len(readme.strip()) < 80:
        return None, "Incomplete README"
    if PLACEHOLDER_PATTERN.search(readme):
        return None, "Placeholder detected in README"
    if not isinstance(qa_checks, list) or len(qa_checks) < 2:
        return None, "Insufficient QA checklist"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", readme)
        for filename, content in normalized:
            archive.writestr(filename, content)
        archive.writestr("QUALITY_CHECKS.md", "# QA checklist\n\nThese are suggested checks, not proof of execution. A human must run and verify the deliverable before client handoff.\n\n" + "\n".join(
            f"- {str(check).strip()}" for check in qa_checks if str(check).strip()
        ))
    return buffer.getvalue(), None


def generate_complete_package(client: genai.Client, heavy_models: list, job: dict, score_info: dict):
    lang = score_info.get("language") or job.get("lang") or "en"
    lang_rule = (
        "Write the proposal in natural, concise business Arabic."
        if lang.startswith("ar")
        else "Write the proposal in natural, concise business English."
    )
    prompt = f"""Create the actual complete client deliverable NOW. Do not create a plan or a prompt for another AI.

The job has passed a strict gate: it is a one-off digital project, all required inputs are present in the listing, and Gemini should be able to complete it without client follow-up or external access.

JOB:
Platform: {job['platform']}
Title: {job['title']}
Budget: {job['budget']}
Full description:
{job['description']}

Return ONLY valid JSON with this schema:
{{
  "proposal": "A concise, truthful proposal of 3-5 sentences. Do not claim credentials or past experience not supplied.",
  "readme": "A complete client-facing README with purpose, files, prerequisites, exact setup and usage instructions, and limitations. No placeholders.",
  "deliverable_files": [
    {{"filename": "solution.py", "content": "FULL COMPLETE FILE CONTENT"}}
  ],
  "qa_checks": ["Specific checks actually performed on the generated content"],
  "estimated_delivery": "realistic short estimate",
  "limitations": []
}}

DELIVERABLE RULES:
- Generate every file needed to satisfy the posted requirements, not a skeleton, sample, outline, pseudocode, tutorial, or starter template.
- No TODO/TBD/FIXME, no placeholder credentials, no fake sample results, no invented access, and no hidden dependency on missing client files.
- Include robust error handling and exact run instructions where relevant.
- If the post asks for data analysis, only use data actually supplied in the post; if data is missing, refuse by returning an empty deliverable_files array and explain why.
- Keep files text-based and self-contained. List all third-party packages and exact installation commands in README.
- QA checks must be truthful; do not claim code was executed unless it was actually executed. State static checks separately.
- If the requested work cannot genuinely be completed from the post alone, return empty deliverable_files and explain why in limitations.
- {lang_rule}
"""
    parsed, used_model = call_gemini_json(client, heavy_models, "COMPLETE-DELIVERABLE", prompt)
    if not isinstance(parsed, dict) or not parsed.get("proposal"):
        return None
    zip_bytes, error = build_deliverable_zip(
        parsed.get("deliverable_files"), parsed.get("readme", ""), parsed.get("qa_checks", [])
    )
    if error:
        print(f"[DELIVERABLE] Package rejected: {error}")
        return None
    limitations = parsed.get("limitations", [])
    if limitations:
        print(f"[DELIVERABLE] Model reported limitations: {limitations}")
        return None
    files = parsed.get("deliverable_files", [])
    return {
        "proposal": str(parsed["proposal"]).strip(),
        "readme": str(parsed["readme"]).strip(),
        "qa_checks": [str(x).strip() for x in parsed["qa_checks"]],
        "deliverable_files": files,
        "deliverable_zip": zip_bytes,
        "deliverable_filename": f"deliverable-{job['id']}.zip",
        "estimated_delivery": str(parsed.get("estimated_delivery", "Needs review")).strip(),
        "model": used_model or "unknown",
    }


# ==============================================================================
# 9. Discord Embed Delivery with Automatic Safe Chunking
# ==============================================================================
def chunk_string(text: str, limit: int = 1850) -> list:
    if len(text) <= limit:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def post_discord(webhook_url: str, payload: dict, attachment: tuple = None) -> bool:
    if not webhook_url:
        print("[DISCORD] Webhook URL missing.")
        return False
    for attempt in range(2):
        try:
            if attachment:
                filename, file_bytes = attachment
                resp = requests.post(
                    webhook_url,
                    data={"payload_json": json.dumps(payload, ensure_ascii=False)},
                    files={"files[0]": (filename, file_bytes, "application/zip")},
                    timeout=45,
                )
            else:
                resp = requests.post(webhook_url, json=payload, timeout=15)
            if resp.status_code in (200, 204):
                time.sleep(1.1)
                return True
            if resp.status_code == 429:
                wait_s = 2.5
                try:
                    wait_s = float(resp.json().get("retry_after", 2.0)) + 0.5
                except Exception:
                    pass
                print(f"[DISCORD] Rate limited (429); sleeping {wait_s:.1f}s...")
                time.sleep(wait_s)
                continue
            print(f"[DISCORD] HTTP {resp.status_code}")
            return False
        except Exception as exc:
            print(f"[DISCORD] Request error (attempt {attempt + 1}): {type(exc).__name__}")
            time.sleep(1.5)
    return False


def send_discord_alert(job: dict, score_info: dict, content_pack: dict) -> bool:
    score = score_info["score"]
    is_gold = score >= GOLD_SCORE_THRESHOLD
    webhook = (DISCORD_WEBHOOK_GOLD or DISCORD_WEBHOOK_NORMAL) if is_gold else (DISCORD_WEBHOOK_NORMAL or DISCORD_WEBHOOK_GOLD)
    color = 0xF59E0B if is_gold else 0x10B981
    tier_badge = TIER_BADGES.get(job["priority_tier"], "🎯 فرصة")
    title = f"{'🧪 [TEST] ' if TEST_MODE else ''}{tier_badge.split()[0]} ({score}/10) — {job['title']}"[:250]
    proposal = content_pack["proposal"][:1800]
    files = content_pack["deliverable_files"]
    qa = content_pack["qa_checks"]
    description = (
        f"**العرض الجاهز للعميل:**\n{proposal}\n\n"
        f"**ملف التسليم المرفق:** {content_pack['deliverable_filename']} "
        f"({len(files)} ملف/ملفات)\n"
        f"**فحوصات الجودة المسجلة:** {len(qa)}\n"
        "راجع الملفات واختبرها قبل إرسالها للعميل."
    )
    fields = [
        {"name": "مستوى الأولوية", "value": tier_badge[:1024], "inline": True},
        {"name": "المنصة", "value": str(job["platform"])[:1024], "inline": True},
        {"name": "الميزانية", "value": str(job["budget"])[:1024], "inline": True},
        {"name": "التقييم", "value": f"{score}/10 — قبول صارم فقط", "inline": True},
        {"name": "سبب القبول", "value": str(score_info.get("reason", ""))[:1024], "inline": False},
        {"name": "ملفات التسليم", "value": "\n".join(f"• {x['filename']}" for x in files)[:1024], "inline": False},
    ]
    embed = {
        "title": title,
        "url": job["url"],
        "description": description[:4096],
        "color": color,
        "fields": fields,
        "footer": {"text": f"Eligibility: strict 10/10 | Gemini: {content_pack.get('model')}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    sent = post_discord(
        webhook, {"embeds": [embed]},
        attachment=(content_pack["deliverable_filename"], content_pack["deliverable_zip"])
    )
    if sent:
        print(f"[DISCORD] Complete package delivered for {job['id']} -> {'GOLD' if is_gold else 'NORMAL'}.")
    return sent


def process_candidates(client, heavy_models: list, candidates: list, scores: dict, rejected_ids: list):
    """Only mark explicitly rejected tasks or complete packaged deliveries as seen."""
    completed_ids = list(rejected_ids)
    alerts_sent = 0
    for job in candidates:
        if not has_time_budget(45.0):
            break
        job_id = job["id"]
        info = scores.get(job_id)
        if not info:
            print(f"[EVAL] No complete eligibility result for {job_id}; retry later.")
            continue
        if info.get("eligible") is False or info.get("score", 0) < MIN_SCORE_TO_SEND:
            completed_ids.append(job_id)
            continue
        if not (info.get("eligible") is True and info.get("score") == 10):
            print(f"[EVAL] {job_id} did not satisfy every strict gate; retry later.")
            continue
        if alerts_sent >= MAX_ALERTS_PER_RUN:
            print(f"[GUARD] Alert cap ({MAX_ALERTS_PER_RUN}); remaining jobs stay eligible.")
            break
        pack = generate_complete_package(client, heavy_models, job, info)
        if not pack:
            print(f"[DELIVERABLE] No validated complete package for {job_id}; retry later.")
            continue
        if send_discord_alert(job, info, pack):
            alerts_sent += 1
            completed_ids.append(job_id)
        else:
            print(f"[DISCORD] Package attachment failed for {job_id}; retry later.")
    return completed_ids, alerts_sent


# ==============================================================================
# 10. Main Orchestrator
# ==============================================================================
def discord_smoke_test():
    data, error = build_deliverable_zip(
        [{"filename": "test.txt", "content": "AHJ synthetic test; no client data."}],
        "Synthetic transport check only. This archive contains no real client deliverable. Do not submit it.",
        ["Archive construction", "Transport verification"])
    if error:
        return False
    hook = DISCORD_WEBHOOK_GOLD or DISCORD_WEBHOOK_NORMAL
    return post_discord(hook, {"content": "[TEST] AHJ Discord ZIP transport check; not a real opportunity.",
                               "allowed_mentions": {"parse": []}},
                        ("ahj-discord-test.zip", data))


def main():
    mode_desc = "TEST_MODE=True (Manual Dispatch Only)" if TEST_MODE else "LIVE MODE (TEST_MODE=False enforced)"
    print("=" * 72)
    print(f"[START] AI Freelance Sniper (100% AI-Solvable Edition) | {mode_desc}")
    print(f"[EVENT] GITHUB_EVENT_NAME={GITHUB_EVENT_NAME or 'local'} | INPUT_TEST_MODE={INPUT_TEST_MODE}")
    print("=" * 72)

    if RUN_MODE == "model_check":
        if not GEMINI_API_KEY:
            sys.exit(1)
        light, heavy = discover_models(genai.Client(api_key=GEMINI_API_KEY))
        print("[MODEL_CHECK] " + json.dumps({"scoring": light, "generation": heavy}))
        if not light or not heavy:
            sys.exit(1)
        return
    if RUN_MODE == "discord_test":
        if not discord_smoke_test():
            sys.exit(1)
        return
    if RUN_MODE != "source_test" and not GEMINI_API_KEY:
        print("[ERROR] GEMINI_API_KEY secret is missing.")
        sys.exit(1)
    if RUN_MODE != "source_test" and not (DISCORD_WEBHOOK_GOLD or DISCORD_WEBHOOK_NORMAL):
        print("[ERROR] Discord webhook secrets are missing.")
        sys.exit(1)

    if RUN_MODE != "source_test":
        load_gemini_usage()
    print(f"[GEMINI] Daily usage: {GEMINI_CALLS_TODAY}/{MAX_GEMINI_CALLS_PER_DAY} calls (Pacific time).")
    seen_list = load_seen_ids()
    seen_set = set(seen_list)
    print(f"[STATE] Loaded {len(seen_set)} seen IDs.")

    # Poll each public source at its own interval to avoid unnecessary requests.
    source_state = load_source_poll_state()
    source_fetchers = [
        ("Mostaql", fetch_mostaql_jobs),
        ("Khamsat", fetch_khamsat_requests),
        ("Nafezly", fetch_nafezly_jobs),
        ("Reddit", fetch_reddit_jobs),
        ("Hacker News", fetch_hn_official_jobs),
        ("Jobicy", fetch_jobicy_jobs),
        ("RemoteOK", fetch_remoteok_jobs),
        ("We Work Remotely", fetch_wwr_jobs),
        ("Himalayas", fetch_himalayas_contract_jobs),
    ]
    all_jobs = []
    SOURCE_HEALTH.clear()
    for source_name, fetcher in source_fetchers:
        all_jobs.extend(poll_source(source_name, fetcher, source_state))
    save_source_poll_state(source_state)
    print(f"[FETCH] Total listings collected from {len(source_fetchers)} public sources: {len(all_jobs)}")

    print("[SOURCE_HEALTH] " + json.dumps(SOURCE_HEALTH, ensure_ascii=False, sort_keys=True))
    diagnostics = {}
    pending = {}
    if not TEST_MODE and RUN_MODE != "source_test":
        pending = load_pending()
        pending = {k: v for k, v in pending.items() if k not in seen_set}
        # Queue only locally eligible jobs; do not persist descriptions to the
        # public repository. Store identifiers and timestamps only.
        candidates, rejected_ids = prefilter_jobs(all_jobs, seen_set, diagnostics)
        now = time.time()
        for job in candidates:
            pending.setdefault(job["id"], {"first_seen": now})
        pending = dict(list(pending.items())[:MAX_PENDING])
        save_pending(pending)
        candidates.sort(key=lambda j: pending.get(j["id"], {}).get("first_seen", now))
    else:
        candidates, rejected_ids = prefilter_jobs(all_jobs, seen_set, diagnostics)
    print("[FILTER_DIAGNOSTICS] " + json.dumps(diagnostics, sort_keys=True))
    print(f"[FILTER] Candidates ready for Gemini: {len(candidates)} | Rejected locally: {len(rejected_ids)}")

    if RUN_MODE == "source_test":
        print("[SOURCE_TEST] Finished without Gemini or Discord.")
        return

    # Zero-Call Guard: exit cleanly with ZERO Gemini calls if no candidates
    if not candidates:
        print("[ZERO-CALL GUARD] 0 candidates -> Exiting cleanly with 0 Gemini API calls.")
        # Local rejections are cheap to re-evaluate; never mix into terminal state.
        return

    # Lazy Gemini Client & Dynamic Model Discovery
    client = genai.Client(api_key=GEMINI_API_KEY)
    light_models, heavy_models = discover_models(client)
    if not light_models or not heavy_models:
        print("[ERROR] No eligible Gemini models discovered.")
        sys.exit(1)

    scores = batch_score_jobs(client, light_models, candidates)
    print(f"[SCORING] Scored {len(scores)}/{len(candidates)} jobs in 1 batch call.")

    processed_ids, alerts_sent = process_candidates(
        client, heavy_models, candidates, scores, []
    )

    if TEST_MODE:
        print("[TEST_MODE] Completed safely without modifying seen_jobs.json.")
    else:
        seen_list.extend(processed_ids)
        save_seen_ids(seen_list)
        save_pending({k: v for k, v in pending.items() if k not in processed_ids})

    elapsed = time.monotonic() - START_MONO
    print(f"[DONE] Sent {alerts_sent} alert(s) in {elapsed:.1f}s | DEAD_MODELS={sorted(DEAD_MODELS)}")


if __name__ == "__main__":
    main()
