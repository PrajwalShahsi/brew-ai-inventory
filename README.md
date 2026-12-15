# BREW AI Inventory

Offline desktop POS, liquor inventory management, financial ledger, and local Text-to-SQL AI analytics assistant engineered for zero-cloud-cost operation on constrained 4 GB RAM, CPU-only Linux Mint and Windows machines.

## Problem Statement

Small bars and beverage retail counters face three recurring operational problems that typical cloud SaaS POS tools fail to solve cleanly:

1. **Fractional Inventory Drift:** Tracking spirits in floating-point cases (for example, `1.37 cases`) introduces rounding errors when selling mixed 30 ml, 60 ml, 90 ml, and 180 ml pours alongside full sealed bottles.
2. **Manual Wholesale Invoice Entry:** Excise supply invoices (such as multi-column Karnataka KSBCL Indent Confirmation PDFs with wrapped decimals, stacked item codes, and short-supplied deliveries) are slow and error-prone to reconcile manually.
3. **Connectivity, Privacy, and Cost Constraints:** Counter terminals often operate on low-spec hardware without reliable internet, and owners want natural-language sales and stock analytics without recurring cloud API fees or sending financial records off-premise.

BREW AI Inventory solves these with a 100% offline Python/PyQt5 desktop application backed by SQLite in WAL mode, exact integer bottle/milliliter accounting, automated `pdfplumber` invoice ingestion, and an on-demand local `llama-server` Text-to-SQL copilot strictly bound to `127.0.0.1:8081`.

## Architecture

```mermaid
flowchart LR
    subgraph Client["Desktop UI & Hardware I/O"]
        UI["PyQt5 Desktop UI\n(Billing, Stock, Ledger, Analytics)"]
        SCN["Dual Async USB-COM / HID\nBarcode Scanners"]
        CLI["CLI Utilities\n(scripts/seed_demo.py)"]
    end

    subgraph Core["Deterministic Core Engines (Python)"]
        AUTH["RBAC & Shift Engine\n(bcrypt, Cashier Shifts)"]
        INV["Inventory & Returns Engine\n(Integer ml Rollover, Tagged Bottles)"]
        PDFIN["KSBCL PDF Ingestion Pipeline\n(pdfplumber Staged Stock-In)"]
        LEDGER["Ledger & Report Generators\n(ReportLab PDF, openpyxl Excel)"]
    end

    subgraph Storage["Local Storage (Air-Gapped)"]
        DB[("SQLite WAL Database\n12 Tables + 4 Analytics Views")]
        BK["Automated SQLite Backups\n& Monthly Exports"]
    end

    subgraph LocalAI["On-Demand Local AI Runtime"]
        MGR["LlamaServerManager\n127.0.0.1:8081 (180s Idle Auto-Kill)"]
        LLM["llama-server (CPU-Only)\nQwen2.5-1.5B-Instruct Q4_K_M"]
        COP["BarCopilot & NL Shortage Patcher\nRead-Only SQL Guard + Deterministic Fallback"]
    end

    SCN --> UI
    UI --> AUTH
    UI --> INV
    UI --> PDFIN
    UI --> LEDGER
    UI --> COP
    CLI --> INV

    AUTH --> DB
    INV --> DB
    PDFIN --> DB
    LEDGER --> DB
    LEDGER --> BK

    COP -->|"Validated SELECT/WITH\n(?mode=ro + PRAGMA query_only)"| DB
    COP <-->|"Loopback HTTP only"| MGR
    MGR <--> LLM
```

## Core Engineering Design

- **Exact Integer Inventory Math:** Stock is never stored as floating-point cases. Every SKU stores `sealed_bottles` (`INTEGER >= 0`), `open_ml` (`INTEGER >= 0, < size_ml`), and `bottles_per_case` (`INTEGER > 0`). Display math derives cases and loose bottles deterministically (`sealed_bottles // bottles_per_case` and `sealed_bottles % bottles_per_case`).
- **Versioned Pricing & Immutable Audit Trail:** Selling prices live in an append-only `price_history` table (admin-only writes), ensuring mid-day or future price updates never alter historical revenue. Cancellations and replacements use append-only reversal columns (`status`, `void_reason`, `restocked`, `replaced_by_sale_id`) with active-only SQLite analytics views.
- **3-Layer Text-to-SQL Safety Guardrails:** The LLM never writes to SQLite and never performs final business arithmetic. Generated SQL passes through:
  1. Static validation (`validate_read_only_sql`) allowing only single `SELECT`/`WITH` statements and rejecting comments, stacked semicolons, and DML/DDL/PRAGMA keywords.
  2. OS-level read-only SQLite URI connection (`file:<path>?mode=ro`) plus `PRAGMA query_only = ON` and hard row caps (`max_rows=100`).
  3. One-shot SQLite error self-correction followed by a zero-crash deterministic SQL fallback (`mode="fallback"`) when the model is offline or produces invalid SQL.
- **4 GB RAM On-Demand AI Lifecycle:** `LlamaServerManager` keeps the LLM unloaded at startup, launches `llama-server` only when an AI query is requested (`--host 127.0.0.1 --port 8081 --ctx-size 2048 --n-gpu-layers 0 --batch-size 256`), and terminates the subprocess automatically after 180 seconds of idle time or on application shutdown.
- **Air-Gap Verification:** Automated AST and tokenizer tests assert zero outbound web client or listening web-server imports (`flask`, `fastapi`, `requests`, `0.0.0.0`, tunnel tools) across `core/`, `ui/`, and `main.py`.

## Tech Stack

| Layer | Technology |
| --- | --- |
| Language & Runtime | Python 3.10+ (tested on Python 3.12) |
| Database | Python stdlib `sqlite3` (WAL mode, `foreign_keys=ON`, `threading.RLock`, 12 tables, 4 analytics views) |
| Desktop UI | PyQt5, Matplotlib (embedded analytics charts) |
| Document Parsing & Exports | `pdfplumber` (KSBCL PDF ingestion), `reportlab` (A4 PDF statements with Unicode `₹`), `openpyxl` (multi-sheet Excel) |
| Hardware & Security | `pyserial` (dual async USB-COM barcode scanners), `bcrypt` (password hashing & RBAC) |
| Local LLM Runtime | `llama.cpp` `llama-server` (CPU-only loopback subprocess) + `Qwen2.5-1.5B-Instruct-Q4_K_M.gguf` |
| Testing & Deployment | `pytest` (headless Qt `offscreen` suite), Linux Mint XFCE / Openbox kiosk script (`linux_deploy/setup_linux_mint.sh`) |

## Project Structure

```text
.
├── main.py                      # PyQt5 desktop entry point (supports --kiosk)
├── core/
│   ├── paths.py                 # Cross-platform pathlib helpers (BREW_DATA_DIR override)
│   ├── db.py                    # SQLite WAL schema, views, atomic transactions, backups
│   ├── auth.py                  # bcrypt authentication, sessions, RBAC guards
│   ├── inventory_engine.py      # Integer stock math, versioned pricing, tagged bottles, sales
│   ├── returns_engine.py        # Void, 4-case physical stock rollback, atomic replacement
│   ├── shift_engine.py          # Cashier shift lifecycle and cash drawer reconciliation
│   ├── ksbcl_parser.py          # 7/8-col and 10-col KSBCL PDF parser & staged stock-in
│   ├── ledger_engine.py         # Financial ledger, consumables, monthly aggregation
│   ├── pdf_reports.py           # ReportLab monthly PDF & openpyxl 5-sheet Excel exports
│   ├── scanner_manager.py       # Dual async USB-COM serial scanner controller
│   ├── local_ai.py              # Loopback-only llama-server process manager & idle watchdog
│   └── ai_copilot.py            # Read-only SQL guard, Text-to-SQL copilot, NL shortage patcher
├── ui/                          # PyQt5 screens, custom QPainter widgets, stylesheets
├── scripts/
│   └── seed_demo.py             # Synthetic bar inventory & sales seeder for local testing
├── linux_deploy/
│   ├── fetch_ai_assets.py       # Standalone one-time downloader for GGUF + llama-server
│   ├── setup_linux_mint.sh      # Linux Mint XFCE + Openbox per-user kiosk deployment script
│   └── README_DEPLOY.md         # Offline Linux Mint deployment runbook
├── tests/                       # 41 automated unit, parser, AI safety, UI, and air-gap tests
├── PRE_GOLIVE_CHECKLIST.md      # Production cutover & hardware lockdown checklist
├── requirements.txt             # Direct cross-platform Python dependencies
└── .env.example                 # Optional runtime environment overrides
```

## Local Setup

### 1. Clone and Install Dependencies

```bash
git clone https://github.com/PrajwalShahsi/brew-ai-inventory.git
cd brew-ai-inventory

python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

Optional: copy `.env.example` to `.env` if you want to customize `BREW_DATA_DIR` or headless Qt settings. By default, runtime data is stored under `./data` and local AI assets under `./models` (both gitignored).

### 2. Seed a Synthetic Demo Database

Populate a fresh local SQLite database (`data/brew.db`) with 12 synthetic SKUs, versioned prices, an open cashier shift, multi-hour sales, tagged open bottles, voids/replacements, consumables, and ledger entries:

```bash
python scripts/seed_demo.py
```

To wipe and recreate the synthetic demo database cleanly at any time:

```bash
python scripts/seed_demo.py --reset
```

Default first-run credentials created in the local database:

- Admin: `admin` / `admin123`
- Cashier: `cashier` / `cashier123`

### 3. Download Local AI Assets (Optional)

The application works immediately without model weights using its deterministic offline SQL engine (`mode="fallback"`). To enable local natural-language Text-to-SQL generation (`mode="llm"`), fetch `Qwen2.5-1.5B-Instruct-Q4_K_M.gguf` (~1.04 GB) and the matching CPU-only `llama-server` binary using the standalone setup utility:

```bash
python linux_deploy/fetch_ai_assets.py
```

Or download the quantized model manually and place it in `models/qwen2.5-1.5b-instruct-q4_k_m.gguf`:

```bash
mkdir -p models
curl -L -o models/qwen2.5-1.5b-instruct-q4_k_m.gguf \
  https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf
```

Place the `llama-server` binary (from `ggml-org/llama.cpp` CPU releases) in `models/bin/` (or on your system `PATH`).

### 4. Launch the Desktop Application

```bash
python main.py
```

Pass `--kiosk` to open in fullscreen kiosk mode (`python main.py --kiosk`). For dedicated Linux Mint XFCE production deployment with ZRAM and per-user Openbox cashier kiosk lockdown, see [linux_deploy/README_DEPLOY.md](linux_deploy/README_DEPLOY.md).

## Running Tests

Run the full automated suite (including headless PyQt5 rendering, SQL injection/read-only guardrails, KSBCL PDF parsing, and static air-gap checks):

```bash
pytest -v
```

## Verified Test & Runtime Output

Verified locally on Windows 11 with Python 3.12.9 (`pytest 9.1.1`) against isolated temporary SQLite databases:

```text
$ pytest -v
collected 41 items
...
tests/test_phase1.py  (8 passed)  # paths, WAL pragmas, bcrypt RBAC, integer rollover, versioned pricing, backup
tests/test_phase2.py  (4 passed)  # KSBCL PDF parsing, duplicate rejection, staged shortage commit, PDF/Excel reports
tests/test_phase3.py  (5 passed)  # read-only SQL guard, ?mode=ro, mocked LLM self-correction, fallback, idle auto-kill
tests/test_phase4.py  (5 passed)  # headless PyQt5 login/billing/stock/reports, static privacy & air-gap audit
tests/test_phase5.py  (5 passed)  # 10-col KSBCL indent PDF, shift lock, dual async scanners, idle lock, lockdown script
tests/test_phase5_5.py (5 passed) # 4-case stock rollback, atomic replacement, grace window, audit PDF/Excel
tests/test_phase6_ui.py (4 passed)# custom QPainter widgets, 1366x768 layout fit, KPI/gauge/prompt tiles, air-gap audit
tests/test_phase7_polish.py (5 passed) # zero-overlap at 960x640 & 1024x680, kiosk script, double-bad-SQL fallback

41 passed in 35.12s (0 failed, 0 warnings)
```

Verified synthetic seeder and offline Text-to-SQL copilot smoke test against a fresh database:

```text
$ python scripts/seed_demo.py --db ./demo.db --reset
Seeded synthetic demo database: .../demo.db
  SKUs: 12 | Active Sales: 21 | Active Revenue: ₹7,990.00 | Reversals: 3
  Tagged Open Bottles: BTL-0001, BTL-0002
  Sample Rollover (Highland Reserve 750ml): 4 Cases, 1 Btl + 420 ml Open
  Default Accounts -> Admin: admin / admin123 | Cashier: cashier / cashier123

Copilot Query: "Which brand has the highest sales?"
Mode: fallback
Rows Returned: 12
Answer: Highest-selling brand is Silver Peak Premium Lager (650ml) with ₹1,260.00 in revenue (3900 ml sold across 2 transactions).
```

## License

MIT License. See [LICENSE](LICENSE).
