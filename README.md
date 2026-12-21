# 🌤️ Israel Weather IVR – שלוחת מזג אוויר טלפונית לכל ישראל

שלוחת API ל**ימות המשיח** בפייתון: מזג אוויר בכל יישוב בישראל, חיפוש בדיבור חופשי או בהקלדת מקשים (T9 עברי), שיאי חום/קור/רוח ארציים, מבזקים אזוריים ותחזית ל-4 ימים.
**עלות: 0$** – Open-Meteo, faster-whisper, rapidfuzz, FastAPI, ו-Render Free.

## מבנה
| קובץ | תפקיד |
|---|---|
| `israel_meteo_ivr.py` | הספרייה: `IsraelWeatherEngine`, `HebrewT9Decoder`, `FreeSpeechRecognizer`, `YemotProtocolBuilder`, `HebrewTTSFormatter`, `CallSessionManager`, `WeatherIvrApp` |
| `server.py` | שרת FastAPI (`/yemot/weather`, `/health`) |
| `test_cli.py` | בדיקות שיחה מלאות (אופליין / `--live`) |
| `Dockerfile`, `render.yaml` | פריסה ב-Render |

## הרצה מקומית
```bash
python -m venv .venv && source .venv/bin/activate      # ב-Windows: .venv\Scripts\activate
pip install -r requirements.txt
# דרוש ffmpeg במערכת (Ubuntu: sudo apt install ffmpeg | Windows: winget install ffmpeg)
python test_cli.py            # בדיקות אופליין
python test_cli.py --live     # בדיקות מול Open-Meteo האמיתי
uvicorn server:app --reload --port 8000
```
בדיקה ידנית: `http://localhost:8000/api/weather?city=בית שמש` ו-`/api/t9?digits=265`.

## העלאה ל-GitHub
```bash
git init
git add .
git commit -m "Israel weather IVR for Yemot HaMashiach"
git branch -M main
git remote add origin https://github.com/<USER>/israel-weather-ivr.git
git push -u origin main
```

## פריסה ב-Render (Free)
1. ב-[render.com](https://render.com) → **New → Blueprint** → בחר את ה-Repo. Render יקרא את `render.yaml` ויבנה את ה-Docker.
2. ב-Dashboard → Environment, הזן `YEMOT_TOKEN` בפורמט `מספר_מערכת:סיסמה` (נדרש להורדת הקלטות מימות; לא נדרש אם משתמשים ב-`VOICE_MODE=stt`).
3. בסיום תקבל כתובת, למשל: `https://israel-weather-ivr.onrender.com`. נקודת הקצה לימות:
   `https://israel-weather-ivr.onrender.com/yemot/weather`

### מניעת Cold Start (UptimeRobot)
ב-[uptimerobot.com](https://uptimerobot.com) צור monitor מסוג HTTP(s), כתובת `https://<שם>.onrender.com/health`, מרווח 5 דקות. כך השרת החינמי לא "נרדם" והשלוחה עונה תוך פחות משנייה. (`/health` קל ואינו טוען את מודל הדיבור.)

## הגדרת שלוחת ה-API בימות המשיח
צור שלוחה (למשל `/weather`) וב-`ext.ini` שלה:
```ini
type=api
api_link=https://israel-weather-ivr.onrender.com/yemot/weather
```
אם נוח לך לקבל POST: הוסף `api_url_post=yes` (השרת תומך גם ב-GET וגם ב-POST וב-multipart).
צור בימות את תיקיית ההקלטות `/weather_rec` (או שנה ב-`YEMOT_RECORD_PATH`).

## משתני סביבה
| משתנה | ברירת מחדל | הסבר |
|---|---|---|
| `WHISPER_MODEL_SIZE` | `tiny` | `tiny` יציב ב-512MB. `base` מדויק יותר בעברית אך צפוף בזיכרון |
| `VOICE_MODE` | `record` | `record` = הקלטה+Whisper; `stt` = זיהוי דיבור מובנה של ימות |
| `YEMOT_TOKEN` | – | `מספר:סיסמה`, להורדת הקלטות דרך `DownloadFile` |
| `YEMOT_RECORD_PATH` | `/weather_rec` | תיקיית ההקלטות בימות |
| `YEMOT_RECORD_TAIL` | `no,yes,no,1,4` | הפרמטרים אחרי נתיב+שם קובץ בפקודת read מסוג record (ראו הערה) |
| `YEMOT_STT_TAIL` | `he-IL` | פרמטרי read מסוג voice |
| `YEMOT_DELETE_RECORDINGS` | `0` | `1` = מחיקת הקלטה מימות אחרי תמלול |
| `ALLOWED_COUNTRY_CODES` | `*` | ברירת מחדל: חיפוש בכל העולם. להגבלה למדינות מסוימות, למשל `IL,US,GB` |
| `WARMUP_WHISPER` | `0` | `1` = טעינת המודל בעליית השרת |
| `WHISPER_CONCURRENCY` | `1` | תמלולים מקביליים (השאר 1 ב-512MB) |

## ⚠️ נקודות לאימות מול תיעוד ימות המשיח
בעת הכנת הפרויקט אומתו מול תיעוד ספריית `yemot-flow` (מימוש של ימות בפייתון): שם הפרמטרים `ApiCallId`, `hangup=yes`, וקיומם של שלושת מצבי הקלט (מקשים / `record` / `stt`). **סדר הפרמטרים המדויק** בפקודת `read` מסוג `record` ו-`voice`, ואופן החזרת נתיב ההקלטה, נכתבו לפי הידוע לי ולא נבדקו מול התיעוד הרשמי, ולכן הם ניתנים לשינוי במשתני הסביבה למעלה. בבדיקה הראשונה בטלפון ודא:
1. שהשלוחה מקליטה (ללא תפריט אישור מיותר) – אם לא, התאם `YEMOT_RECORD_TAIL`.
2. שבלוגים מופיע `voice call=... text=...` עם התמלול. אם הערך שחוזר מימות אינו נתיב מלא, התאם ב-`FreeSpeechRecognizer.download_recording`.
3. שהקשת כוכבית מתקבלת כקלט בתפריט התוצאה (אחרת המשתמש יכול להקיש 9 לשמיעה חוזרת – נתמך).

## הערות
- Open-Meteo החינמי מיועד לשימוש לא מסחרי.
- יישובים שאינם במאגר הליבה (כ-120) מאותרים דינמית דרך Geocoding ונשמרים ב-Cache. תוצאות שהגיאוקודר מסווג מחוץ ל-`IL` מסוננות כברירת מחדל.
- שמות T9: הקלדת `265` מחזירה גם "גן יבנה" ו"אדם גבע בנימין", כי הקידוד שלהם מתחיל באותו רצף.

xx xxxxx xxx xxxxxx xxxxxxx xxxx.		> xxxxxxx xxxx xx xxxxx xxxxxx את אופי התוכן והניסוח של מסמכי הפרויקט והממשקים המיועדים למשתמשים. הן אינן משנות את דרישות הבטיחות, הדיוק והחוקיות של המערכת.


## חיפוש יישובים בכל העולם

החיפוש הדינמי תומך כעת ביישובים מכל מדינות העולם, ולא רק בישראל. המשתמש יכול לבקש תחזית לעיר או ליישוב בחו"ל, והמערכת תנסה לאתר אותו באמצעות שירות הגיאוקודינג ולאחר מכן להביא תחזית לפי הקואורדינטות שהתקבלו.

- ברירת מחדל: חיפוש גלובלי ללא סינון מדינה.
- להגבלת החיפוש למדינות מסוימות, יש להגדיר ב-Render את `ALLOWED_COUNTRY_CODES`, לדוגמה: `IL,US,GB,FR`.
- החיפוש משתמש בשמות שהוזנו ובשפה העברית; לא מובטח שכל שם יישוב יזוהה בעברית. ניתן להוסיף בהמשך תמיכה בשמות באנגלית ובשפות נוספות.
- תחזית מזג האוויר מסופקת על ידי MET Norway, ולכן הכיסוי בפועל תלוי בזמינות הנתונים של השירות עבור הקואורדינטות שנמצאו.
- חיפוש עולמי אינו מבטיח שכל מקום קטן, שכונה או נקודת עניין יימצאו. מומלץ לבדוק ערים מרכזיות ממדינות שונות.
