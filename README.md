# Pocket Ledger

Local, review-first processing for handwritten expense PDFs. It archives the original PDF and each rendered page, stores editable ledger data in SQLite, and keeps a readable JSON snapshot in sync after every edit.

Use mainly for zuber diary expenses recording and balance tallying.

## What it does

- Imports multi-page PDF scans from the browser, creates a SHA-256-named immutable archive copy, and renders each source page.
- Optionally sends each rendered page to an image-capable OpenAI model, with instructions to keep a shared amount as a single ledger row. Every AI entry is marked **review**.
- Captures a scan-specific opening balance, additions, expenses, closing balance, and optional period dates.
- Lets a reviewer correct, add, or delete entries. Money added must be recorded as an `Addition`, not as a negative expense.
- Exports a human-readable JSON archive and a date-wise plain-text summary. It can mail the text summary using a configured SMTP account.
- After saving a scan as **final**, shows its summary in the right panel with a **Copy** button and selectable text. The summary refreshes when entries are saved.

## Install on another Windows machine

These steps create a clean local installation. Personal scans, generated JSON, the SQLite database, logs, and `.env` are deliberately excluded from Git.

1. Install [Python 3.11 or later](https://www.python.org/downloads/windows/) and select **Add Python to PATH** during installation.
2. Install [LM Studio](https://lmstudio.ai/) if you want local handwritten-PDF extraction. Load an image-capable vision model, for example your Gemma 4 E4B model, and start its local server.
3. Clone this repository and open Command Prompt in the cloned folder:

   ```bat
   git clone https://github.com/ibarot1981/Personal-Tools.git
   cd Personal-Tools
   ```

4. Run the installer:

   ```bat
   setup.bat
   ```

   This creates `.venv`, installs Python packages, and copies `.env.example` to `.env`.

5. Open `.env` in a text editor. For LM Studio, set the exact loaded model identifier:

   ```text
   EXTRACTOR_BASE_URL=http://127.0.0.1:1234/v1
   EXTRACTOR_MODEL=the-model-identifier-shown-in-LM-Studio
   ```

   Leave these blank if you only plan to import external JSON or enter rows manually. Add SMTP settings only if summary emails are needed.

6. Start the app:

   ```bat
   start-server.bat
   ```

   It imports new PDFs from `input\` only when the extractor is configured, then opens the UI. Use `stop-server.bat` when finished.

## Manual Python setup

If you prefer not to use the batch files, use Python 3.11+ in the project folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

Open `http://127.0.0.1:5050`.

## Windows shortcuts

For the normal Windows workflow, use these files instead of typing commands:

- `setup.bat` - creates `.venv`, installs dependencies, and creates `.env`.
- `start-server.bat` - one-click entry point: conditionally imports PDFs when a vision extractor is configured, starts Pocket Ledger in the background, records its PID, and opens the UI. Without an extractor it skips PDFs but still opens the manual/JSON review UI.
- `open-app.bat` - opens the review UI in your default browser.
- `stop-server.bat` - stops the background Pocket Ledger server.
- `import-pdfs-from-input.bat` - processes every new PDF in `input/`; an extractor must be configured.
- `import-json.bat "C:\path\to\extraction.json"` - archives external-model JSON and opens the same review flow.

The app reads a simple `.env` file at startup. Alternatively, set values in your PowerShell session:

```powershell
$env:OPENAI_API_KEY = "..."
$env:OPENAI_MODEL = "gpt-4o"
$env:SMTP_HOST = "smtp.example.com"
$env:SMTP_USERNAME = "..."
$env:SMTP_PASSWORD = "..."
$env:SMTP_FROM = "ledger@example.com"
$env:SUMMARY_RECIPIENTS = "you@example.com"
python app.py
```

The API key is optional. Without any extractor, the system deliberately does **not** invent handwritten financial values. You can still import externally generated JSON straight into the review flow.

### LM Studio extractor

Start the local server in LM Studio after loading your vision model, then add these values to `.env`:

```text
EXTRACTOR_BASE_URL=http://127.0.0.1:1234/v1
EXTRACTOR_MODEL=the-model-identifier-shown-in-LM-Studio
```

No API key is required for a default local LM Studio server. The PDF importer sends page images and the contents of `prompt.txt` to this endpoint.

### External JSON flow

Use the exact reusable instructions in `prompt.txt` with any external AI model. Save its JSON response, then select **External extraction JSON** on the home page. You can paste the JSON or choose its file, and optionally attach the scanned PDF as a view-only reference. The original JSON is archived under `archive/source_json/`; an attached PDF and rendered pages are archived locally without running extraction again. Dates are used to prefill the scan period, and every row enters the same review/approval flow as PDF extraction.

## Input-folder mode

For a drop-folder workflow, put PDFs in `input/` and run this command. The source files remain in `input/`; new copies are placed in the immutable archive.

```powershell
python app.py --import-input --no-server
```

## Data layout

- `data/expenses.sqlite3` - editable operational database.
- `archive/pdf/<sha256>.pdf` - original scan copy.
- `archive/pages/<sha256>/page-N.png` - rendered source page.
- `archive/json/<sha256>.json` - readable current data snapshot.

Back up `data/` and `archive/` together. Do not manually edit the SQLite database while the app is running.

## Accuracy note

Handwriting recognition should be considered an assistive draft, especially for joined-item purchases, incomplete dates, and amounts. The workflow therefore leaves all generated rows in `needs review` until a person confirms them against the page image. A final scan status is a reviewer decision, not an automatic claim of accuracy.
