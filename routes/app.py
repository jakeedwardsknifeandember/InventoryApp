# app.py - COMPLETE MAIN CORE SAAS ENGINE WITH INTEGRATED ANALYTICS, WHOLESALE ROLLUP, CREDIT CARD & WALLET TREASURY, LOGBOOK, MENU ENGINEERING, BUSINESS MODE GOVERNANCE & CONSULTANCY HQ
from flask import Flask, redirect, session, render_template, request, flash, g
from modules.database import InventoryDB
from urllib.parse import quote
import sqlite3
import os
import json
import math
import pandas as pd
import datetime
from collections import defaultdict, OrderedDict

# SYSTEM COMPONENT BLUEPRINT IMPORTS
from routes.auth import auth_bp
from routes.ingredients import ingredients_bp
from routes.products import products_bp
from routes.categories import categories_bp
from routes.modifiers import modifiers_bp
from routes.discounts import discounts_bp
from routes.recipes import recipes_bp
from routes.sales import sales_bp
from routes.inventory import inventory_bp
from routes.expenses import expenses_bp
from routes.reports import reports_bp
from routes.settings import settings_bp
from routes.admin import admin_bp, get_users_db_connection, get_tenant_business_mode, normalize_business_mode
from routes.corrections import corrections_bp
from routes.pos import pos_bp
from routes.distribution import distribution_bp
from routes.consultancy import consultancy_bp
from routes.staff_hr import staff_hr_bp

app = Flask(__name__)
app.secret_key = 'knife-and-ember-secret-saas-key'

# PERSISTENT 30-DAY ROLLING SESSIONS ("KEEP ME LOGGED IN")
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(days=30)
app.config['SESSION_REFRESH_EACH_REQUEST'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True

# MOUNT ALL COMPONENT BLUEPRINTS
app.register_blueprint(auth_bp)
app.register_blueprint(ingredients_bp)
app.register_blueprint(products_bp)
app.register_blueprint(categories_bp)
app.register_blueprint(modifiers_bp)
app.register_blueprint(discounts_bp)
app.register_blueprint(recipes_bp)
app.register_blueprint(sales_bp)
app.register_blueprint(inventory_bp)
app.register_blueprint(expenses_bp)
app.register_blueprint(reports_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(corrections_bp)
app.register_blueprint(pos_bp)
app.register_blueprint(distribution_bp)
app.register_blueprint(consultancy_bp)
app.register_blueprint(staff_hr_bp)

USER_DB_PATH = "data/users.db"
TREASURY_WALLETS = ['GCash', 'Maya', 'Cash', 'Bank Transfer']


def initialize_user_database():
    conn = get_users_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT OR IGNORE INTO users (username, password, database_file, subscription_status, business_mode)
        VALUES ('bakery', 'bakery123', 'data/client_bakery.db', 'Active', 'hybrid')
    """)
    conn.commit()
    conn.close()

initialize_user_database()


# ==============================================================================
# TREASURY: CREDIT CARD PAYABLE & WALLET TRANSFER ENGINE (ZERO DOUBLE-COUNTING)
# ==============================================================================
def _safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        cleaned = str(val).strip().replace(',', '')
        if not cleaned or cleaned.lower() in ('nan', 'none', 'null'):
            return default
        num = float(cleaned)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except (ValueError, TypeError):
        return default


def _clean_text(val, default=''):
    if val is None:
        return default
    text = str(val).strip()
    if text.lower() in ('nan', 'none', 'null'):
        return default
    return (
        text.replace('\u2018', "'")
            .replace('\u2019', "'")
            .replace('\u201c', '"')
            .replace('\u201d', '"')
    )


def _normalize_payment_channel(raw_method):
    """Maps payment method labels consistently into canonical wallet/card buckets."""
    m = _clean_text(raw_method, '').lower()
    if not m:
        return 'Other'
    if 'credit' in m or 'card' in m or m == 'cc':
        return 'Credit Card'
    if 'gcash' in m:
        return 'GCash'
    if 'maya' in m:
        return 'Maya'
    if 'bank' in m or 'transfer' in m or 'check' in m or 'cheque' in m:
        return 'Bank Transfer'
    if 'invoice' in m or 'term' in m or 'shopee' in m or 'lazada' in m:
        return 'Other'
    if 'cash' in m or 'cod' in m:
        return 'Cash'
    return 'Other'


def ensure_treasury_tables(db_path):
    """Creates Wallet_Transfers, Credit_Card_Payments, and Store_Settings safely."""
    conn = sqlite3.connect(db_path, timeout=20.0)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Store_Settings (
                Setting_Key TEXT PRIMARY KEY,
                Setting_Value TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Wallet_Transfers (
                Transfer_ID TEXT PRIMARY KEY,
                Transfer_Date TEXT NOT NULL,
                From_Wallet TEXT NOT NULL,
                To_Wallet TEXT NOT NULL,
                Amount REAL NOT NULL DEFAULT 0.0,
                Transfer_Fee REAL NOT NULL DEFAULT 0.0,
                Reference_No TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Expense_ID TEXT DEFAULT '',
                Recorded_By TEXT DEFAULT '',
                Created_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Credit_Card_Payments (
                CC_Pay_ID TEXT PRIMARY KEY,
                Payment_Date TEXT NOT NULL,
                Amount REAL NOT NULL DEFAULT 0.0,
                Paid_From TEXT NOT NULL DEFAULT 'Maya',
                Transfer_Fee REAL NOT NULL DEFAULT 0.0,
                Reference_No TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Expense_ID TEXT DEFAULT '',
                Recorded_By TEXT DEFAULT '',
                Created_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wallet_transfers_date ON Wallet_Transfers(Transfer_Date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cc_payments_date ON Credit_Card_Payments(Payment_Date)")
        conn.commit()
    finally:
        conn.close()


def _next_treasury_seq_id(cursor, table_name, id_col, prefix, pad=3):
    cursor.execute(f"SELECT {id_col} FROM {table_name} WHERE {id_col} LIKE ?", (f"{prefix}%",))
    max_num = 0
    plen = len(prefix)
    for (existing_id,) in cursor.fetchall():
        if not existing_id:
            continue
        suffix = str(existing_id)[plen:]
        if suffix.isdigit():
            val = int(suffix)
            if val > max_num:
                max_num = val
    return f"{prefix}{max_num + 1:0{pad}d}"


def _load_opening_balances(cursor):
    defaults = {'GCash': 0.0, 'Maya': 0.0, 'Cash': 0.0, 'Bank Transfer': 0.0, 'Credit Card': 0.0}
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Store_Settings'")
    if not cursor.fetchone():
        return defaults
    cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'wallet_opening_balances_json'")
    row = cursor.fetchone()
    if row and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                for k in defaults:
                    defaults[k] = round(_safe_float(parsed.get(k), 0.0), 2)
        except Exception:
            pass
    return defaults


def _insert_fee_expense_sql(cursor, expense_date, description, amount, payment_method, notes):
    """Inserts a Bank & Transfer Fees row inside the same SQLite transaction and returns Expense_ID."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Expenses (
            Expense_ID TEXT,
            Expense_Date TEXT,
            Expense_Type TEXT DEFAULT 'Operational',
            Description TEXT,
            Amount REAL,
            Category TEXT DEFAULT 'Misc Overhead',
            Payment_Method TEXT DEFAULT 'Petty Cash',
            Notes TEXT
        )
    """)
    cursor.execute("SELECT Expense_ID FROM Expenses WHERE Expense_ID LIKE 'EXP%'")
    max_num = 0
    for (eid,) in cursor.fetchall():
        if not eid:
            continue
        suffix = str(eid)[3:]
        if suffix.isdigit():
            v = int(suffix)
            if v > max_num:
                max_num = v
    exp_id = f"EXP{max_num + 1:04d}"
    cursor.execute("""
        INSERT INTO Expenses (Expense_ID, Expense_Date, Expense_Type, Description, Amount, Category, Payment_Method, Notes)
        VALUES (?, ?, 'Operational', ?, ?, 'Bank & Transfer Fees', ?, ?)
    """, (exp_id, expense_date, description, round(amount, 2), payment_method, notes))
    return exp_id


def compute_treasury_snapshot(db_path, start_bound=None, end_bound=None):
    """
    Computes running all-time Credit Card Payable and Wallet Balances (GCash, Maya, Cash, Bank Transfer).
    Accounting rule (zero double-counting):
    - Transfer fees & CC payment fees are posted once to Expenses (Bank & Transfer Fees) under the source wallet.
    - Wallet_Transfers moves only principal Amount (From_Wallet -Amount, To_Wallet +Amount); Expenses deducts the fee.
    - Credit_Card_Payments moves only principal Amount (Paid_From -Amount, Unpaid CC Bill -Amount); Expenses deducts any fee.
    """
    ensure_treasury_tables(db_path)

    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        opening = _load_opening_balances(cursor)

        wallets = {}
        for w in TREASURY_WALLETS:
            wallets[w] = {
                'opening': opening.get(w, 0.0),
                'inflow': 0.0,
                'outflow': 0.0,
                'transfer_in': 0.0,
                'transfer_out': 0.0,
                'cc_paid': 0.0,
                'balance': 0.0,
            }

        cc_opening = opening.get('Credit Card', 0.0)
        total_cc_charges = cc_opening
        period_cc_charges = 0.0
        total_cc_paid = 0.0
        cc_charges_list = []

        if cc_opening > 0:
            cc_charges_list.append({
                'date': 'Opening',
                'source': 'Opening Balance',
                'description': 'Prior Unpaid Credit Card Statement Balance',
                'category': 'Opening Balance',
                'amount': round(cc_opening, 2),
            })

        # 1. INFLOWS FROM WHOLESALE DISTRIBUTION CLIENT PAYMENTS (Dist_Payments)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Payments'")
        if cursor.fetchone():
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Orders'")
            has_dist_orders = bool(cursor.fetchone())
            if has_dist_orders:
                cursor.execute("""
                    SELECT dp.Amount, dp.Method
                    FROM Dist_Payments dp
                    LEFT JOIN Dist_Orders o ON o.Order_ID = dp.Order_ID
                    WHERE COALESCE(o.Status, 'Confirmed') != 'Cancelled'
                """)
            else:
                cursor.execute("SELECT Amount, Method FROM Dist_Payments")
            for row in cursor.fetchall():
                amt = _safe_float(row['Amount'], 0.0)
                if amt <= 0:
                    continue
                ch = _normalize_payment_channel(row['Method'])
                if ch in wallets:
                    wallets[ch]['inflow'] += amt

        # 2. INFLOWS FROM COUNTER POS SALES (Sales table — defensive column check)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Sales'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Sales)")
            sales_cols = {r[1] for r in cursor.fetchall()}
            if 'Total_Amount' in sales_cols:
                pm_col = next((c for c in ('Payment_Method', 'Payment_Type', 'Method') if c in sales_cols), None)
                status_col = next((c for c in ('Status', 'Order_Status') if c in sales_cols), None)
                if pm_col:
                    where_clause = f"WHERE UPPER(COALESCE({status_col}, '')) NOT IN ('VOID', 'VOIDED', 'CANCELLED')" if status_col else ""
                    cursor.execute(f"SELECT Total_Amount, {pm_col} AS pm FROM Sales {where_clause}")
                    for row in cursor.fetchall():
                        amt = _safe_float(row['Total_Amount'], 0.0)
                        if amt <= 0:
                            continue
                        ch = _normalize_payment_channel(row['pm'])
                        if ch in wallets:
                            wallets[ch]['inflow'] += amt

        # 3. OUTFLOWS & CREDIT CARD CHARGES FROM EXPENSES (Includes Stock Deliveries, Online Prepaid, Fees, OpEx)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Expenses'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Expenses)")
            exp_cols = {r[1] for r in cursor.fetchall()}
            if 'Amount' in exp_cols:
                date_col = 'Expense_Date' if 'Expense_Date' in exp_cols else ("''" )
                desc_col = 'Description' if 'Description' in exp_cols else ("''")
                cat_col = 'Category' if 'Category' in exp_cols else ("'Operational'")
                pm_col = 'Payment_Method' if 'Payment_Method' in exp_cols else ("'Cash'")
                cursor.execute(f"""
                    SELECT {date_col} AS d, {desc_col} AS desc_txt, {cat_col} AS cat_txt, {pm_col} AS pm, Amount
                    FROM Expenses
                    ORDER BY {date_col} DESC, rowid DESC
                """)
                for row in cursor.fetchall():
                    amt = _safe_float(row['Amount'], 0.0)
                    desc_txt = _clean_text(row['desc_txt'], '')
                    if amt <= 0 or '[VOIDED]' in desc_txt.upper():
                        continue
                    ch = _normalize_payment_channel(row['pm'])
                    if ch == 'Credit Card':
                        total_cc_charges += amt
                        d_str = _clean_text(row['d'], '')
                        parsed_d = pd.to_datetime(d_str, errors='coerce')
                        if start_bound is not None and end_bound is not None and pd.notna(parsed_d):
                            if start_bound <= parsed_d <= end_bound:
                                period_cc_charges += amt
                        cc_charges_list.append({
                            'date': d_str[:10] if d_str else '',
                            'source': 'Expense / Stock',
                            'description': desc_txt or 'Credit Card Purchase',
                            'category': _clean_text(row['cat_txt'], 'Operational'),
                            'amount': round(amt, 2),
                        })
                    elif ch in wallets:
                        wallets[ch]['outflow'] += amt

        # 4. OUTFLOWS & CREDIT CARD CHARGES FROM PAID DROPSHIP SUPPLIER REMITTANCES
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Order_Items'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Dist_Order_Items)")
            doi_cols = {r[1] for r in cursor.fetchall()}
            if {'Fulfillment_Type', 'Supplier_Paid', 'Supplier_Payment_Method', 'Line_COGS'}.issubset(doi_cols):
                cursor.execute("""
                    SELECT i.Order_ID, i.Item_Name, i.Supplier_Name, i.Line_COGS,
                           i.Supplier_Payment_Date, i.Supplier_Payment_Method
                    FROM Dist_Order_Items i
                    LEFT JOIN Dist_Orders o ON o.Order_ID = i.Order_ID
                    WHERE UPPER(COALESCE(i.Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                      AND COALESCE(i.Supplier_Paid, 0) = 1
                      AND COALESCE(o.Status, 'Confirmed') != 'Cancelled'
                    ORDER BY i.Supplier_Payment_Date DESC, i.Item_Row_ID DESC
                """)
                for row in cursor.fetchall():
                    amt = _safe_float(row['Line_COGS'], 0.0)
                    if amt <= 0:
                        continue
                    ch = _normalize_payment_channel(row['Supplier_Payment_Method'])
                    if ch == 'Credit Card':
                        total_cc_charges += amt
                        d_str = _clean_text(row['Supplier_Payment_Date'], '')
                        parsed_d = pd.to_datetime(d_str, errors='coerce')
                        if start_bound is not None and end_bound is not None and pd.notna(parsed_d):
                            if start_bound <= parsed_d <= end_bound:
                                period_cc_charges += amt
                        sup_lbl = _clean_text(row['Supplier_Name'], 'Supplier') or 'Supplier'
                        cc_charges_list.append({
                            'date': d_str[:10] if d_str else '',
                            'source': 'Dropship Supplier',
                            'description': f"{sup_lbl}: {_clean_text(row['Item_Name'], '')} ({row['Order_ID']})",
                            'category': 'Dropship COGS',
                            'amount': round(amt, 2),
                        })
                    elif ch in wallets:
                        wallets[ch]['outflow'] += amt

        # 5. WALLET-TO-WALLET TRANSFERS (e.g. GCash -> Maya)
        cursor.execute("SELECT * FROM Wallet_Transfers ORDER BY Transfer_Date DESC, Created_At DESC")
        transfers_list = []
        for r in cursor.fetchall():
            d = dict(r)
            amt = round(_safe_float(d.get('Amount'), 0.0), 2)
            fee = round(_safe_float(d.get('Transfer_Fee'), 0.0), 2)
            fw = _normalize_payment_channel(d.get('From_Wallet'))
            tw = _normalize_payment_channel(d.get('To_Wallet'))
            if fw in wallets:
                wallets[fw]['transfer_out'] += amt
            if tw in wallets:
                wallets[tw]['transfer_in'] += amt
            d['Amount'] = amt
            d['Transfer_Fee'] = fee
            d['Total_Deducted'] = round(amt + fee, 2)
            transfers_list.append(d)

        # 6. CREDIT CARD BILL PAYMENTS (e.g. Maya -> Credit Card)
        cursor.execute("SELECT * FROM Credit_Card_Payments ORDER BY Payment_Date DESC, Created_At DESC")
        cc_payments_list = []
        for r in cursor.fetchall():
            d = dict(r)
            amt = round(_safe_float(d.get('Amount'), 0.0), 2)
            fee = round(_safe_float(d.get('Transfer_Fee'), 0.0), 2)
            pf = _normalize_payment_channel(d.get('Paid_From'))
            total_cc_paid += amt
            if pf in wallets:
                wallets[pf]['cc_paid'] += amt
            d['Amount'] = amt
            d['Transfer_Fee'] = fee
            cc_payments_list.append(d)

        # Finalize wallet balances
        total_liquid_cash = 0.0
        for w in TREASURY_WALLETS:
            wd = wallets[w]
            wd['inflow'] = round(wd['inflow'], 2)
            wd['outflow'] = round(wd['outflow'], 2)
            wd['transfer_in'] = round(wd['transfer_in'], 2)
            wd['transfer_out'] = round(wd['transfer_out'], 2)
            wd['cc_paid'] = round(wd['cc_paid'], 2)
            wd['balance'] = round(
                wd['opening'] + wd['inflow'] + wd['transfer_in']
                - wd['outflow'] - wd['transfer_out'] - wd['cc_paid'],
                2
            )
            total_liquid_cash += wd['balance']

        total_cc_charges = round(total_cc_charges, 2)
        total_cc_paid = round(total_cc_paid, 2)
        unpaid_cc_bill = round(total_cc_charges - total_cc_paid, 2)
        total_liquid_cash = round(total_liquid_cash, 2)
        net_cash_after_cc = round(total_liquid_cash - max(0.0, unpaid_cc_bill), 2)
    finally:
        conn.close()

    cc_charges_list.sort(key=lambda x: x.get('date', ''), reverse=True)

    return {
        'unpaid_cc_bill': unpaid_cc_bill,
        'total_cc_charges': total_cc_charges,
        'total_cc_paid': total_cc_paid,
        'period_cc_charges': round(period_cc_charges, 2),
        'cc_charges_list': cc_charges_list[:150],
        'cc_payments_list': cc_payments_list[:100],
        'transfers_list': transfers_list[:100],
        'wallets': wallets,
        'opening_balances': opening,
        'total_liquid_cash': total_liquid_cash,
        'net_cash_after_cc': net_cash_after_cc,
    }


@app.after_request
def persist_remember_me_session(response):
    """Applies 'Keep me logged in' (30-day rolling cookie) across Store, Super Admin, and Partner HQ logins."""
    clean_path = (request.path or '').rstrip('/')
    if request.method == 'POST' and clean_path in ('/login', '/admin/login', '/consultancy/login'):
        auth_keys = [k for k in session.keys() if not str(k).startswith('_')]
        if auth_keys and response.status_code in (301, 302, 303, 307, 308):
            remember = str(request.form.get('remember_me', '')).strip().lower() in ('1', 'true', 'on', 'yes')
            session.permanent = remember
            session['_remember_me'] = remember
            session.modified = True
    elif session.get('_remember_me') is True:
        session.permanent = True
    return response


@app.before_request
def enforce_tenant_business_mode():
    """Syncs live tenant business_mode from users.db and blocks routes outside the tenant's licensed edition."""
    path = request.path or ''
    if not path.startswith('/portal/'):
        return None

    parts = [p for p in path.split('/') if p]
    if len(parts) < 2 or parts[0] != 'portal':
        return None

    portal_user = parts[1].strip().lower()
    mode = get_tenant_business_mode(portal_user)
    g.business_mode = mode

    if session.get('logged_in_user') == portal_user:
        session['business_mode'] = mode

    # Let individual routes handle unauthenticated redirects cleanly to /login
    if not (session.get('logged_in_user') == portal_user or session.get('is_admin')):
        return None

    section = parts[2].lower() if len(parts) >= 3 else ''

    # Guard 1: Cafe-only tenants cannot access the Distribution Hub
    if mode == 'cafe' and section == 'distribution':
        flash('The Distribution module is not enabled for your Café Edition account.', 'warning')
        return redirect(f"/portal/{portal_user}")

    # Guard 2: Distribution-only tenants cannot access Café Menu/Recipe builders or Prepped tabs
    if mode == 'distribution':
        if section in ('products', 'categories', 'modifiers', 'discounts', 'recipes'):
            flash('Menu & Recipe modules are not enabled for your Distribution Edition account.', 'warning')
            return redirect(f"/portal/{portal_user}")
        if section in ('ingredients', 'inventory') and request.method == 'GET':
            if request.args.get('type', '').strip().upper() == 'PREPPED':
                return redirect(f"/portal/{portal_user}/{section}?type=RAW")

    return None


@app.context_processor
def inject_business_mode_context():
    mode = getattr(g, 'business_mode', None)
    if not mode:
        logged_user = session.get('logged_in_user')
        if logged_user:
            mode = get_tenant_business_mode(logged_user)
        else:
            mode = normalize_business_mode(session.get('business_mode'), 'hybrid')
    return {
        'business_mode': mode,
        'has_cafe_features': mode in ('cafe', 'hybrid'),
        'has_distribution_features': mode in ('distribution', 'hybrid'),
    }


@app.route('/')
def home_redirect():
    if session.get('logged_in_user'):
        if session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
            return redirect(f"/portal/{session['logged_in_user']}/pos")
        return redirect(f"/portal/{session['logged_in_user']}")
    return redirect('/login')


@app.route('/portal/<username>/treasury', methods=['POST'])
def handle_treasury_action(username):
    """Handles Wallet Transfers (e.g. GCash -> Maya + Transfer Fee), Credit Card Bill Payments (via Maya), and Opening Balances."""
    username = username.lower().strip()
    if session.get('logged_in_user') != username:
        return redirect('/login')
    if session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
        return redirect(f"/portal/{username}/pos")

    client_db_path = f"data/client_{username}.db"
    ensure_treasury_tables(client_db_path)

    action = _clean_text(request.form.get('action_type'), '')
    today_str = datetime.datetime.now().strftime('%Y-%m-%d')
    now_ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    actor = _clean_text(session.get('staff_username'), username)

    conn = sqlite3.connect(client_db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        # 1. WALLET-TO-WALLET FUND TRANSFER (E.G. GCASH -> MAYA + AUTO TRANSFER FEE EXPENSE)
        if action == 'transfer_funds':
            from_wallet = _clean_text(request.form.get('from_wallet'), 'GCash')
            to_wallet = _clean_text(request.form.get('to_wallet'), 'Maya')
            transfer_date = _clean_text(request.form.get('transfer_date'), today_str) or today_str
            amount = round(max(0.0, _safe_float(request.form.get('amount'), 0.0)), 2)
            transfer_fee = round(max(0.0, _safe_float(request.form.get('transfer_fee'), 0.0)), 2)
            ref_no = _clean_text(request.form.get('reference_no'), '')
            notes = _clean_text(request.form.get('notes'), '')

            if from_wallet not in TREASURY_WALLETS or to_wallet not in TREASURY_WALLETS:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Select valid source and destination wallets.')}")
            if from_wallet == to_wallet:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Source and destination wallets must be different.')}")
            if amount <= 0:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Transfer amount must be greater than 0.')}")

            date_compact = transfer_date.replace('-', '')
            trf_id = _next_treasury_seq_id(cursor, 'Wallet_Transfers', 'Transfer_ID', f"TRF-{date_compact}-", pad=3)

            exp_id = ''
            if transfer_fee > 0:
                fee_desc = f"Wallet Transfer Fee: {from_wallet} -> {to_wallet} [{trf_id}]"
                fee_notes = f"Auto-logged transfer fee on PHP {amount:,.2f} fund transfer ({from_wallet} to {to_wallet}). Ref: {ref_no or 'N/A'} | Logged by: {actor}"
                exp_id = _insert_fee_expense_sql(cursor, transfer_date, fee_desc, transfer_fee, from_wallet, fee_notes)

            cursor.execute("""
                INSERT INTO Wallet_Transfers (
                    Transfer_ID, Transfer_Date, From_Wallet, To_Wallet, Amount, Transfer_Fee,
                    Reference_No, Notes, Expense_ID, Recorded_By, Created_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                trf_id, transfer_date, from_wallet, to_wallet, amount, transfer_fee,
                ref_no, notes, exp_id, actor, now_ts
            ))
            conn.execute("COMMIT")
            fee_txt = f" (+ PHP {transfer_fee:,.2f} fee auto-logged to Bank & Transfer Fees; total deducted from {from_wallet}: PHP {amount + transfer_fee:,.2f})" if transfer_fee > 0 else ""
            msg = f"Transfer {trf_id} recorded: PHP {amount:,.2f} moved from {from_wallet} to {to_wallet}{fee_txt}."
            return redirect(f"/portal/{username}?msg={quote(msg)}&alert_type=success")

        # 2. PAY CREDIT CARD BILL (DEFAULT FROM MAYA — ZERO DOUBLE-COUNTING IN EXPENSES)
        elif action == 'pay_credit_card':
            payment_date = _clean_text(request.form.get('payment_date'), today_str) or today_str
            paid_from = _clean_text(request.form.get('paid_from'), 'Maya')
            amount = round(max(0.0, _safe_float(request.form.get('amount'), 0.0)), 2)
            transfer_fee = round(max(0.0, _safe_float(request.form.get('transfer_fee'), 0.0)), 2)
            ref_no = _clean_text(request.form.get('reference_no'), '')
            notes = _clean_text(request.form.get('notes'), '')

            if paid_from not in TREASURY_WALLETS:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Select a valid wallet to pay the credit card bill from.')}")
            if amount <= 0:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Credit card payment amount must be greater than 0.')}")

            date_compact = payment_date.replace('-', '')
            cc_pay_id = _next_treasury_seq_id(cursor, 'Credit_Card_Payments', 'CC_Pay_ID', f"CCP-{date_compact}-", pad=3)

            exp_id = ''
            if transfer_fee > 0:
                fee_desc = f"Credit Card Payment Fee ({paid_from}) [{cc_pay_id}]"
                fee_notes = f"Auto-logged payment/convenience fee on PHP {amount:,.2f} CC bill payment from {paid_from}. Ref: {ref_no or 'N/A'} | Logged by: {actor}"
                exp_id = _insert_fee_expense_sql(cursor, payment_date, fee_desc, transfer_fee, paid_from, fee_notes)

            cursor.execute("""
                INSERT INTO Credit_Card_Payments (
                    CC_Pay_ID, Payment_Date, Amount, Paid_From, Transfer_Fee,
                    Reference_No, Notes, Expense_ID, Recorded_By, Created_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                cc_pay_id, payment_date, amount, paid_from, transfer_fee,
                ref_no, notes, exp_id, actor, now_ts
            ))
            conn.execute("COMMIT")
            fee_txt = f" (+ PHP {transfer_fee:,.2f} fee logged under Bank & Transfer Fees)" if transfer_fee > 0 else ""
            msg = f"Credit Card Payment {cc_pay_id} recorded: PHP {amount:,.2f} paid from {paid_from}{fee_txt}. Unpaid CC bill reduced without double-counting expenses."
            return redirect(f"/portal/{username}?msg={quote(msg)}&alert_type=success")

        # 3. DELETE / UNDO WALLET TRANSFER (+ VOID LINKED FEE EXPENSE IF ANY)
        elif action == 'delete_transfer':
            trf_id = _clean_text(request.form.get('transfer_id'), '')
            cursor.execute("SELECT * FROM Wallet_Transfers WHERE Transfer_ID = ?", (trf_id,))
            row = cursor.fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Transfer record not found.')}")

            exp_id = _clean_text(row['Expense_ID'], '')
            if exp_id:
                cursor.execute(
                    "UPDATE Expenses SET Amount = 0.0, Description = '[VOIDED] ' || Description WHERE Expense_ID = ? AND Description NOT LIKE '[VOIDED]%'",
                    (exp_id,)
                )
            cursor.execute("DELETE FROM Wallet_Transfers WHERE Transfer_ID = ?", (trf_id,))
            conn.execute("COMMIT")
            msg = f"Removed wallet transfer {trf_id} (PHP {_safe_float(row['Amount'], 0.0):,.2f} {row['From_Wallet']} -> {row['To_Wallet']})."
            return redirect(f"/portal/{username}?msg={quote(msg)}&alert_type=warning")

        # 4. DELETE / UNDO CREDIT CARD PAYMENT (+ VOID LINKED FEE EXPENSE IF ANY)
        elif action == 'delete_cc_payment':
            cc_pay_id = _clean_text(request.form.get('cc_pay_id'), '')
            cursor.execute("SELECT * FROM Credit_Card_Payments WHERE CC_Pay_ID = ?", (cc_pay_id,))
            row = cursor.fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return redirect(f"/portal/{username}?error={quote('Credit card payment record not found.')}")

            exp_id = _clean_text(row['Expense_ID'], '')
            if exp_id:
                cursor.execute(
                    "UPDATE Expenses SET Amount = 0.0, Description = '[VOIDED] ' || Description WHERE Expense_ID = ? AND Description NOT LIKE '[VOIDED]%'",
                    (exp_id,)
                )
            cursor.execute("DELETE FROM Credit_Card_Payments WHERE CC_Pay_ID = ?", (cc_pay_id,))
            conn.execute("COMMIT")
            msg = f"Removed Credit Card payment {cc_pay_id} (PHP {_safe_float(row['Amount'], 0.0):,.2f} from {row['Paid_From']})."
            return redirect(f"/portal/{username}?msg={quote(msg)}&alert_type=warning")

        # 5. SAVE OPTIONAL STARTING / OPENING WALLET & PRIOR CC BALANCES
        elif action == 'save_opening_balances':
            payload = {
                'GCash': round(_safe_float(request.form.get('open_gcash'), 0.0), 2),
                'Maya': round(_safe_float(request.form.get('open_maya'), 0.0), 2),
                'Cash': round(_safe_float(request.form.get('open_cash'), 0.0), 2),
                'Bank Transfer': round(_safe_float(request.form.get('open_bank'), 0.0), 2),
                'Credit Card': round(max(0.0, _safe_float(request.form.get('open_cc'), 0.0)), 2),
            }
            cursor.execute(
                "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('wallet_opening_balances_json', ?)",
                (json.dumps(payload),)
            )
            conn.execute("COMMIT")
            return redirect(f"/portal/{username}?msg={quote('Saved starting wallet and prior credit card balances.')}&alert_type=success")

        else:
            conn.execute("ROLLBACK")
            return redirect(f"/portal/{username}?error={quote('Unsupported treasury action.')}")

    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return redirect(f"/portal/{username}?error={quote(f'Treasury error: {str(exc)}')}")
    finally:
        conn.close()


@app.route('/portal/<username>')
def client_portal(username):
    username = username.lower().strip()
    
    if session.get('logged_in_user') != username: 
        return redirect('/login')

    # Security Lock: Staff roles are blocked from the backend and routed to Counter POS
    if session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
        return redirect(f"/portal/{username}/pos")

    client_db_path = f"data/client_{username}.db"
    client_db = InventoryDB(client_db_path)
    
    # 1. Fetch Structural Data Foundations
    products_df = client_db.get_all_products()
    total_products = len(products_df) if not products_df.empty else 0
    
    inventory_df = client_db.get_inventory_status()
    low_stock_count = len(inventory_df[inventory_df['Status'] == 'Low Stock']) if not inventory_df.empty else 0
    
    # 2. Date Filter Parsing Controls
    selected_period = request.args.get('period', 'this_month')
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')
    
    now = datetime.datetime.now()
    today_start = now.date()
    today_str = today_start.strftime("%Y-%m-%d")
    
    if selected_period == 'today':
        start_bound = pd.to_datetime(today_start)
        end_bound = pd.to_datetime(today_start) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period == 'this_week':
        start_bound = pd.to_datetime(today_start - datetime.timedelta(days=today_start.weekday()))
        end_bound = start_bound + pd.Timedelta(days=7) - pd.Timedelta(seconds=1)
    elif selected_period == 'custom' and start_date_str and end_date_str:
        try:
            start_bound = pd.to_datetime(start_date_str)
            end_bound = pd.to_datetime(end_date_str) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        except Exception:
            selected_period = 'this_month'
            start_bound = pd.to_datetime(datetime.date(now.year, now.month, 1))
            end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    else:
        selected_period = 'this_month'
        start_bound = pd.to_datetime(datetime.date(now.year, now.month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

    formatted_start_str = start_bound.strftime("%Y-%m-%d")
    formatted_end_str = end_bound.strftime("%Y-%m-%d")

    # 3. Process POS Sales + Wholesale Distribution Streams & Formulate Unified Timeline Graph
    sales_df = client_db.read_tab('Sales')
    total_revenue = 0.0
    chart_labels = []
    chart_data = []
    sales_count = 0
    theoretical_cogs = 0.0
    timeline_buckets = defaultdict(float)

    if not sales_df.empty and 'Total_Amount' in sales_df.columns:
        sales_df['Total_Amount'] = pd.to_numeric(sales_df['Total_Amount'], errors='coerce').fillna(0.0)
        
        date_candidates = ['Sale_Date', 'sale_date', 'Sales_Date', 'Date', 'date', 'created_at', 'timestamp', 'transaction_date', 'DateTime']
        sales_df['Parsed_Date'] = pd.NaT
        for col in date_candidates:
            if col in sales_df.columns:
                parsed_col = pd.to_datetime(sales_df[col], errors='coerce')
                sales_df['Parsed_Date'] = sales_df['Parsed_Date'].fillna(parsed_col)

        if sales_df['Parsed_Date'].notna().any():
            filtered_sales = sales_df[(sales_df['Parsed_Date'] >= start_bound) & (sales_df['Parsed_Date'] <= end_bound)].copy()
        else:
            filtered_sales = sales_df.copy()

        total_revenue += float(filtered_sales['Total_Amount'].sum())
        sales_count += len(filtered_sales)
        
        if not filtered_sales.empty and sales_df['Parsed_Date'].notna().any():
            filtered_sales = filtered_sales.sort_values('Parsed_Date')
            if selected_period == 'today':
                filtered_sales['Hour_Num'] = filtered_sales['Parsed_Date'].dt.hour
                for h_key, h_val in filtered_sales.groupby('Hour_Num')['Total_Amount'].sum().items():
                    timeline_buckets[int(h_key)] += float(h_val)
            else:
                filtered_sales['Date_Only'] = filtered_sales['Parsed_Date'].dt.date
                for d_key, d_val in filtered_sales.groupby('Date_Only')['Total_Amount'].sum().items():
                    timeline_buckets[d_key] += float(d_val)

        if not filtered_sales.empty:
            conn = sqlite3.connect(client_db_path, timeout=20.0)
            cursor = conn.cursor()

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
            prod_recipe_map = defaultdict(list)
            if cursor.fetchone():
                cursor.execute("SELECT Product_ID, Ingredient_ID, Quantity_Required FROM Recipes")
                for pid, iid, rqty in cursor.fetchall():
                    prod_recipe_map[str(pid)].append((str(iid), float(rqty or 0.0)))

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifier_Recipes'")
            mod_recipe_map = defaultdict(list)
            if cursor.fetchone():
                cursor.execute("SELECT Modifier_ID, Ingredient_ID, Quantity_Required FROM Modifier_Recipes")
                for mid, iid, rqty in cursor.fetchall():
                    mod_recipe_map[str(mid)].append((str(iid), float(rqty or 0.0)))

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Ingredients'")
            ing_cost_map = {}
            if cursor.fetchone():
                cursor.execute("SELECT Ingredient_ID, Cost_Per_Unit FROM Ingredients")
                for iid, cpu in cursor.fetchall():
                    ing_cost_map[str(iid)] = float(cpu or 0.0)

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Products'")
            prod_cost_map = {}
            if cursor.fetchone():
                cursor.execute("SELECT Product_ID, Cost_Price FROM Products")
                for pid, cp in cursor.fetchall():
                    prod_cost_map[str(pid)] = float(cp or 0.0)

            conn.close()

            for _, s_row in filtered_sales.iterrows():
                item_id = str(s_row.get('Product_ID', '')).strip()
                try:
                    qty_sold = float(s_row.get('Quantity', 0.0) or 0.0)
                except (ValueError, TypeError):
                    qty_sold = 0.0

                if qty_sold == 0:
                    continue

                if item_id in prod_recipe_map and len(prod_recipe_map[item_id]) > 0:
                    for iid, req_qty in prod_recipe_map[item_id]:
                        theoretical_cogs += qty_sold * req_qty * ing_cost_map.get(iid, 0.0)
                elif item_id in mod_recipe_map and len(mod_recipe_map[item_id]) > 0:
                    for iid, req_qty in mod_recipe_map[item_id]:
                        theoretical_cogs += qty_sold * req_qty * ing_cost_map.get(iid, 0.0)
                elif item_id in prod_cost_map and prod_cost_map[item_id] > 0:
                    theoretical_cogs += qty_sold * prod_cost_map[item_id]

    # 3B. Merge Wholesale Distribution Orders (Confirmed / Delivered) into Revenue, COGS, Orders & Chart
    try:
        d_conn = sqlite3.connect(client_db_path, timeout=20.0)
        d_cur = d_conn.cursor()
        d_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Orders'")
        if d_cur.fetchone():
            d_cur.execute("""
                SELECT Order_Date, Created_At, Grand_Total, Total_COGS, Status
                FROM Dist_Orders
                WHERE Status IN ('Confirmed', 'Partially Delivered', 'Delivered')
            """)
            dist_rows = d_cur.fetchall()
            for o_date, c_at, g_total, t_cogs, _status in dist_rows:
                parsed_dt = pd.to_datetime(o_date, errors='coerce')
                if pd.isna(parsed_dt):
                    parsed_dt = pd.to_datetime(c_at, errors='coerce')
                if pd.isna(parsed_dt):
                    continue
                if start_bound <= parsed_dt <= end_bound:
                    rev_val = float(g_total or 0.0)
                    cogs_val = float(t_cogs or 0.0)
                    total_revenue += rev_val
                    theoretical_cogs += cogs_val
                    sales_count += 1
                    if selected_period == 'today':
                        parsed_ts = pd.to_datetime(c_at, errors='coerce')
                        hour_key = int(parsed_ts.hour) if pd.notna(parsed_ts) else 12
                        timeline_buckets[hour_key] += rev_val
                    else:
                        timeline_buckets[parsed_dt.date()] += rev_val
        d_conn.close()
    except Exception:
        pass

    total_revenue = round(float(total_revenue), 2)
    theoretical_cogs = round(float(theoretical_cogs), 2)

    if timeline_buckets:
        if selected_period == 'today':
            for h_key in sorted(timeline_buckets.keys()):
                chart_labels.append(datetime.time(h_key, 0).strftime('%I:%M %p'))
                chart_data.append(round(float(timeline_buckets[h_key]), 2))
        else:
            for d_key in sorted(timeline_buckets.keys()):
                chart_labels.append(d_key.strftime('%b %d'))
                chart_data.append(round(float(timeline_buckets[d_key]), 2))

    if not chart_labels:
        chart_labels = ['08:00 AM', '12:00 PM', '04:00 PM', '08:00 PM'] if selected_period == 'today' else ['Period Start', 'Period End']
        chart_data = [0.0, 0.0, 0.0, 0.0] if selected_period == 'today' else [0.0, 0.0]

    # 4. Process Expenses Matrix
    expenses_df = client_db.read_tab('Expenses')
    total_expenses = 0.0
    expense_categories = []
    expense_values = []
    
    if not expenses_df.empty and 'Amount' in expenses_df.columns:
        expenses_df['Amount'] = pd.to_numeric(expenses_df['Amount'], errors='coerce').fillna(0.0)
        possible_date_cols_exp = ['Expense_Date', 'Date', 'expense_date', 'date', 'created_at', 'timestamp']
        date_col_exp = next((col for col in possible_date_cols_exp if col in expenses_df.columns), None)
        
        if date_col_exp:
            expenses_df['Parsed_Date'] = pd.to_datetime(expenses_df[date_col_exp], errors='coerce')
            filtered_exp = expenses_df[(expenses_df['Parsed_Date'] >= start_bound) & (expenses_df['Parsed_Date'] <= end_bound)]
            total_expenses = float(filtered_exp['Amount'].sum())
            
            if not filtered_exp.empty:
                cat_group = filtered_exp.groupby('Category')['Amount'].sum()
                expense_categories = list(cat_group.index)
                expense_values = [float(v) for v in cat_group.values]
        else:
            total_expenses = float(expenses_df['Amount'].sum())
            cat_group = expenses_df.groupby('Category')['Amount'].sum()
            expense_categories = list(cat_group.index)
            expense_values = [float(v) for v in cat_group.values]

    # 4B. Credit Card Payable & Digital Wallet Treasury Snapshot (All-Time Running Balances)
    treasury = compute_treasury_snapshot(client_db_path, start_bound=start_bound, end_bound=end_bound)

    # 5. Strategic Menu Engineering Matrix
    menu_engineering_list = []
    if not products_df.empty:
        products_df['Selling_Price'] = pd.to_numeric(products_df['Selling_Price'], errors='coerce').fillna(0.0)
        products_df['Cost_Price'] = pd.to_numeric(products_df['Cost_Price'], errors='coerce').fillna(0.0)
        products_df['Margin_Amt'] = products_df['Selling_Price'] - products_df['Cost_Price']
        
        avg_margin = products_df['Margin_Amt'].mean() if len(products_df) > 0 else 0.0
        
        item_sales_map = {}
        avg_volume = 1.0
        
        if not sales_df.empty and 'Product_ID' in sales_df.columns:
            item_sales_map = sales_df['Product_ID'].value_counts().to_dict()
            if len(products_df) > 0:
                avg_volume = max(sum(item_sales_map.values()) / len(products_df), 1.0)
            
        for _, row in products_df.iterrows():
            prod_id = row.get('Product_ID', '')
            prod_name = row.get('Product_Name', 'Unknown Item')
            margin_amt = float(row['Margin_Amt'])
            
            sales_volume = int(item_sales_map.get(prod_id, 0))
            
            if margin_amt >= avg_margin and sales_volume >= avg_volume:
                classification = "Star"
                strategy = "Core Pillar: Maintain Quality & Position"
                badge_class = "success"
            elif margin_amt >= avg_margin and sales_volume < avg_volume:
                classification = "Push More"
                strategy = "Puzzle: Needs Staff Upselling & Promo"
                badge_class = "info"
            elif margin_amt < avg_margin and sales_volume >= avg_volume:
                classification = "Plowhorse"
                strategy = "Volume Driver: Adjust Price or Portions"
                badge_class = "warning"
            else:
                classification = "Dog"
                strategy = "Underperformer: Review or Phase Out"
                badge_class = "danger"
                
            menu_engineering_list.append({
                'name': prod_name,
                'category': row.get('Category', 'General'),
                'volume': sales_volume,
                'classification': classification,
                'strategy': strategy,
                'badge': badge_class,
                'price': float(row['Selling_Price'])
            })
            
    menu_engineering_list = sorted(menu_engineering_list, key=lambda x: x['volume'], reverse=True)[:10]

    # 6. Real-Time Operational Activity Stream
    logbook_stream = []
    total_waste_cost = 0.0
    
    audit_log_df = client_db.read_tab('Inventory_Audit_Log')
    if audit_log_df is None or audit_log_df.empty:
        audit_log_df = client_db.read_tab('Inventory_Log')

    ingredients_pool = client_db.read_tab('Ingredients')
    ing_cost_lookup = {}
    if ingredients_pool is not None and not ingredients_pool.empty:
        ing_cost_lookup = dict(zip(
            ingredients_pool['Ingredient_Name'].astype(str).str.strip().str.lower(),
            pd.to_numeric(ingredients_pool.get('Cost_Per_Unit', 0.0), errors='coerce').fillna(0.0)
        ))

    if audit_log_df is not None and not audit_log_df.empty:
        possible_audit_date_cols = ['Date', 'Log_Date', 'timestamp', 'created_at', 'sales_date', 'DateTime']
        audit_date_col = next((col for col in possible_audit_date_cols if col in audit_log_df.columns), None)

        if audit_date_col:
            audit_log_df['Parsed_Date'] = pd.to_datetime(audit_log_df[audit_date_col], errors='coerce')
            filtered_audit_df = audit_log_df[(audit_log_df['Parsed_Date'] >= start_bound) & (audit_log_df['Parsed_Date'] <= end_bound)].copy()
        else:
            filtered_audit_df = audit_log_df.copy()

        grouped_events = OrderedDict()

        for _, row in filtered_audit_df.iterrows():
            audit_id = str(row.get('Audit_ID', row.get('Type', ''))).strip().upper()
            notes_str = str(row.get('Notes', row.get('Reason', 'Routine process record.'))).strip()
            item_ref = str(row.get('Ingredient_Name', row.get('Ingredient_ID', row.get('Item_Name', 'Stock Line')))).strip()
            
            qty_val = row.get('Variance', row.get('Quantity_Changed', row.get('Quantity', 0)))
            try:
                qty_acted = float(qty_val or 0)
            except Exception:
                qty_acted = 0.0

            is_waste_event = (
                audit_id.startswith('WST') or 
                audit_id.startswith('PRD') or 
                (audit_id.startswith('AUD') and qty_acted < 0)
            )
            if is_waste_event:
                clean_ing_name = item_ref.strip().lower()
                cpu = float(ing_cost_lookup.get(clean_ing_name, 0.0))
                total_waste_cost += (abs(qty_acted) * cpu)

            parsed_log_date = row.get('Parsed_Date') if 'Parsed_Date' in row else None
            if pd.notnull(parsed_log_date):
                time_stamp_str = parsed_log_date.strftime("%b %d, %I:%M %p")
            else:
                log_date_raw = str(row.get('Date', row.get('Log_Date', '')))
                try:
                    time_stamp_str = pd.to_datetime(log_date_raw).strftime("%b %d, %I:%M %p")
                except Exception:
                    time_stamp_str = "Today, On Shift"

            if audit_id and audit_id not in ['NONE', 'NAN', '']:
                group_key = audit_id
            else:
                group_key = f"{time_stamp_str}_{notes_str[:30]}"

            if group_key not in grouped_events:
                is_pos_sale = (
                    audit_id.startswith('POS') or 
                    audit_id.startswith('SAL') or 
                    audit_id.startswith('MOD') or 
                    'POS' in notes_str or 
                    ('Product ' in notes_str and 'Product Waste' not in notes_str)
                )
                is_dist_sale = (
                    audit_id.startswith('DST') or
                    'Wholesale DR ' in notes_str
                )
                is_dist_restore = (
                    audit_id.startswith('DSR') or
                    'Cancelled DR ' in notes_str
                )
                is_manual_waste = (
                    audit_id.startswith('WST') or 
                    'Product Waste:' in notes_str or 
                    'Reason:' in notes_str or 
                    'SPOIL' in audit_id or 
                    'WASTE' in audit_id
                )
                is_prep = (
                    audit_id.startswith('PRP') or 
                    'PREP' in audit_id or 
                    'Consumed to manufacture' in notes_str or 
                    'Yielded output' in notes_str
                )
                is_void = (
                    audit_id.startswith('VOID') or 
                    'VOID' in notes_str
                )
                is_audit_deficit = audit_id.startswith('AUD') and qty_acted < 0
                is_audit_surplus = audit_id.startswith('AUD') and qty_acted >= 0

                if is_void or is_dist_restore:
                    badge_color = "warning"
                    log_type = "DR CANCEL RESTORE" if is_dist_restore else "VOID RESTORE"
                elif is_dist_sale:
                    badge_color = "info"
                    log_type = "WHOLESALE DR"
                elif is_pos_sale:
                    badge_color = "primary"
                    log_type = "POS SALE"
                elif is_audit_deficit:
                    badge_color = "danger"
                    log_type = "SHRINKAGE"
                elif is_manual_waste:
                    badge_color = "danger"
                    log_type = "SPOILAGE"
                elif is_prep:
                    badge_color = "warning"
                    log_type = "KITCHEN PREP"
                elif qty_acted > 0 or audit_id.startswith('RCV') or is_audit_surplus:
                    badge_color = "success"
                    log_type = "STOCK INTAKE" if audit_id.startswith('RCV') else "AUDIT SURPLUS"
                else:
                    badge_color = "danger" if qty_acted < 0 else "success"
                    log_type = "ADJUSTMENT"

                commentary = ""
                if "POS Depletion:" in notes_str:
                    parts = notes_str.split('|')
                    sold_item = parts[0].replace("POS Depletion:", "").strip()
                    event_title = f"POS Depletion for {sold_item}"
                    if len(parts) > 1:
                        commentary = "|".join(parts[1:]).strip()
                elif "VOID RESTORE:" in notes_str:
                    parts = notes_str.split('|')
                    event_title = parts[0].strip()
                    if len(parts) > 1:
                        commentary = "|".join(parts[1:]).strip()
                elif is_dist_sale:
                    event_title = f"Wholesale Stock Out for {item_ref}"
                    commentary = notes_str
                elif is_dist_restore:
                    event_title = f"Wholesale Stock Restored for {item_ref}"
                    commentary = notes_str
                elif is_pos_sale:
                    event_title = f"POS Depletion for Order {audit_id}"
                    commentary = notes_str
                elif is_audit_deficit:
                    event_title = f"Audit Discrepancy Deficit for {item_ref}"
                    commentary = notes_str
                elif is_audit_surplus:
                    event_title = f"Audit Discrepancy Surplus for {item_ref}"
                    commentary = notes_str
                elif is_manual_waste:
                    event_title = f"Spoilage Event recorded for {item_ref}"
                    commentary = notes_str
                elif is_prep:
                    event_title = f"Kitchen Prep batch finalized for {item_ref}"
                    commentary = notes_str
                elif qty_acted > 0 or audit_id.startswith('RCV'):
                    event_title = f"Stock level addition logged for {item_ref}"
                    commentary = notes_str
                else:
                    event_title = f"Stock level adjustment for {item_ref}"
                    commentary = notes_str

                grouped_events[group_key] = {
                    'event_id': group_key,
                    'timestamp': time_stamp_str,
                    'type': log_type,
                    'title': event_title,
                    'user': str(row.get('Updated_By', row.get('User', 'Floor Terminal'))).title(),
                    'badge': badge_color,
                    'notes': commentary,
                    'depleted_items': []
                }

            grouped_events[group_key]['depleted_items'].append({
                'name': item_ref,
                'quantity': f"{qty_acted:+,g}" if qty_acted != 0 else "0"
            })

        logbook_stream = list(reversed(list(grouped_events.values())))[:30]

    total_waste_cost = round(total_waste_cost, 2)

    return render_template(
        'dashboard.html', username=username, total_products=total_products,
        total_revenue=total_revenue, low_stock_count=low_stock_count, total_expenses=total_expenses,
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', ''),
        today_str=today_str,
        current_period=selected_period,
        start_date=formatted_start_str,
        end_date=formatted_end_str,
        chart_labels=chart_labels,
        chart_data=chart_data,
        expense_categories=expense_categories,
        expense_values=expense_values,
        menu_matrix=menu_engineering_list,
        logbook=logbook_stream,
        sales_count=sales_count,
        theoretical_cogs=theoretical_cogs,
        total_waste=total_waste_cost,
        treasury=treasury,
        treasury_wallets=TREASURY_WALLETS
    )

@app.route('/portal/<username>/audit-log')
def audit_log(username):
    username = username.lower().strip()
    
    if session.get('logged_in_user') != username: 
        return redirect('/login')

    if session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
        flash('Unauthorized access to Audit Logs.', 'danger')
        return redirect(f"/portal/{username}")

    client_db_path = f"data/client_{username}.db"
    client_db = InventoryDB(client_db_path)

    selected_period = request.args.get('period', 'this_month')
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')

    now = datetime.datetime.now()
    today_start = now.date()

    start_bound = None
    end_bound = None

    if selected_period == 'today':
        start_bound = pd.to_datetime(today_start)
        end_bound = pd.to_datetime(today_start) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period == 'this_week':
        start_bound = pd.to_datetime(today_start - datetime.timedelta(days=today_start.weekday()))
        end_bound = start_bound + pd.Timedelta(days=7) - pd.Timedelta(seconds=1)
    elif selected_period == 'this_month':
        start_bound = pd.to_datetime(datetime.date(now.year, now.month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period == 'custom' and start_date_str and end_date_str:
        try:
            start_bound = pd.to_datetime(start_date_str)
            end_bound = pd.to_datetime(end_date_str) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        except Exception:
            selected_period = 'all'
            start_bound = None
            end_bound = None
    elif selected_period == 'all':
        start_bound = None
        end_bound = None
    else:
        selected_period = 'this_month'
        start_bound = pd.to_datetime(datetime.date(now.year, now.month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

    formatted_start_str = start_bound.strftime("%Y-%m-%d") if start_bound is not None else ""
    formatted_end_str = end_bound.strftime("%Y-%m-%d") if end_bound is not None else ""

    audit_log_df = client_db.read_tab('Inventory_Audit_Log')
    if audit_log_df is None or audit_log_df.empty:
        audit_log_df = client_db.read_tab('Inventory_Log')

    logs = []
    if audit_log_df is not None and not audit_log_df.empty:
        possible_date_cols = ['Date', 'Log_Date', 'timestamp', 'created_at', 'sales_date']
        date_col = next((col for col in possible_date_cols if col in audit_log_df.columns), None)

        if date_col and start_bound is not None and end_bound is not None:
            audit_log_df['Parsed_Date'] = pd.to_datetime(audit_log_df[date_col], errors='coerce')
            filtered_df = audit_log_df[(audit_log_df['Parsed_Date'] >= start_bound) & (audit_log_df['Parsed_Date'] <= end_bound)].drop(columns=['Parsed_Date'], errors='ignore')
        else:
            filtered_df = audit_log_df.copy()

        logs = filtered_df.to_dict(orient='records')
        logs.reverse()

    return render_template(
        'audit_log.html', 
        username=username, 
        logs=logs,
        current_period=selected_period,
        start_date=start_date_str if start_date_str else formatted_start_str,
        end_date=end_date_str if end_date_str else formatted_end_str
    )

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5000, debug=True, use_reloader=False)
