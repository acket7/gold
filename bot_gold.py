import os
import re
import sys
import html
import math
import time
import json
import csv
import io
import datetime
import threading
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from pybit.unified_trading import HTTP
from dotenv import load_dotenv
import requests
import xml.etree.ElementTree as ET
from google import genai

state_lock = threading.RLock()
trade_lock = threading.Lock()

def safe_float(val, default=0.0):
    try:
        if val == "" or val is None:
            return default
        return float(val)
    except (ValueError, TypeError):
        return default

def safe_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except (ValueError, TypeError):
        print(f"WARNING: Некорректное число в {name}={raw!r}, использую {default}")
        return default

def truncate_text(text, max_len=3000):
    s = str(text or "")
    if len(s) <= max_len:
        return s
    return s[:max_len - 20].rstrip() + "\n... [обрезано]"

load_dotenv()

SYMBOL = (os.getenv("TRADE_SYMBOL") or "XAUTUSDT").strip().upper()
ASSET_NAME = SYMBOL.replace("USDT", "").replace("USDC", "") or SYMBOL
TZ_OFFSET_HOURS = max(-12, min(14, safe_int_env("TZ_OFFSET_HOURS", 10)))
LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=TZ_OFFSET_HOURS))
TZ_LABEL = f"UTC{TZ_OFFSET_HOURS:+d}"

REPORT_INTERVAL_SEC = max(60, safe_int_env("REPORT_INTERVAL_SEC", 600))       # Раз в 10 минут (как у BTC-бота)
WAIT_MSG_INTERVAL_SEC = max(60, safe_int_env("WAIT_MSG_INTERVAL_SEC", 600))   # Раз в 10 минут (как у BTC-бота)
AI_CHECK_INTERVAL_SEC = max(300, safe_int_env("AI_CHECK_INTERVAL_SEC", 7200)) # Раз в 2 часа (12/сутки, чтобы укладываться в Free Tier 20/сутки)

DEMO_MODE = os.getenv("BYBIT_DEMO", "true").lower() in ("1", "true", "yes")
if DEMO_MODE:
    API_KEY = os.getenv("BYBIT_DEMO_API_KEY") or os.getenv("DEMO_API_KEY")
    API_SECRET = os.getenv("BYBIT_DEMO_API_SECRET") or os.getenv("DEMO_API_SECRET")
else:
    API_KEY = os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY")
    API_SECRET = os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
user_id_str = os.getenv("TELEGRAM_USER_ID") or os.getenv("USER_ID") or os.getenv("ADMIN_ID") or os.getenv("ALLOWED_USER_ID") or "0"
try:
    ALLOWED_USER_ID = int(user_id_str)
except ValueError:
    ALLOWED_USER_ID = 0

if not BOT_TOKEN:
    print("CRITICAL ERROR: TELEGRAM_BOT_TOKEN не задан в переменных окружения!")
    sys.exit(1)
if ALLOWED_USER_ID <= 0:
    print("CRITICAL ERROR: TELEGRAM_USER_ID не задан или некорректен!")
    sys.exit(1)
if not API_KEY or not API_SECRET:
    env_hint = "BYBIT_DEMO_API_KEY / BYBIT_DEMO_API_SECRET" if DEMO_MODE else "BYBIT_API_KEY / BYBIT_API_SECRET"
    print(f"WARNING: API ключи Bybit ({env_hint}) не установлены!")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
GEMINI_TIMEOUT_SEC = max(5, safe_int_env("GEMINI_TIMEOUT_SEC", 30))
BYBIT_PROXY = os.getenv("BYBIT_PROXY") or os.getenv("BYBIT_HTTP_PROXY")

session = HTTP(testnet=False, demo=DEMO_MODE, api_key=API_KEY, api_secret=API_SECRET)
if BYBIT_PROXY and hasattr(session, "client"):
    session.client.proxies.update({"http": BYBIT_PROXY, "https": BYBIT_PROXY})

bot = telebot.TeleBot(BOT_TOKEN, num_threads=6)
STATE_DIR = (os.getenv("STATE_DIR") or ".").strip() or "."
os.makedirs(STATE_DIR, exist_ok=True)
_state_filename = "bot_state_gold_demo.json" if DEMO_MODE else "bot_state_gold.json"
STATE_FILE = os.path.join(STATE_DIR, _state_filename)

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

_instrument_cache = {
    "ts": 0.0,
    "tick_size": 0.01,
    "price_scale": 2,
    "qty_step": 0.001,
    "qty_decimals": 3,
    "min_qty": 0.001,
    "min_notional": 5.0
}

def _calc_decimals(step_val):
    s = f"{step_val:.10f}".rstrip("0")
    if "." not in s:
        return 0
    return len(s.split(".")[1])

def get_instrument_specs(symbol=SYMBOL):
    now_ts = time.time()
    if now_ts - _instrument_cache["ts"] < 3600 and _instrument_cache["ts"] > 0:
        return _instrument_cache
    try:
        resp = session.get_instruments_info(category="linear", symbol=symbol)
        lst = resp.get("result", {}).get("list", [])
        if lst:
            info = lst[0]
            pf = info.get("priceFilter", {})
            lf = info.get("lotSizeFilter", {})
            tick_size = max(1e-6, safe_float(pf.get("tickSize"), 0.01))
            qty_step = max(1e-6, safe_float(lf.get("qtyStep"), 0.001))
            min_qty = max(qty_step, safe_float(lf.get("minOrderQty"), qty_step))
            min_notional = max(1.0, safe_float(lf.get("minNotionalValue"), 5.0))
            _instrument_cache.update({
                "ts": now_ts,
                "tick_size": tick_size,
                "price_scale": _calc_decimals(tick_size),
                "qty_step": qty_step,
                "qty_decimals": _calc_decimals(qty_step),
                "min_qty": min_qty,
                "min_notional": min_notional
            })
    except Exception as e:
        print(f"Instrument specs fetch warning ({symbol}): {e}")
    return _instrument_cache

def round_price_to_tick(price):
    specs = get_instrument_specs()
    tick = specs["tick_size"]
    scale = specs["price_scale"]
    return round(round(price / tick) * tick, scale)

def format_price(price):
    specs = get_instrument_specs()
    return f"{round_price_to_tick(price):.{specs['price_scale']}f}"

def floor_qty_to_step(raw_qty):
    specs = get_instrument_specs()
    step = specs["qty_step"]
    dec = specs["qty_decimals"]
    steps = math.floor((max(0.0, raw_qty) + 1e-12) / step)
    return round(steps * step, dec)

def ceil_qty_to_step(raw_qty):
    specs = get_instrument_specs()
    step = specs["qty_step"]
    dec = specs["qty_decimals"]
    steps = math.ceil(max(0.0, raw_qty) / step - 1e-12)
    return round(steps * step, dec)

def format_qty(qty_val):
    specs = get_instrument_specs()
    dec = specs["qty_decimals"]
    if dec == 0:
        return str(int(round(qty_val)))
    return f"{qty_val:.{dec}f}"

def format_local_dt(epoch_ms, fmt="%d.%m %H:%M"):
    if not epoch_ms:
        return "Н/Д"
    dt = datetime.datetime.fromtimestamp(epoch_ms / 1000.0, tz=LOCAL_TZ)
    return dt.strftime(fmt)

def check_auth(message, max_age_sec=None):
    if not message or not message.from_user or message.from_user.id != ALLOWED_USER_ID:
        return False
    if max_age_sec is not None and getattr(message, "date", None):
        age = time.time() - message.date
        if age > max_age_sec:
            try:
                bot.reply_to(
                    message,
                    f"⏳ <b>Команда устарела</b> (прошло {int(age)} сек > лимита {int(max_age_sec)} сек пока бот был офлайн/занят).\n"
                    f"Повторите команду вручную, если действие всё ещё актуально.",
                    parse_mode="HTML"
                )
            except Exception:
                pass
            return False
    return True

def load_state():
    default_state = {
        "qty": 0.01,
        "auto_trade": False,
        "auto_paused": False,
        "ai_pause_until": 0.0,
        "ai_quota_blocked_until": 0.0,
        "ai_quota_notified_until": 0.0,
        "ai_quota_model": "",
        "last_ai_check_at": 0.0,
        "last_ai_sentiment": "",
        "rr_ratio": 2.0,              # Соотношение риск:прибыль (по умолчанию 1:2)
        "risk_percent": 2.0,          # Фиксированный риск на сделку (% от бюджета)
        "auto_pilot": True,           # Авторасчет объема от фиксированного риска
        "fixed_qty_mode": False,      # False = от риска; True = ручной фикс (/set_qty)
        "sl_atr_mult": 2.0,           # Множитель ATR(14) для расчета SL
        "sl_percent": 2.0,            # Запасной лимит убытка в % от бюджета
        "early_cut_pct": 0.0,         # 0 = выкл (чистый 1:2 SL/TP)
        "dump_pause_until": 0.0,
        "entry_cooldown_until": 0.0,
        "budget": 1000.0,
        "trailing_drop": 0.0,         # 0 = выкл (чистый 1:2)
        "breakeven_at_1r": False,     # Выкл по умолчанию для чистой статистики 1:2
        "trailing_active": False,
        "breakeven_moved": False,
        "highest_price": 0.0,
        "sl_price": 0.0,
        "tp_price": 0.0,
        "in_position": False,
        "last_entry_candle_ts": "",
        "pending_close_sync": False,
        "pending_close_since": 0.0,
        "pending_close_silent": False,
        "position_opened_at": 0.0,
        "last_known_upnl": 0.0,
        "last_error_text": "",
        "error_notified": False,
        "last_pause_msg": 0.0,
        "aggression": "normal"
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or "symbols" in data:
                return default_state
            for k, v in default_state.items():
                if k not in data:
                    data[k] = v
            # Удаляем устаревшие ключи от старых версий
            for legacy_k in ("step", "max_dca", "dynamic_step", "lowest_price", "trade_direction", "waiting_entry_notified", "base_price", "pause_notified_until"):
                data.pop(legacy_k, None)
            return data
        except Exception as e:
            print(f"CRITICAL WARNING: Поврежден файл состояния {STATE_FILE}: {e}. Сохраняю резервную копию .corrupt")
            try:
                os.replace(STATE_FILE, f"{STATE_FILE}.corrupt")
            except Exception:
                pass
            return default_state
    return default_state

def save_state(st):
    with state_lock:
        snapshot = dict(st)
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, STATE_FILE)

state = load_state()

def get_klines(symbol=SYMBOL, interval="15", limit=120):
    try:
        resp = session.get_kline(category="linear", symbol=symbol, interval=interval, limit=limit)
        return list(reversed(resp['result']['list']))
    except Exception:
        return []

def calculate_atr(klines, period=14):
    if len(klines) < 2:
        return 0.0
    tr_list = []
    for i in range(1, len(klines)):
        high = float(klines[i][2])
        low = float(klines[i][3])
        prev_close = float(klines[i - 1][4])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        tr_list.append(tr)
    if len(tr_list) < period:
        return sum(tr_list) / len(tr_list)
    atr = sum(tr_list[:period]) / period
    for tr in tr_list[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr

def calculate_rsi(klines, period=14):
    """Классический RSI Уайлдера (RMA), совпадающий с TradingView."""
    if len(klines) < period + 1:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(klines)):
        change = float(klines[i][4]) - float(klines[i - 1][4])
        gains.append(max(0.0, change))
        losses.append(max(0.0, -change))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))

def calculate_ema(closes, period=200):
    if len(closes) < period:
        return None
    ema = sum(closes[:period]) / period
    multiplier = 2 / (period + 1)
    for price in closes[period:]:
        ema = (price - ema) * multiplier + ema
    return ema

def check_bearish_breakdown_for_cut(klines_15m):
    """Анализ слома структуры ТОЛЬКО по закрытым 15m свечам."""
    if not klines_15m or len(klines_15m) < 16:
        return False, "Недостаточно данных"
    try:
        closed = klines_15m[:-1]
        closes = [float(k[4]) for k in closed]
        opens = [float(k[1]) for k in closed]
        lows = [float(k[3]) for k in closed]
        volumes = [float(k[5]) for k in closed]

        curr_red = closes[-1] < opens[-1]
        c1_red = closes[-2] < opens[-2]
        c2_red = closes[-3] < opens[-3]

        local_min_past = min(lows[-10:-1])
        is_breakdown = closes[-1] < local_min_past

        avg_vol = sum(volumes[-15:-1]) / 14 if len(volumes) >= 15 else volumes[-1]
        high_sell_vol = volumes[-1] > (avg_vol * 1.5) or volumes[-2] > (avg_vol * 1.5)

        if is_breakdown and curr_red and high_sell_vol:
            return True, f"Пробой закрытой поддержки ({format_price(closes[-1])}) на 15m с объемом"
        if curr_red and c1_red and c2_red and high_sell_vol:
            return True, "Безоткатный слив (3 закрытые красные 15m свечи с объемом)"
        return False, ""
    except Exception as e:
        return False, str(e)

def analyze_market_entry(klines_15m, current_price, aggression="normal"):
    """
    Дисциплинированный алгоритм входа по ЗАКРЫТЫМ 15m свечам (klines_15m[:-1]):
    1. Исключает незакрытую текущую свечу.
    2. Требует строгого восходящего тренда: EMA20 > EMA50 и закрытие > EMA50.
    3. Запрещает покупать перегретые вершины (RSI > 68 в normal, > 72 в high).
    4. Ищет подтвержденный откат к EMA20 / в зону RSI 38-56 или чистый трендовый импульс.
    """
    if not klines_15m or len(klines_15m) < 52:
        return False, "Сбор закрытых свечей для EMA50...", 50.0, "UNKNOWN"

    closed = klines_15m[:-1]
    closes = [float(k[4]) for k in closed]
    opens = [float(k[1]) for k in closed]
    highs = [float(k[2]) for k in closed]
    lows = [float(k[3]) for k in closed]
    volumes = [float(k[5]) for k in closed]

    rsi = calculate_rsi(closed)
    ema_20 = calculate_ema(closes, 20)
    ema_50 = calculate_ema(closes, 50)

    if not ema_20 or not ema_50:
        return False, "Недостаточно данных для EMA", rsi, "UNKNOWN"

    last_close = closes[-1]
    last_open = opens[-1]
    prev_close = closes[-2]
    last_green = last_close > last_open
    prev_green = closes[-2] > opens[-2]

    avg_vol = sum(volumes[-15:-1]) / 14 if len(volumes) >= 15 else volumes[-1]
    healthy_vol = volumes[-1] >= (avg_vol * 0.80)

    upper_wick = highs[-1] - max(last_open, last_close)
    body = max(1e-9, abs(last_close - last_open))
    is_rejection_candle = (upper_wick > body * 1.8) and (upper_wick > (last_close * 0.0012))

    strict_uptrend = (ema_20 > ema_50) and (last_close > ema_50)
    if not strict_uptrend:
        return False, f"Нет бычьего тренда (EMA20={format_price(ema_20)} vs EMA50={format_price(ema_50)}, close={format_price(last_close)})", rsi, "NO_UPTREND"

    max_rsi = 72.0 if aggression == "high" else 68.0
    if rsi > max_rsi:
        return False, f"Перекупленность (RSI {rsi:.1f} > {max_rsi:.0f}). Жду остывания и отката", rsi, "OVERBOUGHT"

    if is_rejection_candle:
        return False, f"Длинная тень сверху на закрытой свече (риск разворота, RSI {rsi:.1f})", rsi, "REJECTION_WICK"

    touched_ema20 = (lows[-1] <= ema_20 * 1.002) or (lows[-2] <= ema_20 * 1.002)
    pullback_zone = (38.0 <= rsi <= 56.0) or touched_ema20
    if pullback_zone and last_green and (last_close > prev_close) and (current_price >= ema_50):
        return True, f"Подтвержденный отскок от поддержки/EMA20 в аптренде (RSI: {rsi:.1f})", rsi, "TREND_PULLBACK_LONG"

    if aggression == "high":
        if (52.0 <= rsi <= 66.0) and last_green and prev_green and (last_close > ema_20) and healthy_vol:
            return True, f"Импульсное продолжение тренда (2 зеленые закрытые 15m, RSI: {rsi:.1f})", rsi, "HIGH_MOMENTUM_LONG"
    else:
        if (48.0 <= rsi <= 62.0) and last_green and (last_close > ema_20) and (last_close > prev_close) and healthy_vol:
            return True, f"Устойчивый рост выше EMA20 (RSI: {rsi:.1f})", rsi, "NORMAL_TREND_LONG"

    return False, f"Тренд бычий, но нет четкой точки входа (RSI: {rsi:.1f}, жду подтверждения закрытой свечой)", rsi, "WAITING_SETUP"

def fetch_gold_news():
    """Загружает свежие макро/золотые новости из Google News RSS."""
    urls = [
        "https://news.google.com/rss/search?q=gold+price+XAUUSD+OR+Federal+Reserve+when:2d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=gold+market+bullion+when:2d&hl=en-US&gl=US&ceid=US:en"
    ]
    for url in urls:
        try:
            resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.content:
                root = ET.fromstring(resp.content)
                titles = []
                for item in root.findall('./channel/item')[:5]:
                    t_el = item.find('title')
                    if t_el is not None and t_el.text:
                        titles.append(f"- {t_el.text.strip()}")
                if titles:
                    return "\n".join(titles)
        except Exception:
            continue
    return ""

def _call_gemini_with_timeout(prompt, timeout_sec=GEMINI_TIMEOUT_SEC):
    """Запускает запрос к Gemini с жестким таймаутом, чтобы фоновый поток никогда не зависал."""
    box = {"resp": None, "err": None}
    done = threading.Event()

    def _worker():
        try:
            box["resp"] = gemini_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt
            )
        except Exception as exc:
            box["err"] = exc
        finally:
            done.set()

    threading.Thread(target=_worker, daemon=True).start()
    if not done.wait(timeout=timeout_sec):
        raise TimeoutError(f"Таймаут запроса к Gemini ({timeout_sec} сек)")
    if box["err"] is not None:
        raise box["err"]
    return box["resp"]

def _parse_gemini_retry_delay_sec(err_str):
    m = re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s", err_str)
    if m:
        return max(300, min(86400, int(float(m.group(1))) + 60))
    m2 = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s", err_str, re.IGNORECASE)
    if m2:
        hrs = int(m2.group(1) or 0)
        mins = int(m2.group(2) or 0)
        secs = float(m2.group(3) or 0)
        total = int(hrs * 3600 + mins * 60 + secs) + 60
        return max(300, min(86400, total))
    return 14400

def analyze_sentiment(news_text, rsi, atr, current_price):
    if not gemini_client:
        return "ERROR_NO_KEY", "GEMINI_API_KEY не установлен."
    if not news_text:
        return "ERROR_NO_NEWS", "Не удалось загрузить макро-новости по золоту."
    try:
        prompt = (
            "Ты профессиональный макро-аналитик рынка драгметаллов. Оцени, как новости и тех. индикаторы повлияют на цену золота (XAUTUSDT / XAUUSD) в краткосрок.\n"
            f"Текущая цена золота: {current_price:.2f}, RSI(14): {rsi:.1f}, ATR(14, 1h): {atr:.2f}\n"
            "Если RSI > 70 — золото перегрето (перекуплено), если < 30 — перепродано. Сильный рост USD/доходностей обычно давит на золото, геополитика и смягчение ФРС — поддерживают.\n"
            "Ответь СТРОГО в следующем формате (без лишних слов и markdown-разметки):\n"
            "СЕНТИМЕНТ: [одно слово POSITIVE, NEUTRAL или NEGATIVE]\n"
            "ПЕРЕВОД:\n"
            "[перевод заголовков и краткий вывод тех. анализа на русском, каждый с новой строки через дефис]\n\n"
            f"Заголовки:\n{news_text}"
        )
        response = _call_gemini_with_timeout(prompt, timeout_sec=GEMINI_TIMEOUT_SEC)
        result = (getattr(response, "text", None) or "").strip()
        if not result:
            return "ERROR", f"Пустой ответ от модели {GEMINI_MODEL}"

        sentiment = "NEUTRAL"
        translated = news_text

        if "СЕНТИМЕНТ:" in result:
            lines = result.split('\n')
            for i, line in enumerate(lines):
                if line.startswith("СЕНТИМЕНТ:"):
                    sent_str = line.replace("СЕНТИМЕНТ:", "").strip().upper()
                    if "NEGATIVE" in sent_str:
                        sentiment = "NEGATIVE"
                    elif "POSITIVE" in sent_str:
                        sentiment = "POSITIVE"
                    else:
                        sentiment = "NEUTRAL"
                elif line.startswith("ПЕРЕВОД:"):
                    translated = "\n".join(lines[i + 1:]).strip()
                    break
        else:
            if "NEGATIVE" in result.upper():
                sentiment = "NEGATIVE"
            elif "POSITIVE" in result.upper():
                sentiment = "POSITIVE"
            translated = result

        return sentiment, translated
    except Exception as e:
        err_str = str(e)
        print(f"Gemini AI error ({GEMINI_MODEL}): {err_str}")
        err_low = err_str.lower()
        if "429" in err_str or "resource_exhausted" in err_low or "quota" in err_low:
            delay_sec = _parse_gemini_retry_delay_sec(err_str)
            until_ts = time.time() + delay_sec
            until_str = format_local_dt(until_ts * 1000, "%d.%m %H:%M")
            with state_lock:
                state["ai_quota_blocked_until"] = until_ts
                state["ai_quota_model"] = GEMINI_MODEL
                state["last_ai_sentiment"] = ""
                save_state(state)
            return (
                "ERROR_QUOTA",
                f"Исчерпан дневной лимит Gemini Free Tier для {GEMINI_MODEL}. "
                f"ИИ-фильтр поставлен на паузу до {until_str} ({TZ_LABEL})."
            )
        return "ERROR", f"Ошибка Gemini API ({GEMINI_MODEL}): {truncate_text(err_str, 500)}"


# ================= БИРЖЕВЫЕ SL/TP И УТИЛИТЫ РИСК-МЕНЕДЖМЕНТА =================

def calculate_sl_tp_levels(entry_price, klines_15m=None, rr_ratio=None, sl_atr_mult=None):
    """
    Рассчитывает дистанцию Stop-Loss и Take-Profit в % от цены и tick_size (без жестких $ констант):
    - Минимум SL >= max(0.35% цены, 10 * tick_size), чтобы TP (>= 0.70%) уверенно перекрывал комиссии (~0.11%).
    - Максимум SL <= 2.5% цены.
    """
    specs = get_instrument_specs()
    with state_lock:
        if rr_ratio is None:
            rr_ratio = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
        if sl_atr_mult is None:
            sl_atr_mult = max(1.0, safe_float(state.get("sl_atr_mult", 2.0), 2.0))

    atr_val = 0.0
    if klines_15m and len(klines_15m) >= 16:
        atr_val = calculate_atr(klines_15m[:-1])

    min_sl_dist = max(entry_price * 0.0035, specs["tick_size"] * 10.0)
    max_sl_dist = max(min_sl_dist, entry_price * 0.025)
    sl_dist = max(min_sl_dist, atr_val * sl_atr_mult) if atr_val > 0 else min_sl_dist
    sl_dist = min(sl_dist, max_sl_dist)

    tp_dist = sl_dist * rr_ratio
    sl_price = round_price_to_tick(max(specs["tick_size"], entry_price - sl_dist))
    tp_price = round_price_to_tick(entry_price + tp_dist)
    return sl_price, tp_price, abs(entry_price - sl_price), abs(tp_price - entry_price)

def apply_exchange_tpsl(symbol=SYMBOL, sl_price=0.0, tp_price=0.0, pos_idx=0):
    params = {
        "category": "linear",
        "symbol": symbol,
        "tpslMode": "Full",
        "positionIdx": int(pos_idx),
    }
    if sl_price and sl_price > 0:
        params["stopLoss"] = format_price(sl_price)
        params["slTriggerBy"] = "MarkPrice"
    if tp_price and tp_price > 0:
        params["takeProfit"] = format_price(tp_price)
        params["tpTriggerBy"] = "LastPrice"

    try:
        return session.set_trading_stop(**params)
    except Exception as e:
        err_s = str(e)
        if "34040" in err_s:
            return {"retCode": 0, "retMsg": "not modified"}
        if int(pos_idx) == 0 and ("10001" in err_s or "position idx" in err_s.lower()):
            params["positionIdx"] = 1
            try:
                return session.set_trading_stop(**params)
            except Exception as e2:
                if "34040" in str(e2):
                    return {"retCode": 0, "retMsg": "not modified"}
                raise e2
        raise e

def place_entry_with_tpsl(symbol, side, qty_str, sl_price, tp_price, pos_idx=0):
    """
    Открывает рыночный ордер с биржевыми SL и TP.
    НЕ отправляет повторный ордер при сбое проверки позиции или сетевом таймауте.
    """
    try:
        resp = session.place_order(
            category="linear",
            symbol=symbol,
            side=side,
            orderType="Market",
            qty=qty_str,
            takeProfit=format_price(tp_price),
            stopLoss=format_price(sl_price),
            tpTriggerBy="LastPrice",
            slTriggerBy="MarkPrice",
            positionIdx=int(pos_idx)
        )
        return resp
    except Exception as e:
        err_lower = str(e).lower()
        # Проверяем позицию: если проверка упала по сети — НЕ делаем повторный ордер!
        pos_check = session.get_positions(category="linear", symbol=symbol)
        if pos_check.get("result", {}).get("list"):
            for p in pos_check["result"]["list"]:
                if safe_float(p.get("size", 0)) > 0:
                    detected_idx = int(p.get("positionIdx", pos_idx) or pos_idx)
                    apply_exchange_tpsl(symbol, sl_price=sl_price, tp_price=tp_price, pos_idx=detected_idx)
                    return {"retCode": 0, "retMsg": "position already opened, SL/TP attached"}

        retryable_markers = ("position idx", "tpsl", "takeprofit", "stoploss", "not support")
        if not any(m in err_lower for m in retryable_markers):
            raise e

        retry_idx = 1 if (int(pos_idx) == 0 and "position idx" in err_lower) else int(pos_idx)
        resp = session.place_order(
            category="linear",
            symbol=symbol,
            side=side,
            orderType="Market",
            qty=qty_str,
            positionIdx=retry_idx
        )
        try:
            apply_exchange_tpsl(symbol, sl_price=sl_price, tp_price=tp_price, pos_idx=retry_idx)
        except Exception as ts_err:
            print(f"Fallback set_trading_stop warning: {ts_err}")
        return resp

def get_safe_order_qty(current_price, sl_dist, budget):
    """Считает объем по шагу лота Bybit и minNotionalValue с потолком <= budget."""
    specs = get_instrument_specs()
    min_qty = specs["min_qty"]
    min_notional = specs["min_notional"]

    with state_lock:
        use_fixed_qty = bool(state.get("fixed_qty_mode", False)) and not bool(state.get("auto_pilot", True))
        risk_pct = max(0.25, safe_float(state.get("risk_percent", 2.0), 2.0))
        fixed_qty_val = safe_float(state.get("qty", 0.01), 0.01)

    max_qty_by_budget = budget / current_price if current_price > 0 else min_qty
    if not use_fixed_qty:
        risk_usdt = budget * (risk_pct / 100.0)
        qty_by_risk = (risk_usdt / sl_dist) if sl_dist > 0 else min_qty
        raw_qty = min(qty_by_risk, max_qty_by_budget)
    else:
        raw_qty = fixed_qty_val
        if raw_qty * current_price > budget:
            raw_qty = max_qty_by_budget

    floored_qty = floor_qty_to_step(raw_qty)
    final_qty = max(min_qty, floored_qty)

    effective_min_qty = min_qty
    if final_qty * current_price < min_notional and current_price > 0:
        effective_min_qty = max(min_qty, ceil_qty_to_step((min_notional * 1.02) / current_price))
        final_qty = max(final_qty, effective_min_qty)

    if final_qty * current_price > budget * 1.05 and final_qty <= effective_min_qty * 1.01:
        return None, f"Минимальный номинал {format_qty(final_qty)} {ASSET_NAME} (~{final_qty * current_price:.2f}$) превышает бюджет {budget:.1f}$"
    return final_qty, None


# ================= КОМАНДЫ БОТА =================

@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    if not check_auth(message):
        return
    with state_lock:
        rr = safe_float(state.get("rr_ratio", 2.0), 2.0)
    env_label = "🧪 DEMO (api-demo.bybit.com)" if DEMO_MODE else "🟢 LIVE (api.bybit.com)"
    bot.reply_to(
        message,
        f"🥇 <b>Торговый бот ЗОЛОТО {SYMBOL} [{env_label}]</b>\n"
        f"<i>Одиночные сделки + Биржевой SL/TP</i>\n\n"
        "📊 <b>Статистика и отчеты:</b>\n"
        "/stats или /report - 📈 Полная статистика (WinRate, PnL, Fees)\n"
        "/export_csv - 📥 Выгрузить историю сделок в CSV (Excel)\n"
        "/last_trades - 🧾 Последние 10 закрытых сделок\n"
        "/profit - 💸 Быстрый PnL за последние 50 сделок\n\n"
        f"⚡ <b>Управление торговлей (R:R 1:{rr:g}):</b>\n"
        "/start_auto - Запустить автоторговлю\n"
        "/stop_auto - Остановить автоторговлю\n"
        "/status - 🤖 Статус бота (торгует/нет, SL/TP на бирже) + Аналитика\n"
        "/force_buy - Мгновенно открыть ручной ЛОНГ с биржевым SL/TP\n"
        "/close_all - Закрыть все позиции\n\n"
        "⚙️ <b>Риск-менеджмент и ИИ:</b>\n"
        "/set_rr [2.0] - Соотношение Risk:Reward (например 1:2)\n"
        "/set_risk [2.0] - Риск на сделку (%) для AutoPilot\n"
        "/set_breakeven [0|1] - Авто-перевод в БУ на +1R (0 = чистый 1:2)\n"
        "/set_aggression [normal/high] - Режим фильтра входа\n"
        "/set_trailing [0|DROP] - Трейлинг после +1.25R (0 = чистый 1:2)\n"
        "/set_early_cut [0|%] - Досрочный срез (% от SL, 0 = выкл)\n"
        "/set_sl_atr [2.0] - Множитель ATR для расчета SL\n"
        f"/check_ai - ИИ-анализ рынка золота ({html.escape(GEMINI_MODEL)})\n"
        "/check_keys - 🔑 Проверка ключей, IP и среды\n"
        "/balance, /price, /set_budget, /set_qty, /set_sl, /set_leverage, /auto_pilot",
        parse_mode="HTML"
    )

@bot.message_handler(commands=['force_buy'])
def force_buy_cmd(message):
    if not check_auth(message, max_age_sec=120):
        return
    try:
        with trade_lock:
            response = session.get_tickers(category="linear", symbol=SYMBOL)
            current_price = float(response['result']['list'][0]['lastPrice'])

            pos_resp = session.get_positions(category="linear", symbol=SYMBOL)
            pos_size = 0.0
            pos_idx = 0
            if pos_resp.get('result') and pos_resp['result'].get('list'):
                p0 = pos_resp['result']['list'][0]
                pos_size = safe_float(p0.get('size', 0))
                pos_idx = int(p0.get('positionIdx', 0) or 0)

            if pos_size > 0:
                bot.reply_to(message, f"⚠️ У вас уже открыта позиция <b>{pos_size} {ASSET_NAME}</b>! Дождитесь закрытия или используйте /close_all.", parse_mode="HTML")
                return

            klines = get_klines(SYMBOL, "15", 120)
            with state_lock:
                rr = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
                budget = safe_float(state.get("budget", 1000.0), 1000.0)

            sl_price, tp_price, sl_dist, tp_dist = calculate_sl_tp_levels(current_price, klines, rr_ratio=rr)
            order_qty, qty_err = get_safe_order_qty(current_price, sl_dist, budget)
            if qty_err:
                bot.reply_to(message, f"⚠️ {html.escape(qty_err)}", parse_mode="HTML")
                return
            qty_str = format_qty(order_qty)

            place_entry_with_tpsl(SYMBOL, "Buy", qty_str, sl_price, tp_price, pos_idx=pos_idx)

            now_fb = time.time()
            with state_lock:
                state["in_position"] = True
                state["position_opened_at"] = now_fb
                state["last_known_upnl"] = 0.0
                state["pending_close_sync"] = False
                state["pending_close_silent"] = False
                if klines and len(klines) >= 2:
                    state["last_entry_candle_ts"] = str(klines[-2][0])
                state["sl_price"] = sl_price
                state["tp_price"] = tp_price
                state["highest_price"] = current_price
                state["trailing_active"] = False
                state["breakeven_moved"] = False
                state.pop("sl_watchdog_notified", None)
                state.pop("sl_watchdog_err_notified", None)
                save_state(state)
                auto_on = bool(state.get("auto_trade", False))

        risk_usd = float(qty_str) * sl_dist
        risk_pct_real = (risk_usd / budget * 100.0) if budget > 0 else 0.0
        auto_note = "Автоторговля ВКЛ." if auto_on else "Автоторговля ВЫКЛ (позиция под защитой SL/TP и Watchdog)."
        bot.reply_to(
            message,
            f"⚡ <b>Открыта ручная сделка ЛОНГ 🟢 ({SYMBOL})</b>\n"
            f"• Вход: <b>{format_price(current_price)} USDT</b> | Объем: <b>{qty_str} {ASSET_NAME}</b>\n"
            f"• Биржевой TP (1:{rr:g}): <code>{format_price(tp_price)} USDT</code> (+{tp_dist:.2f}$)\n"
            f"• Биржевой SL: <code>{format_price(sl_price)} USDT</code> (-{sl_dist:.2f}$ | Риск: <b>{risk_usd:.2f}$ / {risk_pct_real:.2f}%</b>)\n"
            f"<i>{auto_note}</i>",
            parse_mode="HTML"
        )
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при входе: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['set_aggression'])
def set_aggression_cmd(message):
    if not check_auth(message):
        return
    try:
        parts = message.text.split()
        if len(parts) > 1 and parts[1].lower() in ['high', 'normal']:
            val = parts[1].lower()
            with state_lock:
                state["aggression"] = val
                save_state(state)
            desc = "Сбалансированный вход по закрытым 15m свечам (EMA20 > EMA50, RSI 38-68)" if val == "normal" else "Активный вход в растущий тренд (EMA20 > EMA50, RSI до 72)"
            bot.reply_to(message, f"✅ Режим входа установлен: <b>{val.upper()}</b>\n{desc}", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_aggression normal</code> (или <code>high</code>)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['set_trailing'])
def set_trailing_cmd(message):
    if not check_auth(message):
        return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            drop = float(parts[1])
            if not math.isfinite(drop) or drop < 0:
                bot.reply_to(message, "❌ Откат для трейлинга должен быть >= 0.")
                return
            with state_lock:
                state["trailing_drop"] = drop
                save_state(state)
            if drop == 0:
                bot.reply_to(message, "✅ Трейлинг отключен (чистый биржевой 1:2 SL/TP).")
            else:
                bot.reply_to(message, f"✅ Трейлинг-откат для золота установлен на <b>{drop} USDT</b> (активируется после +1.25R).", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_trailing 0</code> (выкл) или <code>/set_trailing 10</code> (откат в $ за унцию)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['set_rr'])
def set_rr_cmd(message):
    if not check_auth(message):
        return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            val = float(parts[1])
            if not math.isfinite(val) or val < 1.5 or val > 10.0:
                bot.reply_to(message, "❌ Укажите соотношение Risk:Reward от 1.5 до 10.0 (например: <code>/set_rr 2.0</code>).", parse_mode="HTML")
                return
            with state_lock:
                state["rr_ratio"] = val
                save_state(state)
            bot.reply_to(message, f"✅ Соотношение Risk:Reward установлено на <b>1:{val:g}</b>", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_rr 2.0</code> (для 1:2)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['set_risk'])
def set_risk_cmd(message):
    if not check_auth(message):
        return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            val = float(parts[1])
            if not math.isfinite(val) or val < 0.25 or val > 10.0:
                bot.reply_to(message, "❌ Риск на сделку должен быть от 0.25% до 10.0%.")
                return
            with state_lock:
                state["risk_percent"] = val
                state["fixed_qty_mode"] = False
                state["auto_pilot"] = True
                save_state(state)
                budget = safe_float(state.get("budget", 1000.0), 1000.0)
            bot.reply_to(
                message,
                f"✅ Целевой риск на сделку: <b>{val:.2f}%</b> (макс. до ~<b>{budget * val / 100:.2f} USDT</b> при лимите номинала {budget:.0f}$).\n"
                f"Объём {ASSET_NAME} подбирается автоматически под ширину стопа.",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(message, "Использование: <code>/set_risk 2.0</code>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['set_breakeven'])
def set_breakeven_cmd(message):
    if not check_auth(message):
        return
    try:
        parts = message.text.split()
        if len(parts) > 1 and parts[1] in ("0", "1", "off", "on"):
            enabled = parts[1] in ("1", "on")
            with state_lock:
                state["breakeven_at_1r"] = enabled
                save_state(state)
            if enabled:
                bot.reply_to(message, "✅ Автоперевод SL в безубыток на +1R <b>ВКЛЮЧЕН</b>.", parse_mode="HTML")
            else:
                bot.reply_to(message, "✅ Автоперевод SL в безубыток <b>ВЫКЛЮЧЕН</b> (чистая статистика 1:2).", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_breakeven 0</code> (выкл) или <code>/set_breakeven 1</code> (вкл)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['start_auto'])
def start_auto(message):
    if not check_auth(message, max_age_sec=300):
        return
    try:
        response = session.get_tickers(category="linear", symbol=SYMBOL)
        current_price = float(response['result']['list'][0]['lastPrice'])
        with state_lock:
            state["auto_trade"] = True
            state["auto_paused"] = False
            state["ai_pause_until"] = 0.0
            save_state(state)
        bot.reply_to(message, f"✅ Автоторговля золотом ({SYMBOL}) ЗАПУЩЕНА!\nТекущая цена: {format_price(current_price)}")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@bot.message_handler(commands=['stop_auto'])
def stop_auto(message):
    if not check_auth(message):
        return
    with state_lock:
        state["auto_trade"] = False
        state["auto_paused"] = False
        state["ai_pause_until"] = 0.0
        save_state(state)
    bot.reply_to(message, f"⏸ Новые автовходы {SYMBOL} ОСТАНОВЛЕНЫ (если есть открытая позиция, она продолжает сопровождаться).")

@bot.message_handler(commands=['status'])
def get_status(message):
    if not check_auth(message):
        return
    try:
        status_text = generate_full_status_text()
        bot.reply_to(message, status_text, reply_markup=get_status_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        with state_lock:
            ec_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
            tr_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
            auto_trade = bool(state.get('auto_trade'))
            auto_paused = bool(state.get('auto_paused'))
            aggr = str(state.get('aggression', 'normal')).upper()
            rr = safe_float(state.get('rr_ratio', 2.0), 2.0)
            use_fixed = bool(state.get('fixed_qty_mode')) and not bool(state.get('auto_pilot', True))
            qty_val = state.get('qty', 0.01)
            risk_pct = safe_float(state.get('risk_percent', 2.0), 2.0)
            budget = state.get('budget', 1000)
            be_on = bool(state.get('breakeven_at_1r', False))
        env_tag = "DEMO" if DEMO_MODE else "LIVE"
        status_text = (
            f"🥇 <b>Статус бота ({SYMBOL} • {env_tag})</b>\n\n"
            f"Автоторговля: {'✅ ВКЛ' if auto_trade else '⏸ ВЫКЛ'}\n"
            f"Пауза входов (ИИ): {'⏸ ДА' if auto_paused else 'НЕТ'}\n"
            f"Режим входа: <b>{aggr}</b>\n"
            f"Риск:Прибыль: <b>1:{rr:g}</b>\n"
            f"Расчет объема: <b>{'Фикс ' + str(qty_val) + ' ' + ASSET_NAME if use_fixed else 'До ' + str(risk_pct) + '%'}</b> | Лимит: <code>{budget} USDT</code>\n"
            f"Безубыток на +1R: {'✅ ВКЛ' if be_on else 'ВЫКЛ (чистый 1:2)'}\n"
            f"Early Cut: <b>{f'{ec_pct:.0f}% от SL' if ec_pct > 0 else 'ВЫКЛ'}</b>\n"
            f"Трейлинг: <b>{f'{tr_drop:.1f} USDT' if tr_drop > 0 else 'ВЫКЛ (чистый 1:2)'}</b>\n\n"
            f"⚠️ Ошибка получения расширенных данных: <code>{html.escape(str(e))}</code>"
        )
        bot.reply_to(message, status_text, parse_mode="HTML")

@bot.message_handler(commands=['check_keys'])
def check_keys_cmd(message):
    if not check_auth(message):
        return
    key_status = "Установлен" if API_KEY else "НЕ УСТАНОВЛЕН"
    secret_status = "Установлен" if API_SECRET else "НЕ УСТАНОВЛЕН"
    masked_key = f"{API_KEY[:4]}...{API_KEY[-4:]}" if API_KEY and len(API_KEY) > 8 else "Нет"
    env_desc = "🧪 <b>DEMO TRADING</b> (<code>api-demo.bybit.com</code>)" if DEMO_MODE else "🟢 <b>LIVE MAINNET</b> (<code>api.bybit.com</code>)"
    expected_vars = "BYBIT_DEMO_API_KEY / BYBIT_DEMO_API_SECRET" if DEMO_MODE else "BYBIT_API_KEY / BYBIT_API_SECRET"

    ip_info_str = "не определен"
    try:
        ip_kwargs = {"timeout": 3}
        if BYBIT_PROXY:
            ip_kwargs["proxies"] = {"http": BYBIT_PROXY, "https": BYBIT_PROXY}
        ip_resp = requests.get("https://ipinfo.io/json", **ip_kwargs).json()
        ip_addr = html.escape(str(ip_resp.get("ip", "?")))
        country = html.escape(str(ip_resp.get("country", "?")))
        city = html.escape(str(ip_resp.get("city", "")))
        org = html.escape(str(ip_resp.get("org", ""))[:40])
        ip_info_str = f"<code>{ip_addr}</code> ({country}{f', {city}' if city else ''})"
        if org:
            ip_info_str += f" | <i>{org}</i>"
    except Exception:
        pass

    specs = get_instrument_specs()
    proxy_desc = "ВКЛ (BYBIT_PROXY)" if BYBIT_PROXY else "ВЫКЛ"

    reply = (
        f"🔑 <b>Диагностика ключей и сети ({SYMBOL}):</b>\n"
        f"<b>Среда:</b> {env_desc}\n"
        f"<b>Переменные:</b> <code>{expected_vars}</code>\n"
        f"<b>IP для Bybit:</b> {ip_info_str}\n"
        f"<b>Прокси:</b> {proxy_desc}\n"
        f"<b>Спецификация {SYMBOL}:</b> tick=<code>{specs['tick_size']}</code>, minQty=<code>{specs['min_qty']}</code>, step=<code>{specs['qty_step']}</code>\n"
        f"<b>Файл состояния:</b> <code>{html.escape(STATE_FILE)}</code>\n"
        f"<b>API_KEY:</b> {key_status} ({masked_key})\n"
        f"<b>API_SECRET:</b> {secret_status}\n\n"
        f"<i>Регион Railway должен быть вне США (например EU West Amsterdam), а для сохранения состояния между деплоями подключите Volume (например STATE_DIR=/data).</i>"
    )
    bot.reply_to(message, reply, parse_mode="HTML")

@bot.message_handler(commands=['check_ai'])
def check_ai_manual(message):
    if not check_auth(message):
        return
    parts = (message.text or "").split()
    force_check = len(parts) > 1 and parts[1].lower() == "force"
    now_ts = time.time()
    with state_lock:
        quota_until = safe_float(state.get("ai_quota_blocked_until", 0.0), 0.0)
        quota_model = state.get("ai_quota_model", "")
        if quota_model and quota_model != GEMINI_MODEL:
            quota_until = 0.0
    if not force_check and now_ts < quota_until:
        until_str = format_local_dt(quota_until * 1000, "%d.%m %H:%M")
        bot.reply_to(
            message,
            f"⏳ <b>Квота Gemini ({html.escape(GEMINI_MODEL)}) временно исчерпана</b> (пауза до <b>{until_str} {TZ_LABEL}</b>).\n"
            f"<i>Бот сейчас работает по теханализу. Чтобы проверить принудительно (если обновили ключ), введите /check_ai force</i>",
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        return

    bot.reply_to(message, f"🧠 Собираю макро-новости и тех. анализ для золота ({SYMBOL})...")
    news = fetch_gold_news()
    klines = get_klines(SYMBOL, "60", 120)
    closed_k = klines[:-1] if len(klines) > 15 else klines
    rsi = calculate_rsi(closed_k)
    atr = calculate_atr(closed_k)

    try:
        response = session.get_tickers(category="linear", symbol=SYMBOL)
        current_price = float(response['result']['list'][0]['lastPrice'])
    except Exception:
        current_price = 0.0

    sentiment, translated = analyze_sentiment(news, rsi, atr, current_price)
    if sentiment not in ("ERROR", "ERROR_QUOTA", "ERROR_NO_KEY", "ERROR_NO_NEWS"):
        with state_lock:
            state["ai_quota_blocked_until"] = 0.0
            state["ai_quota_notified_until"] = 0.0
            state["ai_quota_model"] = ""
            save_state(state)
    safe_report = html.escape(truncate_text(translated, 3000))
    bot.reply_to(
        message,
        f"📊 <b>Тех. данные ({SYMBOL}):</b>\nЦена: {format_price(current_price)}\nRSI(1h): {rsi:.1f}\nATR(1h): {atr:.2f}\n\n"
        f"<b>ИИ-Сентимент:</b> {html.escape(str(sentiment))}\n\n<b>Отчет ИИ:</b>\n{safe_report}",
        parse_mode="HTML",
        disable_web_page_preview=True
    )

@bot.message_handler(commands=['balance'])
def get_balance(message):
    if not check_auth(message):
        return
    try:
        response = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
        if not response.get('result') or not response['result'].get('list'):
            response = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")

        if response.get('result') and response['result'].get('list'):
            coins = response['result']['list'][0].get('coin', [])
            bal = "0.0"
            for c in coins:
                if c.get('coin') == 'USDT':
                    bal = c.get('walletBalance', '0')
                    break
            bot.reply_to(message, f"💰 <b>Баланс:</b> {float(bal):.2f} USDT", parse_mode="HTML")
        else:
            bot.reply_to(message, "❌ Баланс USDT не найден. Проверьте права API-ключа.")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка получения баланса: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['price'])
def get_price(message):
    if not check_auth(message):
        return
    try:
        response = session.get_tickers(category="linear", symbol=SYMBOL)
        price = float(response['result']['list'][0]['lastPrice'])
        bot.reply_to(message, f"🥇 Текущая цена <b>{SYMBOL}</b>: <b>{format_price(price)}</b>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['set_qty'])
def set_qty(message):
    if not check_auth(message):
        return
    try:
        specs = get_instrument_specs()
        min_qty = specs["min_qty"]
        arg = message.text.split()[1].lower()
        if arg == "auto":
            with state_lock:
                state["fixed_qty_mode"] = False
                state["auto_pilot"] = True
                save_state(state)
                rp = safe_float(state.get('risk_percent', 2.0), 2.0)
            bot.reply_to(message, f"✅ Включен авторасчет объема (целевой риск до <b>{rp:.2f}%</b>).", parse_mode="HTML")
            return
        raw_num = float(arg)
        if not math.isfinite(raw_num) or raw_num <= 0:
            bot.reply_to(message, f"❌ Укажите положительный объем (минимум {format_qty(min_qty)} {ASSET_NAME}).")
            return
        val = floor_qty_to_step(raw_num)
        if val < min_qty:
            bot.reply_to(message, f"❌ Минимальный объем на Bybit для {SYMBOL}: {format_qty(min_qty)} {ASSET_NAME}.")
            return
        with state_lock:
            state["qty"] = val
            state["fixed_qty_mode"] = True
            state["auto_pilot"] = False
            save_state(state)
        bot.reply_to(
            message,
            f"✅ Установлен фиксированный объем <b>{format_qty(val)} {ASSET_NAME}</b>.\n"
            f"<i>⚠️ При фиксированном лоте риск в $ меняется от ширины SL. Вернуть авторасчет: /set_qty auto</i>",
            parse_mode="HTML"
        )
    except Exception:
        bot.reply_to(message, "Использование: /set_qty auto или /set_qty 0.05")

@bot.message_handler(commands=['set_early_cut'])
def set_early_cut(message):
    if not check_auth(message):
        return
    try:
        val = float(message.text.split()[1])
        if not math.isfinite(val) or val < 0 or val > 90:
            bot.reply_to(message, "❌ Укажите % от дистанции SL от 0 (выкл) до 90 (например: /set_early_cut 50).")
            return
        with state_lock:
            state["early_cut_pct"] = val
            save_state(state)
        if val == 0:
            bot.reply_to(message, "✅ Early Cut ВЫКЛЮЧЕН (позиция держится строго до биржевого SL/TP 1:2).")
        else:
            bot.reply_to(message, f"✅ Early Cut установлен на <b>{val:.0f}% от дистанции SL</b> (при пробое структуры на закрытой 15m свече).", parse_mode="HTML")
    except Exception:
        bot.reply_to(message, "Использование: /set_early_cut 0 (выкл) или /set_early_cut 50")

@bot.message_handler(commands=['set_sl_atr'])
def set_sl_atr(message):
    if not check_auth(message):
        return
    try:
        val = float(message.text.split()[1])
        if not math.isfinite(val) or val < 1.0 or val > 4.0:
            bot.reply_to(message, "❌ Множитель ATR для SL должен быть от 1.0 до 4.0 (например: /set_sl_atr 2.0).")
            return
        with state_lock:
            state["sl_atr_mult"] = val
            save_state(state)
        bot.reply_to(message, f"✅ Множитель SL по ATR(14) установлен на <b>x{val:g}</b>.", parse_mode="HTML")
    except Exception:
        bot.reply_to(message, "Использование: /set_sl_atr 2.0")

@bot.message_handler(commands=['set_sl'])
def set_sl(message):
    if not check_auth(message):
        return
    try:
        val = float(message.text.split()[1])
        if not math.isfinite(val) or val < 0.5 or val > 50.0:
            bot.reply_to(message, "❌ Лимит аварийного Stop-Loss должен быть от 0.5% до 50% (например: /set_sl 2).")
            return
        with state_lock:
            state["sl_percent"] = val
            save_state(state)
        bot.reply_to(message, f"✅ Лимит аварийного Stop-Loss установлен на {val:g}% от бюджета")
    except Exception:
        bot.reply_to(message, "Использование: /set_sl 2")

@bot.message_handler(commands=['set_budget'])
def set_budget(message):
    if not check_auth(message):
        return
    try:
        val = float(message.text.split()[1])
        if not math.isfinite(val) or val < 10.0:
            bot.reply_to(message, "❌ Бюджет должен быть числом от 10 USDT и выше (например: /set_budget 1000).")
            return
        with state_lock:
            state["budget"] = val
            save_state(state)
        bot.reply_to(message, f"✅ Бюджет (максимальный номинал позиции) установлен на {val:g} USDT")
    except Exception:
        bot.reply_to(message, "Использование: /set_budget 1000")

@bot.message_handler(commands=['close_all'])
def close_all(message):
    if not check_auth(message, max_age_sec=120):
        return
    try:
        with trade_lock:
            pos_resp = session.get_positions(category="linear", symbol=SYMBOL)
            for p in pos_resp['result']['list']:
                if safe_float(p.get('size', 0)) > 0:
                    side = "Sell" if p['side'] == "Buy" else "Buy"
                    p_idx = int(p.get('positionIdx', 0) or 0)
                    session.place_order(category="linear", symbol=SYMBOL, side=side, orderType="Market", qty=p['size'], reduceOnly=True, positionIdx=p_idx)
            with state_lock:
                state["in_position"] = False
                state["pending_close_sync"] = True
                state["pending_close_since"] = time.time()
                state["pending_close_silent"] = True
                state["trailing_active"] = False
                state["breakeven_moved"] = False
                state["highest_price"] = 0.0
                state["sl_price"] = 0.0
                state["tp_price"] = 0.0
                state.pop("highest_price_notified", None)
                state.pop("budget_exceeded_notified", None)
                state.pop("margin_error_notified", None)
                state.pop("sl_watchdog_notified", None)
                state.pop("sl_watchdog_err_notified", None)
                save_state(state)
        bot.reply_to(message, f"✅ Все позиции по {SYMBOL} закрыты!")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['set_leverage'])
def set_leverage(message):
    if not check_auth(message):
        return
    try:
        val = int(message.text.split()[1])
        if val < 1 or val > 50:
            bot.reply_to(message, "❌ Плечо должно быть целым числом от 1 до 50 (например: /set_leverage 5).")
            return
        session.set_leverage(category="linear", symbol=SYMBOL, buyLeverage=str(val), sellLeverage=str(val))
        bot.reply_to(message, f"✅ Плечо по {SYMBOL} установлено на {val}x")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['auto_pilot'])
def auto_pilot_toggle(message):
    if not check_auth(message):
        return
    with state_lock:
        current = state.get("auto_pilot", True)
        new_val = not current
        state["auto_pilot"] = new_val
        state["fixed_qty_mode"] = not new_val
        save_state(state)
        rp = state.get('risk_percent', 2.0)
        q = state.get('qty', 0.01)

    if new_val:
        bot.reply_to(message, f"🧠 <b>ДИНАМИЧЕСКИЙ РИСК-САЙЗИНГ ВКЛЮЧЕН!</b>\nОбъем рассчитывается под риск до <b>{rp:.2f}%</b>.", parse_mode="HTML")
    else:
        bot.reply_to(message, f"🧠 Переключено на фиксированный объем: <code>{q} {ASSET_NAME}</code> (/set_qty auto для возврата).", parse_mode="HTML")


# ================= СТАТИСТИКА И ОТЧЕТНОСТЬ (BYBIT V5 ПАГИНАЦИЯ + ПРАВИЛЬНЫЕ КОМИССИИ/СТОРОНЫ) =================

def fetch_closed_trades(period_hours=None, limit=None):
    """
    Загружает закрытые сделки из Bybit Closed PnL API с учетом лимита окна 7 дней и пагинации cursor.
    - period_hours=24 -> за последние 24 часа
    - period_hours=720 -> за 30 дней (разбивка по 7-дневным чанкам)
    - period_hours=None -> за последние 90 дней (или до limit, если задан)
    """
    try:
        total_hours = period_hours if period_hours is not None else (90 * 24)
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - int(total_hours * 3600 * 1000)
        chunk_ms = 7 * 24 * 3600 * 1000 - 60000  # Чуть меньше 7 дней, чтобы уложиться в лимит Bybit V5

        all_trades = []
        seen_ids = set()
        chunk_end = now_ms
        max_chunks = 14 if period_hours is None else max(1, math.ceil(total_hours / (7 * 24)) + 1)

        for _ in range(max_chunks):
            if chunk_end <= start_ms:
                break
            chunk_start = max(start_ms, chunk_end - chunk_ms)
            cursor = None
            for _page in range(5):
                params = {
                    "category": "linear",
                    "symbol": SYMBOL,
                    "startTime": int(chunk_start),
                    "endTime": int(chunk_end),
                    "limit": 100
                }
                if cursor:
                    params["cursor"] = cursor
                resp = session.get_closed_pnl(**params)
                res = resp.get("result", {})
                lst = res.get("list", [])
                for t in lst:
                    if t.get("symbol", SYMBOL) != SYMBOL:
                        continue
                    uid = f"{t.get('orderId','')}_{t.get('updatedTime','')}_{t.get('closedPnl','')}"
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        all_trades.append(t)
                cursor = res.get("nextPageCursor")
                if not cursor or not lst:
                    break
                if limit and len(all_trades) >= limit:
                    break
            if limit and len(all_trades) >= limit:
                break
            chunk_end = chunk_start - 1

        all_trades.sort(key=lambda x: safe_float(x.get("updatedTime") or x.get("createdTime"), 0), reverse=True)
        if limit:
            return all_trades[:limit]
        return all_trades
    except Exception as e:
        print(f"Error fetching closed trades ({SYMBOL}): {e}")
        return []

def _extract_closed_pnl_fee(trade_dict):
    """В Bybit V5 /v5/position/closed-pnl комиссии лежат в openFee и closeFee."""
    open_f = abs(safe_float(trade_dict.get("openFee"), 0.0))
    close_f = abs(safe_float(trade_dict.get("closeFee"), 0.0))
    if open_f > 0 or close_f > 0:
        return open_f + close_f
    return abs(safe_float(trade_dict.get("cumExecFee"), 0.0) or safe_float(trade_dict.get("execFee"), 0.0))

def compute_trade_metrics(trades):
    if not trades:
        return {
            "total_trades": 0, "wins": 0, "losses": 0, "breakeven": 0,
            "win_rate": 0.0, "net_pnl": 0.0, "gross_profit": 0.0, "gross_loss": 0.0,
            "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
            "best_trade": 0.0, "worst_trade": 0.0, "total_fees": 0.0, "total_volume": 0.0
        }

    wins_list, losses_list, be_list, pnls = [], [], [], []
    total_fees = 0.0
    total_volume = 0.0

    for t in trades:
        pnl = safe_float(t.get('closedPnl', 0))
        qty = safe_float(t.get('qty', 0))
        exit_p = safe_float(t.get('avgExitPrice', 0)) or safe_float(t.get('orderPrice', 0))
        fee = _extract_closed_pnl_fee(t)

        total_fees += fee
        total_volume += (qty * exit_p)
        pnls.append(pnl)

        if pnl > 0.00001:
            wins_list.append(pnl)
        elif pnl < -0.00001:
            losses_list.append(abs(pnl))
        else:
            be_list.append(pnl)

    total_count = len(trades)
    wins_count = len(wins_list)
    losses_count = len(losses_list)
    be_count = len(be_list)
    net_pnl = sum(pnls)
    gross_profit = sum(wins_list)
    gross_loss = sum(losses_list)
    win_rate = (wins_count / total_count * 100.0) if total_count > 0 else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.99 if gross_profit > 0 else 1.0)

    return {
        "total_trades": total_count,
        "wins": wins_count,
        "losses": losses_count,
        "breakeven": be_count,
        "win_rate": win_rate,
        "net_pnl": net_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": profit_factor,
        "avg_win": (gross_profit / wins_count) if wins_count > 0 else 0.0,
        "avg_loss": (gross_loss / losses_count) if losses_count > 0 else 0.0,
        "best_trade": max(pnls) if pnls else 0.0,
        "worst_trade": min(pnls) if pnls else 0.0,
        "total_fees": total_fees,
        "total_volume": total_volume
    }

def get_status_inline_keyboard():
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("🔄 Обновить статус", callback_data="status_refresh"),
        InlineKeyboardButton("📊 Полный отчет", callback_data="stats_all")
    )
    markup.add(
        InlineKeyboardButton("⏱ 24 часа", callback_data="stats_24h"),
        InlineKeyboardButton("📅 7 дней", callback_data="stats_7d")
    )
    markup.add(
        InlineKeyboardButton("🧾 Посл. 10 сделок", callback_data="stats_recent"),
        InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv")
    )
    return markup

def get_stats_inline_keyboard():
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("🤖 Статус бота", callback_data="show_status"),
        InlineKeyboardButton("🏆 За 90 дней", callback_data="stats_all")
    )
    markup.add(
        InlineKeyboardButton("⏱ 24 часа", callback_data="stats_24h"),
        InlineKeyboardButton("📅 7 дней", callback_data="stats_7d")
    )
    markup.add(
        InlineKeyboardButton("🗓 30 дней", callback_data="stats_30d"),
        InlineKeyboardButton("🧾 Посл. 10 сделок", callback_data="stats_recent")
    )
    markup.add(InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv"))
    return markup

def generate_full_status_text():
    with state_lock:
        is_auto = state.get("auto_trade", False)
        is_paused = state.get("auto_paused", False)
        use_fixed_qty = bool(state.get("fixed_qty_mode", False)) and not bool(state.get("auto_pilot", True))
        qty = state.get("qty", 0.01)
        risk_pct = safe_float(state.get("risk_percent", 2.0), 2.0)
        aggression = str(state.get("aggression", "normal")).upper()
        rr_ratio = safe_float(state.get("rr_ratio", 2.0), 2.0)
        budget = safe_float(state.get("budget", 1000.0), 1000.0)
        sl_atr_mult = safe_float(state.get("sl_atr_mult", 2.0), 2.0)
        early_cut_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
        trailing_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
        trailing_active_flag = bool(state.get("trailing_active"))
        be_moved = bool(state.get("breakeven_moved"))
        be_enabled = bool(state.get("breakeven_at_1r", False))

    if is_auto and is_paused:
        status_trade_str = "⏸ <b>НА ПАУЗЕ ИИ</b> (Новые входы закрыты, открытые позиции под защитой)"
    elif is_auto:
        status_trade_str = "🟢 <b>АКТИВНА (ТОРГУЕТ)</b>"
    else:
        status_trade_str = "🛑 <b>ВЫКЛЮЧЕНА (Остановлена)</b>"

    auto_pilot_str = f"⏸ ВЫКЛ (Фикс {qty} {ASSET_NAME})" if use_fixed_qty else f"✅ ВКЛ (Риск до {risk_pct:.2f}%)"

    current_price = 0.0
    try:
        ticker_resp = session.get_tickers(category="linear", symbol=SYMBOL)
        if ticker_resp.get("result", {}).get("list"):
            current_price = safe_float(ticker_resp["result"]["list"][0].get("lastPrice", 0))
    except Exception as e:
        print(f"Status ticker fetch error: {e}")

    pos_size = 0.0
    avg_price = 0.0
    unrealised_pnl = 0.0
    pos_margin = 0.0
    pos_value = 0.0
    liq_price = 0.0
    exch_sl = 0.0
    exch_tp = 0.0
    pos_side = "None"
    try:
        pos_resp = session.get_positions(category="linear", symbol=SYMBOL)
        if pos_resp.get("result", {}).get("list"):
            p_data = pos_resp["result"]["list"][0]
            pos_size = safe_float(p_data.get("size", 0))
            avg_price = safe_float(p_data.get("avgPrice", 0))
            unrealised_pnl = safe_float(p_data.get("unrealisedPnl", 0))
            pos_margin = safe_float(p_data.get("positionIM", 0))
            pos_value = safe_float(p_data.get("positionValue", 0)) or (pos_size * current_price)
            liq_price = safe_float(p_data.get("liqPrice", 0))
            exch_sl = safe_float(p_data.get("stopLoss", 0))
            exch_tp = safe_float(p_data.get("takeProfit", 0))
            pos_side = p_data.get("side", "None")
    except Exception as e:
        print(f"Status position fetch error: {e}")

    if pos_size > 0:
        upnl_sign = "+" if unrealised_pnl > 0 else ""
        upnl_pct = (unrealised_pnl / pos_margin * 100) if pos_margin > 0 else 0.0
        upnl_badge = "🟢" if unrealised_pnl > 0 else ("🔴" if unrealised_pnl < 0 else "⚪")
        side_label = "LONG" if pos_side == "Buy" else ("SHORT" if pos_side == "Sell" else pos_side.upper())
        sl_str = f"<code>{format_price(exch_sl)}</code> ✅" if exch_sl > 0 else "⚠️ <b>НЕ УСТАНОВЛЕН</b>"
        tp_str = f"<code>{format_price(exch_tp)}</code> ✅" if exch_tp > 0 else "⚠️ <b>НЕ УСТАНОВЛЕН</b>"
        pos_details = (
            f"• Статус: 🟢 <b>В позиции ({side_label})</b>\n"
            f"• Объем: <b>{pos_size} {ASSET_NAME}</b> (Номинал: <code>{pos_value:.1f}$</code> | Маржа: <code>{pos_margin:.2f}$</code>)\n"
            f"• Вход: <code>{format_price(avg_price)} USDT</code>\n"
            f"• uPnL: {upnl_badge} <b>{upnl_sign}{unrealised_pnl:.2f} USDT</b> (<code>{upnl_pct:+.2f}%</code>)\n"
            f"• Биржевой SL: {sl_str}\n"
            f"• Биржевой TP: {tp_str}"
        )
        if liq_price > 0:
            pos_details += f"\n• Ликвидация: <code>{format_price(liq_price)} USDT</code>"
    else:
        pos_details = "• Статус: ⚪ <b>Вне позиции</b> (ожидает закрытую 15m свечу для входа)"

    wallet_bal = 0.0
    avail_bal = 0.0
    try:
        bal_resp = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
        if not bal_resp.get("result") or not bal_resp["result"].get("list"):
            bal_resp = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")
        if bal_resp.get("result", {}).get("list"):
            coins = bal_resp["result"]["list"][0].get("coin", [])
            for c in coins:
                if c.get("coin") == "USDT":
                    wallet_bal = safe_float(c.get("walletBalance", 0))
                    avail_bal = safe_float(c.get("availableToWithdraw", 0)) or safe_float(c.get("walletBalance", 0))
                    break
    except Exception as e:
        print(f"Status balance error: {e}")

    # Одним 30-дневным запросом считаем и 24ч, и 30д, чтобы /status не делал лишних запросов
    try:
        trades_30d = fetch_closed_trades(period_hours=720)
        cutoff_24h_ms = (time.time() - 86400) * 1000
        trades_24h = [t for t in trades_30d if safe_float(t.get("updatedTime") or t.get("createdTime"), 0) >= cutoff_24h_ms]
        m24 = compute_trade_metrics(trades_24h)
        m30 = compute_trade_metrics(trades_30d)
    except Exception:
        m24 = compute_trade_metrics([])
        m30 = compute_trade_metrics([])

    pnl_24_sign = "+" if m24["net_pnl"] > 0 else ""
    pnl_30_sign = "+" if m30["net_pnl"] > 0 else ""
    badge_24 = "🟢" if m24["net_pnl"] > 0 else ("🔴" if m24["net_pnl"] < 0 else "⚪")
    badge_30 = "🟢" if m30["net_pnl"] > 0 else ("🔴" if m30["net_pnl"] < 0 else "⚪")
    cur_price_str = f"<b>{format_price(current_price)} USDT</b>" if current_price > 0 else "<code>API Недоступен</code>"

    trailing_active = "✅ ДА" if trailing_active_flag else "⏸ НЕТ"
    be_status = "✅ В безубытке" if be_moved else ("ВКЛ на +1R" if be_enabled else "ВЫКЛ (чистый 1:2)")
    trail_str = f"{trailing_drop:.1f} USDT ({trailing_active})" if trailing_drop > 0 else "ВЫКЛ (чистый 1:2)"
    cut_str = f"{early_cut_pct:.0f}% от SL" if early_cut_pct > 0 else "ВЫКЛ"

    max_risk_usd = budget * risk_pct / 100.0
    sizing_line = (
        f"• Режим объема: <code>Фикс {qty} {ASSET_NAME}</code> | Лимит номинала: <code>{budget:.0f} USDT</code>"
        if use_fixed_qty
        else f"• Объем: <code>Авто (риск до {risk_pct:.2f}% / ≤{max_risk_usd:.1f}$ с учетом потолка {budget:.0f}$)</code>"
    )
    env_badge = "🧪 DEMO" if DEMO_MODE else "🟢 LIVE"
    return (
        f"🥇 <b>СТАТУС БОТА ЗОЛОТО ({SYMBOL} • {env_badge})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ <b>Автоторговля:</b> {status_trade_str}\n"
        f"🧠 <b>Автопилот:</b> {auto_pilot_str}\n"
        f"🎯 <b>Фильтр входа:</b> <code>{aggression}</code> (Закрытые 15m свечи)\n"
        f"🤖 <b>Модель ИИ:</b> <code>{html.escape(GEMINI_MODEL)}</code>\n\n"
        f"📈 <b>РЫНОК И БАЛАНС:</b>\n"
        f"• Цена {ASSET_NAME}: {cur_price_str}\n"
        f"• Баланс кошелька: <b>{wallet_bal:.2f} USDT</b> (Доступно: {avail_bal:.2f})\n\n"
        f"💼 <b>ТЕКУЩАЯ ПОЗИЦИЯ:</b>\n"
        f"{pos_details}\n\n"
        f"⚙️ <b>СТРАТЕГИЯ (ОДИНОЧНЫЕ СДЕЛКИ):</b>\n"
        f"• Risk:Reward: <b>1 : {rr_ratio:g}</b> (SL от ATR x{sl_atr_mult:g})\n"
        f"{sizing_line}\n"
        f"• Перевод в БУ: <code>{be_status}</code> | Трейлинг: <code>{trail_str}</code>\n"
        f"• Early Cut: <code>{cut_str}</code>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>РЕЗУЛЬТАТЫ ТОРГОВЛИ ({SYMBOL}):</b>\n"
        f"💰 <b>PnL за 24 часа:</b> {badge_24} <code>{pnl_24_sign}{m24['net_pnl']:.2f} USDT</code>\n"
        f"🎯 <b>Винрейт (24ч):</b> <b>{m24['win_rate']:.1f}%</b> ({m24['wins']}W / {m24['losses']}L)\n"
        f"💰 <b>PnL за 30 дней:</b> {badge_30} <code>{pnl_30_sign}{m30['net_pnl']:.2f} USDT</code>\n"
        f"🏆 <b>Винрейт (30д):</b> <b>{m30['win_rate']:.1f}%</b> ({m30['wins']}W / {m30['losses']}L / {m30['breakeven']}BE)\n"
        f"⚖️ <b>Профит-фактор:</b> <b>{m30['profit_factor']:.2f}</b>\n"
        f"💳 <b>Комиссии биржи (30д):</b> <code>{m30['total_fees']:.2f} USDT</code>\n"
        f"🧾 <b>Сделок за 30д:</b> {m30['total_trades']}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )

def format_stats_report(metrics, period_name="За 90 дней"):
    pnl = metrics["net_pnl"]
    pnl_sign = "+" if pnl > 0 else ""
    pnl_badge = "🟢 В ПЛЮСЕ" if pnl > 0 else ("🔴 В МИНУСЕ" if pnl < 0 else "⚪ В НОЛЬ")
    filled_blocks = min(10, max(0, int(round(metrics["win_rate"] / 10))))
    bar = "█" * filled_blocks + "░" * (10 - filled_blocks)

    return (
        f"📊 <b>ПОЛНЫЙ ОТЧЕТ ПО ЗОЛОТУ ({SYMBOL})</b>\n"
        f"Период: <b>{html.escape(period_name)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Чистый PnL:</b> <code>{pnl_sign}{pnl:.2f} USDT</code> ({pnl_badge})\n\n"
        f"🎯 <b>Винрейт (Win Rate):</b> <b>{metrics['win_rate']:.1f}%</b>\n"
        f"<code>[{bar}]</code>\n"
        f"• Всего закрыто сделок: <b>{metrics['total_trades']}</b>\n"
        f"• Прибыльных (Win): <b>{metrics['wins']}</b> 🟢\n"
        f"• Убыточных (Loss): <b>{metrics['losses']}</b> 🔴\n"
        f"• В безубыток (BE): <b>{metrics['breakeven']}</b> ⚪\n\n"
        f"⚖️ <b>Показатели эффективности:</b>\n"
        f"• Профит-фактор: <b>{metrics['profit_factor']:.2f}</b>\n"
        f"• Общая прибыль (Gross): <code>+{metrics['gross_profit']:.2f} USDT</code>\n"
        f"• Общий убыток (Gross): <code>-{metrics['gross_loss']:.2f} USDT</code>\n"
        f"• Средний плюс (Avg Win): <code>+{metrics['avg_win']:.2f} USDT</code>\n"
        f"• Средний минус (Avg Loss): <code>-{metrics['avg_loss']:.2f} USDT</code>\n"
        f"• Лучшая сделка: <code>+{metrics['best_trade']:.2f} USDT</code> 🚀\n"
        f"• Худшая сделка: <code>{metrics['worst_trade']:.2f} USDT</code> 🛡\n\n"
        f"💳 <b>Комиссии биржи:</b> <code>{metrics['total_fees']:.2f} USDT</code>\n"
        f"📦 <b>Оборот (Volume):</b> <code>~{metrics['total_volume']:.2f} USDT</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Нажмите кнопки ниже для переключения периода или выгрузки:</i>"
    )

def format_recent_trades_message(trades, count=10):
    if not trades:
        return f"ℹ️ Нет закрытых сделок по {SYMBOL} в истории биржи."

    trades_subset = trades[:count]
    lines = [f"🧾 <b>Последние {len(trades_subset)} сделок ({SYMBOL}, {TZ_LABEL})</b>\n━━━━━━━━━━━━━━━━━━━━━━"]
    for i, t in enumerate(trades_subset, 1):
        t_time_ms = safe_float(t.get('updatedTime') or t.get('createdTime'), 0)
        dt_str = format_local_dt(t_time_ms, "%d.%m %H:%M")
        # В Bybit closed-pnl side — это сторона ЗАКРЫВАЮЩЕГО ордера (Sell закрывает LONG, Buy закрывает SHORT)
        close_side = t.get('side', 'Sell')
        action_name = "LONG" if close_side == "Sell" else "SHORT"
        qty = safe_float(t.get('qty', 0))
        entry_p = safe_float(t.get('avgEntryPrice', 0)) or safe_float(t.get('orderPrice', 0))
        exit_p = safe_float(t.get('avgExitPrice', 0))
        pnl = safe_float(t.get('closedPnl', 0))
        fee_val = _extract_closed_pnl_fee(t)
        sym = t.get('symbol', SYMBOL)

        sign = "+" if pnl > 0 else ""
        icon = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪")
        lines.append(
            f"{i}️⃣ <b>{dt_str}</b> | <b>{action_name}</b> {qty} {sym.replace('USDT','')}\n"
            f"   Вход: <code>{format_price(entry_p)}</code> ➔ Выход: <code>{format_price(exit_p)}</code> | Ком: <code>{fee_val:.3f}$</code>\n"
            f"   PnL: <b>{sign}{pnl:.2f} USDT</b> {icon}"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)

def generate_trades_csv_content(trades):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        f"DateTime_{TZ_LABEL}", "Symbol", "PositionSide", "Qty",
        "AvgEntryPrice", "AvgExitPrice", "ClosedPnL_USDT",
        "OpenFee_USDT", "CloseFee_USDT", "TotalFee_USDT", "Leverage", "OrderID"
    ])
    for t in trades:
        t_time_ms = safe_float(t.get('updatedTime') or t.get('createdTime'), 0)
        dt_str = format_local_dt(t_time_ms, "%Y-%m-%d %H:%M:%S")
        close_side = t.get('side', 'Sell')
        pos_side_label = "LONG" if close_side == "Sell" else "SHORT"
        open_f = abs(safe_float(t.get('openFee'), 0.0))
        close_f = abs(safe_float(t.get('closeFee'), 0.0))
        tot_f = _extract_closed_pnl_fee(t)
        writer.writerow([
            dt_str, t.get('symbol', SYMBOL), pos_side_label, t.get('qty', ''),
            t.get('avgEntryPrice', ''), t.get('avgExitPrice', ''), t.get('closedPnl', ''),
            f"{open_f:.4f}", f"{close_f:.4f}", f"{tot_f:.4f}",
            t.get('leverage', ''), t.get('orderId', '')
        ])
    return output.getvalue().encode('utf-8')

@bot.message_handler(commands=['stats', 'report'])
def stats_cmd(message):
    if not check_auth(message):
        return
    try:
        trades = fetch_closed_trades(period_hours=None)
        metrics = compute_trade_metrics(trades)
        bot.reply_to(message, format_stats_report(metrics, period_name="За последние 90 дней (история Bybit)"), reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при получении статистики: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['export_csv'])
def export_csv_cmd(message):
    if not check_auth(message):
        return
    try:
        trades = fetch_closed_trades(period_hours=None)
        if not trades:
            bot.reply_to(message, f"ℹ️ По {SYMBOL} пока нет закрытых сделок для экспорта.")
            return
        csv_file = io.BytesIO(generate_trades_csv_content(trades))
        csv_file.name = f"trades_report_{ASSET_NAME}_{time.strftime('%Y%m%d_%H%M')}.csv"
        bot.send_document(
            message.chat.id,
            csv_file,
            caption=f"📊 <b>Экспорт торговой истории {SYMBOL}</b>\nВсего сделок: {len(trades)}\nФормат: CSV.",
            parse_mode="HTML"
        )
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при генерации CSV: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.message_handler(commands=['last_trades'])
def last_trades_cmd(message):
    if not check_auth(message):
        return
    try:
        trades = fetch_closed_trades(period_hours=720, limit=10)
        bot.reply_to(message, format_recent_trades_message(trades, count=10), reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: <code>{html.escape(str(e))}</code>", parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data and (call.data.startswith('stats_') or call.data in ('show_status', 'status_refresh')))
def handle_stats_callbacks(call):
    if call.from_user.id != ALLOWED_USER_ID:
        try:
            bot.answer_callback_query(call.id, "Доступ запрещен!")
        except Exception:
            pass
        return

    data = call.data
    try:
        if data in ("show_status", "status_refresh"):
            text = generate_full_status_text()
            try:
                bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_status_inline_keyboard(), parse_mode="HTML")
                bot.answer_callback_query(call.id, "✅ Статус бота обновлен")
            except Exception as edit_err:
                if "message is not modified" in str(edit_err).lower():
                    bot.answer_callback_query(call.id, "⚡ Данные уже актуальны")
                else:
                    bot.answer_callback_query(call.id, f"Ошибка: {str(edit_err)[:100]}")
        elif data == "stats_24h":
            text = format_stats_report(compute_trade_metrics(fetch_closed_trades(period_hours=24)), period_name="За последние 24 часа")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 24 часа")
        elif data == "stats_7d":
            text = format_stats_report(compute_trade_metrics(fetch_closed_trades(period_hours=168)), period_name="За последние 7 дней")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 7 дней")
        elif data == "stats_30d":
            text = format_stats_report(compute_trade_metrics(fetch_closed_trades(period_hours=720)), period_name="За последние 30 дней")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 30 дней")
        elif data == "stats_all":
            text = format_stats_report(compute_trade_metrics(fetch_closed_trades(period_hours=None)), period_name="За последние 90 дней (история Bybit)")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 90 дней")
        elif data == "stats_recent":
            text = format_recent_trades_message(fetch_closed_trades(period_hours=720, limit=10), count=10)
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Последние 10 сделок")
        elif data == "stats_csv":
            bot.answer_callback_query(call.id, "Формирую CSV...")
            trades = fetch_closed_trades(period_hours=None)
            if not trades:
                bot.send_message(call.message.chat.id, "ℹ️ Нет закрытых сделок для экспорта.")
                return
            csv_file = io.BytesIO(generate_trades_csv_content(trades))
            csv_file.name = f"trading_report_{ASSET_NAME}_{time.strftime('%Y%m%d_%H%M')}.csv"
            bot.send_document(call.message.chat.id, csv_file, caption=f"📥 <b>Отчет по сделкам {SYMBOL} (CSV)</b>", parse_mode="HTML")
    except Exception as e:
        try:
            bot.answer_callback_query(call.id, f"Ошибка: {str(e)[:100]}")
        except Exception:
            pass

@bot.message_handler(commands=['profit'])
def profit_cmd(message):
    if not check_auth(message):
        return
    try:
        metrics = compute_trade_metrics(fetch_closed_trades(period_hours=None, limit=50))
        pnl = metrics["net_pnl"]
        sign = "+" if pnl > 0 else ""
        badge = "🟢 В ПЛЮСЕ" if pnl > 0 else ("🔴 В МИНУСЕ" if pnl < 0 else "⚪")
        reply = (
            f"💸 <b>Финансовый результат ({SYMBOL}, посл. 50 сделок):</b>\n"
            f"Чистый PnL: <b>{sign}{pnl:.2f} USDT</b> ({badge})\n"
            f"Винрейт: <b>{metrics['win_rate']:.1f}%</b> ({metrics['wins']}W / {metrics['losses']}L)\n"
            f"Комиссии биржи: <code>{metrics['total_fees']:.2f} USDT</code>\n\n"
            f"<i>Полная статистика: /stats</i>"
        )
        bot.reply_to(message, reply, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: <code>{html.escape(str(e))}</code>", parse_mode="HTML")


# ================= ФОНОВЫЙ ИИ-ПОТОК (НЕ БЛОКИРУЕТ ТОРГОВЫЙ ЦИКЛ) =================

_ai_worker_lock = threading.Lock()
_ai_worker_running = False

def _run_ai_check_worker(current_price):
    global _ai_worker_running
    try:
        news = fetch_gold_news()
        klines_ai = get_klines(SYMBOL, "60", 120)
        closed_ai = klines_ai[:-1] if len(klines_ai) > 15 else klines_ai
        rsi_ai = calculate_rsi(closed_ai)
        atr_ai = calculate_atr(closed_ai)
        sentiment, translated = analyze_sentiment(news, rsi_ai, atr_ai, current_price)

        if sentiment == "ERROR_QUOTA":
            with state_lock:
                state["last_ai_sentiment"] = ""
                q_until = safe_float(state.get("ai_quota_blocked_until", 0.0), 0.0)
                q_notified = safe_float(state.get("ai_quota_notified_until", 0.0), 0.0)
                should_notify_quota = q_until > q_notified + 60.0
                if should_notify_quota:
                    state["ai_quota_notified_until"] = q_until
                save_state(state)
            if should_notify_quota:
                bot.send_message(
                    ALLOWED_USER_ID,
                    f"⚠️ <b>ИИ-фильтр золота ({html.escape(GEMINI_MODEL)}):</b> {html.escape(str(translated))}\n"
                    f"Торговля продолжается по теханализу.\n"
                    f"<i>💡 Подсказка: в Free Tier лимит 20 запросов/день на проект. Если BTC и Gold используют один проект Google AI Studio, сделайте отдельный проект для золота или подключите Billing.</i>",
                    parse_mode="HTML",
                    disable_web_page_preview=True
                )
            return

        if sentiment in ("ERROR", "ERROR_NO_KEY", "ERROR_NO_NEWS"):
            with state_lock:
                # Сбрасываем прошлый сентимент, чтобы старый NEGATIVE не заблокировал торговлю навсегда при сбое Gemini
                state["last_ai_sentiment"] = ""
                should_notify_err = not state.get("ai_error_notified")
                if should_notify_err:
                    state["ai_error_notified"] = True
                save_state(state)
            if should_notify_err:
                bot.send_message(
                    ALLOWED_USER_ID,
                    f"⚠️ <b>ИИ-фильтр золота ({html.escape(GEMINI_MODEL)}):</b> {html.escape(truncate_text(translated, 1500))}\nТорговля продолжается по теханализу.",
                    parse_mode="HTML",
                    disable_web_page_preview=True
                )
            return

        now_ai = time.time()
        with state_lock:
            state["last_ai_sentiment"] = sentiment
            state.pop("ai_error_notified", None)
            state["ai_quota_blocked_until"] = 0.0
            state["ai_quota_notified_until"] = 0.0
            state["ai_quota_model"] = ""
            if sentiment == "NEGATIVE":
                state["auto_paused"] = True
                state["ai_pause_until"] = now_ai + 1800  # Минимум 30 минут реальной паузы
            elif state.get("auto_paused"):
                # Если фон перестал быть негативным, разрешаем возобновление после тех-подтверждения
                state["ai_pause_until"] = min(safe_float(state.get("ai_pause_until", 0.0)), now_ai)
            save_state(state)

        safe_ai_text = html.escape(truncate_text(translated, 3000))
        bot.send_message(
            ALLOWED_USER_ID,
            f"🧠 <b>Анализ рынка ИИ ({SYMBOL}, {html.escape(GEMINI_MODEL)})</b>\n"
            f"Сентимент: <b>{html.escape(sentiment)}</b> | RSI(1h): {rsi_ai:.1f} | ATR: {atr_ai:.2f}\n{safe_ai_text}",
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        if sentiment == "NEGATIVE":
            bot.send_message(
                ALLOWED_USER_ID,
                f"🚨 <b>ИИ-ТРЕВОГА ({SYMBOL})</b>\n"
                f"Рынок негативен. Новые входы на паузе минимум 30 мин, открытая позиция под защитой SL/TP.",
                parse_mode="HTML"
            )
    except Exception as e:
        print("AI Check worker error:", e)
    finally:
        with _ai_worker_lock:
            _ai_worker_running = False

def trigger_ai_check_async(current_price):
    global _ai_worker_running
    with _ai_worker_lock:
        if _ai_worker_running:
            return
        _ai_worker_running = True
    threading.Thread(target=_run_ai_check_worker, args=(current_price,), daemon=True).start()

def _safe_market_close(side, qty_str, pos_idx):
    """Закрывает позицию по рынку и игнорирует 110017 (позиция уже закрыта биржей по SL/TP)."""
    try:
        session.place_order(
            category="linear",
            symbol=SYMBOL,
            side=side,
            orderType="Market",
            qty=qty_str,
            reduceOnly=True,
            positionIdx=int(pos_idx)
        )
        return True
    except Exception as close_err:
        err_low = str(close_err).lower()
        if "110017" in err_low or "zero position" in err_low or "current position is zero" in err_low:
            return True
        raise close_err


# ================= ОСНОВНОЙ ТОРГОВЫЙ ЦИКЛ =================

def monitor_price():
    with state_lock:
        last_ai_check = safe_float(state.get("last_ai_check_at", 0.0), 0.0)
    last_report_time = 0.0  # Как в BTC-боте: первый отчет при старте и далее каждые REPORT_INTERVAL_SEC (10 мин)

    while True:
        try:
            now_ts = time.time()

            # 1. ВСЕГДА получаем актуальную цену и позицию с биржи
            response = session.get_tickers(category="linear", symbol=SYMBOL)
            current_price = float(response['result']['list'][0]['lastPrice'])

            pos_resp = session.get_positions(category="linear", symbol=SYMBOL)
            pos_size = 0.0
            unrealised_pnl = 0.0
            avg_price = current_price
            exch_sl = 0.0
            exch_tp = 0.0
            pos_side = "Buy"
            pos_idx = 0

            if pos_resp.get('result') and pos_resp['result'].get('list'):
                pos_data = pos_resp['result']['list'][0]
                pos_size = safe_float(pos_data.get('size', 0))
                unrealised_pnl = safe_float(pos_data.get('unrealisedPnl', 0))
                avg_price = safe_float(pos_data.get('avgPrice'), current_price) if pos_size > 0 else current_price
                exch_sl = safe_float(pos_data.get('stopLoss', 0))
                exch_tp = safe_float(pos_data.get('takeProfit', 0))
                pos_side = pos_data.get('side', 'Buy') or 'Buy'
                pos_idx = int(pos_data.get('positionIdx', 0) or 0)

            is_long = (pos_side == "Buy")
            with state_lock:
                rr = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
                budget = safe_float(state.get("budget", 1000.0), 1000.0)
                in_pos_flag = bool(state.get("in_position"))
                pending_sync_flag = bool(state.get("pending_close_sync"))

            # 2. ОТСЛЕЖИВАНИЕ ЗАКРЫТИЯ СДЕЛКИ НА БИРЖЕ
            if pos_size == 0 and in_pos_flag:
                with state_lock:
                    state["in_position"] = False
                    state["trailing_active"] = False
                    state["breakeven_moved"] = False
                    state["highest_price"] = 0.0
                    state["sl_price"] = 0.0
                    state["tp_price"] = 0.0
                    state["pending_close_sync"] = True
                    state["pending_close_since"] = now_ts
                    state["pending_close_silent"] = False
                    state.pop("highest_price_notified", None)
                    state.pop("sl_watchdog_notified", None)
                    state.pop("sl_watchdog_err_notified", None)
                    state.pop("budget_exceeded_notified", None)
                    state.pop("margin_error_notified", None)
                    save_state(state)
                    pending_sync_flag = True

            if pos_size == 0 and pending_sync_flag:
                closed_trades = fetch_closed_trades(period_hours=24, limit=5)
                latest_tr = closed_trades[0] if closed_trades else None
                with state_lock:
                    last_rep_id = state.get("last_closed_order_id")
                    opened_at = safe_float(state.get("position_opened_at", 0.0), 0.0)
                    pending_since = safe_float(state.get("pending_close_since", now_ts), now_ts)
                    is_silent = bool(state.get("pending_close_silent", False))
                    last_upnl = safe_float(state.get("last_known_upnl", 0.0), 0.0)

                tr_id = latest_tr.get("orderId") if latest_tr else None
                tr_epoch = safe_float(latest_tr.get("updatedTime") or latest_tr.get("createdTime"), 0) / 1000.0 if latest_tr else 0.0

                is_matching_close = (
                    latest_tr is not None
                    and tr_id != last_rep_id
                    and (opened_at == 0.0 or tr_epoch >= opened_at - 10.0)
                    and (now_ts - tr_epoch < 3600)
                )

                if is_matching_close:
                    real_pnl = safe_float(latest_tr.get("closedPnl", 0.0))
                    exit_p = safe_float(latest_tr.get("avgExitPrice") or latest_tr.get("orderPrice"), current_price)
                    entry_p = safe_float(latest_tr.get("avgEntryPrice"), avg_price)
                    tr_qty = safe_float(latest_tr.get("qty", 0.0))
                    fee_val = _extract_closed_pnl_fee(latest_tr)

                    with state_lock:
                        state["last_closed_order_id"] = tr_id
                        state["pending_close_sync"] = False
                        state["pending_close_silent"] = False
                        if not is_silent and real_pnl < 0:
                            state["entry_cooldown_until"] = now_ts + 900
                        save_state(state)

                    if not is_silent:
                        emoji = "🎯" if real_pnl >= 0 else "🛑"
                        res_title = "Сделка закрыта по TP в ПЛЮС!" if real_pnl >= 0 else "Сработал биржевой Stop-Loss"
                        sign = "+" if real_pnl > 0 else ""
                        cooldown_note = "\n⏳ Пауза 15 мин перед новым входом." if real_pnl < 0 else ""
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"{emoji} <b>{res_title} ({SYMBOL})</b>\n"
                            f"• Вход: <code>{format_price(entry_p)}</code> ➔ Выход: <code>{format_price(exit_p)}</code>\n"
                            f"• Объем: <b>{tr_qty} {ASSET_NAME}</b> | Комиссия: <code>{fee_val:.3f}$</code>\n"
                            f"• Итоговый PnL: <b>{sign}{real_pnl:.2f} USDT</b>{cooldown_note}",
                            parse_mode="HTML"
                        )
                elif (now_ts - pending_since) >= 45.0:
                    with state_lock:
                        state["pending_close_sync"] = False
                        state["pending_close_silent"] = False
                        if not is_silent and last_upnl < 0:
                            state["entry_cooldown_until"] = now_ts + 900
                        save_state(state)
                    if not is_silent and last_upnl < 0:
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"🛑 <b>Позиция {SYMBOL} закрыта (Bybit API задержал детали)</b>\n"
                            f"• Последний uPnL: <b>{last_upnl:.2f} USDT</b>\n"
                            f"⏳ Включена защитная пауза 15 мин.",
                            parse_mode="HTML"
                        )

            # 3. WATCHDOG И СОПРОВОЖДЕНИЕ ОТКРЫТОЙ ПОЗИЦИИ (работает ВСЕГДА, даже если auto_trade=False!)
            pos_closed_in_cycle = False
            if pos_size > 0:
                specs = get_instrument_specs()
                with state_lock:
                    state["last_known_upnl"] = unrealised_pnl
                    if not state.get("in_position"):
                        state["in_position"] = True
                        state["position_opened_at"] = now_ts
                        state["pending_close_sync"] = False
                        state["pending_close_silent"] = False
                        save_state(state)

                if exch_sl <= 0 or exch_tp <= 0:
                    klines_wd = get_klines(SYMBOL, "15", 120)
                    calc_sl, calc_tp, wd_sl_dist, _ = calculate_sl_tp_levels(avg_price, klines_wd, rr_ratio=rr)
                    if not is_long:
                        calc_sl = round_price_to_tick(avg_price + wd_sl_dist)
                        calc_tp = round_price_to_tick(max(specs["tick_size"], avg_price - wd_sl_dist * rr))
                    target_sl = exch_sl if exch_sl > 0 else calc_sl
                    target_tp = exch_tp if exch_tp > 0 else calc_tp

                    sl_already_breached = (exch_sl <= 0) and (
                        (is_long and current_price <= target_sl) or ((not is_long) and current_price >= target_sl)
                    )
                    if sl_already_breached:
                        with trade_lock:
                            close_side = "Sell" if is_long else "Buy"
                            _safe_market_close(close_side, str(pos_size), pos_idx)
                            with state_lock:
                                state["in_position"] = False
                                state["pending_close_sync"] = True
                                state["pending_close_since"] = now_ts
                                state["pending_close_silent"] = True
                                state["entry_cooldown_until"] = now_ts + 900
                                state["trailing_active"] = False
                                state["breakeven_moved"] = False
                                state["sl_price"] = 0.0
                                state["tp_price"] = 0.0
                                save_state(state)
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"🚨 <b>Watchdog ({SYMBOL}): цена ({format_price(current_price)}) уже ниже расчетного SL ({format_price(target_sl)})!</b>\n"
                            f"Позиция {pos_size} {ASSET_NAME} экстренно закрыта (uPnL: {unrealised_pnl:.2f} USDT).\n⏳ Пауза 15 мин.",
                            parse_mode="HTML"
                        )
                        pos_closed_in_cycle = True
                    else:
                        try:
                            apply_exchange_tpsl(SYMBOL, sl_price=target_sl, tp_price=target_tp, pos_idx=pos_idx)
                            exch_sl = target_sl
                            exch_tp = target_tp
                            with state_lock:
                                state["sl_price"] = target_sl
                                state["tp_price"] = target_tp
                                state.pop("sl_watchdog_err_notified", None)
                                notify_wd = not state.get("sl_watchdog_notified")
                                if notify_wd:
                                    state["sl_watchdog_notified"] = True
                                save_state(state)
                            if notify_wd:
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🛡️ <b>Защита позиции восстановлена (Watchdog, {SYMBOL})</b>\n"
                                    f"На Bybit не стояли SL/TP — выставлены автоматически (1:{rr:g}):\n"
                                    f"• SL: <code>{format_price(target_sl)}</code> | TP: <code>{format_price(target_tp)}</code>",
                                    parse_mode="HTML"
                                )
                        except Exception as wd_err:
                            print(f"Watchdog SL/TP error: {wd_err}")
                            with state_lock:
                                notify_wd_err = not state.get("sl_watchdog_err_notified")
                                if notify_wd_err:
                                    state["sl_watchdog_err_notified"] = True
                                    save_state(state)
                            if notify_wd_err:
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"⚠️ <b>Watchdog ({SYMBOL}) не смог выставить биржевой SL/TP!</b>\n"
                                    f"SL={format_price(target_sl)}, TP={format_price(target_tp)}, цена={format_price(current_price)}\n"
                                    f"Ошибка: <code>{html.escape(str(wd_err))}</code>",
                                    parse_mode="HTML"
                                )

                # Активное сопровождение позиции (BE / Trailing / Early Cut / Emergency SL) — работает даже после /stop_auto
                if not pos_closed_in_cycle:
                    with state_lock:
                        st_sl = safe_float(state.get("sl_price", 0.0), 0.0)
                        st_tp = safe_float(state.get("tp_price", 0.0), 0.0)
                        be_enabled = bool(state.get("breakeven_at_1r", False))
                        be_moved = bool(state.get("breakeven_moved", False))
                        trailing_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
                        trailing_active = bool(state.get("trailing_active", False))
                        prev_high = safe_float(state.get("highest_price", 0.0), 0.0)
                        last_high_notified = safe_float(state.get("highest_price_notified", avg_price), avg_price)
                        early_cut_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
                        sl_percent = safe_float(state.get("sl_percent", 2.0), 2.0)

                    active_sl = exch_sl if exch_sl > 0 else st_sl
                    min_sl_sanity = max(avg_price * 0.0025, specs["tick_size"] * 10.0)
                    default_sl_dist = max(avg_price * 0.0035, specs["tick_size"] * 10.0)
                    sl_dist = abs(avg_price - active_sl) if active_sl > 0 else default_sl_dist
                    if sl_dist < min_sl_sanity:
                        sl_dist = default_sl_dist
                    current_tp = exch_tp if exch_tp > 0 else st_tp
                    price_buf = max(avg_price * 0.0005, specs["tick_size"] * 5.0)

                    # A. Безубыток на +1R
                    if be_enabled and not be_moved and is_long:
                        if current_price >= avg_price + sl_dist and unrealised_pnl > 0:
                            be_price = round_price_to_tick(avg_price * 1.0015)
                            if exch_sl < be_price and current_price > be_price + price_buf:
                                try:
                                    apply_exchange_tpsl(SYMBOL, sl_price=be_price, tp_price=current_tp, pos_idx=pos_idx)
                                    exch_sl = be_price
                                    with state_lock:
                                        state["sl_price"] = be_price
                                        state["breakeven_moved"] = True
                                        save_state(state)
                                    bot.send_message(
                                        ALLOWED_USER_ID,
                                        f"🛡️ <b>Золото прошло +1R (+{unrealised_pnl:.2f}$)!</b>\nБиржевой SL переведен в безубыток: <code>{format_price(be_price)}</code>",
                                        parse_mode="HTML"
                                    )
                                except Exception as be_err:
                                    print(f"Breakeven SL update error: {be_err}")

                    # B. Трейлинг-Стоп (опора на биржевой SL; при срабатывании проверяет, не закрыла ли уже биржа)
                    if trailing_drop > 0 and is_long:
                        if not trailing_active and current_price >= avg_price + sl_dist * 1.25 and unrealised_pnl > 0:
                            with state_lock:
                                state["trailing_active"] = True
                                state["highest_price"] = current_price
                                save_state(state)
                            trailing_active = True
                            prev_high = current_price
                            bot.send_message(
                                ALLOWED_USER_ID,
                                f"🚀 <b>Активирован трейлинг-стоп {SYMBOL} (+{unrealised_pnl:.2f}$)</b>\nПик: <b>{format_price(current_price)}</b> | Откат: <code>{trailing_drop:.2f}$</code>",
                                parse_mode="HTML"
                            )

                        if trailing_active:
                            highest = max(prev_high, current_price)
                            notify_step = max(avg_price * 0.002, specs["tick_size"] * 20.0)
                            if highest > prev_high:
                                with state_lock:
                                    state["highest_price"] = highest
                                    if highest > last_high_notified + notify_step:
                                        state["highest_price_notified"] = highest
                                        send_high = True
                                    else:
                                        send_high = False
                                    save_state(state)
                                if send_high:
                                    bot.send_message(ALLOWED_USER_ID, f"🔥 <b>Трейлинг {SYMBOL} растет!</b>\nНовый пик: <b>{format_price(highest)}</b> (uPnL: +{unrealised_pnl:.2f}$)", parse_mode="HTML")

                            trail_sl = round_price_to_tick(max(avg_price * 1.0015, highest - trailing_drop))
                            sync_step = max(avg_price * 0.001, specs["tick_size"] * 10.0)
                            if trail_sl > exch_sl + sync_step and current_price > trail_sl + price_buf:
                                try:
                                    apply_exchange_tpsl(SYMBOL, sl_price=trail_sl, tp_price=current_tp, pos_idx=pos_idx)
                                    exch_sl = trail_sl
                                    with state_lock:
                                        state["sl_price"] = trail_sl
                                        save_state(state)
                                except Exception as tr_err:
                                    print(f"Trailing SL sync error: {tr_err}")

                            # Если биржевой SL уже стоит >= trail_sl, биржа сама закроет по SL (нет двойного ордера!);
                            # рыночный выход шлем только если биржевой SL ещё ниже trail_sl.
                            if current_price <= trail_sl and unrealised_pnl > 0 and exch_sl < trail_sl - specs["tick_size"]:
                                with trade_lock:
                                    _safe_market_close("Sell", str(pos_size), pos_idx)
                                    with state_lock:
                                        state["in_position"] = False
                                        state["pending_close_sync"] = True
                                        state["pending_close_since"] = now_ts
                                        state["pending_close_silent"] = True
                                        state["trailing_active"] = False
                                        state["breakeven_moved"] = False
                                        state["highest_price"] = 0.0
                                        state["sl_price"] = 0.0
                                        state["tp_price"] = 0.0
                                        state.pop("highest_price_notified", None)
                                        save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🎯 <b>Трейлинг-стоп зафиксировал ПЛЮС ({SYMBOL})!</b>\nВыход: <b>{format_price(current_price)}</b> | uPnL: <b>+{unrealised_pnl:.2f} USDT</b>",
                                    parse_mode="HTML"
                                )
                                pos_closed_in_cycle = True

                    # C. Early Cut (% от дистанции SL на закрытой 15m свече)
                    if not pos_closed_in_cycle and early_cut_pct > 0 and is_long and unrealised_pnl < 0:
                        loss_dist = avg_price - current_price
                        if loss_dist >= sl_dist * (early_cut_pct / 100.0) and loss_dist < sl_dist * 0.95:
                            klines_dump = get_klines(SYMBOL, "15", 25)
                            is_dumping, dump_reason = check_bearish_breakdown_for_cut(klines_dump)
                            if is_dumping:
                                with trade_lock:
                                    _safe_market_close("Sell", str(pos_size), pos_idx)
                                    with state_lock:
                                        state["dump_pause_until"] = now_ts + 900
                                        state["in_position"] = False
                                        state["pending_close_sync"] = True
                                        state["pending_close_since"] = now_ts
                                        state["pending_close_silent"] = True
                                        state["trailing_active"] = False
                                        state["breakeven_moved"] = False
                                        state["highest_price"] = 0.0
                                        state["sl_price"] = 0.0
                                        state["tp_price"] = 0.0
                                        save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"✂️ <b>Early Cut ({early_cut_pct:.0f}% от SL, {SYMBOL})</b>\n"
                                    f"Закрыто по {format_price(current_price)} | Убыток: <b>{unrealised_pnl:.2f} USDT</b>\n"
                                    f"Причина: <i>{html.escape(dump_reason)}</i>\n⏸ Пауза 15 минут.",
                                    parse_mode="HTML"
                                )
                                pos_closed_in_cycle = True

                    # D. Аварийный программный SL (если на бирже SL=0)
                    max_loss_usdt = budget * (sl_percent / 100.0)
                    if not pos_closed_in_cycle and exch_sl <= 0 and unrealised_pnl <= -max_loss_usdt:
                        with trade_lock:
                            close_side = "Sell" if is_long else "Buy"
                            _safe_market_close(close_side, str(pos_size), pos_idx)
                            with state_lock:
                                state["in_position"] = False
                                state["pending_close_sync"] = True
                                state["pending_close_since"] = now_ts
                                state["pending_close_silent"] = True
                                state["entry_cooldown_until"] = now_ts + 900
                                state["trailing_active"] = False
                                state["breakeven_moved"] = False
                                state["sl_price"] = 0.0
                                state["tp_price"] = 0.0
                                save_state(state)
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"🚨 <b>АВАРИЙНЫЙ STOP-LOSS ({SYMBOL})</b>\nЗакрыто {pos_size} {ASSET_NAME} по {format_price(current_price)} | Убыток: {unrealised_pnl:.2f} USDT\n⏸ Пауза 15 мин.",
                            parse_mode="HTML"
                        )
                        pos_closed_in_cycle = True

            # --- РЕГУЛЯРНЫЙ ОТЧЕТ (Раз в REPORT_INTERVAL_SEC, по умолчанию 10 мин как у BTC-бота) ---
            if now_ts - last_report_time >= REPORT_INTERVAL_SEC:
                last_report_time = now_ts
                try:
                    m50 = compute_trade_metrics(fetch_closed_trades(period_hours=720, limit=50))
                    total_pnl = m50["net_pnl"]
                    with state_lock:
                        auto_on = bool(state.get("auto_trade"))
                        paused_on = bool(state.get("auto_paused"))

                    if auto_on and paused_on:
                        status_str = "ПАУЗА ВХОДОВ (ИИ)"
                    elif auto_on:
                        status_str = f"АКТИВНА (1:{rr:g} SL/TP)"
                    else:
                        status_str = "ВЫКЛ"

                    env_tag_rep = "DEMO" if DEMO_MODE else "LIVE"
                    tpsl_str = f"SL: {format_price(exch_sl)} / TP: {format_price(exch_tp)}" if pos_size > 0 else "—"
                    report_text = (
                        f"🥇 <b>Регулярный отчет ({SYMBOL} • {env_tag_rep})</b>\n\n"
                        f"🤖 Статус: Автоторговля <b>{status_str}</b>\n"
                        f"📈 Текущая цена: <b>{format_price(current_price)} USDT</b>\n"
                        f"📊 Позиция: <b>{pos_size} {ASSET_NAME}</b> (uPnL: <code>{unrealised_pnl:.2f} USDT</code>)\n"
                        f"🛡️ Биржевые SL/TP: <code>{tpsl_str}</code>\n"
                        f"💸 Прибыль (посл. 50): <b>{total_pnl:.2f} USDT</b>"
                    )
                    quick_kb = InlineKeyboardMarkup(row_width=2)
                    quick_kb.add(
                        InlineKeyboardButton("🤖 Статус бота", callback_data="show_status"),
                        InlineKeyboardButton("📊 Аналитика", callback_data="stats_all")
                    )
                    quick_kb.add(
                        InlineKeyboardButton("⏱ За 24ч", callback_data="stats_24h"),
                        InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv")
                    )
                    bot.send_message(ALLOWED_USER_ID, report_text, reply_markup=quick_kb, parse_mode="HTML")
                except Exception as e:
                    print(f"Report error: {e}")

            # --- ЕЖЕДНЕВНЫЙ АВТОМАТИЧЕСКИЙ ОТЧЕТ (Раз в сутки по локальному времени TZ_OFFSET_HOURS) ---
            try:
                local_today = datetime.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
                with state_lock:
                    last_daily_date = state.get("last_daily_report_date")
                if last_daily_date != local_today:
                    d_metrics = compute_trade_metrics(fetch_closed_trades(period_hours=24))
                    bal_resp = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
                    if not bal_resp.get('result') or not bal_resp['result'].get('list'):
                        bal_resp = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")
                    cur_bal = 0.0
                    if bal_resp.get('result') and bal_resp['result'].get('list'):
                        for c in bal_resp['result']['list'][0].get('coin', []):
                            if c.get('coin') == 'USDT':
                                cur_bal = safe_float(c.get('walletBalance', 0))
                                break
                    pnl_sign = "+" if d_metrics['net_pnl'] > 0 else ""
                    daily_msg = (
                        f"🌅 <b>ИТОГОВЫЙ ОТЧЕТ ЗА ДЕНЬ — ЗОЛОТО {SYMBOL} ({local_today} {TZ_LABEL})</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"💰 <b>PnL за 24 часа:</b> <code>{pnl_sign}{d_metrics['net_pnl']:.2f} USDT</code>\n"
                        f"🎯 <b>Сделок за день:</b> {d_metrics['total_trades']} (Win: {d_metrics['wins']} | Loss: {d_metrics['losses']})\n"
                        f"📈 <b>Винрейт (24ч):</b> <b>{d_metrics['win_rate']:.1f}%</b>\n"
                        f"⚖️ <b>Профит-фактор:</b> <b>{d_metrics['profit_factor']:.2f}</b>\n"
                        f"💳 <b>Комиссии биржи:</b> <code>{d_metrics['total_fees']:.2f} USDT</code>\n"
                        f"🏦 <b>Баланс кошелька:</b> <b>{cur_bal:.2f} USDT</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<i>Для детальной истории введите /stats:</i>"
                    )
                    bot.send_message(ALLOWED_USER_ID, daily_msg, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
                    with state_lock:
                        state["last_daily_report_date"] = local_today
                        save_state(state)
            except Exception as d_err:
                print(f"Daily digest error: {d_err}")

            # 4. АВТО-ВХОДЫ И ИИ-МОНИТОРИНГ (только при включенном auto_trade)
            with state_lock:
                auto_trade_on = bool(state.get("auto_trade"))
                auto_paused_on = bool(state.get("auto_paused"))
                ai_pause_until = safe_float(state.get("ai_pause_until", 0.0), 0.0)
                ai_quota_until = safe_float(state.get("ai_quota_blocked_until", 0.0), 0.0)
                ai_quota_model = state.get("ai_quota_model", "")
                if ai_quota_model and ai_quota_model != GEMINI_MODEL:
                    ai_quota_until = 0.0
                last_ai_sent = state.get("last_ai_sentiment", "")

            if not pos_closed_in_cycle and auto_trade_on:
                # Асинхронный ИИ-чек раз в AI_CHECK_INTERVAL_SEC (по умолчанию 2 часа), не долбит при исчерпанной квоте
                if now_ts >= ai_quota_until and (now_ts - last_ai_check >= AI_CHECK_INTERVAL_SEC):
                    last_ai_check = now_ts
                    with state_lock:
                        state["last_ai_check_at"] = now_ts
                        save_state(state)
                    trigger_ai_check_async(current_price)

                # Авто-возобновление после ИИ-паузы (строго после истечения 30 мин таймера И отсутствия NEGATIVE)
                if pos_size == 0 and auto_paused_on:
                    if now_ts >= ai_pause_until and last_ai_sent != "NEGATIVE":
                        klines_res = get_klines(SYMBOL, "15", 120)
                        closed_res = klines_res[:-1] if len(klines_res) > 2 else klines_res
                        if closed_res:
                            rsi_res = calculate_rsi(closed_res)
                            closes_res = [float(k[4]) for k in closed_res]
                            ema_50_res = calculate_ema(closes_res, 50) or closes_res[-1]
                            if closes_res[-1] > ema_50_res and 40.0 <= rsi_res <= 65.0:
                                with state_lock:
                                    state["auto_paused"] = False
                                    state["ai_pause_until"] = 0.0
                                    save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🟢 <b>Золото стабилизировалось (Закр. 15m > EMA50, RSI: {rsi_res:.1f})</b>\nАвтоторговля {SYMBOL} возобновлена!",
                                    parse_mode="HTML"
                                )

                # Поиск нового входа (когда нет позиции и нет паузы ИИ)
                elif pos_size == 0 and not auto_paused_on:
                    with state_lock:
                        cooldown_until = max(safe_float(state.get("dump_pause_until", 0)), safe_float(state.get("entry_cooldown_until", 0)))
                        pending_sync = bool(state.get("pending_close_sync"))
                        last_pause_msg = safe_float(state.get("last_pause_msg", 0.0), 0.0)
                        aggr = state.get("aggression", "normal")
                        last_entry_ts = state.get("last_entry_candle_ts", "")
                        last_wait_msg = safe_float(state.get("last_entry_wait_msg", 0.0), 0.0)

                    if pending_sync:
                        pass
                    elif now_ts < cooldown_until:
                        if now_ts - last_pause_msg > 300:
                            rem_sec = int(cooldown_until - now_ts)
                            with state_lock:
                                state["last_pause_msg"] = now_ts
                                save_state(state)
                            bot.send_message(ALLOWED_USER_ID, f"⏸ <b>Пауза после закрытия/сброса ({SYMBOL})</b>\nОжидание еще {rem_sec // 60} мин {rem_sec % 60} сек...", parse_mode="HTML")
                    else:
                        klines = get_klines(SYMBOL, "15", 120)
                        should_enter, entry_reason, entry_rsi, market_trend = analyze_market_entry(klines, current_price, aggr)

                        if should_enter and klines and len(klines) >= 16:
                            signal_candle_ts = str(klines[-2][0])
                            signal_close = float(klines[-2][4])
                            signal_atr = calculate_atr(klines[:-1])
                            max_chase = max(signal_atr * 0.3, signal_close * 0.001) if signal_atr > 0 else (signal_close * 0.001)

                            if last_entry_ts == signal_candle_ts:
                                should_enter = False
                                entry_reason = "Сделка на этой закрытой свече 15m уже отработана. Жду следующую свечу"
                            elif abs(current_price - signal_close) > max_chase:
                                should_enter = False
                                entry_reason = f"Цена ушла от закрытия сигнала ({format_price(signal_close)} ➔ {format_price(current_price)}, > 0.3 ATR). Жду откат"

                        if not should_enter:
                            if now_ts - last_wait_msg > WAIT_MSG_INTERVAL_SEC:
                                with state_lock:
                                    state["last_entry_wait_msg"] = now_ts
                                    save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"⏳ <b>Ожидаю сетап 1:{rr:g} ({SYMBOL})</b>\n"
                                    f"Статус: {html.escape(entry_reason)}\n"
                                    f"Цена: <b>{format_price(current_price)}</b> | RSI(15m): <b>{entry_rsi:.1f}</b> | Режим: <b>{html.escape(aggr.upper())}</b>",
                                    parse_mode="HTML"
                                )
                        else:
                            with trade_lock:
                                # Повторная проверка под lock на случай одновременного /force_buy
                                recheck_pos = session.get_positions(category="linear", symbol=SYMBOL)
                                recheck_size = 0.0
                                if recheck_pos.get("result", {}).get("list"):
                                    recheck_size = safe_float(recheck_pos["result"]["list"][0].get("size", 0))
                                if recheck_size > 0:
                                    pass
                                else:
                                    sl_price, tp_price, sl_dist, tp_dist = calculate_sl_tp_levels(current_price, klines, rr_ratio=rr)
                                    order_qty, qty_err = get_safe_order_qty(current_price, sl_dist, budget)
                                    if qty_err:
                                        with state_lock:
                                            notify_b = not state.get("budget_exceeded_notified")
                                            if notify_b:
                                                state["budget_exceeded_notified"] = True
                                                save_state(state)
                                        if notify_b:
                                            bot.send_message(ALLOWED_USER_ID, f"⚠️ <b>Вход пропущен ({SYMBOL}):</b> {html.escape(qty_err)}", parse_mode="HTML")
                                    else:
                                        qty_str = format_qty(order_qty)
                                        place_entry_with_tpsl(SYMBOL, "Buy", qty_str, sl_price, tp_price, pos_idx=0)
                                        with state_lock:
                                            state["in_position"] = True
                                            state["position_opened_at"] = now_ts
                                            state["last_known_upnl"] = 0.0
                                            state["pending_close_sync"] = False
                                            state["pending_close_silent"] = False
                                            if klines and len(klines) >= 2:
                                                state["last_entry_candle_ts"] = str(klines[-2][0])
                                            state["sl_price"] = sl_price
                                            state["tp_price"] = tp_price
                                            state["highest_price"] = current_price
                                            state["trailing_active"] = False
                                            state["breakeven_moved"] = False
                                            state.pop("budget_exceeded_notified", None)
                                            state.pop("sl_watchdog_notified", None)
                                            state.pop("sl_watchdog_err_notified", None)
                                            save_state(state)

                                        notional = float(qty_str) * current_price
                                        risk_usd = float(qty_str) * sl_dist
                                        risk_pct_real = (risk_usd / budget * 100.0) if budget > 0 else 0.0
                                        bot.send_message(
                                            ALLOWED_USER_ID,
                                            f"🥇 <b>Открыта сделка ЛОНГ 🟢 ({SYMBOL})</b>\n"
                                            f"• Причина: <i>{html.escape(entry_reason)}</i>\n"
                                            f"• Вход: <b>{format_price(current_price)} USDT</b> | Объем: <b>{qty_str} {ASSET_NAME}</b> (~{notional:.0f}$)\n"
                                            f"• Биржевой TP (1:{rr:g}): <code>{format_price(tp_price)}</code> (+{tp_dist:.2f}$)\n"
                                            f"• Биржевой SL: <code>{format_price(sl_price)}</code> (-{sl_dist:.2f}$ | Риск: <b>{risk_usd:.2f}$ / {risk_pct_real:.2f}%</b>)\n"
                                            f"<i>SL и TP выставлены на сервере Bybit.</i>",
                                            parse_mode="HTML"
                                        )

            # Цикл завершен без исключений — сбрасываем запомненную ошибку
            with state_lock:
                if state.get("last_error_text") or state.get("error_notified"):
                    state["last_error_text"] = ""
                    state["error_notified"] = False
                    save_state(state)

        except Exception as e:
            err_str = str(e)
            print(f"Ошибка в мониторинге ({SYMBOL}): {err_str}")

            if "110007" in err_str or "ab not enough" in err_str:
                with state_lock:
                    notify_m = not state.get("margin_error_notified")
                    if notify_m:
                        state["margin_error_notified"] = True
                        save_state(state)
                if notify_m:
                    try:
                        bot.send_message(ALLOWED_USER_ID, f"⚠️ <b>Недостаточно маржи (USDT) для {SYMBOL}!</b>\nОрдер отклонен (ErrCode: 110007). Увеличьте плечо (/set_leverage 5) или уменьшите бюджет (/set_budget).", parse_mode="HTML")
                    except Exception:
                        pass
                time.sleep(10)
                continue

            err_sig = re.sub(r'\(ErrTime:[^)]+\)', '', err_str).strip()[:200]
            with state_lock:
                should_send_err = bool(err_sig and err_sig != state.get("last_error_text", ""))
                if should_send_err:
                    state["last_error_text"] = err_sig
                    state["error_notified"] = True
                    save_state(state)
            if should_send_err:
                try:
                    hint = ""
                    if "from the usa" in err_str.lower() or "errcode: 403" in err_str.lower():
                        hint = "\n\n💡 <b>Подсказка:</b> Переключите регион Railway на <b>EU West (Amsterdam)</b> и нажмите Deploy, либо задайте <b>BYBIT_PROXY</b>."
                    bot.send_message(ALLOWED_USER_ID, f"❌ <b>Ошибка в торговом цикле ({SYMBOL}):</b>\n<code>{html.escape(err_str)}</code>{hint}", parse_mode="HTML")
                except Exception:
                    pass
            time.sleep(10)
            continue

        time.sleep(10)

def setup_commands():
    commands = [
        telebot.types.BotCommand("start", "ℹ️ Меню и команды"),
        telebot.types.BotCommand("stats", "📊 Полная статистика и аналитика"),
        telebot.types.BotCommand("export_csv", "📥 Выгрузить историю сделок (CSV)"),
        telebot.types.BotCommand("last_trades", "🧾 Последние закрытые сделки"),
        telebot.types.BotCommand("profit", "💸 Экспресс-профит за 50 сделок"),
        telebot.types.BotCommand("force_buy", "⚡ Открыть ручной ЛОНГ (1:2)"),
        telebot.types.BotCommand("start_auto", "▶️ Запуск автоторговли"),
        telebot.types.BotCommand("stop_auto", "⏸ Стоп новых автовходов"),
        telebot.types.BotCommand("status", "📊 Статус бота и SL/TP на бирже"),
        telebot.types.BotCommand("balance", "💰 Баланс аккаунта"),
        telebot.types.BotCommand("price", f"🥇 Текущая цена {SYMBOL}"),
        telebot.types.BotCommand("check_keys", "🔑 Проверка API ключей, IP и среды"),
        telebot.types.BotCommand("check_ai", f"🧠 ИИ-анализ золота ({GEMINI_MODEL})"),
        telebot.types.BotCommand("auto_pilot", "🤖 Автопилот риска и ATR"),
        telebot.types.BotCommand("set_rr", "⚖️ Задать Risk:Reward (1:2)"),
        telebot.types.BotCommand("set_risk", "🛡️ Целевой риск на сделку (%)"),
        telebot.types.BotCommand("set_breakeven", "🛡️ Безубыток на +1R (0=выкл, 1=вкл)"),
        telebot.types.BotCommand("set_aggression", "🎯 Фильтр входа (normal/high)"),
        telebot.types.BotCommand("set_trailing", "⚙️ Трейлинг (0 = выкл, чистый 1:2)"),
        telebot.types.BotCommand("set_early_cut", "✂️ Досрочный срез (% от SL, 0=выкл)"),
        telebot.types.BotCommand("set_sl_atr", "📏 Множитель ATR для SL"),
        telebot.types.BotCommand("set_qty", "⚙️ Объем ордера (auto или фикс)"),
        telebot.types.BotCommand("set_sl", "⚙️ Аварийный Stop-Loss (%)"),
        telebot.types.BotCommand("set_budget", "⚙️ Номинальный лимит (USDT)"),
        telebot.types.BotCommand("set_leverage", "⚡ Плечо на бирже"),
        telebot.types.BotCommand("close_all", "🛑 Закрыть все позиции")
    ]
    bot.set_my_commands(commands)

if __name__ == "__main__":
    try:
        setup_commands()
    except Exception as cmd_err:
        print(f"setup_commands warning: {cmd_err}")

    t = threading.Thread(target=monitor_price, daemon=True)
    t.start()

    env_mode_str = "DEMO (api-demo.bybit.com)" if DEMO_MODE else "LIVE (api.bybit.com)"
    print(f"Бот ЗОЛОТО {SYMBOL} ({env_mode_str}, {TZ_LABEL}, state={STATE_FILE}) запущен!")

    try:
        bot.remove_webhook()
    except Exception:
        pass

    try:
        with state_lock:
            startup_auto = bool(state.get("auto_trade"))
        startup_env = "DEMO" if DEMO_MODE else "LIVE"
        vol_note = ""
        if STATE_DIR == "." and (os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID")):
            vol_note = "\n⚠️ <i>STATE_DIR не задан — после редеплоя на Railway файл состояния сбросится (добавь Volume + STATE_DIR=/data).</i>"
        bot.send_message(
            ALLOWED_USER_ID,
            f"🔄 <b>Бот ЗОЛОТО перезапущен</b> ({SYMBOL} • {startup_env})\n"
            f"Автоторговля: <b>{'✅ ВКЛ' if startup_auto else '⏸ ВЫКЛ'}</b>\n"
            f"<i>Команды, отправленные за время простоя, пропущены.</i>{vol_note}",
            parse_mode="HTML"
        )
    except Exception as start_msg_err:
        print(f"Startup notify warning: {start_msg_err}")

    bot.infinity_polling(timeout=20, long_polling_timeout=15, skip_pending=True)
