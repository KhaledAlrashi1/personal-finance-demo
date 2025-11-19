# Personal Finance — Expense Tracker (Flask)

A privacy-first, minimal expense tracker built with **Flask** and **SQLite**. Designed for users who want to easily monitor their income, expenses, and spending categories — especially by importing **bank transactions from SMS messages**.  
> Currency: **KWD** | Tech Stack: **Flask**, **SQLite**, **Chart.js**, **Bootstrap**

---

## Table of Contents
- [Features](#features)
- [Screenshots](#screenshots)
- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Security Notes](#security-notes)
- [Data Import](#data-import)
  
---

## Features

- 📊 **Dashboard** with total income, expenses, and remaining balance
- 📈 Monthly trends chart for income and expenses
- 🍩 Pie chart of monthly spending per category
- 🧾 **SMS message parsing** for auto-importing transactions
- ✅ Predefined category selection when adding transactions
- 🔍 Search, edit, and delete transactions
- 📁 Supports CSV and Excel import
- 🧠 Minimalist design with intuitive layout

---

## Screenshots
---

### Dashboard Overview Page
![Dashboard](screenshots/dashboard_page.png) 

---

### Expenses Page
![Expenses](screenshots/expenses_page.png)

---

## Quick Start

```bash
# 1. Clone the repo
git clone https://github.com/yourusername/expense-tracker.git
cd expense-tracker

# 2. Set up virtual environment
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows

# 3. Install dependencies
pip install -r requirements.txt

# 4. Run the app
flask run
```

The app runs on http://127.0.0.1:5001

---

## Configuration

Create a `.env` file in the root directory to securely store configuration settings:

```bash
# .env file
FLASK_ENV=development
SECRET_KEY=your-secret-key
DATABASE_URL=sqlite:///data.db
```

Make sure to install and use python-dotenv￼ so Flask loads these settings automatically.

---

## Security Notes

> ⚠️ This app parses personal messages to extract financial transactions — security and privacy are critical.

Here’s how the current app handles security and what to consider if scaling beyond local use:

### ✅ Local-Only Use (Safe for Personal Use)
- The app runs on your local machine — **no internet sync**, **no third-party API**.
- All messages stay local and are only accessed temporarily during parsing.
- You explicitly provide message access (e.g., iPhone/macOS message exports).

### 🛑 What NOT to Do
- Never push personal message data or `.db` files to GitHub.
- Avoid using real `.env` or credentials in the repository.

### 🧱 Basic Protections
- `.gitignore` excludes sensitive files:
  - .env
  - *.db
  - messages/
  - pycache/

- `SECRET_KEY` is stored in a `.env` file, not hardcoded.

---

## Data Import

The app currently supports these input methods:

- 📩 **Message Parsing**: Auto-detects Arabic bank transaction messages and extracts:
- **Date**
- **Amount**
- **Brief Description**
- **Account (optional)**
- **Category (if matched)**

- ➕ **Quick Add**: Use the modal popup from the dashboard or expense page.

- 📤 **Planned**: CSV/Excel drag-and-drop with live preview before import.

---

## CLI Utilities

Some future ideas for CLI (command-line interface) helpers:

```bash
# Setup database and create tables
$ flask db init

# Run the app locally
$ flask run

```

---

