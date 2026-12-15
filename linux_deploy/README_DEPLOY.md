# Yellappa Bar — Linux Mint XFCE (4 GB RAM) Offline Deployment Guide

This guide deploys **Yellappa Bar** permanently on a **4 GB RAM, 256 GB SSD Linux Mint XFCE** laptop with zero open network ports and 100% offline operation.

---

## 1. Copy the Project Folder from Windows via USB Drive

1. On Windows, copy the entire `BREW_v2` folder onto a USB pen drive (including `models/qwen2.5-1.5b-instruct-q4_k_m.gguf` and `linux_deploy/llama-server-linux-x64.*` if pre-downloaded; exclude `.pytest_cache/` and `__pycache__/` if desired).
2. Plug the USB drive into the Linux Mint XFCE laptop and copy the folder to `/opt/yellappa-bar` or `~/BREW_v2`:
   ```bash
   cp -r /media/$USER/<USB_NAME>/BREW_v2 ~/BREW_v2
   cd ~/BREW_v2
   ```

---

## 2. Offline Local AI (`llama-server` + Qwen 2.5 1.5B GGUF)

Yellappa Bar works immediately in **deterministic offline SQL mode** even without an LLM model. To enable natural-language SQL and shortage note parsing locally on CPU:

1. If `linux_deploy/llama-server-linux-x64.tar.gz` (or `.zip`) was pre-bundled via `linux_deploy/fetch_ai_assets.py` on Windows, `setup_linux_mint.sh` automatically extracts `llama-server` and its shared `.so` libraries into `models/bin/` and marks `models/bin/llama-server` executable — completely offline.
2. Ensure the quantized GGUF model is present at:
   ```text
   ~/BREW_v2/models/qwen2.5-1.5b-instruct-q4_k_m.gguf
   ```
3. The app keeps the model **unloaded at startup** to preserve RAM, starts `llama-server` on demand strictly on `127.0.0.1:8081` (`--ctx-size 2048 --n-gpu-layers 0 --batch-size 256`), and automatically terminates it after **180 seconds** of inactivity (or immediately via **"Unload AI (Free RAM)"**).

---

## 3. Run the Setup & Per-User Kiosk Lockdown Script

Run once (idempotent — safe to re-run):

```bash
cd ~/BREW_v2
chmod +x linux_deploy/setup_linux_mint.sh
./linux_deploy/setup_linux_mint.sh --lockdown
```

What this configures automatically:
- Installs `python3-venv`, `python3-pip`, `python3-pyqt5`, `zram-tools`, `fonts-dejavu-core` (for clean `₹` rendering in Monthly PDF statements), `openbox`, and `unzip`.
- Enables **4 GB compressed ZRAM (`ALGO=lz4`, `PERCENT=100`)** so the 4 GB RAM laptop runs smoothly even when local AI is active.
- Creates `.venv` (`--system-site-packages`) and installs dependencies from `requirements.txt`.
- Extracts bundled `linux_deploy/llama-server-linux-x64.*` into `models/bin/` if present.
- Configures **Per-User Login Behavior** (`--lockdown`):
  - **`bar_counter` (Cashier Linux login):** Pinned to `/usr/share/xsessions/yellappa-kiosk.desktop` via AccountsService. Logging into `bar_counter` skips the XFCE taskbar, desktop icons, and file manager and opens **Yellappa Bar** directly in fullscreen kiosk mode (`main.py --kiosk`). Closing the app returns straight to the LightDM login screen. USB mass-storage mounting is blocked by Polkit, while `dialout` grants non-root access to dual USB-COM barcode scanners.
  - **`bar_admin` (Owner Linux login):** Boots cleanly into the normal Linux Mint XFCE desktop with **NO forced autostart**, full access to files/exports/backups (`chmod 700`), and a **Yellappa Bar** desktop icon (`~/Desktop/YellappaBar.desktop`) featuring the Bottle & Glass logo (`assets/yellappa_bar_logo.png`).
- Installs a nightly **11:55 PM** cron job running `core.db.backup_db()` and syncing the latest `.db` backup to any mounted USB drive under `/media/$USER/`.

---

## 4. Connect Dual 2D Barcode Scanners (USB-COM or USB HID)

- **USB HID (single scanner):** Plug any standard USB barcode scanner in; the top **SCANNER** input on **Counter Billing** is auto-focused for bottle barcodes and open-bottle neck tags (`BTL-0001`).
- **Dual USB-COM (2 workers simultaneously):** Switch both 2D scanners to USB-COM (Virtual Serial) mode and assign `/dev/ttyACM0` and `/dev/ttyACM1` via **Scanner Ports** for independent **Lane 1 (Worker A)** and **Lane 2 (Worker B)** scanning.

---

## 5. Default First-Run Login Accounts

- **Admin:** `admin` / `admin123` (rotate immediately on first boot via **Security & Users**)
- **Cashier:** `cashier` / `cashier123` (replace with individual staff accounts via **Security & Users**)
