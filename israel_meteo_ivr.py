# -*- coding: utf-8 -*-
"""
israel_meteo_ivr - שלוחת API טלפונית חכמה למזג אוויר בכל ישראל (ימות המשיח).

שימוש כספרייה:
    from israel_meteo_ivr import (IsraelWeatherEngine, HebrewT9Decoder,
                                  FreeSpeechRecognizer, YemotProtocolBuilder)

שימוש כשרת:
    uvicorn server:app --host 0.0.0.0 --port 8000

100% קוד פתוח וחינמי: Open-Meteo (מזג אוויר + גיאוקודינג), faster-whisper,
rapidfuzz, cachetools, httpx.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
from cachetools import LRUCache, TTLCache
from rapidfuzz import fuzz, process

__all__ = [
    "Place", "Weather", "DayForecast", "NationalRecords",
    "IsraelWeatherEngine", "HebrewT9Decoder", "FreeSpeechRecognizer",
    "YemotProtocolBuilder", "HebrewTTSFormatter", "CallSessionManager",
    "WeatherIvrApp", "sanitize_yemot_tts", "number_to_hebrew",
    "normalize_name", "clean_spoken_text",
]

log = logging.getLogger("israel_meteo_ivr")

# ════════════════════════════════════════════════════════════════════
#  1. סניטציה של טקסט להקראה בימות המשיח
# ════════════════════════════════════════════════════════════════════

_DROP_CHARS = re.compile(r"[\"'׳״`´‘’“”=&%#*^~<>\[\]{}|\\@$+]")
_TO_SPACE = re.compile(r"[\-–—_/:;()]")
_TO_COMMA = re.compile(r"[?!؟]")


def sanitize_yemot_tts(text: Any, commas: bool = True) -> str:
    """
    מנקה טקסט כך שלא ישבור את מפענח הפקודות של ימות המשיח.
    נקודות/סימני שאלה וקריאה -> פסיק, מקפים/לוכסנים -> רווח,
    גרשיים וגרש -> מוסרים. commas=False (בפקודות read) מחליף פסיקים ברווח
    כי פסיק משמש כמפריד פרמטרים.
    """
    t = "" if text is None else str(text)
    t = t.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    t = _DROP_CHARS.sub("", t)
    t = re.sub(r"\.(\s|$)", ", ", t)      # נקודה בסוף משפט -> פסיק
    t = t.replace(".", " ")               # נקודה בתוך מילה/מספר -> רווח
    t = _TO_SPACE.sub(" ", t)
    t = _TO_COMMA.sub(",", t)
    if not commas:
        t = t.replace(",", " ")
    t = re.sub(r"\s*,[\s,]*", ", ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" ,")


# ════════════════════════════════════════════════════════════════════
#  2. בניית תגובות בפורמט ימות המשיח
# ════════════════════════════════════════════════════════════════════

class YemotProtocolBuilder:
    """
    בונה מחרוזות תגובה לשלוחת API:
      id_list_message=t-...        הקראה
      read=t-...=Name,no,...       קליטת הקשה / הקלטה / זיהוי דיבור
      go_to_folder=...             מעבר שלוחה / hangup

    הערה: סדר הפרמטרים של read מסוג record/voice מוגדר ניתן לשינוי דרך
    משתני סביבה (ראו README) למקרה שתיעוד ימות המשיח משתנה.
    """

    RECORD_TAIL = os.getenv("YEMOT_RECORD_TAIL", "no,yes,no,1,4")
    STT_TAIL = os.getenv("YEMOT_STT_TAIL", "he-IL")

    @staticmethod
    def t(text: str, commas: bool = True) -> str:
        return "t-" + sanitize_yemot_tts(text, commas)

    @classmethod
    def parts(cls, items: Sequence[str], commas: bool = True) -> str:
        out = []
        for it in items:
            if it and sanitize_yemot_tts(it, commas):
                out.append(cls.t(it, commas))
        return ".".join(out)

    @classmethod
    def play(cls, items: Sequence[str], then: Optional[str] = None) -> str:
        res = "id_list_message=" + cls.parts(items, commas=True)
        if then:
            res += "&go_to_folder=" + then
        return res

    @classmethod
    def read_tap(cls, items: Sequence[str], name: str, max_digits: int = 1,
                 min_digits: int = 1, sec_wait: int = 7,
                 digits_allowed: str = "", block_asterisk: bool = False) -> str:
        fields = [name, "no", str(max_digits), str(min_digits), str(sec_wait),
                  "No", "yes" if block_asterisk else "no", "no", "", digits_allowed]
        while fields and fields[-1] == "":
            fields.pop()
        return f"read={cls.parts(items, commas=False)}=" + ",".join(fields)

    @classmethod
    def read_record(cls, items: Sequence[str], name: str, path: str, filename: str) -> str:
        return (f"read={cls.parts(items, commas=False)}="
                f"{name},no,record,{path},{filename},{cls.RECORD_TAIL}")

    @classmethod
    def read_stt(cls, items: Sequence[str], name: str) -> str:
        return (f"read={cls.parts(items, commas=False)}="
                f"{name},no,voice,{cls.STT_TAIL}")

    @staticmethod
    def goto(folder: str) -> str:
        return f"go_to_folder={folder}"

    @staticmethod
    def hangup() -> str:
        return "go_to_folder=hangup"


# ════════════════════════════════════════════════════════════════════
#  3. מספרים בעברית מדוברת
# ════════════════════════════════════════════════════════════════════

_UNITS_F = ["אפס", "אחת", "שתיים", "שלוש", "ארבע", "חמש", "שש", "שבע", "שמונה", "תשע"]
_UNITS_M = ["אפס", "אחד", "שניים", "שלושה", "ארבעה", "חמישה", "שישה", "שבעה", "שמונה", "תשעה"]
_TEENS_F = ["עשר", "אחת עשרה", "שתים עשרה", "שלוש עשרה", "ארבע עשרה",
            "חמש עשרה", "שש עשרה", "שבע עשרה", "שמונה עשרה", "תשע עשרה"]
_TEENS_M = ["עשרה", "אחד עשר", "שנים עשר", "שלושה עשר", "ארבעה עשר",
            "חמישה עשר", "שישה עשר", "שבעה עשר", "שמונה עשר", "תשעה עשר"]
_TENS = ["", "", "עשרים", "שלושים", "ארבעים", "חמישים", "שישים", "שבעים", "שמונים", "תשעים"]
_HUNDREDS = ["", "מאה", "מאתיים", "שלוש מאות", "ארבע מאות", "חמש מאות",
             "שש מאות", "שבע מאות", "שמונה מאות", "תשע מאות"]


def number_to_hebrew(n: float, feminine: bool = False) -> str:
    n = int(round(n))
    if n < 0:
        return "מינוס " + number_to_hebrew(-n, feminine)
    if n >= 1000:
        return str(n)
    if n == 0:
        return "אפס"
    units = _UNITS_F if feminine else _UNITS_M
    teens = _TEENS_F if feminine else _TEENS_M
    parts: List[str] = []
    h, r = divmod(n, 100)
    if h:
        parts.append(_HUNDREDS[h])
    if r:
        if r < 10:
            parts.append(units[r])
        elif r < 20:
            parts.append(teens[r - 10])
        else:
            tn, u = divmod(r, 10)
            parts.append(_TENS[tn])
            if u:
                parts.append(units[u])
    if len(parts) > 1:
        parts[-1] = "ו" + parts[-1]
    return " ".join(parts)


# ════════════════════════════════════════════════════════════════════
#  4. נורמליזציה ושמות יישובים
# ════════════════════════════════════════════════════════════════════

_FINALS = str.maketrans({"ך": "כ", "ם": "מ", "ן": "נ", "ף": "פ", "ץ": "צ"})
_NIQQUD = re.compile(r"[\u0591-\u05C7]")


def normalize_name(s: str) -> str:
    """נרמול לצורך השוואה: ללא ניקוד, מקפים, גרשיים, רווחים ואותיות סופיות."""
    s = _NIQQUD.sub("", str(s or "").lower())
    s = s.replace("קריית", "קרית")
    s = s.translate(_FINALS)
    return re.sub(r"[^\u05D0-\u05EA0-9a-z]", "", s)


_ARTICLE_NAMES = {"החרמון"}


def with_prefix(name: str, letter: str) -> str:
    """ב/ל + שם יישוב (בני ברק -> בבני ברק, החרמון -> בחרמון)."""
    if name in _ARTICLE_NAMES:
        name = name[1:]
    return letter + name


_STOP_WORDS = {
    "שלום", "היי", "הי", "תגיד", "תגידו", "לי", "מה", "מהו", "מהי", "הטמפרטורה",
    "טמפרטורה", "מזג", "האוויר", "האויר", "אוויר", "אויר", "תחזית", "התחזית",
    "בבקשה", "אני", "רוצה", "לדעת", "איך", "המצב", "אזור", "באזור", "האזור",
    "עיר", "בעיר", "העיר", "יישוב", "היישוב", "ביישוב", "ישוב", "הישוב", "כעת",
    "עכשיו", "היום", "של", "את", "על", "ב", "ל", "ה", "מ", "יש", "אמור", "שם",
    "תודה", "זה", "הוא", "כמה", "חם", "קר", "מזגהאוויר",
}


def clean_spoken_text(text: str) -> str:
    """ניקוי מילות נימוס/קישור מתמלול. אם לא נשאר דבר - מחזיר את המקור."""
    raw = re.sub(r"[^\u05D0-\u05EAa-zA-Z0-9\s\-]", " ", str(text or ""))
    raw = raw.replace("-", " ")
    toks = raw.split()
    kept = [t for t in toks if t not in _STOP_WORDS]
    return " ".join(kept) if kept else " ".join(toks)


def _query_variants(cleaned: str) -> List[str]:
    out = [cleaned]
    toks = cleaned.split()
    if toks and len(toks[0]) > 3 and toks[0][0] in "בלמהו":
        out.append(" ".join([toks[0][1:]] + toks[1:]))
    return out


# ════════════════════════════════════════════════════════════════════
#  5. מאגר ליבה - יישובים עם קואורדינטות
# ════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Place:
    name: str
    lat: float
    lon: float
    region: str = "other"
    aliases: Tuple[str, ...] = ()
    priority: int = 100000

    @property
    def key(self) -> str:
        return f"{self.lat:.3f},{self.lon:.3f}"


# name|lat|lon|region|alias1;alias2
_CORE_TABLE = """
בני ברק|32.084|34.834|center|בני-ברק
תל אביב-יפו|32.0853|34.7818|center|תל אביב;תל אביב יפו;יפו
רמת גן|32.07|34.824|center|
גבעתיים|32.071|34.812|center|
פתח תקווה|32.087|34.887|center|פתח תקוה
ראשון לציון|31.973|34.789|center|ראשל״צ
חולון|32.011|34.774|center|
בת ים|32.017|34.75|center|
ראש העין|32.095|34.957|center|
אלעד|32.052|34.951|center|
אור יהודה|32.03|34.855|center|
יהוד-מונוסון|32.033|34.89|center|יהוד;מונוסון
קריית אונו|32.063|34.855|center|קרית אונו
גבעת שמואל|32.078|34.85|center|
אזור|32.027|34.803|center|
כפר חב״ד|31.996|34.856|center|כפר חבד
נתניה|32.332|34.856|sharon|
הרצליה|32.166|34.844|sharon|
רעננה|32.184|34.871|sharon|
כפר סבא|32.178|34.907|sharon|
הוד השרון|32.15|34.893|sharon|
רמת השרון|32.146|34.839|sharon|
חדרה|32.434|34.919|sharon|
כפר יונה|32.316|34.934|sharon|
אבן יהודה|32.27|34.888|sharon|
קדימה-צורן|32.277|34.915|sharon|קדימה;צורן
תל מונד|32.255|34.917|sharon|
פרדס חנה-כרכור|32.473|34.971|sharon|פרדס חנה;כרכור
בנימינה-גבעת עדה|32.52|34.95|sharon|בנימינה;גבעת עדה
אור עקיבא|32.507|34.92|sharon|
קיסריה|32.5|34.9|sharon|
ירושלים|31.7683|35.2137|jerusalem|
בית שמש|31.7306|34.9886|jerusalem|בית-שמש
מבשרת ציון|31.797|35.15|jerusalem|
מעלה אדומים|31.777|35.299|jerusalem|
גבעת זאב|31.86|35.17|jerusalem|
ביתר עילית|31.696|35.116|jerusalem|ביתר;ביתר עלית
קריית יערים|31.8|35.1|jerusalem|טלז סטון;טלזסטון;קרית יערים
אבו גוש|31.806|35.108|jerusalem|
צור הדסה|31.72|35.09|jerusalem|
הר אדר|31.86|35.14|jerusalem|
מודיעין עילית|31.93|35.04|judsam|קריית ספר;קרית ספר;מודיעין עלית
מודיעין-מכבים-רעות|31.896|35.007|shfela|מודיעין;מכבים;רעות
לוד|31.951|34.895|shfela|
רמלה|31.929|34.867|shfela|
רחובות|31.894|34.811|shfela|
נס ציונה|31.93|34.8|shfela|
יבנה|31.877|34.74|shfela|
גדרה|31.814|34.778|shfela|
מזכרת בתיה|31.855|34.846|shfela|
קריית עקרון|31.867|34.82|shfela|קרית עקרון
גן יבנה|31.79|34.707|shfela|
אריאל|32.106|35.17|judsam|
אפרת|31.654|35.155|judsam|
גוש עציון|31.656|35.124|judsam|אלון שבות;כפר עציון
קריית ארבע|31.53|35.12|judsam|קרית ארבע
חברון|31.53|35.098|judsam|
עמנואל|32.16|35.13|judsam|
קרני שומרון|32.17|35.09|judsam|
קדומים|32.21|35.16|judsam|
אלפי מנשה|32.17|35.02|judsam|
אלקנה|32.11|35.03|judsam|
בית אל|31.94|35.22|judsam|
עפרה|31.96|35.26|judsam|
כוכב יעקב|31.88|35.24|judsam|
אדם גבע בנימין|31.84|35.26|judsam|אדם;גבע בנימין
החרמון|33.416|35.857|north|הר החרמון;הר חרמון
מג׳דל שמס|33.27|35.77|north|מגדל שמס
מטולה|33.28|35.58|north|
קריית שמונה|33.207|35.57|north|קרית שמונה
קצרין|32.99|35.69|north|
צפת|32.9646|35.496|north|
מירון|32.98|35.44|north|
בר יוחאי|32.99|35.45|north|
חצור הגלילית|32.98|35.54|north|חצור
ראש פינה|32.97|35.54|north|
טבריה|32.79|35.53|north|
מגדל|32.84|35.51|north|
כרמיאל|32.914|35.292|north|
מעלות-תרשיחא|33.017|35.27|north|מעלות;תרשיחא
שלומי|33.075|35.145|north|
נהריה|33.0|35.095|north|
עכו|32.928|35.082|north|
סח׳נין|32.864|35.297|north|סחנין
שפרעם|32.806|35.17|north|
טמרה|32.853|35.2|north|
רכסים|32.74|35.1|north|
חיפה|32.794|34.99|haifa|
קריית אתא|32.81|35.1|haifa|קרית אתא
קריית ביאליק|32.835|35.08|haifa|קרית ביאליק
קריית מוצקין|32.837|35.075|haifa|קרית מוצקין
קריית ים|32.85|35.07|haifa|קרית ים
טירת כרמל|32.76|34.97|haifa|
נשר|32.77|35.04|haifa|
יקנעם עילית|32.66|35.11|haifa|יקנעם
זכרון יעקב|32.57|34.95|haifa|זיכרון יעקב
דלית אל-כרמל|32.69|35.05|haifa|דליית אל כרמל
נצרת|32.7|35.3|haifa|
נוף הגליל|32.71|35.32|haifa|נצרת עילית
מגדל העמק|32.675|35.24|haifa|
עפולה|32.61|35.29|haifa|
בית שאן|32.5|35.5|haifa|
אשדוד|31.804|34.655|south|
אשקלון|31.669|34.571|south|
קריית מלאכי|31.73|34.745|south|קרית מלאכי
קריית גת|31.61|34.764|south|קרית גת
שדרות|31.525|34.596|south|
נתיבות|31.42|34.59|south|
אופקים|31.31|34.62|south|
תפרח|31.33|34.67|south|
באר שבע|31.253|34.791|south|באר-שבע
רהט|31.39|34.755|south|
להבים|31.37|34.82|south|
מיתר|31.33|34.93|south|
עומר|31.27|34.85|south|
ערד|31.26|35.21|south|
דימונה|31.07|35.03|south|
ירוחם|30.99|34.93|south|
מצפה רמון|30.61|34.8|south|
שדה בוקר|30.87|34.79|south|
עין גדי|31.46|35.39|south|
מצדה|31.315|35.353|south|
נווה זוהר|31.15|35.36|south|ים המלח
עין יהב|30.67|35.2|south|
יטבתה|29.89|35.06|south|
אילת|29.5577|34.9519|south|
"""


def load_core_places() -> List[Place]:
    places: List[Place] = []
    for i, line in enumerate(l for l in _CORE_TABLE.strip().splitlines() if l.strip()):
        name, lat, lon, region, aliases = line.split("|")
        places.append(Place(name=name, lat=float(lat), lon=float(lon), region=region,
                            aliases=tuple(a for a in aliases.split(";") if a), priority=i))
    return places


def _guess_region(lat: float) -> str:
    if lat >= 32.6:
        return "north"
    if lat <= 31.2:
        return "south"
    return "other"


# ════════════════════════════════════════════════════════════════════
#  6. מקלדת T9 עברית
# ════════════════════════════════════════════════════════════════════

class HebrewT9Decoder:
    """
    2: א ב ג | 3: ד ה ו | 4: ז ח ט | 5: י כ ך ל | 6: מ ם נ ן |
    7: ס ע פ ף | 8: צ ץ ק ר | 9: ש ת
    התאמה לפי תחילת השם (או תחילת מילה בשם), בלי רווחים/מקפים.
    """

    KEYS = {
        "2": "אבג", "3": "דהו", "4": "זחט", "5": "יכךל",
        "6": "מםנן", "7": "סעפף", "8": "צץקר", "9": "שת",
    }
    CHAR_TO_KEY = {ch: k for k, chars in KEYS.items() for ch in chars}

    def __init__(self, places: Sequence[Place] = ()):
        self._entries: List[Tuple[Place, int, str]] = []   # (place, word_index, code)
        self._known: set = set()
        for p in places:
            self.add_place(p)

    @classmethod
    def encode(cls, text: str) -> str:
        return "".join(cls.CHAR_TO_KEY.get(ch, "") for ch in str(text))

    def add_place(self, place: Place) -> None:
        if (place.key, place.name) in self._known:
            return
        self._known.add((place.key, place.name))
        seen = set()
        for variant in (place.name, *place.aliases):
            for v in {variant, variant.replace("קריית", "קרית")}:
                words = [w for w in re.split(r"[\s\-–]+", v) if w]
                for i in range(len(words)):
                    code = self.encode("".join(words[i:]))
                    if code and (i, code) not in seen:
                        seen.add((i, code))
                        self._entries.append((place, i, code))

    def search(self, digits: str, limit: int = 20) -> List[Place]:
        digits = re.sub(r"\D", "", digits or "")
        if not digits:
            return []
        best: Dict[str, Tuple[int, Place]] = {}
        for place, widx, code in self._entries:
            if not code.startswith(digits):
                continue
            if widx == 0:
                rank = 0 if code == digits else 1
            else:
                rank = 2
            cur = best.get(place.key)
            if cur is None or rank < cur[0]:
                best[place.key] = (rank, place)
        ordered = sorted(best.values(), key=lambda rp: (rp[0], rp[1].priority, rp[1].name))
        return [p for _, p in ordered[:limit]]


# ════════════════════════════════════════════════════════════════════
#  7. נתוני מזג אוויר
# ════════════════════════════════════════════════════════════════════

@dataclass
class DayForecast:
    date: dt.date
    code: int
    tmax: float
    tmin: float
    rain: Optional[int]


@dataclass
class Weather:
    place: Place
    temp: float
    feels: float
    humidity: float
    code: int
    wind: float
    gust: float
    days: List[DayForecast]


@dataclass
class NationalRecords:
    hottest: Tuple[Place, float]
    coldest: Tuple[Place, float]
    average: float
    windiest: Tuple[Place, float]
    count: int


def _f(x: Any, default: float = 0.0) -> float:
    try:
        return default if x is None else float(x)
    except (TypeError, ValueError):
        return default


FLASH_SETS: Dict[str, Tuple[str, List[str]]] = {
    "center": ("מבזק המרכז, גוש דן, בני ברק, אלעד והשרון",
               ["בני ברק", "תל אביב-יפו", "פתח תקווה", "אלעד", "נתניה", "ראשון לציון"]),
    "jerusalem": ("מבזק ירושלים, בית שמש, מודיעין עילית, ביתר עילית ויהודה ושומרון",
                  ["ירושלים", "בית שמש", "מודיעין עילית", "ביתר עילית", "אריאל", "קריית ארבע"]),
    "north": ("מבזק הצפון, הגליל, הגולן, הכנרת והחרמון",
              ["צפת", "טבריה", "קריית שמונה", "קצרין", "כרמיאל", "החרמון"]),
    "south": ("מבזק הדרום, הנגב, ים המלח ואילת",
              ["אשדוד", "באר שבע", "ערד", "מצפה רמון", "נווה זוהר", "אילת"]),
}


class IsraelWeatherEngine:
    FORECAST_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
    GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
    CURRENT = "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,wind_gusts_10m"
    DAILY = "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    BATCH_SIZE = 40

    def __init__(self, client: Optional[httpx.AsyncClient] = None,
                 allowed_countries: Optional[Sequence[str]] = None):
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            headers={"User-Agent": "israel-weather-ivr/1.1 (https://github.com/a0733641352-bit/israel-weather-ivr)"},
        )
        env = os.getenv("ALLOWED_COUNTRY_CODES", "*")
        self.allowed = {c.strip().upper() for c in (allowed_countries or env.split(",")) if c.strip()}
        # MET Norway asks clients outside the Nordic region not to repeat identical requests within 3 hours.
        self.weather_cache: TTLCache = TTLCache(maxsize=2048, ttl=10800)
        self.records_cache: TTLCache = TTLCache(maxsize=4, ttl=10800)
        # Serialize forecast requests: simultaneous calls must not burst the API.
        self._weather_lock = asyncio.Lock()
        self.geo_cache: LRUCache = LRUCache(maxsize=5000)
        self.core: List[Place] = load_core_places()
        self.by_name: Dict[str, Place] = {normalize_name(p.name): p for p in self.core}
        self.dynamic: Dict[str, Place] = {}
        self.t9 = HebrewT9Decoder(self.core)
        self._norms: List[str] = []
        self._owners: List[Place] = []
        self._rebuild_index()

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    # ── אינדקס חיפוש מטושטש ──
    def _rebuild_index(self) -> None:
        norms, owners = [], []
        for p in [*self.core, *self.dynamic.values()]:
            for v in (p.name, *p.aliases):
                n = normalize_name(v)
                if n:
                    norms.append(n)
                    owners.append(p)
        self._norms, self._owners = norms, owners

    def _add_dynamic(self, place: Place) -> None:
        n = normalize_name(place.name)
        if n in self.by_name or n in self.dynamic:
            return
        self.dynamic[n] = place
        self.t9.add_place(place)
        self._rebuild_index()

    # ── איתור יישוב מטקסט חופשי ──
    async def find_place(self, text: str) -> Tuple[Optional[Place], float]:
        cleaned = clean_spoken_text(text)
        if not cleaned.strip():
            return None, 0.0
        best: Tuple[Optional[Place], float] = (None, 0.0)
        for q in _query_variants(cleaned):
            qn = normalize_name(q)
            if len(qn) < 2:
                continue
            m = process.extractOne(qn, self._norms, scorer=fuzz.WRatio)
            if m and m[1] > best[1]:
                best = (self._owners[m[2]], float(m[1]))
        if best[1] < 65:
            geo = await self.geocode(cleaned)
            if geo:
                return geo, max(best[1], 75.0)
        return best

    async def geocode(self, name: str) -> Optional[Place]:
        key = normalize_name(name)
        if len(key) < 2:
            return None
        if key in self.geo_cache:
            return self.geo_cache[key]
        try:
            # Global search by default. Set ALLOWED_COUNTRY_CODES (e.g. IL,US,GB)
            # to restrict results to selected countries.
            r = await self._client.get(self.GEOCODE_URL, params={
                "name": name, "count": 10, "language": "he", "format": "json"})
            r.raise_for_status()
            raw_results = r.json().get("results") or []
            results = (raw_results if "*" in self.allowed else
                       [x for x in raw_results
                        if str(x.get("country_code", "")).upper() in self.allowed])
        except Exception as exc:   # רשת - לא שומרים תוצאה שלילית ב-Cache
            log.warning("geocode failed for %r: %s", name, exc)
            return None
        place = None
        if results:
            x = results[0]
            place = Place(name=x["name"], lat=float(x["latitude"]), lon=float(x["longitude"]),
                          region=_guess_region(float(x["latitude"])))
            self._add_dynamic(place)
        self.geo_cache[key] = place
        return place

    # ── שליפת מזג אוויר ──
    @staticmethod
    def _symbol_to_wmo(symbol: str) -> int:
        code = (symbol or "").lower().split("_")[0]
        return {
            "clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3,
            "fog": 45, "lightrain": 61, "rain": 63, "heavyrain": 65,
            "lightsleet": 66, "sleet": 66, "heavysleet": 67,
            "lightsnow": 71, "snow": 73, "heavysnow": 75,
            "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82,
            "lightsnowshowers": 85, "snowshowers": 86,
            "thunderstorm": 95, "heavythunderstorm": 99,
        }.get(code, 3)

    @classmethod
    def _normalize_met_forecast(cls, place: Place, payload: dict) -> dict:
        from zoneinfo import ZoneInfo
        from collections import defaultdict

        series = payload.get("properties", {}).get("timeseries") or []
        if not series:
            raise ValueError("MET Norway returned an empty timeseries")

        parsed = []
        for item in series:
            stamp = dt.datetime.fromisoformat(item["time"].replace("Z", "+00:00"))
            local_stamp = stamp.astimezone(ZoneInfo("Asia/Jerusalem"))
            data = item.get("data", {})
            instant = data.get("instant", {}).get("details", {})
            period = (data.get("next_1_hours") or data.get("next_6_hours")
                      or data.get("next_12_hours") or {})
            symbol = period.get("summary", {}).get("symbol_code", "")
            parsed.append((local_stamp, instant, cls._symbol_to_wmo(symbol)))

        now = dt.datetime.now(ZoneInfo("Asia/Jerusalem"))
        current_row = min(parsed, key=lambda row: abs((row[0] - now).total_seconds()))
        _, instant, current_code = current_row
        grouped = defaultdict(list)
        for row in parsed:
            grouped[row[0].date()].append(row)

        dates = sorted(grouped)[:5]
        daily = {"time": [], "weather_code": [], "temperature_2m_max": [],
                 "temperature_2m_min": [], "precipitation_probability_max": []}
        for day in dates:
            rows = grouped[day]
            temps = [float(x[1]["air_temperature"]) for x in rows
                     if x[1].get("air_temperature") is not None]
            if not temps:
                continue
            noon = min(rows, key=lambda row: abs(row[0].hour - 12))
            daily["time"].append(day.isoformat())
            daily["weather_code"].append(noon[2])
            daily["temperature_2m_max"].append(max(temps))
            daily["temperature_2m_min"].append(min(temps))
            daily["precipitation_probability_max"].append(None)

        return {
            "current": {
                "temperature_2m": instant.get("air_temperature", 0),
                "apparent_temperature": instant.get("apparent_air_temperature",
                                                     instant.get("air_temperature", 0)),
                "relative_humidity_2m": instant.get("relative_humidity", 0),
                "weather_code": current_code,
                "wind_speed_10m": float(instant.get("wind_speed", 0)) * 3.6,
                "wind_gusts_10m": float(instant.get("wind_speed_of_gust",
                                                     instant.get("wind_speed", 0))) * 3.6,
            },
            "daily": daily,
        }

    async def _request_forecast(self, places: Sequence[Place]) -> List[dict]:
        # MET Norway asks clients outside the Nordic region not to repeat
        # identical requests within three hours; calls are serialized and cached.
        normalized = []
        for place in places:
            params = {"lat": f"{place.lat:.4f}", "lon": f"{place.lon:.4f}"}
            last_exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    response = await self._client.get(self.FORECAST_URL, params=params)
                    if response.status_code == 429:
                        retry = response.headers.get("Retry-After")
                        try:
                            delay = float(retry) if retry else 30.0 * (attempt + 1)
                        except (TypeError, ValueError):
                            delay = 30.0 * (attempt + 1)
                        last_exc = httpx.HTTPStatusError(
                            "MET Norway rate limit (429)", request=response.request,
                            response=response)
                        if attempt < 2:
                            await asyncio.sleep(min(max(delay, 10.0), 120.0))
                            continue
                        break
                    response.raise_for_status()
                    normalized.append(self._normalize_met_forecast(place, response.json()))
                    last_exc = None
                    break
                except httpx.HTTPStatusError as exc:
                    last_exc = exc
                    if exc.response.status_code != 429 and attempt < 2:
                        await asyncio.sleep(2.0 * (attempt + 1))
                except (httpx.TimeoutException, httpx.TransportError, ValueError, KeyError) as exc:
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(2.0 * (attempt + 1))
            if last_exc is not None:
                raise RuntimeError(f"MET Norway forecast failed for {place.name}: {last_exc}")
        return normalized

    @staticmethod
    def _parse(place: Place, d: dict) -> Weather:
        cur, daily = d["current"], d["daily"]
        n = len(daily["time"])
        rain = daily.get("precipitation_probability_max") or [None] * n
        days = [DayForecast(dt.date.fromisoformat(daily["time"][i]),
                            int(_f(daily["weather_code"][i])),
                            _f(daily["temperature_2m_max"][i]),
                            _f(daily["temperature_2m_min"][i]),
                            None if rain[i] is None else int(rain[i])) for i in range(n)]
        return Weather(place=place, temp=_f(cur.get("temperature_2m")),
                       feels=_f(cur.get("apparent_temperature")),
                       humidity=_f(cur.get("relative_humidity_2m")),
                       code=int(_f(cur.get("weather_code"))),
                       wind=_f(cur.get("wind_speed_10m")), gust=_f(cur.get("wind_gusts_10m")),
                       days=days)

    async def get_weather_many(self, places: Sequence[Place]) -> List[Weather]:
        # Keep cache lookup + fetch under one lock to prevent concurrent calls
        # for the same uncached city from issuing duplicate API requests.
        async with self._weather_lock:
            missing = [p for p in places if p.key not in self.weather_cache]
            uniq = list({p.key: p for p in missing}.values())
            chunks = [uniq[i:i + self.BATCH_SIZE] for i in range(0, len(uniq), self.BATCH_SIZE)]

            # Fetch chunks sequentially instead of launching a burst of requests.
            for chunk in chunks:
                raw = await self._request_forecast(chunk)
                for p, d in zip(chunk, raw):
                    self.weather_cache[p.key] = self._parse(p, d)

            out = []
            for p in places:
                w = self.weather_cache[p.key]
                out.append(w if w.place == p else Weather(**{**w.__dict__, "place": p}))
            return out

    async def get_weather(self, place: Place) -> Weather:
        return (await self.get_weather_many([place]))[0]

    # ── שיאים ארציים ומבזקים ──
    async def national_records(self) -> NationalRecords:
        if "r" in self.records_cache:
            return self.records_cache["r"]
        ws = await self.get_weather_many(self.core)
        rec = NationalRecords(
            hottest=max(((w.place, w.temp) for w in ws), key=lambda x: x[1]),
            coldest=min(((w.place, w.temp) for w in ws), key=lambda x: x[1]),
            average=sum(w.temp for w in ws) / len(ws),
            windiest=max(((w.place, w.wind) for w in ws), key=lambda x: x[1]),
            count=len(ws))
        self.records_cache["r"] = rec
        return rec

    async def regional_flash(self, region_key: str) -> str:
        title, names = FLASH_SETS[region_key]
        places = [self.by_name[normalize_name(n)] for n in names]
        ws = await self.get_weather_many(places)
        return HebrewTTSFormatter.flash(title, ws)


# ════════════════════════════════════════════════════════════════════
#  8. ניסוח קולי בעברית מדוברת
# ════════════════════════════════════════════════════════════════════

_WMO = {
    0: "בהיר", 1: "בהיר ברובו", 2: "מעונן חלקית", 3: "מעונן",
    45: "ערפל", 48: "ערפל", 51: "טפטוף קל", 53: "טפטוף", 55: "טפטוף חזק",
    56: "טפטוף קפוא", 57: "טפטוף קפוא", 61: "גשם קל", 63: "גשם", 65: "גשם חזק",
    66: "גשם קפוא", 67: "גשם קפוא חזק", 71: "שלג קל", 73: "שלג", 75: "שלג כבד",
    77: "פתיתי שלג", 80: "ממטרים קלים", 81: "ממטרים", 82: "ממטרים חזקים",
    85: "ממטרי שלג", 86: "ממטרי שלג כבדים", 95: "סופת רעמים",
    96: "סופת רעמים וברד", 99: "סופת רעמים וברד כבד",
}
_HEB_DAYS = {6: "ראשון", 0: "שני", 1: "שלישי", 2: "רביעי", 3: "חמישי", 4: "שישי", 5: "שבת"}


class HebrewTTSFormatter:
    @staticmethod
    def desc(code: int) -> str:
        return _WMO.get(int(code), "מזג אוויר משתנה")

    @staticmethod
    def degrees(t: float) -> str:
        n = int(round(t))
        special = {1: "מעלה אחת", -1: "מינוס מעלה אחת", 2: "שתי מעלות", -2: "מינוס שתי מעלות"}
        return special.get(n) or f"{number_to_hebrew(n, feminine=True)} מעלות"

    @staticmethod
    def percent(p: float) -> str:
        n = int(round(p))
        if n == 1:
            return "אחוז אחד"
        if n == 2:
            return "שני אחוזים"
        return f"{number_to_hebrew(n)} אחוזים"

    @staticmethod
    def kmh(v: float) -> str:
        n = int(round(v))
        if n == 1:
            return "קילומטר אחד לשעה"
        if n == 2:
            return "שני קילומטרים לשעה"
        return f"{number_to_hebrew(n)} קילומטרים לשעה"

    @classmethod
    def wind_phrase(cls, v: float) -> str:
        if v < 3:
            return "כמעט ללא רוח"
        kind = "רוח קלה" if v < 20 else "רוח בינונית" if v < 40 else "רוח חזקה" if v < 60 else "רוח חזקה מאוד"
        return f"{kind} במהירות {cls.kmh(v)}"

    @classmethod
    def current(cls, w: Weather) -> str:
        """ניסוח תחזית קצר וברור, עם הפרדה בין נתונים לפני ההקראה."""
        today = w.days[0] if w.days else None
        s = (f"מזג האוויר {with_prefix(w.place.name, 'ב')} כעת: "
             f"{cls.desc(w.code)}, {cls.degrees(w.temp)}. "
             f"לחות יחסית: {cls.percent(w.humidity)}. "
             f"{cls.wind_phrase(w.wind)}.")
        if today:
            s += (f" הטמפרטורה המרבית היום: {cls.degrees(today.tmax)}, "
                  f"והלילה: {cls.degrees(today.tmin)}.")
            if today.rain is not None and today.rain >= 30:
                s += f" סיכוי לגשם: {cls.percent(today.rain)}."
        return s

    @classmethod
    def extended(cls, w: Weather) -> str:
        if len(w.days) < 2:
            return cls.current(w)
        today = w.days[0].date
        bits = [f"תחזית מורחבת ל{number_to_hebrew(min(4, len(w.days) - 1))} ימים, {with_prefix(w.place.name, 'ל')}."]
        for d in w.days[1:5]:
            label = "מחר" if d.date == today + dt.timedelta(days=1) else f"ביום {_HEB_DAYS[d.date.weekday()]}"
            s = (f"{label}: {cls.desc(d.code)}. "
                 f"טמפרטורה מינימלית: {cls.degrees(d.tmin)}, "
                 f"מקסימלית: {cls.degrees(d.tmax)}.")
            if d.rain is not None and d.rain >= 30:
                s += f" סיכוי לגשם: {cls.percent(d.rain)}."
            bits.append(s)
        return " ".join(bits)

    @classmethod
    def records(cls, r: NationalRecords) -> str:
        return (f"שיאי מזג האוויר בארץ כעת. "
                f"היישוב החם ביותר: {r.hottest[0].name}, {cls.degrees(r.hottest[1])}. "
                f"היישוב הקר ביותר: {r.coldest[0].name}, {cls.degrees(r.coldest[1])}. "
                f"הטמפרטורה הממוצעת בארץ: {cls.degrees(r.average)}. "
                f"שיא הרוח נמדד {with_prefix(r.windiest[0].name, 'ב')}, "
                f"במהירות {cls.kmh(r.windiest[1])}.")

    @classmethod
    def flash(cls, title: str, ws: Sequence[Weather]) -> str:
        items = [f"{with_prefix(w.place.name, 'ב')}: {cls.degrees(w.temp)}, {cls.desc(w.code)}."
                 for w in ws]
        return title.rstrip(" ,.") + ". " + " ".join(items)


# ════════════════════════════════════════════════════════════════════
#  9. זיהוי דיבור חינמי
# ════════════════════════════════════════════════════════════════════

class FreeSpeechRecognizer:
    INITIAL_PROMPT = ("שמות ערים ויישובים בישראל: ירושלים, בני ברק, מודיעין עילית, "
                      "בית שמש, תל אביב, חיפה, באר שבע, צפת, טבריה, אילת")
    DOWNLOAD_URL = "https://www.call2all.co.il/ym/api/DownloadFile"
    FILEACTION_URL = "https://www.call2all.co.il/ym/api/FileAction"
    AUDIO_EXT = (".wav", ".gsm", ".mp3", ".ulaw", ".alaw", ".ogg", ".m4a", ".aac", ".flac")

    def __init__(self, model_size: Optional[str] = None,
                 client: Optional[httpx.AsyncClient] = None,
                 yemot_token: Optional[str] = None,
                 max_concurrency: Optional[int] = None,
                 enable_google_fallback: bool = True):
        self.model_size = model_size or os.getenv("WHISPER_MODEL_SIZE", "tiny")
        self.token = yemot_token if yemot_token is not None else os.getenv("YEMOT_TOKEN", "")
        self.enable_google = enable_google_fallback
        self._client = client
        self._model = None
        self._model_lock = threading.Lock()
        self._sem: Optional[asyncio.Semaphore] = None
        self._max_conc = max_concurrency or int(os.getenv("WHISPER_CONCURRENCY", "1"))

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0))
        return self._client

    # ── קבלת האודיו ──
    @classmethod
    def looks_like_audio_ref(cls, v: str) -> bool:
        v = (v or "").strip().lower()
        return v.startswith(("/", "ivr2:", "http")) or v.endswith(cls.AUDIO_EXT)

    @staticmethod
    def _ivr_path(v: str) -> str:
        v = v.strip()
        if v.lower().startswith("ivr2:"):
            return v
        return "ivr2:" + (v if v.startswith("/") else "/" + v)

    async def download_recording(self, value: str, token: Optional[str] = None) -> Optional[bytes]:
        v = (value or "").strip()
        active_token = self.token if token is None else token
        if v.lower().startswith("http"):
            attempts = [(v, None)]
        else:
            if not active_token:
                log.warning("Yemot token לא הוגדר - אי אפשר להוריד הקלטה מימות המשיח")
                return None
            p = self._ivr_path(v)
            paths = [p] if p.lower().endswith(self.AUDIO_EXT) else [p, p + ".wav"]
            attempts = [(self.DOWNLOAD_URL, {"token": active_token, "path": x}) for x in paths]
        for url, params in attempts:
            try:
                r = await self.client.get(url, params=params)
                ctype = r.headers.get("content-type", "").lower()
                if r.status_code == 200 and r.content and "json" not in ctype and "text" not in ctype:
                    return r.content
            except Exception as exc:
                log.warning("download recording failed: %s", exc)
        return None

    async def delete_recording(self, value: str, token: Optional[str] = None) -> None:
        """מחיקה אופציונלית (YEMOT_DELETE_RECORDINGS=1)."""
        active_token = self.token if token is None else token
        if os.getenv("YEMOT_DELETE_RECORDINGS") != "1" or not active_token or not value:
            return
        try:
            p = self._ivr_path(value)
            await self.client.get(self.FILEACTION_URL,
                                  params={"token": active_token, "action": "delete", "what": p})
        except Exception:
            pass

    async def transcribe_yemot(self, value: Optional[str], upload: Optional[bytes] = None,
                               token: Optional[str] = None) -> Optional[str]:
        """value: נתיב הקלטה / טקסט STT מוכן. token מאפשר בחירת חשבון ימות לפי נתיב ה-API."""
        if upload:
            return await self.transcribe_bytes(upload)
        value = (value or "").strip()
        if not value:
            return None
        if not self.looks_like_audio_ref(value):
            return value               # זיהוי דיבור מובנה של ימות - כבר טקסט
        data = await self.download_recording(value, token=token)
        asyncio.create_task(self.delete_recording(value, token=token))
        return await self.transcribe_bytes(data) if data else None

    # ── תמלול ──
    async def transcribe_bytes(self, data: bytes) -> Optional[str]:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_conc)
        async with self._sem:
            return await asyncio.to_thread(self._transcribe_sync, data)

    def _load_model(self):
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    from faster_whisper import WhisperModel
                    log.info("loading faster-whisper model=%s", self.model_size)
                    self._model = WhisperModel(
                        self.model_size, device="cpu", compute_type="int8",
                        cpu_threads=2, num_workers=1,
                        download_root=os.getenv("WHISPER_CACHE_DIR") or None)
        return self._model

    def warmup(self) -> None:
        try:
            self._load_model()
        except Exception as exc:
            log.warning("whisper warmup failed: %s", exc)

    @staticmethod
    def _suffix(data: bytes) -> str:
        if data[:4] == b"RIFF":
            return ".wav"
        if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
            return ".mp3"
        if data[:4] == b"OggS":
            return ".ogg"
        return ".gsm"

    @staticmethod
    def convert_to_wav16k(src: str, dst: str) -> None:
        """המרה ל-WAV 16kHz מונו PCM בעזרת ffmpeg (ובגיבוי pydub)."""
        if shutil.which("ffmpeg"):
            cmd = ["ffmpeg", "-loglevel", "error", "-y"]
            if src.endswith(".gsm"):
                cmd += ["-f", "gsm"]
            cmd += ["-i", src, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", dst]
            if subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0:
                return
        from pydub import AudioSegment
        AudioSegment.from_file(src).set_frame_rate(16000).set_channels(1).export(dst, format="wav")

    def _transcribe_sync(self, data: bytes) -> Optional[str]:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in" + self._suffix(data))
            wav = os.path.join(tmp, "out.wav")
            with open(src, "wb") as fh:
                fh.write(data)
            try:
                self.convert_to_wav16k(src, wav)
            except Exception as exc:
                log.warning("audio conversion failed: %s", exc)
                return None
            text = ""
            try:
                model = self._load_model()
                segments, _ = model.transcribe(
                    wav, language="he", task="transcribe", beam_size=1, best_of=1,
                    temperature=0.0, vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 300},
                    initial_prompt=self.INITIAL_PROMPT, condition_on_previous_text=False)
                text = " ".join(s.text.strip() for s in segments).strip()
            except Exception as exc:
                log.warning("faster-whisper failed: %s", exc)
            if not text and self.enable_google:
                text = self._google_fallback(wav)
            return text or None

    @staticmethod
    def _google_fallback(wav_path: str) -> str:
        try:
            import speech_recognition as sr
            rec = sr.Recognizer()
            with sr.AudioFile(wav_path) as src:
                audio = rec.record(src)
            return rec.recognize_google(audio, language="he-IL")
        except Exception as exc:
            log.info("google fallback unavailable: %s", exc)
            return ""


# ════════════════════════════════════════════════════════════════════
#  10. ניהול מצב שיחה
# ════════════════════════════════════════════════════════════════════

@dataclass
class CallSession:
    call_id: str
    phone: str = ""
    step: str = "start"
    expect: Optional[str] = None
    seq: int = 0
    retries: int = 0
    voice_fails: int = 0
    t9_fails: int = 0
    last_place: Optional[Place] = None
    last_speech: str = ""
    candidates: List[Place] = field(default_factory=list)
    pending: Optional[Place] = None
    last_response: str = ""


class CallSessionManager:
    def __init__(self, ttl: int = 1800, maxsize: int = 10000):
        self._c: TTLCache = TTLCache(maxsize=maxsize, ttl=ttl)

    def get(self, call_id: str, phone: str = "") -> CallSession:
        s = self._c.get(call_id)
        if s is None:
            s = CallSession(call_id=call_id, phone=phone)
        self._c[call_id] = s          # כתיבה מחדש מרעננת את ה-TTL
        return s

    def drop(self, call_id: str) -> None:
        self._c.pop(call_id, None)

    def __len__(self) -> int:
        return len(self._c)


# ════════════════════════════════════════════════════════════════════
#  11. מנוע ה-IVR
# ════════════════════════════════════════════════════════════════════

MENU_TEXT = ("תפריט מזג האוויר. "
             "לחיפוש יישוב באמירה קולית הקש 1. "
             "לחיפוש יישוב בהקלדה במקשי הטלפון הקש 2. "
             "לשיאי מזג האוויר בארץ הקש 3. "
             "לעדכון אזור המרכז, גוש דן, בני ברק, אלעד והשרון הקש 4. "
             "לעדכון ירושלים, בית שמש, מודיעין עילית, ביתר עילית ויהודה ושומרון הקש 5. "
             "לעדכון הצפון, הגליל, הגולן, הכנרת והחרמון הקש 6. "
             "לעדכון הדרום, הנגב, ים המלח ואילת הקש 7. "
             "לתחזית מורחבת ליישוב האחרון שנבדק הקש 8. "
             "קרדיט: אריה AI, מפורום ימות המשיח ומפורום מתמחים טופ.")
VOICE_PROMPT = "אמור את שם היישוב בלבד לאחר הצפצוף"
T9_PROMPT = ("הקש את שם היישוב באותיות עבריות במקשי הטלפון. "
             "א ב ג שתיים, ד ה ו שלוש, ז ח ט ארבע, י כ ל חמש, מ נ שש, ס ע פ שבע, "
             "צ ק ר שמונה, ש ת תשע. לסיום הקש סולמית")
T9_SHORT = "הקש שוב את שם היישוב במקשי הטלפון ולסיום סולמית"
MAX_PICK = 6


class WeatherIvrApp:
    def __init__(self, engine: Optional[IsraelWeatherEngine] = None,
                 recognizer: Optional[FreeSpeechRecognizer] = None,
                 sessions: Optional[CallSessionManager] = None,
                 record_path: Optional[str] = None,
                 voice_mode: Optional[str] = None):
        self.engine = engine or IsraelWeatherEngine()
        self.recognizer = recognizer or FreeSpeechRecognizer()
        self.sessions = sessions or CallSessionManager()
        self.record_path = record_path or os.getenv("YEMOT_RECORD_PATH", "/weather_rec")
        self.voice_mode = (voice_mode or os.getenv("VOICE_MODE", "record")).lower()  # record | stt
        self.fmt = HebrewTTSFormatter
        self.B = YemotProtocolBuilder

    async def aclose(self) -> None:
        await self.engine.aclose()

    # ── כניסה ראשית ──
    async def handle(self, params: Dict[str, Any], upload: Optional[bytes] = None) -> str:
        cid = str(params.get("ApiCallId") or params.get("callId") or "no-call-id")
        if str(params.get("hangup", "")).lower() in ("yes", "true", "1"):
            self.sessions.drop(cid)
            return ""
        s = self.sessions.get(cid, phone=str(params.get("ApiPhone", "")))
        try:
            if s.step == "start":
                return self._menu(s)
            val = params.get(s.expect) if s.expect else None
            if s.step == "voice" and upload and val is None:
                val = ""
            if val is None:                       # לא התקבל קלט - חוזרים על ההנחיה
                s.retries += 1
                if s.retries > 3:
                    self.sessions.drop(cid)
                    return self.B.play(["תודה ולהתראות"], then="hangup")
                return s.last_response or self._menu(s)
            s.retries = 0
            handler = getattr(self, f"_on_{s.step}")
            if s.step == "voice":
                # הטוקן מועבר פנימית מהנתיב, ואינו מתקבל מפרמטר שהמתקשר יכול לשלוח.
                account_token = params.get("_yemot_token")
                return await handler(s, str(val), upload, token=account_token)
            return await handler(s, str(val), upload)
        except Exception:
            log.exception("IVR error call=%s step=%s", cid, s.step)
            return self._menu(s, "אירעה שגיאה, נסה שוב")

    # ── עזרים לבניית שאלות ──
    def _store(self, s: CallSession, step: str, resp: str) -> str:
        s.step, s.last_response = step, resp
        return resp

    def _next_name(self, s: CallSession) -> str:
        s.seq += 1
        s.expect = f"v{s.seq}"
        return s.expect

    def _ask_tap(self, s, step, items, max_digits=1, min_digits=1, sec=7, allowed="") -> str:
        name = self._next_name(s)
        return self._store(s, step, self.B.read_tap(items, name, max_digits, min_digits, sec, allowed))

    def _menu(self, s: CallSession, prefix: Optional[str] = None) -> str:
        return self._ask_tap(s, "menu", [x for x in (prefix, MENU_TEXT) if x])

    def _ask_voice(self, s: CallSession, items: Sequence[str]) -> str:
        name = self._next_name(s)
        if self.voice_mode == "stt":
            resp = self.B.read_stt(items, name)
        else:
            fname = f"{re.sub(r'[^0-9A-Za-z]', '', s.call_id)[-14:] or 'call'}_{s.seq}"
            resp = self.B.read_record(items, name, self.record_path, fname)
        return self._store(s, "voice", resp)

    def _ask_t9(self, s: CallSession, items: Sequence[str]) -> str:
        return self._ask_tap(s, "t9", items, max_digits=12, min_digits=1, sec=10)

    def _result(self, s: CallSession, speech: str, place: Optional[Place] = None) -> str:
        s.last_speech = speech
        if place:
            s.last_place = place
        tail = "לשמיעה חוזרת הקש כוכבית, "
        if s.last_place:
            tail += "לתחזית שבועית מורחבת ליישוב זה הקש 8, "
        tail += "לתפריט הראשי הקש 0"
        return self._ask_tap(s, "result", [speech, tail])

    async def _speak_weather(self, s: CallSession, place: Place) -> str:
        try:
            w = await self.engine.get_weather(place)
        except Exception:
            log.exception("weather fetch failed")
            return self._menu(s, "אירעה שגיאה בשליפת הנתונים, נסה שוב בעוד מספר דקות")
        return self._result(s, self.fmt.current(w), place)

    # ── שלבים ──
    async def _on_menu(self, s: CallSession, val: str, upload) -> str:
        if val == "1":
            s.voice_fails = 0
            return self._ask_voice(s, [VOICE_PROMPT])
        if val == "2":
            s.t9_fails = 0
            return self._ask_t9(s, [T9_PROMPT])
        if val == "3":
            try:
                rec = await self.engine.national_records()
            except Exception:
                log.exception("records failed")
                return self._menu(s, "אירעה שגיאה בשליפת הנתונים")
            return self._result(s, self.fmt.records(rec))
        if val in ("4", "5", "6", "7"):
            key = {"4": "center", "5": "jerusalem", "6": "north", "7": "south"}[val]
            try:
                return self._result(s, await self.engine.regional_flash(key))
            except Exception:
                log.exception("flash failed")
                return self._menu(s, "אירעה שגיאה בשליפת הנתונים")
        if val == "8":
            if s.last_place:
                return await self._speak_extended(s)
            return self._menu(s, "טרם נבחר יישוב")
        return self._menu(s, "הקשה שגויה")

    async def _speak_extended(self, s: CallSession) -> str:
        try:
            w = await self.engine.get_weather(s.last_place)  # type: ignore[arg-type]
        except Exception:
            log.exception("extended failed")
            return self._menu(s, "אירעה שגיאה בשליפת הנתונים")
        return self._result(s, self.fmt.extended(w))

    async def _on_result(self, s: CallSession, val: str, upload) -> str:
        if val in ("*", "9"):
            return self._result(s, s.last_speech)
        if val == "8":
            if s.last_place:
                return await self._speak_extended(s)
            return self._menu(s, "טרם נבחר יישוב")
        return self._menu(s)

    async def _on_voice(self, s: CallSession, val: str, upload,
                        token: Optional[str] = None) -> str:
        text = None
        try:
            text = await self.recognizer.transcribe_yemot(val, upload, token=token)
        except Exception:
            log.exception("transcription failed")
        place, score = (None, 0.0)
        if text:
            place, score = await self.engine.find_place(text)
        log.info("voice call=%s text=%r -> %s (%.0f)", s.call_id, text, place and place.name, score)
        if place and score >= 85:
            return await self._speak_weather(s, place)
        if place and score >= 65:
            s.pending = place
            name = self._next_name(s)
            q = [f"האם התכוונת {with_prefix(place.name, 'ל')}? לאישור הקש 1, לחיפוש מחדש הקש 2"]
            return self._store(s, "confirm", self.B.read_tap(q, name, 1, 1, 7))
        s.voice_fails += 1
        if s.voice_fails >= 3:
            s.t9_fails = 0
            return self._ask_t9(s, ["לא הצלחתי לזהות, נעבור להקלדה במקשי הטלפון", T9_PROMPT])
        return self._ask_voice(s, ["לא הצלחתי לזהות בבירור את שם היישוב, "
                                   "אנא אמור שוב את שם העיר בלבד לאחר הצפצוף"])

    async def _on_confirm(self, s: CallSession, val: str, upload) -> str:
        if val == "1" and s.pending:
            return await self._speak_weather(s, s.pending)
        if val == "2":
            return self._ask_voice(s, [VOICE_PROMPT])
        return self._menu(s)

    async def _on_t9(self, s: CallSession, val: str, upload) -> str:
        digits = re.sub(r"\D", "", val)
        if not digits:
            return self._menu(s)
        found = self.engine.t9.search(digits, limit=MAX_PICK + 1)
        if not found:
            s.t9_fails += 1
            if s.t9_fails >= 3:
                return self._menu(s, "לא נמצא יישוב מתאים")
            return self._ask_t9(s, ["לא נמצא יישוב מתאים", T9_SHORT])
        if len(found) == 1:
            return await self._speak_weather(s, found[0])
        shown = found[:MAX_PICK]
        s.candidates = shown
        count = len(found)
        head = ("נמצאו שני יישובים" if count == 2 else
                f"נמצאו {number_to_hebrew(min(count, MAX_PICK))} יישובים" if count <= MAX_PICK else
                f"נמצאו יותר מ{number_to_hebrew(MAX_PICK)} יישובים, אלה הראשונים")
        opts = ", ".join(f"{with_prefix(p.name, 'ל')} הקש {i}" for i, p in enumerate(shown, 1))
        allowed = "0" + "".join(str(i) for i in range(1, len(shown) + 1))
        return self._ask_tap(s, "pick", [f"{head}: {opts}, לחזרה והקלדה מחדש הקש 0"],
                             allowed=allowed)

    async def _on_pick(self, s: CallSession, val: str, upload) -> str:
        if val.isdigit() and 1 <= int(val) <= len(s.candidates):
            return await self._speak_weather(s, s.candidates[int(val) - 1])
        if val == "0":
            return self._ask_t9(s, [T9_SHORT])
        return self._menu(s)
