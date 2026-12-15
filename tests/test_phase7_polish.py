"""Phase 7 Polish test suite: zero-overlap geometry, Bottle & Glass logo, Yellappa Bar rebrand & Linux kiosk."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pdfplumber
import pytest
from PyQt5.QtCore import QPoint, QRect
from PyQt5.QtWidgets import QApplication, QLabel

from core.ai_copilot import BarCopilot, SCHEMA_PROMPT
from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    authenticate,
    ensure_default_users,
)
from core.db import get_connection, init_db
from core.inventory_engine import add_sku, add_stock, record_sale, set_price
from core.local_ai import LlamaServerManager, LocalAIUnavailableError
from core.paths import ENV_DATA_DIR, get_project_root
from core.pdf_reports import generate_monthly_pdf
from ui.components import BottleGlassLogoWidget, create_bottle_glass_icon, save_logo_png
from ui.main_window import MainWindow
from ui.styles import APP_STYLESHEET


class _MockOfflineLLM(LlamaServerManager):
    def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
        raise LocalAIUnavailableError("Fallback test mode")


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app.setStyleSheet(APP_STYLESHEET)
    yield app


@pytest.fixture()
def p7_ctx(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "yellappa_p7_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    ensure_default_users(conn)

    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None
    sku_id = add_sku(
        conn,
        admin,
        brand_name="Royal Stag Deluxe Whisky",
        size_ml=750,
        category="Whisky",
        barcode="8901234500077",
    )
    add_stock(conn, admin, sku_id, cases=2, loose_bottles=0)
    for pour_ml, price in ((30, 80.0), (60, 150.0), (90, 210.0), (180, 380.0), (375, 720.0), (750, 1350.0)):
        set_price(conn, admin, sku_id, pour_ml=pour_ml, selling_price=price)

    llm = _MockOfflineLLM()
    win = MainWindow(db_path=db_file, llm_manager=llm)
    try:
        yield win, conn, db_file, sku_id, tmp_path
    finally:
        win.close()
        qapp.processEvents()
        conn.close()


def _mapped_rect(widget, ancestor) -> QRect:
    top_left = widget.mapTo(ancestor, QPoint(0, 0))
    return QRect(top_left, widget.size())


def test_1_zero_overlap_geometry_small_window(qapp, p7_ctx) -> None:
    """Scenario 1: Resize MainWindow to 960x640 and 1024x680; verify zero overlap in BillingTab Quick Pour."""
    win, _conn, _db_file, _sku_id, _tmp_path = p7_ctx

    win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_CASHIER_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.billing_tab is not None

    # Open cashier shift and select seeded SKU so all 6 pour buttons show prices
    assert win.billing_tab.open_cashier_shift(1500.0) is not None
    win.billing_tab.scanner_input.setText("8901234500077")
    win.billing_tab.handle_scanner_input()
    assert win.billing_tab._selected_sku is not None

    win.show()
    container = win.billing_tab.quick_pour_content

    pour_widgets = list(win.billing_tab.pour_buttons.values())
    lower_widgets = [
        win.billing_tab.qty_spin,
        win.billing_tab.payment_combo,
        win.billing_tab.customer_input,
        win.billing_tab.total_preview_label,
        win.billing_tab.record_sale_btn,
    ]
    all_checked = pour_widgets + lower_widgets

    for w_px, h_px in ((960, 640), (1024, 680)):
        win.resize(w_px, h_px)
        for _ in range(4):
            qapp.processEvents()

        rects = [(w.objectName() or w.__class__.__name__, _mapped_rect(w, container)) for w in all_checked]

        # Every control must have non-degenerate visible geometry
        for name, rect in rects:
            assert rect.width() > 0 and rect.height() > 0, (
                f"Degenerate geometry for {name} at {w_px}x{h_px}: {rect}"
            )

        # Zero pairwise overlap among all pour buttons and lower billing controls
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                n1, r1 = rects[i]
                n2, r2 = rects[j]
                assert not r1.intersects(r2), (
                    f"Widget overlap detected at {w_px}x{h_px} between {n1} ({r1}) and {n2} ({r2})"
                )


def test_2_bottle_glass_logo_rebrand_and_pdf_header(qapp, p7_ctx) -> None:
    """Scenario 2: Bottle & Glass logo renders crisply, PNG asset exists, UI & PDF rebranded to Yellappa Bar."""
    win, conn, _db_file, sku_id, tmp_path = p7_ctx
    root = get_project_root()

    # 1. Pure QPainter BottleGlassLogoWidget (light & dark variants)
    light_logo = BottleGlassLogoWidget(size=44, dark_bg=False)
    pix_light = light_logo.grab()
    assert not pix_light.isNull() and pix_light.width() == 44 and pix_light.height() == 44

    dark_logo = BottleGlassLogoWidget(size=56, dark_bg=True)
    pix_dark = dark_logo.grab()
    assert not pix_dark.isNull() and pix_dark.width() == 56 and pix_dark.height() == 56

    # 2. QIcon helper + PNG export helper + committed assets/yellappa_bar_logo.png
    icon = create_bottle_glass_icon(64)
    assert not icon.isNull()
    assert not icon.pixmap(64, 64).isNull()

    tmp_png = save_logo_png(tmp_path / "test_logo.png", size=128)
    assert tmp_png.is_file() and tmp_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    asset_png = root / "assets" / "yellappa_bar_logo.png"
    assert asset_png.is_file(), "assets/yellappa_bar_logo.png must exist"
    asset_bytes = asset_png.read_bytes()
    assert len(asset_bytes) > 500 and asset_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # 3. MainWindow title & Login screen rebranding
    assert "Yellappa Bar" in win.windowTitle()
    assert "BREW" not in win.windowTitle().upper()
    assert "YASHASWI" not in win.windowTitle().upper()

    login_texts = [lbl.text() for lbl in win.login_widget.findChildren(QLabel)]
    assert any("YELLAPPA BAR" in t.upper() for t in login_texts)
    for t in login_texts:
        assert "BREW" not in t.upper()
        assert "YASHASWI" not in t.upper()

    # Sidebar rebrand after login
    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.brand_title_label.text() == "YELLAPPA BAR"
    assert isinstance(win.brand_logo, BottleGlassLogoWidget)

    # 4. Monthly PDF statement uses Yellappa Bar header
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None
    record_sale(conn, admin, sku_id, pour_ml=180, quantity=1, payment_mode="cash")
    now = datetime.now(timezone.utc)
    pdf_path = generate_monthly_pdf(conn, now.year, now.month)
    with pdfplumber.open(str(pdf_path)) as pdf:
        extracted = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "Yellappa Bar" in extracted
    assert "Yashaswi" not in extracted


def test_3_no_forbidden_badges_rebrand_and_airgap_audit() -> None:
    """Scenario 3: Zero '100% OFFLINE', 'BREW', or 'Yashaswi' in visible UI text, and zero network/server imports."""
    root = get_project_root()
    ui_files = [*sorted((root / "ui").glob("*.py")), root / "main.py"]
    assert len(ui_files) >= 10

    forbidden_imports = {"flask", "fastapi", "requests", "urllib", "http", "socket"}
    forbidden_raw_tokens = ("100% OFFLINE", "0.0.0.0", "ngrok", "cloudflare")

    for py_file in ui_files:
        src = py_file.read_text(encoding="utf-8")
        for bad in forbidden_raw_tokens:
            assert bad not in src, f"Forbidden token {bad!r} in {py_file}"

        tree = ast.parse(src, filename=str(py_file))
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0].lower() not in forbidden_imports, (
                        f"Forbidden import {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() not in forbidden_imports, (
                    f"Forbidden import from {node.module!r} in {py_file}"
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                low = node.value.lower()
                assert "100% offline" not in low, f"Forbidden UI string in {py_file}: {node.value!r}"
                assert "brew" not in low, f"Old brand 'BREW' found in UI literal in {py_file}: {node.value!r}"
                assert "yashaswi" not in low, f"Old brand 'Yashaswi' found in UI literal in {py_file}: {node.value!r}"


def test_4_linux_per_user_kiosk_script_verification() -> None:
    """Scenario 4: Verify LF endings, bar_counter openbox kiosk, offline llama-server extract, and no bar_admin autostart."""
    root = get_project_root()
    setup_sh = root / "linux_deploy" / "setup_linux_mint.sh"
    assert setup_sh.is_file()

    raw = setup_sh.read_bytes()
    assert b"\r\n" not in raw, "setup_linux_mint.sh MUST use strict Unix LF line endings"
    text = raw.decode("utf-8")

    # Kiosk XSession + launcher for bar_counter
    assert "openbox" in text
    assert "/usr/local/bin/yellappa-kiosk-session.sh" in text
    assert "--kiosk" in text
    assert "/usr/share/xsessions/yellappa-kiosk.desktop" in text
    assert "/var/lib/AccountsService/users/bar_counter" in text
    assert "XSession=yellappa-kiosk" in text

    # Offline extraction of bundled llama-server-linux-x64.* archive
    assert "llama-server-linux-x64.tar.gz" in text
    assert "llama-server-linux-x64.zip" in text
    assert "models/bin/llama-server" in text

    # Desktop icon uses assets/yellappa_bar_logo.png
    assert "assets/yellappa_bar_logo.png" in text
    assert "YellappaBar.desktop" in text

    # bar_admin remains on normal XFCE desktop with NO forced autostart creation
    assert "/var/lib/AccountsService/users/bar_admin" in text
    assert "XSession=xfce" in text
    assert "> \"${USER_HOME}/.config/autostart/" not in text
    assert "tee /home/bar_admin/.config/autostart" not in text


def test_5_ai_copilot_zero_crash_fallback_on_repeated_bad_sql_and_rebrand(p7_ctx) -> None:
    """Scenario 5 (Phase 7.1): Bad LLM SQL twice in a row falls back cleanly without raising + Yellappa Bar prompt."""
    _win, conn, db_file, sku_id, _tmp_path = p7_ctx
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None
    record_sale(conn, admin, sku_id, pour_ml=180, quantity=3, payment_mode="upi")  # ₹1,140

    class _DoubleBadSQLLLM(LlamaServerManager):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
            self.calls += 1
            return "SELECT brand_name FROM sales ORDER BY total_amount DESC LIMIT 1"

    bad_llm = _DoubleBadSQLLLM()
    copilot = BarCopilot(llm_manager=bad_llm, db_path=db_file)
    result = copilot.ask("Which brand has the highest sales?")

    assert bad_llm.calls == 2  # initial attempt + 1 self-correction retry
    assert result["mode"] == "fallback"
    assert "Royal Stag Deluxe Whisky" in result["answer"]
    assert "1,140.00" in result["answer"]

    # Unsafe SQL also falls back cleanly instead of crashing UI
    class _UnsafeSQLLLM(LlamaServerManager):
        def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
            return "DROP TABLE sales"

    unsafe_res = BarCopilot(llm_manager=_UnsafeSQLLLM(), db_path=db_file).ask(
        "Which brand has the highest sales?"
    )
    assert unsafe_res["mode"] == "fallback"
    assert "Royal Stag Deluxe Whisky" in unsafe_res["answer"]

    # Prompt rebrand check
    assert "Yellappa Bar" in SCHEMA_PROMPT
    ai_src = (get_project_root() / "core" / "ai_copilot.py").read_text(encoding="utf-8")
    assert "Yashaswi Bar & Restaurant" not in ai_src

