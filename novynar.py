# -*- coding: utf-8 -*-
"""Новинар — збирає пости з відкритих телеграм-каналів і надсилає їх ботом.

Не потребує входу в акаунт: читає публічні веб-сторінки каналів (t.me/s/…)
і віддає новини через бота @Kate_news_2026_bot.
"""

import html as html_mod
import difflib
import hashlib
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import warnings
from datetime import datetime

warnings.filterwarnings("ignore")

import requests
from bs4 import BeautifulSoup

import config

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "novynar.db")
API = "https://api.telegram.org/bot%s/" % config.BOT_TOKEN
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.FileHandler(os.path.join(BASE, "novynar.log"), encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("novynar")

paused = False
_lock = threading.Lock()


# ─────────────────────────────  база  ─────────────────────────────

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def compact_db(min_share=0.25):
    """Стиснути базу наприкінці зміни, коли порожніх сторінок понад чверть.

    21.10.2026: бойова база — 21,6 МБ, з них ≈20 МБ порожніх сторінок (рядки
    живуть добу й стираються, а файл ніколи не стискали). Кеш Actions жме її
    до 229 КБ, тож це гігієна, а не швидкість. VACUUM на такій базі — частки
    секунди; збій не страшний — зміна просто закінчиться без стискання."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
            if pages and free / pages > min_share:
                conn.execute("VACUUM")
                log.info("базу стиснуто: %s → %s сторінок", pages,
                         conn.execute("PRAGMA page_count").fetchone()[0])
                return True
        finally:
            conn.close()
    except Exception as e:
        log.warning("стиснути базу не вдалося: %s", e)
    return False


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS sources (
            channel  TEXT PRIMARY KEY,
            title    TEXT,
            last_id  INTEGER DEFAULT 0,
            active   INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS seen (
            key TEXT PRIMARY KEY, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS holding (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            grp INTEGER, channel TEXT, title TEXT, link TEXT,
            text TEXT, photo TEXT, video INTEGER, weight INTEGER, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS recent (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT, words TEXT, anchors TEXT, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT, title TEXT, link TEXT, text TEXT, photo TEXT, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS sent (
            channel TEXT, post_id INTEGER, title TEXT, hash TEXT,
            body TEXT, suffix TEXT, first_limit INTEGER, ts INTEGER,
            PRIMARY KEY (channel, post_id)
        );
        CREATE TABLE IF NOT EXISTS sent_msg (
            channel TEXT, post_id INTEGER, user_id INTEGER,
            message_id INTEGER, part INTEGER, kind TEXT
        );
        CREATE TABLE IF NOT EXISTS people (
            user_id  INTEGER PRIMARY KEY,
            username TEXT,
            is_owner INTEGER DEFAULT 0,
            active   INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS allowed (
            username TEXT PRIMARY KEY, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS state (
            k TEXT PRIMARY KEY, v TEXT
        );
        CREATE TABLE IF NOT EXISTS mirror (
            id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS bare_held (
            channel TEXT, post_id INTEGER, ts INTEGER,
            PRIMARY KEY (channel, post_id)
        );
        CREATE TABLE IF NOT EXISTS mirror_ver (
            channel TEXT, post_id INTEGER, body TEXT, ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS mirror_wait (
            channel TEXT, post_id INTEGER, items TEXT, body TEXT, ts INTEGER,
            PRIMARY KEY (channel, post_id)
        );
        """)


def migrate():
    """Доводимо стару базу до нового вигляду — вона живе в сховищі GitHub
    і не перестворюється при оновленні програми."""
    wanted = {
        "recent": [("anchors", "TEXT")],
        "sent": [("body", "TEXT"), ("suffix", "TEXT"), ("first_limit", "INTEGER")],
        "sources": [("title", "TEXT"), ("last_id", "INTEGER DEFAULT 0")],
        "people": [("username", "TEXT"), ("is_owner", "INTEGER DEFAULT 0")],
    }
    with db() as c:
        for table, cols in wanted.items():
            try:
                have = {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}
            except sqlite3.Error:
                continue
            if not have:
                continue
            for name, decl in cols:
                if name not in have:
                    c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))
                    log.info("базу оновлено: %s.%s", table, name)


def get_state(k, default=None):
    with db() as c:
        r = c.execute("SELECT v FROM state WHERE k = ?", (k,)).fetchone()
    return r["v"] if r else default


def set_state(k, v):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO state (k, v) VALUES (?,?)", (k, str(v)))


def sources():
    with db() as c:
        return [dict(r) for r in
                c.execute("SELECT * FROM sources WHERE active = 1 ORDER BY channel")]


def is_blocked(uid):
    try:
        return int(uid or 0) in getattr(config, "BLOCKED", set())
    except (TypeError, ValueError):
        return False


def readers():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM people WHERE active = 1")
                if not is_blocked(r["user_id"])]


def owner():
    with db() as c:
        r = c.execute("SELECT * FROM people WHERE is_owner = 1").fetchone()
    return dict(r) if r else None


def seen_before(key):
    now = int(time.time())
    with db() as c:
        c.execute("DELETE FROM seen WHERE ts < ?", (now - config.DEDUP_HOURS * 3600,))
        if c.execute("SELECT 1 FROM seen WHERE key = ?", (key,)).fetchone():
            return True
        c.execute("INSERT INTO seen (key, ts) VALUES (?,?)", (key, now))
    return False


# ─────────────────────────────  фільтри  ─────────────────────────────

def norm(text):
    t = (text or "").lower()
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"[^\w\s]", "", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip()


def word_in(low, key):
    """Пошук за основою слова: «Дніпро» знайдеться і в «Дніпрі», і в «Дніпра»."""
    k = (key or "").lower().strip()
    if not k:
        return False
    if len(k) > 5 and " " not in k:
        k = k[:-1]
    return k in low


def starts_word(low, stem):
    """Шукаємо основу з початку слова: «гази» не сховається в «магазині».

    Якщо фраза кінчається коротким службовим словом («збір на»), межу ставимо
    і справа. Інакше «збір наборів даних для навчання ШІ» читається як збір
    грошей — так 22.08.2026 зникла новина serhii_flash/7538 про гербери.
    Для основи («партнерськ») межі справа бути не може: за нею йде закінчення."""
    parts = (stem or "").split()
    tail = r"(?![\w'’-])" if parts and len(parts[-1]) <= 2 else ""
    return re.search(r"(?<![\w'’-])" + re.escape(stem) + tail, low) is not None


NOISE_WORDS = {
    "який", "яка", "яке", "які", "цього", "цьому", "також", "після", "через",
    "щодо", "тому", "того", "буде", "було", "були", "може", "мають", "має",
    "його", "їхн", "вони", "вона", "цьому", "поки", "лише", "дуже", "коли",
    "этом", "этого", "также", "после", "через", "будет", "было", "были",
}


def tokens(text):
    """Значущі слова новини, обрізані до основи.

    «Нікополю» і «Нікополь», «пошкоджено» і «пошкоджені» мають збігтися —
    інакше та сама новина з двох каналів виглядає як дві різні."""
    out = set()
    for w in norm(text).split():
        if len(w) <= 3 or w in NOISE_WORDS or w.isdigit():
            continue
        out.add(w[:6] if len(w) > 6 else w)
    return out


def anchors(text):
    """Власні назви й числа — те, про що новина насправді.

    Дві розповіді про одну подію збігаються саме тут: «Фламінго», «Прогрес»,
    «Самара». Схожі за словником, але різні новини цих опор не поділяють."""
    raw = re.sub(r"<[^>]+>", " ", text or "")
    out = set()
    for w in re.findall(r"[А-ЯІЇЄҐA-Z][\w'’-]{3,}", raw):      # Нікополь, Трамп
        out.add(w.lower()[:6])
    for abbr in re.findall(r"\b[А-ЯІЇЄҐA-Z]{2,6}\b", raw):    # ВПК, СОУ, ОВА, НАТО
        out.add(abbr.lower())
    for num in re.findall(r"\b\d{3,}\b", raw):                # 265, 2026
        out.add("#" + num)
    for d, m in re.findall(r"\b(\d{1,2})\s+(січня|лютого|березня|квітня|травня|"
                           r"червня|липня|серпня|вересня|жовтня|листопада|грудня)", raw.lower()):
        out.add("@%s.%s" % (d, m[:4]))                        # 16 серпня
    return out


def looks_similar(a, b):
    """Скільки спільного у двох новин: 1.0 — одне й те саме, 0 — нічого."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    jaccard = inter / float(len(a | b))
    overlap = inter / float(min(len(a), len(b)))
    # коротка і докладна версії однієї новини: враховуємо перекриття
    if min(len(a), len(b)) >= 8:
        return max(jaccard, overlap * 0.9)
    return jaccard


def explicit_dates(anc):
    """Явні календарні дати серед опор: «@29.вере» — це «29 вересня»."""
    return {a for a in anc if a.startswith("@")}


def is_same_story(tok_a, anc_a, tok_b, anc_b):
    """Чи це та сама подія. Повертає (так/ні, збіг)."""
    score = looks_similar(tok_a, tok_b)
    # 01.10.2026: щоденні зведення («Загальні бойові втрати противника на
    # 29 вересня», «…на 30 вересня») мають той самий шаблон і ті самі слова —
    # tokens() цифри викидає, — тож схожість 0.77–0.93 і кожне наступне
    # зведення ріжеться 48-годинним дедупом як повтор попереднього. Коли в
    # обох текстах є явні дати й жодної спільної — це звіти за різні дні, а не
    # повтор. Вимикач — config.DATES_DIFFER_NOT_SAME.
    if getattr(config, "DATES_DIFFER_NOT_SAME", True):
        dates_a, dates_b = explicit_dates(anc_a), explicit_dates(anc_b)
        if dates_a and dates_b and not (dates_a & dates_b):
            return False, score
    if score >= config.SIMILARITY:
        return True, score
    # Слабший збіг словами рятують спільні власні назви, абревіатури й дати.
    common = len(anc_a & anc_b)
    if score >= getattr(config, "SIMILARITY_WEAK", 0.50) and \
            common >= getattr(config, "ANCHORS_NEEDED", 3):
        return True, score
    # Коли збігається багато назв і дат — сумнівів немає навіть при різних словах.
    if score >= getattr(config, "SIMILARITY_ANCHORED", 0.35) and \
            common >= getattr(config, "ANCHORS_STRONG", 5):
        return True, score
    return False, score


def already_told(text):
    """Чи розповідали ми це вже — хай навіть іншими словами."""
    if not config.SIMILARITY:
        return None
    tok, anc = tokens(text), anchors(text)
    if len(tok) < 5:
        return None
    now = int(time.time())
    with db() as c:
        c.execute("DELETE FROM recent WHERE ts < ?", (now - config.DEDUP_HOURS * 3600,))
        for r in c.execute("SELECT channel, words, anchors FROM recent").fetchall():
            same, score = is_same_story(tok, anc, set((r["words"] or "").split()),
                                        set((r["anchors"] or "").split()))
            if same:
                return (r["channel"], score)
    return None


def remember(channel, text):
    """Запам'ятати сюжет як розказаний."""
    tok = tokens(text)
    if len(tok) < 5:
        return
    with db() as c:
        c.execute("INSERT INTO recent (channel, words, anchors, ts) VALUES (?,?,?,?)",
                  (channel, " ".join(sorted(tok)), " ".join(sorted(anchors(text))),
                   int(time.time())))


def refutes(text):
    """Чи це спростування — «не затримували», «спростував», «фейк»."""
    low = (text or "").lower()
    return any(re.search(p, low) for p in getattr(config, "REFUTE_PATTERNS", []))


def one_story_now(tok_a, anc_a, tok_b, anc_b):
    """Чи це та сама подія — але у вузькому вікні придержки.

    Пороги тут м'якші, ніж у дедупі: той пам'ятає 48 годин, а це — десять
    хвилин. За дві доби три спільні назви бувають і в різних сюжетів, за
    десять хвилин — навряд."""
    score = looks_similar(tok_a, tok_b)
    if score >= config.SIMILARITY:
        return True, score
    if score >= getattr(config, "HOLD_SIMILARITY", 0.35) and \
            len(anc_a & anc_b) >= getattr(config, "HOLD_ANCHORS", 3):
        return True, score
    return False, score


def weigh(post):
    """Наскільки версія докладна: довжина тексту плюс бонус за картинку."""
    return len(post.get("text") or "") + (250 if post.get("photo") else 0)


def hold(post, title):
    """Кладемо новину в очікування — раптом хтось розповість докладніше."""
    tok, anc = tokens(post["text"]), anchors(post["text"])
    sprostuvannia = refutes(post["text"])
    with db() as c:
        grp = None
        if config.SIMILARITY and len(tok) >= 5:
            for r in c.execute("SELECT id, grp, text FROM holding").fetchall():
                if refutes(r["text"]) != sprostuvannia:
                    continue          # спростування — окрема новина, не версія
                same, _ = one_story_now(tok, anc, tokens(r["text"]),
                                        anchors(r["text"]))
                if same:
                    grp = r["grp"]
                    break
        if grp is None:
            row = c.execute("SELECT COALESCE(MAX(grp), 0) + 1 g FROM holding").fetchone()
            grp = row["g"]
        c.execute("INSERT INTO holding "
                  "(grp, channel, title, link, text, photo, video, weight, ts) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (grp, post["channel"], title, post["link"], post["text"] or "",
                   post["photo"] or "", 1 if post["video"] else 0,
                   weigh(post), int(time.time())))
    return grp


def release_ready(force=False):
    """Віддаємо ті сюжети, що вже відлежались. З групи — найдокладнішу версію."""
    ripe = int(time.time()) - int(config.HOLD_MINUTES * 60)
    with db() as c:
        grps = [r["grp"] for r in c.execute(
            "SELECT grp, MIN(ts) t FROM holding GROUP BY grp "
            "HAVING (? OR MIN(ts) <= ?)", (1 if force else 0, ripe)).fetchall()]
    sent = 0
    for grp in grps:
        with db() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM holding WHERE grp = ? ORDER BY weight DESC", (grp,))]
            c.execute("DELETE FROM holding WHERE grp = ?", (grp,))
        if not rows:
            continue
        best = rows[0]
        if len(rows) > 1:
            log.info("сюжет із %s версій — беру найдокладнішу (%s, %s знаків), "
                     "решту відкидаю: %s", len(rows), best["channel"],
                     len(best["text"] or ""),
                     ", ".join(r["channel"] for r in rows[1:]))
        post = {"channel": best["channel"], "text": best["text"],
                "photo": best["photo"] or None, "video": bool(best["video"]),
                "link": best["link"], "id": 0}
        if config.MODE == "digest" or in_quiet_hours():
            enqueue(post, best["title"])
        else:
            broadcast(post, best["title"])
        remember(best["channel"], best["text"])
        sent += 1
    return sent


def is_fragment(text):
    """Обривок, а не текст: ні крапки в кінці речення, ні посилання.

    Саме так виглядає сигналка — «Шахед або Бандероль на Вишгород». Новина й
    аналітика пишуться реченнями, а короткий коментар до посилання — з
    посиланням; ні те, ні те обривком не є."""
    bare = visible(text or "").strip()
    if not bare:
        return False
    if re.search(r"https?://|t\.me/", text or ""):
        return False
    return not re.search(r"[.!?…]", bare)


def is_attack_forecast(text):
    """Прогноз атаки: «Заходитимуть з півночі… увага для Василькова, Обухова…».

    Довга сигналка без жодного маркера: тверді її не ловлять, м'які діють лише
    до LIVE_ATTACK_MAX_LEN. Кожна ознака поодинці живе й у новині, тому ріжемо
    лише збіг ALERT_FORECAST_MIN різних ознак (30.09.2026, smolii_ukraine/167833).
    Повертає знайдені уривки через « + » або порожній рядок."""
    pats = getattr(config, "ALERT_FORECAST_PATTERNS", [])
    if not pats or bare_len(text) > getattr(config, "ALERT_FORECAST_MAX_LEN", 600):
        return ""
    vis = visible(text or "")
    found = {}
    for name, pat in pats:
        if name not in found:
            m = re.search(pat, vis)
            if m:
                found[name] = re.sub(r"\s+", " ", m.group(0)).strip()
    if len(found) < getattr(config, "ALERT_FORECAST_MIN", 2):
        return ""
    return " + ".join(found.values())


def is_alert(text):
    """Сигналізація замість новини: тривоги, дорозвідка, атака в моменті.

    Тверді маркери («дорозвідка», «курсом на») ріжемо завжди. М'які
    («вибухи», «працює ППО») — лише в короткому повідомленні: у ранковій
    зведенці про наслідки ті самі слова означають нормальну новину."""
    if not getattr(config, "SKIP_ALERTS", False):
        return False
    low = (text or "").lower()

    hits = [m for m in config.ALERT_MARKERS if starts_word(low, m)]
    limit = getattr(config, "ALERT_DIRECTION_MAX_LEN", 0)
    if hits and limit and bare_len(text) > limit and \
            all(m in getattr(config, "ALERT_DIRECTION", ()) for m in hits):
        hits = []                       # самий напрямок у розгорнутому тексті — новина (21.12.2026)
    if hits and not (len(low) > 600 and len(hits) < 3):
        return hits[0]

    forecast = is_attack_forecast(text)
    if forecast:
        return "прогноз атаки: " + forecast

    soft = [m for m in getattr(config, "LIVE_ATTACK_MARKERS", [])
            if starts_word(low, m)]
    # Сама назва зброї — сигналка лише в обривку без речення: «Новодонецьке -
    # Шахеди та Гербери». Аналітика про ту саму зброю пише реченнями з
    # крапками, тому назву рахуємо тільки там, де речення немає взагалі.
    # Влучання в названий об'єкт — наслідок, а не рух цілі (03.10.2026).
    if not soft and is_fragment(text) and not is_strike_report(text):
        soft = [m for m in getattr(config, "LIVE_ATTACK_NAMES", [])
                if starts_word(low, m)]
    if soft and len(low) <= getattr(config, "LIVE_ATTACK_MAX_LEN", 400):
        # «збили 42 шахеди минулої ночі» — це підсумок, а не сигнал тривоги
        if any(starts_word(low, w) for w in getattr(config, "NEWS_MARKERS", [])):
            return False
        return soft[0]
    return False


def is_service(text):
    """«Шрайк pinned «…»» — це позначка телеграму, а не новина."""
    raw = re.sub(r"<[^>]+>", "", text or "").strip()
    for pat in getattr(config, "SERVICE_PATTERNS", []):
        if re.search(pat, raw, re.I):
            return True
    return False


def is_greeting(text):
    """Пост-побажання замість новини: «Доброй ночи» плюс підпис каналу.

    MIN_LENGTH такого не ловить — підпис @канал добирає довжину, а картинка
    взагалі проводить пост в обхід порога. Тому дивимось на текст ПІСЛЯ зняття
    розмітки, посилань і підписів: лишилось саме побажання і нічого більше —
    ріжемо. Новина «Зеленський побажав добраніч захисникам» довша за
    GREETING_MAX_LEN і проходить."""
    pats = getattr(config, "GREETING_PATTERNS", [])
    if not pats:
        return ""
    bare = re.sub(r"<[^>]+>", " ", text or "")
    bare = re.sub(r"https?://\S+", " ", bare)
    bare = re.sub(r"@[\w_]+", " ", bare)          # підпис каналу в кінці поста
    bare = norm(bare)
    if not bare or len(bare) > getattr(config, "GREETING_MAX_LEN", 60):
        return ""
    for pat in pats:
        m = re.search(pat, bare)
        if m:
            return m.group(0)
    return ""


def is_thanks(text):
    """Коротка подяка замість новини: «Дякуємо» плюс скриншот квитанції.

    Дивимось лише на короткий текст (THANKS_MAX_LEN), і лише коли він
    ПОЧИНАЄТЬСЯ з подяки. Новина «Зеленський подякував партнерам» починається
    з Зеленського і проходить, довгий пост із «дякую» всередині — теж."""
    pats = getattr(config, "THANKS_PATTERNS", [])
    if not pats:
        return ""
    bare = re.sub(r"<[^>]+>", " ", text or "")
    bare = re.sub(r"https?://\S+", " ", bare)
    bare = re.sub(r"@[\w_]+", " ", bare)
    bare = norm(bare)
    if not bare or len(bare) > getattr(config, "THANKS_MAX_LEN", 100):
        return ""
    for pat in pats:
        m = re.search(pat, bare)
        if m:
            return m.group(0)
    return ""


def is_ad(text):
    """Реклама послуг замість новини: «для запису пишіть у приватні».

    Картинка з оголошенням, під нею один рядок, як звернутись до продавця
    (dobropillya_td/70416, «Аерозйомка зруйнованого майна», 08.09.2026).
    Дивимось лише короткий текст (AD_MAX_LEN): у довгій новині «пишіть»
    і «консультації» — звичайні слова."""
    pats = getattr(config, "AD_PATTERNS", [])
    if not pats:
        return ""
    bare = re.sub(r"<[^>]+>", " ", text or "")
    bare = re.sub(r"https?://\S+", " ", bare)
    bare = norm(bare)
    if not bare:
        return ""
    if len(bare) <= getattr(config, "AD_MAX_LEN", 150):
        for pat in pats:
            m = re.search(pat, bare)
            if m:
                return m.group(0)
    # Пряма ціна послуги («Послуга платна — 2000 грн») терпить довший текст:
    # dobropillya_td/70465 на 450 знаків (11.09.2026).
    if len(bare) <= getattr(config, "AD_PRICE_MAX_LEN", 500):
        for pat in getattr(config, "AD_PRICE_PATTERNS", []):
            m = re.search(pat, bare)
            if m:
                return m.group(0)
    return ""


def is_daily_toll(text):
    """Щоденне зведення ОВА «вбито стількох, поранено стількох» — не новина.

    Ріжемо не за словом «поранено», а за зв'язкою підрахунку з періодом
    («за добу», «за 18 серпня»). Новина про конкретний обстріл — «Трьох
    цивільних поранено: наслідки бомбардування Краматорська» — періоду
    не має і проходить."""
    low = re.sub(r"<[^>]+>", " ", text or "").lower()
    low = re.sub(r"\s+", " ", low)
    for pat in getattr(config, "DAILY_TOLL_PATTERNS", []):
        m = re.search(pat, low)
        if m:
            return re.sub(r"\s+", " ", m.group(0))[:60]
    return ""


def is_loss_tally(text):
    """Підрахунок втрат противника: зведення Генштабу, лічильник СБС.

    Не новина, а щоденна цифра (вказівка судді 11.10.2026). Ознаки — у config,
    біля LOSS_TALLY_HEAD_PATTERNS: заголовок зведення на початку поста, таблиця
    «танки: 12 408», слово лічильника з числом у короткому пості. Втрати,
    згадані всередині новини про бій чи в довгому розборі, сюди не потрапляють.
    Повертає фразу, що спрацювала, або порожній рядок."""
    vis = visible(text).strip()
    low = vis.lower()
    head = low[:getattr(config, "LOSS_TALLY_HEAD", 200)]
    for pat in getattr(config, "LOSS_TALLY_HEAD_PATTERNS", []):
        m = re.search(pat, head)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()[:60]
    row = getattr(config, "LOSS_TALLY_ROW", "")
    if row and bare_len(text) <= getattr(config, "LOSS_TALLY_ROWS_MAX", 1200):
        rows = re.findall(row, low, re.M)
        if len(rows) >= getattr(config, "LOSS_TALLY_ROWS_MIN", 3):
            return "таблиця втрат"
    slang = getattr(config, "LOSS_TALLY_SLANG", "")
    if slang and bare_len(text) <= getattr(config, "LOSS_TALLY_SLANG_MAX", 450):
        m = re.search(slang, low)
        if m and re.search(r"\d{2,}", low):
            return m.group(0)
    return ""


def off_topic(low, channel):
    """Тема, якої від цього каналу не треба (напр. суто ізраїльські новини)."""
    rule = getattr(config, "CHANNEL_TOPIC_SKIP", {}).get(channel or "")
    if not rule:
        return None
    hit = next((w for w in rule.get("skip", []) if starts_word(low, w)), None)
    if not hit:
        return None
    if any(starts_word(low, w) for w in rule.get("unless", [])):
        return None
    return hit


# Емодзі в тексті ліплять слова докупи: «⚠️УВАГА!Залишилося зібрати» після
# зняття розмітки стає «увагазалишилося зібрати», і стоп-слово «залишилося
# зібрати» вже не спрацьовує (22.08.2026 так проліз збір zvizdecmanhustu/3418).
# Для ПОШУКУ міняємо їх на пробіл; текст, який іде читачеві, лишається цілим.
EMOJI_RE = re.compile(
    "[\u2190-\u2BFF\u2E00-\u2E7F\uFE0F\u200d\u3030"
    "\U0001F000-\U0001FAFF\U0001F1E6-\U0001F1FF]+")


def flat(text):
    """Текст для пошуку: емодзі замінені пробілом, слова не злипаються."""
    return EMOJI_RE.sub(" ", text or "")


def bare_len(text):
    """Довжина самого тексту: без тегів, емодзі й подвійних пробілів.

    Поріг довжини рахувався по flat(), а той теги лишає: емодзі в Telegram
    приходить як <i><b>☝🏻</b></i> — 15 знаків розмітки, і пост «Осталось
    менее 100К. Закрываем.» (34 знаки) мав «довжину» 49 і проходив
    MIN_LENGTH = 40 (yigal_levin/101129, надіслано 10.09.2026 21:32)."""
    t = re.sub(r"<[^>]+>", " ", flat(text))
    return len(re.sub(r"\s+", " ", t).strip())


def visible(text):
    """Текст без розмітки, але з переносами рядків і пунктуацією.

    Потрібен саме такий: у сирому HTML сидять href-посилання, а в них — цифри
    (`t.me/c/1234567890123456`, id вкладень). Візерунок номера картки бачив у
    них картку і викидав звичайну новину — так 21.08.2026 зник пост
    chorleb/466 про Хартію та Єрмака, де жодних грошей не було."""
    # Тег стає пробілом, і «<b>Збір</b> на» дає «Збір  на» — два пробіли,
    # у яких стоп-слово «збір на» не знаходилось (06.09.2026, tgp_news/118972).
    # Пробіли в рядку зводимо до одного; переноси рядків лишаємо.
    return re.sub(r"[^\S\n]+", " ",
                  html_mod.unescape(re.sub(r"<[^>]+>", " ", flat(text))))


def is_fundraising(text):
    """Прохання грошей: збір на канал, номер картки, банка, PayPal.

    Стоп-слова ловлять лише точну підстроку, а прохання пишуть як завгодно —
    тому тут візерунки. Повертає сам візерунок, що спрацював, або None."""
    low = visible(text).lower()
    for pat in getattr(config, "MONEY_PATTERNS", []):
        if re.search(pat, low, re.IGNORECASE):
            return pat
    return None


def body_is_fundraising(text):
    """Чи є тілом поста сам збір — після того, як із хвоста зняли реквізити.

    Окремий, м'якший набір візерунків: він дивиться тільки на текст, під яким
    щойно стояла банка чи PayPal, тому третя особа («збирають 1 700 000 ₴»)
    тут не небезпечна. Повертає візерунок, що спрацював, або None."""
    low = visible(text).lower()
    for pat in getattr(config, "FUNDRAISING_BODY_PATTERNS", []):
        if re.search(pat, low, re.IGNORECASE):
            return pat
    return None


def is_fundraising_tail(text):
    """Хвіст збору без реквізитів: «Осталось менее 100К. Закрываем.»

    Канал дає збір з банкою (його ріже is_fundraising), а за годину — коротке
    «залишилось 20 000, дотиснемо» вже без адреси. Слів-маркерів грошей у ньому
    немає, і 09–10.09.2026 два такі хвости Левіна (101061, 101129) пішли
    читачам. Дивимось лише короткий текст (FUNDRAISING_TAIL_MAX_LEN): у довгій
    новині «залишилось 100 км» і «закриваємо небо» — звичайні слова.
    Повертає візерунок, що спрацював, або None."""
    pats = getattr(config, "FUNDRAISING_TAIL_PATTERNS", [])
    if not pats or bare_len(text) > getattr(config, "FUNDRAISING_TAIL_MAX_LEN", 120):
        return None
    low = visible(text).lower()
    for pat in pats:
        m = re.search(pat, low, re.IGNORECASE)
        if m:
            return m.group(0)
    return None


def is_support_plea(text):
    """Прохання до читача без реквізитів: «канал потребує вашої підтримки».

    Канал дає збір з банкою (його ріже is_fundraising), а слідом — допис-відповідь
    без адреси й без слова «збір»: tgp_news/121555 пішов читачці 10.10.2026.
    Візерунки (SUPPORT_PLEA_PATTERNS) вимагають звернення «ваш», а абзац-цитату
    пропускаємо: «Україна потребує вашої підтримки», — Зеленський — новина.
    Повертає фразу, що спрацювала, або None."""
    pats = getattr(config, "SUPPORT_PLEA_PATTERNS", [])
    if not pats:
        return None
    vis = visible(text)
    low = vis.lower()
    for pat in pats:
        for m in re.finditer(pat, low, re.IGNORECASE):
            start = low.rfind("\n", 0, m.start()) + 1
            end = low.find("\n", m.end())
            para = vis[start:end if end >= 0 else len(vis)]
            # Автор після тире або дієслово мовлення з названим мовцем — це цитата.
            if re.search(r"[,»\"”“]\s*[-–—]\s*[A-ZА-ЯІЇЄҐЁ]", para) or is_statement(para):
                continue
            return re.sub(r"\s+", " ", m.group(0))[:60]
    return None


REPLY_FUNDRAISING = "відповідь на збір"


def is_reply_to_fundraising(quote):
    """Чи відповідає пост на збір: у цитаті над ним — банка, картка, «Ціль: 382 000 ₴».

    Канал дає збір із реквізитами (його ріже is_fundraising), а слідом — відповідь на нього без
    адреси: 01.11.2026 tgp_news/123479 «А тепер накиньтеся на цю банку збору та рознесіть її…»
    пішов читачам, бо реквізити стояли лише в цитаті (`js-message_reply_text`), а її бот не читав.
    Цитата — це ПОЧАТОК допису, на який відповідають: підвал під довгою новиною в неї не
    потрапляє, тож відповідь на новину з донатним підвалом сюди не доходить.
    Повертає ознаку (до 40 знаків) або None."""
    if not quote:
        return None
    pat = is_fundraising(quote)
    if pat:
        m = re.search(pat, visible(quote).lower(), re.IGNORECASE)
        return re.sub(r"\s+", " ", m.group(0)).strip()[:40] if m else "реквізити"
    return next((footer_mark(ln) for ln in quote.split("\n") if ln.strip() and footer_mark(ln)), None)


def is_channel_promo(text):
    """Реклама чужого каналу: «рекомендую канал», «раджу підписатися».

    Не новина, а взаємопіар. Повертає візерунок, що спрацював, або None.
    Промо, приписане хвостом під справжньою новиною, сюди не доходить —
    його раніше знімає cut_signature()."""
    low = visible(text).lower()
    for pat in getattr(config, "CHANNEL_PROMO_PATTERNS", []):
        if re.search(pat, low, re.IGNORECASE):
            return pat
    return None


def is_video_promo(text):
    """Анонс ролика або порада подивитись чужий (09.12.2026, слово судді «Різати»).

    «Друзья, новое видео!» з YouTube (ToBeOr_Official/22303), «Yarnhub радует новой
    анимацией» (yigal_levin/104395). Повертає збіг або ""."""
    vis = re.sub(r"\s+", " ", visible(text)).strip().lower()
    head = vis[:getattr(config, "VIDEO_PROMO_HEAD_LEN", 80)]
    m = re.search(getattr(config, "VIDEO_PROMO_HEAD", r"$^"), head)
    if m and re.search(r"youtu\.?be", text or "", re.IGNORECASE):
        return m.group(0)
    for pat in getattr(config, "CONTENT_PROMO_PATTERNS", []):
        m = re.search(pat, vis)
        if m:
            return m.group(0)
    return ""


def is_holiday_greeting(text):
    """Коротке привітання зі святом (yigal_levin/104412, Ханука; 09.12.2026)."""
    if bare_len(text) > getattr(config, "HOLIDAY_MAX_LEN", 200):
        return ""
    low = visible(text).lower()
    m = re.search(getattr(config, "HOLIDAY_PATTERNS", r"$^"), low)
    if not m or not re.search(getattr(config, "HOLIDAY_GREET", r"$^"), low):
        return ""
    # Новина про свято (опитування, удар, «повідомляє») — не привітання (dobropillya_td/74598, 21.12.2026).
    if re.search(getattr(config, "HOLIDAY_NEWS", r"$^"), low) or is_casualty_report(text) or \
            is_strike_report(text) or any(starts_word(low, w) for w in getattr(config, "NEWS_MARKERS", [])):
        return ""
    return m.group(0)


def is_channel_folder_promo(text):
    """Запрошення в папку чужих каналів (t.me/addlist/…) у тілі поста.

    ToBeOr_Official/22304 (08.12.2026): під рекламною вставкою — «Подпишитесь
    на общую папку или выберите канал по своему региону» і десять посилань на
    чужі канали. Дивимось на адресу посилання, а не на видимий текст: слово
    «папка» буває й у новинах. Рядок-підпис із папкою під справжньою новиною
    сюди не доходить — його раніше знімає cut_signature()."""
    pat = getattr(config, "CHANNEL_FOLDER_LINK", "")
    return bool(pat and re.search(pat, text or "", re.IGNORECASE))


# Посилання на канал (не на пост): t.me/<ім'я> або запрошення t.me/+… / joinchat.
TME_CHANNEL_LINK = re.compile(
    r'href="https?://t\.me/(\+[\w-]+|joinchat/[\w-]+|'
    r'(?!addlist/|share/|boost/)[A-Za-z0-9_]{4,})/?(?:\?[^"]*)?"', re.IGNORECASE)


def is_channel_subscribe_promo(text, channel=""):
    """Заклик підписатися на ЧУЖИЙ канал: «До вашої уваги канал … Підписуйтеся».

    frontline_analytics/493 і реклама каналів у ToBeOr_Official (08.12.2026):
    ні «рекомендую», ні «Реклама» — лише наказ «підписуйтеся» і посилання на
    інший канал. Свій канал (посилання з ім'ям цього каналу) не рахуємо, а
    власний підпис «Підпишись на канал» останнім рядком раніше знімає
    cut_signature(). Рядки «підписатися на офіційний канал …» — підпис
    першоджерела (Генштаб), заклику не дають. Повертає слово-заклик або None."""
    words = getattr(config, "CHANNEL_SUBSCRIBE_WORDS", "")
    if not words or not text:
        return None
    skip = getattr(config, "CHANNEL_SUBSCRIBE_SKIP", "")
    own = (channel or "").lower()
    call = None
    for ln in text.split("\n"):
        low = visible(ln).lower()
        if skip and re.search(skip, low):
            continue
        # «🌆 Подписаться | Предложить новость» з посиланням на сам канал —
        # власний підпис (dobropillya_td), а не заклик іти до чужих.
        if own and any(m.group(1).lower() == own for m in TME_CHANNEL_LINK.finditer(ln)):
            continue
        m = re.search(words, low)
        if m:
            call = m.group(0)
            break
    if not call:
        return None
    # Бот (ім'я на «bot») — не канал: «бот для зв'язку» буває в підписі.
    if any(m.group(1).lower() != own and not m.group(1).lower().endswith("bot")
           for m in TME_CHANNEL_LINK.finditer(text)):
        return call
    return None


def reads_like_news(text):
    """Чи має пост ознаки новини: жертви, влучання, заява, NEWS_MARKERS, джерело в кінці."""
    vis = re.sub(r"\s+", " ", visible(text)).strip()
    low = vis.lower()
    return bool(is_casualty_report(text) or is_strike_report(text) or is_statement(text)
                or any(starts_word(low, w) for w in getattr(config, "NEWS_MARKERS", []))
                or re.search(getattr(config, "REPLY_QUIP_SOURCE", r"$^"), vis)
                or re.search(getattr(config, "AD_SCAM_NEWS", r"$^"), low))


def is_channel_invite_ad(text):
    """Реклама чужого каналу без «підпишіться»: запрошення t.me/+… і фраза про канал.

    «В новом канале — его главные прогнозы» (ToBeOr_Official/22128), «канал коллеги Тимура»
    (21751). Саме лише запрошення нічого не ріже: Смолій ховає своє в слово новини. Рядок
    «офіційний канал» — підпис першоджерела, його пропускаємо. Повертає фразу або ""."""
    link = getattr(config, "CHANNEL_INVITE_LINK", "")
    if not link or not re.search(link, text or "", re.IGNORECASE) or reads_like_news(text):
        return ""
    skip = getattr(config, "CHANNEL_SUBSCRIBE_SKIP", "")
    for ln in text.split("\n"):
        low = visible(ln).lower()
        if skip and re.search(skip, low):
            continue
        for pat in getattr(config, "CHANNEL_INVITE_CUES", []):
            m = re.search(pat, low)
            if m:
                return m.group(0).strip()
    return ""


def is_link_ad(text, channel=""):
    """Реклама, де продає посилання: вілла на Балі (ToBeOr_Official/22424, 22.12.2026).

    is_service_ad() чекає телефона, @ніка чи «пишіть», а тут лише адреса сайту. Назви каналу
    в чужій адресі досить самої; «utm_medium=paid» з телеграму — теж, якщо пост не схожий на
    новину. Інакше потрібні дві різні ознаки мови продавця (AD_CALL_SIGNS, AD_OFFER_SIGNS);
    пост, схожий на новину, і пост без звертання до читача — ще по одній. Решта платних міток
    (cpc, не з телеграму) — лише одна ознака: так мітять і звичайні статті (LIGA.net,
    просунуте у Facebook). Повертає, що спрацювало, або ""."""
    need = getattr(config, "AD_SIGNS_MIN", 0)
    if not need or not text:
        return ""
    # Адреса буває екранована двічі («&amp;amp;utm_medium=paid» стояло вже в каналі).
    links = [html_mod.unescape(html_mod.unescape(u)) for u in re.findall(r'href="([^"]+)"', text)]
    # Посилання на допис телеграму — джерело новини, а не вітрина.
    links = [u for u in links if not re.match(r"https?://(t|telegram)\.me/(s/)?\w+/\d+", u, re.IGNORECASE)]
    if not links:
        return ""
    news, paid = reads_like_news(text), ""
    # Ім'я каналу шукаємо в шляху й параметрах, а не в домені: yigal-levin.chatgpt.site — його власна сторінка.
    tags = [t for t in (getattr(config, "AD_LINK_TAG", {}).get(channel or ""),
                        channel and r"[=/_-]%s(?![a-z])" % re.escape(channel).replace("_", "[-_]?")) if t]
    for u in links:
        if re.match(getattr(config, "AD_LINK_OWN", r"$^"), u, re.IGNORECASE):
            continue
        m = re.search(getattr(config, "AD_LINK_PAID", r"$^"), u, re.IGNORECASE)
        if m and not news and re.search(getattr(config, "AD_LINK_TG", r"$^"), u, re.IGNORECASE):
            return m.group(0)[1:]
        m = re.search(getattr(config, "AD_LINK_MAYBE", r"$^"), u, re.IGNORECASE)
        if m:
            paid = m.group(0)[1:]
        path = re.sub(r"^https?://[^/?#]+", "", u)
        if re.match(r"https?://(t|telegram)\.me/", u, re.IGNORECASE):
            # У телеграмі ім'я каналу — це він сам (t.me/ToBeOr_Official, serhii_flash_contact_bot);
            # мітка рекламодавця буває лише в параметрі бота: scribe_ai_bot?start=p_tobeor.
            path = path.partition("?")[2] and "?" + path.partition("?")[2]
        m = next((m for m in (re.search(t, path, re.IGNORECASE) for t in tags) if m), None)
        if m:
            return "мітка каналу в адресі: %s" % m.group(0).strip("/=_-")
    low = re.sub(r"\s+", " ", visible(text)).lower()

    def signs(name):
        found = (re.search(p, low) for p in getattr(config, name, []))
        return [m.group(0).strip() for m in found if m]
    call, offer = signs("AD_CALL_SIGNS"), signs("AD_OFFER_SIGNS")
    score = len(call) + len(offer) + (1 if paid else 0)
    if score < need:
        return ""
    need += (1 if news else 0) + (0 if call or paid else 1)
    return " + ".join(([paid] if paid else []) + call + offer)[:80] if score >= need else ""


# Канали ховають реквізити омографами: у Звіздця «РayPal» написано кириличною
# «Р», і підстрокою "paypal" воно не знаходиться. Зводимо до латиниці.
HOMOGLYPHS = str.maketrans("аᅠвгдеєзіїкмнорстухАВГДЕЄЗІЇКМНОРСТУХ",
                           "a bcdeeзiikmhopctyxABCDEE3IIKMHOPCTYX")


def latinize(s):
    return (s or "").translate(HOMOGLYPHS)


def footer_mark(line):
    """Чи є рядок сам по собі донатним підвалом (банка, PayPal, «Ціль: 320 000»)."""
    low = (line or "").lower()
    lat = latinize(low)
    return next((w for w in getattr(config, "DONATION_FOOTER_MARKS", [])
                 if w in low or w in lat), None)


def leadin_mark(line):
    """Чи схожий рядок на підводку до реквізитів («не только лайком, но и финансово»).

    Довгий абзац підводкою НЕ вважаємо: у тексті про економіку «фінансов» і
    «гривень» — звичайні слова, і обрізка починала їсти саму новину."""
    low = (line or "").lower()
    if len(plain(line).strip()) > getattr(config, "DONATION_LEADIN_MAX_LINE", 220):
        return False
    return any(w in low for w in getattr(config, "DONATION_LEADIN", []))


def cut_donation(text):
    """Відрізає прохання грошей, приписане в кінці новини.

    Повертає сам текст, якщо різати нічого або якщо збір і Є змістом поста:
    тоді хай його ріже passes_filters цілком. Тіло після обрізки все одно
    проходить фільтри — і якщо в ньому лишились ознаки збору, пост не піде."""
    if not text:
        return text
    lines = text.split("\n")
    marks = [(is_fundraising(ln) or footer_mark(ln)) if ln.strip() else None
             for ln in lines]
    cut = next((i for i, m in enumerate(marks) if m), None)
    if not cut:                      # None або 0 — підвалу немає, або він на початку
        return text
    # Рядок мети («Мета: 100 000 грн») — підвал, і обрізка починається з нього. Але
    # м'які візерунки тіла нижче мають бачити все, що стоїть над справжніми
    # реквізитами: між метою і банкою буває «репост вітається» чи «загальна сума»,
    # і без цього рядка тіло-збір на 400+ знаків ішло б новиною (23.10.2026).
    goal = getattr(config, "GOAL_LINE_PATTERN", None)
    soft_end = next((i for i, m in enumerate(marks) if m and m != goal), None)
    head_soft = "\n".join(lines[:soft_end]) if soft_end else text
    # Підводку до реквізитів теж прибираємо: вона частина підвалу, а не новини.
    def back(i):
        """Індекс попереднього НЕпорожнього рядка (порожні між абзацами не рахуємо)."""
        i -= 1
        while i >= 0 and not lines[i].strip():
            i -= 1
        return i

    step = 0
    while cut > 0 and step < getattr(config, "DONATION_LEADIN_MAX", 6):
        j = back(cut)
        if j < 0:
            break
        if not leadin_mark(lines[j]):
            # Короткий заголовок підвалу («Уважаемые читатели!», «Еще раз
            # подчеркиваю») лексики не має — заглядаємо за нього.
            k = back(j)
            if not (len(plain(lines[j]).strip()) <= 40 and k >= 0
                    and leadin_mark(lines[k])):
                break
        cut = j
        step += 1
    head = "\n".join(lines[:cut]).rstrip()
    body, whole = len(plain(head).strip()), len(plain(text).strip())
    if body < getattr(config, "DONATION_BODY_MIN", 400):
        return text                  # новини під підвалом немає
    if whole and body < getattr(config, "DONATION_BODY_SHARE", 0.4) * whole:
        return text                  # підвал більший за саму новину
    if body_is_fundraising(head_soft):
        return text                  # тіло і Є збором — хай ріже passes_filters
    return close_tags(head)


def is_link_menu(line):
    """Чи є рядок меню каналу: кілька посилань і між ними лише значки.

    «Мапа🛑Блог🛑Написати нам🛑ЗСУHelp🛑Підтримати нас» — підвал DeepState, який
    Shrike і tgp_news передруковують разом із аналітикою. Остання кнопка веде на
    buymeacoffee, і стоп-слово різало всю новину (ShrikeNews/33030 і tgp_news/121058,
    03.10.2026, 1294 знаки). Слова «підтримати нас» у SIGNATURE_MARKS не додано
    свідомо: «Закликаю партнерів підтримати нас» буває останнім рядком новини.
    Меню ж упізнається формою — поза посиланнями немає слів."""
    texts = [plain(t).strip() for t in re.findall(r"<a\b[^>]*>(.*?)</a>", line or "", re.S)]
    if sum(1 for t in texts if t) < getattr(config, "LINK_MENU_MIN", 3):
        return False
    rest = plain(re.sub(r"<a\b[^>]*>.*?</a>", " ", line, flags=re.S))
    return sum(1 for ch in rest if ch.isalpha()) < 3


def cut_signature(text, channel=""):
    """Відрізає службовий підпис каналу в хвості («Підписатися на канал»).

    Дивиться лише короткі хвостові рядки: у самій новині «Зеленський підписав
    закон» стоїть у тексті, а не окремим рядком на 30 знаків. Ім'я каналу
    рядком (у Левіна це просто «yigal_levin») — теж підпис."""
    if not text:
        return text
    marks = getattr(config, "SIGNATURE_MARKS", [])
    max_line = getattr(config, "SIGNATURE_MAX_LINE", 120)
    lines = text.split("\n")
    changed = False
    cuts = 0
    while cuts < getattr(config, "SIGNATURE_MAX_LINES", 3):
        i = len(lines) - 1
        while i >= 0 and not lines[i].strip():
            i -= 1
        if i <= 0:                      # єдиний рядок не чіпаємо
            break
        bare = plain(lines[i]).strip()
        low = bare.lower()
        # Над зрізаним підписом лишився рядок із самої розмітки — це його ж
        # залишок: у DeepState меню починається з порожнього <a href=buymeacoffee>
        # окремим рядком, і без цього адреса доживала до стоп-слова.
        # Лише рядок, де НІЧОГО видимого: plain() знімає й адреси, й емодзі, а
        # голе посилання на YouTube над «Подписаться на канал» — зміст поста.
        if changed and not html_mod.unescape(re.sub(r"<[^>]+>", "", lines[i])).strip():
            lines = lines[:i]
            continue
        if len(bare) > max_line:
            break
        hit = any(w in low for w in marks) or \
            (channel and low.strip("@ ").replace(" ", "") == channel.lower()) or \
            is_link_menu(lines[i])
        if not hit:
            break
        cuts += 1
        head = "\n".join(lines[:i]).rstrip()
        # Тут стояв поріг SIGNATURE_MIN_BODY: якщо під підписом лишалось менше
        # 100 знаків, підпис НЕ різався взагалі — і «Подписаться | Предложить
        # новость» ішло читачеві (30.08.2026: 65 таких постів на корпусі 2431).
        # Тепер ріжемо завжди, а чи лишилась новина — вирішує signature_only().
        lines = head.split("\n")
        changed = True
    return close_tags("\n".join(lines).rstrip()) if changed else text


def signature_only(text, channel=""):
    """Чи складається пост із самого лише підпису каналу.

    Потрібна відтоді, як cut_signature() перестав берегти підпис під коротким
    тілом. Пост «🌆 Подписаться | Предложить новость» і огризок «Добропілля»
    з тим самим підвалом — не новина, навіть із картинкою. Якщо підписного
    рядка в пості немає взагалі, функція мовчить: коротка новина з фото
    («Вибух у Нікополі») має проходити, як і раніше.
    """
    marks = getattr(config, "SIGNATURE_MARKS", [])
    max_line = getattr(config, "SIGNATURE_MAX_LINE", 120)
    seen_sig, rest = False, []
    for ln in (text or "").split("\n"):
        bare = plain(ln).strip()
        if not bare:
            continue
        low = bare.lower()
        if len(bare) <= max_line and (
                any(w in low for w in marks) or
                (channel and low.strip("@ ").replace(" ", "") == channel.lower())):
            seen_sig = True
            continue
        rest.append(bare)
    if not seen_sig:
        return False
    return len(" ".join(rest).strip()) < getattr(config, "SIGNATURE_KEEP_MIN", 25)


# Рядок, що є лише назвою населеного пункту: «Добропілля», «Нове Шахове».
TOWN_LINE = r"[А-ЯІЇЄҐ][а-яіїєґ'’ʼ-]+(?:\s+[А-ЯІЇЄҐ][а-яіїєґ'’ʼ-]+){0,2}"


def is_photo_caption(text, has_media, channel):
    """Підпис-локація під одиноким фото: «Добропілля · Вулиця Гагаріна».

    Вказівка судді 12.09.2026. Добропілля фотографує наслідки обстрілів вулицями
    й сипле десятком постів поспіль; судді з них потрібна лише Святогорівка.
    Ріжемо тільки обривок без речення (is_fragment) — новина з крапкою лишається
    навіть короткою.
    """
    rule = getattr(config, "PHOTO_CAPTION_CHANNELS", {}).get(channel or "")
    if not rule or not has_media:
        return False
    if bare_len(text) > rule.get("max_len", 150):
        return False
    low = flat(text).lower()
    for keep in rule.get("keep", []):
        if keep in low:
            return False
    # ⚠ Саме visible(), а не plain(): plain() опускає текст у нижній регістр,
    # а все правило тримається на великій літері топоніма (12.09.2026: на цьому
    # підписи проходили далі, хоч правило вже стояло).
    рядки = [ln.strip() for ln in visible(text).split("\n") if ln.strip()]
    if not рядки:
        return False
    # Канал пише адреси і в стовпчик, і в один рядок, тому міряємо не рядками,
    # а словами: знімаємо адресні слова («Вулиця», «Провулок», «Район») і дивимось,
    # чи лишились слова з МАЛОЇ літери. Топоніми всі з великої, а будь-яке дієслово
    # чи опис одразу дає мале слово: «Трьох цивільних поранено…» — не підпис.
    адреси = getattr(config, "PHOTO_CAPTION_ADDRESS", [])
    службові = {"та", "і", "й", "з", "зі", "на", "у", "в", "до", "під", "біля",
                "район", "районі", "№", "-", "—",
                # «Вулиця Заповітна та сусідня», «Ще кадри», «Панорама» —
                # канал дописує їх до адреси, і через одне мале слово підпис
                # прослизав як новина.
                "сусідня", "сусідні", "сусідній", "сусідню", "ще", "кадри",
                "панорама", "панорами", "також", "частина", "частково"}
    решта = []
    for w in " ".join(рядки).replace("#", " ").replace(",", " ").split():
        low_w = w.lower().strip(".:;()«»\"'")
        if not low_w or any(low_w.startswith(a.rstrip(".")) for a in адреси):
            continue
        if low_w in службові:
            continue
        решта.append(w)
    if решта and all(w[:1].isupper() or not w[:1].isalpha() for w in решта):
        return " ".join(рядки)[:40]
    # 02.10.2026: «Добропілля · Вулиця Добролюбова та центральне перехрестя» і
    # «Добропілля · Проспект Перемоги · Старий ресторан» (71052, 71104) пройшли —
    # до адреси дописано слова з малої. Тоді ознака — сама форма фотофіксації:
    # перший рядок лише назва населеного пункту, під ним обривок без жодного
    # знака кінця речення. «Краматорськ · Наслідки нещодавніх атак.» з крапкою
    # лишається новиною, як і раніше.
    if (len(рядки) > 1 and re.fullmatch(TOWN_LINE, рядки[0])
            and not re.search(r"[.!?…:;]", " ".join(рядки[1:]))):
        return " ".join(рядки)[:40]
    # Зовсім короткий обривок під фото — «Ще кадри з Новодонецького».
    if bare_len(text) <= rule.get("short_len", 40) and is_fragment(text):
        return " ".join(рядки)[:40]
    return False


def is_service_ad(text):
    """Оголошення послуг із контактами: «НЕДВИЖИМОСТЬ В ДНЕПРЕ — ПОД КЛЮЧ … +380…».

    12.09.2026, баг-репорт судді. `is_ad()` таке не бере: він розрахований на
    короткий пост (AD_MAX_LEN) або на пряму ціну, а тут 916 знаків і ціни немає.

    Дві половини обов'язкові: пропозиція послуги В ЗАГОЛОВКУ (перші
    SERVICE_AD_HEAD знаків) і контакт (телефон, @нік або заклик звернутись).
    Саме заголовок: телефон у кінці роз'яснювальної статті про житлові
    сертифікати — не реклама, такі пости читачам потрібні.
    """
    pats = getattr(config, "SERVICE_AD_PATTERNS", None)
    if not pats:
        return False
    vis = re.sub(r"\s+", " ", visible(text))
    low = vis.lower()
    phone = re.search(r"(?<!\d)(?:\+?3?8)?0\s*\(?\d{2}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)", vis)
    nick = re.search(r"@[a-zA-Z_][a-zA-Z0-9_]{3,}", vis)
    call = re.search(r"\b(зв'?язатися|связаться|звоните|дзвоніть|телефонуйте|звертайтесь|"
                     r"обращайтесь|пишіть|пишите|напишіть|напишите|замовити|заказать)\b", low)
    contact = any(re.search(p, low) for p in getattr(config, "SERVICE_AD_CONTACT", []))
    if phone or nick or call or contact:
        head = low[:getattr(config, "SERVICE_AD_HEAD", 250)]
        for p in pats:
            m = re.search(p, head)
            if m:
                return m.group(0).strip()
        # Реклама в хвості статті (02.11.2026): заголовок чистий, продавець — у кінці.
        for p in getattr(config, "SERVICE_AD_ANYWHERE", []):
            m = re.search(p, low)
            if m:
                return m.group(0).strip()
    # Голий телефон замість новини — «- 0509167723» під фотографією: MIN_LENGTH
    # його не бере, бо картинка поріг довжини обходить.
    if phone and bare_len(text) < getattr(config, "SERVICE_AD_PHONE_MAX", 60):
        return "сам лише телефон"
    return False


def is_aid_notice(text):
    """Оголошення для ВПО: видача гумдопомоги, хаби, безоплатні послуги за записом.

    09.10.2026, вказівка судді. Хаби ВПО Добропілля пишуть за одним каркасом
    (AID_NOTICE_PATTERNS). Слово «гуманітарна» саме по собі — не ознака: новини
    про допомогу Олешкам чи США лишаються.
    """
    vis = re.sub(r"\s+", " ", visible(text)).lower()
    # Безоплатні послуги для переселенців (консультації, соцперукарня) — той самий жанр.
    if re.search(getattr(config, "VPO_SERVICE_CONTEXT", r"\bвпо\b"), vis):
        for p in getattr(config, "VPO_SERVICE_PATTERNS", []):
            m = re.search(p, vis)
            if m:
                return m.group(0).strip()
    if not re.search(getattr(config, "AID_NOTICE_CONTEXT", r"гуманітарн"), vis):
        return False
    for p in getattr(config, "AID_NOTICE_PATTERNS", []):
        m = re.search(p, vis)
        if m:
            return m.group(0).strip()
    return False


def is_outage_notice(text):
    """Графік відключень світла: оголошення про режим енергосистеми.

    26.10.2026, вказівка судді «Новинар прибери новини з графіком відключення світла».
    Ознака — зв'язка з OUTAGE_PATTERNS у тексті про електрику (OUTAGE_CONTEXT); слово
    «графік» саме по собі нічого не ріже. Лишаються: звістка про атаку, у якій атаку
    названо раніше за режим відключень (OUTAGE_ATTACK_EXEMPT), пост про жертви і довга
    аналітика, де режим згадано не на початку. Повертає збіг або порожній рядок.
    """
    vis = re.sub(r"\s+", " ", visible(text)).lower()
    if not re.search(getattr(config, "OUTAGE_CONTEXT", r"$^"), vis):
        return ""
    best = None
    for name, p in getattr(config, "OUTAGE_PATTERNS", []):
        m = re.search(p, vis)
        if m and (best is None or m.start() < best[1].start()):
            best = (name, m)
    if not best:
        return ""
    name, m = best
    if is_casualty_report(text):
        return ""
    if name in getattr(config, "OUTAGE_ATTACK_EXEMPT", ()) and \
            re.search(getattr(config, "OUTAGE_ATTACK", r"$^"), vis[:m.start()]):
        return ""
    if bare_len(text) > getattr(config, "OUTAGE_LONG_LEN", 600) and \
            m.start() > getattr(config, "OUTAGE_HEAD", 250):
        return ""
    return m.group(0).strip()


def is_statement(text):
    """Офіційна заява: дієслово мовлення І названий той, хто говорить.

    Знімає ТІЛЬКИ поріг CHANNEL_MIN_LENGTH. Заведена 12.09.2026: поріг Смолія
    (200 голих знаків) ставився проти сигналок, але ріс і на коротких справжніх
    новинах — «…заявив міністр фінансів Сергій Марченко» на 113 знаків.

    Самого дієслова замало. «рашисти заявили, що знищили МіГ-29 на аеродромі
    Васильків» — сигналка: після дієслова одразу підрядне («, що»), а перед ним
    загальне слово з малої. Тому дивимось поруч із дієсловом: посада зі списку
    або ім'я з великої літери — і хвіст після дієслова обриваємо на комі та «що».
    """
    verbs = getattr(config, "STATEMENT_VERBS", None)
    if not verbs:
        return False
    if bare_len(text) < getattr(config, "STATEMENT_MIN_LEN", 60):
        return False
    vis = re.sub(r"\s+", " ", visible(text)).strip()
    low = vis.lower()
    near = getattr(config, "STATEMENT_NEAR", 60)
    who = [w.lower() for w in getattr(config, "STATEMENT_WHO", [])]
    for v in verbs:
        for m in re.finditer(r"(?<![а-яіїєґёa-zA-ZА-ЯІЇЄҐЁ])%s(?![а-яіїєґёa-z])"
                             % re.escape(v.lower()), low):
            # Перед дієсловом — лише поточне речення, інакше велика літера
            # з попереднього робить заявою будь-що.
            перед = re.split(r"[.!?…]\s", vis[max(0, m.start() - near):m.start()])[-1]
            після = re.split(r"[,;:]|\bщо\b|\bчто\b",
                             vis[m.end():m.end() + near])[0]
            for шматок in (після, перед):
                low_ш = шматок.lower()
                if any(w in low_ш for w in who):
                    return v
                if re.search(r"\b[А-ЯІЇЄҐA-Z][а-яіїєґa-z'\u02bc-]{2,}", шматок):
                    return v
    return False


LETTERLESS = "без слів (лише емодзі чи картинка)"


def is_letterless(text):
    """Пост без жодного слова: «🤷‍♂» чи «+1710🐷» під картинкою.

    Вказівка судді 03.10.2026 — різати. Картинка знімала поріг довжини, тож
    такі пости йшли читачам (13 за 26.09–02.10, з них tgp_news/121030: канал
    виклав «🤷‍♂» з фото, а текст дописав за 25 хв). Щоб дописаний пізніше текст
    не пропадав, round_trip() запам'ятовує такий пост (bare_held) і відправляє
    його, щойно під ним з'являться слова."""
    if not getattr(config, "CUT_LETTERLESS", True):
        return False
    vis = visible(text)
    # Пост із самого посилання на статтю (serhii_flash/7518 — інтерв'ю на
    # «Суспільному») — не емодзі: читач відкриє статтю, лишаємо.
    if re.search(r"https?://", vis):
        return False
    return len(re.findall(r"[^\W\d_]", vis)) < getattr(config, "LETTERLESS_MIN", 3)


MEDIA_QUIP = "мем під фото"
OUTAGE = "графік відключень світла"   # причина відмови для is_outage_notice()


def is_media_quip(text, has_media, channel=None):
    """Репліка каналу під скріном чи відео: «Віримо?», «Літрій ще живий...».

    Вказівка судді 15.10.2026 — «меми з фото ріж». Картинка знімала поріг
    MIN_LENGTH, і такі пости йшли читачам (12 за 14–15.10). Короткий підпис
    під відео удару — це новина («Саратов. OZON Сгорел», «Бєлгородська ТЕЦ
    після всіх ударів.»), тому ріжемо лише коли ознаки новини немає:
    MEDIA_QUIP_NEWS, форма «Місто. …», жертви, влучання, NEWS_MARKERS, keep
    підписів каналу. Повертає підпис (до 40 знаків) або порожній рядок."""
    limit = getattr(config, "MEDIA_QUIP_MAX_LEN", 0)
    if not limit or not has_media or bare_len(text) >= limit:
        return ""
    vis = re.sub(r"\s+", " ", visible(text)).strip()
    if not vis or re.search(r"https?://", vis):
        return ""
    low = vis.lower()
    rule = getattr(config, "PHOTO_CAPTION_CHANNELS", {}).get(channel or "") or {}
    if any(k in low for k in rule.get("keep", [])):
        return ""
    if re.search(getattr(config, "MEDIA_QUIP_NEWS", r"$^"), low) or \
            re.search(getattr(config, "MEDIA_QUIP_PLACE", r"$^"), vis):
        return ""
    if any(starts_word(low, w) for w in getattr(config, "NEWS_MARKERS", [])):
        return ""
    if is_strike_report(text) or is_casualty_report(text):
        return ""
    return vis[:40]


REPLY_QUIP = "репліка-відповідь"


def is_reply_quip(text, has_media, is_reply, channel=None):
    """Коментар каналу відповіддю на власну новину (слово судді 21.10.2026).

    tgp_news/122471 «Якого прогресу? Віткофф перестав говорити російською і
    перейшов на англійську?», ShrikeNews/33481 «Будет забавно, если Маск…».
    Ріжемо лише відповідь без медіа, коротшу за REPLY_QUIP_MAX_LEN, де немає
    жодної ознаки новини (див. config). Повертає початок (до 40 знаків) або ""."""
    limit = getattr(config, "REPLY_QUIP_MAX_LEN", 0)
    if not limit or not is_reply or has_media or bare_len(text) >= limit:
        return ""
    vis = re.sub(r"\s+", " ", visible(text)).strip()
    if not vis or re.search(r"https?://", vis):
        return ""
    if re.match(r"[\U0001F1E6-\U0001F1FF]", re.sub(r"<[^>]+>", "", text or "").strip()):
        return ""                                   # прапор на початку — новина каналу
    low = vis.lower()
    rule = getattr(config, "PHOTO_CAPTION_CHANNELS", {}).get(channel or "") or {}
    if any(k in low for k in rule.get("keep", [])):
        return ""
    if re.search(getattr(config, "MEDIA_QUIP_NEWS", r"$^"), low) or \
            re.search(getattr(config, "MEDIA_QUIP_PLACE", r"$^"), vis) or \
            re.search(getattr(config, "REPLY_QUIP_SOURCE", r"$^"), vis):
        return ""
    if any(starts_word(low, w) for w in getattr(config, "NEWS_MARKERS", [])):
        return ""
    if is_strike_report(text) or is_casualty_report(text):
        return ""
    return vis[:40]


def is_stream_promo(text):
    """Анонс власного стріму чи ефіру каналу (вказівка судді 03.10.2026 — різати).

    zvizdecmanhustu/3621: «Напоминаю…: сегодня в 20:00 на YouTube 5-го канала
    стрим… вживую отвечаем на вопросы». Слово «ефір» саме по собі — звичайна
    новина («Армія TV тимчасово не виходить в ефір»), тому потрібна ще ознака
    запрошення поруч («напоминаю», «вживую», «новий ефір») і короткий пост:
    довгу аналітику з «детальніше — в новому ефірі» не чіпаємо."""
    if bare_len(text) > getattr(config, "STREAM_MAX_LEN", 450):
        return ""
    vis = re.sub(r"\s+", " ", visible(text).lower())
    near = getattr(config, "STREAM_NEAR", 150)
    for w in re.finditer(getattr(config, "STREAM_WORD", r"$^"), vis):
        okolo = vis[max(0, w.start() - near):w.end() + near]
        for pat in getattr(config, "STREAM_INVITE", []):
            m = re.search(pat, okolo)
            if m:
                return m.group(0)
    return ""


def is_strike_report(text):
    """Влучання в названий об'єкт: «Нанесений удар по Північному мосту».

    Знімає ТІЛЬКИ поріг CHANNEL_MIN_LENGTH, як і is_statement(). Вказівка судді
    03.10.2026: удар по Північному мосту в Києві (smolii_ukraine/168826–168828,
    34–68 знаків) зрізало як закоротке, і читачі його не отримали. Сигналку
    («Бровари. Виліз шахед», «Збитий.») це не пропускає: потрібні разом слово
    влучання і назва об'єкта. Оперативку далі ріже is_alert() на загальних
    підставах."""
    low = visible(text).lower()
    hit = re.search(getattr(config, "STRIKE_HIT", r"$^"), low)
    if not hit or re.search(getattr(config, "STRIKE_NOT", r"$^"), low):
        return ""
    obj = re.search(getattr(config, "STRIKE_OBJECT", r"$^"), low)
    return "%s … %s" % (hit.group(0).strip(), obj.group(0).strip()) if obj else ""


def is_casualty_report(text):
    """Жертви: «Прилуки. Вже 4 загиблих», «Двоє постраждалих у Соломʼянському районі».

    Знімає ТІЛЬКИ поріг CHANNEL_MIN_LENGTH, як is_statement() і is_strike_report().
    Вказівка судді 08.10.2026: за добу поріг Смолія зрізав 12 постів про жертви,
    серед них першу звістку про удар по Прилуках (169705, 155 знаків, з фото) —
    інші канали дали Прилуки на 3,5 год пізніше. Сигналку слово про жертви
    не пропускає: його в ній немає. Оперативку далі ріже is_alert()."""
    low = re.sub(r"\s+", " ", visible(text).lower())
    neg_before = getattr(config, "CASUALTY_NEG_BEFORE", r"$^")
    neg_after = getattr(config, "CASUALTY_NEG_AFTER", r"$^")
    for m in re.finditer(getattr(config, "CASUALTY_WORDS", r"$^"), low):
        # «Постраждалих немає», «без жертв», «ніхто не постраждав» — це навпаки.
        if re.search(neg_before, low[max(0, m.start() - 15):m.start()]) or \
                re.search(neg_after, low[m.end():m.end() + 25]):
            continue
        return m.group(0).strip()
    return ""


def is_gambling_ad(low, vis, text):
    """«Букмекер»/«казино» — реклама лише в короткому пості або поруч з її ознакою.

    Повертає слово-ознаку або None. У довгій новині ці слова — звичайна лексика:
    «рекрутинг просадил букмекерский рынок» (ShrikeNews/33035, 03.10.2026)."""
    # Дефіс перед словом дозволено: «онлайн-казино» — найчастіша форма реклами,
    # а starts_word() його не бачила (і старе стоп-слово теж).
    def hit(t, w):
        return re.search(r"(?<![\w'’])" + re.escape(w), t) is not None
    word = next((w for w in getattr(config, "GAMBLING_SOFT", [])
                 if hit(low, w) or hit(vis, w)), None)
    if not word:
        return None
    if bare_len(text) <= getattr(config, "GAMBLING_SOFT_MAX_LEN", 300):
        return word
    cue = next((c for c in getattr(config, "GAMBLING_AD_CUES", [])
                if starts_word(low, c) or starts_word(vis, c)), None)
    return "%s + %s" % (word, cue) if cue else None


def passes_filters(text, has_media, channel=None, is_reply=False, reply_text=""):
    if is_service(text):
        return False, "службова позначка"
    if is_letterless(text):
        return False, LETTERLESS
    stream = is_stream_promo(text)
    if stream:
        return False, "анонс стріму («%s»)" % stream
    hello = is_greeting(text)
    if hello:
        return False, "побажання («%s»)" % hello
    thanks = is_thanks(text)
    if thanks:
        return False, "подяка («%s»)" % thanks
    toll = is_daily_toll(text)
    if toll:
        return False, "щоденна зведена статистика («%s»)" % toll
    tally = is_loss_tally(text)
    if tally:
        return False, "підрахунок втрат («%s»)" % tally
    low = flat(text).lower()
    theme = off_topic(low, channel)
    if theme:
        return False, "не наша тема («%s»)" % theme
    # Довжину міряємо по голому тексту: теги й емодзі в поріг не рахуються
    # (bare_len; до 11.09.2026 рахувались, і 34 знаки проходили за 40).
    floor = getattr(config, "CHANNEL_MIN_LENGTH", {}).get(channel or "")
    if floor and bare_len(text) < floor and not is_statement(text) \
            and not is_strike_report(text) and not is_casualty_report(text):
        return False, "закоротке для цього каналу"
    marker = is_alert(text)
    if marker:
        return False, "оперативка («%s»)" % marker
    money = is_fundraising(text)
    if money:
        return False, "збір грошей"
    tail = is_fundraising_tail(text)
    if tail:
        return False, "хвіст збору («%s»)" % tail
    # Відповідь каналу на власний збір: реквізити лише в цитаті над постом (01.11.2026).
    quote = is_reply_to_fundraising(reply_text) if is_reply else None
    if quote:
        return False, "%s («%s»)" % (REPLY_FUNDRAISING, quote)
    plea = is_support_plea(text)
    if plea:
        return False, "прохання про підтримку («%s»)" % plea
    promo = is_channel_promo(text)
    if promo:
        return False, "реклама чужого каналу"
    if is_channel_folder_promo(text):
        return False, "реклама чужих каналів (папка t.me/addlist)"
    vpromo = is_video_promo(text)
    if vpromo:
        return False, "анонс чи порада ролика («%s»)" % vpromo
    holiday = is_holiday_greeting(text)
    if holiday:
        return False, "привітання зі святом («%s»)" % holiday
    sub = is_channel_subscribe_promo(text, channel)
    if sub:
        return False, "реклама чужого каналу («%s» + посилання на канал)" % sub
    invite = is_channel_invite_ad(text)
    if invite:
        return False, "реклама чужого каналу («%s» + запрошення)" % invite
    link_ad = is_link_ad(text, channel)
    if link_ad:
        return False, "реклама за посиланням («%s»)" % link_ad
    ad = is_ad(text)
    if ad:
        return False, "реклама послуг («%s»)" % ad
    service = is_service_ad(text)
    if service:
        return False, "оголошення послуг («%s»)" % service
    aid = is_aid_notice(text)
    if aid:
        return False, "допомога для ВПО («%s»)" % aid
    outage = is_outage_notice(text)
    if outage:
        return False, "%s («%s»)" % (OUTAGE, outage)
    caption = is_photo_caption(text, has_media, channel)
    if caption:
        return False, "підпис під фото («%s»)" % caption
    # Після промо і зборів, а не перед ними: «Рекомендую канал колеги» — це
    # реклама, і причину читач має бачити саме таку. Сюди доходить те, від чого
    # після зняття підпису не лишилось новини взагалі.
    if signature_only(text, channel or ""):
        return False, "сам лише підпис каналу"
    quip = is_media_quip(text, has_media, channel)
    if quip:
        return False, "%s («%s»)" % (MEDIA_QUIP, quip)
    quip = is_reply_quip(text, has_media, is_reply, channel)
    if quip:
        return False, "%s («%s»)" % (REPLY_QUIP, quip)
    # Звіряємо і сирий текст, і текст без розмітки. Сирий потрібен, бо
    # «send.monobank» сидить у href; текст без розмітки — бо фразу рве тег:
    # «УВАГА,ЗАЛИШИЛОСЯ</b> <b>ЗІБРАТИ 10 000 ГРН» стоп-словом «залишилося
    # зібрати» не ловилось узагалі (22.08.2026, збір zvizdecmanhustu/3418).
    vis = visible(text).lower()
    for w in config.STOP_WORDS:
        wl = w.lower()
        if starts_word(low, wl) or starts_word(vis, wl):
            return False, "стоп-слово «%s»" % w
    soft = is_gambling_ad(low, vis, text)
    if soft:
        return False, "азартна реклама («%s»)" % soft
    if config.KEYWORDS and not any(word_in(low, k) for k in config.KEYWORDS):
        return False, "немає ключових слів"
    if not has_media and bare_len(text) < config.MIN_LENGTH:
        return False, "закоротке"
    return True, ""


def in_quiet_hours():
    if not config.QUIET_HOURS:
        return False
    start, end = config.QUIET_HOURS
    h = datetime.now().hour
    return (start <= h or h < end) if start > end else (start <= h < end)


# ─────────────────────────────  читання каналу  ─────────────────────────────

KEEP_TAGS = {"b", "strong", "i", "em", "u", "s", "del", "code", "pre", "a"}


def clean_html(node):
    """Перетворюємо розмітку каналу на ту, яку розуміє Telegram."""
    if node is None:
        return ""
    raw = node.decode_contents()
    raw = re.sub(r"<br\s*/?>", "\n", raw)
    raw = re.sub(r"</?(div|p)[^>]*>", "\n", raw)
    raw = re.sub(r'<a[^>]*href="\?q=[^"]*"[^>]*>(.*?)</a>', r"\1", raw, flags=re.S)
    raw = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", raw, flags=re.S)
    raw = re.sub(r"<tg-spoiler[^>]*>(.*?)</tg-spoiler>", r"\1", raw, flags=re.S)

    def strip_tag(m):
        closing, tag, attrs = m.group(1), m.group(2).lower(), m.group(3)
        if tag not in KEEP_TAGS:
            return ""
        if closing:
            return "</%s>" % tag
        if tag == "a":                       # у посилання лишаємо тільки адресу
            href = re.search(r'href="([^"]*)"', attrs)
            if not href or not href.group(1).startswith("http"):
                return ""
            return '<a href="%s">' % href.group(1)
        return "<%s>" % tag                  # решті тегів атрибути ні до чого

    raw = re.sub(r"<(/?)(\w[\w-]*)((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>", strip_tag, raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def message_text_node(box):
    """Текст самого поста.

    Коли пост — відповідь на інший, у розмітці ПЕРШОЮ йде урізана цитата
    того допису (`js-message_reply_text`, обривається на «…»), і лише за
    нею — власний текст (`js-message_text`). Брати перше-ліпше не можна:
    саме через це новини з «Аналітики фронту» приходили обрізаними."""
    return (box.select_one(".tgme_widget_message_text.js-message_text")
            or box.select_one(".tgme_widget_message_text:not(.js-message_reply_text)"))


def reply_quote(box):
    """Цитата допису, на який відповідає пост, — або порожньо.

    Власний текст поста її не містить (message_text_node), а відповідь на збір без неї не
    впізнати: реквізити бувають лише в цитаті (tgp_news/123479, 01.11.2026)."""
    node = box.select_one(".tgme_widget_message_reply .js-message_reply_text")
    return clean_html(node) if node else ""


def fetch_channel(channel):
    """Повертає (назва каналу, список постів). Пости — від старіших до новіших."""
    url = "https://t.me/s/%s" % channel
    r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")

    title_el = soup.select_one(".tgme_channel_info_header_title span") or \
        soup.select_one(".tgme_header_title span")
    title = title_el.get_text(strip=True) if title_el else channel

    posts = []
    for box in soup.select(".tgme_widget_message"):
        data_post = box.get("data-post") or ""
        m = re.search(r"/(\d+)$", data_post)
        if not m:
            continue
        pid = int(m.group(1))

        text = cut_signature(cut_donation(clean_html(message_text_node(box))),
                             channel)

        photo = None
        ph = box.select_one(".tgme_widget_message_photo_wrap")
        if ph and ph.get("style"):
            mm = re.search(r"url\('([^']+)'\)", ph["style"])
            if mm:
                photo = mm.group(1)
        if not photo:
            vt = box.select_one(".tgme_widget_message_video_thumb")
            if vt and vt.get("style"):
                mm = re.search(r"url\('([^']+)'\)", vt["style"])
                if mm:
                    photo = mm.group(1)

        vid = box.select_one("video.tgme_widget_message_video")
        video_url = vid.get("src") if vid else None
        # У списку постів частина відео віддається лише обкладинкою, без <video>.
        # Такий пост — теж відео: посилання дістанемо з окремої сторінки.
        player = box.select_one(".tgme_widget_message_video_player")
        has_video = bool(vid or player or
                         box.select_one(".tgme_widget_message_video_thumb"))
        # Telegram сам позначає частину відео як недоступні для вебу —
        # такі не віддає ні тут, ні на сторінці поста. Лишається посилання.
        web_blocked = bool(player and "not_supported" in (player.get("class") or []))
        is_gif = bool(box.select_one(".tgme_widget_message_gif"))
        is_round = bool(box.select_one(".tgme_widget_message_roundvideo"))
        dur = box.select_one(".message_video_duration")

        when = box.select_one("time")
        posts.append({
            "id": pid,
            "channel": channel,
            "text": text,
            "photo": photo,
            "video": has_video,
            "video_url": video_url,
            "video_blocked": web_blocked and not video_url,
            "gif": is_gif,
            "round": is_round,
            "duration": dur.get_text(strip=True) if dur else "",
            "link": "https://t.me/%s/%s" % (channel, pid),
            "when": when.get("datetime") if when else "",
            # Відповідь на інший пост: t.me показує над текстом цитату того допису.
            "reply": bool(box.select_one(".tgme_widget_message_reply")),
            "reply_text": reply_quote(box),
        })
    posts.sort(key=lambda p: p["id"])
    return title, posts


# ─────────────────────────────  надсилання  ─────────────────────────────

def person_name(user_id, username=""):
    """Ім'я людини для сповіщень: спершу з налаштувань, тоді юзернейм, тоді номер."""
    name = getattr(config, "NAMES", {}).get(int(user_id or 0))
    if name:
        return name
    if username:
        return "@" + username
    return str(user_id)


def person_voc(user_id, username=""):
    """Кличний відмінок із NAMES_VOCATIVE. Без нього — звичайне ім'я."""
    voc = getattr(config, "NAMES_VOCATIVE", {}).get(int(user_id or 0))
    return voc or person_name(user_id, username).lstrip("@")


def drop_reader(chat_id, why=""):
    """Людина заблокувала бота або видалила себе — знімаємо з потоку,
    щоб не гримати в зачинені двері. Повернеться командою /start."""
    o = owner()
    with db() as c:
        row = c.execute("SELECT username, is_owner FROM people WHERE user_id = ?",
                        (chat_id,)).fetchone()
        if not row:
            return
        c.execute("UPDATE people SET active = 0 WHERE user_id = ?", (chat_id,))
    who = person_name(chat_id, row["username"])
    log.warning("знято з потоку %s: %s", who, why[:60])
    if o and str(o["user_id"]) != str(chat_id):
        try:
            requests.post(API + "sendMessage", timeout=30, data={
                "chat_id": o["user_id"], "parse_mode": "HTML",
                "text": "ℹ️ <b>%s</b> більше не отримує новини — заблокував бота "
                        "або видалив чат. Захоче назад — хай напише боту /start."
                        % html_mod.escape(who)})
        except Exception:
            pass


def wants_silence(chat_id):
    """Власниці — зі звуком (щоб бачила, що бот живий), читачам — тихо."""
    o = owner()
    if o and str(chat_id) == str(o["user_id"]):
        return bool(getattr(config, "SILENT_OWNER", False))
    return bool(getattr(config, "SILENT_READERS", True))


def api(method, **params):
    if method in ("sendMessage", "sendPhoto") and "disable_notification" not in params:
        params["disable_notification"] = wants_silence(params.get("chat_id"))
    for attempt in range(3):
        try:
            r = requests.post(API + method, data=params, timeout=60)
            j = r.json()
            if j.get("ok"):
                if method == "sendMessage":
                    mirror_note(params.get("chat_id"), j["result"])
                return j["result"]
            desc = j.get("description", "")
            if "message is not modified" in desc.lower():
                # Telegram каже: текст і так такий. Для нас це успіх, а не
                # збій: push_edit() править частини по черзі, і None тут рвав
                # цикл — друга частина довгого поста лишалась старою назавжди
                # (05.09.2026: 5 таких правок за три доби).
                return {"not_modified": True}
            if j.get("error_code") in (400, 403) and params.get("chat_id"):
                low = desc.lower()
                if ("blocked" in low or "chat not found" in low
                        or "user is deactivated" in low or "bot was kicked" in low):
                    drop_reader(params["chat_id"], desc)
                    return None
            if j.get("error_code") == 429:
                wait = j.get("parameters", {}).get("retry_after", 5)
                log.warning("ліміт Telegram, чекаю %s с", wait)
                time.sleep(wait + 1)
                continue
            log.warning("%s не вдався: %s", method, desc)
            return None
        except Exception as e:
            log.warning("%s зірвався (%s), спроба %s", method, e, attempt + 1)
            time.sleep(3)
    return None


def grab_photo(url):
    """Telegram не ходить по адресах каналу сам — тягнемо картинку своїми руками."""
    if not url:
        return None
    # 05.11.2026: CDN telesco.pe віддає 500, а той самий адрес за кілька годин — 200
    # (dobropillya_td/72472, yigal_levin/103166 пішли без картинки). 404 не повторюємо:
    # адреса справді немає. Паузи — config.PHOTO_RETRY_PAUSES.
    pauses = list(getattr(config, "PHOTO_RETRY_PAUSES", [])) + [None]
    for pause in pauses:
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Referer": "https://t.me/"},
                             timeout=30)
            r.raise_for_status()
            if not r.headers.get("content-type", "").startswith("image"):
                return None
            if len(r.content) > 9 * 1024 * 1024:      # ліміт Telegram на фото
                log.info("картинка завелика (%s КБ) — шлю без неї", len(r.content) // 1024)
                return None
            return r.content
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if pause is None or (code is not None and code < 500):
                log.info("картинка не завантажилась: %s", e)
                return None
            log.info("картинка: збій %s, повтор за %s с", code or type(e).__name__, pause)
            time.sleep(pause)
    return None


def resolve_video(post):
    """Якщо в списку відео без посилання — беремо його зі сторінки самого поста."""
    if post.get("video_url") or post.get("_vresolved") or post.get("video_blocked"):
        return post.get("video_url")
    post["_vresolved"] = True
    link = post.get("link") or ""
    m = re.search(r"t\.me/([^/]+)/(\d+)", link)
    if not m:
        return None
    try:
        r = requests.get("https://t.me/%s/%s?embed=1" % (m.group(1), m.group(2)),
                         headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        vid = soup.select_one("video.tgme_widget_message_video")
        if vid and vid.get("src"):
            post["video_url"] = vid["src"]
            if soup.select_one(".tgme_widget_message_gif"):
                post["gif"] = True
            log.info("посилання на відео дотягнуто зі сторінки поста")
            return post["video_url"]
    except Exception as e:
        log.info("сторінка поста не відповіла: %s", e)
    return None


def grab_video(url):
    """Тягнемо саме відео. Завелике — відмовляємось, піде обкладинка."""
    if not url:
        return None
    limit = getattr(config, "VIDEO_MAX_MB", 45)
    # 07.11.2026: той самий CDN 500, що й у картинок (dobropillya_td/72547, yigal_levin/103251
    # пішли обкладинкою). Повторюємо 5xx і обрив; 404 і тайм-аут — ні (тайм-аут уже 180 с,
    # ще два з'їли б пів зміни). Паузи — config.VIDEO_RETRY_PAUSES, [] = одна спроба.
    pauses = list(getattr(config, "VIDEO_RETRY_PAUSES", [])) + [None]
    for pause in pauses:
        try:
            head = requests.head(url, headers={"User-Agent": UA, "Referer": "https://t.me/"},
                                 timeout=25, allow_redirects=True)
            size = int(head.headers.get("content-length") or 0)
            if size and size > limit * 1048576:
                log.info("відео завелике (%.1f МБ) — шлю обкладинку", size / 1048576.0)
                return None
            r = requests.get(url, headers={"User-Agent": UA, "Referer": "https://t.me/"},
                             timeout=180)
            r.raise_for_status()
            if len(r.content) > limit * 1048576:
                return None
            return r.content
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if (pause is None or (code is not None and code < 500)
                    or isinstance(e, requests.Timeout)):
                log.info("відео не завантажилось: %s", e)
                return None
            log.info("відео: збій %s, повтор за %s с", code or type(e).__name__, pause)
            time.sleep(pause)
    return None


def send_media(uid, method, field, blob, filename, mime, caption, file_id=None):
    """Надсилаємо файл. Повертає file_id — щоб решті читачів не качати знову."""
    global LAST_MEDIA_MSG
    for attempt in range(2):
        try:
            if file_id:
                r = requests.post(API + method, timeout=120, data={
                    "chat_id": uid, field: file_id, "caption": caption,
                    "parse_mode": "HTML",
                    "disable_notification": wants_silence(uid)})
            else:
                r = requests.post(API + method, timeout=300,
                                  data={"chat_id": uid, "caption": caption,
                                        "parse_mode": "HTML",
                                        "disable_notification": wants_silence(uid)},
                                  files={field: (filename, blob, mime)})
            j = r.json()
            if j.get("ok"):
                res = j["result"]
                LAST_MEDIA_MSG = res.get("message_id")
                mirror_note(uid, res)
                got = res.get(field) or res.get("document")
                if isinstance(got, list):
                    got = got[-1]
                return (got or {}).get("file_id", "") if isinstance(got, dict) else ""
            if j.get("error_code") == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            log.warning("%s не вдався: %s", method, j.get("description"))
            return None
        except Exception as e:
            log.warning("%s зірвався: %s", method, e)
            time.sleep(3)
    return None


def send_photo(uid, blob, caption):
    for attempt in range(2):
        try:
            r = requests.post(API + "sendPhoto",
                              data={"chat_id": uid, "caption": caption,
                                    "parse_mode": "HTML",
                                    "disable_notification": wants_silence(uid)},
                              files={"photo": ("news.jpg", blob, "image/jpeg")},
                              timeout=120)
            j = r.json()
            if j.get("ok"):
                return True
            if j.get("error_code") == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            log.warning("sendPhoto не вдався: %s", j.get("description"))
            return False
        except Exception as e:
            log.warning("sendPhoto зірвався: %s", e)
            time.sleep(3)
    return False


def cut_pos(body, room):
    """Де саме різати: межа абзацу чи речення, ніколи не всередині тега."""
    if len(body) <= room:
        return len(body)
    cut = body[:room]
    lt, gt = cut.rfind("<"), cut.rfind(">")
    if lt > gt:                             # ліміт випав усередину тега
        cut = cut[:lt]
    for sep in ("\n\n", "\n", ". ", "! ", "? ", "… ", "; ", ", ", " "):
        i = cut.rfind(sep)
        if i > len(cut) * 0.45:             # не ріжемо надто коротко
            return i + len(sep)
    if cut:
        return len(cut)
    # Сюди потрапляємо, коли сам тег довший за ліміт — приміром величезне
    # посилання на початку поста. Різати всередині тега не можна, а віддати
    # нуль означає, що розріз не зсунеться і цикл нарубає порожніх частин.
    # Тому відступаємо до кінця тега: перевищимо ліміт на довжину href, зате
    # зрушимо з місця (Telegram href у довжину повідомлення не рахує).
    end = body.find(">", lt if lt >= 0 else 0)
    if end == -1:
        return len(body)
    # Стати одразу за тегом мало: тоді в частині сам лише тег, і читач
    # отримає порожнє повідомлення. Перескочивши тег, добираємо ще тексту.
    return end + 1 + cut_pos(body[end + 1:], room)


def smart_cut(body, room):
    """Обрізаний текст і ознака, чи різали взагалі."""
    body = (body or "").strip()
    pos = cut_pos(body, room)
    if pos >= len(body):
        return body, False
    return close_tags(body[:pos].rstrip()), True


def open_stack(fragment):
    """Які теги лишились відкритими на місці розрізу (з їхніми атрибутами)."""
    stack = []
    for m in re.finditer(r"<(/?)(\w[\w-]*)([^>]*)>", fragment):
        closing, tag = m.group(1), m.group(2).lower()
        if tag not in KEEP_TAGS:
            continue
        if closing:
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == tag:
                    stack.pop(i)
                    break
        else:
            stack.append((tag, m.group(0)))
    return stack


def split_messages(title, body, link, first_limit, rest_limit=4096, max_parts=8,
                   force_header=False):
    """Ріжемо довгий пост на кілька повідомлень, не втрачаючи ані слова.

    Розрив може випасти всередину <b> чи <a> — тому на місці розрізу теги
    закриваємо, а на початку наступної частини відкриваємо знову."""
    head = channel_header(title, "\n\n", force=force_header)
    tail = '\n\n<a href="%s">↗ оригінал</a>' % link
    body = (body or "").strip()
    parts, rest, carry = [], body, ""

    while True:
        first = not parts
        prefix = head if first else ""
        limit = (first_limit if first else rest_limit) - len(prefix) - len(tail) - 30
        piece = carry + rest
        if len(piece) <= limit:
            parts.append(prefix + piece)
            break
        if len(parts) + 1 >= max_parts:
            # Довше вже не ріжемо, але й за межу лізти не можна:
            # обрізаємо останню частину й кажемо, де читати решту.
            pos = cut_pos(piece, limit - 40)
            raw = piece[:pos].rstrip()
            stack = open_stack(raw)
            parts.append(prefix + raw
                         + "".join("</%s>" % t for t, _ in reversed(stack))
                         + "\n\n<i>…решта за посиланням</i>")
            break
        pos = cut_pos(piece, limit)
        if pos <= 0:                        # запобіжник: розріз не зсунувся
            parts.append(prefix + piece)    # краще одне довге, ніж вісім порожніх
            break
        raw = piece[:pos].rstrip()
        stack = open_stack(raw)
        closed = raw + "".join("</%s>" % t for t, _ in reversed(stack))
        parts.append(prefix + closed)
        carry = "".join(full for _, full in stack)
        rest = piece[pos:].lstrip()
        if len(carry) > 300:
            # Величезний href (буває на початку поста) тягнути в кожну частину
            # немає сенсу. Тег не переносимо — тоді й його закривач у залишку
            # стає сиротою, а на сиротах Telegram відбиває все повідомлення.
            for tag, _ in stack:
                rest = rest.replace("</%s>" % tag, "", 1)
            carry = ""
        if not rest:
            break

    parts[-1] += tail
    if len(parts) > 1:
        parts = ["%s\n\n<i>%s з %s</i>" % (p, i + 1, len(parts)) if i < len(parts) - 1
                 else p for i, p in enumerate(parts)]
    return parts


def channel_header(title, sep, force=False):
    """Рядок «📡 Назва каналу» над новиною — або нічого.

    05.09.2026, вказівка судді: назву каналу зверху не писати. Канал і так
    видно з посилання «↗ оригінал» унизу. Вимикач — CHANNEL_HEADER у config."""
    if not force and not getattr(config, "CHANNEL_HEADER", True):
        return ""
    return "📡 <b>%s</b>%s" % (html_mod.escape(short_title(title)), sep)


def short_title(title):
    """Коротке ім'я каналу для заголовка.

    Канали люблять писати в назві перелік міст чи гасло — у заголовку новини
    це зайве. Беремо частину до роздільника й обрізаємо."""
    t = (title or "").strip()
    for sep in (":", "|", "—", "–", "•", " l ", " — "):
        if sep in t:
            head = t.split(sep)[0].strip()
            if len(head) >= 4:
                t = head
                break
    if len(t) > 40:
        t = t[:40].rsplit(" ", 1)[0] + "…"
    return t


def build_text(title, body, link, limit):
    head = channel_header(title, "")
    tail = '\n\n<a href="%s">↗ оригінал</a>' % link
    body, was_cut = smart_cut(body, limit - len(head) - len(tail) - 40)
    if was_cut:
        body += "\n\n<i>…далі за посиланням</i>"
    return head + ("\n\n" + body if body else "") + tail


def close_tags(s):
    """Після обрізки закриваємо теги, що лишились відкритими."""
    opened = []
    for m in re.finditer(r"<(/?)(\w+)[^>]*>", s):
        tag = m.group(2).lower()
        if tag not in KEEP_TAGS:
            continue
        if m.group(1):
            if opened and opened[-1] == tag:
                opened.pop()
            elif tag in opened:
                opened.remove(tag)
        else:
            opened.append(tag)
    s = re.sub(r"<[^>]*$", "", s)          # прибрати обірваний тег
    return s + "".join("</%s>" % t for t in reversed(opened))


# ───────────────  канал виправив уже надіслану новину  ───────────────

LAST_MEDIA_MSG = None       # номер останнього повідомлення з файлом

# ── Дзеркало для моста WhatsApp (27.09.2026) ────────────────────────────────
# Раніше міст на маку читав чат власниці з ботом під її акаунтом Telegram.
# Тепер бот сам віддає серверу моста те, що надіслав власниці: повідомлення
# Bot API як є (текст + entities, фото/відео байтами) — по SSH-ключу, який на
# сервері вміє лише покласти це в чергу. Сервер лежить — лишається в таблиці
# mirror і доїжджає наступним обходом (до MIRROR_KEEP_HOURS).
MIRROR = []
MIRROR_UID = None
MIRROR_KEEP_HOURS = 48
MIRROR_MAX_FILE = 20_000_000     # getFile Bot API більше не віддає
# Відкладені до тиші правки (mirror_hold): таблиця є й у init_db, а тут — для
# старої бази, яку sukho.py та перевірки відкривають без init_db.
MIRROR_WAIT_SQL = ("CREATE TABLE IF NOT EXISTS mirror_wait (channel TEXT, post_id INTEGER, "
                   "items TEXT, body TEXT, ts INTEGER, PRIMARY KEY (channel, post_id))")


def mirror_on():
    return bool(getattr(config, "MIRROR_KEY", "") and getattr(config, "MIRROR_HOST", ""))


def mirror_note(uid, res):
    if MIRROR_UID is None or not isinstance(res, dict) or not res.get("message_id"):
        return
    if str(uid) == str(MIRROR_UID):
        MIRROR.append(res)


def mirror_file(file_id):
    f = api("getFile", file_id=file_id)
    if not f or not f.get("file_path"):
        return None
    r = requests.get("https://api.telegram.org/file/bot%s/%s" % (config.BOT_TOKEN, f["file_path"]),
                     timeout=120)
    return r.content if r.ok else None



def mirror_pulse(ok, why=""):
    """Зовнішній пульс сервера (аудит № 7, Б12, 09.10.2026). Сторож тиші на сервері бачить, що замовк
    Новинар, а що ліг сам сервер — ніхто: він і є той, хто мав би сказати. Доставка дзеркала — єдиний
    зовнішній дотик до сервера, тож рахуємо її невдачі: MIRROR_ALARM_FAILS поспіль (не частіше однієї
    на MIRROR_ALARM_GAP_MIN хв) — лист власниці, один на весь збій; перша вдала доставка — «ожив».
    Стан — у таблиці state: база їде між змінами через кеш Actions. Пульс доставку не ламає ніколи."""
    try:
        _mirror_pulse(ok, why)
    except Exception as e:
        log.warning("пульс сервера: %s", e)


def _mirror_pulse(ok, why):
    need = int(getattr(config, "MIRROR_ALARM_FAILS", 3) or 0)
    owner_id = getattr(config, "OWNER_ID", 0)
    now = int(time.time())
    fails = int(get_state("mirror_fails", 0) or 0)
    if ok:
        if not fails:
            return
        since = int(get_state("mirror_fail_since", now) or now)
        if get_state("mirror_alarm") and owner_id:
            mins, first = max(1, (now - since) // 60), datetime.fromtimestamp(since).strftime("%d.%m %H:%M")
            if get_state("mirror_alarm_kind") == "wa":
                _pulse_say(owner_id, "✅ Новини знову доходять у WhatsApp (затримка %s хв, з %s)." % (mins, first))
            else:
                _pulse_say(owner_id, "✅ Сервер знову відповідає (не відповідав %s хв, з %s)." % (mins, first))
        for k in ("mirror_fails", "mirror_fail_last", "mirror_fail_since", "mirror_alarm", "mirror_alarm_kind"):
            set_state(k, "")
        log.info("пульс сервера: доставка пройшла, лічильник невдач скинуто")
        return
    last = int(get_state("mirror_fail_last", 0) or 0)
    if fails and now - last < int(getattr(config, "MIRROR_ALARM_GAP_MIN", 5)) * 60:
        return
    fails += 1
    set_state("mirror_fails", fails)
    set_state("mirror_fail_last", now)
    if fails == 1:
        set_state("mirror_fail_since", now)
    log.warning("пульс сервера: доставка не пройшла (%s з %s)", fails, need or "—")
    if need and fails >= need and not get_state("mirror_alarm") and owner_id:
        since = int(get_state("mirror_fail_since", now) or now)
        # 13.12.2026: «немає зв'язку» (ssh не під'єднався) — справді може лежати сервер; решта (передача
        # обірвалась, приймач відмовив) — сервер живий, не дійшла лише новина у WhatsApp. 12.12 о 20:35
        # обірвана передача картинки дала лист «під загрозою Оболонь, Практикант» — це лякало даремно.
        server = (why or "").startswith("немає зв'язку")
        first = datetime.fromtimestamp(since).strftime("%d.%m %H:%M")
        if server:
            text = ("⚠️ Сервер не відповідає: %s спроби поспіль не пройшли (перша — %s).\n"
                    "Новини Вам ідуть як завжди; під загрозою сервер — Оболонь, Практикант, ранкова "
                    "автоматика. Причина: %s." % (fails, first, why))
        else:
            text = ("⚠️ Новини не доходять у WhatsApp: %s спроби поспіль не пройшли (перша — %s).\n"
                    "Сервер на зв'язку — Оболонь, Практикант і автоматику це не зачіпає; у Telegram новини "
                    "йдуть як завжди, у WhatsApp підуть, щойно передача пройде. Причина: %s."
                    % (fails, first, why or "невідома"))
        if _pulse_say(owner_id, text):
            set_state("mirror_alarm", now)     # не вдалось надіслати — спробуємо з наступною невдачею
            set_state("mirror_alarm_kind", "server" if server else "wa")


def _pulse_say(uid, text):
    """Службовий лист власниці — повз дзеркало (воно ж саме й не доходить)."""
    global MIRROR_UID
    keep, MIRROR_UID = MIRROR_UID, None
    try:
        return api("sendMessage", chat_id=uid, text=text)
    finally:
        MIRROR_UID = keep


def mirror_store(msgs):
    import base64
    import json
    items = []
    for m in msgs:
        it = {"message_id": m["message_id"], "date": m.get("date") or int(time.time()),
              "text": m.get("text") or m.get("caption") or "",
              "entities": m.get("entities") or m.get("caption_entities") or []}
        media, ext = None, ""
        if m.get("photo"):
            media, ext = m["photo"][-1], ".jpg"
        elif m.get("video") or m.get("animation"):
            media, ext = m.get("video") or m.get("animation"), ".mp4"
        if media and (media.get("file_size") or 0) < MIRROR_MAX_FILE:
            try:
                blob = mirror_file(media["file_id"])
                if blob:
                    it["media_b64"], it["ext"] = base64.b64encode(blob).decode(), ext
            except Exception as e:
                log.warning("дзеркало: медіа %s не стягнулось (%s)", m["message_id"], e)
        items.append(it)
    with db() as c:
        c.execute("INSERT INTO mirror (payload, ts) VALUES (?, ?)",
                  (json.dumps({"items": items}, ensure_ascii=False), int(time.time())))
    mirror_push()


def mirror_push():
    """Відвантажити на сервер усе, що чекає. Мовчки нічого не губимо: збій — лишаємо."""
    if not mirror_on():
        return
    import subprocess
    import tempfile
    with db() as c:
        c.execute("DELETE FROM mirror WHERE ts < ?", (int(time.time()) - MIRROR_KEEP_HOURS * 3600,))
        rows = [dict(r) for r in c.execute("SELECT id, payload FROM mirror ORDER BY id")]
    if not rows:
        return
    d = tempfile.mkdtemp(prefix="mirror-")
    key, kh = os.path.join(d, "k"), os.path.join(d, "kh")
    try:
        with open(key, "w") as f:
            f.write(config.MIRROR_KEY.strip() + "\n")
        os.chmod(key, 0o600)
        with open(kh, "w") as f:
            f.write(getattr(config, "MIRROR_HOSTKEY", "") + "\n")
        for r in rows:
            try:
                p = subprocess.run(
                    ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                     "-o", "UserKnownHostsFile=" + kh, "-o", "StrictHostKeyChecking=yes",
                     "-o", "ConnectTimeout=15", config.MIRROR_HOST],
                    input=r["payload"].encode(), capture_output=True, timeout=90)
            except Exception as e:
                log.warning("дзеркало: сервер не відповів (%s), лишаю %s у черзі", e, len(rows))
                mirror_pulse(False, "передача новини обірвалась — за 90 с не дійшла до кінця"
                             if isinstance(e, subprocess.TimeoutExpired) else "немає зв'язку (%s)" % type(e).__name__)
                return
            if p.returncode != 0:
                err = p.stderr.decode(errors="replace")[-200:].strip()
                log.warning("дзеркало: сервер відмовив (%s: %s), лишаю в черзі", p.returncode, err)
                mirror_pulse(False, ("немає зв'язку" if p.returncode == 255 else
                                     "сервер відмовив, код %s" % p.returncode) + (": " + err if err else ""))
                return
            with db() as c:
                c.execute("DELETE FROM mirror WHERE id = ?", (r["id"],))
            log.info("дзеркало: віддано серверу %s", p.stdout.decode(errors="replace").strip())
        mirror_pulse(True)
    finally:
        for f in (key, kh):
            try:
                os.remove(f)
            except OSError:
                pass
        os.rmdir(d)


def plain(text):
    """Сам текст без розмітки: Telegram час від часу віддає ті самі слова
    трохи іншими тегами, а це не виправлення каналу."""
    return norm(re.sub(r"<[^>]+>", " ", text or ""))


def verbatim(text):
    """Текст без розмітки, але слово в слово: із розділовими знаками, регістром
    і посиланнями. plain() усе це знімає — і правка «затримали?» → «затримали!»
    або «не о 10:00, а о 10:30» лишалась непоміченою. Зайві пробіли й переноси
    рядків не рахуємо: канал міг просто переверстати абзац."""
    t = html_mod.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", t).strip()


def text_hash(text):
    """Відбиток тексту поста — за ним бачимо, що канал його переписав."""
    return hashlib.sha1(verbatim(text).encode("utf-8")).hexdigest()


def post_ref(post):
    """(канал, номер поста). Відлежаний сюжет номера не несе — беремо з посилання."""
    ch = post.get("channel") or ""
    pid = int(post.get("id") or 0)
    m = re.search(r"t\.me/([^/]+)/(\d+)", post.get("link") or "")
    if m:
        ch = ch or m.group(1)
        pid = pid or int(m.group(2))
    return ch, pid


def video_mark(post):
    """Позначка «відео за посиланням», яку дописуємо в кінець тексту."""
    if not post.get("video"):
        return ""
    if post.get("duration"):
        return "\n\n🎬 <i>відео (%s) — за посиланням нижче</i>" % post["duration"]
    return "\n\n🎬 <i>відео — за посиланням нижче</i>"


def remember_sent(post, title, uid, msgs, body="", first_limit=4096, suffix=""):
    """Запам'ятовуємо, чим саме віддали новину — щоб донести правку каналу."""
    if not getattr(config, "WATCH_EDITS", True):
        return
    ch, pid = post_ref(post)
    if not pid or not msgs:
        return
    now = int(time.time())
    with db() as c:
        c.execute("INSERT OR REPLACE INTO sent "
                  "(channel, post_id, title, hash, body, suffix, first_limit, ts) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (ch, pid, title, text_hash(post.get("text")), body, suffix,
                   int(first_limit), now))
        c.execute("DELETE FROM sent_msg WHERE channel = ? AND post_id = ? AND user_id = ?",
                  (ch, pid, uid))
        for mid, kind, part in msgs:
            c.execute("INSERT INTO sent_msg "
                      "(channel, post_id, user_id, message_id, part, kind) "
                      "VALUES (?,?,?,?,?,?)", (ch, pid, uid, mid, part, kind))


def edit_is_big(old, new):
    """Чи це справжнє виправлення, а не прибрана кома.

    Дрібницю правимо мовчки: у тексті вона з'явиться, але читача не смикаємо.
    Рахуємо по знаках, а не по словах: у короткій новині одне слово — це вже
    шоста частина тексту, а «протиправним» замість «правомірним» саме одним
    словом і робиться."""
    a, b = plain(old), plain(new)
    if a == b:
        return False
    if abs(len(b) - len(a)) >= getattr(config, "EDIT_NOTE_CHARS", 60):
        return True
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio < getattr(config, "EDIT_NOTE_RATIO", 0.97)


def edit_adds_news(versions, new):
    """Чи є в правці щось, чого міст іще не віддавав.

    У WhatsApp правка — це весь пост наново, тому мірка тут інша, ніж
    у edit_is_big: рахуємо лише слова, яких не було в ЖОДНІЙ уже відданій
    мосту версії. 04.10.2026 ShrikeNews/33034 пішов читачеві тричі
    (переформульоване речення, переставлений абзац), а 33041 удруге —
    канал стер дописане речення, і пішов дослівно перший текст. Нове число
    («загинули 3» → «5») несемо завжди: це саме те виправлення, заради
    якого правку й варто нести."""
    seen = set()
    for v in versions:
        seen.update(plain(v).split())
    fresh = [w for w in plain(new).split() if w not in seen]
    if any(ch.isdigit() for w in fresh for ch in w):
        return True
    # Те саме слово в іншій формі — не новина (08.10.2026, ShrikeNews/33117:
    # «насыпал персональных санкций … организаций» → «согласовал персональные
    # санкции … компаний» пішло читачеві повтором). Слово рахуємо свіжим, лише
    # коли нема жодного побаченого з тим самим початком; числа — як і були, цілком.
    k = getattr(config, "MIRROR_EDIT_STEM", 5)
    if k:
        stems = {w[:k] for w in seen}
        fresh = [w for w in fresh if w[:k] not in stems]
    return sum(len(w) + 1 for w in fresh) >= getattr(config, "MIRROR_EDIT_NEW_CHARS", 30)


def mirror_versions(row):
    """Усі версії поста, що вже пішли мосту: перша — та, що пішла новиною."""
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS mirror_ver "
                  "(channel TEXT, post_id INTEGER, body TEXT, ts INTEGER)")
        got = [r["body"] for r in c.execute(
            "SELECT body FROM mirror_ver WHERE channel = ? AND post_id = ? ORDER BY ts",
            (row["channel"], row["post_id"]))]
    return got or [row["body"] or ""]


def mirror_remember(row, versions, body=None):
    """Записуємо, що вже має міст. Без body — лише першу версію: правку не
    понесли, а sent.body зараз перепишеться на неї, і без цього запису
    наступна правка звірялась би не з тим, що читач бачив."""
    now = int(time.time())
    with db() as c:
        if not c.execute("SELECT 1 FROM mirror_ver WHERE channel = ? AND post_id = ?",
                         (row["channel"], row["post_id"])).fetchone():
            for v in versions:
                c.execute("INSERT INTO mirror_ver VALUES (?,?,?,?)",
                          (row["channel"], row["post_id"], v, now))
        if body is not None:
            c.execute("INSERT INTO mirror_ver VALUES (?,?,?,?)",
                      (row["channel"], row["post_id"], body, now))


def mirror_hold(row, versions, body, msgs, fresh=False):
    """Правку мосту не віддаємо одразу, а відкладаємо до тиші.

    Автор часто дописує пост шматками, і кожен шматок ішов читачеві всім
    постом наново: 04.10.2026 ShrikeNews/33054 — п'ять разів за годину,
    06.10 ShrikeNews/33088 — тричі за сім хвилин. Тепер кожна правка лише
    оновлює відкладене, а мосту йде одна, остання версія, коли пост
    MIRROR_EDIT_QUIET_MIN хвилин не мінявся (mirror_release; вказівка судді
    06.10.2026). Чи нести, вирішуємо там само, по останній версії: відкат
    до того, що читач вже бачив, так і лишиться мовчки.

    msgs — повідомлення власниці з цією версією: виправлені на місці
    (номер підмінить mirror_edit_items) або, якщо fresh, надіслані наново."""
    import json
    mirror_remember(row, versions)      # що має міст — поки sent.body не переписали
    now = int(time.time())
    with db() as c:
        c.execute(MIRROR_WAIT_SQL)
        if msgs:
            c.execute("INSERT OR REPLACE INTO mirror_wait (channel, post_id, items, body, ts) "
                      "VALUES (?,?,?,?,?)",
                      (row["channel"], row["post_id"],
                       json.dumps({"fresh": bool(fresh), "msgs": msgs}, ensure_ascii=False),
                       body, now))
            held = True
        else:
            # Власниці цю версію не віддали (на місці не лягла, а дрібна) —
            # нести нема чого, але пост досі міняється: тишу рахуємо заново.
            held = c.execute("UPDATE mirror_wait SET ts = ? WHERE channel = ? AND post_id = ?",
                             (now, row["channel"], row["post_id"])).rowcount > 0
    if held:
        log.info("дзеркало: правку %s/%s відклав до тиші (%s хв)", row["channel"],
                 row["post_id"], getattr(config, "MIRROR_EDIT_QUIET_MIN", 60))


def mirror_release(now=None):
    """Відлежані правки — мосту, коли пост MIRROR_EDIT_QUIET_MIN хвилин не мінявся.

    Несемо лише останню версію і лише тоді, коли в ній є нове проти всього,
    що міст уже віддав (edit_adds_news). Відкладене лежить у базі, тож
    переживає кінець зміни на GitHub і доїжджає наступною. Пауза власниці
    (/pause) тримає й правки."""
    if paused or not mirror_on():
        return 0
    import json
    now = int(time.time() if now is None else now)
    quiet = int(getattr(config, "MIRROR_EDIT_QUIET_MIN", 60)) * 60
    with db() as c:
        c.execute(MIRROR_WAIT_SQL)
        # Бот стояв добу — стару правку вже не несемо, як і check_edits по EDIT_HOURS.
        c.execute("DELETE FROM mirror_wait WHERE ts < ?",
                  (now - int(getattr(config, "EDIT_HOURS", 24)) * 3600,))
        ripe = [dict(r) for r in c.execute(
            "SELECT * FROM mirror_wait WHERE ts <= ? ORDER BY ts", (now - quiet,))]
    gone = 0
    for w in ripe:
        ch, pid = w["channel"], w["post_id"]
        with db() as c:
            c.execute("DELETE FROM mirror_wait WHERE channel = ? AND post_id = ?", (ch, pid))
            have = [r["body"] for r in c.execute(
                "SELECT body FROM mirror_ver WHERE channel = ? AND post_id = ? ORDER BY ts",
                (ch, pid))]
        if not have:
            log.info("дзеркало: правку %s/%s не несемо — версії моста вже стерто", ch, pid)
            continue
        if not edit_adds_news(have, w["body"]):
            log.info("дзеркало: правку %s/%s не несемо — нового тексту немає", ch, pid)
            continue
        got = json.loads(w["items"])
        msgs = got["msgs"] if got.get("fresh") else mirror_edit_items(got["msgs"])
        try:
            mirror_store(msgs)
            mirror_remember({"channel": ch, "post_id": pid}, have, w["body"])
            gone += 1
            log.info("дзеркало: правку %s/%s віддано мосту (%s повід.)", ch, pid, len(msgs))
        except Exception as e:
            log.warning("дзеркало: правку не записав (%s)", e)
    return gone


def push_edit(row, post, title):
    """Доводимо виправлення до тих, кому новина вже пішла."""
    with db() as c:
        msgs = [dict(r) for r in c.execute(
            "SELECT * FROM sent_msg WHERE channel = ? AND post_id = ? "
            "ORDER BY user_id, part", (row["channel"], row["post_id"]))]
    if not msgs:
        return False

    body = ((post.get("text") or "") + (row["suffix"] or "")).strip()
    parts = split_messages(title, body, post["link"],
                           first_limit=int(row["first_limit"] or 4096))
    changed = edit_is_big(row["body"] or "", body)
    big = changed and getattr(config, "EDIT_NOTICE", True)
    # Міст у WhatsApp правити надіслане не вміє, а повтор того самого
    # message_id сервер відкидає. Тому суттєву правку того, що пішло власниці,
    # віддаємо дзеркалу НОВИМ повідомленням (вказівка судді 03.10.2026) —
    # не одразу, а одну, останню, коли пост годину не мінявся (06.10.2026):
    # тут лише mirror_hold, несе mirror_release.
    owner = getattr(config, "OWNER_ID", 0)
    to_mirror, fresh = [], False
    # Тут не edit_is_big: виправлене число («3» → «5») для неї дрібниця за
    # обсягом, а читачеві без нього лишиться хибна цифра.
    versions = (mirror_versions(row)
                if mirror_on() and plain(row["body"] or "") != plain(body) else [])

    by_user = {}
    for m in msgs:
        by_user.setdefault(m["user_id"], []).append(m)

    done = 0
    for uid, mine in by_user.items():
        # Відрізаному (BLOCKED) не несемо й правок того, що він устиг отримати:
        # sent_msg пам'ятає його ще EDIT_HOURS після блокування (10.10.2026).
        if is_blocked(uid):
            continue
        mine.sort(key=lambda m: m["part"])
        # Правимо на місці лише тоді, коли частин рівно стільки ж:
        # інакше кінець новини лишиться від старої версії.
        fixed_in_place = len(parts) == len(mine)
        edited = []
        if fixed_in_place:
            for m, chunk in zip(mine, parts):
                if m["kind"] == "caption":
                    res = api("editMessageCaption", chat_id=uid,
                              message_id=m["message_id"], caption=chunk,
                              parse_mode="HTML")
                else:
                    res = api("editMessageText", chat_id=uid,
                              message_id=m["message_id"], text=chunk,
                              parse_mode="HTML", disable_web_page_preview=True)
                if res is None:
                    fixed_in_place = False
                    break
                edited.append(res)
                time.sleep(0.3)
        if fixed_in_place and versions and uid == owner:
            to_mirror = list(edited)

        if fixed_in_place:
            if big:
                api("sendMessage", chat_id=uid,
                    text="✏️ <b>Канал виправив цю новину</b> — текст вище оновлено.",
                    parse_mode="HTML", disable_web_page_preview=True,
                    reply_to_message_id=mine[0]["message_id"],
                    allow_sending_without_reply=True)
            done += 1
        elif big:
            # На місці не вийшло (інша кількість частин або застаре
            # повідомлення) — шлемо виправлену новину окремо.
            # Мовчки (EDIT_NOTICE = False) сюди не заходимо взагалі.
            # Позначка «ВИПРАВЛЕНО» — не назва каналу, її лишаємо і при
            # вимкненому CHANNEL_HEADER: без неї читач не зрозуміє, що це.
            again = split_messages("✏️ ВИПРАВЛЕНО · " + short_title(title),
                                   body, post["link"], first_limit=4096,
                                   force_header=True)
            for j, chunk in enumerate(again):
                res = api("sendMessage", chat_id=uid, text=chunk, parse_mode="HTML",
                          disable_web_page_preview=True,
                          reply_to_message_id=mine[0]["message_id"],
                          allow_sending_without_reply=True)
                if res:
                    done += 1 if j == 0 else 0
                    if uid == owner and versions and isinstance(res, dict):
                        to_mirror.append(res)   # нове повідомлення — новий message_id
                        fresh = True
                time.sleep(0.4)
        time.sleep(config.SEND_DELAY)
    if versions:
        try:
            mirror_hold(row, versions, body, to_mirror, fresh)
        except Exception as e:
            log.warning("дзеркало: правку не відклав (%s)", e)
    return done > 0


def mirror_edit_items(edited):
    """Виправлену на місці новину — мосту як нове повідомлення з позначкою.

    message_id підмінюємо: справжній сервер моста вже бачив і відкине як
    повтор. Підставний номер — від часу в мілісекундах, з 10**13 угору, щоб
    не перетнутись із номерами Telegram і з повторною правкою того самого
    поста. Позначку дописуємо на початок, тож зсуваємо розмітку (offset
    у Telegram рахується в UTF-16)."""
    mark = getattr(config, "MIRROR_EDIT_MARK", "✏️ Канал виправив новину:\n")
    shift = len(mark.encode("utf-16-le")) // 2
    base = 10 ** 13 + int(time.time() * 1000) * 10
    out = []
    for i, res in enumerate(edited):
        # {"not_modified": True} — частина, якої правка не торкнулась (api() так
        # відповідає на «message is not modified»). Тексту в ній немає: 08.12.2026
        # правка ShrikeNews/34541 пішла в дзеркало голою позначкою «✏️ Канал
        # виправив новину:» окремим повідомленням, а виправлений хвіст — без неї.
        # Позначка — на першу частину, яка справді змінилась.
        if not isinstance(res, dict) or res.get("not_modified"):
            continue
        it = dict(res)
        it["message_id"] = base + i
        it["date"] = int(time.time())
        if not out:
            key = "caption" if "caption" in it or it.get("photo") or it.get("video") else "text"
            ents = "caption_entities" if key == "caption" else "entities"
            it[key] = mark + (it.get(key) or "")
            it[ents] = [dict(e, offset=e["offset"] + shift) for e in it.get(ents) or []]
        out.append(it)
    return out


def check_edits(channel, posts, title=""):
    """Звіряємо надіслані пости з тим, що зараз у каналі."""
    if not getattr(config, "WATCH_EDITS", True):
        return 0
    hours = int(getattr(config, "EDIT_HOURS", 24))
    now = int(time.time())
    with db() as c:
        c.execute("DELETE FROM sent_msg WHERE EXISTS (SELECT 1 FROM sent s "
                  "WHERE s.channel = sent_msg.channel AND s.post_id = sent_msg.post_id "
                  "AND s.ts < ?)", (now - hours * 3600,))
        c.execute("DELETE FROM sent WHERE ts < ?", (now - hours * 3600,))
        c.execute("CREATE TABLE IF NOT EXISTS mirror_ver "
                  "(channel TEXT, post_id INTEGER, body TEXT, ts INTEGER)")
        c.execute("DELETE FROM mirror_ver WHERE ts < ?", (now - hours * 3600,))
        watched = {r["post_id"]: dict(r) for r in
                   c.execute("SELECT * FROM sent WHERE channel = ?", (channel,))}
    if not watched:
        return 0

    fixed = 0
    for post in posts:
        row = watched.get(post.get("id"))
        if not row:
            continue
        new_hash = text_hash(post.get("text"))
        if new_hash == row["hash"]:
            continue
        body = ((post.get("text") or "") + (row["suffix"] or "")).strip()
        if verbatim(body) == verbatim(row["body"] or ""):
            # Відбиток інший, а текст той самий — так буває один раз після
            # оновлення коду, коли в базі лежать відбитки старого зразка.
            # Читача не чіпаємо, просто перезаписуємо позначку.
            with db() as c:
                c.execute("UPDATE sent SET hash = ? WHERE channel = ? AND post_id = ?",
                          (new_hash, channel, post["id"]))
            continue
        # Правка проходить ті самі фільтри, що й новий пост. 12.09.2026
        # tgp_news/119670 пішов новиною, а за дві хвилини канал переписав його
        # на «Збір завершиться завтра… розіграшу» — і push_edit доніс збір
        # читачам. Не пройшла — у читача лишається версія, що вже пішла;
        # відбиток оновлюємо, щоб не звіряти ту саму правку кожну зміну.
        ok, why = passes_filters(post.get("text"),
                                 bool(post.get("photo") or post.get("video")), channel,
                                 post.get("reply", False), post.get("reply_text", ""))
        if not ok:
            log.info("%s/%s: правку не несемо (%s)", channel, post["id"], why)
            with db() as c:
                c.execute("UPDATE sent SET hash = ? WHERE channel = ? AND post_id = ?",
                          (new_hash, channel, post["id"]))
            continue
        big = edit_is_big(row["body"] or "", body)
        log.info("%s/%s: канал виправив пост (%s)", channel, post["id"],
                 "суттєво" if big else "дрібниця")
        try:
            if push_edit(row, post, title or row["title"]):
                fixed += 1
        except Exception as e:
            log.warning("виправлення %s/%s не пішло: %s", channel, post["id"], e)
        with db() as c:
            c.execute("UPDATE sent SET hash = ?, body = ? WHERE channel = ? AND post_id = ?",
                      (new_hash, body, channel, post["id"]))
    return fixed


def send_post(uid, post, title):
    """Віддати новину читачеві; що пішло власниці — ще й дзеркалом на сервер моста."""
    global MIRROR_UID
    MIRROR.clear()
    MIRROR_UID = uid if mirror_on() and uid == getattr(config, "OWNER_ID", 0) else None
    try:
        return _send_post(uid, post, title)
    finally:
        if MIRROR_UID is not None and MIRROR:
            try:
                mirror_store(list(MIRROR))
            except Exception as e:
                log.warning("дзеркало: не записав (%s)", e)
        MIRROR_UID = None
        MIRROR.clear()


def _send_post(uid, post, title):
    global LAST_MEDIA_MSG
    body = post["text"] or ""
    msgs = []                      # чим саме віддали новину: номери повідомлень

    # 1) справжнє відео, якщо дістали
    if post.get("video") and not post.get("video_url") and "_novideo" not in post:
        resolve_video(post)
    if post.get("video_url") and "_novideo" not in post:
        blob = post.get("_vblob")
        if blob is None and not post.get("_vid_id"):
            blob = grab_video(post["video_url"])
            if blob is None:
                post["_novideo"] = True
            else:
                post["_vblob"] = blob
        if post.get("_vid_id") or post.get("_vblob"):
            method, field = ("sendAnimation", "animation") if post.get("gif") \
                else ("sendVideo", "video")
            parts = split_messages(title, body, post["link"], first_limit=1024)
            LAST_MEDIA_MSG = None
            fid = send_media(uid, method, field, post.get("_vblob"),
                             "news.mp4", "video/mp4", parts[0],
                             file_id=post.get("_vid_id"))
            if fid is not None:
                if fid:
                    post["_vid_id"] = fid
                    post["_vblob"] = None      # далі шлемо за посиланням Telegram
                if LAST_MEDIA_MSG:
                    msgs.append((LAST_MEDIA_MSG, "caption", 0))
                for i, chunk in enumerate(parts[1:]):
                    res = api("sendMessage", chat_id=uid, text=chunk, parse_mode="HTML",
                              disable_web_page_preview=True)
                    if not res:
                        return False
                    if isinstance(res, dict) and res.get("message_id"):
                        msgs.append((res["message_id"], "text", i + 1))
                    time.sleep(0.4)
                remember_sent(post, title, uid, msgs, body=body, first_limit=1024)
                return True
            log.info("відео не пішло — пробую обкладинку")
            post["_novideo"] = True

    # 2) не вийшло — обкладинка чи просто текст
    suffix = video_mark(post)
    if suffix:
        body = (body + suffix).strip()

    blob = None
    if post["photo"] and not post.get("_ph_id"):
        blob = post.get("_blob") or grab_photo(post["photo"])
        if blob:
            post["_blob"] = blob

    first_limit = 1024 if (blob or post.get("_ph_id")) else 4096
    parts = split_messages(title, body, post["link"], first_limit=first_limit)

    base = 0
    if blob or post.get("_ph_id"):
        LAST_MEDIA_MSG = None
        fid = send_media(uid, "sendPhoto", "photo", blob, "news.jpg", "image/jpeg",
                         parts[0], file_id=post.get("_ph_id"))
        if fid is None:
            log.info("фото не пішло — шлю самим текстом")
            first_limit = 4096
            parts = split_messages(title, body, post["link"], first_limit=4096)
        else:
            if fid:
                post["_ph_id"] = fid
                post["_blob"] = None
            if LAST_MEDIA_MSG:
                msgs.append((LAST_MEDIA_MSG, "caption", 0))
            parts = parts[1:]
            base = 1

    for i, chunk in enumerate(parts):
        res = api("sendMessage", chat_id=uid, text=chunk, parse_mode="HTML",
                  disable_web_page_preview=True)
        if not res:
            return False
        if isinstance(res, dict) and res.get("message_id"):
            msgs.append((res["message_id"], "text", base + i))
        if i + 1 < len(parts):
            time.sleep(0.4)
    remember_sent(post, title, uid, msgs, body=body, first_limit=first_limit,
                  suffix=suffix)
    return True


def broadcast(post, title):
    people = readers()
    if not people:
        enqueue(post, title)
        return False
    for p in people:
        send_post(p["user_id"], post, title)
        time.sleep(config.SEND_DELAY)
    bump_unread()
    # Пишемо тут, а не в місцях виклику: інакше в журналі видно самі відсіви,
    # а підтверджень доставки нема жодного.
    log.info("надіслано (%s чит.): %s — %s", len(people), post["channel"], post["link"])
    return True


def bump_unread():
    """Рахуємо, скільки новин пішло від останнього нагадування."""
    try:
        set_state("unread", int(get_state("unread", 0) or 0) + 1)
    except ValueError:
        set_state("unread", 1)


def enqueue(post, title):
    with db() as c:
        c.execute("INSERT INTO queue (channel, title, link, text, photo, ts) "
                  "VALUES (?,?,?,?,?,?)",
                  (post["channel"], title, post["link"],
                   (post["text"] or "")[:1200], post["photo"] or "", int(time.time())))
    log.info("у чергу: %s — %s", post["channel"], post["link"])


def flush_queue(reason=""):
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM queue ORDER BY id")]
        if not rows:
            return 0
        c.execute("DELETE FROM queue")
    people = readers()
    if not people:
        return 0

    chunks, cur = [], "🗞 <b>Зведення новин</b> %s\n" % html_mod.escape(reason)
    for r in rows:
        piece = '\n<b>%s</b>\n%s\n<a href="%s">↗ оригінал</a>\n' % (
            html_mod.escape(short_title(r["title"])),
            close_tags((r["text"] or "")[:400].strip()),
            r["link"])
        if len(cur) + len(piece) > 3800:
            chunks.append(cur)
            cur = ""
        cur += piece
    chunks.append(cur)

    for p in people:
        for ch in chunks:
            api("sendMessage", chat_id=p["user_id"], text=ch,
                parse_mode="HTML", disable_web_page_preview=True)
            time.sleep(config.SEND_DELAY)
    for _ in rows:
        bump_unread()
    log.info("зведення: %s постів у %s повідомленнях", len(rows), len(chunks))
    return len(rows)



# ─────────────────────────────  дедуп подій моделлю  ─────────────────────────────
# 04.12.2026. Правило й перемикачі — config.py, «Дедуп подій моделлю». Тут: пам'ять надісланого (таблиця told),
# один запит до моделі на новину і головне — будь-який збій означає «нова подія».
EVENT_SQL = ("CREATE TABLE IF NOT EXISTS told (id INTEGER PRIMARY KEY AUTOINCREMENT, "
             "channel TEXT, text TEXT, ts INTEGER)")
EVENT_URL = "https://api.anthropic.com/v1/messages"


def event_on():
    return bool(getattr(config, "EVENT_DEDUP", False) and getattr(config, "ANTHROPIC_API_KEY", ""))


def event_plain(text):
    """Текст для моделі: без розмітки й посилань, одним рядком."""
    t = re.sub(r"https?://\S+", "", visible(text or ""))
    return re.sub(r"\s+", " ", t).strip()


def event_note(channel, text, ts=None):
    """Запам'ятати надіслану новину — з нею порівнюватимемо наступні."""
    with db() as c:
        c.execute(EVENT_SQL)
        c.execute("INSERT INTO told (channel, text, ts) VALUES (?,?,?)",
                  (channel, event_plain(text)[:int(getattr(config, "EVENT_DEDUP_NEW_CHARS", 700))],
                   int(ts or time.time())))


def event_lines(rows, first=1):
    k = int(getattr(config, "EVENT_DEDUP_OLD_CHARS", 260))
    return ["%d. [%s · %s] %s" % (first + i, time.strftime("%d.%m %H:%M", time.localtime(r["ts"])),
                                  r["channel"], (r["text"] or "")[:k]) for i, r in enumerate(rows)]


def event_blocks(rows, channel, new, now):
    """Запит до моделі двома шматками. Перший — надіслане до початку поточної години: він однаковий
    у всіх запитах цієї години (початок вікна теж округлено до години), тож модель бере його з кешу
    вдесятеро дешевше. Другий — надіслане за поточну годину і сама нова новина."""
    hour0 = now // 3600 * 3600
    old = [r for r in rows if r["ts"] < hour0]
    cur = rows[len(old):]
    head = "НАДІСЛАНІ:\n"
    nova = "НОВА [%s · %s]: %s" % (time.strftime("%d.%m %H:%M", time.localtime(now)), channel,
                                   new[:int(getattr(config, "EVENT_DEDUP_NEW_CHARS", 700))])
    blocks = []
    if old:
        blocks.append({"type": "text", "text": head + "\n".join(event_lines(old)) + "\n",
                       "cache_control": {"type": "ephemeral"}})
        head = ""
    blocks.append({"type": "text",
                   "text": head + "\n".join(event_lines(cur, first=len(old) + 1)) + ("\n" if cur else "") + "\n" + nova})
    return blocks


def event_ask(blocks):
    """Один запит до моделі: (номер надісланої або 0, чи спростування, витрата токенів). Збій — виняток."""
    import json
    r = requests.post(
        EVENT_URL,
        headers={"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": config.EVENT_DEDUP_MODEL, "max_tokens": 60, "system": config.EVENT_DEDUP_PROMPT,
              "messages": [{"role": "user", "content": blocks}]},
        timeout=getattr(config, "EVENT_DEDUP_TIMEOUT", 20))
    if r.status_code != 200:
        raise RuntimeError("HTTP %s: %s" % (r.status_code, (r.text or "")[:200].replace("\n", " ")))
    j = r.json()
    txt = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise ValueError("відповідь без JSON: %r" % txt[:80])
    a = json.loads(m.group(0))
    return int(a.get("same") or 0), bool(a.get("refutation")), (j.get("usage") or {})


def event_day():
    """Лічильники доби: запити, зрізи, токени (state event_day) — щоб бачити ціну і тримати стелю."""
    import json
    today = time.strftime("%Y-%m-%d")
    try:
        d = json.loads(get_state("event_day", "") or "{}")
    except ValueError:
        d = {}
    if d.get("d") != today:
        d = {"d": today, "calls": 0, "cut": 0, "in": 0, "cached": 0, "out": 0}
    return d


def event_failed(e):
    """Збій моделі: новина йде як нова; три поспіль — лист власниці (раз на добу) і пауза."""
    fails = int(get_state("event_fails", 0) or 0) + 1
    set_state("event_fails", fails)
    log.warning("дедуп подій: модель не відповіла (%s) — новину надсилаю як нову", e)
    if fails < int(getattr(config, "EVENT_DEDUP_FAILS_ALARM", 3)):
        return
    set_state("event_fails", 0)
    set_state("event_pause", int(time.time()) + int(getattr(config, "EVENT_DEDUP_PAUSE_MIN", 30)) * 60)
    today = time.strftime("%Y-%m-%d")
    owner = getattr(config, "OWNER_ID", 0)
    if owner and get_state("event_alarm", "") != today:
        set_state("event_alarm", today)
        try:
            _pulse_say(owner, "⚠️ Фільтр повторів не працює: %s\nНовини йдуть без нього. "
                              "Запрацює модель — увімкнеться сам." % str(e)[:200])
        except Exception as e2:
            log.warning("дедуп подій: лист власниці не пішов (%s)", e2)


def same_event(channel, text):
    """Чи це подія, яку читач уже отримав. Повертає (канал, початок тієї новини) або None.
    Нову подію одразу запам'ятовує: після цієї перевірки новина завжди йде далі (надсилання, черга, придержка)."""
    if not event_on():
        return None
    import json
    now = int(time.time())
    new = event_plain(text)
    start = (now - int(getattr(config, "EVENT_DEDUP_HOURS", 12)) * 3600) // 3600 * 3600
    with db() as c:
        c.execute(EVENT_SQL)
        c.execute("DELETE FROM told WHERE ts < ?", (now - 48 * 3600,))
        rows = [dict(r) for r in c.execute(
            "SELECT channel, text, ts FROM told WHERE ts >= ? ORDER BY ts, id", (start,))]
    hit = None
    day = event_day()
    if not rows or len(new) < int(getattr(config, "EVENT_DEDUP_MIN_CHARS", 25)):
        pass
    elif now < int(get_state("event_pause", 0) or 0):
        pass
    elif day["calls"] >= int(getattr(config, "EVENT_DEDUP_DAILY_CAP", 400)):
        if not day.get("capped"):
            day["capped"] = 1
            set_state("event_day", json.dumps(day))
            log.warning("дедуп подій: денна стеля %s запитів — до завтра новини йдуть без нього", day["calls"])
    else:
        day["calls"] += 1
        try:
            same, refut, u = event_ask(event_blocks(rows, channel, new, now))
            set_state("event_fails", 0)
            day["in"] += int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
            day["cached"] += int(u.get("cache_read_input_tokens") or 0)
            day["out"] += int(u.get("output_tokens") or 0)
            if 1 <= same <= len(rows) and not refut:
                hit = rows[same - 1]
                day["cut"] += 1
            log.info("дедуп подій: %s проти %s надісланих — %s (токени: нових %s, з кешу %s, відповідь %s)",
                     channel, len(rows),
                     "та сама, що № %s" % same if hit else ("спростування № %s" % same if refut and same else "нова"),
                     int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0),
                     int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0))
        except Exception as e:
            event_failed(e)
        set_state("event_day", json.dumps(day))
    if hit:
        return hit["channel"], (hit["text"] or "")[:60]
    event_note(channel, text, now)
    return None


def event_selftest():
    """Жива перевірка ключа, моделі й формату (workflow diag-event): дві пари, нічого нікому не шле й у базу не пише."""
    now = int(time.time())
    rows = [{"channel": "tgp_news", "ts": now - 7200,
             "text": "Стрілянина в центрі Кракова: за попередніми даними, п'ятеро загиблих, нападника затримано."},
            {"channel": "smolii_ukraine", "ts": now - 600,
             "text": "У Дніпрі внаслідок нічної атаки пошкоджено ТЕЦ, без світла кілька районів міста."}]
    out = []
    for name, ch, txt in (
            ("повтор іншою мовою", "yigal_levin", "Нападавший в Кракове был в военной одежде, число погибших выросло до шести, сообщает полиция."),
            ("інша подія", "ShrikeNews", "Сенат США проголосовал за новый пакет санкций против российского теневого флота.")):
        try:
            same, refut, u = event_ask(event_blocks(rows, ch, txt, now))
            out.append("%s: same=%s refutation=%s usage=%s" % (name, same, refut, dict(u)))
        except Exception as e:
            out.append("%s: ЗБІЙ %s" % (name, e))
    return "модель %s\n%s" % (config.EVENT_DEDUP_MODEL, "\n".join(out))


# ─────────────────────────────  головний обхід  ─────────────────────────────

def round_trip():
    if paused:
        return
    for src in sources():
        ch = src["channel"]
        try:
            title, posts = fetch_channel(ch)
        except Exception as e:
            log.warning("канал %s не відповів: %s", ch, e)
            continue

        if title != src["title"]:
            with db() as c:
                c.execute("UPDATE sources SET title = ? WHERE channel = ?", (title, ch))

        # Канал міг виправити вже надісланий пост — доводимо правку читачам.
        try:
            check_edits(ch, posts, title)
        except Exception as e:
            log.warning("перевірка виправлень у %s зірвалась: %s", ch, e)

        fresh = [p for p in posts if p["id"] > (src["last_id"] or 0)]
        revived = revive_bare(ch, posts) if src["last_id"] else []
        if not fresh and not revived:
            continue

        if not src["last_id"]:          # перше знайомство — історію не шлемо
            with db() as c:
                c.execute("UPDATE sources SET last_id = ? WHERE channel = ?",
                          (posts[-1]["id"], ch))
            log.info("%s: перший огляд, запам'ятав позицію #%s", title, posts[-1]["id"])
            continue

        if len(fresh) > config.MAX_PER_ROUND:
            log.info("%s: %s нових, беру останні %s",
                     title, len(fresh), config.MAX_PER_ROUND)
            fresh = fresh[-config.MAX_PER_ROUND:]

        for post in revived + fresh:
            ok, why = passes_filters(post["text"], bool(post["photo"] or post["video"]), ch,
                                     post.get("reply", False), post.get("reply_text", ""))
            if not ok:
                log.info("пропуск %s/%s: %s", ch, post["id"], why)
                # Мем теж чекає: канал буває дописує новину під картинку пізніше.
                if why == LETTERLESS or why.startswith(MEDIA_QUIP):
                    hold_bare(ch, post["id"])
                continue
            n = norm(post["text"])
            key = ("t:" + hashlib.sha1(n[:300].encode("utf-8")).hexdigest()
                   if len(n) >= 60 else "m:%s:%s" % (ch, post["id"]))
            if seen_before(key):
                log.info("дубль %s/%s — не шлю", ch, post["id"])
                continue
            same = already_told(post["text"])
            if same:
                log.info("схоже на вже надіслане з %s (збіг %.0f%%) — %s/%s пропускаю",
                         same[0], same[1] * 100, ch, post["id"])
                continue
            ev = same_event(ch, post["text"])        # 04.12.2026: та сама подія іншими словами чи мовою
            if ev:
                log.info("та сама подія, що вже надіслана з %s («%s») — %s/%s пропускаю",
                         ev[0], ev[1], ch, post["id"])
                continue

            if config.HOLD_MINUTES:
                hold(post, title)
                log.info("притримую %s/%s — чекаю на докладнішу версію", ch, post["id"])
            elif config.MODE == "digest" or in_quiet_hours():
                enqueue(post, title)
            else:
                broadcast(post, title)
                remember(ch, post["text"])

        # Лише за новими: повернутий пост старший за позицію, і max() по ньому
        # відкотив би її назад — уся історія пішла б удруге.
        if fresh:
            with db() as c:
                c.execute("UPDATE sources SET last_id = ? WHERE channel = ?",
                          (max(p["id"] for p in fresh), ch))


def hold_bare(channel, post_id):
    """Запам'ятати пост без слів: канал часто дописує текст за кілька хвилин."""
    with db() as c:
        c.execute("INSERT OR IGNORE INTO bare_held (channel, post_id, ts) VALUES (?, ?, ?)",
                  (channel, post_id, int(time.time())))


def revive_bare(channel, posts):
    """Пости без слів (is_letterless), під якими канал уже дописав текст.

    03.10.2026, tgp_news/121030: «🤷‍♂» з фото о 20:29, текст про дефіцит
    бюджету — о 20:54. Повертаємо такий пост у звичайний конвеєр: фільтри,
    дедуп і відправку він проходить як новий. Стежимо BARE_HOLD_HOURS."""
    hours = getattr(config, "BARE_HOLD_HOURS", 3)
    with db() as c:
        c.execute("DELETE FROM bare_held WHERE ts < ?", (int(time.time()) - hours * 3600,))
        held = {r["post_id"] for r in
                c.execute("SELECT post_id FROM bare_held WHERE channel = ?", (channel,))}
    out = []
    for p in posts:
        if p["id"] in held and not is_letterless(p["text"]) and \
                not is_media_quip(p["text"], bool(p.get("photo") or p.get("video")), channel):
            with db() as c:
                c.execute("DELETE FROM bare_held WHERE channel = ? AND post_id = ?",
                          (channel, p["id"]))
            log.info("%s/%s: під постом без слів з'явився текст — перевіряю як новий",
                     channel, p["id"])
            out.append(p)
    return out


def maybe_remind():
    """Пару разів на день — дзенькнути читачам, що є що почитати."""
    times = getattr(config, "REMINDER_TIMES", [])
    if not times:
        # Нагадування вимкнені — тримаємо лічильник на нулі. Інакше він росте
        # без кінця, і в день, коли години впишуть назад, першим повідомленням
        # прилетить «назбиралося 4000 новин» за весь час мовчання.
        if int(get_state("unread", 0) or 0):
            set_state("unread", 0)
        return
    if in_quiet_hours():
        return
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    for t in times:
        try:
            hh, mm = [int(x) for x in t.split(":")]
        except ValueError:
            continue
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        waited = (now - target).total_seconds()
        if not (0 <= waited <= 1200):          # у межах 20 хвилин після часу
            continue
        key = "remind:%s:%s" % (today, t)
        if get_state(key):
            continue

        unread = int(get_state("unread", 0) or 0)
        if unread < getattr(config, "REMINDER_MIN_NEWS", 1):
            # Позначку не ставимо: новини можуть з'явитись за кілька хвилин,
            # і тоді нагадування ще встигне спрацювати у своєму вікні.
            return
        set_state(key, "1")
        set_state("unread", 0)

        word = "новина" if unread % 10 == 1 and unread % 100 != 11 else (
            "новини" if 2 <= unread % 10 <= 4 and not 12 <= unread % 100 <= 14 else "новин")
        tpl = getattr(config, "REMINDER_TEXTS", {}).get(t) or getattr(
            config, "REMINDER_TEXT",
            "📬 <b>{name}, зайди почитати новини</b>\n\nНазбиралося {count} {word}.")
        for p in readers():
            if p["is_owner"] and not getattr(config, "REMINDER_OWNER", False):
                continue
            name = person_name(p["user_id"], p["username"]).lstrip("@")
            api("sendMessage", chat_id=p["user_id"],
                text=tpl.format(name=html_mod.escape(name),
                                voc=html_mod.escape(person_voc(p["user_id"], p["username"])),
                                count=unread, word=word),
                parse_mode="HTML", disable_notification=False)
            time.sleep(config.SEND_DELAY)
        log.info("нагадування розіслано (%s новин)", unread)
        return


def watcher():
    was_quiet = in_quiet_hours()
    last_digest = None
    while True:
        try:
            with _lock:
                round_trip()
                try:
                    mirror_release()
                except Exception as e:
                    log.warning("дзеркало: відкладені правки — %s", e)
                if config.HOLD_MINUTES:
                    release_ready()
                maybe_remind()

            quiet = in_quiet_hours()
            if was_quiet and not quiet:
                flush_queue("(за ніч)")
            was_quiet = quiet

            now = datetime.now().strftime("%H:%M")
            if (config.MODE == "digest" and now in config.DIGEST_TIMES
                    and now != last_digest and not quiet):
                last_digest = now
                flush_queue("(%s)" % now)
        except Exception as e:
            log.error("збій обходу: %s", e)
        time.sleep(config.POLL_SECONDS)


# ─────────────────────────────  команди бота  ─────────────────────────────

def is_allowed(uid, uname):
    if is_blocked(uid):
        return False
    with db() as c:
        if c.execute("SELECT 1 FROM people WHERE user_id = ?", (uid,)).fetchone():
            return True
        for key in ((uname or "").lower(), str(uid)):
            if key and c.execute("SELECT 1 FROM allowed WHERE username = ?",
                                 (key,)).fetchone():
                return True
    return False


def is_owner(uid):
    o = owner()
    return bool(o) and o["user_id"] == uid


def reply(chat, text):
    api("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
        disable_web_page_preview=True)


def handle_command(msg):
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    frm = msg.get("from", {})
    uid = frm.get("id")
    uname = (frm.get("username") or "").lower()
    chat = msg["chat"]["id"]
    cmd = text.split()[0].split("@")[0].lower()
    arg = text[len(text.split()[0]):].strip()

    if cmd == "/start":
        o = owner()
        # Перший, хто прийшов, — господиня. Але якщо власниця задана секретом
        # NOVYNAR_OWNER, корону отримує лише вона: інакше будь-хто чужий, хто
        # натисне Start у хвилину без власниці, стає нею назавжди (08.09.2026).
        if o is None and (not getattr(config, "OWNER_ID", 0)
                          or uid == config.OWNER_ID):
            with db() as c:
                c.execute("INSERT OR REPLACE INTO people "
                          "(user_id, username, is_owner, active) VALUES (?,?,1,1)",
                          (uid, uname))
            reply(chat, "👑 Вітаю, господине. Ви тепер керуєте Новинарем.\n\n"
                        "Новини почнуть приходити сюди.\n"
                        "Друга впустите так: він тисне Start у бота, а ви — "
                        "<code>/allow @його_юзернейм</code>\n\n"
                        "/help — усі команди")
            log.info("власниця: @%s (%s)", uname, uid)
            return
        code = getattr(config, "INVITE_CODE", "")
        if code and arg.strip() == code and not is_allowed(uid, uname):
            with db() as c:
                used = c.execute("SELECT COUNT(*) n FROM people "
                                 "WHERE is_owner = 0").fetchone()["n"]
            if used < getattr(config, "INVITE_LIMIT", 2):
                with db() as c:
                    c.execute("INSERT OR REPLACE INTO people "
                              "(user_id, username, is_owner, active) VALUES (?,?,0,1)",
                              (uid, uname))
                    c.execute("INSERT OR REPLACE INTO allowed (username, ts) "
                              "VALUES (?,?)", (uname or str(uid), int(time.time())))
                reply(chat, "Готово! 🎉 Новини приходитимуть сюди самі.\n\n"
                            "Набридне — напиши /stop, повернутись — /start.")
                log.info("за перепусткою підключився @%s (%s)", uname, uid)
                who = person_name(uid, uname)
                reply(o["user_id"], "✅ <b>%s</b> підключився за посиланням. "
                                    "Нічого робити не треба."
                      % html_mod.escape(who))
                return
            log.warning("перепустку вичерпано, стукав @%s (%s)", uname, uid)

        if not is_allowed(uid, uname):
            reply(chat, "Цей бот приватний. Якщо це помилка — напишіть власниці.")
            log.warning("чужий стукав: @%s (%s)", uname, uid)
            who = person_name(uid, uname)
            if o:
                reply(o["user_id"], "🔔 У бота стукав <b>%s</b> (<code>%s</code>).\n"
                                    "Свій — впустіть: <code>/allow %s</code>"
                      % (html_mod.escape(who), uid, who))
            return
        with db() as c:
            # Наявний рядок лише вмикаємо: INSERT OR REPLACE тут перезаписував
            # і власницю з is_owner = 0 — до кінця зміни господині не було,
            # а гілка «перший — господиня» відкривалась чужому (08.09.2026).
            if c.execute("UPDATE people SET active = 1, username = ? "
                         "WHERE user_id = ?", (uname, uid)).rowcount == 0:
                c.execute("INSERT INTO people "
                          "(user_id, username, is_owner, active) VALUES (?,?,0,1)",
                          (uid, uname))
        reply(chat, "Готово. Новини приходитимуть сюди.\n"
                    "/stop — вимкнути, /digest — віддати накопичене.")
        log.info("підписався @%s (%s)", uname, uid)
        return

    if not is_allowed(uid, uname):
        return

    if cmd == "/stop":
        with db() as c:
            c.execute("UPDATE people SET active = 0 WHERE user_id = ?", (uid,))
        reply(chat, "Зупинив. /start — щоб знову ввімкнути.")

    elif cmd == "/status":
        srcs = sources()
        with db() as c:
            q = c.execute("SELECT COUNT(*) n FROM queue").fetchone()["n"]
        folks = ", ".join("ви" if p["is_owner"]
                          else html_mod.escape(person_name(p["user_id"], p["username"]))
                          for p in readers()) or "нікого"
        reply(chat, "<b>Новинар живий.</b>\nРежим: <code>%s</code>%s\n"
                    "Каналів: %s | У черзі: %s\nОтримують: %s\n\n%s"
              % (config.MODE, "  ⏸ пауза" if paused else "", len(srcs), q, folks,
                 "\n".join("• %s" % html_mod.escape(short_title(s["title"] or s["channel"]))
                           for s in srcs) or "— порожньо —"))

    elif cmd == "/digest":
        if not flush_queue("(на запит)"):
            reply(chat, "Черга порожня.")

    elif cmd == "/help":
        reply(chat, "<b>Новинар</b>\n"
                    "/status — стан\n/digest — віддати накопичене\n"
                    "/stop, /start — вимкнути / увімкнути себе\n"
                    "— лише для власниці —\n"
                    "/лист <i>текст</i> — передати особисте слово читачам\n"
                    "/add @канал, /del @канал\n"
                    "/allow @людина, /deny @людина\n/pause, /resume")

    elif cmd in ("/add", "/del", "/allow", "/deny", "/pause", "/resume",
                 "/лист", "/напиши"):
        if not is_owner(uid):
            reply(chat, "Це може лише власниця.")
            return
        handle_owner_command(chat, cmd, arg)


def handle_owner_command(chat, cmd, arg):
    global paused
    if cmd in ("/лист", "/напиши"):
        return send_letter(chat, arg)
    if cmd == "/pause":
        paused = True
        reply(chat, "Призупинив збір. /resume — продовжити.")
    elif cmd == "/resume":
        paused = False
        reply(chat, "Знову збираю.")
    elif cmd == "/add":
        ch = arg.lstrip("@").strip().rstrip("/").split("/")[-1]
        if not ch:
            reply(chat, "Напишіть так: <code>/add @назва_каналу</code>")
            return
        try:
            title, posts = fetch_channel(ch)
        except Exception as e:
            reply(chat, "Не дістаю такий канал: <code>%s</code>" % html_mod.escape(str(e)))
            return
        if not posts:
            reply(chat, "За адресою <b>@%s</b> постів не видно. Буває, коли канал "
                        "закритий, порожній або в назві помилка." % html_mod.escape(ch))
            return
        with db() as c:
            c.execute("INSERT OR REPLACE INTO sources "
                      "(channel, title, last_id, active) VALUES (?,?,?,1)",
                      (ch, title, posts[-1]["id"] if posts else 0))
        reply(chat, "Додав: <b>%s</b>" % html_mod.escape(title))
    elif cmd == "/del":
        ch = arg.lstrip("@").strip().lower()
        with db() as c:
            n = c.execute("UPDATE sources SET active = 0 WHERE lower(channel) = ? "
                          "OR lower(title) = ?", (ch, ch)).rowcount
        reply(chat, "Прибрав." if n else "Такого джерела не знайшов.")
    elif cmd == "/allow":
        who = arg.lstrip("@").strip().lower()
        if not who:
            reply(chat, "Напишіть так: <code>/allow @юзернейм</code>")
            return
        # Людину без юзернейма is_allowed() шукає за номером, а підказка «стукав»
        # пропонує /allow Ім'я з NAMES — ім'я переводимо в номер, як у /deny (15.10.2026).
        keys = {who} | {str(uid) for uid, name in getattr(config, "NAMES", {}).items()
                        if name.lower() == who}
        with db() as c:
            for key in keys:
                c.execute("INSERT OR REPLACE INTO allowed (username, ts) VALUES (?,?)",
                          (key, int(time.time())))
        reply(chat, "Впустив <b>%s</b>. Хай тисне Start у бота." % html_mod.escape(arg.strip()))
    elif cmd == "/deny":
        who = arg.lstrip("@").strip().lower()
        if not who:
            # Без цього порожнє who вимикало всіх із порожнім юзернеймом —
            # тобто кожного, кого підняв bootstrap_people() (05.09.2026).
            reply(chat, "Напишіть так: <code>/deny @юзернейм</code>, "
                        "<code>/deny Ім'я</code> або <code>/deny 123456789</code>")
            return
        # Людина без юзернейма знаходиться за номером або за ім'ям з NAMES
        # (10.10.2026: читача без юзернейма /deny не брав).
        ids = {uid for uid, name in getattr(config, "NAMES", {}).items()
               if name.lower() == who}
        if who.isdigit():
            ids.add(int(who))
        with db() as c:
            n = 0
            for uid in ids:
                n += c.execute("DELETE FROM allowed WHERE username = ?",
                               (str(uid),)).rowcount
            n += c.execute("DELETE FROM allowed WHERE username = ?", (who,)).rowcount
            # Рядок стираємо, а не гасимо: з погашеним рядком is_allowed()
            # пускав назад першим же /start.
            n += c.execute("DELETE FROM people WHERE lower(username) = ? "
                           "AND is_owner = 0", (who,)).rowcount
            for uid in ids:
                n += c.execute("DELETE FROM people WHERE user_id = ? "
                               "AND is_owner = 0", (uid,)).rowcount
        reply(chat, ("Відрізав <b>%s</b> від потоку." if n else
                     "Серед читачів <b>%s</b> не знайшов.") % html_mod.escape(arg.strip()))


def send_letter(chat, text):
    """Особисте слово від власниці — бот передає його читачам."""
    text = (text or "").strip()
    if not text:
        reply(chat, "Напишіть так: <code>/лист Скучаю за тобою</code>\n"
                    "Бот передасть це тим, хто отримує новини.")
        return
    if len(text) > 3500:
        reply(chat, "Задовге — до 3500 знаків.")
        return

    body = "💛 " + html_mod.escape(text)
    got = []
    for p in readers():
        if p["is_owner"]:
            continue
        if api("sendMessage", chat_id=p["user_id"], text=body,
               parse_mode="HTML", disable_notification=False):
            got.append(person_name(p["user_id"], p["username"]))
        time.sleep(config.SEND_DELAY)

    if got:
        reply(chat, "✅ Надіслано — %s:\n\n%s" % (
            ", ".join(html_mod.escape(g) for g in got), body))
        log.info("лист передано: %s", ", ".join(got))
    else:
        reply(chat, "Нема кому передати — жоден читач не підключений.")


def listener():
    offset = int(get_state("offset", 0) or 0)
    while True:
        try:
            upd = api("getUpdates", offset=offset, timeout=30) or []
            for u in upd:
                offset = u["update_id"] + 1
                set_state("offset", offset)
                msg = u.get("message") or u.get("edited_message")
                if msg:
                    try:
                        handle_command(msg)
                    except Exception as e:
                        log.error("команда впала: %s", e)
        except Exception as e:
            log.error("слухач збоїть: %s", e)
            time.sleep(5)


# ─────────────────────────────  старт  ─────────────────────────────

def bootstrap_people():
    """Власниця й читачі, задані наперед, — щоб не залежати від пам'яті."""
    with db() as c:
        if getattr(config, "OWNER_ID", 0):
            c.execute("INSERT OR IGNORE INTO people "
                      "(user_id, username, is_owner, active) VALUES (?,'',1,1)",
                      (config.OWNER_ID,))
            # Лише is_owner, без active = 1: інакше /stop власниці скасовувався
            # на старті кожної зміни, тобто за ≤ 18 хвилин (05.09.2026).
            c.execute("UPDATE people SET is_owner = 1 WHERE user_id = ?",
                      (config.OWNER_ID,))
        for uid in getattr(config, "READERS", []):
            c.execute("INSERT OR IGNORE INTO people "
                      "(user_id, username, is_owner, active) VALUES (?,'',0,1)", (uid,))


def once():
    """Один прохід: розібрати команди, обійти канали, віддати відлежане."""
    upd = api("getUpdates", offset=int(get_state("offset", 0) or 0), timeout=0) or []
    now = time.time()
    stale = 0
    for u in upd:
        set_state("offset", u["update_id"] + 1)
        msg = u.get("message") or u.get("edited_message")
        if not msg:
            continue
        # Дуже старі команди (доба й більше) не виконуємо: могли накопичитись,
        # поки бот стояв. Свіжі — обробляємо завжди, навіть після втрати пам'яті.
        if now - float(msg.get("date") or now) > 86400:
            stale += 1
            continue
        try:
            handle_command(msg)
        except Exception as e:
            log.error("команда впала: %s", e)
    if stale:
        log.info("пропущено застарілих команд: %s", stale)
    round_trip()
    try:
        mirror_release()
    except Exception as e:
        log.warning("дзеркало: відкладені правки — %s", e)
    try:
        mirror_push()
    except Exception as e:
        log.warning("дзеркало: %s", e)
    if config.HOLD_MINUTES:
        release_ready()
    if not in_quiet_hours():
        flush_queue("(за минулий час)")
    maybe_remind()


def bootstrap_sources():
    with db() as c:
        known = {r["channel"].lower() for r in c.execute("SELECT channel FROM sources")}
        for ch in config.SOURCES:
            name = ch.lstrip("@")
            if name.lower() not in known:
                c.execute("INSERT INTO sources (channel, title, last_id, active) "
                          "VALUES (?,?,0,1)", (name, name))
        # Вимкнені в конфізі — вимикаємо й у базі. Позиція каналу лишається:
        # повернемо його — читатиме далі, а не завалить історією.
        for ch in getattr(config, "SOURCES_OFF", []):
            name = ch.lstrip("@")
            zminen = c.execute("UPDATE sources SET active = 0 "
                               "WHERE LOWER(channel) = ? AND active = 1",
                               (name.lower(),)).rowcount
            if zminen:
                log.info("канал %s вимкнено за списком SOURCES_OFF", name)


def main():
    if not config.BOT_TOKEN:
        sys.exit("❌ У config.py не заповнений BOT_TOKEN")
    init_db()
    migrate()
    bootstrap_sources()
    bootstrap_people()

    me = api("getMe")
    if not me:
        sys.exit("❌ Бот не відповідає — перевірте BOT_TOKEN")
    log.info("бот @%s на зв'язку", me["username"])

    o = owner()
    if o:
        log.info("власниця: @%s (%s)", o["username"], o["user_id"])
    else:
        log.info("власниці ще нема — перший, хто натисне Start у бота, стане нею")

    log.info("каналів: %s | режим: %s | обхід кожні %s с",
             len(sources()), config.MODE, config.POLL_SECONDS)

    if "--once" in sys.argv:
        once()
        log.info("прохід завершено")
        return

    if "--loop-minutes" in sys.argv:
        # Розклад GitHub примхливий: буває, будить раз на пів години замість
        # десяти хвилин. Тому один запуск працює довго, обходячи канали
        # кожні POLL_SECONDS, і сам завершується перед наступним пробудженням.
        minutes = float(sys.argv[sys.argv.index("--loop-minutes") + 1])
        deadline = time.time() + minutes * 60
        n = 0
        while time.time() < deadline:
            n += 1
            try:
                once()
            except Exception as e:
                log.error("збій проходу: %s", e)
            left = deadline - time.time()
            if left <= config.POLL_SECONDS:
                break
            time.sleep(config.POLL_SECONDS)
        compact_db()
        log.info("зміну відпрацьовано: %s обходів за %.0f хв", n, minutes)
        return

    threading.Thread(target=listener, daemon=True).start()
    watcher()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("зупинено вручну")
