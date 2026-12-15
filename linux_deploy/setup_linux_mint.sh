#!/usr/bin/env bash
# Yellappa Bar — Idempotent Linux Mint XFCE (4 GB RAM, CPU-only) Offline Setup & Per-User Kiosk Script
# Air-gap guarantee: opens ZERO firewall ports and installs ZERO web servers or tunnels.
# Usage:
#   ./linux_deploy/setup_linux_mint.sh             # Standard offline setup
#   ./linux_deploy/setup_linux_mint.sh --lockdown  # Two-user OS lockdown (bar_counter kiosk / bar_admin XFCE)

set -euo pipefail

LOCKDOWN_MODE=0
for arg in "$@"; do
    case "${arg}" in
        --lockdown)
            LOCKDOWN_MODE=1
            ;;
        *)
            echo "Unknown option: ${arg}" >&2
            echo "Usage: $0 [--lockdown]" >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv"
CURRENT_USER="${USER:-$(whoami)}"
USER_HOME="${HOME:-/home/${CURRENT_USER}}"
LOGO_PNG="${PROJECT_DIR}/assets/yellappa_bar_logo.png"

echo "=== Yellappa Bar — Linux Mint XFCE Offline Setup ==="
echo "Project directory: ${PROJECT_DIR}"
echo "Lockdown mode:     ${LOCKDOWN_MODE}"

# 1. Install system packages (prebuilt PyQt5, DejaVu fonts for ₹, ZRAM, and openbox for cashier kiosk)
echo "[1/7] Installing required APT packages..."
sudo apt-get update -y
sudo apt-get install -y \
    python3-venv \
    python3-pip \
    python3-pyqt5 \
    zram-tools \
    fonts-dejavu-core \
    openbox \
    unzip

# 2. Configure 4 GB ZRAM (PERCENT=100, ALGO=lz4) safely for 4 GB RAM laptop
echo "[2/7] Configuring ZRAM (PERCENT=100, ALGO=lz4)..."
sudo tee /etc/default/zramswap >/dev/null <<'EOF'
# Configured by Yellappa Bar setup for 4 GB RAM CPU-only Linux Mint XFCE laptop
ALGO=lz4
PERCENT=100
PRIORITY=100
EOF
sudo systemctl enable zramswap >/dev/null 2>&1 || true
sudo systemctl restart zramswap || true

# 3. Create .venv with --system-site-packages and install Python dependencies
echo "[3/7] Setting up Python virtual environment at ${VENV_DIR}..."
if [ ! -d "${VENV_DIR}" ]; then
    python3 -m venv --system-site-packages "${VENV_DIR}"
fi

# Leverage system python3-pyqt5 to avoid heavy wheel builds on 4 GB RAM hardware
TMP_REQ="$(mktemp)"
grep -viE '^[[:space:]]*PyQt5([[:space:]]|[<>=!~]|$)' "${PROJECT_DIR}/requirements.txt" > "${TMP_REQ}" || true
"${VENV_DIR}/bin/python" -m pip install --upgrade pip
if [ -s "${TMP_REQ}" ]; then
    "${VENV_DIR}/bin/python" -m pip install -r "${TMP_REQ}"
fi
rm -f "${TMP_REQ}"

# Initialize SQLite database, default accounts, and logo PNG asset
cd "${PROJECT_DIR}"
"${VENV_DIR}/bin/python" -c "
from contextlib import closing
from pathlib import Path
from core.db import init_db, get_connection
from core.auth import ensure_default_users
db_path = init_db()
with closing(get_connection(db_path)) as conn:
    ensure_default_users(conn)
print('Initialized DB at:', db_path)
"

# 4. Offline extraction of bundled Linux llama-server binary (if present in linux_deploy/)
echo "[4/7] Checking for bundled offline Linux llama-server archive..."
mkdir -p "${PROJECT_DIR}/models/bin"
LLAMA_TAR="${PROJECT_DIR}/linux_deploy/llama-server-linux-x64.tar.gz"
LLAMA_ZIP="${PROJECT_DIR}/linux_deploy/llama-server-linux-x64.zip"
if [ -f "${LLAMA_TAR}" ] || [ -f "${LLAMA_ZIP}" ]; then
    EXTRACT_TMP="$(mktemp -d)"
    if [ -f "${LLAMA_TAR}" ]; then
        tar -xzf "${LLAMA_TAR}" -C "${EXTRACT_TMP}"
    else
        unzip -qo "${LLAMA_ZIP}" -d "${EXTRACT_TMP}"
    fi
    LLAMA_BIN_SRC="$(find "${EXTRACT_TMP}" -type f -name 'llama-server' | head -n 1 || true)"
    if [ -n "${LLAMA_BIN_SRC}" ]; then
        cp -f "${LLAMA_BIN_SRC}" "${PROJECT_DIR}/models/bin/llama-server"
        chmod +x "${PROJECT_DIR}/models/bin/llama-server"
        find "${EXTRACT_TMP}" -type f -name '*.so*' -exec cp -f {} "${PROJECT_DIR}/models/bin/" \;
        echo "Extracted offline llama-server + shared libraries into ${PROJECT_DIR}/models/bin/"
    else
        echo "Warning: llama-server executable not found inside archive."
    fi
    rm -rf "${EXTRACT_TMP}"
else
    echo "No bundled llama-server-linux-x64 archive found (deterministic offline SQL fallback active)."
fi

# 5. Create Desktop shortcut for normal XFCE use (NO forced autostart for admin/current user)
echo "[5/7] Creating Yellappa Bar Desktop launcher (no forced admin autostart)..."
mkdir -p "${USER_HOME}/Desktop"
rm -f "${USER_HOME}/.config/autostart/brew.desktop" "${USER_HOME}/.config/autostart/yellappa-bar.desktop"

DESKTOP_CONTENT="[Desktop Entry]
Type=Application
Name=Yellappa Bar
Comment=Offline Bar Inventory, Counter Billing & Ledger
Exec=${VENV_DIR}/bin/python ${PROJECT_DIR}/main.py
Path=${PROJECT_DIR}
Icon=${LOGO_PNG}
Terminal=false
Categories=Office;Finance;
StartupNotify=true
"

printf '%s' "${DESKTOP_CONTENT}" > "${USER_HOME}/Desktop/YellappaBar.desktop"
chmod +x "${USER_HOME}/Desktop/YellappaBar.desktop"

# 6. Install idempotent nightly 11:55 PM SQLite backup + optional USB sync cron job
echo "[6/7] Configuring nightly 11:55 PM offline backup cron job..."
BACKUP_SCRIPT="${PROJECT_DIR}/linux_deploy/nightly_backup.sh"
cat > "${BACKUP_SCRIPT}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd "${PROJECT_DIR}"
BACKUP_FILE="\$("${VENV_DIR}/bin/python" -c "from core.db import backup_db; print(backup_db())")"
MEDIA_ROOT="/media/${CURRENT_USER}"
if [ -d "\${MEDIA_ROOT}" ]; then
    for USB_DIR in "\${MEDIA_ROOT}"/*; do
        if [ -d "\${USB_DIR}" ] && [ -w "\${USB_DIR}" ]; then
            mkdir -p "\${USB_DIR}/YellappaBar_Backups"
            cp -f "\${BACKUP_FILE}" "\${USB_DIR}/YellappaBar_Backups/"
        fi
    done
fi
EOF
chmod +x "${BACKUP_SCRIPT}"

CRON_MARKER="# YELLAPPA_BAR_NIGHTLY_BACKUP"
CRON_LINE="55 23 * * * ${BACKUP_SCRIPT} >/dev/null 2>&1 ${CRON_MARKER}"
EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
FILTERED_CRON="$(printf '%s\n' "${EXISTING_CRON}" | grep -v "${CRON_MARKER}" | grep -v "# BREW_V2_NIGHTLY_BACKUP" || true)"
(
    if [ -n "${FILTERED_CRON}" ]; then
        printf '%s\n' "${FILTERED_CRON}"
    fi
    printf '%s\n' "${CRON_LINE}"
) | crontab -

# 7. Optional Two-User OS Lockdown Mode (--lockdown):
#    - bar_counter -> dedicated minimal openbox kiosk session (no XFCE panel/desktop/files) launching main.py --kiosk
#    - bar_admin   -> normal XFCE desktop with Yellappa Bar shortcut and ZERO autostart
if [ "${LOCKDOWN_MODE}" -eq 1 ]; then
    echo "[7/7] Applying two-user OS lockdown & per-user kiosk login (bar_counter / bar_admin)..."

    # Ensure bar_admin (owner) and bar_counter (restricted counter terminal) OS users exist
    if ! id -u bar_admin >/dev/null 2>&1; then
        sudo useradd -m -s /bin/bash -G sudo,dialout bar_admin
    else
        sudo usermod -aG dialout bar_admin
    fi

    if ! id -u bar_counter >/dev/null 2>&1; then
        sudo useradd -m -s /bin/bash -G dialout bar_counter
    else
        # Grant dialout group so dual USB-COM scanners (/dev/ttyACM*, /dev/ttyUSB*) work without root
        sudo usermod -aG dialout bar_counter
    fi

    # Lock sensitive exports and backups strictly to bar_admin (chmod 700)
    mkdir -p "${PROJECT_DIR}/data/exports" "${PROJECT_DIR}/data/backups"
    sudo chown -R bar_admin:bar_admin "${PROJECT_DIR}/data/exports" "${PROJECT_DIR}/data/backups"
    sudo chmod 700 "${PROJECT_DIR}/data/exports" "${PROJECT_DIR}/data/backups"

    # Install Polkit rule blocking USB mass-storage mounting for bar_counter
    sudo mkdir -p /etc/polkit-1/rules.d
    sudo tee /etc/polkit-1/rules.d/50-brew-block-usb-mount.rules >/dev/null <<'EOF'
// Yellappa Bar OS Lockdown: block USB mass-storage mounting for restricted bar_counter user
polkit.addRule(function(action, subject) {
    if ((action.id == "org.freedesktop.udisks2.filesystem-mount" ||
         action.id == "org.freedesktop.udisks2.filesystem-mount-system" ||
         action.id == "org.freedesktop.udisks2.filesystem-mount-other-seat") &&
        subject.user == "bar_counter") {
        return polkit.Result.NO;
    }
});
EOF
    sudo chmod 644 /etc/polkit-1/rules.d/50-brew-block-usb-mount.rules

    # Create dedicated minimal openbox kiosk session script for bar_counter
    sudo tee /usr/local/bin/yellappa-kiosk-session.sh >/dev/null <<EOF
#!/usr/bin/env bash
set -euo pipefail
openbox &
OPENBOX_PID=\$!
cd "${PROJECT_DIR}"
"${VENV_DIR}/bin/python" "${PROJECT_DIR}/main.py" --kiosk || true
kill "\${OPENBOX_PID}" 2>/dev/null || true
EOF
    sudo chmod 755 /usr/local/bin/yellappa-kiosk-session.sh

    # Register LightDM XSession entry for Yellappa Bar Kiosk
    sudo mkdir -p /usr/share/xsessions
    sudo tee /usr/share/xsessions/yellappa-kiosk.desktop >/dev/null <<'EOF'
[Desktop Entry]
Name=Yellappa Bar Kiosk
Comment=Dedicated fullscreen counter billing session (no desktop panel or file manager)
Exec=/usr/local/bin/yellappa-kiosk-session.sh
Type=Application
EOF
    sudo chmod 644 /usr/share/xsessions/yellappa-kiosk.desktop

    # Pin bar_counter exclusively to yellappa-kiosk in AccountsService (and remove any XFCE autostart)
    sudo mkdir -p /var/lib/AccountsService/users
    sudo tee /var/lib/AccountsService/users/bar_counter >/dev/null <<'EOF'
[User]
XSession=yellappa-kiosk
SystemAccount=false
EOF
    sudo chmod 644 /var/lib/AccountsService/users/bar_counter
    sudo rm -rf /home/bar_counter/.config/autostart/*.desktop 2>/dev/null || true

    # Keep bar_admin on normal XFCE desktop with Desktop icon ONLY (ZERO autostart)
    sudo tee /var/lib/AccountsService/users/bar_admin >/dev/null <<'EOF'
[User]
XSession=xfce
SystemAccount=false
EOF
    sudo chmod 644 /var/lib/AccountsService/users/bar_admin
    sudo rm -f /home/bar_admin/.config/autostart/brew.desktop /home/bar_admin/.config/autostart/yellappa-bar.desktop 2>/dev/null || true
    sudo mkdir -p /home/bar_admin/Desktop
    printf '%s' "${DESKTOP_CONTENT}" | sudo tee /home/bar_admin/Desktop/YellappaBar.desktop >/dev/null
    sudo chown bar_admin:bar_admin /home/bar_admin/Desktop/YellappaBar.desktop
    sudo chmod +x /home/bar_admin/Desktop/YellappaBar.desktop

    echo "OS Lockdown applied: bar_counter boots into Yellappa Bar Kiosk; bar_admin boots into normal XFCE desktop."
else
    echo "[7/7] Standard mode complete (run with --lockdown for bar_counter kiosk + bar_admin XFCE hardening)."
fi

echo "=== Yellappa Bar Setup Complete ==="
echo "Launch from Desktop icon 'Yellappa Bar' or run:"
echo "  ${VENV_DIR}/bin/python ${PROJECT_DIR}/main.py"
