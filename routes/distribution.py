# routes/distribution.py - Modular Hybrid Distribution & Wholesale Controller
# Features: Client Directory, Wholesale Orders (Create + Atomic Edit), Brand & Dual-Tier (Piece + Case) Catalog,
# Per-Line Warehouse vs. Dropship Fulfillment, Grouped Per-Supplier Invoice Payouts (Checkboxes + Auto Transfer Fee),
# Per-Line Partial Delivery & Client Backorder Tracking, Atomic Stock Deduction/Reversal,
# Accounts Receivable & In-Place Payment Editing, Client Contract Prices, Price History, Printable DR / Invoice
from flask import Blueprint, request, redirect, session, render_template, flash
from modules.database import InventoryDB, _clean_brand, format_ingredient_display_name
from routes.settings import get_store_settings
from urllib.parse import quote
from datetime import datetime, timedelta
import sqlite3
import json
import math
import re

distribution_bp = Blueprint('distribution', __name__)

PAYMENT_TERM_DAYS = {
    'COD': 0,
    '7 Days': 7,
    '15 Days': 15,
    '30 Days': 30,
    '45 Days': 45,
    '60 Days': 60,
}

ALLOWED_ORDER_STATUSES = {'Draft', 'Confirmed', 'Partially Delivered', 'Delivered', 'Cancelled'}
ALLOWED_PAYMENT_METHODS = {'Cash', 'Bank Transfer', 'GCash', 'Maya', 'Credit Card', 'Check', 'Other'}
ALLOWED_FULFILLMENT_TYPES = {'WAREHOUSE', 'DROPSHIP'}


# ==============================================================================
# JINJA-SAFE ORDER DICT WRAPPER (PREVENTS dict.items BUILTIN METHOD COLLISION)
# ==============================================================================
class _CallableItemsList(list):
    """Acts as a normal list when iterated in Jinja (o.items), and as dict.items() when called by json.dumps."""
    def __init__(self, parent_dict, items_list):
        super().__init__(items_list)
        self._parent_dict = parent_dict

    def __call__(self):
        return dict.items(self._parent_dict)


class _OrderDict(dict):
    """Dictionary wrapper where attribute access .items returns the order's line items instead of built-in dict.items."""
    @property
    def items(self):
        return _CallableItemsList(self, self.get('items', []))


# ==============================================================================
# DEFENSIVE HELPERS
# ==============================================================================
def _clean_text(val, default=''):
    """Normalizes whitespace, smart quotes, and stringified nulls ('nan', 'None')."""
    if val is None:
        return default
    text = str(val).strip()
    if text.lower() in ('nan', 'none', 'null'):
        return default
    text = (
        text.replace('\u2018', "'")
            .replace('\u2019', "'")
            .replace('\u201c', '"')
            .replace('\u201d', '"')
    )
    return text


def _safe_float(val, default=0.0):
    """Safely converts strings with commas/currency prefixes, None, NaN, or Inf to float."""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    text = _clean_text(val, '')
    if not text:
        return default
    cleaned = re.sub(r'[^0-9.\-]', '', text.replace(',', ''))
    if not cleaned or cleaned in ('-', '.', '-.'):
        return default
    try:
        num = float(cleaned)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except (ValueError, TypeError):
        return default


def _safe_int(val, default=0):
    return int(round(_safe_float(val, float(default))))


def _safe_date_str(val, fallback=None):
    if fallback is None:
        fallback = datetime.now().strftime('%Y-%m-%d')
    text = _clean_text(val, '')
    if not text:
        return fallback
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(text[:10], fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    return fallback


def _compute_due_date(order_date_str, terms_days):
    try:
        base_dt = datetime.strptime(_safe_date_str(order_date_str), '%Y-%m-%d')
        return (base_dt + timedelta(days=max(0, int(terms_days or 0)))).strftime('%Y-%m-%d')
    except Exception:
        return _safe_date_str(order_date_str)


def _fetch_store_settings_safe(db_path, username):
    try:
        return get_store_settings(db_path, username) or {}
    except TypeError:
        try:
            return get_store_settings(db_path) or {}
        except Exception:
            return {}
    except Exception:
        return {}


def _redir(username, tab='orders', msg=None, error=None, alert_type='success'):
    params = [f"tab={quote(tab)}"]
    if msg:
        params.append(f"msg={quote(str(msg))}")
        params.append(f"alert_type={quote(str(alert_type))}")
    if error:
        params.append(f"error={quote(str(error))}")
    return redirect(f"/portal/{username}/distribution?{'&'.join(params)}")


def _table_columns(cursor, table_name):
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cursor.fetchall()}


def _next_seq_id(cursor, table_name, id_col, prefix, pad=3):
    """Generates sequential IDs safely from MAX numeric suffix instead of row count."""
    cursor.execute(
        f"SELECT {id_col} FROM {table_name} WHERE {id_col} LIKE ?",
        (f"{prefix}%",)
    )
    max_num = 0
    prefix_len = len(prefix)
    for (existing_id,) in cursor.fetchall():
        if not existing_id:
            continue
        suffix = str(existing_id)[prefix_len:]
        if suffix.isdigit():
            val = int(suffix)
            if val > max_num:
                max_num = val
    return f"{prefix}{max_num + 1:0{pad}d}"


def _log_audit_sql(cursor, username, action_type, module, details):
    """Writes directly to Audit_Logs via parameterized SQL if table exists."""
    cols = _table_columns(cursor, 'Audit_Logs')
    if not cols:
        return
    log_id = _next_seq_id(cursor, 'Audit_Logs', 'Log_ID', 'AUD', pad=6)
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute(
        "INSERT INTO Audit_Logs (Log_ID, Timestamp, Username, Action_Type, Module, Details) VALUES (?, ?, ?, ?, ?, ?)",
        (log_id, ts, _clean_text(username, 'System'), action_type, module, _clean_text(details, ''))
    )


def _log_inventory_movement_sql(cursor, ing_id, ing_name, change_type, delta_qty, old_stock, new_stock, audit_prefix, notes):
    """Logs stock changes to both Inventory_Log and Inventory_Audit_Log with defensive column checks."""
    date_str = datetime.now().strftime('%Y-%m-%d')

    inv_log_cols = _table_columns(cursor, 'Inventory_Log')
    if inv_log_cols and {'Log_ID', 'Ingredient_ID', 'Change_Type', 'Quantity', 'Date', 'Notes'}.issubset(inv_log_cols):
        log_id = _next_seq_id(cursor, 'Inventory_Log', 'Log_ID', 'LOG', pad=6)
        cursor.execute(
            "INSERT INTO Inventory_Log (Log_ID, Ingredient_ID, Change_Type, Quantity, Date, Notes) VALUES (?, ?, ?, ?, ?, ?)",
            (log_id, str(ing_id), change_type, round(delta_qty, 4), date_str, _clean_text(notes, ''))
        )

    audit_cols = _table_columns(cursor, 'Inventory_Audit_Log')
    if audit_cols and {'Audit_ID', 'Date', 'Ingredient_Name', 'Theoretical', 'Physical', 'Variance', 'Notes'}.issubset(audit_cols):
        date_compact = datetime.now().strftime('%y%m%d')
        audit_id = _next_seq_id(cursor, 'Inventory_Audit_Log', 'Audit_ID', f"{audit_prefix}{date_compact}", pad=3)
        cursor.execute(
            "INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (audit_id, date_str, _clean_text(ing_name, str(ing_id)), round(old_stock, 4), round(new_stock, 4), round(delta_qty, 4), _clean_text(notes, ''))
        )


def _get_station_map(cursor):
    cols = _table_columns(cursor, 'Store_Settings')
    if not cols:
        return {}
    cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'inventory_stations_json'")
    row = cursor.fetchone()
    if row and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


# ==============================================================================
# DISTRIBUTION SCHEMA (AUTO-CREATED & MIGRATED SAFELY ON ACCESS)
# ==============================================================================
def ensure_distribution_tables(db_path):
    """Creates all Distribution module tables, indexes, dropship columns, and partial-delivery/backorder columns safely."""
    db = InventoryDB(db_path)
    conn = db.get_connection()
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Clients (
                Client_ID TEXT PRIMARY KEY,
                Client_Name TEXT NOT NULL,
                Contact_Person TEXT DEFAULT '',
                Phone TEXT DEFAULT '',
                Email TEXT DEFAULT '',
                Address TEXT DEFAULT '',
                Payment_Terms TEXT DEFAULT 'COD',
                Terms_Days INTEGER DEFAULT 0,
                Notes TEXT DEFAULT '',
                Active TEXT DEFAULT 'Yes',
                Created_At TEXT DEFAULT '',
                Updated_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Orders (
                Order_ID TEXT PRIMARY KEY,
                Client_ID TEXT DEFAULT '',
                Client_Name TEXT NOT NULL,
                Contact_Person TEXT DEFAULT '',
                Phone TEXT DEFAULT '',
                Delivery_Address TEXT DEFAULT '',
                Order_Date TEXT NOT NULL,
                Due_Date TEXT DEFAULT '',
                Payment_Terms TEXT DEFAULT 'COD',
                Terms_Days INTEGER DEFAULT 0,
                Status TEXT DEFAULT 'Confirmed',
                Stock_Deducted INTEGER DEFAULT 0,
                Subtotal REAL DEFAULT 0.0,
                Discount_Amount REAL DEFAULT 0.0,
                Delivery_Fee REAL DEFAULT 0.0,
                Grand_Total REAL DEFAULT 0.0,
                Total_COGS REAL DEFAULT 0.0,
                Gross_Profit REAL DEFAULT 0.0,
                Amount_Paid REAL DEFAULT 0.0,
                Balance_Due REAL DEFAULT 0.0,
                Payment_Status TEXT DEFAULT 'Unpaid',
                Deduct_Reason TEXT DEFAULT '',
                PO_Ref TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Created_By TEXT DEFAULT '',
                Created_At TEXT DEFAULT '',
                Updated_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Order_Items (
                Item_Row_ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Order_ID TEXT NOT NULL,
                Ingredient_ID TEXT DEFAULT '',
                Item_Name TEXT NOT NULL,
                Item_Type TEXT DEFAULT 'RAW',
                Sell_Unit TEXT DEFAULT 'pack',
                Base_Unit TEXT DEFAULT '',
                Qty REAL NOT NULL DEFAULT 0.0,
                Base_Deduct_Per_Unit REAL DEFAULT 1.0,
                Total_Base_Deducted REAL DEFAULT 0.0,
                Unit_Price REAL NOT NULL DEFAULT 0.0,
                Unit_Cost_Snapshot REAL NOT NULL DEFAULT 0.0,
                Line_Total REAL NOT NULL DEFAULT 0.0,
                Line_COGS REAL NOT NULL DEFAULT 0.0,
                Line_Profit REAL NOT NULL DEFAULT 0.0,
                Fulfillment_Type TEXT DEFAULT 'WAREHOUSE',
                Supplier_Name TEXT DEFAULT '',
                Supplier_Paid INTEGER DEFAULT 0,
                Supplier_Payment_Date TEXT DEFAULT '',
                Supplier_Payment_Method TEXT DEFAULT '',
                Supplier_Payment_Ref TEXT DEFAULT '',
                Supplier_Transfer_Fee REAL DEFAULT 0.0,
                Delivered_Qty REAL DEFAULT 0.0,
                Delivery_Status TEXT DEFAULT 'PENDING',
                Notes TEXT DEFAULT ''
            )
        """)
        existing_item_cols = _table_columns(cursor, 'Dist_Order_Items')
        added_delivered_col = ('Delivered_Qty' not in existing_item_cols)
        needed_item_cols = {
            'Fulfillment_Type': "TEXT DEFAULT 'WAREHOUSE'",
            'Supplier_Name': "TEXT DEFAULT ''",
            'Supplier_Paid': "INTEGER DEFAULT 0",
            'Supplier_Payment_Date': "TEXT DEFAULT ''",
            'Supplier_Payment_Method': "TEXT DEFAULT ''",
            'Supplier_Payment_Ref': "TEXT DEFAULT ''",
            'Supplier_Transfer_Fee': "REAL DEFAULT 0.0",
            'Delivered_Qty': "REAL DEFAULT 0.0",
            'Delivery_Status': "TEXT DEFAULT 'PENDING'",
        }
        for col_name, col_spec in needed_item_cols.items():
            if col_name not in existing_item_cols:
                cursor.execute(f"ALTER TABLE Dist_Order_Items ADD COLUMN {col_name} {col_spec}")

        # One-time backfill: existing historical Delivered orders should show all items as DELIVERED
        if added_delivered_col:
            cursor.execute("""
                UPDATE Dist_Order_Items
                SET Delivered_Qty = Qty, Delivery_Status = 'DELIVERED'
                WHERE Order_ID IN (SELECT Order_ID FROM Dist_Orders WHERE Status = 'Delivered')
            """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Payments (
                Payment_ID TEXT PRIMARY KEY,
                Order_ID TEXT NOT NULL,
                Client_ID TEXT DEFAULT '',
                Payment_Date TEXT NOT NULL,
                Amount REAL NOT NULL DEFAULT 0.0,
                Method TEXT DEFAULT 'Cash',
                Reference_No TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Recorded_By TEXT DEFAULT '',
                Created_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Client_Prices (
                Client_ID TEXT NOT NULL,
                Ingredient_ID TEXT NOT NULL,
                Custom_Price REAL NOT NULL DEFAULT 0.0,
                Sell_Unit TEXT DEFAULT '',
                Base_Deduct_Per_Unit REAL DEFAULT 0.0,
                Updated_At TEXT DEFAULT '',
                PRIMARY KEY (Client_ID, Ingredient_ID)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Price_History (
                History_ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Ingredient_ID TEXT NOT NULL,
                Item_Name TEXT DEFAULT '',
                Client_ID TEXT DEFAULT '',
                Event_Type TEXT DEFAULT 'CLIENT_PRICE_UPDATE',
                Old_Value REAL DEFAULT 0.0,
                New_Value REAL DEFAULT 0.0,
                Unit_Label TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Changed_By TEXT DEFAULT '',
                Changed_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Dist_Suppliers (
                Supplier_ID TEXT PRIMARY KEY,
                Supplier_Name TEXT NOT NULL,
                Contact_Person TEXT DEFAULT '',
                Phone TEXT DEFAULT '',
                Email TEXT DEFAULT '',
                Address TEXT DEFAULT '',
                Payment_Details TEXT DEFAULT '',
                Payment_Terms TEXT DEFAULT 'COD',
                Notes TEXT DEFAULT '',
                Active TEXT DEFAULT 'Yes',
                Created_At TEXT DEFAULT '',
                Updated_At TEXT DEFAULT ''
            )
        """)
        ing_cols_existing = _table_columns(cursor, 'Ingredients')
        if ing_cols_existing and 'Supplier' not in ing_cols_existing:
            cursor.execute("ALTER TABLE Ingredients ADD COLUMN Supplier TEXT DEFAULT ''")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dist_suppliers_name ON Dist_Suppliers(Supplier_Name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dist_orders_client ON Dist_Orders(Client_ID)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dist_orders_date ON Dist_Orders(Order_Date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dist_items_order ON Dist_Order_Items(Order_ID)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dist_payments_order ON Dist_Payments(Order_ID)")
        conn.commit()
    finally:
        conn.close()


# ==============================================================================
# AUTH / RBAC RESOLUTION
# ==============================================================================
def _resolve_access(username):
    username = _clean_text(username, '').lower()
    if not session.get('logged_in_user') or session.get('logged_in_user') != username:
        if not session.get('is_admin'):
            return None, None, False
    active_role = session.get('staff_role')
    if not active_role and session.get('logged_in_user') == username:
        active_role = 'Platform Owner Admin'
        session['staff_role'] = active_role
    elif not active_role and session.get('is_admin'):
        active_role = 'Platform Owner Admin'
    elif not active_role:
        active_role = 'Barista / Kitchen Crew'

    is_manager = active_role in ('Store Manager', 'Platform Owner Admin')
    actor = _clean_text(session.get('staff_username'), username)
    return active_role, actor, is_manager


# ==============================================================================
# DATA LOADERS (DEFENSIVE, DIRECT SQL)
# ==============================================================================
def _load_catalog_items(cursor):
    ing_cols = _table_columns(cursor, 'Ingredients')
    if not ing_cols:
        return [], []

    has_brand = 'Brand' in ing_cols
    has_supplier = 'Supplier' in ing_cols
    station_map = _get_station_map(cursor)

    recipe_deduct_map = {}
    rec_cols = _table_columns(cursor, 'Recipes')
    if rec_cols and {'Product_ID', 'Quantity_Required'}.issubset(rec_cols):
        cursor.execute("SELECT Product_ID, Quantity_Required FROM Recipes WHERE Product_ID LIKE 'DIST_%'")
        for rrow in cursor.fetchall():
            pid = str(rrow['Product_ID'])
            recipe_deduct_map[pid] = _safe_float(rrow['Quantity_Required'], 0.0)

    dist_map = {}
    bulk_map = {}
    prod_cols = _table_columns(cursor, 'Products')
    if prod_cols and 'Product_ID' in prod_cols:
        cursor.execute("SELECT Product_ID, Variant_Name, Selling_Price, Active FROM Products WHERE Product_ID LIKE 'DIST_%'")
        for prow in cursor.fetchall():
            pid = str(prow['Product_ID'])
            if _clean_text(prow['Active'], 'Yes').upper() != 'YES':
                continue
            payload = {
                'selling_price': _safe_float(prow['Selling_Price'], 0.0),
                'variant_name': _clean_text(prow['Variant_Name'], ''),
                'deduct_qty': recipe_deduct_map.get(pid, 0.0),
            }
            if pid.startswith('DIST_CASE_'):
                bulk_map[pid[10:]] = payload
            elif pid.startswith('DIST_'):
                dist_map[pid[5:]] = payload

    order_clause = "ORDER BY Category ASC, Ingredient_Name ASC, Brand ASC" if has_brand else "ORDER BY Category ASC, Ingredient_Name ASC"
    cursor.execute(f"SELECT * FROM Ingredients {order_clause}")
    catalog = []
    categories = set()

    for row in cursor.fetchall():
        row_dict = dict(row)
        active_val = _clean_text(row_dict.get('Active', 'Yes'), 'Yes').upper()
        if active_val == 'NO':
            continue

        iid = _clean_text(row_dict.get('Ingredient_ID'), '')
        if not iid:
            continue
        raw_name = _clean_text(row_dict.get('Ingredient_Name'), iid)
        brand = _clean_brand(row_dict.get('Brand', '')) if has_brand else ''
        supplier = _clean_text(row_dict.get('Supplier', ''), '') if has_supplier else ''
        name = format_ingredient_display_name(raw_name, brand)
        cat = _clean_text(row_dict.get('Category'), 'General') or 'General'
        categories.add(cat)

        ing_type = _clean_text(row_dict.get('Ingredient_Type'), 'RAW').upper()
        is_prepped = (ing_type == 'PREPPED')
        base_unit = _clean_text(row_dict.get('Unit'), 'pcs') or 'pcs'
        is_count_unit = base_unit.lower() in ('pcs', 'portion', 'serving')
        purchase_unit = _clean_text(row_dict.get('Purchase_Unit'), '') or base_unit
        if is_prepped:
            purchase_unit = base_unit

        pack_size = _safe_float(row_dict.get('Pack_Size'), 1.0)
        if pack_size <= 0 or is_prepped:
            pack_size = 1.0

        current_stock = _safe_float(row_dict.get('Current_Stock'), 0.0)
        wac_cost_per_base = _safe_float(row_dict.get('Cost_Per_Unit'), 0.0)
        latest_pack_cost = _safe_float(row_dict.get('Purchase_Cost'), 0.0)
        if latest_pack_cost <= 0:
            latest_pack_cost = round(wac_cost_per_base * pack_size, 2)

        dist_info = dist_map.get(iid)
        if dist_info:
            fallback_single_deduct = 1.0 if (is_count_unit or is_prepped) else pack_size
            single_deduct = dist_info['deduct_qty'] if dist_info['deduct_qty'] > 0 else fallback_single_deduct
            single_sell_unit = dist_info['variant_name'] or (
                'Piece' if is_count_unit else (
                    f"{purchase_unit} ({pack_size:g} {base_unit})" if (not is_prepped and pack_size > 1) else purchase_unit
                )
            )
            single_price = dist_info['selling_price']
            pos_linked = True
        else:
            if is_count_unit and not is_prepped and pack_size > 1:
                single_sell_unit = 'Piece'
                single_deduct = 1.0
            else:
                single_sell_unit = f"{purchase_unit} ({pack_size:g} {base_unit})" if (not is_prepped and pack_size > 1) else purchase_unit
                single_deduct = pack_size
            single_price = 0.0
            pos_linked = False

        single_cogs = round(wac_cost_per_base * single_deduct, 4)

        bulk_info = bulk_map.get(iid)
        if bulk_info:
            bulk_pos_linked = True
            has_case_option = True
            bulk_deduct = bulk_info['deduct_qty'] if bulk_info['deduct_qty'] > 0 else (pack_size if (not is_prepped and pack_size > 1) else 12.0)
            bulk_sell_unit = bulk_info['variant_name'] or f"{purchase_unit} ({bulk_deduct:g} {base_unit})"
            bulk_price = bulk_info['selling_price']
        elif not is_prepped and pack_size > 1 and abs(pack_size - single_deduct) > 1e-6:
            bulk_pos_linked = False
            has_case_option = True
            bulk_deduct = pack_size
            bulk_sell_unit = f"{purchase_unit} ({pack_size:g} {base_unit})"
            bulk_price = round(single_price * (pack_size / single_deduct), 2) if (single_price > 0 and single_deduct > 0) else 0.0
        else:
            bulk_pos_linked = False
            has_case_option = False
            bulk_deduct = 0.0
            bulk_sell_unit = ''
            bulk_price = 0.0

        units_per_case = (bulk_deduct / single_deduct) if (single_deduct > 0 and bulk_deduct > 0) else bulk_deduct
        bulk_per_unit_price = round(bulk_price / units_per_case, 2) if (units_per_case > 0 and bulk_price > 0) else 0.0
        bulk_cogs = round(wac_cost_per_base * bulk_deduct, 2) if bulk_deduct > 0 else 0.0

        stations = station_map.get(iid, [])
        if not isinstance(stations, list):
            stations = []

        catalog.append({
            'id': iid,
            'name': name,
            'raw_name': raw_name,
            'brand': brand,
            'supplier': supplier,
            'category': cat,
            'type': 'PREPPED' if is_prepped else 'RAW',
            'base_unit': base_unit,
            'purchase_unit': purchase_unit,
            'pack_size': pack_size,
            'current_stock': round(current_stock, 2),
            'wac_per_base': round(wac_cost_per_base, 6),
            'latest_pack_cost': round(latest_pack_cost, 2),
            'default_sell_unit': single_sell_unit,
            'default_deduct_qty': round(single_deduct, 4),
            'default_selling_price': round(single_price, 2),
            'default_cogs': round(single_cogs, 2),
            'single_sell_unit': single_sell_unit,
            'single_deduct_qty': round(single_deduct, 4),
            'single_selling_price': round(single_price, 2),
            'single_cogs': round(single_cogs, 2),
            'has_case_option': has_case_option,
            'bulk_pos_linked': bulk_pos_linked,
            'bulk_sell_unit': bulk_sell_unit,
            'bulk_deduct_qty': round(bulk_deduct, 4),
            'bulk_selling_price': round(bulk_price, 2),
            'bulk_per_unit_price': round(bulk_per_unit_price, 2),
            'bulk_cogs': round(bulk_cogs, 2),
            'pos_linked': pos_linked,
            'stations': stations,
            'stations_csv': ','.join(stations),
        })

    return catalog, sorted(categories)


OPEN_DR_STATUSES = ('Draft', 'Confirmed', 'Partially Delivered')


def _sync_open_unpaid_dr_suppliers(cursor, assign_map=None, clear_map=None, sync_all_non_empty=False):
    """
    Syncs catalog Default Suppliers to open, unpaid Dropship DR line items ONLY:
      - Order Status IN ('Draft', 'Confirmed', 'Partially Delivered')  [never touches Delivered or Cancelled]
      - Fulfillment_Type = 'DROPSHIP'                                  [never touches Warehouse lines]
      - Supplier_Paid = 0                                              [never touches already-paid supplier lines]
    Returns (updated_lines_count, affected_order_ids_list).
    """
    updated_lines = 0
    affected_orders = set()

    if sync_all_non_empty:
        ing_cols = _table_columns(cursor, 'Ingredients')
        if not ing_cols or 'Supplier' not in ing_cols:
            return 0, []
        cursor.execute("""
            SELECT i.Item_Row_ID, i.Order_ID, COALESCE(i.Supplier_Name, '') AS Cur_Sup,
                   COALESCE(ing.Supplier, '') AS Cat_Sup
            FROM Dist_Order_Items i
            INNER JOIN Dist_Orders o ON o.Order_ID = i.Order_ID
            INNER JOIN Ingredients ing ON TRIM(CAST(ing.Ingredient_ID AS TEXT)) = TRIM(CAST(i.Ingredient_ID AS TEXT))
            WHERE o.Status IN ('Draft', 'Confirmed', 'Partially Delivered')
              AND UPPER(COALESCE(i.Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
              AND COALESCE(i.Supplier_Paid, 0) = 0
              AND TRIM(COALESCE(i.Ingredient_ID, '')) != ''
              AND TRIM(COALESCE(ing.Supplier, '')) != ''
        """)
        for row in cursor.fetchall():
            cur_sup = _clean_text(row['Cur_Sup'], '')
            cat_sup = _clean_text(row['Cat_Sup'], '')
            if cat_sup and cur_sup != cat_sup:
                cursor.execute(
                    "UPDATE Dist_Order_Items SET Supplier_Name = ? WHERE Item_Row_ID = ?",
                    (cat_sup, row['Item_Row_ID'])
                )
                updated_lines += 1
                affected_orders.add(str(row['Order_ID']))
        return updated_lines, sorted(affected_orders)

    if assign_map:
        for iid, new_sup in assign_map.items():
            clean_iid = _clean_text(iid, '')
            clean_sup = _clean_text(new_sup, '')
            if not clean_iid:
                continue
            cursor.execute("""
                SELECT i.Item_Row_ID, i.Order_ID, COALESCE(i.Supplier_Name, '') AS Cur_Sup
                FROM Dist_Order_Items i
                INNER JOIN Dist_Orders o ON o.Order_ID = i.Order_ID
                WHERE o.Status IN ('Draft', 'Confirmed', 'Partially Delivered')
                  AND UPPER(COALESCE(i.Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                  AND COALESCE(i.Supplier_Paid, 0) = 0
                  AND TRIM(CAST(i.Ingredient_ID AS TEXT)) = ?
            """, (clean_iid,))
            for row in cursor.fetchall():
                if _clean_text(row['Cur_Sup'], '') != clean_sup:
                    cursor.execute(
                        "UPDATE Dist_Order_Items SET Supplier_Name = ? WHERE Item_Row_ID = ?",
                        (clean_sup, row['Item_Row_ID'])
                    )
                    updated_lines += 1
                    affected_orders.add(str(row['Order_ID']))

    if clear_map:
        for iid, old_sup in clear_map.items():
            clean_iid = _clean_text(iid, '')
            clean_old = _clean_text(old_sup, '')
            if not clean_iid or not clean_old:
                continue
            cursor.execute("""
                SELECT i.Item_Row_ID, i.Order_ID
                FROM Dist_Order_Items i
                INNER JOIN Dist_Orders o ON o.Order_ID = i.Order_ID
                WHERE o.Status IN ('Draft', 'Confirmed', 'Partially Delivered')
                  AND UPPER(COALESCE(i.Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                  AND COALESCE(i.Supplier_Paid, 0) = 0
                  AND TRIM(CAST(i.Ingredient_ID AS TEXT)) = ?
                  AND LOWER(TRIM(COALESCE(i.Supplier_Name, ''))) = LOWER(TRIM(?))
            """, (clean_iid, clean_old))
            for row in cursor.fetchall():
                cursor.execute(
                    "UPDATE Dist_Order_Items SET Supplier_Name = '' WHERE Item_Row_ID = ?",
                    (row['Item_Row_ID'],)
                )
                updated_lines += 1
                affected_orders.add(str(row['Order_ID']))

    return updated_lines, sorted(affected_orders)


def _recalc_order_payment_status(cursor, order_id):
    cursor.execute("SELECT Grand_Total, Status FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
    ord_row = cursor.fetchone()
    if not ord_row:
        return
    grand_total = _safe_float(ord_row['Grand_Total'], 0.0)
    status = _clean_text(ord_row['Status'], 'Confirmed')

    cursor.execute("SELECT COALESCE(SUM(Amount), 0.0) AS total_paid FROM Dist_Payments WHERE Order_ID = ?", (order_id,))
    paid_row = cursor.fetchone()
    total_paid = round(_safe_float(paid_row['total_paid'], 0.0), 2)

    if status == 'Cancelled':
        pay_status = 'Void'
        balance_due = 0.0
    else:
        balance_due = round(max(0.0, grand_total - total_paid), 2)
        if grand_total <= 0.009 and total_paid <= 0.009:
            pay_status = 'Paid'
        elif balance_due <= 0.01:
            pay_status = 'Paid'
            balance_due = 0.0
        elif total_paid > 0:
            pay_status = 'Partial'
        else:
            pay_status = 'Unpaid'

    cursor.execute(
        "UPDATE Dist_Orders SET Amount_Paid = ?, Balance_Due = ?, Payment_Status = ?, Updated_At = ? WHERE Order_ID = ?",
        (total_paid, balance_due, pay_status, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), order_id)
    )


def _deduct_order_stock(cursor, order_id, client_name, allow_negative=False):
    cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ?", (order_id,))
    items = [dict(r) for r in cursor.fetchall()]

    planned = []
    shortages = []
    ing_cols = _table_columns(cursor, 'Ingredients')
    has_last_updated = 'Last_Updated' in ing_cols
    has_brand = 'Brand' in ing_cols
    brand_select = "Brand" if has_brand else "'' AS Brand"

    for it in items:
        f_type = _clean_text(it.get('Fulfillment_Type'), 'WAREHOUSE').upper()
        if f_type == 'DROPSHIP':
            continue

        ing_id = _clean_text(it.get('Ingredient_ID'), '')
        total_deduct = _safe_float(it.get('Total_Base_Deducted'), 0.0)
        if not ing_id or total_deduct <= 0:
            continue

        cursor.execute(
            f"SELECT Ingredient_ID, Ingredient_Name, {brand_select}, Unit, Current_Stock, Cost_Per_Unit FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
            (ing_id,)
        )
        ing_row = cursor.fetchone()
        if not ing_row:
            shortages.append(f"{it.get('Item_Name', ing_id)} (ingredient missing from master list)")
            continue

        avail = _safe_float(ing_row['Current_Stock'], 0.0)
        unit = _clean_text(ing_row['Unit'], '')
        wac = _safe_float(ing_row['Cost_Per_Unit'], 0.0)
        display_name = format_ingredient_display_name(ing_row['Ingredient_Name'], ing_row['Brand'])

        if not allow_negative and avail + 1e-6 < total_deduct:
            shortages.append(f"{display_name} (Need: {total_deduct:g} {unit}, Have: {avail:g} {unit})")
        else:
            planned.append((it, dict(ing_row), display_name, avail, total_deduct, wac))

    if shortages:
        return False, "Insufficient warehouse stock: " + "; ".join(shortages)

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for it, ing_row, display_name, avail, total_deduct, wac in planned:
        new_stock = round(avail - total_deduct, 4)
        if has_last_updated:
            cursor.execute(
                "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (new_stock, now_str, str(ing_row['Ingredient_ID']))
            )
        else:
            cursor.execute(
                "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (new_stock, str(ing_row['Ingredient_ID']))
            )

        note_suffix = " [Negative Stock Override]" if new_stock < 0 else ""
        _log_inventory_movement_sql(
            cursor=cursor,
            ing_id=ing_row['Ingredient_ID'],
            ing_name=display_name,
            change_type='WHOLESALE_SALE',
            delta_qty=-total_deduct,
            old_stock=avail,
            new_stock=new_stock,
            audit_prefix='DST',
            notes=f"Wholesale DR {order_id} | Client: {client_name} | Sold {it['Qty']:g}x {it['Sell_Unit']}{note_suffix}"
        )

    return True, ''


def _restore_order_stock(cursor, order_id, client_name, change_type='WHOLESALE_CANCEL_RESTORE', audit_prefix='DSR', reason_prefix='Cancelled DR'):
    cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ?", (order_id,))
    items = [dict(r) for r in cursor.fetchall()]
    ing_cols = _table_columns(cursor, 'Ingredients')
    has_last_updated = 'Last_Updated' in ing_cols
    has_brand = 'Brand' in ing_cols
    brand_select = "Brand" if has_brand else "'' AS Brand"
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    for it in items:
        f_type = _clean_text(it.get('Fulfillment_Type'), 'WAREHOUSE').upper()
        if f_type == 'DROPSHIP':
            continue

        ing_id = _clean_text(it.get('Ingredient_ID'), '')
        total_deduct = _safe_float(it.get('Total_Base_Deducted'), 0.0)
        if not ing_id or total_deduct <= 0:
            continue

        cursor.execute(
            f"SELECT Ingredient_ID, Ingredient_Name, {brand_select}, Current_Stock FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
            (ing_id,)
        )
        ing_row = cursor.fetchone()
        if not ing_row:
            continue

        avail = _safe_float(ing_row['Current_Stock'], 0.0)
        new_stock = round(avail + total_deduct, 4)
        display_name = format_ingredient_display_name(ing_row['Ingredient_Name'], ing_row['Brand'])

        if has_last_updated:
            cursor.execute(
                "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (new_stock, now_str, str(ing_row['Ingredient_ID']))
            )
        else:
            cursor.execute(
                "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (new_stock, str(ing_row['Ingredient_ID']))
            )

        _log_inventory_movement_sql(
            cursor=cursor,
            ing_id=ing_row['Ingredient_ID'],
            ing_name=display_name,
            change_type=change_type,
            delta_qty=total_deduct,
            old_stock=avail,
            new_stock=new_stock,
            audit_prefix=audit_prefix,
            notes=f"{reason_prefix} {order_id} | Restored stock for client: {client_name}"
        )


def _refresh_order_cogs_and_confirm_stock(cursor, ord_row, allow_negative=False):
    """Confirms a Draft order's warehouse stock & refreshes warehouse WAC COGS while preserving Dropship net costs."""
    order_id = str(ord_row['Order_ID'])
    client_name = _clean_text(ord_row['Client_Name'], '')
    cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ?", (order_id,))
    ord_items = [dict(r) for r in cursor.fetchall()]

    has_wh_items = any(
        _clean_text(it.get('Fulfillment_Type'), 'WAREHOUSE').upper() != 'DROPSHIP'
        and _clean_text(it.get('Ingredient_ID'), '') != ''
        and _safe_float(it.get('Total_Base_Deducted'), 0.0) > 0
        for it in ord_items
    )

    total_cogs_new = 0.0
    for item_d in ord_items:
        f_type = _clean_text(item_d.get('Fulfillment_Type'), 'WAREHOUSE').upper()
        iid = _clean_text(item_d.get('Ingredient_ID'), '')
        qty_v = _safe_float(item_d.get('Qty'), 0.0)
        line_total_v = _safe_float(item_d.get('Line_Total'), 0.0)

        if f_type == 'DROPSHIP':
            u_cost = _safe_float(item_d.get('Unit_Cost_Snapshot'), 0.0)
            l_cogs = round(u_cost * qty_v, 2)
            l_prof = round(line_total_v - l_cogs, 2)
            cursor.execute(
                "UPDATE Dist_Order_Items SET Line_COGS = ?, Line_Profit = ? WHERE Item_Row_ID = ?",
                (l_cogs, l_prof, item_d['Item_Row_ID'])
            )
            total_cogs_new += l_cogs
        elif iid:
            cursor.execute(
                "SELECT Cost_Per_Unit FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (iid,)
            )
            ing_c = cursor.fetchone()
            wac_now = _safe_float(ing_c['Cost_Per_Unit'], 0.0) if ing_c else 0.0
            u_cost = round(wac_now * _safe_float(item_d.get('Base_Deduct_Per_Unit'), 1.0), 4)
            l_cogs = round(u_cost * qty_v, 2)
            l_prof = round(line_total_v - l_cogs, 2)
            cursor.execute(
                "UPDATE Dist_Order_Items SET Unit_Cost_Snapshot = ?, Line_COGS = ?, Line_Profit = ? WHERE Item_Row_ID = ?",
                (u_cost, l_cogs, l_prof, item_d['Item_Row_ID'])
            )
            total_cogs_new += l_cogs
        else:
            total_cogs_new += _safe_float(item_d.get('Line_COGS'), 0.0)

    net_sales = _safe_float(ord_row['Subtotal'], 0.0) - _safe_float(ord_row['Discount_Amount'], 0.0)
    cursor.execute(
        "UPDATE Dist_Orders SET Total_COGS = ?, Gross_Profit = ? WHERE Order_ID = ?",
        (round(total_cogs_new, 2), round(net_sales - total_cogs_new, 2), order_id)
    )

    if has_wh_items:
        ok, err_msg = _deduct_order_stock(cursor, order_id, client_name, allow_negative=allow_negative)
        if not ok:
            return False, err_msg, False
        return True, '', True

    return True, '', False


def _parse_order_lines_from_form(cursor, form, brand_select, existing_rows_by_id=None, order_status='Confirmed'):
    existing_rows_by_id = existing_rows_by_id or {}

    row_ids = form.getlist('item_row_id[]')
    ing_ids = form.getlist('item_ingredient_id[]')
    item_names = form.getlist('item_name[]')
    item_types = form.getlist('item_type[]')
    sell_units = form.getlist('item_sell_unit[]')
    qtys = form.getlist('item_qty[]')
    deduct_per_units = form.getlist('item_deduct_per_unit[]')
    unit_prices = form.getlist('item_unit_price[]')
    item_notes = form.getlist('item_notes[]')
    fulfillment_types = form.getlist('item_fulfillment_type[]')
    supplier_names = form.getlist('item_supplier_name[]')
    supplier_costs = form.getlist('item_supplier_cost[]')

    line_count = max(len(item_names), len(ing_ids), len(qtys))
    parsed_lines = []
    subtotal = 0.0
    total_cogs = 0.0

    for idx in range(line_count):
        qty = _safe_float(qtys[idx] if idx < len(qtys) else 0.0, 0.0)
        if qty <= 0:
            continue

        prev_row_id = _safe_int(row_ids[idx], 0) if idx < len(row_ids) and _clean_text(row_ids[idx], '') else 0
        prev_item = existing_rows_by_id.get(prev_row_id) if prev_row_id > 0 else None

        ing_id = _clean_text(ing_ids[idx] if idx < len(ing_ids) else '', '')
        i_name = _clean_text(item_names[idx] if idx < len(item_names) else '', '')
        i_type = _clean_text(item_types[idx] if idx < len(item_types) else 'RAW', 'RAW').upper()
        s_unit = _clean_text(sell_units[idx] if idx < len(sell_units) else 'pack', 'pack') or 'pack'
        deduct_per = max(0.0, _safe_float(deduct_per_units[idx] if idx < len(deduct_per_units) else 1.0, 1.0))
        u_price = max(0.0, _safe_float(unit_prices[idx] if idx < len(unit_prices) else 0.0, 0.0))
        l_note = _clean_text(item_notes[idx] if idx < len(item_notes) else '', '')

        raw_f_type = _clean_text(fulfillment_types[idx] if idx < len(fulfillment_types) else 'WAREHOUSE', 'WAREHOUSE').upper()
        f_type = 'DROPSHIP' if raw_f_type == 'DROPSHIP' else 'WAREHOUSE'
        sup_name = _clean_text(supplier_names[idx] if idx < len(supplier_names) else '', '') if f_type == 'DROPSHIP' else ''
        raw_sup_cost = _clean_text(supplier_costs[idx] if idx < len(supplier_costs) else '', '')
        has_explicit_sup_cost = (f_type == 'DROPSHIP' and raw_sup_cost != '')
        explicit_sup_cost = max(0.0, _safe_float(raw_sup_cost, 0.0)) if has_explicit_sup_cost else 0.0

        base_unit = ''
        unit_cost_snapshot = 0.0
        total_base_deducted = 0.0

        if ing_id:
            cursor.execute(
                f"SELECT Ingredient_Name, {brand_select}, Unit, Ingredient_Type, Cost_Per_Unit FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                (ing_id,)
            )
            ing_row = cursor.fetchone()
            if ing_row:
                if not i_name:
                    i_name = format_ingredient_display_name(ing_row['Ingredient_Name'], ing_row['Brand'])
                base_unit = _clean_text(ing_row['Unit'], '')
                i_type = _clean_text(ing_row['Ingredient_Type'], i_type).upper()
                wac_per_base = _safe_float(ing_row['Cost_Per_Unit'], 0.0)
                if deduct_per <= 0:
                    deduct_per = 1.0
                if f_type == 'DROPSHIP':
                    total_base_deducted = 0.0
                    if has_explicit_sup_cost:
                        unit_cost_snapshot = round(explicit_sup_cost, 4)
                    elif prev_item and _clean_text(prev_item.get('Fulfillment_Type'), 'WAREHOUSE').upper() == 'DROPSHIP':
                        unit_cost_snapshot = round(_safe_float(prev_item.get('Unit_Cost_Snapshot'), wac_per_base * deduct_per), 4)
                    else:
                        unit_cost_snapshot = round(wac_per_base * deduct_per, 4)
                else:
                    total_base_deducted = round(qty * deduct_per, 4)
                    unit_cost_snapshot = round(wac_per_base * deduct_per, 4)
            else:
                ing_id = ''
                i_type = 'CUSTOM'
                deduct_per = 0.0
                if has_explicit_sup_cost:
                    unit_cost_snapshot = round(explicit_sup_cost, 4)
        else:
            i_type = 'CUSTOM'
            deduct_per = 0.0
            if has_explicit_sup_cost:
                unit_cost_snapshot = round(explicit_sup_cost, 4)

        if not i_name:
            continue

        sup_paid = 0
        sup_pay_date = ''
        sup_pay_method = ''
        sup_pay_ref = ''
        sup_transfer_fee = 0.0
        if f_type == 'DROPSHIP' and prev_item and _clean_text(prev_item.get('Fulfillment_Type'), 'WAREHOUSE').upper() == 'DROPSHIP':
            sup_paid = 1 if _safe_int(prev_item.get('Supplier_Paid'), 0) == 1 else 0
            sup_pay_date = _clean_text(prev_item.get('Supplier_Payment_Date'), '')
            sup_pay_method = _clean_text(prev_item.get('Supplier_Payment_Method'), '')
            sup_pay_ref = _clean_text(prev_item.get('Supplier_Payment_Ref'), '')
            sup_transfer_fee = round(max(0.0, _safe_float(prev_item.get('Supplier_Transfer_Fee'), 0.0)), 2)

        # Preserve delivery progress on edits; initialize based on order_status for new lines
        if order_status == 'Delivered':
            deliv_qty = round(qty, 4)
            deliv_status = 'DELIVERED'
        elif prev_item is not None:
            prev_deliv = max(0.0, _safe_float(prev_item.get('Delivered_Qty'), 0.0))
            deliv_qty = round(min(prev_deliv, qty), 4)
            prev_dst = _clean_text(prev_item.get('Delivery_Status'), 'PENDING').upper()
            if deliv_qty >= qty - 1e-6:
                deliv_status = 'DELIVERED'
            elif deliv_qty > 1e-6:
                deliv_status = 'PARTIAL'
            elif prev_dst == 'BACKORDERED':
                deliv_status = 'BACKORDERED'
            else:
                deliv_status = 'PENDING'
        else:
            deliv_qty = 0.0
            deliv_status = 'PENDING'

        line_total = round(qty * u_price, 2)
        line_cogs = round(qty * unit_cost_snapshot, 2)
        line_profit = round(line_total - line_cogs, 2)

        subtotal += line_total
        total_cogs += line_cogs

        parsed_lines.append({
            'Ingredient_ID': ing_id,
            'Item_Name': i_name,
            'Item_Type': i_type,
            'Sell_Unit': s_unit,
            'Base_Unit': base_unit,
            'Qty': round(qty, 4),
            'Base_Deduct_Per_Unit': round(deduct_per, 4),
            'Total_Base_Deducted': total_base_deducted,
            'Unit_Price': round(u_price, 4),
            'Unit_Cost_Snapshot': round(unit_cost_snapshot, 4),
            'Line_Total': line_total,
            'Line_COGS': line_cogs,
            'Line_Profit': line_profit,
            'Fulfillment_Type': f_type,
            'Supplier_Name': sup_name,
            'Supplier_Paid': sup_paid,
            'Supplier_Payment_Date': sup_pay_date,
            'Supplier_Payment_Method': sup_pay_method,
            'Supplier_Payment_Ref': sup_pay_ref,
            'Supplier_Transfer_Fee': sup_transfer_fee,
            'Delivered_Qty': deliv_qty,
            'Delivery_Status': deliv_status,
            'Notes': l_note,
        })

    return parsed_lines, round(subtotal, 2), round(total_cogs, 2)


# ==============================================================================
# MAIN DISTRIBUTION HUB ROUTE
# ==============================================================================
@distribution_bp.route('/portal/<username>/distribution', methods=['GET', 'POST'])
def web_distribution_tab(username):
    username = _clean_text(username, '').lower()
    active_role, actor, is_manager = _resolve_access(username)
    if active_role is None:
        return redirect('/login')
    if not is_manager:
        flash('Access restricted: Distribution & Wholesale management is reserved for Store Managers and Platform Owner Admins.', 'danger')
        return redirect(f"/portal/{username}")

    client_db_path = f"data/client_{username}.db"
    ensure_distribution_tables(client_db_path)
    db = InventoryDB(client_db_path)
    store_settings = _fetch_store_settings_safe(client_db_path, username)
    active_tab = _clean_text(request.values.get('tab', 'orders'), 'orders').lower()
    if active_tab not in ('orders', 'clients', 'suppliers', 'receivables', 'prices', 'dropship'):
        active_tab = 'orders'

    if request.method == 'POST':
        action = _clean_text(request.form.get('action_type'), '')
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        today_str = datetime.now().strftime('%Y-%m-%d')

        conn = db.get_connection()
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None

        try:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")

            ing_cols = _table_columns(cursor, 'Ingredients')
            brand_select = "Brand" if 'Brand' in ing_cols else "'' AS Brand"

            if action == 'add_client':
                c_name = _clean_text(request.form.get('client_name'), '')
                if not c_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'clients', error='Client / business name is required.')

                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                terms_days = _safe_int(request.form.get('terms_days'), PAYMENT_TERM_DAYS.get(payment_terms, 0))
                if payment_terms in PAYMENT_TERM_DAYS and request.form.get('terms_days', '').strip() == '':
                    terms_days = PAYMENT_TERM_DAYS[payment_terms]
                terms_days = max(0, terms_days)

                client_id = _next_seq_id(cursor, 'Dist_Clients', 'Client_ID', 'CLN-', pad=4)
                cursor.execute("""
                    INSERT INTO Dist_Clients (
                        Client_ID, Client_Name, Contact_Person, Phone, Email, Address,
                        Payment_Terms, Terms_Days, Notes, Active, Created_At, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    client_id,
                    c_name,
                    _clean_text(request.form.get('contact_person'), ''),
                    _clean_text(request.form.get('phone'), ''),
                    _clean_text(request.form.get('email'), ''),
                    _clean_text(request.form.get('address'), ''),
                    payment_terms,
                    terms_days,
                    _clean_text(request.form.get('notes'), ''),
                    'Yes',
                    now_str,
                    now_str
                ))
                _log_audit_sql(cursor, actor, 'ADD_DIST_CLIENT', 'Distribution', f"Added client {c_name} ({client_id}) [{payment_terms}]")
                conn.execute("COMMIT")
                return _redir(username, 'clients', msg=f"Client '{c_name}' added ({client_id}).")

            elif action == 'edit_client':
                client_id = _clean_text(request.form.get('client_id'), '')
                c_name = _clean_text(request.form.get('client_name'), '')
                if not client_id or not c_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'clients', error='Client ID and Name are required.')

                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                terms_days_raw = _clean_text(request.form.get('terms_days'), '')
                terms_days = _safe_int(terms_days_raw, PAYMENT_TERM_DAYS.get(payment_terms, 0)) if terms_days_raw != '' else PAYMENT_TERM_DAYS.get(payment_terms, 0)
                terms_days = max(0, terms_days)

                cursor.execute("""
                    UPDATE Dist_Clients
                    SET Client_Name = ?, Contact_Person = ?, Phone = ?, Email = ?, Address = ?,
                        Payment_Terms = ?, Terms_Days = ?, Notes = ?, Active = ?, Updated_At = ?
                    WHERE Client_ID = ?
                """, (
                    c_name,
                    _clean_text(request.form.get('contact_person'), ''),
                    _clean_text(request.form.get('phone'), ''),
                    _clean_text(request.form.get('email'), ''),
                    _clean_text(request.form.get('address'), ''),
                    payment_terms,
                    terms_days,
                    _clean_text(request.form.get('notes'), ''),
                    'No' if _clean_text(request.form.get('active'), 'Yes').upper() == 'NO' else 'Yes',
                    now_str,
                    client_id
                ))
                _log_audit_sql(cursor, actor, 'EDIT_DIST_CLIENT', 'Distribution', f"Updated client {c_name} ({client_id})")
                conn.execute("COMMIT")
                return _redir(username, 'clients', msg=f"Updated client '{c_name}'.")

            elif action == 'add_supplier':
                s_name = _clean_text(request.form.get('supplier_name'), '')
                if not s_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error='Supplier / distributor name is required.')

                cursor.execute(
                    "SELECT Supplier_ID, Supplier_Name FROM Dist_Suppliers WHERE LOWER(TRIM(Supplier_Name)) = LOWER(TRIM(?))",
                    (s_name,)
                )
                dup_sup = cursor.fetchone()
                if dup_sup:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error=f"Supplier '{dup_sup['Supplier_Name']}' already exists ({dup_sup['Supplier_ID']}).")

                supplier_id = _next_seq_id(cursor, 'Dist_Suppliers', 'Supplier_ID', 'SUP-', pad=4)
                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                cursor.execute("""
                    INSERT INTO Dist_Suppliers (
                        Supplier_ID, Supplier_Name, Contact_Person, Phone, Email, Address,
                        Payment_Details, Payment_Terms, Notes, Active, Created_At, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    supplier_id,
                    s_name,
                    _clean_text(request.form.get('contact_person'), ''),
                    _clean_text(request.form.get('phone'), ''),
                    _clean_text(request.form.get('email'), ''),
                    _clean_text(request.form.get('address'), ''),
                    _clean_text(request.form.get('payment_details'), ''),
                    payment_terms,
                    _clean_text(request.form.get('notes'), ''),
                    'Yes',
                    now_str,
                    now_str
                ))
                _log_audit_sql(cursor, actor, 'ADD_DIST_SUPPLIER', 'Distribution', f"Added supplier {s_name} ({supplier_id}) [{payment_terms}]")
                conn.execute("COMMIT")
                return _redir(username, 'suppliers', msg=f"Supplier '{s_name}' added ({supplier_id}).")

            elif action == 'edit_supplier':
                supplier_id = _clean_text(request.form.get('supplier_id'), '')
                s_name = _clean_text(request.form.get('supplier_name'), '')
                if not supplier_id or not s_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error='Supplier ID and Name are required.')

                cursor.execute("SELECT Supplier_Name FROM Dist_Suppliers WHERE Supplier_ID = ?", (supplier_id,))
                prev_sup = cursor.fetchone()
                if not prev_sup:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error=f"Supplier {supplier_id} not found.")
                old_s_name = _clean_text(prev_sup['Supplier_Name'], '')

                cursor.execute(
                    "SELECT Supplier_ID FROM Dist_Suppliers WHERE LOWER(TRIM(Supplier_Name)) = LOWER(TRIM(?)) AND Supplier_ID != ?",
                    (s_name, supplier_id)
                )
                if cursor.fetchone():
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error=f"Another supplier is already named '{s_name}'.")

                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                cursor.execute("""
                    UPDATE Dist_Suppliers
                    SET Supplier_Name = ?, Contact_Person = ?, Phone = ?, Email = ?, Address = ?,
                        Payment_Details = ?, Payment_Terms = ?, Notes = ?, Active = ?, Updated_At = ?
                    WHERE Supplier_ID = ?
                """, (
                    s_name,
                    _clean_text(request.form.get('contact_person'), ''),
                    _clean_text(request.form.get('phone'), ''),
                    _clean_text(request.form.get('email'), ''),
                    _clean_text(request.form.get('address'), ''),
                    _clean_text(request.form.get('payment_details'), ''),
                    payment_terms,
                    _clean_text(request.form.get('notes'), ''),
                    'No' if _clean_text(request.form.get('active'), 'Yes').upper() == 'NO' else 'Yes',
                    now_str,
                    supplier_id
                ))

                # Cascade rename across Stock Catalog & Dropship order lines so nothing breaks
                if old_s_name and old_s_name != s_name:
                    if 'Supplier' in ing_cols:
                        cursor.execute(
                            "UPDATE Ingredients SET Supplier = ? WHERE LOWER(TRIM(COALESCE(Supplier, ''))) = LOWER(TRIM(?))",
                            (s_name, old_s_name)
                        )
                    cursor.execute(
                        "UPDATE Dist_Order_Items SET Supplier_Name = ? WHERE LOWER(TRIM(COALESCE(Supplier_Name, ''))) = LOWER(TRIM(?))",
                        (s_name, old_s_name)
                    )

                _log_audit_sql(cursor, actor, 'EDIT_DIST_SUPPLIER', 'Distribution', f"Updated supplier {s_name} ({supplier_id})")
                conn.execute("COMMIT")
                return _redir(username, 'suppliers', msg=f"Updated supplier '{s_name}'.")

            elif action == 'assign_supplier_items':
                supplier_id = _clean_text(request.form.get('supplier_id'), '')
                if not supplier_id:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error='Supplier ID is required.')

                cursor.execute("SELECT Supplier_Name FROM Dist_Suppliers WHERE Supplier_ID = ?", (supplier_id,))
                sup_row = cursor.fetchone()
                if not sup_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'suppliers', error=f"Supplier {supplier_id} not found.")
                s_name = _clean_text(sup_row['Supplier_Name'], '')

                if 'Supplier' not in ing_cols:
                    cursor.execute("ALTER TABLE Ingredients ADD COLUMN Supplier TEXT DEFAULT ''")

                selected_ids = [_clean_text(x, '') for x in request.form.getlist('ingredient_ids[]') if _clean_text(x, '')]
                selected_set = set(selected_ids)
                sync_vals = request.form.getlist('sync_open_drs')
                sync_open_drs = ('yes' in sync_vals) if sync_vals else True

                # Clear items previously linked to this supplier that were unchecked
                cursor.execute(
                    "SELECT Ingredient_ID FROM Ingredients WHERE LOWER(TRIM(COALESCE(Supplier, ''))) = LOWER(TRIM(?))",
                    (s_name,)
                )
                prev_ids = [str(r['Ingredient_ID']).strip() for r in cursor.fetchall()]
                removed_ids = []
                for pid in prev_ids:
                    if pid not in selected_set:
                        cursor.execute(
                            "UPDATE Ingredients SET Supplier = '' WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                            (pid,)
                        )
                        removed_ids.append(pid)

                # Assign all checked items to this supplier
                for iid in selected_ids:
                    cursor.execute(
                        "UPDATE Ingredients SET Supplier = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (s_name, iid)
                    )

                synced_lines = 0
                synced_orders = []
                if sync_open_drs:
                    assign_map = {iid: s_name for iid in selected_ids}
                    clear_map = {pid: s_name for pid in removed_ids}
                    synced_lines, synced_orders = _sync_open_unpaid_dr_suppliers(
                        cursor, assign_map=assign_map, clear_map=clear_map
                    )

                sync_note = (
                    f" Auto-synced {synced_lines} open unpaid DR line(s) across {len(synced_orders)} DR(s)."
                    if synced_lines > 0 else ""
                )
                _log_audit_sql(
                    cursor, actor, 'ASSIGN_SUPPLIER_ITEMS', 'Distribution',
                    f"Assigned {len(selected_ids)} catalog item(s) to supplier {s_name} ({supplier_id}).{sync_note}"
                )
                conn.execute("COMMIT")
                return _redir(username, 'suppliers', msg=f"Saved {len(selected_ids)} supplied item(s) under '{s_name}'.{sync_note}")

            elif action == 'sync_open_dr_suppliers':
                synced_lines, synced_orders = _sync_open_unpaid_dr_suppliers(cursor, sync_all_non_empty=True)
                _log_audit_sql(
                    cursor, actor, 'SYNC_OPEN_DR_SUPPLIERS', 'Distribution',
                    f"Synced default catalog suppliers to {synced_lines} open unpaid DR line(s) across {len(synced_orders)} DR(s)"
                )
                conn.execute("COMMIT")
                if synced_lines > 0:
                    order_preview = ', '.join(synced_orders[:5]) + (f" (+{len(synced_orders) - 5} more)" if len(synced_orders) > 5 else "")
                    return _redir(
                        username, 'suppliers',
                        msg=f"Synced {synced_lines} open unpaid dropship line(s) across {len(synced_orders)} DR(s): {order_preview}."
                    )
                return _redir(
                    username, 'suppliers',
                    msg="All open unpaid dropship DR lines already match your Suppliers Directory assignments.",
                    alert_type='info'
                )

            elif action == 'create_order':
                client_id = _clean_text(request.form.get('client_id'), '')
                client_name = _clean_text(request.form.get('client_name'), '')
                contact_person = _clean_text(request.form.get('contact_person'), '')
                phone = _clean_text(request.form.get('phone'), '')
                delivery_address = _clean_text(request.form.get('delivery_address'), '')
                po_ref = _clean_text(request.form.get('po_ref'), '')
                notes = _clean_text(request.form.get('notes'), '')
                order_date = _safe_date_str(request.form.get('order_date'), today_str)
                status = _clean_text(request.form.get('order_status'), 'Confirmed')
                if status not in ('Draft', 'Confirmed', 'Partially Delivered', 'Delivered'):
                    status = 'Confirmed'

                allow_negative = (request.form.get('allow_negative') == 'yes')
                save_contract_prices = (request.form.get('save_contract_prices') == 'yes')
                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                terms_raw = _clean_text(request.form.get('terms_days'), '')
                terms_days = _safe_int(terms_raw, PAYMENT_TERM_DAYS.get(payment_terms, 0)) if terms_raw != '' else PAYMENT_TERM_DAYS.get(payment_terms, 0)
                terms_days = max(0, terms_days)

                if client_id:
                    cursor.execute("SELECT * FROM Dist_Clients WHERE Client_ID = ?", (client_id,))
                    c_row = cursor.fetchone()
                    if c_row:
                        if not client_name:
                            client_name = _clean_text(c_row['Client_Name'], '')
                        if not contact_person:
                            contact_person = _clean_text(c_row['Contact_Person'], '')
                        if not phone:
                            phone = _clean_text(c_row['Phone'], '')
                        if not delivery_address:
                            delivery_address = _clean_text(c_row['Address'], '')
                        if not _clean_text(request.form.get('payment_terms'), ''):
                            payment_terms = _clean_text(c_row['Payment_Terms'], 'COD')
                            terms_days = _safe_int(c_row['Terms_Days'], 0)

                if not client_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'orders', error='Please select a saved client or type a buyer/client name.')

                due_date = _compute_due_date(order_date, terms_days)
                discount_amount = max(0.0, _safe_float(request.form.get('discount_amount'), 0.0))
                delivery_fee = max(0.0, _safe_float(request.form.get('delivery_fee'), 0.0))

                parsed_lines, subtotal, total_cogs = _parse_order_lines_from_form(
                    cursor, request.form, brand_select, order_status=status
                )
                if not parsed_lines:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'orders', error='Add at least one item with quantity greater than 0.')

                grand_total = round(max(0.0, subtotal - discount_amount + delivery_fee), 2)
                gross_profit = round((subtotal - discount_amount) - total_cogs, 2)

                date_compact = order_date.replace('-', '')
                order_id = _next_seq_id(cursor, 'Dist_Orders', 'Order_ID', f"DR-{date_compact}-", pad=3)

                cursor.execute("""
                    INSERT INTO Dist_Orders (
                        Order_ID, Client_ID, Client_Name, Contact_Person, Phone, Delivery_Address,
                        Order_Date, Due_Date, Payment_Terms, Terms_Days, Status, Stock_Deducted,
                        Subtotal, Discount_Amount, Delivery_Fee, Grand_Total, Total_COGS, Gross_Profit,
                        Amount_Paid, Balance_Due, Payment_Status, Deduct_Reason, PO_Ref, Notes,
                        Created_By, Created_At, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    order_id, client_id, client_name, contact_person, phone, delivery_address,
                    order_date, due_date, payment_terms, terms_days, status, 0,
                    subtotal, discount_amount, delivery_fee, grand_total, total_cogs, gross_profit,
                    0.0, grand_total, 'Unpaid', '', po_ref, notes,
                    actor, now_str, now_str
                ))

                for ln in parsed_lines:
                    cursor.execute("""
                        INSERT INTO Dist_Order_Items (
                            Order_ID, Ingredient_ID, Item_Name, Item_Type, Sell_Unit, Base_Unit,
                            Qty, Base_Deduct_Per_Unit, Total_Base_Deducted, Unit_Price,
                            Unit_Cost_Snapshot, Line_Total, Line_COGS, Line_Profit,
                            Fulfillment_Type, Supplier_Name, Supplier_Paid, Supplier_Payment_Date,
                            Supplier_Payment_Method, Supplier_Payment_Ref, Supplier_Transfer_Fee,
                            Delivered_Qty, Delivery_Status, Notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        order_id, ln['Ingredient_ID'], ln['Item_Name'], ln['Item_Type'],
                        ln['Sell_Unit'], ln['Base_Unit'], ln['Qty'], ln['Base_Deduct_Per_Unit'],
                        ln['Total_Base_Deducted'], ln['Unit_Price'], ln['Unit_Cost_Snapshot'],
                        ln['Line_Total'], ln['Line_COGS'], ln['Line_Profit'],
                        ln['Fulfillment_Type'], ln['Supplier_Name'], ln['Supplier_Paid'],
                        ln['Supplier_Payment_Date'], ln['Supplier_Payment_Method'],
                        ln['Supplier_Payment_Ref'], ln['Supplier_Transfer_Fee'],
                        ln['Delivered_Qty'], ln['Delivery_Status'], ln['Notes']
                    ))

                    if save_contract_prices and client_id and ln['Ingredient_ID'] and ln['Unit_Price'] > 0:
                        cursor.execute(
                            "SELECT Custom_Price FROM Dist_Client_Prices WHERE Client_ID = ? AND Ingredient_ID = ?",
                            (client_id, ln['Ingredient_ID'])
                        )
                        prev_p = cursor.fetchone()
                        old_price = _safe_float(prev_p['Custom_Price'], 0.0) if prev_p else 0.0
                        cursor.execute("""
                            INSERT OR REPLACE INTO Dist_Client_Prices (
                                Client_ID, Ingredient_ID, Custom_Price, Sell_Unit, Base_Deduct_Per_Unit, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?)
                        """, (client_id, ln['Ingredient_ID'], ln['Unit_Price'], ln['Sell_Unit'], ln['Base_Deduct_Per_Unit'], now_str))
                        if abs(old_price - ln['Unit_Price']) > 0.005:
                            cursor.execute("""
                                INSERT INTO Dist_Price_History (
                                    Ingredient_ID, Item_Name, Client_ID, Event_Type, Old_Value, New_Value,
                                    Unit_Label, Notes, Changed_By, Changed_At
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                ln['Ingredient_ID'], ln['Item_Name'], client_id, 'CLIENT_PRICE_UPDATE',
                                old_price, ln['Unit_Price'], ln['Sell_Unit'],
                                f"Saved from DR {order_id}", actor, now_str
                            ))

                has_wh_stock_lines = any(
                    ln['Fulfillment_Type'] != 'DROPSHIP' and ln['Ingredient_ID'] and ln['Total_Base_Deducted'] > 0
                    for ln in parsed_lines
                )
                dropship_count = sum(1 for ln in parsed_lines if ln['Fulfillment_Type'] == 'DROPSHIP')

                stock_note = 'Draft saved (stock not deducted yet).'
                if status in ('Confirmed', 'Partially Delivered', 'Delivered'):
                    if has_wh_stock_lines:
                        ok, err_msg = _deduct_order_stock(cursor, order_id, client_name, allow_negative=allow_negative)
                        if not ok:
                            conn.execute("ROLLBACK")
                            return _redir(username, 'orders', error=err_msg)
                        cursor.execute("UPDATE Dist_Orders SET Stock_Deducted = 1 WHERE Order_ID = ?", (order_id,))
                        if dropship_count > 0:
                            stock_note = f'Warehouse stock deducted ({dropship_count} dropship line(s) skipped).'
                        else:
                            stock_note = 'Warehouse stock deducted.'
                    elif dropship_count > 0:
                        stock_note = 'Dropship order logged (local warehouse stock untouched).'
                    else:
                        stock_note = 'Custom order logged (no inventory stock deducted).'

                init_paid = max(0.0, _safe_float(request.form.get('initial_payment'), 0.0))
                if init_paid > 0:
                    init_method = _clean_text(request.form.get('initial_payment_method'), 'Cash')
                    if init_method not in ALLOWED_PAYMENT_METHODS:
                        init_method = 'Cash'
                    pay_id = _next_seq_id(cursor, 'Dist_Payments', 'Payment_ID', f"PAY-{date_compact}-", pad=3)
                    cursor.execute("""
                        INSERT INTO Dist_Payments (
                            Payment_ID, Order_ID, Client_ID, Payment_Date, Amount, Method,
                            Reference_No, Notes, Recorded_By, Created_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        pay_id, order_id, client_id, order_date, round(init_paid, 2),
                        init_method, _clean_text(request.form.get('initial_payment_ref'), ''),
                        f"Initial payment on order creation ({order_id})", actor, now_str
                    ))
                    _recalc_order_payment_status(cursor, order_id)

                _log_audit_sql(
                    cursor, actor, 'CREATE_DIST_ORDER', 'Distribution',
                    f"Created {order_id} for {client_name} | Status: {status} | Total: PHP {grand_total:,.2f} | Items: {len(parsed_lines)} (Dropship: {dropship_count})"
                )
                conn.execute("COMMIT")
                return _redir(username, 'orders', msg=f"Created {order_id} for {client_name} (PHP {grand_total:,.2f}). {stock_note}")

            elif action == 'edit_order':
                order_id = _clean_text(request.form.get('order_id'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'orders')
                if return_tab not in ('orders', 'clients', 'suppliers', 'receivables', 'prices', 'dropship'):
                    return_tab = 'orders'

                if not order_id:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Order ID is required to edit a Delivery Receipt.')

                cursor.execute("SELECT * FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
                ord_row = cursor.fetchone()
                if not ord_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Order {order_id} not found.")

                old_status = _clean_text(ord_row['Status'], 'Confirmed')
                if old_status == 'Cancelled':
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"{order_id} is cancelled/void and cannot be edited. Create a new DR instead.")

                old_stock_deducted = _safe_int(ord_row['Stock_Deducted'], 0)
                old_client_name = _clean_text(ord_row['Client_Name'], '')
                old_grand_total = _safe_float(ord_row['Grand_Total'], 0.0)

                cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ?", (order_id,))
                existing_rows_by_id = {int(r['Item_Row_ID']): dict(r) for r in cursor.fetchall()}

                client_id = _clean_text(request.form.get('client_id'), '')
                client_name = _clean_text(request.form.get('client_name'), '')
                contact_person = _clean_text(request.form.get('contact_person'), '')
                phone = _clean_text(request.form.get('phone'), '')
                delivery_address = _clean_text(request.form.get('delivery_address'), '')
                po_ref = _clean_text(request.form.get('po_ref'), '')
                notes = _clean_text(request.form.get('notes'), '')
                order_date = _safe_date_str(request.form.get('order_date'), _clean_text(ord_row['Order_Date'], today_str))
                status = _clean_text(request.form.get('order_status'), old_status)
                if status not in ('Draft', 'Confirmed', 'Partially Delivered', 'Delivered'):
                    status = old_status if old_status in ('Draft', 'Confirmed', 'Partially Delivered', 'Delivered') else 'Confirmed'

                allow_negative = (request.form.get('allow_negative') == 'yes')
                save_contract_prices = (request.form.get('save_contract_prices') == 'yes')
                payment_terms = _clean_text(request.form.get('payment_terms'), 'COD') or 'COD'
                terms_raw = _clean_text(request.form.get('terms_days'), '')
                terms_days = _safe_int(terms_raw, PAYMENT_TERM_DAYS.get(payment_terms, 0)) if terms_raw != '' else PAYMENT_TERM_DAYS.get(payment_terms, 0)
                terms_days = max(0, terms_days)

                if client_id:
                    cursor.execute("SELECT * FROM Dist_Clients WHERE Client_ID = ?", (client_id,))
                    c_row = cursor.fetchone()
                    if c_row:
                        if not client_name:
                            client_name = _clean_text(c_row['Client_Name'], '')
                        if not contact_person:
                            contact_person = _clean_text(c_row['Contact_Person'], '')
                        if not phone:
                            phone = _clean_text(c_row['Phone'], '')
                        if not delivery_address:
                            delivery_address = _clean_text(c_row['Address'], '')

                if not client_name:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Please select a saved client or type a buyer/client name.')

                due_date = _compute_due_date(order_date, terms_days)
                discount_amount = max(0.0, _safe_float(request.form.get('discount_amount'), 0.0))
                delivery_fee = max(0.0, _safe_float(request.form.get('delivery_fee'), 0.0))

                parsed_lines, subtotal, total_cogs = _parse_order_lines_from_form(
                    cursor, request.form, brand_select, existing_rows_by_id=existing_rows_by_id, order_status=status
                )
                if not parsed_lines:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Keep or add at least one item with quantity greater than 0.')

                # If editing a Partially Delivered DR and all lines happen to be delivered, keep status accurate
                if status == 'Partially Delivered':
                    all_done = all(ln['Delivered_Qty'] >= ln['Qty'] - 1e-6 for ln in parsed_lines)
                    if all_done:
                        status = 'Delivered'

                grand_total = round(max(0.0, subtotal - discount_amount + delivery_fee), 2)
                gross_profit = round((subtotal - discount_amount) - total_cogs, 2)

                if old_stock_deducted == 1:
                    _restore_order_stock(
                        cursor,
                        order_id,
                        old_client_name,
                        change_type='WHOLESALE_EDIT_RESTORE',
                        audit_prefix='DSE',
                        reason_prefix='Edited DR'
                    )

                cursor.execute("DELETE FROM Dist_Order_Items WHERE Order_ID = ?", (order_id,))
                for ln in parsed_lines:
                    cursor.execute("""
                        INSERT INTO Dist_Order_Items (
                            Order_ID, Ingredient_ID, Item_Name, Item_Type, Sell_Unit, Base_Unit,
                            Qty, Base_Deduct_Per_Unit, Total_Base_Deducted, Unit_Price,
                            Unit_Cost_Snapshot, Line_Total, Line_COGS, Line_Profit,
                            Fulfillment_Type, Supplier_Name, Supplier_Paid, Supplier_Payment_Date,
                            Supplier_Payment_Method, Supplier_Payment_Ref, Supplier_Transfer_Fee,
                            Delivered_Qty, Delivery_Status, Notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        order_id, ln['Ingredient_ID'], ln['Item_Name'], ln['Item_Type'],
                        ln['Sell_Unit'], ln['Base_Unit'], ln['Qty'], ln['Base_Deduct_Per_Unit'],
                        ln['Total_Base_Deducted'], ln['Unit_Price'], ln['Unit_Cost_Snapshot'],
                        ln['Line_Total'], ln['Line_COGS'], ln['Line_Profit'],
                        ln['Fulfillment_Type'], ln['Supplier_Name'], ln['Supplier_Paid'],
                        ln['Supplier_Payment_Date'], ln['Supplier_Payment_Method'],
                        ln['Supplier_Payment_Ref'], ln['Supplier_Transfer_Fee'],
                        ln['Delivered_Qty'], ln['Delivery_Status'], ln['Notes']
                    ))

                    if save_contract_prices and client_id and ln['Ingredient_ID'] and ln['Unit_Price'] > 0:
                        cursor.execute(
                            "SELECT Custom_Price FROM Dist_Client_Prices WHERE Client_ID = ? AND Ingredient_ID = ?",
                            (client_id, ln['Ingredient_ID'])
                        )
                        prev_p = cursor.fetchone()
                        old_price = _safe_float(prev_p['Custom_Price'], 0.0) if prev_p else 0.0
                        cursor.execute("""
                            INSERT OR REPLACE INTO Dist_Client_Prices (
                                Client_ID, Ingredient_ID, Custom_Price, Sell_Unit, Base_Deduct_Per_Unit, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?)
                        """, (client_id, ln['Ingredient_ID'], ln['Unit_Price'], ln['Sell_Unit'], ln['Base_Deduct_Per_Unit'], now_str))
                        if abs(old_price - ln['Unit_Price']) > 0.005:
                            cursor.execute("""
                                INSERT INTO Dist_Price_History (
                                    Ingredient_ID, Item_Name, Client_ID, Event_Type, Old_Value, New_Value,
                                    Unit_Label, Notes, Changed_By, Changed_At
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                ln['Ingredient_ID'], ln['Item_Name'], client_id, 'CLIENT_PRICE_UPDATE',
                                old_price, ln['Unit_Price'], ln['Sell_Unit'],
                                f"Updated via edit of DR {order_id}", actor, now_str
                            ))

                cursor.execute("""
                    UPDATE Dist_Orders
                    SET Client_ID = ?, Client_Name = ?, Contact_Person = ?, Phone = ?, Delivery_Address = ?,
                        Order_Date = ?, Due_Date = ?, Payment_Terms = ?, Terms_Days = ?, Status = ?,
                        Stock_Deducted = 0, Subtotal = ?, Discount_Amount = ?, Delivery_Fee = ?,
                        Grand_Total = ?, Total_COGS = ?, Gross_Profit = ?, PO_Ref = ?, Notes = ?, Updated_At = ?
                    WHERE Order_ID = ?
                """, (
                    client_id, client_name, contact_person, phone, delivery_address,
                    order_date, due_date, payment_terms, terms_days, status,
                    subtotal, discount_amount, delivery_fee,
                    grand_total, total_cogs, gross_profit, po_ref, notes, now_str,
                    order_id
                ))

                has_wh_stock_lines = any(
                    ln['Fulfillment_Type'] != 'DROPSHIP' and ln['Ingredient_ID'] and ln['Total_Base_Deducted'] > 0
                    for ln in parsed_lines
                )
                dropship_count = sum(1 for ln in parsed_lines if ln['Fulfillment_Type'] == 'DROPSHIP')

                if status in ('Confirmed', 'Partially Delivered', 'Delivered'):
                    if has_wh_stock_lines:
                        ok, err_msg = _deduct_order_stock(cursor, order_id, client_name, allow_negative=allow_negative)
                        if not ok:
                            conn.execute("ROLLBACK")
                            return _redir(username, return_tab, error=err_msg)
                        cursor.execute("UPDATE Dist_Orders SET Stock_Deducted = 1 WHERE Order_ID = ?", (order_id,))
                        stock_note = 'Warehouse stock resynced.' if old_stock_deducted == 1 else 'Warehouse stock deducted.'
                    elif dropship_count > 0:
                        stock_note = 'Dropship lines updated (local warehouse stock untouched).'
                    else:
                        stock_note = 'Custom items updated (no warehouse stock deducted).'
                else:
                    stock_note = 'Draft updated (prior stock restored to warehouse).' if old_stock_deducted == 1 else 'Draft updated (stock not deducted).'

                _recalc_order_payment_status(cursor, order_id)

                _log_audit_sql(
                    cursor, actor, 'EDIT_DIST_ORDER', 'Distribution',
                    f"Edited {order_id} for {client_name} | Status: {old_status}->{status} | Total: PHP {old_grand_total:,.2f} -> PHP {grand_total:,.2f} | Items: {len(parsed_lines)} (Dropship: {dropship_count})"
                )
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=f"Updated {order_id} for {client_name} (PHP {grand_total:,.2f}). {stock_note}")

            # 4. RECORD PARTIAL / FULL SHIPMENT & BACKORDER TRACKING PER LINE ITEM
            elif action == 'record_partial_delivery':
                order_id = _clean_text(request.form.get('order_id'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'orders')
                allow_negative = (request.form.get('allow_negative') == 'yes')
                shipment_note = _clean_text(request.form.get('shipment_note'), '')

                if return_tab not in ('orders', 'clients', 'suppliers', 'receivables', 'prices', 'dropship'):
                    return_tab = 'orders'

                cursor.execute("SELECT * FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
                ord_row = cursor.fetchone()
                if not ord_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Order {order_id} not found.")
                old_status = _clean_text(ord_row['Status'], 'Confirmed')
                if old_status == 'Cancelled':
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"{order_id} is cancelled/void.")

                stock_deducted = _safe_int(ord_row['Stock_Deducted'], 0)
                if stock_deducted == 0 and old_status == 'Draft':
                    ok, err_msg, did_deduct = _refresh_order_cogs_and_confirm_stock(cursor, ord_row, allow_negative=allow_negative)
                    if not ok:
                        conn.execute("ROLLBACK")
                        return _redir(username, return_tab, error=err_msg)
                    if did_deduct:
                        cursor.execute("UPDATE Dist_Orders SET Stock_Deducted = 1 WHERE Order_ID = ?", (order_id,))

                row_ids = request.form.getlist('item_row_id[]')
                ship_qtys = request.form.getlist('ship_qty[]')
                backorder_ids = {_safe_int(x, 0) for x in request.form.getlist('backorder_row_id[]')}

                ship_map = {}
                for rid_s, sq_s in zip(row_ids, ship_qtys):
                    rid = _safe_int(rid_s, 0)
                    if rid > 0:
                        ship_map[rid] = max(0.0, _safe_float(sq_s, 0.0))

                cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ? ORDER BY Item_Row_ID ASC", (order_id,))
                ord_items = [dict(r) for r in cursor.fetchall()]

                shipped_lines_count = 0
                fully_delivered_lines = 0
                any_delivered = False
                any_backordered = False
                remaining_lines_list = []

                for it in ord_items:
                    rid = int(it['Item_Row_ID'])
                    qty = _safe_float(it.get('Qty'), 0.0)
                    prev_deliv = max(0.0, _safe_float(it.get('Delivered_Qty'), 0.0))
                    add_ship = ship_map.get(rid, 0.0)
                    new_deliv = round(min(qty, prev_deliv + add_ship), 4)
                    if add_ship > 1e-6:
                        shipped_lines_count += 1

                    is_bo = (rid in backorder_ids)
                    prev_status = _clean_text(it.get('Delivery_Status'), 'PENDING').upper()

                    if new_deliv >= qty - 1e-6:
                        new_line_status = 'DELIVERED'
                        fully_delivered_lines += 1
                        any_delivered = True
                    elif new_deliv > 1e-6:
                        new_line_status = 'PARTIAL'
                        any_delivered = True
                        any_backordered = True
                        remaining_lines_list.append(f"{it['Item_Name']} ({qty - new_deliv:g} left)")
                    elif is_bo or prev_status == 'BACKORDERED':
                        new_line_status = 'BACKORDERED'
                        any_backordered = True
                        remaining_lines_list.append(f"{it['Item_Name']} ({qty:g} backordered)")
                    else:
                        new_line_status = 'PENDING'
                        remaining_lines_list.append(f"{it['Item_Name']} ({qty:g} pending)")

                    cursor.execute(
                        "UPDATE Dist_Order_Items SET Delivered_Qty = ?, Delivery_Status = ? WHERE Item_Row_ID = ?",
                        (new_deliv, new_line_status, rid)
                    )

                if ord_items and fully_delivered_lines == len(ord_items):
                    new_order_status = 'Delivered'
                    msg_txt = f"{order_id}: All items delivered — DR is now marked Delivered (Closed)."
                elif any_delivered or any_backordered:
                    # Mark untouched PENDING items as BACKORDERED when other items on the DR have already shipped
                    if any_delivered:
                        cursor.execute(
                            "UPDATE Dist_Order_Items SET Delivery_Status = 'BACKORDERED' WHERE Order_ID = ? AND Delivery_Status = 'PENDING' AND Delivered_Qty <= 0.0001",
                            (order_id,)
                        )
                    new_order_status = 'Partially Delivered'
                    rem_preview = ", ".join(remaining_lines_list[:3])
                    if len(remaining_lines_list) > 3:
                        rem_preview += f" (+{len(remaining_lines_list) - 3} more)"
                    msg_txt = f"{order_id} updated to Partially Delivered ({fully_delivered_lines}/{len(ord_items)} complete). Still owed to client: {rem_preview}."
                else:
                    new_order_status = 'Confirmed'
                    msg_txt = f"{order_id} remains Confirmed (no items marked shipped yet)."

                cursor.execute(
                    "UPDATE Dist_Orders SET Status = ?, Updated_At = ? WHERE Order_ID = ?",
                    (new_order_status, now_str, order_id)
                )
                note_suffix = f" | Note: {shipment_note}" if shipment_note else ""
                _log_audit_sql(
                    cursor, actor, 'PARTIAL_DIST_DELIVERY', 'Distribution',
                    f"{order_id} ({ord_row['Client_Name']}): {old_status} -> {new_order_status} | Updated {shipped_lines_count} shipped line(s) | Remaining: {len(remaining_lines_list)}{note_suffix}"
                )
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=msg_txt, alert_type='success' if new_order_status == 'Delivered' else 'info')

            # 4B. UPDATE ORDER STATUS (CONFIRM / DELIVER ALL / CANCEL + AUTO STOCK SYNC)
            elif action == 'update_order_status':
                order_id = _clean_text(request.form.get('order_id'), '')
                new_status = _clean_text(request.form.get('new_status'), '')
                allow_negative = (request.form.get('allow_negative') == 'yes')
                return_tab = _clean_text(request.form.get('return_tab'), 'orders')
                if new_status not in ALLOWED_ORDER_STATUSES:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Invalid order status.')

                cursor.execute("SELECT * FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
                ord_row = cursor.fetchone()
                if not ord_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Order {order_id} not found.")

                old_status = _clean_text(ord_row['Status'], 'Confirmed')
                stock_deducted = _safe_int(ord_row['Stock_Deducted'], 0)
                client_name = _clean_text(ord_row['Client_Name'], '')

                if old_status == 'Cancelled' and new_status != 'Cancelled':
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"{order_id} is cancelled/void. Create a new DR instead to keep audit history clean.")

                if new_status == 'Cancelled':
                    if stock_deducted == 1:
                        _restore_order_stock(cursor, order_id, client_name)
                    cursor.execute(
                        "UPDATE Dist_Orders SET Status = 'Cancelled', Stock_Deducted = 0, Updated_At = ? WHERE Order_ID = ?",
                        (now_str, order_id)
                    )
                    _recalc_order_payment_status(cursor, order_id)
                    msg_text = f"Cancelled {order_id}." + (" Deducted warehouse stock has been restored (dropship lines untouched)." if stock_deducted == 1 else "")
                    a_type = 'warning'
                elif new_status in ('Confirmed', 'Partially Delivered', 'Delivered'):
                    if stock_deducted == 0 and old_status == 'Draft':
                        ok, err_msg, did_deduct = _refresh_order_cogs_and_confirm_stock(cursor, ord_row, allow_negative=allow_negative)
                        if not ok:
                            conn.execute("ROLLBACK")
                            return _redir(username, return_tab, error=err_msg)
                        cursor.execute(
                            "UPDATE Dist_Orders SET Status = ?, Stock_Deducted = ?, Updated_At = ? WHERE Order_ID = ?",
                            (new_status, 1 if did_deduct else 0, now_str, order_id)
                        )
                        msg_text = f"{order_id} updated to {new_status}" + (" and warehouse stock deducted." if did_deduct else " (dropship only — local warehouse stock untouched).")
                    else:
                        cursor.execute(
                            "UPDATE Dist_Orders SET Status = ?, Updated_At = ? WHERE Order_ID = ?",
                            (new_status, now_str, order_id)
                        )
                        msg_text = f"{order_id} marked as {new_status}."

                    if new_status == 'Delivered':
                        cursor.execute(
                            "UPDATE Dist_Order_Items SET Delivered_Qty = Qty, Delivery_Status = 'DELIVERED' WHERE Order_ID = ?",
                            (order_id,)
                        )
                    a_type = 'success'
                else:
                    cursor.execute(
                        "UPDATE Dist_Orders SET Status = ?, Updated_At = ? WHERE Order_ID = ?",
                        (new_status, now_str, order_id)
                    )
                    msg_text = f"{order_id} status updated to {new_status}."
                    a_type = 'success'

                _log_audit_sql(cursor, actor, 'UPDATE_DIST_ORDER_STATUS', 'Distribution', f"{order_id}: {old_status} -> {new_status}")
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=msg_text, alert_type=a_type)

            elif action == 'record_payment':
                order_id = _clean_text(request.form.get('order_id'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'receivables')
                pay_amount = round(_safe_float(request.form.get('amount'), 0.0), 2)
                pay_date = _safe_date_str(request.form.get('payment_date'), today_str)
                method = _clean_text(request.form.get('method'), 'Cash')
                if method not in ALLOWED_PAYMENT_METHODS:
                    method = 'Cash'
                ref_no = _clean_text(request.form.get('reference_no'), '')
                p_notes = _clean_text(request.form.get('notes'), '')

                if not order_id or pay_amount <= 0:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Enter a valid payment amount greater than 0.')

                cursor.execute("SELECT * FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
                ord_row = cursor.fetchone()
                if not ord_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Order {order_id} not found.")
                if _clean_text(ord_row['Status'], '') == 'Cancelled':
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Cannot record payment on cancelled order {order_id}.")

                date_compact = pay_date.replace('-', '')
                pay_id = _next_seq_id(cursor, 'Dist_Payments', 'Payment_ID', f"PAY-{date_compact}-", pad=3)
                cursor.execute("""
                    INSERT INTO Dist_Payments (
                        Payment_ID, Order_ID, Client_ID, Payment_Date, Amount, Method,
                        Reference_No, Notes, Recorded_By, Created_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    pay_id, order_id, _clean_text(ord_row['Client_ID'], ''), pay_date,
                    pay_amount, method, ref_no, p_notes, actor, now_str
                ))
                _recalc_order_payment_status(cursor, order_id)
                _log_audit_sql(
                    cursor, actor, 'RECORD_DIST_PAYMENT', 'Distribution',
                    f"{pay_id} for {order_id}: PHP {pay_amount:,.2f} via {method} (Ref: {ref_no or 'N/A'})"
                )
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=f"Recorded PHP {pay_amount:,.2f} payment ({pay_id}) for {order_id}.")

            elif action == 'edit_payment':
                payment_id = _clean_text(request.form.get('payment_id'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'receivables')
                if return_tab not in ('orders', 'clients', 'suppliers', 'receivables', 'prices', 'dropship'):
                    return_tab = 'receivables'

                pay_amount = round(_safe_float(request.form.get('amount'), 0.0), 2)
                pay_date = _safe_date_str(request.form.get('payment_date'), today_str)
                method = _clean_text(request.form.get('method'), 'Cash')
                if method not in ALLOWED_PAYMENT_METHODS:
                    method = 'Cash'
                ref_no = _clean_text(request.form.get('reference_no'), '')
                p_notes = _clean_text(request.form.get('notes'), '')

                if not payment_id or pay_amount <= 0:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Payment ID and a valid amount greater than 0 are required.')

                cursor.execute("SELECT * FROM Dist_Payments WHERE Payment_ID = ?", (payment_id,))
                p_row = cursor.fetchone()
                if not p_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Payment {payment_id} not found.")

                order_id = str(p_row['Order_ID'])
                cursor.execute("SELECT Status FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
                ord_row = cursor.fetchone()
                if ord_row and _clean_text(ord_row['Status'], '') == 'Cancelled':
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Cannot edit payment on cancelled order {order_id}.")

                old_amt = _safe_float(p_row['Amount'], 0.0)
                old_method = _clean_text(p_row['Method'], 'Cash')

                cursor.execute("""
                    UPDATE Dist_Payments
                    SET Payment_Date = ?, Amount = ?, Method = ?, Reference_No = ?, Notes = ?
                    WHERE Payment_ID = ?
                """, (pay_date, pay_amount, method, ref_no, p_notes, payment_id))
                _recalc_order_payment_status(cursor, order_id)
                _log_audit_sql(
                    cursor, actor, 'EDIT_DIST_PAYMENT', 'Distribution',
                    f"Edited {payment_id} on {order_id}: PHP {old_amt:,.2f} ({old_method}) -> PHP {pay_amount:,.2f} ({method}) | Ref: {ref_no or 'N/A'}"
                )
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=f"Updated payment {payment_id} on {order_id} (PHP {pay_amount:,.2f} via {method}).")

            elif action == 'delete_payment':
                payment_id = _clean_text(request.form.get('payment_id'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'receivables')
                cursor.execute("SELECT Order_ID, Amount FROM Dist_Payments WHERE Payment_ID = ?", (payment_id,))
                p_row = cursor.fetchone()
                if not p_row:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error=f"Payment {payment_id} not found.")

                order_id = str(p_row['Order_ID'])
                amt = _safe_float(p_row['Amount'], 0.0)
                cursor.execute("DELETE FROM Dist_Payments WHERE Payment_ID = ?", (payment_id,))
                _recalc_order_payment_status(cursor, order_id)
                _log_audit_sql(cursor, actor, 'DELETE_DIST_PAYMENT', 'Distribution', f"Removed {payment_id} (PHP {amt:,.2f}) from {order_id}")
                conn.execute("COMMIT")
                return _redir(username, return_tab, msg=f"Removed payment {payment_id} (PHP {amt:,.2f}) from {order_id}.", alert_type='warning')

            elif action == 'save_client_price':
                client_id = _clean_text(request.form.get('client_id'), '')
                ing_id = _clean_text(request.form.get('ingredient_id'), '')
                custom_price = round(max(0.0, _safe_float(request.form.get('custom_price'), 0.0)), 2)
                sell_unit = _clean_text(request.form.get('sell_unit'), '')
                deduct_qty = max(0.0, _safe_float(request.form.get('deduct_per_unit'), 0.0))
                p_notes = _clean_text(request.form.get('notes'), 'Contract price update')

                if not client_id or not ing_id or custom_price <= 0:
                    conn.execute("ROLLBACK")
                    return _redir(username, 'prices', error='Select a client, item, and enter a contract price greater than 0.')

                cursor.execute(
                    f"SELECT Ingredient_Name, {brand_select}, Unit, Purchase_Unit, Pack_Size FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                    (ing_id,)
                )
                ing_row = cursor.fetchone()
                item_name = format_ingredient_display_name(ing_row['Ingredient_Name'], ing_row['Brand']) if ing_row else ing_id
                if not sell_unit and ing_row:
                    sell_unit = _clean_text(ing_row['Purchase_Unit'], _clean_text(ing_row['Unit'], 'pack'))
                if deduct_qty <= 0 and ing_row:
                    deduct_qty = max(1.0, _safe_float(ing_row['Pack_Size'], 1.0))

                cursor.execute(
                    "SELECT Custom_Price FROM Dist_Client_Prices WHERE Client_ID = ? AND Ingredient_ID = ?",
                    (client_id, ing_id)
                )
                prev_row = cursor.fetchone()
                old_val = _safe_float(prev_row['Custom_Price'], 0.0) if prev_row else 0.0

                cursor.execute("""
                    INSERT OR REPLACE INTO Dist_Client_Prices (
                        Client_ID, Ingredient_ID, Custom_Price, Sell_Unit, Base_Deduct_Per_Unit, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (client_id, ing_id, custom_price, sell_unit, deduct_qty, now_str))

                cursor.execute("""
                    INSERT INTO Dist_Price_History (
                        Ingredient_ID, Item_Name, Client_ID, Event_Type, Old_Value, New_Value,
                        Unit_Label, Notes, Changed_By, Changed_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ing_id, item_name, client_id, 'CLIENT_PRICE_UPDATE',
                    old_val, custom_price, sell_unit, p_notes, actor, now_str
                ))
                _log_audit_sql(
                    cursor, actor, 'UPDATE_CLIENT_PRICE', 'Distribution',
                    f"Contract price for {client_id} / {item_name}: PHP {old_val:,.2f} -> PHP {custom_price:,.2f} ({sell_unit})"
                )
                conn.execute("COMMIT")
                return _redir(username, 'prices', msg=f"Saved contract price for {item_name}: PHP {custom_price:,.2f} / {sell_unit}.")

            elif action == 'delete_client_price':
                client_id = _clean_text(request.form.get('client_id'), '')
                ing_id = _clean_text(request.form.get('ingredient_id'), '')
                cursor.execute("DELETE FROM Dist_Client_Prices WHERE Client_ID = ? AND Ingredient_ID = ?", (client_id, ing_id))
                _log_audit_sql(cursor, actor, 'DELETE_CLIENT_PRICE', 'Distribution', f"Removed contract price override for {client_id} / {ing_id}")
                conn.execute("COMMIT")
                return _redir(username, 'prices', msg='Contract price override removed.', alert_type='warning')

            # 9. UPDATE DROPSHIP SUPPLIER PAYMENT (SUPPORTS BATCH CHECKBOXES item_row_ids[], SINGLE ITEM, OR PER-ORDER/SUPPLIER)
            elif action == 'update_supplier_payment':
                order_id = _clean_text(request.form.get('order_id'), '')
                item_row_id_raw = _clean_text(request.form.get('item_row_id'), '')
                batch_row_ids = [_safe_int(x, 0) for x in request.form.getlist('item_row_ids[]') if _safe_int(x, 0) > 0]
                supplier_filter = _clean_text(request.form.get('supplier_name'), '')
                return_tab = _clean_text(request.form.get('return_tab'), 'orders')
                if return_tab not in ('orders', 'clients', 'suppliers', 'receivables', 'prices', 'dropship'):
                    return_tab = 'orders'

                raw_paid = _clean_text(request.form.get('supplier_paid'), '1').lower()
                is_paid = 1 if raw_paid in ('1', 'yes', 'true', 'paid') else 0
                pay_date = _safe_date_str(request.form.get('supplier_payment_date'), today_str) if is_paid else ''
                pay_method = _clean_text(request.form.get('supplier_payment_method'), 'GCash') if is_paid else ''
                if is_paid and pay_method not in ALLOWED_PAYMENT_METHODS:
                    pay_method = 'Other'
                pay_ref = _clean_text(request.form.get('supplier_payment_ref'), '') if is_paid else ''
                transfer_fee = round(max(0.0, _safe_float(request.form.get('transfer_fee'), 0.0)), 2) if is_paid else 0.0

                fee_expense_payload = None
                undo_fee_notice = ''
                success_msg = ''

                if batch_row_ids:
                    placeholders = ','.join(['?'] * len(batch_row_ids))
                    if is_paid:
                        cursor.execute(f"""
                            SELECT Item_Row_ID, Order_ID, Item_Name, Supplier_Name, Line_COGS
                            FROM Dist_Order_Items
                            WHERE Item_Row_ID IN ({placeholders})
                              AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                              AND COALESCE(Supplier_Paid, 0) = 0
                            ORDER BY Item_Row_ID ASC
                        """, batch_row_ids)
                    else:
                        cursor.execute(f"""
                            SELECT Item_Row_ID, Order_ID, Item_Name, Supplier_Name, Line_COGS
                            FROM Dist_Order_Items
                            WHERE Item_Row_ID IN ({placeholders})
                              AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                            ORDER BY Item_Row_ID ASC
                        """, batch_row_ids)
                    target_rows = cursor.fetchall()
                    if not target_rows:
                        conn.execute("ROLLBACK")
                        return _redir(username, return_tab, error='Select at least one unpaid dropship item to pay.')

                    total_settled_cogs = 0.0
                    sup_names_found = []
                    order_ids_found = []
                    for idx_r, tr_row in enumerate(target_rows):
                        row_fee = transfer_fee if (is_paid and idx_r == 0) else 0.0
                        cursor.execute("""
                            UPDATE Dist_Order_Items
                            SET Supplier_Paid = ?, Supplier_Payment_Date = ?, Supplier_Payment_Method = ?,
                                Supplier_Payment_Ref = ?, Supplier_Transfer_Fee = ?
                            WHERE Item_Row_ID = ?
                        """, (is_paid, pay_date, pay_method, pay_ref, row_fee, tr_row['Item_Row_ID']))
                        total_settled_cogs += _safe_float(tr_row['Line_COGS'], 0.0)
                        sn = _clean_text(tr_row['Supplier_Name'], '') or 'Unspecified'
                        if sn not in sup_names_found:
                            sup_names_found.append(sn)
                        oid_str = str(tr_row['Order_ID'])
                        if oid_str not in order_ids_found:
                            order_ids_found.append(oid_str)

                    sup_summary = supplier_filter or ', '.join(sup_names_found)
                    orders_summary = ', '.join(order_ids_found)
                    status_lbl = 'Paid' if is_paid else 'Unpaid'
                    fee_audit_str = f" | Transfer Fee: PHP {transfer_fee:,.2f}" if (is_paid and transfer_fee > 0) else ""
                    _log_audit_sql(
                        cursor, actor, 'UPDATE_DROPSHIP_SUPPLIER_PAY', 'Distribution',
                        f"Batch supplier payout ({status_lbl}): {sup_summary} | {len(target_rows)} item(s) on {orders_summary} | Total: PHP {total_settled_cogs:,.2f} | Method: {pay_method or 'N/A'} | Ref: {pay_ref or 'N/A'}{fee_audit_str}"
                    )
                    if is_paid and transfer_fee > 0:
                        fee_expense_payload = {
                            'Expense_Date': pay_date,
                            'Expense_Type': 'Operational',
                            'Description': f"Bank / E-Wallet Transfer Fee: {sup_summary} ({orders_summary})",
                            'Amount': transfer_fee,
                            'Category': 'Bank & Transfer Fees',
                            'Payment_Method': pay_method,
                            'Notes': f"Auto-logged transfer fee on batch dropship supplier payout ({len(target_rows)} item(s), PHP {total_settled_cogs:,.2f}). Ref: {pay_ref or 'N/A'}"
                        }
                    success_msg = f"Settled {len(target_rows)} item(s) for {sup_summary} (Invoice Total: PHP {total_settled_cogs:,.2f} via {pay_method})."

                elif item_row_id_raw:
                    item_row_id = _safe_int(item_row_id_raw, 0)
                    cursor.execute(
                        "SELECT Item_Row_ID, Order_ID, Item_Name, Supplier_Name, Fulfillment_Type, Supplier_Transfer_Fee FROM Dist_Order_Items WHERE Item_Row_ID = ?",
                        (item_row_id,)
                    )
                    it_row = cursor.fetchone()
                    if not it_row or _clean_text(it_row['Fulfillment_Type'], 'WAREHOUSE').upper() != 'DROPSHIP':
                        conn.execute("ROLLBACK")
                        return _redir(username, return_tab, error='Dropship line item not found.')

                    prev_fee = round(_safe_float(it_row['Supplier_Transfer_Fee'], 0.0), 2)
                    cursor.execute("""
                        UPDATE Dist_Order_Items
                        SET Supplier_Paid = ?, Supplier_Payment_Date = ?, Supplier_Payment_Method = ?,
                            Supplier_Payment_Ref = ?, Supplier_Transfer_Fee = ?
                        WHERE Item_Row_ID = ?
                    """, (is_paid, pay_date, pay_method, pay_ref, transfer_fee, item_row_id))

                    sup_lbl = _clean_text(it_row['Supplier_Name'], 'Dropship Supplier') or 'Dropship Supplier'
                    lbl = f"{it_row['Item_Name']} ({it_row['Order_ID']})"
                    status_lbl = 'Paid' if is_paid else 'Unpaid'
                    fee_audit_str = f" | Transfer Fee: PHP {transfer_fee:,.2f}" if (is_paid and transfer_fee > 0) else ""
                    _log_audit_sql(
                        cursor, actor, 'UPDATE_DROPSHIP_SUPPLIER_PAY', 'Distribution',
                        f"Supplier payment {status_lbl} for {lbl} | Supplier: {sup_lbl} | Method: {pay_method or 'N/A'} | Ref: {pay_ref or 'N/A'}{fee_audit_str}"
                    )
                    if is_paid and transfer_fee > 0:
                        fee_expense_payload = {
                            'Expense_Date': pay_date,
                            'Expense_Type': 'Operational',
                            'Description': f"Bank / E-Wallet Transfer Fee: {sup_lbl} Dropship ({lbl})",
                            'Amount': transfer_fee,
                            'Category': 'Bank & Transfer Fees',
                            'Payment_Method': pay_method,
                            'Notes': f"Auto-logged transfer fee on dropship supplier remittance ({it_row['Order_ID']}). Ref: {pay_ref or 'N/A'}"
                        }
                    elif not is_paid and prev_fee > 0:
                        undo_fee_notice = f" Reminder: A PHP {prev_fee:,.2f} transfer fee was previously logged in Expenses — remove it there if the transfer did not go through."

                    success_msg = f"Marked supplier payment as {status_lbl} for {lbl}."

                elif order_id:
                    if is_paid:
                        if supplier_filter:
                            cursor.execute("""
                                SELECT Item_Row_ID, Supplier_Name, Line_COGS FROM Dist_Order_Items
                                WHERE Order_ID = ? AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                                  AND COALESCE(Supplier_Paid, 0) = 0
                                  AND LOWER(TRIM(COALESCE(Supplier_Name, ''))) = LOWER(TRIM(?))
                                ORDER BY Item_Row_ID ASC
                            """, (order_id, supplier_filter))
                            scope_lbl = f"{supplier_filter} dropship item(s) on {order_id}"
                        else:
                            cursor.execute("""
                                SELECT Item_Row_ID, Supplier_Name, Line_COGS FROM Dist_Order_Items
                                WHERE Order_ID = ? AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                                  AND COALESCE(Supplier_Paid, 0) = 0
                                ORDER BY Item_Row_ID ASC
                            """, (order_id,))
                            scope_lbl = f"unpaid dropship items on {order_id}"
                    else:
                        if supplier_filter:
                            cursor.execute("""
                                SELECT Item_Row_ID, Supplier_Name, Line_COGS FROM Dist_Order_Items
                                WHERE Order_ID = ? AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                                  AND LOWER(TRIM(COALESCE(Supplier_Name, ''))) = LOWER(TRIM(?))
                                ORDER BY Item_Row_ID ASC
                            """, (order_id, supplier_filter))
                            scope_lbl = f"{supplier_filter} dropship item(s) on {order_id}"
                        else:
                            cursor.execute("""
                                SELECT Item_Row_ID, Supplier_Name, Line_COGS FROM Dist_Order_Items
                                WHERE Order_ID = ? AND UPPER(COALESCE(Fulfillment_Type, 'WAREHOUSE')) = 'DROPSHIP'
                                ORDER BY Item_Row_ID ASC
                            """, (order_id,))
                            scope_lbl = f"all dropship items on {order_id}"

                    target_rows = cursor.fetchall()
                    if not target_rows:
                        conn.execute("ROLLBACK")
                        return _redir(username, return_tab, error='No matching dropship items found to update.')

                    sup_names_found = []
                    for idx_r, tr_row in enumerate(target_rows):
                        row_fee = transfer_fee if (is_paid and idx_r == 0) else 0.0
                        cursor.execute("""
                            UPDATE Dist_Order_Items
                            SET Supplier_Paid = ?, Supplier_Payment_Date = ?, Supplier_Payment_Method = ?,
                                Supplier_Payment_Ref = ?, Supplier_Transfer_Fee = ?
                            WHERE Item_Row_ID = ?
                        """, (is_paid, pay_date, pay_method, pay_ref, row_fee, tr_row['Item_Row_ID']))
                        sn = _clean_text(tr_row['Supplier_Name'], '')
                        if sn and sn not in sup_names_found:
                            sup_names_found.append(sn)

                    sup_summary = supplier_filter or (', '.join(sup_names_found) if sup_names_found else 'Dropship Supplier')
                    status_lbl = 'Paid' if is_paid else 'Unpaid'
                    fee_audit_str = f" | Transfer Fee: PHP {transfer_fee:,.2f}" if (is_paid and transfer_fee > 0) else ""
                    _log_audit_sql(
                        cursor, actor, 'UPDATE_DROPSHIP_SUPPLIER_PAY', 'Distribution',
                        f"Marked {scope_lbl} as {status_lbl} | Method: {pay_method or 'N/A'} | Ref: {pay_ref or 'N/A'}{fee_audit_str}"
                    )
                    if is_paid and transfer_fee > 0:
                        fee_expense_payload = {
                            'Expense_Date': pay_date,
                            'Expense_Type': 'Operational',
                            'Description': f"Bank / E-Wallet Transfer Fee: {sup_summary} ({order_id})",
                            'Amount': transfer_fee,
                            'Category': 'Bank & Transfer Fees',
                            'Payment_Method': pay_method,
                            'Notes': f"Auto-logged transfer fee on dropship supplier remittance for {order_id}. Ref: {pay_ref or 'N/A'}"
                        }
                    success_msg = f"Marked {scope_lbl} as {status_lbl}."
                else:
                    conn.execute("ROLLBACK")
                    return _redir(username, return_tab, error='Select at least one dropship item to pay.')

                conn.execute("COMMIT")
                conn.close()
                conn = None

                fee_note = ''
                if fee_expense_payload:
                    try:
                        db.add_expense(fee_expense_payload)
                        fee_note = f" Transfer fee of PHP {transfer_fee:,.2f} auto-logged to Expenses (Bank & Transfer Fees)."
                    except Exception as fee_exc:
                        fee_note = f" Warning: Supplier payment saved, but transfer fee failed to log to Expenses ({str(fee_exc)})."

                return _redir(username, return_tab, msg=f"{success_msg}{fee_note}{undo_fee_notice}")

            else:
                conn.execute("ROLLBACK")
                return _redir(username, active_tab, error=f"Unsupported action: {action}")

        except Exception as exc:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            return _redir(username, active_tab, error=f"Database error: {str(exc)}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    today_str = datetime.now().strftime('%Y-%m-%d')
    month_prefix = datetime.now().strftime('%Y-%m')

    conn = db.get_connection()
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM Dist_Clients ORDER BY Active DESC, Client_Name ASC")
        clients = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT Client_ID,
                   COUNT(*) AS total_orders,
                   COALESCE(SUM(CASE WHEN Status != 'Cancelled' THEN Grand_Total ELSE 0 END), 0) AS lifetime_sales,
                   COALESCE(SUM(CASE WHEN Status != 'Cancelled' THEN Balance_Due ELSE 0 END), 0) AS open_balance
            FROM Dist_Orders
            GROUP BY Client_ID
        """)
        client_stats = {str(r['Client_ID']): dict(r) for r in cursor.fetchall()}
        for cl in clients:
            st = client_stats.get(str(cl['Client_ID']), {})
            cl['total_orders'] = int(st.get('total_orders', 0) or 0)
            cl['lifetime_sales'] = round(_safe_float(st.get('lifetime_sales', 0.0)), 2)
            cl['open_balance'] = round(_safe_float(st.get('open_balance', 0.0)), 2)

        active_clients = [c for c in clients if _clean_text(c.get('Active', 'Yes'), 'Yes').upper() != 'NO']

        cursor.execute("SELECT * FROM Dist_Orders ORDER BY Order_Date DESC, Order_ID DESC")
        orders = [_OrderDict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT * FROM Dist_Order_Items ORDER BY Item_Row_ID ASC")
        items_by_order = {}
        supplier_names_set = set()
        for r in cursor.fetchall():
            d = dict(r)
            f_type = _clean_text(d.get('Fulfillment_Type'), 'WAREHOUSE').upper()
            d['Fulfillment_Type'] = 'DROPSHIP' if f_type == 'DROPSHIP' else 'WAREHOUSE'
            d['Supplier_Name'] = _clean_text(d.get('Supplier_Name'), '')
            d['Supplier_Paid'] = 1 if _safe_int(d.get('Supplier_Paid'), 0) == 1 else 0
            d['Supplier_Payment_Date'] = _clean_text(d.get('Supplier_Payment_Date'), '')
            d['Supplier_Payment_Method'] = _clean_text(d.get('Supplier_Payment_Method'), '')
            d['Supplier_Payment_Ref'] = _clean_text(d.get('Supplier_Payment_Ref'), '')
            d['Supplier_Transfer_Fee'] = round(max(0.0, _safe_float(d.get('Supplier_Transfer_Fee'), 0.0)), 2)
            qty_v = _safe_float(d.get('Qty'), 0.0)
            deliv_v = round(min(qty_v, max(0.0, _safe_float(d.get('Delivered_Qty'), 0.0))), 4)
            d['Delivered_Qty'] = deliv_v
            d['Remaining_Qty'] = round(max(0.0, qty_v - deliv_v), 4)
            raw_d_status = _clean_text(d.get('Delivery_Status'), 'PENDING').upper()
            if deliv_v >= qty_v - 1e-6 and qty_v > 0:
                d['Delivery_Status'] = 'DELIVERED'
            elif deliv_v > 1e-6:
                d['Delivery_Status'] = 'PARTIAL'
            elif raw_d_status == 'BACKORDERED':
                d['Delivery_Status'] = 'BACKORDERED'
            else:
                d['Delivery_Status'] = 'PENDING'
            if d['Supplier_Name']:
                supplier_names_set.add(d['Supplier_Name'])
            items_by_order.setdefault(str(d['Order_ID']), []).append(d)

        cursor.execute("SELECT * FROM Dist_Suppliers ORDER BY Active DESC, Supplier_Name ASC")
        suppliers = [dict(r) for r in cursor.fetchall()]
        active_suppliers = [s for s in suppliers if _clean_text(s.get('Active', 'Yes'), 'Yes').upper() != 'NO']

        # Keep canonical casing from Dist_Suppliers first
        sup_canonical_map = {}
        for s in suppliers:
            sn = _clean_text(s.get('Supplier_Name'), '')
            if sn:
                sup_canonical_map[sn.lower()] = sn

        ing_cols = _table_columns(cursor, 'Ingredients')
        if 'Supplier' in ing_cols:
            cursor.execute("SELECT DISTINCT Supplier FROM Ingredients WHERE Supplier IS NOT NULL AND TRIM(Supplier) != ''")
            for (s_val,) in cursor.fetchall():
                cleaned_s = _clean_text(s_val, '')
                if cleaned_s and cleaned_s.lower() not in sup_canonical_map:
                    sup_canonical_map[cleaned_s.lower()] = cleaned_s

        for existing_sn in list(supplier_names_set):
            if existing_sn and existing_sn.lower() not in sup_canonical_map:
                sup_canonical_map[existing_sn.lower()] = existing_sn
        supplier_names_set = set(sup_canonical_map.values())

        cursor.execute("SELECT * FROM Dist_Payments ORDER BY Payment_Date DESC, Payment_ID DESC")
        payments_all = [dict(r) for r in cursor.fetchall()]
        payments_by_order = {}
        for p in payments_all:
            payments_by_order.setdefault(str(p['Order_ID']), []).append(p)

        total_receivables = 0.0
        overdue_total = 0.0
        overdue_count = 0
        month_sales = 0.0
        month_profit = 0.0
        dropship_unpaid_total = 0.0
        dropship_unpaid_count = 0
        dropship_month_sales = 0.0
        dropship_lines = []
        global_sup_groups_map = {}
        pending_client_shipments = []
        partial_orders_count = 0

        for o in orders:
            oid = str(o['Order_ID'])
            o['items'] = items_by_order.get(oid, [])
            o['payments'] = payments_by_order.get(oid, [])
            o['item_count'] = len(o['items'])
            due = _clean_text(o.get('Due_Date'), '')
            bal = _safe_float(o.get('Balance_Due'), 0.0)
            status = _clean_text(o.get('Status'), 'Confirmed')
            ord_date = _clean_text(o.get('Order_Date'), '')
            pay_status = _clean_text(o.get('Payment_Status'), 'Unpaid')

            wh_items = [it for it in o['items'] if it.get('Fulfillment_Type') != 'DROPSHIP']
            ds_items = [it for it in o['items'] if it.get('Fulfillment_Type') == 'DROPSHIP']
            o['warehouse_item_count'] = len(wh_items)
            o['dropship_item_count'] = len(ds_items)
            o['has_dropship'] = len(ds_items) > 0
            o['all_dropship'] = (len(o['items']) > 0 and len(ds_items) == len(o['items']))
            o['dropship_cogs_total'] = round(sum(_safe_float(it.get('Line_COGS'), 0.0) for it in ds_items), 2)
            o['supplier_unpaid_total'] = round(
                sum(_safe_float(it.get('Line_COGS'), 0.0) for it in ds_items if not it.get('Supplier_Paid')),
                2
            ) if status != 'Cancelled' else 0.0
            o['supplier_paid_total'] = round(
                sum(_safe_float(it.get('Line_COGS'), 0.0) for it in ds_items if it.get('Supplier_Paid')),
                2
            ) if status != 'Cancelled' else 0.0
            o['dropship_suppliers'] = sorted({it['Supplier_Name'] for it in ds_items if it.get('Supplier_Name')})

            # Per-line delivery progress & client backorder rollup
            delivered_cnt = sum(1 for it in o['items'] if it.get('Delivery_Status') == 'DELIVERED')
            pending_ship_items = [it for it in o['items'] if it.get('Remaining_Qty', 0.0) > 1e-6]
            o['delivered_item_count'] = delivered_cnt
            o['pending_ship_item_count'] = len(pending_ship_items)
            o['has_backorder'] = (status == 'Partially Delivered' and len(pending_ship_items) > 0) or any(
                it.get('Delivery_Status') in ('BACKORDERED', 'PARTIAL') for it in o['items']
            )
            if status == 'Partially Delivered':
                partial_orders_count += 1

            if status == 'Partially Delivered' or (status == 'Confirmed' and any(it.get('Delivery_Status') == 'BACKORDERED' for it in o['items'])):
                for pit in pending_ship_items:
                    pending_client_shipments.append({
                        'Order_ID': oid,
                        'Order_Date': ord_date,
                        'Client_Name': _clean_text(o.get('Client_Name'), ''),
                        'Order_Status': status,
                        'Payment_Status': pay_status,
                        'Item_Row_ID': pit['Item_Row_ID'],
                        'Item_Name': pit['Item_Name'],
                        'Sell_Unit': pit['Sell_Unit'],
                        'Qty': pit['Qty'],
                        'Delivered_Qty': pit['Delivered_Qty'],
                        'Remaining_Qty': pit['Remaining_Qty'],
                        'Delivery_Status': pit['Delivery_Status'],
                        'Fulfillment_Type': pit['Fulfillment_Type'],
                        'Supplier_Name': pit['Supplier_Name'] or ('Warehouse' if pit['Fulfillment_Type'] != 'DROPSHIP' else 'Unspecified'),
                    })

            # Grouped unpaid dropship suppliers ON THIS ORDER (for 1-click "Pay Shott" etc. matching supplier invoice)
            order_sup_map = {}
            if status != 'Cancelled':
                for it in ds_items:
                    line_cogs = round(_safe_float(it.get('Line_COGS'), 0.0), 2)
                    sup_disp = it.get('Supplier_Name') or 'Unspecified'
                    sup_key = sup_disp.strip().lower()
                    if not it.get('Supplier_Paid'):
                        dropship_unpaid_total += line_cogs
                        dropship_unpaid_count += 1

                        grp = order_sup_map.setdefault(sup_key, {
                            'supplier': sup_disp,
                            'item_count': 0,
                            'total_cogs': 0.0,
                            'lines': [],
                        })
                        grp['item_count'] += 1
                        grp['total_cogs'] = round(grp['total_cogs'] + line_cogs, 2)
                        line_summary = {
                            'Item_Row_ID': it['Item_Row_ID'],
                            'Order_ID': oid,
                            'Order_Date': ord_date,
                            'Client_Name': _clean_text(o.get('Client_Name'), ''),
                            'Item_Name': it['Item_Name'],
                            'Qty': it['Qty'],
                            'Sell_Unit': it['Sell_Unit'],
                            'Unit_Cost_Snapshot': round(_safe_float(it.get('Unit_Cost_Snapshot'), 0.0), 2),
                            'Line_COGS': line_cogs,
                            'Delivery_Status': it.get('Delivery_Status', 'PENDING'),
                        }
                        grp['lines'].append(line_summary)

                        g_grp = global_sup_groups_map.setdefault(sup_key, {
                            'supplier': sup_disp,
                            'item_count': 0,
                            'order_ids': set(),
                            'total_cogs': 0.0,
                            'lines': [],
                        })
                        g_grp['item_count'] += 1
                        g_grp['order_ids'].add(oid)
                        g_grp['total_cogs'] = round(g_grp['total_cogs'] + line_cogs, 2)
                        g_grp['lines'].append(line_summary)

                    if ord_date.startswith(month_prefix):
                        dropship_month_sales += _safe_float(it.get('Line_Total'), 0.0)
                    ds_entry = dict(it)
                    ds_entry['Order_Date'] = ord_date
                    ds_entry['Client_Name'] = _clean_text(o.get('Client_Name'), '')
                    ds_entry['Order_Status'] = status
                    ds_entry['Payment_Status'] = pay_status
                    dropship_lines.append(ds_entry)

            o['unpaid_supplier_groups'] = sorted(order_sup_map.values(), key=lambda x: (-x['total_cogs'], x['supplier'].lower()))

            is_overdue = (status != 'Cancelled' and bal > 0.01 and bool(due) and due < today_str)
            o['is_overdue'] = is_overdue
            if is_overdue:
                overdue_total += bal
                overdue_count += 1
            if status != 'Cancelled':
                total_receivables += bal
                if ord_date.startswith(month_prefix):
                    month_sales += _safe_float(o.get('Grand_Total'), 0.0)
                    month_profit += _safe_float(o.get('Gross_Profit'), 0.0)

        dropship_supplier_groups = []
        for g_val in global_sup_groups_map.values():
            dropship_supplier_groups.append({
                'supplier': g_val['supplier'],
                'item_count': g_val['item_count'],
                'order_count': len(g_val['order_ids']),
                'order_ids': sorted(list(g_val['order_ids'])),
                'total_cogs': round(g_val['total_cogs'], 2),
                'lines': g_val['lines'],
            })
        dropship_supplier_groups.sort(key=lambda x: (-x['total_cogs'], x['supplier'].lower()))

        receivables_orders = [
            o for o in orders
            if _clean_text(o.get('Status'), '') != 'Cancelled' and _safe_float(o.get('Balance_Due'), 0.0) > 0.01
        ]

        catalog, catalog_categories = _load_catalog_items(cursor)
        catalog_by_id = {c['id']: c for c in catalog}

        items_by_supplier_key = {}
        for c_it in catalog:
            sup_key = _clean_text(c_it.get('supplier'), '').lower()
            if sup_key:
                items_by_supplier_key.setdefault(sup_key, []).append(c_it)

        suppliers_lookup = {}
        for s in suppliers:
            sn = _clean_text(s.get('Supplier_Name'), '')
            sk = sn.lower()
            linked_items = items_by_supplier_key.get(sk, [])
            s['supplied_items'] = [
                {
                    'id': it['id'],
                    'name': it['name'],
                    'brand': it['brand'],
                    'category': it['category'],
                    'latest_pack_cost': it['latest_pack_cost'],
                    'purchase_unit': it['purchase_unit'],
                }
                for it in linked_items
            ]
            s['supplied_item_ids'] = [it['id'] for it in linked_items]
            s['item_count'] = len(linked_items)
            s['brands_carried'] = sorted({it['brand'] for it in linked_items if it.get('brand')})
            g_pay = global_sup_groups_map.get(sk)
            s['unpaid_dropship_total'] = round(g_pay['total_cogs'], 2) if g_pay else 0.0
            s['unpaid_dropship_count'] = int(g_pay['item_count']) if g_pay else 0
            if sk:
                suppliers_lookup[sk] = {
                    'id': s.get('Supplier_ID', ''),
                    'name': sn,
                    'contact': _clean_text(s.get('Contact_Person'), ''),
                    'phone': _clean_text(s.get('Phone'), ''),
                    'payment_details': _clean_text(s.get('Payment_Details'), ''),
                    'payment_terms': _clean_text(s.get('Payment_Terms'), 'COD'),
                    'notes': _clean_text(s.get('Notes'), ''),
                }

        cursor.execute("""
            SELECT cp.*, cl.Client_Name
            FROM Dist_Client_Prices cp
            LEFT JOIN Dist_Clients cl ON cl.Client_ID = cp.Client_ID
            ORDER BY cl.Client_Name ASC, cp.Ingredient_ID ASC
        """)
        client_prices = []
        client_prices_map = {}
        for r in cursor.fetchall():
            d = dict(r)
            cid = str(d['Client_ID'])
            iid = str(d['Ingredient_ID'])
            cat_it = catalog_by_id.get(iid)
            d['Item_Name'] = cat_it['name'] if cat_it else iid
            d['Base_Unit'] = cat_it['base_unit'] if cat_it else ''
            deduct_qty = _safe_float(d.get('Base_Deduct_Per_Unit'), 0.0)
            if deduct_qty <= 0 and cat_it:
                deduct_qty = cat_it['default_deduct_qty']
            d['Base_Deduct_Per_Unit'] = deduct_qty
            d['Live_COGS'] = round((cat_it['wac_per_base'] * deduct_qty), 2) if cat_it else 0.0
            cp_val = _safe_float(d.get('Custom_Price'), 0.0)
            d['Live_Profit'] = round(cp_val - d['Live_COGS'], 2)
            d['Live_Margin_Pct'] = round(((cp_val - d['Live_COGS']) / cp_val * 100.0), 1) if cp_val > 0 else 0.0
            d['Default_Price'] = cat_it['default_selling_price'] if cat_it else 0.0
            client_prices.append(d)
            client_prices_map.setdefault(cid, {})[iid] = {
                'custom_price': round(cp_val, 2),
                'sell_unit': _clean_text(d.get('Sell_Unit'), ''),
                'deduct_qty': round(deduct_qty, 4),
            }

        cursor.execute("""
            SELECT ph.*, cl.Client_Name
            FROM Dist_Price_History ph
            LEFT JOIN Dist_Clients cl ON cl.Client_ID = ph.Client_ID
            ORDER BY ph.History_ID DESC
            LIMIT 100
        """)
        price_history = [dict(r) for r in cursor.fetchall()]

    finally:
        conn.close()

    kpis = {
        'total_receivables': round(total_receivables, 2),
        'overdue_total': round(overdue_total, 2),
        'overdue_count': overdue_count,
        'month_sales': round(month_sales, 2),
        'month_profit': round(month_profit, 2),
        'active_clients': len(active_clients),
        'active_suppliers': len(active_suppliers),
        'total_orders': len(orders),
        'dropship_unpaid_total': round(dropship_unpaid_total, 2),
        'dropship_unpaid_count': dropship_unpaid_count,
        'dropship_month_sales': round(dropship_month_sales, 2),
        'backorder_count': len(pending_client_shipments),
        'partial_orders_count': partial_orders_count,
    }

    orders_json = json.dumps(orders, default=str).replace('</', '<\\/')
    dropship_supplier_groups_json = json.dumps(dropship_supplier_groups, default=str).replace('</', '<\\/')

    return render_template(
        'distribution.html',
        username=username,
        active_role=active_role,
        active_tab=active_tab,
        today_str=today_str,
        kpis=kpis,
        clients=clients,
        active_clients=active_clients,
        active_clients_json=json.dumps(active_clients).replace('</', '<\\/'),
        suppliers=suppliers,
        active_suppliers=active_suppliers,
        suppliers_json=json.dumps(suppliers, default=str).replace('</', '<\\/'),
        suppliers_lookup_json=json.dumps(suppliers_lookup, default=str).replace('</', '<\\/'),
        orders=orders,
        orders_json=orders_json,
        receivables_orders=receivables_orders,
        payments_all=payments_all[:100],
        dropship_lines=dropship_lines,
        dropship_supplier_groups=dropship_supplier_groups,
        dropship_supplier_groups_json=dropship_supplier_groups_json,
        pending_client_shipments=pending_client_shipments,
        supplier_names_list=sorted(supplier_names_set),
        catalog=catalog,
        catalog_json=json.dumps(catalog).replace('</', '<\\/'),
        catalog_categories=catalog_categories,
        client_prices=client_prices,
        client_prices_map_json=json.dumps(client_prices_map).replace('</', '<\\/'),
        price_history=price_history,
        payment_terms_list=list(PAYMENT_TERM_DAYS.keys()),
        payment_methods=sorted(list(ALLOWED_PAYMENT_METHODS)),
        store_settings=store_settings,
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', '')
    )


@distribution_bp.route('/portal/<username>/distribution/order/<order_id>/print', methods=['GET'])
def print_distribution_dr(username, order_id):
    username = _clean_text(username, '').lower()
    active_role, actor, is_manager = _resolve_access(username)
    if active_role is None:
        return redirect('/login')
    if not is_manager:
        flash('Access restricted: Delivery Receipts are reserved for Store Managers and Admins.', 'danger')
        return redirect(f"/portal/{username}")

    client_db_path = f"data/client_{username}.db"
    ensure_distribution_tables(client_db_path)
    db = InventoryDB(client_db_path)
    store_settings = _fetch_store_settings_safe(client_db_path, username)
    brand_name = _clean_text(store_settings.get('receipt_header_name', username.upper()), username.upper()).upper()
    store_address = _clean_text(store_settings.get('store_address', store_settings.get('receipt_address', '')), '')
    store_contact = _clean_text(store_settings.get('store_phone', store_settings.get('receipt_contact', '')), '')

    view_mode = _clean_text(request.args.get('view', 'invoice'), 'invoice').lower()
    if view_mode not in ('invoice', 'dr'):
        view_mode = 'invoice'
    blank_date = (_clean_text(request.args.get('blank_date', 'no'), 'no').lower() == 'yes')

    conn = db.get_connection()
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM Dist_Orders WHERE Order_ID = ?", (order_id,))
        order_row = cursor.fetchone()
        if not order_row:
            return _redir(username, 'orders', error=f"Delivery Receipt {order_id} not found.")
        order = _OrderDict(order_row)

        cursor.execute("SELECT * FROM Dist_Order_Items WHERE Order_ID = ? ORDER BY Item_Row_ID ASC", (order_id,))
        items = []
        for r in cursor.fetchall():
            d = dict(r)
            qty_v = _safe_float(d.get('Qty'), 0.0)
            deliv_v = round(min(qty_v, max(0.0, _safe_float(d.get('Delivered_Qty'), 0.0))), 4)
            d['Delivered_Qty'] = deliv_v
            d['Remaining_Qty'] = round(max(0.0, qty_v - deliv_v), 4)
            d['Delivery_Status'] = _clean_text(d.get('Delivery_Status'), 'PENDING').upper()
            items.append(d)

        cursor.execute("SELECT * FROM Dist_Payments WHERE Order_ID = ? ORDER BY Payment_Date ASC, Payment_ID ASC", (order_id,))
        payments = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    return render_template(
        'distribution_dr_print.html',
        username=username,
        brand_name=brand_name,
        store_address=store_address,
        store_contact=store_contact,
        order=order,
        items=items,
        payments=payments,
        view_mode=view_mode,
        blank_date=blank_date,
        today_str=datetime.now().strftime('%B %d, %Y')
    )
