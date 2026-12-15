"""Phase 6 Portwell Editorial UI Redesign test suite (headless offscreen PyQt5 + exclusion audit)."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt5.QtWidgets import QApplication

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
from ui.components import AiPromptTile, BrandEmblemWidget, KpiCard, PaymentGaugeWidget, StatusPillLabel
from ui.main_window import MainWindow
from ui.styles import APP_STYLESHEET, PALETTE


class _MockOfflineLLM(LlamaServerManager):
    def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
        raise LocalAIUnavailableError("Fallback test mode")


def _wait_until(predicate, timeout_sec: float = 4.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    if app is not None:
        app.processEvents()
    assert predicate(), "Timed out waiting for Qt state."


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app.setStyleSheet(APP_STYLESHEET)
    yield app


@pytest.fixture()
def p6_ctx(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "brew_p6_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    ensure_default_users(conn)
    llm = _MockOfflineLLM()
    win = MainWindow(conn=conn, db_path=db_file, llm_manager=llm)
    try:
        yield win, conn, db_file, llm
    finally:
        win.close()
        qapp.processEvents()
        conn.close()


def test_1_portwell_custom_widgets_instantiate_update_and_render(qapp) -> None:
    """Scenario 1: KpiCard, PaymentGaugeWidget, StatusPillLabel, AiPromptTile, BrandEmblemWidget render non-empty pixmaps."""
    # KpiCard (hero + standard + alert)
    hero_card = KpiCard("Monthly Revenue", "₹12,500.00", "Nov 2026", hero=True)
    hero_card.resize(260, 96)
    hero_card.set_values("₹18,400.00", "22 active bills")
    assert hero_card.value_label.text() == "₹18,400.00"
    pix_kpi = hero_card.grab()
    assert not pix_kpi.isNull() and pix_kpi.width() > 0 and pix_kpi.height() > 0

    std_card = KpiCard("Alerts", "0 Alerts", "Clear", alert=False)
    std_card.set_values("2 Alerts", "1 void • 1 shortage", alert=True)
    assert std_card.value_label.text() == "2 Alerts"

    # PaymentGaugeWidget
    gauge = PaymentGaugeWidget()
    gauge.resize(280, 190)
    gauge.set_breakdown(cash=1500.0, upi=3000.0, card=500.0, credit=200.0)
    assert gauge.get_breakdown()["upi"] == 3000.0
    pix_gauge = gauge.grab()
    assert not pix_gauge.isNull() and pix_gauge.width() > 0 and pix_gauge.height() > 0

    # StatusPillLabel
    pill = StatusPillLabel("ACTIVE", variant="success")
    pill.resize(110, 28)
    pill.set_variant("danger", "VOIDED")
    assert pill.text() == "VOIDED"
    pix_pill = pill.grab()
    assert not pix_pill.isNull() and pix_pill.width() > 0 and pix_pill.height() > 0

    # AiPromptTile
    received: list[str] = []
    tile = AiPromptTile("Top Brands", "Highest-selling SKUs", "Which brand has the highest sales?", "#A83224")
    tile.resize(240, 72)
    tile.clicked.connect(received.append)
    tile.trigger()
    assert received == ["Which brand has the highest sales?"]
    pix_tile = tile.grab()
    assert not pix_tile.isNull() and pix_tile.width() > 0 and pix_tile.height() > 0

    # BrandEmblemWidget
    emblem = BrandEmblemWidget(size=44, dark_bg=True)
    pix_emblem = emblem.grab()
    assert not pix_emblem.isNull() and pix_emblem.width() == 44 and pix_emblem.height() == 44


def test_2_main_window_1366x768_fit_portwell_palette_and_rbac_navigation(p6_ctx) -> None:
    """Scenario 2: Fits 1366x768, applies Portwell palette tokens, and navigates cleanly for Admin & Cashier."""
    win, _conn, _db_file, _llm = p6_ctx

    # Fits cleanly inside 1280x720 / 1366x768
    assert win.minimumSize().width() <= 1280
    assert win.minimumSize().height() <= 720
    assert win.width() <= 1366 and win.height() <= 768

    # Locked Portwell palette tokens present in APP_STYLESHEET
    for token in ("#E3DDD1", "#ECE7DC", "#F5F2EA", "#2B3B4E", "#16355D", "#A83224", "#586332"):
        assert token in APP_STYLESHEET
    assert PALETTE["canvas"] == "#E3DDD1"
    assert PALETTE["navy"] == "#16355D"
    assert PALETTE["terracotta"] == "#A83224"
    assert PALETTE["olive"] == "#586332"

    # Admin navigation updates editorial top header title cleanly
    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.page_title_label is not None
    assert win.page_title_label.text() == "COUNTER BILLING"

    assert win.select_tab("inventory") is True
    assert win.page_title_label.text() == "STOCK & KSBCL"
    assert win.select_tab("ledger") is True
    assert win.page_title_label.text() == "LEDGER & STATEMENTS"
    assert win.select_tab("analytics") is True
    assert win.page_title_label.text() == "OVERVIEW & AI"

    # Cashier navigation excludes Analytics & AI
    win.logout()
    win.login_widget.username_input.setText(DEFAULT_CASHIER_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_CASHIER_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert "analytics" not in win.nav_buttons
    assert win.select_tab("billing") is True
    assert win.select_tab("inventory") is True
    assert win.select_tab("ledger") is True


def test_3_analytics_ai_tab_kpis_payment_gauge_and_prompt_tile_query(p6_ctx) -> None:
    """Scenario 3: AnalyticsAITab populates all 4 KPI cards, updates PaymentGaugeWidget, and runs AiPromptTile query."""
    win, conn, _db_file, _llm = p6_ctx
    admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
    assert admin is not None

    sku1 = add_sku(conn, admin, brand_name="Blenders Pride", size_ml=750, category="Whisky")
    sku2 = add_sku(conn, admin, brand_name="Kingfisher Strong", size_ml=650, category="Beer")
    add_stock(conn, admin, sku1, cases=2, loose_bottles=0)
    add_stock(conn, admin, sku2, cases=1, loose_bottles=0)
    set_price(conn, admin, sku1, pour_ml=180, selling_price=350.0)
    set_price(conn, admin, sku2, pour_ml=650, selling_price=220.0)

    record_sale(conn, admin, sku1, pour_ml=180, quantity=2, payment_mode="upi")   # ₹700
    record_sale(conn, admin, sku2, pour_ml=650, quantity=2, payment_mode="cash")  # ₹440

    win.login_widget.username_input.setText(DEFAULT_ADMIN_USERNAME)
    win.login_widget.password_input.setText(DEFAULT_ADMIN_PASSWORD)
    assert win.login_widget.attempt_login() is not None
    assert win.analytics_tab is not None

    win.analytics_tab.refresh_charts()

    # Verify all 4 KPI cards populated accurately
    assert "1,140.00" in win.analytics_tab.kpi_monthly_revenue.value_label.text()
    assert "1,140.00" in win.analytics_tab.kpi_today_sales.value_label.text()
    assert "Cases" in win.analytics_tab.kpi_total_stock.value_label.text()
    assert "0 Alerts" in win.analytics_tab.kpi_alerts.value_label.text()

    # Verify PaymentGaugeWidget reflects exact Cash + UPI split
    gauge_data = win.analytics_tab.payment_gauge.get_breakdown()
    assert gauge_data["upi"] == 700.0
    assert gauge_data["cash"] == 440.0

    # Trigger 2nd AiPromptTile ("Top Brands") -> Blenders Pride returned via QThread
    results: list[dict] = []
    win.analytics_tab.query_completed.connect(results.append)
    assert len(win.analytics_tab.prompt_tiles) == 4
    win.analytics_tab.prompt_tiles[1].trigger()
    _wait_until(lambda: len(results) == 1)

    assert results[0]["mode"] == "fallback"
    assert "Blenders Pride" in results[0]["answer"]
    assert "Blenders Pride" in win.analytics_tab.chat_display.toPlainText()


def test_4_strict_ui_exclusions_and_airgap_audit() -> None:
    """Scenario 4: Assert zero forbidden badges, effects, external fonts, or network/web imports in ui/ & main.py."""
    root = get_project_root()
    ui_files = [*sorted((root / "ui").glob("*.py")), root / "main.py"]
    assert len(ui_files) >= 10

    forbidden_raw_lower = (
        "qgraphicsdropshadoweffect",
        "background.gif",
        "http://fonts.googleapis",
        "https://fonts.googleapis",
        "0.0.0.0",
        "import flask",
        "import fastapi",
        "import requests",
        "cloudflare",
        "ngrok",
    )
    forbidden_imports = {"flask", "fastapi", "requests"}

    for py_file in ui_files:
        src = py_file.read_text(encoding="utf-8")
        assert "100% OFFLINE" not in src, f"Forbidden badge '100% OFFLINE' found in {py_file}"
        lower_src = src.lower()
        for bad in forbidden_raw_lower:
            assert bad not in lower_src, f"Forbidden token {bad!r} found in {py_file}"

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
                    assert alias.name.split(".")[0].lower() not in forbidden_imports
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() not in forbidden_imports
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                assert "100% offline" not in node.value.lower(), (
                    f"Forbidden runtime UI text '100% offline' found in {py_file}: {node.value!r}"
                )
