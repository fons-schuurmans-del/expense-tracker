"""Expense tracker - Streamlit web version (full-featured, Google Sheets backend)."""

import csv
import hashlib
import io
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import streamlit as st

# ---------- Backend selection ----------
# If Streamlit secrets are configured (cloud), use Google Sheets.
# Otherwise fall back to local expenses.json (so it still runs locally without setup).
try:
    USE_SHEETS = "gcp_service_account" in st.secrets and "sheet_id" in st.secrets
except Exception:
    USE_SHEETS = False

DATA_FILE = Path(__file__).with_name("expenses.json")
DEFAULT_CURRENCY = "EUR"
CURRENCIES = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF ", "SEK": "kr ", "JPY": "¥"}
CATEGORIES = ["Food", "Transport", "Entertainment", "Shopping", "Bills", "Other"]
RECURRENCE_OPTIONS = ["none", "daily", "weekly", "monthly"]


# ---------- Storage ----------
def empty_group(currency=DEFAULT_CURRENCY):
    return {
        "people": [],
        "expenses": [],
        "settlements": [],
        "recurring": [],
        "currency": currency,
        "password_hash": "",
    }


def hash_password(pw):
    return hashlib.sha256(pw.encode("utf-8")).hexdigest() if pw else ""


def load_data():
    if USE_SHEETS:
        return _load_from_sheet()
    return _load_from_file()


def save_data(data):
    if USE_SHEETS:
        _save_to_sheet(data)
    else:
        _save_to_file(data)


def _load_from_file():
    default = {"groups": {"Default": empty_group()}, "active": "Default"}
    if not DATA_FILE.exists():
        return default
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        st.warning(f"{DATA_FILE.name} is corrupt, starting fresh.")
        return default
    return _normalize(raw)


def _save_to_file(data):
    DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ---------- Google Sheets backend ----------
@st.cache_resource
def _get_worksheet():
    """Open the configured Google Sheet's first worksheet."""
    import gspread
    from google.oauth2.service_account import Credentials

    sa_info = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(
        sa_info,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ],
    )
    client = gspread.authorize(creds)
    sheet = client.open_by_key(st.secrets["sheet_id"])
    ws = sheet.sheet1
    # Ensure cell A1 has a header so "load" works
    if ws.acell("A1").value is None:
        ws.update("A1", [["data"]])
    return ws


def _load_from_sheet():
    try:
        ws = _get_worksheet()
        cell = ws.acell("A2").value
        if not cell:
            return {"groups": {"Default": empty_group()}, "active": "Default"}
        return _normalize(json.loads(cell))
    except Exception as exc:
        st.error(f"Could not load data from Google Sheets: {exc}")
        st.stop()


def _save_to_sheet(data):
    try:
        ws = _get_worksheet()
        ws.update("A2", [[json.dumps(data)]])
    except Exception as exc:
        st.error(f"Could not save to Google Sheets: {exc}")


def _normalize(raw):
    """Backwards compat (v1: list, v2: {people,expenses}, v3: {groups,active})."""
    if isinstance(raw, list):
        g = empty_group()
        g["expenses"] = raw
        return {"groups": {"Default": g}, "active": "Default"}
    if "groups" not in raw and "expenses" in raw:
        g = empty_group()
        g["people"] = raw.get("people", [])
        g["expenses"] = raw["expenses"]
        return {"groups": {"Default": g}, "active": "Default"}
    if not raw.get("groups"):
        raw["groups"] = {"Default": empty_group()}
    if raw.get("active") not in raw["groups"]:
        raw["active"] = next(iter(raw["groups"]))
    for name, g in raw["groups"].items():
        for key, val in empty_group().items():
            g.setdefault(key, val)
    return raw


# ---------- Recurring expense materialization ----------
def step_date(d, freq):
    if freq == "daily":
        return d + timedelta(days=1)
    if freq == "weekly":
        return d + timedelta(weeks=1)
    if freq == "monthly":
        # Naive: add ~30 days; good enough for a tracker
        return d + timedelta(days=30)
    return d


def materialize_recurring(group):
    """Generate any expenses due since last run from recurring templates."""
    today = date.today()
    changed = False
    for tmpl in group.get("recurring", []):
        try:
            last = date.fromisoformat(tmpl.get("last_added", tmpl["start_date"]))
        except (ValueError, KeyError):
            continue
        freq = tmpl.get("frequency", "monthly")
        if freq not in {"daily", "weekly", "monthly"}:
            continue
        next_due = step_date(last, freq) if tmpl.get("last_added") else date.fromisoformat(tmpl["start_date"])
        while next_due <= today:
            group["expenses"].append({
                "name": tmpl["name"] + " (recurring)",
                "amount": float(tmpl["amount"]),
                "category": tmpl.get("category", "Bills"),
                "date": next_due.isoformat(),
                "paid_by": tmpl["paid_by"],
                "participants": tmpl["participants"],
                "created_at": datetime.now().isoformat(timespec="seconds"),
            })
            tmpl["last_added"] = next_due.isoformat()
            next_due = step_date(next_due, freq)
            changed = True
    return changed


# ---------- Balance math ----------
def compute_balances(group):
    people = group["people"]
    balance = {p: 0.0 for p in people}
    for e in group["expenses"]:
        payer = e.get("paid_by")
        participants = e.get("participants") or []
        amount = e.get("amount", 0)
        if not payer or not participants or payer not in balance:
            continue
        share = amount / len(participants)
        balance[payer] = balance.get(payer, 0) + amount
        for p in participants:
            balance[p] = balance.get(p, 0) - share
    # Apply settlements: payer -> receiver of amount X means payer's balance += X, receiver -= X
    for s in group.get("settlements", []):
        if s["from"] in balance:
            balance[s["from"]] += s["amount"]
        if s["to"] in balance:
            balance[s["to"]] -= s["amount"]
    return balance


def settle_up(balances):
    creditors = sorted([(p, b) for p, b in balances.items() if b > 0.01], key=lambda x: -x[1])
    debtors = sorted([(p, -b) for p, b in balances.items() if b < -0.01], key=lambda x: -x[1])
    transfers = []
    i = j = 0
    while i < len(debtors) and j < len(creditors):
        debtor, owed = debtors[i]
        creditor, due = creditors[j]
        pay = min(owed, due)
        transfers.append((debtor, creditor, pay))
        debtors[i] = (debtor, owed - pay)
        creditors[j] = (creditor, due - pay)
        if debtors[i][1] < 0.01:
            i += 1
        if creditors[j][1] < 0.01:
            j += 1
    return transfers


def per_person_totals(group):
    totals = {p: {"paid": 0.0, "share": 0.0} for p in group["people"]}
    for e in group["expenses"]:
        payer = e.get("paid_by")
        participants = e.get("participants") or []
        amount = e.get("amount", 0)
        if payer in totals:
            totals[payer]["paid"] += amount
        if participants:
            share = amount / len(participants)
            for p in participants:
                if p in totals:
                    totals[p]["share"] += share
    return totals


def fmt(amount, symbol):
    return f"{symbol}{amount:.2f}"


# ---------- Page setup ----------
st.set_page_config(page_title="Expense Tracker", page_icon="💸", layout="centered")
st.title("💸 Shared Expense Tracker")

data = load_data()

# ---------- Sidebar: groups ----------
with st.sidebar:
    st.header("Groups / Trips")
    group_names = list(data["groups"].keys())
    active_index = group_names.index(data["active"]) if data["active"] in group_names else 0
    active = st.selectbox("Active group", group_names, index=active_index)
    if active != data["active"]:
        data["active"] = active
        # New group selected → require password again
        st.session_state.pop("authed_group", None)
        save_data(data)
        st.rerun()

    group = data["groups"][data["active"]]

    with st.expander("Manage groups"):
        new_group = st.text_input("New group name", key="new_group")
        new_currency = st.selectbox("Currency", list(CURRENCIES.keys()), key="new_group_curr")
        if st.button("Create group", use_container_width=True):
            name = new_group.strip()
            if not name:
                st.error("Name can't be empty.")
            elif name in data["groups"]:
                st.error("Group already exists.")
            else:
                data["groups"][name] = empty_group(currency=new_currency)
                data["active"] = name
                save_data(data)
                st.rerun()

        st.divider()
        rename_to = st.text_input(f"Rename '{data['active']}' to", key="rename_group")
        if st.button("Rename group"):
            new_name = rename_to.strip()
            if not new_name or new_name in data["groups"]:
                st.error("Invalid or duplicate name.")
            else:
                data["groups"][new_name] = data["groups"].pop(data["active"])
                data["active"] = new_name
                save_data(data)
                st.rerun()

        if len(data["groups"]) > 1:
            st.divider()
            to_delete = st.selectbox("Delete group", ["—"] + list(data["groups"].keys()))
            if to_delete != "—":
                if st.checkbox(f"Confirm delete '{to_delete}'", key=f"conf_del_grp_{to_delete}"):
                    if st.button("Delete now", type="secondary"):
                        del data["groups"][to_delete]
                        if data["active"] == to_delete:
                            data["active"] = next(iter(data["groups"]))
                        save_data(data)
                        st.rerun()

    # ---------- Group settings (currency + password) ----------
    with st.expander("Group settings"):
        cur_idx = list(CURRENCIES.keys()).index(group.get("currency", DEFAULT_CURRENCY))
        new_cur = st.selectbox("Currency", list(CURRENCIES.keys()), index=cur_idx, key="cur_select")
        if new_cur != group["currency"]:
            group["currency"] = new_cur
            save_data(data)
            st.rerun()

        st.write("**Password protection**")
        if group.get("password_hash"):
            st.caption("This group is password-protected.")
            if st.button("Remove password"):
                group["password_hash"] = ""
                save_data(data)
                st.success("Password removed.")
                st.rerun()
        else:
            new_pw = st.text_input("Set a password", type="password", key="set_pw")
            if st.button("Save password") and new_pw:
                group["password_hash"] = hash_password(new_pw)
                save_data(data)
                st.session_state["authed_group"] = data["active"]
                st.success("Password set.")
                st.rerun()

# ---------- Password gate ----------
if group.get("password_hash") and st.session_state.get("authed_group") != data["active"]:
    st.subheader(f"🔒 '{data['active']}' is password-protected")
    pw = st.text_input("Enter password", type="password")
    if st.button("Unlock", type="primary"):
        if hash_password(pw) == group["password_hash"]:
            st.session_state["authed_group"] = data["active"]
            st.rerun()
        else:
            st.error("Wrong password.")
    st.stop()

# ---------- Apply recurring expenses (after auth) ----------
if materialize_recurring(group):
    save_data(data)

# ---------- Sidebar: people management ----------
with st.sidebar:
    st.divider()
    st.header(f"People in '{data['active']}'")
    new_person = st.text_input("Add a person", key="new_person")
    if st.button("Add", use_container_width=True, key="add_person"):
        name = new_person.strip()
        if not name:
            st.error("Name can't be empty.")
        elif name in group["people"]:
            st.error(f"{name} is already in the list.")
        else:
            group["people"].append(name)
            save_data(data)
            st.rerun()

    if group["people"]:
        for p in list(group["people"]):
            c1, c2, c3 = st.columns([3, 1, 1])
            c1.write(f"• {p}")
            if c2.button("✏️", key=f"editp_{p}", help=f"Rename {p}"):
                st.session_state["renaming_person"] = p
                st.rerun()
            if c3.button("✕", key=f"rm_{p}", help=f"Remove {p}"):
                # Refuse if person is referenced
                in_use = any(
                    e.get("paid_by") == p or p in (e.get("participants") or [])
                    for e in group["expenses"]
                ) or any(s["from"] == p or s["to"] == p for s in group.get("settlements", []))
                if in_use:
                    st.error(f"{p} is used in expenses/settlements. Rename instead.")
                else:
                    group["people"].remove(p)
                    save_data(data)
                    st.rerun()

        if st.session_state.get("renaming_person") in group["people"]:
            old = st.session_state["renaming_person"]
            new_name = st.text_input(f"Rename '{old}' to", key="rename_person_input")
            cc1, cc2 = st.columns(2)
            if cc1.button("Save name"):
                nn = new_name.strip()
                if not nn or nn in group["people"]:
                    st.error("Invalid or duplicate name.")
                else:
                    # Update everywhere
                    group["people"] = [nn if x == old else x for x in group["people"]]
                    for e in group["expenses"]:
                        if e.get("paid_by") == old:
                            e["paid_by"] = nn
                        e["participants"] = [nn if x == old else x for x in e.get("participants", [])]
                    for s in group.get("settlements", []):
                        if s["from"] == old:
                            s["from"] = nn
                        if s["to"] == old:
                            s["to"] = nn
                    for r in group.get("recurring", []):
                        if r.get("paid_by") == old:
                            r["paid_by"] = nn
                        r["participants"] = [nn if x == old else x for x in r.get("participants", [])]
                    save_data(data)
                    st.session_state.pop("renaming_person", None)
                    st.rerun()
            if cc2.button("Cancel rename"):
                st.session_state.pop("renaming_person", None)
                st.rerun()
    else:
        st.info("Add at least one person to start.")

people = group["people"]
expenses = group["expenses"]
symbol = CURRENCIES.get(group.get("currency", DEFAULT_CURRENCY), "€")

if not people:
    st.warning("Add people in the sidebar before adding expenses.")
    st.stop()

# ---------- Add expense form ----------
with st.expander("➕ Add an expense", expanded=True):
    with st.form("add_expense", clear_on_submit=True):
        name = st.text_input("Name", placeholder="e.g. Dinner")
        amount = st.number_input("Amount", min_value=0.0, step=0.5, format="%.2f")
        paid_by = st.selectbox("Paid by", people)
        category = st.selectbox("Category", CATEGORIES)
        participants = st.multiselect("Split between", people, default=people)
        expense_date = st.date_input("Date", value=date.today())
        recurrence = st.selectbox("Repeat", RECURRENCE_OPTIONS, help="If not 'none', this becomes a recurring template.")
        submitted = st.form_submit_button("Add expense", type="primary")

        if submitted:
            if not name.strip():
                st.error("Please enter a name.")
            elif amount <= 0:
                st.error("Amount must be greater than 0.")
            elif not participants:
                st.error("Pick at least one participant.")
            else:
                if recurrence == "none":
                    expenses.append({
                        "name": name.strip(),
                        "amount": float(amount),
                        "category": category,
                        "date": expense_date.isoformat(),
                        "paid_by": paid_by,
                        "participants": participants,
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                    })
                    save_data(data)
                    st.success(f"Added {name} ({fmt(amount, symbol)})")
                else:
                    group.setdefault("recurring", []).append({
                        "name": name.strip(),
                        "amount": float(amount),
                        "category": category,
                        "start_date": expense_date.isoformat(),
                        "paid_by": paid_by,
                        "participants": participants,
                        "frequency": recurrence,
                        "last_added": "",
                    })
                    materialize_recurring(group)
                    save_data(data)
                    st.success(f"Added recurring {name} ({recurrence}).")
                st.rerun()

# ---------- Manage recurring templates ----------
if group.get("recurring"):
    with st.expander(f"🔁 Recurring templates ({len(group['recurring'])})"):
        for idx, r in enumerate(list(group["recurring"])):
            c1, c2, c3, c4 = st.columns([3, 2, 2, 1])
            c1.write(f"**{r['name']}**")
            c2.write(f"{fmt(r['amount'], symbol)} · {r['frequency']}")
            c3.write(f"{r['paid_by']} → {len(r['participants'])} people")
            if c4.button("✕", key=f"rmrec_{idx}"):
                group["recurring"].pop(idx)
                save_data(data)
                st.rerun()

st.divider()

# ---------- Balances ----------
st.subheader("Balances")
balances = compute_balances(group)  # recompute after potential changes

# Use rows of 3 columns for mobile-friendliness
for row_start in range(0, len(people), 3):
    cols = st.columns(3)
    for col, person in zip(cols, people[row_start:row_start + 3]):
        bal = balances.get(person, 0)
        if abs(bal) < 0.01:
            col.metric(person, fmt(0, symbol), "settled")
        elif bal > 0:
            col.metric(person, f"+{fmt(bal, symbol)}", "is owed")
        else:
            col.metric(person, f"-{fmt(abs(bal), symbol)}", "owes", delta_color="inverse")

transfers = settle_up(balances)
if transfers:
    st.markdown("**Suggested settlement:**")
    for debtor, creditor, amt in transfers:
        st.write(f"• **{debtor}** pays **{creditor}**: {fmt(amt, symbol)}")
        if st.button(f"Mark as paid: {debtor} → {creditor} {fmt(amt, symbol)}",
                     key=f"settle_{debtor}_{creditor}_{amt:.2f}"):
            group.setdefault("settlements", []).append({
                "from": debtor,
                "to": creditor,
                "amount": round(amt, 2),
                "date": date.today().isoformat(),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            })
            save_data(data)
            st.toast(f"Recorded payment from {debtor} to {creditor}")
            st.rerun()
elif expenses or group.get("settlements"):
    st.caption("Everyone is settled up. 🎉")

if group.get("settlements"):
    with st.expander(f"Settlement history ({len(group['settlements'])})"):
        for idx, s in enumerate(list(group["settlements"])):
            c1, c2 = st.columns([4, 1])
            c1.write(f"{s['date']} — **{s['from']}** paid **{s['to']}** {fmt(s['amount'], symbol)}")
            if c2.button("Undo", key=f"unsettle_{idx}"):
                group["settlements"].pop(idx)
                save_data(data)
                st.rerun()

st.divider()

# ---------- Per-person totals ----------
if expenses:
    st.subheader("Per-person totals")
    totals = per_person_totals(group)
    header = st.columns([2, 1, 1, 1])
    header[0].markdown("**Person**")
    header[1].markdown(f"**Paid ({symbol.strip()})**")
    header[2].markdown(f"**Share ({symbol.strip()})**")
    header[3].markdown(f"**Net ({symbol.strip()})**")
    for person, t in totals.items():
        net = t["paid"] - t["share"]
        row = st.columns([2, 1, 1, 1])
        row[0].write(person)
        row[1].write(f"{t['paid']:.2f}")
        row[2].write(f"{t['share']:.2f}")
        if net > 0.01:
            row[3].markdown(f"<span style='color:#2ca02c'>+{net:.2f}</span>", unsafe_allow_html=True)
        elif net < -0.01:
            row[3].markdown(f"<span style='color:#d62728'>{net:.2f}</span>", unsafe_allow_html=True)
        else:
            row[3].write("0.00")
    st.caption("**Paid** = laid out. **Share** = portion of all expenses. **Net** = paid − share.")

    st.divider()

# ---------- Recent activity ----------
if expenses or group.get("settlements"):
    with st.expander("🕒 Recent activity (last 10)"):
        feed = []
        for e in expenses:
            feed.append({
                "ts": e.get("created_at", e.get("date", "")),
                "msg": f"💸 **{e.get('paid_by','?')}** added **{e['name']}** ({fmt(e['amount'], symbol)})",
            })
        for s in group.get("settlements", []):
            feed.append({
                "ts": s.get("created_at", s.get("date", "")),
                "msg": f"✅ **{s['from']}** paid **{s['to']}** {fmt(s['amount'], symbol)}",
            })
        feed.sort(key=lambda x: x["ts"], reverse=True)
        for item in feed[:10]:
            st.write(f"{item['ts'][:16].replace('T', ' ')} · {item['msg']}")

# ---------- Summary + chart ----------
if expenses:
    total = sum(e["amount"] for e in expenses)
    totals_by_category = {}
    for e in expenses:
        cat = e.get("category", "Other")
        totals_by_category[cat] = totals_by_category.get(cat, 0) + e["amount"]

    st.subheader("Summary")
    m1, m2 = st.columns(2)
    m1.metric("Total spent", fmt(total, symbol))
    m2.metric("Number of expenses", len(expenses))
    try:
        st.bar_chart(totals_by_category, x_label="Category", y_label=f"Amount ({symbol.strip()})")
    except Exception:
        # If altair has issues, fall back silently
        st.write("Per-category totals:")
        for c, v in totals_by_category.items():
            st.write(f"- {c}: {fmt(v, symbol)}")

    # ---------- Filters ----------
    st.subheader("Expenses")
    f1, f2 = st.columns(2)
    filter_cat = f1.selectbox("Filter by category", ["All"] + sorted(totals_by_category.keys()))
    filter_person = f2.selectbox("Filter by payer", ["All"] + people)

    rows_e = list(enumerate(expenses))
    if filter_cat != "All":
        rows_e = [(i, e) for i, e in rows_e if e.get("category") == filter_cat]
    if filter_person != "All":
        rows_e = [(i, e) for i, e in rows_e if e.get("paid_by") == filter_person]

    # ---------- CSV export ----------
    if expenses:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["date", "name", "amount", "currency", "category", "paid_by", "participants"])
        for e in expenses:
            writer.writerow([
                e.get("date", ""), e.get("name", ""), e.get("amount", ""),
                group.get("currency", DEFAULT_CURRENCY),
                e.get("category", ""), e.get("paid_by", ""),
                "; ".join(e.get("participants", [])),
            ])
        st.download_button(
            "⬇️ Download all expenses as CSV",
            data=buf.getvalue(),
            file_name=f"{data['active']}_expenses.csv",
            mime="text/csv",
        )

    if not rows_e:
        st.write("No expenses match these filters.")
    else:
        editing = st.session_state.get("editing_index")
        for i, e in sorted(rows_e, key=lambda x: x[1]["date"], reverse=True):
            if editing == i:
                # ---------- Inline edit form ----------
                with st.form(f"edit_{i}"):
                    st.markdown(f"**Editing:** {e['name']}")
                    new_name = st.text_input("Name", value=e["name"])
                    new_amount = st.number_input(
                        "Amount", min_value=0.0, step=0.5, format="%.2f",
                        value=float(e["amount"]),
                    )
                    payer_default = e.get("paid_by", people[0])
                    payer_index = people.index(payer_default) if payer_default in people else 0
                    new_payer = st.selectbox("Paid by", people, index=payer_index)
                    cat_default = e.get("category", CATEGORIES[0])
                    cat_index = CATEGORIES.index(cat_default) if cat_default in CATEGORIES else 0
                    new_cat = st.selectbox("Category", CATEGORIES, index=cat_index)
                    existing_participants = [p for p in (e.get("participants") or []) if p in people]
                    new_parts = st.multiselect(
                        "Split between", people, default=existing_participants or people,
                    )
                    try:
                        date_default = date.fromisoformat(e.get("date", ""))
                    except ValueError:
                        date_default = date.today()
                    new_date = st.date_input("Date", value=date_default)

                    sc1, sc2 = st.columns(2)
                    save_clicked = sc1.form_submit_button("Save", type="primary")
                    cancel_clicked = sc2.form_submit_button("Cancel")

                    if save_clicked:
                        if not new_name.strip():
                            st.error("Name can't be empty.")
                        elif new_amount <= 0:
                            st.error("Amount must be greater than 0.")
                        elif not new_parts:
                            st.error("Pick at least one participant.")
                        else:
                            expenses[i] = {
                                **expenses[i],
                                "name": new_name.strip(),
                                "amount": float(new_amount),
                                "category": new_cat,
                                "date": new_date.isoformat(),
                                "paid_by": new_payer,
                                "participants": new_parts,
                            }
                            save_data(data)
                            st.session_state.pop("editing_index", None)
                            st.rerun()
                    if cancel_clicked:
                        st.session_state.pop("editing_index", None)
                        st.rerun()
            else:
                # ---------- Normal row using a card-like container ----------
                with st.container(border=True):
                    top1, top2 = st.columns([3, 2])
                    top1.markdown(f"**{e['name']}** — {fmt(e['amount'], symbol)}")
                    top2.caption(f"{e['date']} · {e.get('category','')}")
                    participants_str = ", ".join(e.get("participants", [])) or "—"
                    st.caption(f"{e.get('paid_by', '?')} paid · split: {participants_str}")
                    b1, b2, b3 = st.columns([1, 1, 4])
                    if b1.button("✏️ Edit", key=f"edit_{i}"):
                        st.session_state["editing_index"] = i
                        st.rerun()
                    # Two-step delete confirmation
                    if st.session_state.get("confirm_delete") == i:
                        if b2.button("✅ Confirm delete", key=f"cfd_{i}", type="primary"):
                            removed = expenses.pop(i)
                            save_data(data)
                            st.session_state.pop("confirm_delete", None)
                            st.toast(f"Removed {removed['name']}")
                            st.rerun()
                        if b3.button("Cancel", key=f"cnc_{i}"):
                            st.session_state.pop("confirm_delete", None)
                            st.rerun()
                    else:
                        if b2.button("🗑️ Delete", key=f"del_{i}"):
                            st.session_state["confirm_delete"] = i
                            st.rerun()
