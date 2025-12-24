
"""
Streamlit demo UI for the Dinar Track app (read/write).
- Uses a local SQLite DB (expenses.db by default).
- Auto-creates tables on first run.
- Optionally seeds demo transactions from demo_transactions_2024_seed.sql if the DB is empty.

Run locally:
  pip install -r requirements.txt
  streamlit run streamlit_app.py
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import Optional, Tuple, List, Dict

import pandas as pd
import streamlit as st
import os
from streamlit.errors import StreamlitSecretNotFoundError

# -----------------------------
# Paths / configuration
# -----------------------------
APP_DIR = Path(__file__).resolve().parent

APP_DIR = Path(__file__).resolve().parent
DEFAULT_DB = str(APP_DIR / "expenses.db")

def resolve_db_path() -> str:
    # Prefer env var (works locally + deploys)
    if os.getenv("DB_PATH"):
        return os.getenv("DB_PATH")  # type: ignore[return-value]

    # Only try Streamlit secrets if they exist
    try:
        return st.secrets["DB_PATH"]
    except (StreamlitSecretNotFoundError, KeyError):
        return DEFAULT_DB

DB_PATH = Path(resolve_db_path())

SEED_SQL_PATH = APP_DIR / "demo_transactions_2024_seed.sql"

INCOME_PREFIX = "Income"  # Categories starting with "Income" are treated as income.
CURRENCY = "KD"


# -----------------------------
# DB helpers
# -----------------------------
@st.cache_resource
def get_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def exec_script(conn: sqlite3.Connection, sql: str) -> None:
    conn.executescript(sql)
    conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    # Minimal schema compatible with your Flask-SQLAlchemy models.
    exec_script(conn, """
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS categories (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL UNIQUE
    );

    CREATE TABLE IF NOT EXISTS transactions (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      date TEXT NOT NULL,
      category TEXT NOT NULL,
      name TEXT NOT NULL,
      amount_kd NUMERIC NOT NULL,
      CONSTRAINT uq_txn_triplet UNIQUE (date, name, amount_kd)
    );

    CREATE INDEX IF NOT EXISTS ix_txn_date ON transactions(date);
    CREATE INDEX IF NOT EXISTS ix_txn_category ON transactions(category);

    CREATE TABLE IF NOT EXISTS budgets (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      month TEXT NOT NULL,
      category TEXT NOT NULL,
      amount_kd NUMERIC NOT NULL,
      CONSTRAINT uq_budget_month_category UNIQUE (month, category)
    );

    CREATE INDEX IF NOT EXISTS ix_budget_month ON budgets(month);

    CREATE TABLE IF NOT EXISTS ingested_messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      sender TEXT NOT NULL,
      text_hash TEXT NOT NULL UNIQUE,
      raw_text TEXT NOT NULL,
      uts INTEGER,
      is_expense INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS description_memory (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      canonical TEXT NOT NULL,
      norm TEXT NOT NULL UNIQUE,
      category TEXT,
      count INTEGER NOT NULL DEFAULT 1,
      last_seen TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS ix_desc_last_seen ON description_memory(last_seen);
    """)


def db_scalar(conn: sqlite3.Connection, sql: str, params: Tuple = ()) -> Optional[float]:
    row = conn.execute(sql, params).fetchone()
    if not row:
        return None
    # sqlite3.Row supports indexing by 0
    return row[0]


def seed_demo_if_empty(conn: sqlite3.Connection) -> None:
    cnt = db_scalar(conn, "SELECT COUNT(*) FROM transactions") or 0
    if cnt > 0:
        return
    if SEED_SQL_PATH.exists():
        exec_script(conn, SEED_SQL_PATH.read_text(encoding="utf-8"))
        # Backfill categories table from transactions
        cats = [r["category"] for r in conn.execute("SELECT DISTINCT category FROM transactions ORDER BY category")]
        for c in cats:
            if c and c.strip():
                conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (c.strip(),))
        conn.commit()


def upsert_description_memory(conn: sqlite3.Connection, name: str, category: str) -> None:
    name = (name or "").strip()
    if not name:
        return
    norm = " ".join(name.lower().split())
    now = datetime.utcnow().isoformat()
    # Upsert: increment count, update canonical/category/last_seen
    conn.execute("""
      INSERT INTO description_memory(canonical, norm, category, count, last_seen)
      VALUES(?, ?, ?, 1, ?)
      ON CONFLICT(norm) DO UPDATE SET
        canonical=excluded.canonical,
        category=COALESCE(excluded.category, description_memory.category),
        count=description_memory.count + 1,
        last_seen=excluded.last_seen
    """, (name, norm, category, now))
    conn.commit()


def fetch_df(conn: sqlite3.Connection, sql: str, params: Tuple = ()) -> pd.DataFrame:
    return pd.read_sql_query(sql, conn, params=params)


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def is_income_category(cat: str) -> bool:
    return str(cat or "").strip().lower().startswith(INCOME_PREFIX.lower())


# -----------------------------
# UI helpers
# -----------------------------
def kd(x: float) -> str:
    try:
        return f"{CURRENCY} {float(x):,.3f}"
    except Exception:
        return f"{CURRENCY} 0.000"


def section_title(title: str, subtitle: str = "") -> None:
    st.markdown(f"### {title}")
    if subtitle:
        st.caption(subtitle)


def ensure_datetime(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df


def date_bounds_from_range(range_key: str) -> Tuple[Optional[str], str]:
    today = date.today()
    if range_key == "Last 30 days":
        return (str(today - timedelta(days=30)), "Last 30 days")
    if range_key == "Last 90 days":
        return (str(today - timedelta(days=90)), "Last 90 days")
    if range_key == "Last 12 months":
        return (str(today - timedelta(days=365)), "Last 12 months")
    return (None, "All time")


# -----------------------------
# Pages
# -----------------------------
def page_dashboard(conn: sqlite3.Connection) -> None:
    st.title("Dinar Track — Demo")
    st.caption("Dashboard overview")

    tx = fetch_df(conn, "SELECT id, date, category, name, amount_kd FROM transactions")
    tx = ensure_datetime(tx)
    if tx.empty:
        st.info("No transactions yet. Add a few in **Transactions**.")
        return

    tx["ym"] = tx["date"].dt.strftime("%Y-%m")
    yms = sorted(tx["ym"].dropna().unique())
    yms_desc = list(reversed(yms))
    current = month_key(date.today())
    active_ym = st.selectbox("Month", yms_desc, index=(yms_desc.index(current) if current in yms_desc else 0))

    m = tx[tx["ym"] == active_ym].copy()
    inc = m[m["category"].apply(is_income_category)]["amount_kd"].sum()
    exp = m[~m["category"].apply(is_income_category)]["amount_kd"].sum()
    remaining = inc - exp

    c1, c2, c3 = st.columns(3)
    c1.metric("Income", kd(inc))
    c2.metric("Expenses", kd(exp))
    c3.metric("Remaining", kd(max(remaining, 0)))

    # Trend last 12 months
    section_title("Income vs Expenses — last 12 months")
    bym = tx.groupby(["ym"], as_index=False).apply(
        lambda g: pd.Series({
            "Income": g[g["category"].apply(is_income_category)]["amount_kd"].sum(),
            "Expenses": g[~g["category"].apply(is_income_category)]["amount_kd"].sum(),
        })
    ).reset_index(drop=True)
    bym = bym.sort_values("ym").tail(12).set_index("ym")
    st.line_chart(bym)

    # Category breakdown for selected month (expenses only)
    section_title("Expenses by category", f"For {active_ym}")
    cat = (m[~m["category"].apply(is_income_category)]
           .groupby("category", as_index=False)["amount_kd"].sum()
           .sort_values("amount_kd", ascending=False))
    if cat.empty:
        st.info("No expenses for this month.")
    else:
        st.bar_chart(cat.set_index("category")["amount_kd"])

        top4 = cat.head(4)
        st.caption("Top 4 spending categories")
        st.dataframe(top4, hide_index=True, use_container_width=True)


def page_transactions(conn: sqlite3.Connection) -> None:
    st.title("Transactions")
    st.caption("Add / edit / delete transactions. Import from CSV or Excel.")

    # --- Add transaction ---
    with st.expander("➕ Add transaction", expanded=True):
        # Suggest categories from categories table + distinct tx categories
        cats = fetch_df(conn, "SELECT name FROM categories ORDER BY name")["name"].tolist()
        if not cats:
            cats = fetch_df(conn, "SELECT DISTINCT category AS name FROM transactions ORDER BY category")["name"].tolist()

        col1, col2, col3 = st.columns([1, 1.2, 1])
        with col1:
            d = st.date_input("Date", value=date.today())
        with col2:
            cat = st.selectbox("Category", options=cats if cats else ["General"], index=0)
        with col3:
            amt = st.number_input(f"Amount ({CURRENCY})", min_value=0.0, step=0.001, format="%.3f")

        name = st.text_input("Description", placeholder="e.g., Groceries at City Center")
        add = st.button("Add", type="primary")
        if add:
            try:
                if not name.strip():
                    st.error("Description is required.")
                else:
                    conn.execute(
                        "INSERT INTO transactions(date, category, name, amount_kd) VALUES(?,?,?,?)",
                        (str(d), str(cat).strip(), name.strip(), float(amt)),
                    )
                    conn.commit()
                    conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (str(cat).strip(),))
                    conn.commit()
                    upsert_description_memory(conn, name.strip(), str(cat).strip())
                    st.success("Added.")
                    st.rerun()
            except sqlite3.IntegrityError:
                st.warning("Looks like a duplicate (same date + description + amount). Try editing the existing one.")
            except Exception as e:
                st.error(str(e))

    # --- Import ---
    with st.expander("⬆️ Import (CSV / Excel)"):
        up = st.file_uploader("Upload CSV/XLSX", type=["csv", "xlsx", "xls"])
        if up is not None:
            try:
                if up.name.lower().endswith(".csv"):
                    df = pd.read_csv(up)
                else:
                    df = pd.read_excel(up)
                st.write("Preview:")
                st.dataframe(df.head(50), use_container_width=True)

                # Expect columns: date, category, name, amount_kd (same as your exporter)
                required = {"date", "category", "name", "amount_kd"}
                if not required.issubset(set(map(str.lower, df.columns))):
                    st.error("Expected columns: date, category, name, amount_kd")
                else:
                    # Normalize column names
                    df.columns = [c.lower() for c in df.columns]
                    df = df[list(required)].copy()
                    df["date"] = df["date"].astype(str)
                    df["category"] = df["category"].astype(str)
                    df["name"] = df["name"].astype(str)
                    df["amount_kd"] = pd.to_numeric(df["amount_kd"], errors="coerce").fillna(0)

                    if st.button("Import rows", type="primary"):
                        ok = 0
                        dup = 0
                        for _, r in df.iterrows():
                            try:
                                conn.execute(
                                    "INSERT INTO transactions(date, category, name, amount_kd) VALUES(?,?,?,?)",
                                    (r["date"], r["category"], r["name"], float(r["amount_kd"])),
                                )
                                ok += 1
                                conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (r["category"],))
                                upsert_description_memory(conn, r["name"], r["category"])
                            except sqlite3.IntegrityError:
                                dup += 1
                        conn.commit()
                        st.success(f"Imported {ok} rows. Skipped {dup} duplicates.")
                        st.rerun()
            except Exception as e:
                st.error(f"Import failed: {e}")

    # --- Filters & table ---
    section_title("Recent transactions")
    colA, colB, colC = st.columns([1.2, 1, 1])
    with colA:
        q = st.text_input("Search (description/category)", value="")
    with colB:
        cats = fetch_df(conn, "SELECT DISTINCT category FROM transactions ORDER BY category")["category"].tolist()
        cat_filter = st.selectbox("Category filter", ["(All)"] + cats)
    with colC:
        range_key = st.selectbox("Range", ["Last 30 days", "Last 90 days", "Last 12 months", "All time"], index=1)

    from_date, label = date_bounds_from_range(range_key)

    where = []
    params: List = []
    if from_date:
        where.append("date >= ?")
        params.append(from_date)
    if q.strip():
        where.append("(LOWER(name) LIKE ? OR LOWER(category) LIKE ?)")
        params.extend([f"%{q.lower()}%", f"%{q.lower()}%"])
    if cat_filter != "(All)":
        where.append("category = ?")
        params.append(cat_filter)

    sql = "SELECT id, date, category, name, amount_kd FROM transactions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY date DESC, id DESC LIMIT 500"

    df = fetch_df(conn, sql, tuple(params))

    if df.empty:
        st.info("No transactions match your filters.")
        return

    st.dataframe(df, hide_index=True, use_container_width=True)

    # --- Edit / delete ---
    with st.expander("✏️ Edit / delete a transaction"):
        tid = st.selectbox("Pick transaction ID", df["id"].tolist())
        row = df[df["id"] == tid].iloc[0]
        ed1, ed2, ed3 = st.columns([1, 1.2, 1])
        with ed1:
            new_date = st.text_input("Date (YYYY-MM-DD)", value=str(row["date"]))
        with ed2:
            new_cat = st.text_input("Category", value=str(row["category"]))
        with ed3:
            new_amt = st.number_input(f"Amount ({CURRENCY})", min_value=0.0, step=0.001, format="%.3f", value=float(row["amount_kd"]))
        new_name = st.text_input("Description", value=str(row["name"]))

        csave, cdel = st.columns([1, 1])
        with csave:
            if st.button("Save changes", type="primary"):
                try:
                    conn.execute(
                        "UPDATE transactions SET date=?, category=?, name=?, amount_kd=? WHERE id=?",
                        (new_date.strip(), new_cat.strip(), new_name.strip(), float(new_amt), int(tid)),
                    )
                    conn.commit()
                    conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (new_cat.strip(),))
                    conn.commit()
                    upsert_description_memory(conn, new_name.strip(), new_cat.strip())
                    st.success("Saved.")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))
        with cdel:
            if st.button("Delete", type="secondary"):
                try:
                    conn.execute("DELETE FROM transactions WHERE id=?", (int(tid),))
                    conn.commit()
                    st.success("Deleted.")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))


def page_income(conn: sqlite3.Connection) -> None:
    st.title("Income")
    tx = fetch_df(conn, "SELECT id, date, category, name, amount_kd FROM transactions")
    tx = ensure_datetime(tx)
    inc = tx[tx["category"].apply(is_income_category)].copy()
    if inc.empty:
        st.info("No income entries yet. Add category starting with 'Income' (e.g., 'Income: Salary').")
        return

    inc["ym"] = inc["date"].dt.strftime("%Y-%m")
    yms = sorted(inc["ym"].dropna().unique())
    yms_desc = list(reversed(yms))
    current = month_key(date.today())
    active_ym = st.selectbox("Month", yms_desc, index=(yms_desc.index(current) if current in yms_desc else 0))

    m = inc[inc["ym"] == active_ym]
    total = m["amount_kd"].sum()

    prev_ym = (pd.to_datetime(active_ym + "-01") - pd.offsets.MonthBegin(1)).strftime("%Y-%m")
    prev_total = inc[inc["ym"] == prev_ym]["amount_kd"].sum()
    delta = (None if prev_total == 0 else ((total - prev_total) / prev_total) * 100)

    st.metric("Total income", kd(total), delta=(None if delta is None else f"{delta:+.1f}%"))

    section_title("Last 6 months")
    bym = inc.groupby("ym", as_index=False)["amount_kd"].sum().sort_values("ym").tail(6).set_index("ym")
    st.bar_chart(bym["amount_kd"])

    section_title("Recent income entries")
    st.dataframe(m.sort_values("date", ascending=False)[["date", "category", "name", "amount_kd"]], hide_index=True, use_container_width=True)


def page_expenses(conn: sqlite3.Connection) -> None:
    st.title("Expenses")
    tx = fetch_df(conn, "SELECT id, date, category, name, amount_kd FROM transactions")
    tx = ensure_datetime(tx)
    exp = tx[~tx["category"].apply(is_income_category)].copy()
    if exp.empty:
        st.info("No expense entries yet.")
        return

    exp["ym"] = exp["date"].dt.strftime("%Y-%m")
    yms = sorted(exp["ym"].dropna().unique())
    yms_desc = list(reversed(yms))
    current = month_key(date.today())
    active_ym = st.selectbox("Month", yms_desc, index=(yms_desc.index(current) if current in yms_desc else 0))

    m = exp[exp["ym"] == active_ym]
    total = m["amount_kd"].sum()

    prev_ym = (pd.to_datetime(active_ym + "-01") - pd.offsets.MonthBegin(1)).strftime("%Y-%m")
    prev_total = exp[exp["ym"] == prev_ym]["amount_kd"].sum()
    delta = (None if prev_total == 0 else ((total - prev_total) / prev_total) * 100)

    st.metric("Total expenses", kd(total), delta=(None if delta is None else f"{delta:+.1f}%"))

    section_title("Category breakdown", f"For {active_ym}")
    bycat = m.groupby("category", as_index=False)["amount_kd"].sum().sort_values("amount_kd", ascending=False)
    if bycat.empty:
        st.info("No expenses for this month.")
    else:
        st.bar_chart(bycat.set_index("category")["amount_kd"])
        st.dataframe(bycat.head(20), hide_index=True, use_container_width=True)

    section_title("Spending trend — last 12 months")
    bym = exp.groupby("ym", as_index=False)["amount_kd"].sum().sort_values("ym").tail(12).set_index("ym")
    st.line_chart(bym["amount_kd"])


def page_budget(conn: sqlite3.Connection) -> None:
    st.title("Budget")
    st.caption("Set monthly budgets per category and see remaining amounts for the month.")

    tx = fetch_df(conn, "SELECT date, category, amount_kd FROM transactions")
    tx = ensure_datetime(tx)
    if tx.empty:
        st.info("Add some transactions first.")
        return

    tx = tx[~tx["category"].apply(is_income_category)].copy()
    tx["ym"] = tx["date"].dt.strftime("%Y-%m")

    yms = sorted(tx["ym"].dropna().unique())
    yms_desc = list(reversed(yms))
    current = month_key(date.today())
    active_ym = st.selectbox("Month", yms_desc, index=(yms_desc.index(current) if current in yms_desc else 0))

    # Load budgets for month
    bdf = fetch_df(conn, "SELECT id, month, category, amount_kd FROM budgets WHERE month=? ORDER BY category", (active_ym,))
    spent = tx[tx["ym"] == active_ym].groupby("category", as_index=False)["amount_kd"].sum().rename(columns={"amount_kd": "spent_kd"})

    if bdf.empty:
        st.warning("No budgets set for this month.")
    else:
        bdf = bdf.copy()
        bdf["amount_kd"] = pd.to_numeric(bdf["amount_kd"], errors="coerce").fillna(0.0)
        view = bdf.merge(spent, on="category", how="left").fillna({"spent_kd": 0.0})
        view["remaining_kd"] = view["amount_kd"] - view["spent_kd"]
        view["pct_used"] = view.apply(lambda r: (0.0 if r["amount_kd"] <= 0 else (r["spent_kd"] / r["amount_kd"]) * 100), axis=1)

        total_budget = float(view["amount_kd"].sum())
        total_spent = float(view["spent_kd"].sum())
        st.metric("Total budget", kd(total_budget))
        st.metric("Spent (month)", kd(total_spent))
        st.metric("Remaining", kd(total_budget - total_spent))

        section_title("Budget table")
        st.dataframe(
            view.sort_values(["remaining_kd", "pct_used"], ascending=[True, False])[["category", "amount_kd", "spent_kd", "remaining_kd", "pct_used"]],
            hide_index=True, use_container_width=True
        )

    # --- Add / edit budgets ---
    st.divider()
    section_title("Add / update budgets", "Each category can appear only once per month.")

    cats = fetch_df(conn, "SELECT DISTINCT category FROM transactions ORDER BY category")["category"].tolist()
    cats = [c for c in cats if c and not is_income_category(c)]

    with st.form("budget_add"):
        c1, c2 = st.columns([1.5, 1])
        with c1:
            cat = st.selectbox("Category", options=cats if cats else ["General"])
        with c2:
            amt = st.number_input(f"Budget amount ({CURRENCY})", min_value=0.0, step=0.001, format="%.3f")
        submitted = st.form_submit_button("Save budget", type="primary")
        if submitted:
            try:
                conn.execute(
                    "INSERT INTO budgets(month, category, amount_kd) VALUES(?,?,?) "
                    "ON CONFLICT(month, category) DO UPDATE SET amount_kd=excluded.amount_kd",
                    (active_ym, cat.strip(), float(amt)),
                )
                conn.commit()
                st.success("Saved.")
                st.rerun()
            except Exception as e:
                st.error(str(e))

    # Delete budget row
    bdf2 = fetch_df(conn, "SELECT id, category, amount_kd FROM budgets WHERE month=? ORDER BY category", (active_ym,))
    if not bdf2.empty:
        with st.expander("🗑️ Delete a budget row"):
            bid = st.selectbox("Budget row", bdf2["id"].tolist(), format_func=lambda i: f"#{i} — {bdf2[bdf2['id']==i].iloc[0]['category']}")
            if st.button("Delete budget row"):
                conn.execute("DELETE FROM budgets WHERE id=?", (int(bid),))
                conn.commit()
                st.success("Deleted.")
                st.rerun()


# -----------------------------
# App entry
# -----------------------------
def main() -> None:
    st.set_page_config(page_title="Dinar Track (Demo)", page_icon="💰", layout="wide")
    conn = get_conn(str(DB_PATH))
    init_db(conn)

    # # Demo control
    # with st.sidebar:
    #     st.header("Navigation")
    #     page = st.radio("Go to", ["Dashboard", "Transactions", "Income", "Expenses", "Budget"], index=0)
    #     st.divider()
    #     st.caption("Demo data")
    #     if st.button("Seed demo data (only if DB empty)"):
    #         seed_demo_if_empty(conn)
    #         st.success("Seed check complete.")
    #         st.rerun()
    #     if st.button("Reset demo data (danger)"):
    #         # wipe transactions + budgets + categories, then reseed
    #         exec_script(conn, "DELETE FROM budgets; DELETE FROM categories; DELETE FROM transactions;")
    #         seed_demo_if_empty(conn)
    #         st.warning("DB reset and reseeded.")
    #         st.rerun()

    # # Auto-seed on first run, if seed file is present.
    # seed_demo_if_empty(conn)

    # if page == "Dashboard":
    #     page_dashboard(conn)
    # elif page == "Transactions":
    #     page_transactions(conn)
    # elif page == "Income":
    #     page_income(conn)
    # elif page == "Expenses":
    #     page_expenses(conn)
    # elif page == "Budget":
    #     page_budget(conn)


if __name__ == "__main__":
    main()
