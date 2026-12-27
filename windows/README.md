# Stackroom, Windows edition

Runs on your PC and opens in your browser at `http://127.0.0.1:8790`. Other computers can't reach it.

1. Install Python 3.10 or newer from [python.org](https://www.python.org/downloads/). Tick "Add Python to PATH".
2. Double-click `Install (run once).bat`.
3. Double-click `Stackroom.pyw`. Close the small window to stop Stackroom.

| File | Purpose |
|---|---|
| `Stackroom.pyw` | Starts Stackroom |
| `Install (run once).bat` | Installs the packages in `requirements.txt`. Run it again after an update |
| `app/` | The app, identical to the Docker edition's |

- Your data (database, covers, saved keys) is in `C:\Users\YOU\Stackroom`. Back it up, and keep it private.
- FFmpeg and Calibre are optional: FFmpeg for unusual audio formats, Calibre for converting and for writing into Kindle files.
- For a large library on a NAS, the Docker edition on the NAS is much faster.

Everything else: <https://github.com/gmwestrup/stackroom>
