"""Comprehensive Phase 3 test suite for BREW v2 (Local AI lifecycle, SQL guard, BarCopilot, NL shortage patcher)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import time
from typing import Any

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from core.ai_copilot import (
    BarCopilot,
    UnsafeSQLError,
    execute_read_only_sql,
    parse_shortage_instruction,
    validate_read_only_sql,
)
from core.auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_CASHIER_PASSWORD,
    DEFAULT_CASHIER_USERNAME,
    authenticate,
    ensure_default_users,
)
from core.db import atomic_transaction, get_connection, init_db
from core.inventory_engine import add_sku, add_stock, record_sale, set_price
from core.ksbcl_parser import apply_shortage_patches, stage_ksbcl_invoice
from core.ledger_engine import add_consumable, adjust_consumable
from core.local_ai import (
    LlamaServerManager,
    LocalAIUnavailableError,
    find_gguf_model,
    find_llama_binary,
)
from core.paths import ENV_DATA_DIR, get_models_dir


def _generate_ksbcl_pdf(pdf_path: Path, invoice_no: str = "KSBCL/2026/007701") -> Path:
    styles = getSampleStyleSheet()
    story = [
        Paragraph("<b>KARNATAKA STATE BEVERAGES CORPORATION LIMITED (KSBCL)</b>", styles["Title"]),
        Paragraph(
            f"Invoice No: {invoice_no} &nbsp;&nbsp; Invoice Date: 20-11-2026<br/>"
            "Permit No: TP-KA-771200",
            styles["Normal"],
        ),
        Spacer(1, 6),
    ]
    table_data = [
        ["Sl", "Item Description", "BPC", "CBs", "Btls", "Rate/Case", "Amount"],
        ["1", "Royal Stag Deluxe Whisky 750ML(0866)", "12", "10", "0", "6,240.00", "62,400.00"],
        ["2", "Kingfisher Strong Beer 650ML(1102)", "12", "8", "0", "1,950.00", "15,600.00"],
    ]
    tbl = Table(
        table_data,
        colWidths=[10 * mm, 76 * mm, 14 * mm, 16 * mm, 16 * mm, 26 * mm, 28 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 6))
    story.append(Paragraph("TCS @ 1%: Rs. 780.00<br/>Net Invoice Value: Rs. 78,780.00", styles["Normal"]))
    SimpleDocTemplate(str(pdf_path), pagesize=A4).build(story)
    return pdf_path


@pytest.fixture()
def phase3_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated DB populated with multi-brand, multi-hour sales and consumables."""
    data_root = tmp_path / "brew_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))
    db_file = init_db()
    conn = get_connection(db_file)
    try:
        ensure_default_users(conn)
        admin = authenticate(conn, DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD)
        cashier = authenticate(conn, DEFAULT_CASHIER_USERNAME, DEFAULT_CASHIER_PASSWORD)
        assert admin is not None and cashier is not None

        rs_id = add_sku(conn, admin, brand_name="Royal Stag Deluxe Whisky", size_ml=750, category="Whisky", ksbcl_code="0866")
        kf_id = add_sku(conn, admin, brand_name="Kingfisher Strong Beer", size_ml=650, category="Beer", ksbcl_code="1102")
        om_id = add_sku(conn, admin, brand_name="Old Monk Rum", size_ml=750, category="Rum", ksbcl_code="0911")

        add_stock(conn, admin, rs_id, cases=5, loose_bottles=0)
        add_stock(conn, admin, kf_id, cases=4, loose_bottles=0)
        add_stock(conn, admin, om_id, cases=3, loose_bottles=0)

        set_price(conn, admin, rs_id, pour_ml=180, selling_price=300.0)
        set_price(conn, admin, kf_id, pour_ml=650, selling_price=220.0)
        set_price(conn, admin, om_id, pour_ml=180, selling_price=240.0)

        # Afternoon sale (14:00) — Old Monk ₹240 (cash)
        s_om = record_sale(conn, cashier, om_id, pour_ml=180, quantity=1, payment_mode="cash")
        # Peak 8 PM (20:00) sales — Royal Stag ₹1,800 (upi) + Kingfisher ₹660 (cash) = ₹2,460
        s_rs1 = record_sale(conn, cashier, rs_id, pour_ml=180, quantity=6, payment_mode="upi")
        s_kf1 = record_sale(conn, cashier, kf_id, pour_ml=650, quantity=3, payment_mode="cash")
        # 9 PM (21:00) sale — Royal Stag ₹900 (card)
        s_rs2 = record_sale(conn, cashier, rs_id, pour_ml=180, quantity=3, payment_mode="card")

        # Set deterministic timestamps across distinct hours so heatmap peaks at 20:00 (8 PM)
        with atomic_transaction(conn):
            conn.execute("UPDATE sales SET sold_at = '2026-11-15T14:15:00.000000Z' WHERE id = ?;", (s_om["sale_id"],))
            conn.execute("UPDATE sales SET sold_at = '2026-11-15T20:10:00.000000Z' WHERE id = ?;", (s_rs1["sale_id"],))
            conn.execute("UPDATE sales SET sold_at = '2026-11-15T20:45:00.000000Z' WHERE id = ?;", (s_kf1["sale_id"],))
            conn.execute("UPDATE sales SET sold_at = '2026-11-15T21:20:00.000000Z' WHERE id = ?;", (s_rs2["sale_id"],))

        # Consumable: Mineral Water 1L -> 50 initial - 12 sold = 38 remaining
        water_id = add_consumable(conn, admin, name="Mineral Water 1L", unit="bottles", initial_qty=50, unit_price=20.0)
        adjust_consumable(conn, cashier, water_id, qty_delta=-12, reason="Counter water sales", amount=240.0)

        yield conn, admin, cashier, db_file, tmp_path
    finally:
        conn.close()


def test_1_sql_guard_security_and_os_readonly_enforcement(phase3_db) -> None:
    """Scenario 1: Strict SELECT/WITH validation, fence stripping, dangerous SQL rejection, OS ?mode=ro."""
    _conn, _admin, _cashier, db_file, _tmp_path = phase3_db

    # Valid queries (including fenced markdown and single trailing semicolon)
    fenced_select = "```sql\nSELECT brand_name, sealed_bottles FROM skus ORDER BY id;\n```"
    assert validate_read_only_sql(fenced_select) == "SELECT brand_name, sealed_bottles FROM skus ORDER BY id"

    cte_query = (
        "WITH top_brands AS (SELECT brand_name, total_revenue FROM v_monthly_brand_sales) "
        "SELECT * FROM top_brands ORDER BY total_revenue DESC;"
    )
    assert validate_read_only_sql(cte_query).startswith("WITH top_brands")

    # Unsafe queries MUST raise UnsafeSQLError
    unsafe_samples = [
        "",
        "   ",
        "DROP TABLE skus",
        "DELETE FROM sales WHERE id = 1",
        "UPDATE skus SET sealed_bottles = 0",
        "INSERT INTO skus (brand_name, size_ml, category, bottles_per_case) VALUES ('x', 750, 'Whisky', 12)",
        "PRAGMA table_info(skus)",
        "ATTACH DATABASE 'evil.db' AS evil",
        "SELECT * FROM skus -- bypass comment",
        "SELECT * FROM skus /* block comment */",
        "SELECT 1; DROP TABLE skus;",
        "WITH x AS (SELECT 1) DELETE FROM sales",
    ]
    for bad_sql in unsafe_samples:
        with pytest.raises(UnsafeSQLError):
            validate_read_only_sql(bad_sql)

    # execute_read_only_sql returns exact rows and respects max_rows cap
    result = execute_read_only_sql(db_file, "SELECT brand_name FROM skus ORDER BY brand_name ASC", max_rows=2)
    assert result["columns"] == ["brand_name"]
    assert result["row_count"] == 2

    # Direct OS-level read-only URI refuses mutation even if validate_read_only_sql were bypassed
    ro_uri = f"file:{db_file.resolve().as_posix()}?mode=ro"
    with closing(sqlite3.connect(ro_uri, uri=True)) as ro_conn:
        ro_conn.execute("PRAGMA query_only = ON;")
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM sales;")


def test_2_bar_copilot_mocked_llm_text_to_sql_and_self_correction(phase3_db) -> None:
    """Scenario 2: End-to-end Text-to-SQL with mocked LLM + 1-retry syntax self-correction."""
    _conn, _admin, _cashier, db_file, _tmp_path = phase3_db

    # Part A: Clean first-try LLM SQL -> exact DB execution -> LLM formatted answer
    class _MockLLMHappy(LlamaServerManager):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[list[dict[str, str]]] = []

        def chat_completion(
            self,
            messages: list[dict[str, str]],
            temperature: float = 0.1,
            max_tokens: int = 512,
            json_mode: bool = False,
        ) -> str:
            self.calls.append(messages)
            if len(self.calls) == 1:
                return (
                    "```sql\n"
                    "SELECT brand_name, ROUND(SUM(total_revenue), 2) AS total_revenue "
                    "FROM v_monthly_brand_sales "
                    "GROUP BY brand_name ORDER BY total_revenue DESC;\n"
                    "```"
                )
            return (
                "Royal Stag Deluxe Whisky leads monthly sales with ₹2,700.00 in revenue.\n"
                "Recommendations:\n"
                "- Reorder Royal Stag Deluxe Whisky before weekend peak hours.\n"
                "- Promote Kingfisher Strong Beer during the 8 PM rush."
            )

    happy_llm = _MockLLMHappy()
    copilot = BarCopilot(llm_manager=happy_llm, db_path=db_file)
    res = copilot.ask("Which brand leads monthly revenue?")

    assert res["mode"] == "llm"
    assert "v_monthly_brand_sales" in (res["sql"] or "")
    assert res["data"]["rows"][0]["brand_name"] == "Royal Stag Deluxe Whisky"
    assert res["data"]["rows"][0]["total_revenue"] == 2700.0
    assert "₹2,700.00" in res["answer"]
    assert len(res["recommendations"]) == 2
    assert len(happy_llm.calls) == 2

    # Part B: 1-retry SQL self-correction when first LLM SQL contains a column typo
    class _MockLLMRetry(LlamaServerManager):
        def __init__(self) -> None:
            super().__init__()
            self.step = 0
            self.error_feedback = ""

        def chat_completion(
            self,
            messages: list[dict[str, str]],
            temperature: float = 0.1,
            max_tokens: int = 512,
            json_mode: bool = False,
        ) -> str:
            self.step += 1
            if self.step == 1:
                return "SELECT brand_nam, total_revenue FROM v_monthly_brand_sales ORDER BY total_revenue DESC"
            if self.step == 2:
                self.error_feedback = messages[-1]["content"]
                return "SELECT brand_name, total_revenue FROM v_monthly_brand_sales ORDER BY total_revenue DESC"
            return "Royal Stag Deluxe Whisky has ₹2,700.00 in sales.\nRecommendations:\n- Keep 5+ cases in stock."

    retry_llm = _MockLLMRetry()
    copilot_retry = BarCopilot(llm_manager=retry_llm, db_path=db_file)
    retry_res = copilot_retry.ask("Top brand by revenue?")

    assert retry_res["mode"] == "llm"
    assert retry_llm.step == 3
    assert "no such column: brand_nam" in retry_llm.error_feedback.lower()
    assert retry_res["data"]["rows"][0]["brand_name"] == "Royal Stag Deluxe Whisky"
    assert retry_res["data"]["rows"][0]["total_revenue"] == 2700.0


def test_3_bar_copilot_offline_deterministic_fallback(phase3_db) -> None:
    """Scenario 3: Deterministic fallback answers brand, peak hour, and water questions offline."""
    _conn, _admin, _cashier, db_file, _tmp_path = phase3_db

    class _UnavailableLLM(LlamaServerManager):
        def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
            raise LocalAIUnavailableError("No GGUF model installed")

    copilot = BarCopilot(llm_manager=_UnavailableLLM(), db_path=db_file)

    # 1. Highest sales brand -> Royal Stag Deluxe Whisky (₹2,700.00)
    r_brand = copilot.ask("which brand has the highest sales?")
    assert r_brand["mode"] == "fallback"
    assert "Royal Stag Deluxe Whisky" in r_brand["answer"]
    assert "2,700.00" in r_brand["answer"]
    assert r_brand["data"]["rows"][0]["brand_name"] == "Royal Stag Deluxe Whisky"

    # 2. Highest sales hour -> 8:00 PM / 20:00 (₹2,460.00)
    r_hour = copilot.ask("which hour has the highest sales?")
    assert r_hour["mode"] == "fallback"
    assert r_hour["data"]["rows"][0]["hour_of_day"] == 20
    assert r_hour["data"]["rows"][0]["total_revenue"] == 2460.0
    assert "8:00 PM" in r_hour["answer"]

    # 3. Remaining water balance -> Mineral Water 1L: 38 bottles
    r_water = copilot.ask("what is our remaining water balance?")
    assert r_water["mode"] == "fallback"
    assert "Mineral Water 1L" in r_water["answer"]
    assert "38 bottles" in r_water["answer"]
    assert r_water["data"]["rows"][0]["current_qty"] == 38


def test_4_nl_shortage_patcher_llm_and_fallback_with_phase2_integration(phase3_db) -> None:
    """Scenario 4: NL shortage instruction -> both mocked LLM and fallback -> Phase 2 apply_shortage_patches."""
    conn, admin, _cashier, _db_file, tmp_path = phase3_db
    instruction = "1 case of Royal Stag 750ml didn't come and 2 bottles of Kingfisher 650ml broke"

    # --- Subtest A: Mocked LLM mode -> Phase 2 apply_shortage_patches ---
    pdf_a = _generate_ksbcl_pdf(tmp_path / "ksbcl_nl_llm.pdf", invoice_no="KSBCL/2026/007701")
    staged_a = stage_ksbcl_invoice(conn, admin, pdf_a)
    rs_item_a = staged_a["items"][0]
    kf_item_a = staged_a["items"][1]

    class _MockShortageLLM(LlamaServerManager):
        def chat_completion(self, messages, temperature=0.1, max_tokens=512, json_mode=False) -> str:
            return json.dumps(
                {
                    "patches": [
                        {
                            "invoice_item_id": rs_item_a["id"],
                            "missing_cases": 1,
                            "missing_loose_bottles": 0,
                            "shortage_status": "pending_delivery",
                        },
                        {
                            "invoice_item_id": kf_item_a["id"],
                            "missing_cases": 0,
                            "missing_loose_bottles": 2,
                            "shortage_status": "written_off",
                        },
                    ]
                }
            )

    parsed_llm = parse_shortage_instruction(
        instruction,
        staged_a["items"],
        llm_manager=_MockShortageLLM(),
    )
    assert parsed_llm["mode"] == "llm"
    assert parsed_llm["warnings"] == []
    assert len(parsed_llm["patches"]) == 2

    applied_a = apply_shortage_patches(conn, admin, staged_a["id"], parsed_llm["patches"])
    assert applied_a["items"][0]["shortage_bottles"] == 12
    assert applied_a["items"][0]["shortage_status"] == "pending_delivery"
    assert applied_a["items"][1]["shortage_bottles"] == 2
    assert applied_a["items"][1]["shortage_status"] == "written_off"

    # --- Subtest B: Deterministic fallback mode -> Phase 2 apply_shortage_patches ---
    pdf_b = _generate_ksbcl_pdf(tmp_path / "ksbcl_nl_fb.pdf", invoice_no="KSBCL/2026/007702")
    staged_b = stage_ksbcl_invoice(conn, admin, pdf_b)

    parsed_fb = parse_shortage_instruction(instruction, staged_b["items"], llm_manager=None)
    assert parsed_fb["mode"] == "fallback"
    assert parsed_fb["warnings"] == []
    assert len(parsed_fb["patches"]) == 2

    applied_b = apply_shortage_patches(conn, admin, staged_b["id"], parsed_fb["patches"])
    assert applied_b["items"][0]["shortage_bottles"] == 12
    assert applied_b["items"][0]["shortage_status"] == "pending_delivery"
    assert applied_b["items"][1]["shortage_bottles"] == 2
    assert applied_b["items"][1]["shortage_status"] == "written_off"


def test_5_llama_server_on_demand_lifecycle_loopback_and_idle_autokill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 5: Loopback-only guard, on-demand spawn with 4GB flags, and idle auto-termination."""
    data_root = tmp_path / "brew_ai_data"
    monkeypatch.setenv(ENV_DATA_DIR, str(data_root))

    # 1. Reject any non-loopback host strictly
    for bad_host in ("0.0.0.0", "192.168.1.5", "example.com", "localhost"):
        with pytest.raises(ValueError):
            LlamaServerManager(host=bad_host)

    # 2. Verify model preference (qwen 1.5b/1.7b preferred) & binary discovery in models/bin/
    models_dir = get_models_dir()
    (models_dir / "other-small.gguf").write_bytes(b"GGUF")
    preferred_model = models_dir / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    preferred_model.write_bytes(b"GGUF")
    assert find_gguf_model(models_dir) == preferred_model.resolve()

    bin_dir = models_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bin_name = "llama-server.exe" if platform.system().lower().startswith("win") else "llama-server"
    fake_bin = bin_dir / bin_name
    fake_bin.write_bytes(b"binary")
    assert find_llama_binary() == fake_bin.resolve()

    # 3. Mock subprocess.Popen and health endpoint — no real process or port opened
    spawned: list[dict[str, Any]] = []

    class _FakeProcess:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.cmd = cmd
            self.kwargs = kwargs
            self.terminated = False
            self.killed = False
            self._returncode: int | None = None
            spawned.append({"proc": self, "cmd": cmd})

        def poll(self) -> int | None:
            return self._returncode

        def terminate(self) -> None:
            self.terminated = True
            self._returncode = 0

        def kill(self) -> None:
            self.killed = True
            self._returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return self._returncode if self._returncode is not None else 0

    monkeypatch.setattr(subprocess, "Popen", _FakeProcess)

    manager = LlamaServerManager(
        idle_timeout_sec=0.15,
        poll_interval_sec=0.03,
        binary_path=fake_bin,
        model_path=preferred_model,
    )
    monkeypatch.setattr(manager, "_check_health", lambda timeout=1.0: True)

    # Does NOT start on __init__
    assert spawned == []
    status_before = manager.get_status()
    assert status_before["binary_found"] is True
    assert status_before["model_found"] is True
    assert status_before["model_name"] == preferred_model.name
    assert status_before["is_running"] is False
    assert status_before["idle_seconds"] is None

    # Starts on demand via ensure_running() with exact 4 GB CPU flags
    assert manager.ensure_running() is True
    assert len(spawned) == 1
    cmd = spawned[0]["cmd"]
    assert "--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert "--port" in cmd and cmd[cmd.index("--port") + 1] == "8081"
    assert "--ctx-size" in cmd and cmd[cmd.index("--ctx-size") + 1] == "2048"
    assert "--n-gpu-layers" in cmd and cmd[cmd.index("--n-gpu-layers") + 1] == "0"
    assert "--batch-size" in cmd and cmd[cmd.index("--batch-size") + 1] == "256"
    assert manager.get_status()["is_running"] is True

    # Watchdog automatically terminates the idle process after idle_timeout_sec (0.15s)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and manager.get_status()["is_running"]:
        time.sleep(0.03)

    proc: _FakeProcess = spawned[0]["proc"]
    assert proc.terminated is True
    assert manager.get_status()["is_running"] is False
    manager.stop()
