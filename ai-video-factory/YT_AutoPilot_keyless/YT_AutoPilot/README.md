# YT_AutoPilot

Daily faceless YouTube Shorts: picks a niche, writes, voices, edits, uploads and learns from the results.
Built for Windows 10, Python 3.11 and FFmpeg.

## 1. Install (once)

1. **Python 3.11.9** (the last 3.11 release with a Windows installer) from
   https://www.python.org/downloads/release/python-3119/ . Tick **Add python.exe to PATH**.
2. **FFmpeg**: from https://www.gyan.dev/ffmpeg/builds/ download `ffmpeg-release-essentials.zip`.
   Extract it and rename the folder so that `C:\ffmpeg\bin\ffmpeg.exe` exists. The program finds it there.
3. Unzip this project (for example to `C:\YT_AutoPilot`) and double-click **setup.bat**.

## 2. Keys (put them in `.env`)

| Setting | Where to get it |
|---|---|
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey (free tier; Google may use free-tier prompts to improve its products) |
| `YOUTUBE_API_KEY` | Google Cloud project below: Credentials > Create credentials > API key, restrict it to YouTube Data API v3 |

**Images, video and music need no key.** Visuals come from Openverse, then Wikimedia Commons, then the
NASA library, with a generated gradient if all three come up empty. Music is synthesized with FFmpeg unless
you put tracks in `assets\music`. Set `MEDIA_CONTACT` in `.env` to your email or channel URL (Wikimedia asks for it).
Downloads are cached in `assets\cache`.

No Gemini key? Install [Ollama](https://ollama.com), run `ollama pull llama3.2:3b` and leave the keys blank.
It works on your CPU but is slower and writes weaker scripts.

## 3. Google Cloud OAuth2 (`client_secret.json`)

1. Open https://console.cloud.google.com and create a project.
2. **APIs & Services > Library**: enable **YouTube Data API v3** and **YouTube Analytics API**.
3. **Google Auth Platform** (OAuth consent screen): fill in the app name and your email, audience **External**.
4. Under **Audience**, click **Publish app** so the status is **In production**.
   In "Testing" the sign-in expires every 7 days and the daily task stops.
5. **Clients > Create client > Desktop app**. Download the JSON, rename it to `client_secret.json`
   and put it next to `main.py`.
6. Run:

       .venv\Scripts\python main.py --mode auth

   Choose your channel's Google account. Google shows an "unverified app" warning because it is your own
   private app: click **Advanced**, then continue.

`token.json` gives access to your channel. Keep it private, especially on a modified Windows build.

## 4. First runs

    .venv\Scripts\python main.py --mode check       (what is installed and configured)
    .venv\Scripts\python main.py --mode discover    (rank niches, pick the winner)
    .venv\Scripts\python main.py --mode preview     (build a Short in output\, no upload)
    .venv\Scripts\python main.py --mode full        (analytics, new Short, upload)
    .venv\Scripts\python main.py --mode analytics   (report, rule updates, reply drafts)

Each video gets `output\short_YYYYMMDD.mp4`, a cover `.jpg` and a `.json` with the script, titles,
cover concepts and alternative angles. `--force` makes a second video on the same day.

## 5. Schedule `run_daily.bat`

1. Press Win+R, type `taskschd.msc`, then **Create Task** (not "Basic Task").
2. **General**: name it `YT AutoPilot`, keep **Run only when user is logged on**.
3. **Triggers > New**: Daily, pick a time when the laptop is usually on.
4. **Actions > New**: Start a program.
   Program: `C:\YT_AutoPilot\run_daily.bat`. Start in: `C:\YT_AutoPilot` (no quotes).
5. **Conditions**: untick "Start the task only if the computer is on AC power" if you want it on battery,
   and tick "Wake the computer to run this task".
6. **Settings**: tick "Run task as soon as possible after a scheduled start is missed".
7. Right-click the task > **Run** to test, then read `logs\scheduler.log`.

If Task Scheduler will not open, check in `services.msc` that the Task Scheduler service is running
(trimmed Windows builds can change services).

## 6. Private to public

`UPLOAD_MODE=private` is the default. Watch each video in YouTube Studio, check the facts, then publish it.
Analytics and the niche pivot only count **public** videos, so nothing is learned while they stay private.
When you are happy, set `UPLOAD_MODE=public`.

## 7. How it adapts

- **Niche score**: view velocity 35%, retention/replay 20%, monetisation safety 20%, footage fit 15% (built-in estimate),
  trends 10%. Footage fit, replay and safety start from built-in estimates; live data adjusts them.
- **Pivot**: after 7 public videos (each 72h+ old), only if median views **and** average percentage viewed
  are both below the limits in `.env`. A dropped niche is skipped for 30 days.
- **Rules**: the retention skill turns watch-time data into short rules that are fed into the next scripts.
  YouTube publishes this data 2-3 days late, and small channels may get no retention curve at first.
- **Comments**: replies are drafted to `logs\reply_drafts.txt`. Post them with
  `--mode analytics --post-replies`, or set `AUTO_REPLY=true`.

## 8. Limits to know

- **Licences**: only public-domain, CC0 and CC BY media are requested, plus NASA's library. CC BY credits
  are added to the video description, so keep them. The labels come from uploaders and are not verified,
  and a photo of a person, logo or artwork can carry other rights. NASA media must not suggest endorsement.
- **Relevance**: free archives are patchier than paid stock. Watch each video before publishing.
- **Openverse** allows anonymous users about 200 requests a day; after that the other sources take over.
- **Monetisation is not guaranteed.** YouTube does not pay for mass-produced or repetitive content.
  Formats and voices rotate here, but your own review and edits matter more.
- **Facts**: AI can state wrong things confidently. Review before publishing.
- **edge-tts** is an unofficial client for Microsoft's voice service. It can stop working
  (`pip install -U edge-tts` usually fixes it) and it comes with no licence from Microsoft for this use.
  ElevenLabs is the licensed option; check its plan terms for commercial rights.
- **Custom covers** need a phone-verified channel (https://www.youtube.com/verify). Set `SET_THUMBNAIL=false`
  to skip the step.
- **Rendering** uses Intel Quick Sync when your driver supports it, otherwise libx264.

## 9. Troubleshooting

| Problem | Fix |
|---|---|
| `ffmpeg not found` | Check `C:\ffmpeg\bin\ffmpeg.exe`, or set `FFMPEG_PATH` and `FFPROBE_PATH` |
| `All AI providers failed` | Check the key in `.env`; the free tier has daily limits |
| `YouTube sign-in needed` | Run `--mode auth` again |
| `Too few real visuals` | Check your internet connection; set `MEDIA_CONTACT` |
| Render errors with `h264_qsv` | Set `VIDEO_ENCODER=libx264` |
| Video stays private after upload | Expected with `UPLOAD_MODE=private` |
