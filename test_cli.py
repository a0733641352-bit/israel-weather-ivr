# -*- coding: utf-8 -*-
"""
בדיקות מקיפות המדמות שיחות שלמות מימות המשיח.

  python test_cli.py            # אופליין: נתוני מזג אוויר מדומים, דטרמיניסטי
  python test_cli.py --live     # מול Open-Meteo האמיתי (דורש אינטרנט)
"""
import asyncio
import datetime as dt
import math
import re
import sys

from israel_meteo_ivr import (HebrewT9Decoder, IsraelWeatherEngine, WeatherIvrApp,
                              number_to_hebrew, sanitize_yemot_tts)

LIVE = "--live" in sys.argv
PASSED = FAILED = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  ✔ {name}")
    else:
        FAILED += 1
        print(f"  ✘ {name}  {extra}")


# ── נתוני מזג אוויר מדומים ──
async def fake_forecast(self, places):
    out = []
    today = dt.date.today()
    for p in places:
        base = 32 - (p.lat - 29.5) * 1.6 - (6 if p.name == "החרמון" else 0)
        out.append({
            "current": {"temperature_2m": base, "relative_humidity_2m": 45,
                        "apparent_temperature": base - 1, "weather_code": 2,
                        "wind_speed_10m": 18 + (30 if p.name == "מצפה רמון" else 0),
                        "wind_gusts_10m": 30},
            "daily": {"time": [(today + dt.timedelta(days=i)).isoformat() for i in range(5)],
                      "weather_code": [2, 0, 3, 61, 1],
                      "temperature_2m_max": [base + 2 + i for i in range(5)],
                      "temperature_2m_min": [base - 8 for _ in range(5)],
                      "precipitation_probability_max": [10, 0, 20, 70, 5]},
        })
    return out


class FakeCall:
    """מדמה מתקשר: שולח פרמטרים כמו ימות המשיח ומנתח את תגובת ה-read."""
    def __init__(self, app, cid):
        self.app, self.cid, self.expect = app, cid, None
        self.base = {"ApiPhone": "0501234567", "ApiDID": "035555555",
                     "ApiExtension": "/weather", "ApiCallId": cid, "ApiEnterID": ""}
        self.sent = dict(self.base)

    async def send(self, **extra):
        self.sent.update(extra)
        resp = await self.app.handle(dict(self.sent))
        m = re.search(r"=(v\d+),no,", resp)
        self.expect = m.group(1) if m else None
        return resp

    async def start(self):
        return await self.send()

    async def press(self, digits):
        return await self.send(**{self.expect: digits})

    async def hangup(self):
        return await self.send(hangup="yes")


async def main():
    engine = IsraelWeatherEngine()
    if not LIVE:
        IsraelWeatherEngine._request_forecast = fake_forecast
    app = WeatherIvrApp(engine=engine)

    print("\n[1] סניטציית TTS")
    dirty = 'שלום. זה "מבחן" - של 22.5 מעלות? כן! נתב"ג/חיפה; (בדיקה) a=b & c'
    clean = sanitize_yemot_tts(dirty)
    check("אין תווים בעייתיים", not re.search(r"[.\-\"'?!/=&;()]", clean), clean)
    check("אין נקודה אחרי סניטציה (פסיקים בלבד)", "." not in clean)
    check("ללא פסיקים בפקודת read", "," not in sanitize_yemot_tts("א, ב. ג", commas=False))

    print("\n[2] מספרים בעברית")
    check("22 נקבה", number_to_hebrew(22, True) == "עשרים ושתיים", number_to_hebrew(22, True))
    check("18 זכר", number_to_hebrew(18) == "שמונה עשר", number_to_hebrew(18))
    check("45 זכר", number_to_hebrew(45) == "ארבעים וחמישה", number_to_hebrew(45))
    check("מינוס", number_to_hebrew(-3, True) == "מינוס שלוש")

    print("\n[3] T9 עברי")
    check("קידוד בני ברק = 265288", HebrewT9Decoder.encode("בני ברק") == "265288")
    names = [p.name for p in engine.t9.search("265")]
    print("     265 ->", names)
    check("265 כולל בני ברק ובנימינה",
          "בני ברק" in names and "בנימינה-גבעת עדה" in names)
    mi = HebrewT9Decoder.encode("מודיעין עילית")
    check("T9 מודיעין עילית", engine.t9.search(mi)[0].name == "מודיעין עילית")
    check("אות סופית (ן) כמו נ", HebrewT9Decoder.encode("ן") == HebrewT9Decoder.encode("נ"))

    print("\n[4] שיחה: תפריט -> T9 בני ברק")
    c = FakeCall(app, "call-t9")
    r = await c.start()
    check("התפריט הראשי מבקש הקשה", r.startswith("read=t-") and "הקש 1" in r, r[:120])
    r = await c.press("2")
    check("הנחיית T9", "סולמית" in r)
    r = await c.press(HebrewT9Decoder.encode("בני ברק"))
    check("תחזית בבני ברק", "בבני ברק" in r and "מעלות" in r and "לחות יחסית" in r, r[:200])
    print("     →", r[:230])

    print("\n[5] שיחה: T9 עם כמה תוצאות ובחירה")
    c = FakeCall(app, "call-t9-multi")
    await c.start(); await c.press("2")
    r = await c.press("265")
    check("תפריט בחירה ממוספר", "לבני ברק הקש 1" in r and "לבנימינה" in r, r[:200])
    r = await c.press("1")
    check("נבחר בני ברק", "בבני ברק" in r)
    r = await c.press("8")
    check("תחזית מורחבת (מחר)", "מחר" in r and "מינימום" in r, r[:200])
    r = await c.press("*")
    check("השמעה חוזרת", "מחר" in r)
    r = await c.press("0")
    check("חזרה לתפריט", "תפריט מזג האוויר" in r)

    print("\n[6] שיחה: זיהוי דיבור (מדומה)")
    async def fake_transcribe(value, upload=None):
        return fake_transcribe.text
    app.recognizer.transcribe_yemot = fake_transcribe

    c = FakeCall(app, "call-voice")
    await c.start()
    r = await c.press("1")
    check("בקשת הקלטה", ",record," in r and "/weather_rec" in r, r[:160])
    fake_transcribe.text = "שלום תגיד לי מה מזג האוויר במודיעין עילית"
    r = await c.press("/weather_rec/x.wav")
    check("ביטחון גבוה - תחזית מיידית", "במודיעין עילית" in r, r[:160])

    c = FakeCall(app, "call-voice-mid")
    await c.start(); await c.press("1")
    orig = engine.find_place
    async def mid(text):
        p, _ = await orig("ירושלים")
        return p, 75.0
    engine.find_place = mid
    r = await c.press("/weather_rec/y.wav")
    check("ביטחון בינוני - בקשת אישור", "האם התכוונת לירושלים" in r, r[:160])
    r = await c.press("1")
    check("אישור -> תחזית", "בירושלים" in r)
    engine.find_place = orig

    c = FakeCall(app, "call-voice-low")
    await c.start(); await c.press("1")
    fake_transcribe.text = "תודה רבה"
    async def low(text):
        return None, 10.0
    engine.find_place = low
    r = await c.press("/weather_rec/z.wav")
    check("ביטחון נמוך - ביקוש לחזור", "אמור שוב" in r)
    engine.find_place = orig

    print("\n[7] רמת התאמה מטושטשת (rapidfuzz)")
    for spoken, expected in [("תגיד לי מה מזג האוויר בבית שמש", "בית שמש"),
                             ("בבני ברק", "בני ברק"), ("אילת", "אילת"),
                             ("מודיעין עלית", "מודיעין עילית"),
                             ("תל אביב", "תל אביב-יפו"), ("טבריא", "טבריה")]:
        p, sc = await engine.find_place(spoken) if (LIVE or spoken != "טבריא") else await orig(spoken)
        check(f"'{spoken}' -> {expected} ({sc:.0f})", p is not None and p.name == expected,
              f"got {p and p.name}")

    print("\n[8] שיאים ארציים ומבזקים")
    c = FakeCall(app, "call-records")
    await c.start()
    r = await c.press("3")
    check("שיא חום וקור ורוח", "החם ביותר" in r and "הקר ביותר" in r and "שיא הרוח" in r, r[:250])
    print("     →", r[:300])
    for key, expect in [("4", "בני ברק"), ("5", "ירושלים"), ("6", "צפת"), ("7", "אילת")]:
        await c.press("0")
        r = await c.press(key)
        check(f"מבזק {key} כולל {expect}", expect in r and "מעלות" in r)

    print("\n[9] ניתוק וניקוי זיכרון")
    n = len(app.sessions)
    r = await c.hangup()
    check("hangup מחזיר תשובה ריקה", r == "")
    check("הסשן נמחק", len(app.sessions) == n - 1)

    print("\n[10] קלט ריק וניסיונות חוזרים")
    c = FakeCall(app, "call-empty")
    await c.start()
    r = await app.handle(dict(c.base))
    check("אין קלט - חוזרים על התפריט", r.startswith("read=t-"))
    for _ in range(3):
        r = await app.handle(dict(c.base))
    check("אחרי כמה ניסיונות - ניתוק מסודר", "go_to_folder=hangup" in r, r[:80])

    print("\n[11] חיפוש דינמי (Geocoding)")
    if LIVE:
        p = await engine.geocode("בית אריה")
        check("נמצא יישוב דינמי", p is not None, str(p))
    else:
        print("  (דילוג - דורש --live)")

    await app.aclose()
    print(f"\nסיכום: {PASSED} עברו, {FAILED} נכשלו")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
