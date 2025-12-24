# Streamlit Demo (Public)

This repo contains your original Flask app **and** a Streamlit-only demo UI.

## What to deploy on Streamlit Cloud

Include these files at the repo root:

- `streamlit_app.py` (new)
- `demo_transactions_2024_seed.sql` (already in repo)
- `requirements_streamlit.txt` (new) — or copy its contents into your existing `requirements.txt`
- `.streamlit/config.toml` (optional)

In Streamlit Cloud:
- **Main file path:** `streamlit_app.py`
- **Python requirements:** either rename `requirements_streamlit.txt` to `requirements.txt`, or paste its contents into your existing `requirements.txt`.

## Local run

```bash
pip install -r requirements_streamlit.txt
streamlit run streamlit_app.py
```

## Demo data behavior

- On first run, if the DB is empty, the app will auto-seed transactions from `demo_transactions_2024_seed.sql`.
- In the sidebar, you can:
  - **Seed demo data** (no-op if already seeded)
  - **Reset demo data** (wipes budgets/categories/transactions, then reseeds)

## Notes

- Income is detected by categories that start with `Income` (e.g., `Income: Salary`).
- The DB file is `expenses.db` stored next to the Streamlit app. This is fine for a demo.
