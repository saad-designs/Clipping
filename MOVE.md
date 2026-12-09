# Moving Loose Cut to the laptop that runs it permanently

Everything moves in one copy: code, settings, Gemini key, dashboard password, campaigns, clips in Review, approved clips, the director's lessons from your rejections. You don't set anything up again from scratch.

Time: about 30–45 minutes, mostly copying and installing.
You need: a USB stick or external drive with **at least 10 GB free**.

---

## Part A: on the old laptop

### A1. Close Loose Cut
Close the black **Loose Cut** window (or press Ctrl+C in it). The database must not be open while you copy, or the copy can come out broken.

### A2. Copy the whole folder to the USB drive
Copy the folder `D:\Saad Things\Clipping` to the USB drive, all of it (about 7.5 GB). The parts that matter:

| Folder | What's in it |
|---|---|
| `studio_data\` | settings, keys, password, campaigns, review history, source videos |
| `Campaigns\` | finished clips (review / ready / posted) |
| `.git\` (hidden) | the code history, so Claude can keep committing from the new laptop |

Wait until the copy has fully finished before unplugging.

### A3. (Optional) Copy the speech model too
This saves a 470 MB download on the new laptop. Copy the folder
`C:\Users\Saad\.cache\huggingface` to the USB drive as well.

### A4. Don't run both laptops
From now on, run Loose Cut on **one** laptop only. Two copies would check the same streams, make the same clips twice, and use up the same daily Gemini limit.

---

## Part B: on the new laptop

### B1. Paste the folder
Copy the `Clipping` folder from the USB drive to a short path on the laptop's own disk, e.g. **`C:\Clipping`**.
Don't run it from the USB drive.

If you copied the speech model in A3: paste the `huggingface` folder into `C:\Users\<your name>\.cache\` (create `.cache` if it doesn't exist).

### B2. Install
Open `C:\Clipping\windows` and double-click **`setup.bat`**.
- "Windows protected your PC" → **More info** → **Run anyway**.
- If it says Python was just installed: close the window and run `setup.bat` again.
- A failed download just gets retried; if PyPI keeps failing, it offers a mirror. Say yes.
- It ends with **"Setup finished."**

### B3. Check
Double-click **`Check setup.bat`**. You want:
- `ffmpeg: ok`
- `encoder:` NVENC if the laptop has an NVIDIA card; otherwise QSV, AMF or libx264. All work; libx264 is just slower.
- `whisper: ok` (the first check downloads the speech model if you skipped A3)
- `campaigns:` Foltyn GTA, Gabby Golf Girl, Lauren Hamden GTA 6

If anything says MISSING or BROKEN, send the window's text to Claude.

### B4. Start it
Double-click **`Start Loose Cut.bat`**. The dashboard opens.
- On its first start it notices the folder moved and fixes the saved file paths by itself.
- Check: **Review** shows the clips and they play. **Ready to upload** has your approved clips. **Settings** still shows the Gemini key (masked).

### B5. Make it run by itself
1. Double-click **`windows\Start with Windows.bat`**. Loose Cut now starts whenever you sign in to Windows.
2. Keep the laptop **plugged in**.
3. Make closing the lid do nothing while it's plugged in. Run these two in PowerShell:

```powershell
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
```

```powershell
powercfg /setactive SCHEME_CURRENT
```

4. **Settings → System → Power & battery → Screen, sleep & hibernate timeouts:** "When plugged in, put my device to sleep after" → **Never**. The screen can still turn off; that's fine. (Loose Cut also blocks sleep while it's open, but this covers the moments it isn't.)
5. On an Asus: open **MyASUS → Customization → Battery Health Charging → Balanced (80%)**. A laptop that stays plugged in all the time keeps its battery longer this way.
6. **Windows Update** restarts the laptop now and then. Loose Cut comes back once someone signs in to Windows. After an update, check that the black window is open.

### B6. First real run
**Streamers → Check finished streams now.** Clips should show up in **Queue** and then in **Review**.

---

## Part C: dashboard from your phone (optional, do it once B6 works)

The page runs on Vercel and talks to the laptop through Tailscale Funnel. The full steps are in `CLAUDE.md` section 9c. In short:
1. Loose Cut → **Settings → Dashboard access**: set a password (at least 10 characters). Type it yourself; don't paste it to anyone, Claude included.
2. Install Tailscale and sign in:

```powershell
winget install -e --id Tailscale.Tailscale
```

3. Switch on Funnel. The first time, it prints a login.tailscale.com link to approve:

```powershell
tailscale funnel --bg --yes 8790
```

4. Put the page on Vercel: in `C:\Clipping\studio\web`, run `npx vercel login`, then `npx vercel deploy --prod`. You need Node.js for this (`winget install -e --id OpenJS.NodeJS.LTS`).
5. Open the vercel.app address on your phone using mobile data. Enter the `https://….ts.net` address (`tailscale funnel status` shows it) and your password.

Claude can do 2–5 with you on the new laptop. You sign in yourself where it asks.

---

## Part D: Claude on the new laptop

1. Install the Claude desktop app and sign in.
2. Install Git, so Claude can commit and push your changes:

```powershell
winget install -e --id Git.Git
```

3. In the Code tab, open the folder `C:\Clipping`. The first push asks you to sign in to GitHub in the browser.
4. `CLAUDE.md` in the folder tells Claude everything about the project.

---

## Updates later

Loose Cut → **Settings → Updates → Check for updates**, then **Install and restart**. It gets the newest version from GitHub without touching your clips or settings. You don't need Claude or a terminal for this. Git (Part D) has to be installed for it to work.

---

## Part E: the old laptop, after the new one works

- Keep the USB copy for a week or two, as a backup.
- Tailscale on the old laptop (machine `asus-rog`): remove it from your tailnet at login.tailscale.com → Machines, or uninstall Tailscale.
- Deleting the old folder is your call. Only do it once the new laptop has run for a few days without problems.
