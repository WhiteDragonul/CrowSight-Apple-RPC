# Apple Music Discord Rich Presence (Windows)

Tiny tray-only app. It reads what Apple Music is playing from the Windows media
session and shows it as your Discord status. No window, no extra UI. Presence
appears only while a track is actually playing and clears on pause or quit.

## Setup

1. Create a Discord application at https://discord.com/developers/applications
   and copy its **Application ID**.
2. Run the app once. It creates `%APPDATA%\AppleMusicRPC\config.json`.
   Use the tray menu **Open config**, set `"client_id"` to your Application ID, and restart the app.
3. Optional: `install-autostart.ps1` starts it at login.

## Run from source

```powershell
pip install -r requirements.txt
pythonw main.py
```

## Build a single exe

```powershell
pip install pyinstaller
.\build.ps1
```

Output: `dist\AppleMusicRPC.exe`.

## Notes

- Album art comes from the public iTunes Search API and is looked up once per album.
  Only the artist and album/track name are sent. If no art is found, presence still shows text.
- Polling runs every 3 seconds (`poll_seconds`). The app is a single Python process with
  no UI, so memory use stays low, but it is not zero.
- Single instance: a second launch exits immediately.
- Errors go to `%APPDATA%\AppleMusicRPC\log.txt`.
