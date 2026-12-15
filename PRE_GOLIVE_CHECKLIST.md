# Yellappa Bar — Pre-Go-Live Security & Hardware Checklist
**Yellappa Bar (100% Offline Production Cutover)**

Execute these 5 final steps right before going live on the Linux Mint XFCE bar laptop:

---

## 1. Rotate Default Passwords & Create Individual Cashier Accounts
1. Launch **Yellappa Bar** (`python main.py`) and sign in with the default Admin account (`admin` / `admin123`).
2. Click **Security & Users** in the left sidebar.
3. Immediately reset the `admin` password to a strong owner-only password.
4. Create separate staff accounts (`cashier1` for Worker A, `cashier2` for Worker B) with role `cashier`, and deactivate the default `cashier` account.
5. Verify both cashiers can sign in, open a shift with an opening float, and close their shift cleanly at handover.

---

## 2. Switch Both 2D Barcode Scanners to USB-COM (Virtual Serial) Mode
1. Scan the **"USB-COM / Virtual Serial Port"** configuration barcode printed in each 2D scanner's hardware manual (so Scanner 1 and Scanner 2 enumerate as independent `/dev/ttyACM0` and `/dev/ttyACM1` ports on Linux Mint, or `COM3` / `COM4` on Windows).
2. In **Yellappa Bar → Counter Billing**, click **Scanner Ports**, assign **Lane 1 (Worker A)** and **Lane 2 (Worker B)** to their respective serial ports, and click **OK**.
3. Test scanning two different bottles simultaneously across Scanner 1 and Scanner 2 — verify zero character mixing and immediate routing to Lane 1 and Lane 2.

---

## 3. Apply Linux Mint Two-User OS Lockdown & Per-User Kiosk Login
Run the deployment script with `--lockdown` on the Linux Mint XFCE laptop (via local terminal before disabling networking):
```bash
cd ~/BREW_v2
chmod +x linux_deploy/setup_linux_mint.sh
./linux_deploy/setup_linux_mint.sh --lockdown
```
Verify:
- **`bar_counter` (Cashier Linux login):** Boots directly into `/usr/share/xsessions/yellappa-kiosk.desktop` (`main.py --kiosk` inside minimal `openbox` — no XFCE panel, taskbar, desktop icons, or file manager), is in the `dialout` group for USB-COM scanners, and is blocked by Polkit from mounting USB pen drives.
- **`bar_admin` (Owner Linux login):** Boots into the normal XFCE desktop with **no autostart**, owns `data/exports/` and `data/backups/` (`chmod 700`), and launches the app manually via the **Yellappa Bar** desktop shortcut.
- Set strong Linux OS passwords for both `bar_admin` and `bar_counter` (`sudo passwd bar_admin`, `sudo passwd bar_counter`).

---

## 4. Dry-Run 1 Real KSBCL Indent Confirmation PDF
1. Sign in as Admin → **Stock & KSBCL** → **KSBCL PDF Stock-In**.
2. Upload one real 10-column Karnataka KSBCL **Indent Confirmation Report** PDF.
3. Verify:
   - Wrapped decimal rates/amounts and stacked item codes unwrap accurately.
   - Pack sizes (`180ML×48`, `250MLx36`, `1000ML×9`, `100ML` → `90`, `650ML` → `12`) match the physical cases.
   - Short-supplied rows (`CNF < INDENT`) automatically populate `Shortage Btls` with status `pending_delivery`.
4. Commit the invoice and confirm stock balances roll up accurately in **Live Stock & Pricing**.

---

## 5. Attach Dedicated Admin Backup USB Drive & Permanently Disable Wi-Fi
1. Format a dedicated backup USB pen drive (`ext4` or `exFAT`) for `bar_admin` and test **Ledger & Reports → Backup Database Now**.
2. Confirm the nightly 11:55 PM cron job (`crontab -l`) writes verified backups into `data/backups/` and mirrors them when the `bar_admin` USB drive is attached.
3. Switch off Wi-Fi and Bluetooth permanently in Linux Mint Network Manager (`nmcli radio wifi off`) so the bar terminal runs 100% air-gapped.
