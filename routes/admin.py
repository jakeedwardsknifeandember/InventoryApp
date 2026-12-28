# routes/admin.py - Master SaaS Platform Controller, Client Provisioning & Multi-Tenant Orchestrator
# Upgraded: Database-backed hashed Platform_Admins credentials (editable/rotatable from Partner HQ Super Admin),
# per-account Can_Delete_Tenants guardrail for hired support staff, zero plaintext secrets required in code.
from flask import Blueprint, render_template, request, redirect, session, flash, send_file
from werkzeug.security import generate_password_hash, check_password_hash
from modules.database import InventoryDB
from datetime import datetime
import pandas as pd
import sqlite3
import os

admin_bp = Blueprint('admin', __name__)
USER_DB_PATH = "data/users.db"

# Initial bootstrap defaults used ONLY once when Platform_Admins table is empty.
# After first boot, manage/rotate usernames & passwords inside Partner HQ -> Client Stores -> /admin Support Logins.
DEFAULT_BOOTSTRAP_ADMIN_USERNAME = os.environ.get("KE_ADMIN_USERNAME", "admin").strip().lower() or "admin"
DEFAULT_BOOTSTRAP_ADMIN_PASSWORD = os.environ.get("KE_ADMIN_PASSWORD", "KnifeAndEmberAdmin2026!")

VALID_BUSINESS_MODES = ('cafe', 'distribution', 'hybrid')


def normalize_business_mode(val, default='hybrid'):
    """Defensively normalizes tenant business_mode into 'cafe', 'distribution', or 'hybrid'."""
    if val is None:
        return default
    cleaned = (
        str(val).strip().lower()
        .replace('\u2018', "'")
        .replace('\u2019', "'")
        .replace('\u201c', '"')
        .replace('\u201d', '"')
    )
    if cleaned in VALID_BUSINESS_MODES:
        return cleaned
    return default


def ensure_platform_admins_table(conn):
    """Creates and idempotently seeds hashed Platform_Admins credentials inside data/users.db."""
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Platform_Admins (
            Admin_ID TEXT PRIMARY KEY,
            Username TEXT UNIQUE NOT NULL,
            Display_Name TEXT NOT NULL,
            Role_Label TEXT DEFAULT 'Support Admin',
            Password_Hash TEXT NOT NULL,
            Can_Delete_Tenants INTEGER DEFAULT 0,
            Active TEXT DEFAULT 'Yes',
            Last_Login TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)
    cursor.execute("SELECT COUNT(*) FROM Platform_Admins")
    if cursor.fetchone()[0] == 0:
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute("""
            INSERT INTO Platform_Admins (
                Admin_ID, Username, Display_Name, Role_Label, Password_Hash,
                Can_Delete_Tenants, Active, Last_Login, Created_At, Updated_At
            ) VALUES (?, ?, ?, ?, ?, 1, 'Yes', '', ?, ?)
        """, (
            'ADM-001',
            DEFAULT_BOOTSTRAP_ADMIN_USERNAME,
            'Master Platform Admin',
            'Root Console Admin',
            generate_password_hash(DEFAULT_BOOTSTRAP_ADMIN_PASSWORD),
            now_str,
            now_str
        ))


def get_users_db_connection():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(USER_DB_PATH, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            database_file TEXT NOT NULL,
            subscription_status TEXT NOT NULL,
            business_mode TEXT NOT NULL DEFAULT 'hybrid'
        )
    """)
    cursor.execute("PRAGMA table_info(users)")
    cols = {row[1] for row in cursor.fetchall()}
    if 'business_mode' not in cols:
        cursor.execute("ALTER TABLE users ADD COLUMN business_mode TEXT NOT NULL DEFAULT 'hybrid'")
    ensure_platform_admins_table(conn)
    conn.commit()
    return conn


def _get_active_admin_session():
    """
    Validates current standalone /admin session live against Platform_Admins in users.db.
    Ensures disabling an account or revoking Can_Delete_Tenants from Partner HQ takes effect immediately.
    """
    if not session.get('is_admin'):
        return None
    admin_id = str(session.get('admin_id') or '').strip()
    if not admin_id:
        session.pop('is_admin', None)
        return None

    conn = get_users_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM Platform_Admins WHERE Admin_ID = ?", (admin_id,))
        row = cur.fetchone()
    finally:
        conn.close()

    if not row or str(row['Active'] or 'Yes').strip().upper() != 'YES':
        session.pop('is_admin', None)
        session.pop('admin_id', None)
        session.pop('admin_username', None)
        session.pop('admin_display_name', None)
        session.pop('admin_can_delete', None)
        return None

    session['admin_username'] = row['Username']
    session['admin_display_name'] = row['Display_Name']
    session['admin_can_delete'] = bool(int(row['Can_Delete_Tenants'] or 0))
    return dict(row)


def get_tenant_business_mode(username):
    """Fetches a tenant's live business_mode from data/users.db with graceful failover to 'hybrid'."""
    clean_user = str(username or '').strip().lower()
    if not clean_user:
        return 'hybrid'
    try:
        conn = get_users_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT business_mode FROM users WHERE LOWER(username) = ?", (clean_user,))
        row = cursor.fetchone()
        conn.close()
        if row:
            return normalize_business_mode(row[0], 'hybrid')
    except Exception:
        pass
    return 'hybrid'


def seed_client_database(db_path, username, business_mode='hybrid'):
    """Provisions and seeds all required operational tables for a newly registered tenant."""
    business_mode = normalize_business_mode(business_mode, 'hybrid')
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Products (
            Product_ID TEXT PRIMARY KEY,
            Product_Name TEXT,
            Parent_Item TEXT,
            Variant_Name TEXT,
            Category TEXT,
            Selling_Price REAL DEFAULT 0.0,
            Cost_Price REAL DEFAULT 0.0,
            Margin_Percentage REAL DEFAULT 0.0,
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Ingredients (
            Ingredient_ID TEXT PRIMARY KEY,
            Ingredient_Name TEXT,
            Brand TEXT DEFAULT '',
            Unit TEXT,
            Category TEXT,
            Ingredient_Type TEXT DEFAULT 'RAW',
            Purchase_Unit TEXT DEFAULT 'pack',
            Current_Stock REAL DEFAULT 0.0,
            Min_Stock REAL DEFAULT 0.0,
            Purchase_Cost REAL DEFAULT 0.0,
            Pack_Size REAL DEFAULT 1.0,
            Cost_Per_Unit REAL DEFAULT 0.0,
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Recipes (
            Recipe_ID TEXT PRIMARY KEY,
            Product_ID TEXT,
            Ingredient_ID TEXT,
            Quantity_Required REAL DEFAULT 0.0,
            Unit TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Prep_Recipes (
            Prep_Recipe_ID TEXT PRIMARY KEY,
            Prepped_Ingredient_ID TEXT,
            Raw_Ingredient_ID TEXT,
            Quantity_Required REAL DEFAULT 0.0,
            Unit TEXT,
            Batch_Yield REAL DEFAULT 1.0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Modifiers (
            Modifier_ID TEXT PRIMARY KEY,
            Modifier_Name TEXT,
            Category TEXT,
            Price REAL DEFAULT 0.0,
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Modifier_Recipes (
            Modifier_Recipe_ID TEXT PRIMARY KEY,
            Modifier_ID TEXT,
            Ingredient_ID TEXT,
            Quantity_Required REAL DEFAULT 0.0,
            Unit TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Categories (
            Category_ID TEXT PRIMARY KEY,
            Category_Name TEXT UNIQUE,
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Sales (
            Sale_ID TEXT PRIMARY KEY,
            Sale_Date TEXT,
            Sale_Time TEXT,
            Product_ID TEXT,
            Product_Name TEXT,
            Quantity REAL,
            Price REAL,
            Total_Amount REAL,
            Reason TEXT,
            Recorded_By TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Expenses (
            Expense_ID TEXT PRIMARY KEY,
            Date TEXT,
            Category TEXT,
            Description TEXT,
            Amount REAL,
            Recorded_By TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Inventory_Audit_Log (
            Audit_ID TEXT,
            Date TEXT,
            Ingredient_Name TEXT,
            Theoretical REAL,
            Physical REAL,
            Variance REAL,
            Notes TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Cash_Drawer_Logs (
            Drawer_Tx_ID TEXT PRIMARY KEY,
            Batch_ID TEXT,
            Date TEXT,
            Time TEXT,
            Starting_Float REAL DEFAULT 0.0,
            Cash_Sales REAL DEFAULT 0.0,
            Cash_Paid_Outs REAL DEFAULT 0.0,
            Expected_Cash REAL DEFAULT 0.0,
            Actual_Counted_Cash REAL DEFAULT 0.0,
            Discrepancy_Over_Short REAL DEFAULT 0.0,
            GCash_Sales REAL DEFAULT 0.0,
            Maya_Sales REAL DEFAULT 0.0,
            Card_Sales REAL DEFAULT 0.0,
            Grab_Gross REAL DEFAULT 0.0,
            Grab_Commission REAL DEFAULT 0.0,
            Grab_Net REAL DEFAULT 0.0,
            Foodpanda_Gross REAL DEFAULT 0.0,
            Foodpanda_Commission REAL DEFAULT 0.0,
            Foodpanda_Net REAL DEFAULT 0.0,
            Total_Settled_Tenders REAL DEFAULT 0.0,
            Tender_Variance REAL DEFAULT 0.0,
            Explanation_Notes TEXT,
            Recorded_By TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Staff_Accounts (
            Staff_ID TEXT PRIMARY KEY,
            Full_Name TEXT,
            Display_Name TEXT,
            Username TEXT UNIQUE,
            Password TEXT,
            PIN TEXT DEFAULT '1234',
            Role TEXT,
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)

    cursor.execute("INSERT OR IGNORE INTO Store_Settings VALUES ('enforce_blind_count', 'yes')")
    cursor.execute("INSERT OR IGNORE INTO Store_Settings VALUES ('variance_alert_pct', '2.0')")
    cursor.execute("INSERT OR IGNORE INTO Store_Settings VALUES ('variance_alert_value', '100.0')")

    if business_mode == 'distribution':
        starter_cats = ['Distribution / Supplies', 'Dairy', 'Syrups & Sauces', 'Coffee & Tea', 'Packaging', 'General']
    else:
        starter_cats = ['Espresso Based', 'Non Coffee Based', 'Appetizer', 'Rice Meal', 'Pasta', 'Pizza']
    for idx, c in enumerate(starter_cats, start=1):
        cursor.execute("INSERT OR IGNORE INTO Categories (Category_ID, Category_Name, Active) VALUES (?, ?, 'Yes')", (f"CAT{idx:03d}", c))

    conn.commit()
    conn.close()


@admin_bp.route('/admin', methods=['GET'])
def admin_root():
    if _get_active_admin_session():
        return redirect('/admin/dashboard')
    return redirect('/admin/login')


@admin_bp.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if _get_active_admin_session():
        return redirect('/admin/dashboard')

    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')

        conn = get_users_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Platform_Admins WHERE LOWER(Username) = ?", (username,))
            row = cur.fetchone()
            if row and str(row['Active'] or 'Yes').strip().upper() == 'YES' and check_password_hash(row['Password_Hash'], password):
                now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                cur.execute("UPDATE Platform_Admins SET Last_Login = ? WHERE Admin_ID = ?", (now_str, row['Admin_ID']))
                conn.commit()
                session['is_admin'] = True
                session['admin_id'] = row['Admin_ID']
                session['admin_username'] = row['Username']
                session['admin_display_name'] = row['Display_Name']
                session['admin_can_delete'] = bool(int(row['Can_Delete_Tenants'] or 0))
                return redirect('/admin/dashboard')
            else:
                error = "Invalid platform admin credentials or account disabled."
        finally:
            conn.close()

    return render_template('admin_login.html', error=error)


@admin_bp.route('/admin/dashboard')
def admin_dashboard():
    active_admin = _get_active_admin_session()
    if not active_admin:
        return redirect('/admin/login')

    conn = get_users_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT username, password, database_file, subscription_status, business_mode FROM users ORDER BY username ASC")
    records = cursor.fetchall()
    conn.close()

    total_storage_bytes = 0
    users = []
    for row in records:
        uname = row[0]
        db_file = row[2]
        file_size_kb = 0.0
        product_count = 0
        ingredient_count = 0

        if os.path.exists(db_file):
            size_b = os.path.getsize(db_file)
            total_storage_bytes += size_b
            file_size_kb = round(size_b / 1024.0, 1)

            try:
                c_conn = sqlite3.connect(db_file, timeout=5.0)
                c_cursor = c_conn.cursor()
                c_cursor.execute("SELECT COUNT(*) FROM Products")
                product_count = c_cursor.fetchone()[0]
                c_cursor.execute("SELECT COUNT(*) FROM Ingredients")
                ingredient_count = c_cursor.fetchone()[0]
                c_conn.close()
            except Exception:
                pass

        users.append({
            'username': uname,
            'password': row[1],
            'database': db_file,
            'status': row[3],
            'business_mode': normalize_business_mode(row[4], 'hybrid'),
            'size_kb': file_size_kb,
            'product_count': product_count,
            'ingredient_count': ingredient_count
        })

    total_storage_mb = round(total_storage_bytes / (1024.0 * 1024.0), 2)
    active_tenants = len([u for u in users if u['status'] == 'Active'])

    return render_template(
        'admin_dashboard.html',
        users=users,
        total_tenants=len(users),
        active_tenants=active_tenants,
        total_storage_mb=total_storage_mb,
        admin_user=active_admin,
        can_delete_tenants=bool(int(active_admin.get('Can_Delete_Tenants') or 0))
    )


@admin_bp.route('/admin/create_client', methods=['POST'])
def create_client():
    if not _get_active_admin_session():
        return redirect('/admin/login')

    raw_username = request.form.get('username', '').lower().strip()
    password = request.form.get('password', '').strip()
    status = request.form.get('status', 'Active').strip() or 'Active'
    business_mode = normalize_business_mode(request.form.get('business_mode', 'hybrid'), 'hybrid')

    clean_username = "".join(c for c in raw_username if c.isalnum() or c in ['_', '-'])

    if clean_username and password:
        client_db_path = f"data/client_{clean_username}.db"

        conn = get_users_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO users (username, password, database_file, subscription_status, business_mode) VALUES (?, ?, ?, ?, ?)",
            (clean_username, password, client_db_path, status, business_mode)
        )
        conn.commit()
        conn.close()

        seed_client_database(client_db_path, clean_username, business_mode=business_mode)
        flash(f"Tenant client '{clean_username}' successfully provisioned ({business_mode.upper()} mode).", 'success')

    return redirect('/admin/dashboard')


@admin_bp.route('/admin/impersonate/<username>')
def impersonate_client(username):
    """One-click support access: logs platform admin directly into the client portal."""
    active_admin = _get_active_admin_session()
    if not active_admin:
        return redirect('/admin/login')

    username = username.lower().strip()
    conn = get_users_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT username, business_mode FROM users WHERE LOWER(username) = ?", (username,))
    row = cursor.fetchone()
    conn.close()

    if row:
        session['logged_in_user'] = username
        session['staff_role'] = 'Platform Owner Admin'
        session['staff_username'] = f"{active_admin.get('Display_Name', 'Admin')} ({username.title()})"
        session['business_mode'] = normalize_business_mode(row[1], 'hybrid')
        return redirect(f"/portal/{username}")

    flash("Tenant not found.", "danger")
    return redirect('/admin/dashboard')


@admin_bp.route('/admin/download_db/<username>')
def download_client_db(username):
    """Allows platform admin to download a client's active SQLite database for local auditing."""
    if not _get_active_admin_session():
        return redirect('/admin/login')

    username = username.lower().strip()
    client_db_path = f"data/client_{username}.db"
    if os.path.exists(client_db_path):
        return send_file(client_db_path, as_attachment=True, download_name=f"{username}_audit.db")

    flash("Client database file does not exist.", "danger")
    return redirect('/admin/dashboard')


@admin_bp.route('/admin/update_client', methods=['POST'])
def update_client():
    if not _get_active_admin_session():
        return redirect('/admin/login')

    username = request.form.get('username', '').lower().strip()
    new_password = request.form.get('new_password', '').strip()
    new_status = request.form.get('new_status', '').strip()
    new_mode_raw = request.form.get('new_business_mode', '').strip()

    updates = []
    params = []

    if new_password:
        updates.append("password = ?")
        params.append(new_password)
    if new_status:
        updates.append("subscription_status = ?")
        params.append(new_status)
    if new_mode_raw:
        updates.append("business_mode = ?")
        params.append(normalize_business_mode(new_mode_raw, 'hybrid'))

    if updates and username:
        conn = get_users_db_connection()
        cursor = conn.cursor()
        params.append(username)
        cursor.execute(f"UPDATE users SET {', '.join(updates)} WHERE username = ?", tuple(params))
        conn.commit()
        conn.close()

        if session.get('logged_in_user') == username and new_mode_raw:
            session['business_mode'] = normalize_business_mode(new_mode_raw, 'hybrid')

        flash(f"Updated parameters for tenant '{username}'.", "info")

    return redirect('/admin/dashboard')


@admin_bp.route('/admin/delete_client', methods=['POST'])
def delete_client():
    active_admin = _get_active_admin_session()
    if not active_admin:
        return redirect('/admin/login')

    if not int(active_admin.get('Can_Delete_Tenants') or 0):
        flash("Permission Denied: Your support admin account cannot permanently delete client databases. Contact a Partner HQ Super Admin.", "danger")
        return redirect('/admin/dashboard')

    username = request.form.get('username', '').lower().strip()
    if username == 'bakery':
        flash("System Protection: Cannot delete the core default demo account.", 'danger')
        return redirect('/admin/dashboard')

    conn = get_users_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT database_file FROM users WHERE username = ?", (username,))
    row = cursor.fetchone()

    if row and os.path.exists(row[0]):
        try:
            os.remove(row[0])
        except Exception:
            pass

    cursor.execute("DELETE FROM users WHERE username = ?", (username,))
    conn.commit()
    conn.close()

    flash(f"Tenant client '{username}' and its database have been purged.", 'warning')
    return redirect('/admin/dashboard')


@admin_bp.route('/admin/logout')
def admin_logout():
    session.pop('is_admin', None)
    session.pop('admin_id', None)
    session.pop('admin_username', None)
    session.pop('admin_display_name', None)
    session.pop('admin_can_delete', None)
    return redirect('/admin/login')


@admin_bp.route('/portal/<username>/audit-logs', methods=['GET'])
def web_audit_logs_tab(username):
    username = username.lower().strip()

    is_partner_allowed = False
    if session.get('consultancy_partner_id'):
        try:
            from routes.consultancy import _current_partner, _partner_has_perm
            p = _current_partner()
            if p and _partner_has_perm(p, 'clients_view'):
                is_partner_allowed = True
        except Exception:
            pass

    if session.get('logged_in_user') != username and not _get_active_admin_session() and not is_partner_allowed:
        return redirect('/login')

    db = InventoryDB(f"data/client_{username}.db")
    selected_module = request.args.get('module', 'All')
    selected_user = request.args.get('user', 'All')

    df_logs = db.get_audit_logs(limit=300, module=selected_module, username=selected_user)

    logs_list = []
    modules_list = []
    users_list = []
    total_count = 0

    df_all_logs = db.read_tab('Audit_Logs')
    if not df_all_logs.empty:
        if 'Module' in df_all_logs.columns:
            modules_list = sorted([m for m in df_all_logs['Module'].dropna().unique() if m])
        if 'Username' in df_all_logs.columns:
            users_list = sorted([u for u in df_all_logs['Username'].dropna().unique() if u])

    if not df_logs.empty:
        if 'Timestamp' in df_logs.columns:
            df_logs['Timestamp_Str'] = pd.to_datetime(df_logs['Timestamp'], errors='coerce').dt.strftime('%Y-%m-%d %I:%M:%S %p')
        else:
            df_logs['Timestamp_Str'] = ''

        total_count = len(df_logs)
        logs_list = df_logs.to_dict('records')

    return render_template(
        'audit_logs.html',
        username=username,
        logs=logs_list,
        modules=modules_list,
        users=users_list,
        current_module=selected_module,
        current_user=selected_user,
        total_count=total_count
    )
