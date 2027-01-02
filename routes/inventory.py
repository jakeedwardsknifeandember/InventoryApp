# routes/inventory.py - Stock Inventory Module with RBAC, Brand Display Support, Dynamic Packaging, Per-Line Supplier Discounts, True Partial Receiving for In-Transit Online Orders (Prepaid vs COD, Multi-Store Tracking & Per-Line Cancel), Auto Shipping & Bank/Transfer Fee Expenses, Dual-Input Yield Prep, Dual-Layout Count Sheets, Station-Filtered Stock Order & Stock Receiving Forms
from flask import Blueprint, request, redirect, session, render_template
from modules.database import InventoryDB, _clean_brand, format_ingredient_display_name
from routes.settings import get_store_settings
from urllib.parse import quote
import pandas as pd
import sqlite3
import json
import math
import os
import re
import secrets
from datetime import datetime, timedelta

inventory_bp = Blueprint('inventory', __name__)


def _row_display_name(row):
    """Returns 'Ingredient_Name (Brand)' when Brand is set, or plain 'Ingredient_Name' when unbranded."""
    raw_name = row['Ingredient_Name'] if 'Ingredient_Name' in row else ''
    raw_brand = row['Brand'] if 'Brand' in row else ''
    return format_ingredient_display_name(raw_name, raw_brand)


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


def ensure_pending_delivery_tables(db_path):
    """Creates and safely migrates Pending_Deliveries and Pending_Delivery_Items tables (supporting partial parcel arrivals)."""
    conn = sqlite3.connect(db_path, timeout=20.0)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Pending_Deliveries (
                Pending_ID TEXT PRIMARY KEY,
                Order_Date TEXT NOT NULL,
                Expected_Date TEXT DEFAULT '',
                Supplier TEXT NOT NULL,
                Ordered_By TEXT DEFAULT '',
                Payment_Method TEXT DEFAULT 'GCash',
                Is_Prepaid INTEGER DEFAULT 1,
                Expense_Logged INTEGER DEFAULT 0,
                Delivery_Notes TEXT DEFAULT '',
                Total_Net_Cost REAL DEFAULT 0.0,
                Shipping_Fee REAL DEFAULT 0.0,
                Transfer_Fee REAL DEFAULT 0.0,
                Status TEXT DEFAULT 'IN_TRANSIT',
                Created_At TEXT DEFAULT '',
                Received_At TEXT DEFAULT '',
                Received_By TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Pending_Delivery_Items (
                Item_Row_ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Pending_ID TEXT NOT NULL,
                Ingredient_ID TEXT NOT NULL,
                Ingredient_Name TEXT NOT NULL,
                Base_Unit TEXT DEFAULT 'pcs',
                Purchase_Unit TEXT DEFAULT 'pack',
                Pack_Size REAL DEFAULT 1.0,
                Default_Pack_Size REAL DEFAULT 1.0,
                Ordered_Packs REAL NOT NULL DEFAULT 0.0,
                Received_Packs REAL DEFAULT 0.0,
                Discount_Pct REAL DEFAULT 0.0,
                Net_Line_Cost REAL DEFAULT 0.0,
                Line_Status TEXT DEFAULT 'IN_TRANSIT',
                Line_Seller_Note TEXT DEFAULT ''
            )
        """)
        cursor.execute("PRAGMA table_info(Pending_Delivery_Items)")
        existing_cols = {r[1] for r in cursor.fetchall()}
        added_line_status = ('Line_Status' not in existing_cols)
        needed_cols = {
            'Line_Status': "TEXT DEFAULT 'IN_TRANSIT'",
            'Line_Seller_Note': "TEXT DEFAULT ''",
        }
        for col_name, col_spec in needed_cols.items():
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE Pending_Delivery_Items ADD COLUMN {col_name} {col_spec}")

        if added_line_status:
            cursor.execute("""
                UPDATE Pending_Delivery_Items
                SET Line_Status = 'RECEIVED'
                WHERE Pending_ID IN (SELECT Pending_ID FROM Pending_Deliveries WHERE Status = 'RECEIVED')
            """)
            cursor.execute("""
                UPDATE Pending_Delivery_Items
                SET Line_Status = 'CANCELLED'
                WHERE Pending_ID IN (SELECT Pending_ID FROM Pending_Deliveries WHERE Status = 'CANCELLED')
            """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_pending_deliv_status ON Pending_Deliveries(Status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_pending_items_pid ON Pending_Delivery_Items(Pending_ID)")
        conn.commit()
    finally:
        conn.close()


def _next_pending_delivery_id(cursor, date_str):
    date_compact = date_str.replace('-', '')
    prefix = f"TRN-{date_compact}-"
    cursor.execute("SELECT Pending_ID FROM Pending_Deliveries WHERE Pending_ID LIKE ?", (f"{prefix}%",))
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
    return f"{prefix}{max_num + 1:03d}"


def get_inventory_station_map(db_path):
    """Retrieves ingredient-to-station assignments ({ing_id: ['bar', 'kitchen', 'outside']}) from Store_Settings."""
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)
    cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'inventory_stations_json'")
    row = cursor.fetchone()
    conn.close()
    if row and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def save_inventory_station_map(db_path, station_map):
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)
    cursor.execute(
        "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('inventory_stations_json', ?)",
        (json.dumps(station_map),)
    )
    conn.commit()
    conn.close()


STATION_LABELS = {
    'bar': 'Bar Team',
    'kitchen': 'Kitchen Team',
    'outside': 'Outside / Dry Storage',
}
ALLOWED_OPEN_COUNT_MODES = {'none', 'weigh', 'level', 'loose'}


def ensure_counting_and_par_schema(db_path):
    """Safely migrates Ingredients floor-counting / Par_Target columns and creates Station_Count_Logs."""
    conn = sqlite3.connect(db_path, timeout=20.0)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Store_Settings (
                Setting_Key TEXT PRIMARY KEY,
                Setting_Value TEXT
            )
        """)
        cursor.execute("PRAGMA table_info(Ingredients)")
        ing_cols = [r[1] for r in cursor.fetchall()]
        if ing_cols:
            needed = {
                'Supplier': "TEXT DEFAULT ''",
                'Par_Target': "REAL DEFAULT 0.0",
                'Count_Unit': "TEXT DEFAULT ''",
                'Count_Unit_Size': "REAL DEFAULT 0.0",
                'Open_Count_Mode': "TEXT DEFAULT 'none'",
                'Tare_Weight_G': "REAL DEFAULT 0.0",
                'Full_Weight_G': "REAL DEFAULT 0.0",
                'Last_Sealed_Qty': "REAL DEFAULT -1.0",
                'Last_Open_Base': "REAL DEFAULT 0.0",
            }
            for col_name, col_spec in needed.items():
                if col_name not in ing_cols:
                    cursor.execute(f"ALTER TABLE Ingredients ADD COLUMN {col_name} {col_spec}")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Station_Count_Logs (
                Count_Log_ID TEXT PRIMARY KEY,
                Count_Date TEXT NOT NULL,
                Station_Key TEXT NOT NULL,
                Counter_Name TEXT DEFAULT '',
                Shift_Label TEXT DEFAULT '',
                Items_Counted INTEGER DEFAULT 0,
                Low_Stock_Triggered INTEGER DEFAULT 0,
                Summary_Text TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Submitted_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_station_count_logs_date ON Station_Count_Logs(Count_Date, Station_Key)")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Employee_Drinks_Log (
                Drink_Log_ID TEXT PRIMARY KEY,
                Drink_Date TEXT NOT NULL,
                Station_Key TEXT DEFAULT '',
                Employee_Name TEXT NOT NULL,
                Product_ID TEXT DEFAULT '',
                Item_Name TEXT NOT NULL,
                Quantity REAL DEFAULT 1.0,
                Modifier_IDs TEXT DEFAULT '',
                Customizations TEXT DEFAULT '',
                Logged_By TEXT DEFAULT '',
                Stock_Deducted INTEGER DEFAULT 0,
                Est_Cost REAL DEFAULT 0.0,
                Submitted_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_emp_drinks_date ON Employee_Drinks_Log(Drink_Date)")
        conn.commit()
    finally:
        conn.close()


def get_station_count_tokens(db_path):
    """Returns unguessable secret tokens for bar, kitchen, and outside direct mobile count links."""
    ensure_counting_and_par_schema(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'station_count_tokens_json'")
        row = cursor.fetchone()
        tokens = {}
        if row and row[0]:
            try:
                parsed = json.loads(row[0])
                if isinstance(parsed, dict):
                    tokens = {str(k): str(v) for k, v in parsed.items() if v}
            except Exception:
                tokens = {}
        changed = False
        for st_key in ('bar', 'kitchen', 'outside'):
            if not tokens.get(st_key):
                tokens[st_key] = secrets.token_urlsafe(14)
                changed = True
        if changed:
            cursor.execute(
                "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('station_count_tokens_json', ?)",
                (json.dumps(tokens),)
            )
            conn.commit()
        return tokens
    finally:
        conn.close()


def rotate_station_count_token(db_path, station_key):
    """Rotates the secret token for a station, immediately revoking any previously shared bookmark."""
    station_key = str(station_key or '').strip().lower()
    if station_key not in STATION_LABELS:
        return None
    tokens = get_station_count_tokens(db_path)
    tokens[station_key] = secrets.token_urlsafe(14)
    conn = sqlite3.connect(db_path, timeout=20.0)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('station_count_tokens_json', ?)",
            (json.dumps(tokens),)
        )
        conn.commit()
    finally:
        conn.close()
    return tokens[station_key]


def _resolve_effective_count_unit(item_dict):
    """Returns (count_unit_label, count_unit_size_in_base, pack_size_in_base, purchase_unit_label, base_unit)."""
    base_unit = _clean_text(item_dict.get('Unit'), 'pcs') or 'pcs'
    purchase_unit = _clean_text(item_dict.get('Purchase_Unit'), '') or base_unit
    pack_size = _safe_float(item_dict.get('Pack_Size'), 1.0)
    if pack_size <= 0:
        pack_size = 1.0
    count_unit = _clean_text(item_dict.get('Count_Unit'), '') or purchase_unit
    count_unit_size = _safe_float(item_dict.get('Count_Unit_Size'), 0.0)
    if count_unit_size <= 0:
        # If user explicitly set Count_Unit='Piece' on a pcs-based Case item without specifying size, default to 1.0
        if count_unit.lower() in ('pc', 'pcs', 'piece', 'pieces') and base_unit.lower() in ('pcs', 'pc', 'portion', 'serving'):
            count_unit_size = 1.0
        else:
            count_unit_size = pack_size
    return count_unit, count_unit_size, pack_size, purchase_unit, base_unit


def _compute_station_item_base_qty(item_dict, sealed_qty, open_readings):
    """
    Converts barista shelf inputs (Sealed Count Units + Open Scale/Level/Loose readings) into exact Base Units.
    Handles bottle/container Tare weight and Full-bottle density ratio for mL syrups/liquors.
    Returns (total_base, sealed_base, open_base, audit_breakdown_str, messenger_qty_str).
    """
    count_unit, count_size, _pack_size, _p_unit, base_unit = _resolve_effective_count_unit(item_dict)
    open_mode = _clean_text(item_dict.get('Open_Count_Mode'), 'none').lower()
    if open_mode not in ALLOWED_OPEN_COUNT_MODES:
        open_mode = 'none'
    tare_g = max(0.0, _safe_float(item_dict.get('Tare_Weight_G'), 0.0))
    full_g = max(0.0, _safe_float(item_dict.get('Full_Weight_G'), 0.0))

    sealed_clean = max(0.0, _safe_float(sealed_qty, 0.0))
    sealed_base = sealed_clean * count_size

    open_base = 0.0
    open_audit_parts = []
    open_msg_parts = []

    valid_readings = [r for r in (open_readings or []) if r is not None]

    if open_mode == 'weigh' and valid_readings:
        for gross_g in valid_readings:
            gross_val = max(0.0, _safe_float(gross_g, 0.0))
            net_g = max(0.0, gross_val - tare_g)
            if base_unit.lower() == 'ml' and full_g > tare_g:
                ratio = max(0.0, min(1.0, net_g / (full_g - tare_g)))
                est_base = ratio * count_size
                open_base += est_base
                open_audit_parts.append(f"{gross_val:g}g scale (-{tare_g:g}g tare -> {est_base:.0f} {base_unit})")
                open_msg_parts.append(f"{est_base:.0f}{base_unit} open")
            else:
                est_base = net_g
                open_base += est_base
                if tare_g > 0:
                    open_audit_parts.append(f"{gross_val:g}g scale (-{tare_g:g}g tare = {est_base:g} {base_unit})")
                else:
                    open_audit_parts.append(f"{gross_val:g}g scale ({est_base:g} {base_unit})")
                open_msg_parts.append(f"{est_base:g}{base_unit} open")
    elif open_mode == 'level' and valid_readings:
        frac_labels = {0.25: '1/4', 0.5: '1/2', 0.75: '3/4', 1.0: 'Full'}
        for frac in valid_readings:
            f_val = max(0.0, min(1.0, _safe_float(frac, 0.0)))
            if f_val <= 0:
                continue
            est_base = f_val * count_size
            open_base += est_base
            lbl = frac_labels.get(round(f_val, 2), f"{f_val:g}")
            open_audit_parts.append(f"{lbl} open ({est_base:g} {base_unit})")
            open_msg_parts.append(f"{lbl} open")
    elif open_mode == 'loose' and valid_readings:
        for loose_q in valid_readings:
            q_val = max(0.0, _safe_float(loose_q, 0.0))
            if q_val <= 0:
                continue
            open_base += q_val
            open_audit_parts.append(f"{q_val:g} {base_unit} loose")
            open_msg_parts.append(f"{q_val:g} {base_unit} loose")

    total_base = round(sealed_base + open_base, 4)
    sealed_base = round(sealed_base, 4)
    open_base = round(open_base, 4)

    audit_bits = [f"Sealed: {sealed_clean:g} {count_unit}"]
    if open_audit_parts:
        audit_bits.append("Open: " + " + ".join(open_audit_parts))
    audit_bits.append(f"Total: {total_base:g} {base_unit}")
    audit_str = " | ".join(audit_bits)

    if open_msg_parts:
        msg_str = f"{sealed_clean:g} {count_unit} + " + " + ".join(open_msg_parts)
    else:
        msg_str = f"{sealed_clean:g} {count_unit}"

    return total_base, sealed_base, open_base, audit_str, msg_str


def _build_low_stock_reorder_data(db_path, station_map, incoming_by_ing_id):
    """
    Computes live Low Stock & Reorder Queue grouped by Default Supplier, plus full RAW items list for inline Par/Tare setup
    and recent 1:00 AM Station Count submissions.
    """
    ensure_counting_and_par_schema(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    supplier_options = []
    all_raw_par_items = []
    low_stock_items = []
    recent_station_counts = []

    try:
        cursor = conn.cursor()

        # Load supplier dropdown options (Dist_Suppliers + distinct Ingredients.Supplier)
        sup_canon = {}
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Suppliers'")
        if cursor.fetchone():
            cursor.execute("SELECT Supplier_Name, Active FROM Dist_Suppliers ORDER BY Supplier_Name ASC")
            for r in cursor.fetchall():
                sn = _clean_text(r['Supplier_Name'], '')
                if sn and _clean_text(r['Active'], 'Yes').upper() != 'NO':
                    sup_canon[sn.lower()] = sn

        cursor.execute("SELECT * FROM Ingredients ORDER BY Category ASC, Ingredient_Name ASC")
        rows = [dict(r) for r in cursor.fetchall()]

        for r in rows:
            if _clean_text(r.get('Active'), 'Yes').upper() == 'NO':
                continue
            ing_type = _clean_text(r.get('Ingredient_Type'), 'RAW').upper()
            if ing_type == 'PREPPED':
                continue

            iid = _clean_text(r.get('Ingredient_ID'), '')
            if not iid:
                continue

            raw_name = _clean_text(r.get('Ingredient_Name'), iid)
            brand = _clean_brand(r.get('Brand', ''))
            display_name = format_ingredient_display_name(raw_name, brand)
            category = _clean_text(r.get('Category'), 'General') or 'General'
            supplier = _clean_text(r.get('Supplier'), '')
            if supplier and supplier.lower() not in sup_canon:
                sup_canon[supplier.lower()] = supplier

            count_unit, count_size, pack_size, purchase_unit, base_unit = _resolve_effective_count_unit(r)
            current_stock = _safe_float(r.get('Current_Stock'), 0.0)
            incoming_stock = _safe_float(incoming_by_ing_id.get(iid, 0.0), 0.0)
            effective_stock = round(current_stock + incoming_stock, 4)

            par_min = max(0.0, _safe_float(r.get('Min_Stock'), 0.0))
            par_target = max(0.0, _safe_float(r.get('Par_Target'), 0.0))
            order_up_to = par_target if par_target > par_min else par_min

            cost_per_base = _safe_float(r.get('Cost_Per_Unit'), 0.0)
            purchase_cost = _safe_float(r.get('Purchase_Cost'), 0.0)
            if purchase_cost <= 0:
                purchase_cost = round(cost_per_base * pack_size, 2)

            is_low_now = (par_min > 0 and current_stock <= par_min + 1e-6)
            is_low_net = (par_min > 0 and effective_stock <= par_min + 1e-6)
            is_out = (par_min > 0 and current_stock <= 1e-6)

            shortfall_now = max(0.0, order_up_to - current_stock) if is_low_now else 0.0
            shortfall_net = max(0.0, order_up_to - effective_stock) if is_low_net else 0.0

            sug_packs_now = int(math.ceil(shortfall_now / pack_size)) if (shortfall_now > 1e-6 and pack_size > 0) else 0
            sug_packs_net = int(math.ceil(shortfall_net / pack_size)) if (shortfall_net > 1e-6 and pack_size > 0) else 0
            if is_low_now and sug_packs_now == 0:
                sug_packs_now = 1
            if is_low_net and sug_packs_net == 0:
                sug_packs_net = 1

            sug_count_units_net = round(shortfall_net / count_size, 2) if (shortfall_net > 1e-6 and count_size > 0) else 0.0
            sug_count_units_now = round(shortfall_now / count_size, 2) if (shortfall_now > 1e-6 and count_size > 0) else 0.0

            open_mode = _clean_text(r.get('Open_Count_Mode'), 'none').lower()
            if open_mode not in ALLOWED_OPEN_COUNT_MODES:
                open_mode = 'none'

            assigned_stations = station_map.get(iid, [])
            if not isinstance(assigned_stations, list):
                assigned_stations = []

            item_payload = {
                'Ingredient_ID': iid,
                'Ingredient_Name': display_name,
                'Raw_Name': raw_name,
                'Brand': brand,
                'Category': category,
                'Supplier': supplier,
                'Supplier_Group': supplier if supplier else 'Unassigned / Local Market',
                'Unit': base_unit,
                'Purchase_Unit': purchase_unit,
                'Pack_Size': pack_size,
                'Count_Unit': _clean_text(r.get('Count_Unit'), ''),
                'Eff_Count_Unit': count_unit,
                'Count_Unit_Size': _safe_float(r.get('Count_Unit_Size'), 0.0),
                'Eff_Count_Size': count_size,
                'Open_Count_Mode': open_mode,
                'Tare_Weight_G': _safe_float(r.get('Tare_Weight_G'), 0.0),
                'Full_Weight_G': _safe_float(r.get('Full_Weight_G'), 0.0),
                'Current_Stock': round(current_stock, 2),
                'Current_Count_Units': round(current_stock / count_size, 2) if count_size > 0 else round(current_stock, 2),
                'Incoming_Stock': round(incoming_stock, 2),
                'Incoming_Count_Units': round(incoming_stock / count_size, 2) if count_size > 0 else 0.0,
                'Effective_Stock': round(effective_stock, 2),
                'Min_Stock': round(par_min, 2),
                'Min_Count_Units': round(par_min / count_size, 2) if count_size > 0 else round(par_min, 2),
                'Par_Target': round(par_target, 2),
                'Target_Count_Units': round(order_up_to / count_size, 2) if count_size > 0 else round(order_up_to, 2),
                'Order_Up_To': round(order_up_to, 2),
                'Purchase_Cost': round(purchase_cost, 2),
                'Is_Low_Now': is_low_now,
                'Is_Low_Net': is_low_net,
                'Is_Out': is_out,
                'Covered_By_Transit': (is_low_now and not is_low_net),
                'Shortfall_Base_Net': round(shortfall_net, 2),
                'Shortfall_Base_Now': round(shortfall_now, 2),
                'Suggested_Packs_Net': sug_packs_net,
                'Suggested_Packs_Now': sug_packs_now,
                'Suggested_Count_Units_Net': sug_count_units_net,
                'Suggested_Count_Units_Now': sug_count_units_now,
                'Est_Order_Cost_Net': round(sug_packs_net * purchase_cost, 2),
                'Est_Order_Cost_Now': round(sug_packs_now * purchase_cost, 2),
                'stations': assigned_stations,
                'stations_csv': ','.join(assigned_stations),
            }
            all_raw_par_items.append(item_payload)
            if is_low_now:
                low_stock_items.append(item_payload)

        cursor.execute("""
            SELECT * FROM Station_Count_Logs
            ORDER BY Submitted_At DESC
            LIMIT 12
        """)
        recent_station_counts = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    supplier_options = sorted(sup_canon.values(), key=lambda x: x.lower())

    # Group low_stock_items by Supplier_Group
    groups_map = {}
    for it in low_stock_items:
        sg = it['Supplier_Group']
        grp = groups_map.setdefault(sg, {
            'supplier': sg,
            'is_unassigned': (it['Supplier'] == ''),
            'items': [],
            'low_count': 0,
            'need_order_count': 0,
            'est_cost_net': 0.0,
            'est_cost_now': 0.0,
            'stations_set': set(),
        })
        grp['items'].append(it)
        grp['low_count'] += 1
        if it['Is_Low_Net']:
            grp['need_order_count'] += 1
            grp['est_cost_net'] = round(grp['est_cost_net'] + it['Est_Order_Cost_Net'], 2)
        grp['est_cost_now'] = round(grp['est_cost_now'] + it['Est_Order_Cost_Now'], 2)
        for st in it['stations']:
            grp['stations_set'].add(st)

    reorder_groups = []
    for g in groups_map.values():
        g['items'].sort(key=lambda x: (0 if x['Is_Out'] else 1, x['Category'].lower(), x['Ingredient_Name'].lower()))
        g['stations_csv'] = ','.join(sorted(g['stations_set']))
        del g['stations_set']
        reorder_groups.append(g)

    reorder_groups.sort(key=lambda x: (1 if x['is_unassigned'] else 0, x['supplier'].lower()))

    summary = {
        'total_low_now': len(low_stock_items),
        'total_need_order': sum(1 for it in low_stock_items if it['Is_Low_Net']),
        'total_covered_transit': sum(1 for it in low_stock_items if it['Covered_By_Transit']),
        'total_out_of_stock': sum(1 for it in low_stock_items if it['Is_Out']),
        'suppliers_to_order': sum(1 for g in reorder_groups if g['need_order_count'] > 0),
        'total_est_cost_net': round(sum(g['est_cost_net'] for g in reorder_groups), 2),
        'total_est_cost_now': round(sum(g['est_cost_now'] for g in reorder_groups), 2),
    }

    return {
        'groups': reorder_groups,
        'low_items': low_stock_items,
        'all_raw_items': all_raw_par_items,
        'supplier_options': supplier_options,
        'summary': summary,
        'recent_station_counts': recent_station_counts,
    }


def _compute_sealed_open_split(item_dict):
    """
    Returns dict with clean Sealed & Opened stock breakdown for any ingredient row.
    Uses exact Last_Sealed_Qty + Last_Open_Base when matching Current_Stock (e.g. multi-open-bottle floor counts),
    otherwise mathematically splits Current_Stock by effective Count_Unit_Size.
    """
    count_unit, count_size, pack_size, purchase_unit, base_unit = _resolve_effective_count_unit(item_dict)
    curr = max(0.0, _safe_float(item_dict.get('Current_Stock'), 0.0))
    last_sealed = _safe_float(item_dict.get('Last_Sealed_Qty'), -1.0)
    last_open = max(0.0, _safe_float(item_dict.get('Last_Open_Base'), 0.0))

    if curr <= 1e-6:
        sealed_qty = 0.0
        open_base = 0.0
    elif last_sealed >= 0.0 and abs((last_sealed * count_size + last_open) - curr) <= max(0.05, count_size * 0.002):
        sealed_qty = round(last_sealed, 2)
        open_base = round(last_open, 2)
    else:
        if count_size > 1e-6:
            whole_units = math.floor((curr + 1e-6) / count_size)
            rem = round(max(0.0, curr - (whole_units * count_size)), 2)
            # Guard floating-point rounding like 999.999 -> 1000
            if rem >= count_size - 1e-4:
                whole_units += 1
                rem = 0.0
            sealed_qty = float(whole_units)
            open_base = rem
        else:
            sealed_qty = round(curr, 2)
            open_base = 0.0

    sealed_disp = int(sealed_qty) if abs(sealed_qty - round(sealed_qty)) < 1e-6 else round(sealed_qty, 2)
    open_disp = int(open_base) if abs(open_base - round(open_base)) < 1e-6 else round(open_base, 2)

    return {
        'Count_Unit_Label': count_unit,
        'Count_Unit_Size_Eff': round(count_size, 4),
        'Sealed_Qty': sealed_qty,
        'Sealed_Qty_Display': sealed_disp,
        'Open_Base_Qty': open_base,
        'Open_Base_Display': open_disp,
    }


def _build_forecast_and_trends_data(db_path, station_map, incoming_by_ing_id, days=30, lead_days=2.0, cover_days=5.0, safety_pct=25.0):
    """
    Analyzes Inventory_Audit_Log across the selected rolling window to build:
      - Daily Theoretical Usage (POS / DR / Prep consumed) vs. Actual Consumption vs. Waste vs. Deliveries
      - Daily Actual Physical Count snapshots for trend charts
      - Recommended Par Min & Par Target per item based on Lead Time, Cover Days, and Safety Buffer %
    Works seamlessly both with full POS depletion and during pre-POS physical-count test drives.
    """
    ensure_counting_and_par_schema(db_path)
    days = max(7, min(90, int(_safe_float(days, 30))))
    lead_days = max(0.5, min(30.0, _safe_float(lead_days, 2.0)))
    cover_days = max(1.0, min(60.0, _safe_float(cover_days, 5.0)))
    safety_pct = max(0.0, min(200.0, _safe_float(safety_pct, 25.0)))
    buffer_mult = 1.0 + (safety_pct / 100.0)

    today_dt = datetime.now().date()
    start_dt = today_dt - timedelta(days=days - 1)
    date_keys = [(start_dt + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(days)]
    date_labels = [(start_dt + timedelta(days=i)).strftime('%b %d') for i in range(days)]
    date_idx_map = {d: i for i, d in enumerate(date_keys)}

    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    items_meta = {}
    name_to_iid = {}
    audit_rows = []
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM Ingredients ORDER BY Category ASC, Ingredient_Name ASC")
        for r in cursor.fetchall():
            d = dict(r)
            if _clean_text(d.get('Active'), 'Yes').upper() == 'NO':
                continue
            if _clean_text(d.get('Ingredient_Type'), 'RAW').upper() == 'PREPPED':
                continue
            iid = _clean_text(d.get('Ingredient_ID'), '')
            if not iid:
                continue
            raw_name = _clean_text(d.get('Ingredient_Name'), iid)
            brand = _clean_brand(d.get('Brand', ''))
            disp_name = format_ingredient_display_name(raw_name, brand)
            count_unit, count_size, pack_size, purchase_unit, base_unit = _resolve_effective_count_unit(d)
            items_meta[iid] = {
                'id': iid,
                'name': disp_name,
                'raw_name': raw_name,
                'brand': brand,
                'category': _clean_text(d.get('Category'), 'General') or 'General',
                'supplier': _clean_text(d.get('Supplier'), ''),
                'base_unit': base_unit,
                'purchase_unit': purchase_unit,
                'pack_size': pack_size,
                'count_unit': count_unit,
                'count_size': count_size,
                'current_stock': round(max(0.0, _safe_float(d.get('Current_Stock'), 0.0)), 2),
                'incoming_stock': round(max(0.0, _safe_float(incoming_by_ing_id.get(iid, 0.0), 0.0)), 2),
                'min_stock': round(max(0.0, _safe_float(d.get('Min_Stock'), 0.0)), 2),
                'par_target': round(max(0.0, _safe_float(d.get('Par_Target'), 0.0)), 2),
                'cost_per_unit': round(max(0.0, _safe_float(d.get('Cost_Per_Unit'), 0.0)), 4),
                'stations': station_map.get(iid, []),
            }
            name_to_iid[disp_name.lower()] = iid
            if raw_name.lower() not in name_to_iid:
                name_to_iid[raw_name.lower()] = iid

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Inventory_Audit_Log'")
        if cursor.fetchone():
            cursor.execute("SELECT Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes FROM Inventory_Audit_Log")
            audit_rows = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    # Initialize per-item daily buckets
    per_item_daily = {}
    for iid in items_meta:
        per_item_daily[iid] = {
            'theoretical': [0.0] * days,
            'waste': [0.0] * days,
            'deliveries': [0.0] * days,
            'audit_variance': [0.0] * days,
            'physical_counts': [None] * days,
            'first_idx': None,
            'audit_count_events': 0,
            'usage_events': 0,
        }

    for row in audit_rows:
        raw_d = _clean_text(row.get('Date'), '')[:10]
        if raw_d not in date_idx_map:
            continue
        d_idx = date_idx_map[raw_d]
        ing_name_key = _clean_text(row.get('Ingredient_Name'), '').lower()
        iid = name_to_iid.get(ing_name_key)
        if not iid or iid not in per_item_daily:
            continue

        b = per_item_daily[iid]
        if b['first_idx'] is None or d_idx < b['first_idx']:
            b['first_idx'] = d_idx

        aid = _clean_text(row.get('Audit_ID'), '').upper()
        notes = _clean_text(row.get('Notes'), '')
        var = _safe_float(row.get('Variance'), 0.0)
        phys = _safe_float(row.get('Physical'), 0.0)

        is_waste = aid.startswith('WST') or aid.startswith('PRD') or 'Product Waste:' in notes or 'Direct Loss:' in notes
        is_rcv = aid.startswith('RCV')
        is_aud = aid.startswith('AUD')
        is_void_or_restore = aid.startswith('VOID') or aid.startswith('DSR') or aid.startswith('DSE') or 'VOID RESTORE:' in notes
        is_depletion = (
            aid.startswith('POS') or aid.startswith('SAL') or aid.startswith('MOD') or
            aid.startswith('DST') or aid.startswith('EMP') or (aid.startswith('PRP') and var < 0) or
            'POS Depletion:' in notes or 'Wholesale DR ' in notes or 'Staff Drink:' in notes
        )

        if is_rcv:
            if var > 0:
                b['deliveries'][d_idx] += var
        elif is_waste:
            b['waste'][d_idx] += abs(var)
            b['usage_events'] += 1
        elif is_aud:
            b['audit_variance'][d_idx] += var
            b['physical_counts'][d_idx] = round(phys, 2)
            b['audit_count_events'] += 1
            if var < 0:
                b['usage_events'] += 1
        elif is_void_or_restore:
            if var > 0:
                b['theoretical'][d_idx] = max(0.0, b['theoretical'][d_idx] - var)
        elif is_depletion:
            if var < 0:
                b['theoretical'][d_idx] += abs(var)
                b['usage_events'] += 1

    # Aggregate metrics & recommendations
    forecast_rows = []
    series_by_item = {}
    agg_theo_cost = [0.0] * days
    agg_actual_cost = [0.0] * days
    agg_waste_cost = [0.0] * days
    agg_deliv_cost = [0.0] * days

    for iid, meta in items_meta.items():
        b = per_item_daily[iid]
        actual_daily = [0.0] * days
        for i in range(days):
            theo_i = b['theoretical'][i]
            waste_i = b['waste'][i]
            aud_var_i = b['audit_variance'][i]
            # Actual consumption = Theoretical + Waste - Audit Variance (clamped >= 0 so initial setup counts aren't negative usage)
            act_i = max(0.0, theo_i + waste_i - aud_var_i)
            actual_daily[i] = round(act_i, 2)
            b['theoretical'][i] = round(theo_i, 2)
            b['waste'][i] = round(waste_i, 2)
            b['deliveries'][i] = round(b['deliveries'][i], 2)

            cpu = meta['cost_per_unit']
            agg_theo_cost[i] += theo_i * cpu
            agg_actual_cost[i] += act_i * cpu
            agg_waste_cost[i] += waste_i * cpu
            agg_deliv_cost[i] += b['deliveries'][i] * cpu

        total_theo = round(sum(b['theoretical']), 2)
        total_actual = round(sum(actual_daily), 2)
        total_waste = round(sum(b['waste']), 2)
        total_deliv = round(sum(b['deliveries']), 2)
        shrinkage_base = round(max(0.0, total_actual - total_theo - total_waste), 2)

        if b['first_idx'] is not None:
            observed_days = max(1, days - b['first_idx'])
        else:
            observed_days = days

        avg_daily_actual = round(total_actual / observed_days, 2) if total_actual > 0 else 0.0
        avg_daily_theo = round(total_theo / observed_days, 2) if total_theo > 0 else 0.0
        avg_daily_waste = round(total_waste / observed_days, 2) if total_waste > 0 else 0.0
        forecast_daily = avg_daily_actual if avg_daily_actual > 0 else avg_daily_theo

        c_size = meta['count_size'] if meta['count_size'] > 0 else 1.0
        rec_par_min = round(forecast_daily * lead_days * buffer_mult, 2) if forecast_daily > 0 else 0.0
        rec_par_target = round(forecast_daily * (lead_days + cover_days) * buffer_mult, 2) if forecast_daily > 0 else 0.0

        # Ensure Target >= Min
        if rec_par_target < rec_par_min:
            rec_par_target = rec_par_min

        days_left = round(meta['current_stock'] / forecast_daily, 1) if forecast_daily > 1e-6 else None
        if days_left is None:
            urgency = 'NO_DATA'
        elif days_left <= lead_days:
            urgency = 'CRITICAL'
        elif days_left <= (lead_days + cover_days * 0.5):
            urgency = 'WARNING'
        else:
            urgency = 'HEALTHY'

        variance_pct = round(((total_actual - total_theo) / total_theo) * 100.0, 1) if total_theo > 1e-6 else None

        has_history = (total_actual > 0 or total_theo > 0 or total_waste > 0 or total_deliv > 0 or b['audit_count_events'] > 0)

        row_data = {
            'Ingredient_ID': iid,
            'Ingredient_Name': meta['name'],
            'Category': meta['category'],
            'Supplier': meta['supplier'] or 'Unassigned',
            'Base_Unit': meta['base_unit'],
            'Count_Unit': meta['count_unit'],
            'Count_Size': c_size,
            'Current_Stock': meta['current_stock'],
            'Current_CUnits': round(meta['current_stock'] / c_size, 2),
            'Current_Min': meta['min_stock'],
            'Current_Target': meta['par_target'],
            'Observed_Days': observed_days,
            'Total_Theoretical': total_theo,
            'Total_Actual': total_actual,
            'Total_Waste': total_waste,
            'Total_Deliveries': total_deliv,
            'Shrinkage_Base': shrinkage_base,
            'Variance_Pct': variance_pct,
            'Avg_Daily_Actual': avg_daily_actual,
            'Avg_Daily_Actual_CUnits': round(avg_daily_actual / c_size, 2),
            'Avg_Daily_Theo': avg_daily_theo,
            'Forecast_Daily': forecast_daily,
            'Days_Left': days_left,
            'Urgency': urgency,
            'Rec_Par_Min': rec_par_min,
            'Rec_Par_Min_CUnits': round(rec_par_min / c_size, 2),
            'Rec_Par_Target': rec_par_target,
            'Rec_Par_Target_CUnits': round(rec_par_target / c_size, 2),
            'Has_History': has_history,
            'Has_Rec': forecast_daily > 0,
            'Audit_Count_Events': b['audit_count_events'],
            'stations_csv': ','.join(meta['stations']),
        }
        forecast_rows.append(row_data)

        series_by_item[iid] = {
            'id': iid,
            'name': meta['name'],
            'unit': meta['base_unit'],
            'count_unit': meta['count_unit'],
            'count_size': c_size,
            'current_stock': meta['current_stock'],
            'current_min': meta['min_stock'],
            'rec_min': rec_par_min,
            'rec_target': rec_par_target,
            'avg_daily_actual': avg_daily_actual,
            'avg_daily_theo': avg_daily_theo,
            'total_waste': total_waste,
            'days_left': days_left,
            'theoretical': b['theoretical'],
            'actual': actual_daily,
            'waste': b['waste'],
            'deliveries': b['deliveries'],
            'physical_counts': b['physical_counts'],
        }

    # Sort: items with active forecast & lowest days left first, then items with history, then alphabetical
    urgency_rank = {'CRITICAL': 0, 'WARNING': 1, 'HEALTHY': 2, 'NO_DATA': 3}
    forecast_rows.sort(key=lambda r: (
        urgency_rank.get(r['Urgency'], 3),
        r['Days_Left'] if r['Days_Left'] is not None else 999999.0,
        0 if r['Has_History'] else 1,
        r['Ingredient_Name'].lower()
    ))

    summary = {
        'days': days,
        'lead_days': lead_days,
        'cover_days': cover_days,
        'safety_pct': safety_pct,
        'tracked_items': len(forecast_rows),
        'items_with_forecast': sum(1 for r in forecast_rows if r['Has_Rec']),
        'critical_runout_count': sum(1 for r in forecast_rows if r['Urgency'] == 'CRITICAL'),
        'warning_runout_count': sum(1 for r in forecast_rows if r['Urgency'] == 'WARNING'),
        'total_waste_cost': round(sum(agg_waste_cost), 2),
        'total_actual_cost': round(sum(agg_actual_cost), 2),
        'total_theo_cost': round(sum(agg_theo_cost), 2),
    }

    chart_payload = {
        'dates': date_keys,
        'labels': date_labels,
        'aggregate': {
            'theoretical_cost': [round(v, 2) for v in agg_theo_cost],
            'actual_cost': [round(v, 2) for v in agg_actual_cost],
            'waste_cost': [round(v, 2) for v in agg_waste_cost],
            'deliveries_cost': [round(v, 2) for v in agg_deliv_cost],
        },
        'items': series_by_item,
    }

    return {
        'rows': forecast_rows,
        'summary': summary,
        'chart_payload': chart_payload,
    }


def _load_in_transit_deliveries(db_path):
    """Loads all IN_TRANSIT and PARTIAL pending deliveries with remaining line quantities and incoming base rollups."""
    ensure_pending_delivery_tables(db_path)
    pending_list = []
    incoming_by_ing_id = {}

    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM Pending_Deliveries
            WHERE Status IN ('IN_TRANSIT', 'PARTIAL')
            ORDER BY CASE WHEN Expected_Date != '' THEN Expected_Date ELSE Order_Date END ASC, Created_At DESC
        """)
        headers = [dict(r) for r in cursor.fetchall()]

        if headers:
            cursor.execute("""
                SELECT pdi.* FROM Pending_Delivery_Items pdi
                INNER JOIN Pending_Deliveries pd ON pd.Pending_ID = pdi.Pending_ID
                WHERE pd.Status IN ('IN_TRANSIT', 'PARTIAL')
                ORDER BY pdi.Item_Row_ID ASC
            """)
            lines_by_pid = {}
            for r in cursor.fetchall():
                d = dict(r)
                ordered_packs = _safe_float(d.get('Ordered_Packs'), 0.0)
                received_packs = max(0.0, _safe_float(d.get('Received_Packs'), 0.0))
                pack_size = _safe_float(d.get('Pack_Size'), 1.0)
                if pack_size <= 0:
                    pack_size = 1.0

                raw_l_status = _clean_text(d.get('Line_Status'), 'IN_TRANSIT').upper()
                if raw_l_status == 'CANCELLED':
                    line_status = 'CANCELLED'
                    remaining_packs = 0.0
                elif received_packs >= ordered_packs - 1e-6 and ordered_packs > 0:
                    line_status = 'RECEIVED'
                    remaining_packs = 0.0
                elif received_packs > 1e-6:
                    line_status = 'PARTIAL'
                    remaining_packs = round(max(0.0, ordered_packs - received_packs), 4)
                else:
                    line_status = 'IN_TRANSIT'
                    remaining_packs = round(ordered_packs, 4)

                net_line_cost = round(_safe_float(d.get('Net_Line_Cost'), 0.0), 2)
                remaining_net_cost = round(net_line_cost * (remaining_packs / ordered_packs), 2) if (ordered_packs > 0 and remaining_packs > 0) else 0.0

                d['Ordered_Packs'] = ordered_packs
                d['Received_Packs'] = received_packs
                d['Remaining_Packs'] = remaining_packs
                d['Pack_Size'] = pack_size
                d['Default_Pack_Size'] = _safe_float(d.get('Default_Pack_Size'), pack_size)
                d['Discount_Pct'] = _safe_float(d.get('Discount_Pct'), 0.0)
                d['Net_Line_Cost'] = net_line_cost
                d['Remaining_Net_Cost'] = remaining_net_cost
                d['Line_Status'] = line_status
                d['Line_Seller_Note'] = _clean_text(d.get('Line_Seller_Note'), '')
                d['Incoming_Base_Qty'] = round(remaining_packs * pack_size, 4)

                iid = str(d.get('Ingredient_ID', '')).strip()
                if iid and line_status in ('IN_TRANSIT', 'PARTIAL') and d['Incoming_Base_Qty'] > 0:
                    incoming_by_ing_id[iid] = round(incoming_by_ing_id.get(iid, 0.0) + d['Incoming_Base_Qty'], 4)

                lines_by_pid.setdefault(str(d['Pending_ID']), []).append(d)

            for h in headers:
                pid = str(h['Pending_ID'])
                lines = lines_by_pid.get(pid, [])
                open_lines = [ln for ln in lines if ln['Line_Status'] in ('IN_TRANSIT', 'PARTIAL')]
                rec_lines = [ln for ln in lines if ln['Line_Status'] == 'RECEIVED']
                can_lines = [ln for ln in lines if ln['Line_Status'] == 'CANCELLED']

                h['lines'] = lines
                h['line_count'] = len(lines)
                h['open_line_count'] = len(open_lines)
                h['received_line_count'] = len(rec_lines)
                h['cancelled_line_count'] = len(can_lines)
                h['total_packs'] = round(sum(ln['Ordered_Packs'] for ln in lines), 2)
                h['remaining_packs'] = round(sum(ln['Remaining_Packs'] for ln in open_lines), 2)
                h['remaining_net_cost'] = round(sum(ln['Remaining_Net_Cost'] for ln in open_lines), 2)
                h['Total_Net_Cost'] = round(_safe_float(h.get('Total_Net_Cost'), 0.0), 2)
                h['Shipping_Fee'] = round(_safe_float(h.get('Shipping_Fee'), 0.0), 2)
                h['Transfer_Fee'] = round(_safe_float(h.get('Transfer_Fee'), 0.0), 2)
                h['Total_Cash_Outlay'] = round(h['Total_Net_Cost'] + h['Shipping_Fee'] + h['Transfer_Fee'], 2)
                h['Is_Prepaid'] = 1 if int(_safe_float(h.get('Is_Prepaid'), 0)) == 1 else 0
                h['Expense_Logged'] = 1 if int(_safe_float(h.get('Expense_Logged'), 0)) == 1 else 0
                pending_list.append(h)
    finally:
        conn.close()

    return pending_list, incoming_by_ing_id


def _apply_stock_intake_lines(ingredients_df, audit_ledger_df, lines_payload, date_str, meta_notes):
    """
    Shared engine for adding delivered lines into Ingredients (WAC + preserved pre-discount Purchase_Cost)
    and appending RCV audit rows to Inventory_Audit_Log.
    """
    logged_count = 0
    total_packs_received = 0.0
    total_delivery_expense = 0.0
    item_summaries = []

    cost_price_col = 'Cost_Per_Unit' if 'Cost_Per_Unit' in ingredients_df.columns else ('Cost_Price' if 'Cost_Price' in ingredients_df.columns else 'Cost_Per_Unit')

    for entry in lines_payload:
        i_id = str(entry.get('ingredient_id', '')).strip()
        packs_received = _safe_float(entry.get('packs_received'), 0.0)
        if not i_id or packs_received <= 0:
            continue

        total_line_cost = max(0.0, _safe_float(entry.get('net_line_cost'), 0.0))
        disc_pct = max(0.0, min(100.0, _safe_float(entry.get('discount_pct'), 0.0)))
        line_seller_note = _clean_text(entry.get('line_seller_note'), '')

        idx = ingredients_df[ingredients_df['Ingredient_ID'] == i_id].index
        if idx.empty:
            continue

        row_idx = idx[0]
        current_stock_bal = float(ingredients_df.loc[row_idx, 'Current_Stock'])
        ing_name = _row_display_name(ingredients_df.loc[row_idx])
        base_unit = str(ingredients_df.loc[row_idx, 'Unit'] if 'Unit' in ingredients_df.columns else 'pcs')
        purchase_unit = str(ingredients_df.loc[row_idx, 'Purchase_Unit'] if 'Purchase_Unit' in ingredients_df.columns and pd.notna(ingredients_df.loc[row_idx, 'Purchase_Unit']) else 'pack')

        default_pack_size = 1.0
        try:
            default_pack_size = float(ingredients_df.loc[row_idx, 'Pack_Size']) if 'Pack_Size' in ingredients_df.columns and pd.notna(ingredients_df.loc[row_idx, 'Pack_Size']) else 1.0
            if default_pack_size <= 0:
                default_pack_size = 1.0
        except Exception:
            default_pack_size = 1.0

        pack_size = _safe_float(entry.get('pack_size'), default_pack_size)
        if pack_size <= 0:
            pack_size = default_pack_size

        base_qty = packs_received * pack_size
        incoming_unit_price = total_line_cost / base_qty if base_qty > 0 else 0.0

        try:
            old_unit_cost = float(pd.to_numeric(ingredients_df.loc[row_idx, cost_price_col], errors='coerce') or 0.0)
        except Exception:
            old_unit_cost = 0.0

        if current_stock_bal <= 0 or old_unit_cost <= 0:
            new_weighted_cost = incoming_unit_price
        else:
            total_old_value = current_stock_bal * old_unit_cost
            new_weighted_cost = (total_old_value + total_line_cost) / (current_stock_bal + base_qty)

        ingredients_df.loc[row_idx, cost_price_col] = round(new_weighted_cost, 4)
        ingredients_df.loc[row_idx, 'Current_Stock'] = current_stock_bal + base_qty

        if 'Purchase_Cost' in ingredients_df.columns and incoming_unit_price > 0:
            if 0.0 < disc_pct < 100.0:
                gross_unit_price = incoming_unit_price / (1.0 - (disc_pct / 100.0))
                ingredients_df.loc[row_idx, 'Purchase_Cost'] = round(gross_unit_price * default_pack_size, 2)
            elif disc_pct == 0.0:
                ingredients_df.loc[row_idx, 'Purchase_Cost'] = round(incoming_unit_price * default_pack_size, 2)

        total_delivery_expense += total_line_cost
        total_packs_received += packs_received

        display_qty = int(packs_received) if packs_received % 1 == 0 else packs_received
        is_override = abs(pack_size - default_pack_size) > 0.001
        override_note = f" (Substitute: {pack_size:g} {base_unit})" if is_override else ""
        disc_note = ""
        if disc_pct > 0:
            if disc_pct < 100.0:
                gross_line_val = total_line_cost / (1.0 - (disc_pct / 100.0))
                disc_note = f" [{disc_pct:g}% Supplier Disc | Gross: PHP {gross_line_val:,.2f} -> Net: PHP {total_line_cost:,.2f}]"
            else:
                disc_note = " [100% Supplier Disc / Free Stock]"
        seller_tag = f" [Store: {line_seller_note}]" if line_seller_note else ""

        item_summaries.append(f"{display_qty:,}x {purchase_unit} of {ing_name}{override_note}{disc_note}{seller_tag} (Net: PHP {total_line_cost:,.2f})")

        new_row = {
            'Audit_ID': f"RCV{datetime.now().strftime('%M%S')}{logged_count}",
            'Date': date_str,
            'Ingredient_Name': ing_name,
            'Theoretical': current_stock_bal,
            'Physical': current_stock_bal + base_qty,
            'Variance': base_qty,
            'Notes': f"Intake Net Cost: PHP {incoming_unit_price:,.4f}/{base_unit} ({display_qty} {purchase_unit} = {base_qty:g} {base_unit}){override_note}{disc_note}{seller_tag} | {meta_notes}"
        }
        audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_row])], ignore_index=True)
        logged_count += 1

    return ingredients_df, audit_ledger_df, logged_count, total_packs_received, round(total_delivery_expense, 2), item_summaries, cost_price_col


def _post_delivery_expenses(client_db, date_str, supplier, staff_name, payment_method, delivery_notes, total_delivery_expense, shipping_fee, transfer_fee, item_summaries, cost_price_col, ref_prefix=''):
    """Posts Supplier Deliveries, optional Shipping & Delivery Fees, and optional Bank & Transfer Fees cleanly."""
    posted_parts = []
    ref_tag = f" [{ref_prefix}]" if ref_prefix else ""

    if total_delivery_expense > 0:
        description_string = f"Automated: Stock Intake from {supplier}{ref_tag} ({', '.join(item_summaries)})"
        client_db.add_expense({
            'Expense_Date': date_str,
            'Expense_Type': 'Operational',
            'Description': description_string,
            'Amount': round(total_delivery_expense, 2),
            'Category': 'Supplier Deliveries',
            'Payment_Method': payment_method,
            'Notes': f"Auto-weighted net cost matrix via {cost_price_col}; pre-discount Purchase_Cost list price preserved. Ref: {delivery_notes or 'N/A'}"
        })
        posted_parts.append(f"Supplier Deliveries: PHP {total_delivery_expense:,.2f}")

    if shipping_fee > 0:
        ship_desc = f"Shipping / Courier Fee: {supplier}{ref_tag} ({delivery_notes})" if delivery_notes else f"Shipping / Courier Fee: {supplier}{ref_tag} Stock Delivery"
        client_db.add_expense({
            'Expense_Date': date_str,
            'Expense_Type': 'Operational',
            'Description': ship_desc,
            'Amount': round(shipping_fee, 2),
            'Category': 'Shipping & Delivery Fees',
            'Payment_Method': payment_method,
            'Notes': f"Auto-logged shipping/courier fee on stock order from {supplier} (Staff: {staff_name}). Kept separate from item WAC."
        })
        posted_parts.append(f"Shipping Fee: PHP {shipping_fee:,.2f}")

    if transfer_fee > 0:
        fee_desc = f"Bank / E-Wallet Transfer Fee: {supplier}{ref_tag} ({delivery_notes})" if delivery_notes else f"Bank / E-Wallet Transfer Fee: {supplier}{ref_tag} Stock Delivery"
        client_db.add_expense({
            'Expense_Date': date_str,
            'Expense_Type': 'Operational',
            'Description': fee_desc,
            'Amount': round(transfer_fee, 2),
            'Category': 'Bank & Transfer Fees',
            'Payment_Method': payment_method,
            'Notes': f"Auto-logged transfer fee on stock order from {supplier} (Staff: {staff_name}). Kept separate from item WAC."
        })
        posted_parts.append(f"Transfer Fee: PHP {transfer_fee:,.2f}")

    return posted_parts


@inventory_bp.route('/portal/<username>/inventory', methods=['GET', 'POST'])
def web_inventory_tab(username):
    username = username.lower().strip()
    if session.get('logged_in_user') != username:
        return redirect('/login')

    client_db_path = f"data/client_{username}.db"
    ensure_pending_delivery_tables(client_db_path)
    client_db = InventoryDB(client_db_path)
    store_settings = get_store_settings(client_db_path)

    active_role = session.get('staff_role')
    if not active_role and session.get('logged_in_user') == username:
        active_role = 'Platform Owner Admin'
        session['staff_role'] = active_role
    elif not active_role:
        active_role = 'Barista / Kitchen Crew'

    is_owner = (active_role == 'Platform Owner Admin')
    is_manager = (active_role in ['Store Manager', 'Platform Owner Admin'])
    is_crew = not is_manager

    feedback_msg = None
    alert_type = "success"

    ensure_counting_and_par_schema(client_db_path)
    current_type = request.args.get('type', 'RAW').upper().strip()
    if current_type not in ['RAW', 'PREPPED', 'LOW_STOCK', 'FORECAST']:
        current_type = 'RAW'

    if is_crew:
        current_type = 'PREPPED'

    # ===== POST METHODS =====
    if request.method == 'POST':
        action = _clean_text(request.form.get('action_type'), '')
        date_str = datetime.now().strftime("%Y-%m-%d")
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 0. SAVE STATION LOCATION ASSIGNMENTS
        if action == 'save_station_assignments':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Security Block: Station assignments are reserved for Managers and Admins.')}")
            bar_ids = set(request.form.getlist('station_bar[]'))
            kitchen_ids = set(request.form.getlist('station_kitchen[]'))
            outside_ids = set(request.form.getlist('station_outside[]'))
            all_ids = bar_ids | kitchen_ids | outside_ids

            new_station_map = {}
            for iid in all_ids:
                locs = []
                if iid in bar_ids: locs.append('bar')
                if iid in kitchen_ids: locs.append('kitchen')
                if iid in outside_ids: locs.append('outside')
                new_station_map[str(iid)] = locs

            save_inventory_station_map(client_db_path, new_station_map)
            return redirect(f"/portal/{username}/inventory?type={current_type}&msg={quote('Success: Saved Bar, Kitchen & Outside Stock station assignments.')}&alert_type=success")

        # 0A. ROTATE / REVOKE DIRECT STATION COUNT LINK TOKEN
        if action == 'rotate_station_token':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Security Block: Station links are reserved for Managers and Admins.')}")
            st_key = _clean_text(request.form.get('station_key'), '').lower()
            if st_key not in STATION_LABELS:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Invalid station selected.')}")
            rotate_station_count_token(client_db_path, st_key)
            lbl = STATION_LABELS[st_key]
            return redirect(f"/portal/{username}/inventory?type={current_type}&msg={quote(f'Generated a fresh link for {lbl}. Previous bookmark has been revoked.')}&alert_type=warning")

        # 0A2. BULK QUICK-UPDATE PAR MIN, PAR TARGET, SUPPLIER, COUNT UNIT & TARE WEIGHTS
        if action == 'quick_update_par_rules':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Security Block: Par level updates are reserved for Managers and Admins.')}")
            ing_ids = request.form.getlist('par_ing_id[]')
            min_vals = request.form.getlist('par_min[]')
            target_vals = request.form.getlist('par_target[]')
            sup_vals = request.form.getlist('par_supplier[]')
            cu_vals = request.form.getlist('par_count_unit[]')
            cus_vals = request.form.getlist('par_count_unit_size[]')
            mode_vals = request.form.getlist('par_open_mode[]')
            tare_vals = request.form.getlist('par_tare_g[]')
            full_vals = request.form.getlist('par_full_g[]')

            conn_p = sqlite3.connect(client_db_path, timeout=20.0)
            updated_cnt = 0
            try:
                cur_p = conn_p.cursor()
                for idx, raw_iid in enumerate(ing_ids):
                    iid = _clean_text(raw_iid, '')
                    if not iid:
                        continue
                    p_min = max(0.0, _safe_float(min_vals[idx] if idx < len(min_vals) else 0.0, 0.0))
                    p_tgt = max(0.0, _safe_float(target_vals[idx] if idx < len(target_vals) else 0.0, 0.0))
                    p_sup = _clean_text(sup_vals[idx] if idx < len(sup_vals) else '', '')
                    p_cu = _clean_text(cu_vals[idx] if idx < len(cu_vals) else '', '')
                    p_cus = max(0.0, _safe_float(cus_vals[idx] if idx < len(cus_vals) else 0.0, 0.0))
                    p_mode = _clean_text(mode_vals[idx] if idx < len(mode_vals) else 'none', 'none').lower()
                    if p_mode not in ALLOWED_OPEN_COUNT_MODES:
                        p_mode = 'none'
                    p_tare = max(0.0, _safe_float(tare_vals[idx] if idx < len(tare_vals) else 0.0, 0.0))
                    p_full = max(0.0, _safe_float(full_vals[idx] if idx < len(full_vals) else 0.0, 0.0))

                    cur_p.execute("""
                        UPDATE Ingredients
                        SET Min_Stock = ?, Par_Target = ?, Supplier = ?,
                            Count_Unit = ?, Count_Unit_Size = ?,
                            Open_Count_Mode = ?, Tare_Weight_G = ?, Full_Weight_G = ?
                        WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?
                    """, (
                        round(p_min, 4), round(p_tgt, 4), p_sup,
                        p_cu, round(p_cus, 4),
                        p_mode, round(p_tare, 2), round(p_full, 2),
                        iid
                    ))
                    updated_cnt += 1
                conn_p.commit()
            finally:
                conn_p.close()
            return redirect(f"/portal/{username}/inventory?type=LOW_STOCK&msg={quote(f'Saved Par Levels, Suppliers & Bottle Tare settings for {updated_cnt} item(s).')}&alert_type=success")

        # 0A3. APPLY SINGLE RECOMMENDED PAR LEVEL FROM FORECAST ENGINE
        if action == 'apply_recommended_par':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type=FORECAST&error={quote('Security Block: Par updates are reserved for Managers and Admins.')}")
            iid = _clean_text(request.form.get('ingredient_id'), '')
            rec_min = max(0.0, _safe_float(request.form.get('rec_par_min'), 0.0))
            rec_tgt = max(rec_min, _safe_float(request.form.get('rec_par_target'), 0.0))
            i_name = _clean_text(request.form.get('ingredient_name'), iid)
            f_days = request.form.get('days', '30')
            f_lead = request.form.get('lead_days', '2')
            f_cover = request.form.get('cover_days', '5')
            f_buf = request.form.get('safety_pct', '25')
            if iid and rec_min > 0:
                conn_rp = sqlite3.connect(client_db_path, timeout=20.0)
                try:
                    cur_rp = conn_rp.cursor()
                    cur_rp.execute(
                        "UPDATE Ingredients SET Min_Stock = ?, Par_Target = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (round(rec_min, 2), round(rec_tgt, 2), iid)
                    )
                    conn_rp.commit()
                finally:
                    conn_rp.close()
                msg_ok = f"Applied recommended Par Levels for {i_name}: Min = {rec_min:g}, Target = {rec_tgt:g}."
                return redirect(f"/portal/{username}/inventory?type=FORECAST&days={quote(str(f_days))}&lead_days={quote(str(f_lead))}&cover_days={quote(str(f_cover))}&safety_pct={quote(str(f_buf))}&msg={quote(msg_ok)}&alert_type=success")
            return redirect(f"/portal/{username}/inventory?type=FORECAST&error={quote('Not enough consumption history yet for this item.')}")

        # 0A4. BULK APPLY ALL RECOMMENDED PAR LEVELS FROM FORECAST ENGINE
        if action == 'apply_all_recommended_pars':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type=FORECAST&error={quote('Security Block: Par updates are reserved for Managers and Admins.')}")
            f_days = _safe_float(request.form.get('days'), 30)
            f_lead = _safe_float(request.form.get('lead_days'), 2.0)
            f_cover = _safe_float(request.form.get('cover_days'), 5.0)
            f_buf = _safe_float(request.form.get('safety_pct'), 25.0)
            st_map = get_inventory_station_map(client_db_path)
            _, inc_map = _load_in_transit_deliveries(client_db_path)
            fc = _build_forecast_and_trends_data(
                client_db_path, st_map, inc_map,
                days=int(f_days), lead_days=f_lead, cover_days=f_cover, safety_pct=f_buf
            )
            conn_rp = sqlite3.connect(client_db_path, timeout=20.0)
            applied_cnt = 0
            try:
                cur_rp = conn_rp.cursor()
                for r in fc['rows']:
                    if r['Has_Rec'] and r['Rec_Par_Min'] > 0:
                        cur_rp.execute(
                            "UPDATE Ingredients SET Min_Stock = ?, Par_Target = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                            (round(r['Rec_Par_Min'], 2), round(r['Rec_Par_Target'], 2), r['Ingredient_ID'])
                        )
                        applied_cnt += 1
                conn_rp.commit()
            finally:
                conn_rp.close()
            if applied_cnt > 0:
                msg_ok = f"Applied recommended Par Min & Par Target to {applied_cnt} item(s) based on {int(f_days)}-day consumption."
                return redirect(f"/portal/{username}/inventory?type=FORECAST&days={int(f_days)}&lead_days={f_lead:g}&cover_days={f_cover:g}&safety_pct={f_buf:g}&msg={quote(msg_ok)}&alert_type=success")
            return redirect(f"/portal/{username}/inventory?type=FORECAST&error={quote('No items have consumption history yet to compute recommended Par levels.')}")

        # 0B. CANCEL AN ENTIRE IN-TRANSIT / REMAINING PARTIAL ORDER
        if action == 'cancel_pending_delivery':
            pending_id = _clean_text(request.form.get('pending_id'), '')
            if not pending_id:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Pending delivery ID is required.')}")

            conn = sqlite3.connect(client_db_path, timeout=20.0)
            conn.row_factory = sqlite3.Row
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM Pending_Deliveries WHERE Pending_ID = ?", (pending_id,))
                pd_row = cursor.fetchone()
                if not pd_row:
                    err_txt = f"Pending delivery {pending_id} not found."
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote(err_txt)}")
                current_pd_status = str(pd_row['Status']).upper()
                if current_pd_status not in ('IN_TRANSIT', 'PARTIAL'):
                    err_txt = f"Pending delivery {pending_id} is already {current_pd_status}."
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote(err_txt)}")

                cursor.execute(
                    "UPDATE Pending_Delivery_Items SET Line_Status = 'CANCELLED' WHERE Pending_ID = ? AND Line_Status IN ('IN_TRANSIT', 'PARTIAL')",
                    (pending_id,)
                )
                cursor.execute(
                    "SELECT COUNT(*) AS rec_cnt FROM Pending_Delivery_Items WHERE Pending_ID = ? AND COALESCE(Received_Packs, 0) > 0.0001",
                    (pending_id,)
                )
                has_received_any = int(cursor.fetchone()['rec_cnt']) > 0
                final_status = 'RECEIVED' if has_received_any else 'CANCELLED'
                cursor.execute(
                    "UPDATE Pending_Deliveries SET Status = ?, Received_At = ? WHERE Pending_ID = ?",
                    (final_status, now_ts, pending_id)
                )
                conn.commit()
                was_prepaid = (int(_safe_float(pd_row['Expense_Logged'], 0)) == 1)
                sup_name = _clean_text(pd_row['Supplier'], 'Supplier')
            finally:
                conn.close()

            refund_reminder = " Reminder: This order was marked Prepaid. Adjust its expense in the Expenses tab once your refund clears." if was_prepaid else " Unarrived COD items had no expense logged, and zero extra stock was added."
            if has_received_any:
                msg_txt = f"Cancelled remaining unreceived items on {pending_id} ({sup_name}) and closed the order.{refund_reminder}"
            else:
                msg_txt = f"Cancelled in-transit order {pending_id} ({sup_name}).{refund_reminder}"
            return redirect(f"/portal/{username}/inventory?type={current_type}&msg={quote(msg_txt)}&alert_type=warning")

        # 0C. CANCEL A SINGLE LINE ITEM INSIDE AN IN-TRANSIT / PARTIAL ORDER (E.G. OUT-OF-STOCK SHOPEE SELLER)
        if action == 'cancel_pending_delivery_item':
            item_row_id = int(_safe_float(request.form.get('item_row_id'), 0))
            if item_row_id <= 0:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Valid line item ID is required.')}")

            conn = sqlite3.connect(client_db_path, timeout=20.0)
            conn.row_factory = sqlite3.Row
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM Pending_Delivery_Items WHERE Item_Row_ID = ?", (item_row_id,))
                it_row = cursor.fetchone()
                if not it_row:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Pending delivery item not found.')}")

                pending_id = str(it_row['Pending_ID'])
                ing_name = _clean_text(it_row['Ingredient_Name'], 'Item')
                cursor.execute("SELECT * FROM Pending_Deliveries WHERE Pending_ID = ?", (pending_id,))
                pd_row = cursor.fetchone()
                was_prepaid = (int(_safe_float(pd_row['Expense_Logged'], 0)) == 1) if pd_row else False

                cursor.execute("UPDATE Pending_Delivery_Items SET Line_Status = 'CANCELLED' WHERE Item_Row_ID = ?", (item_row_id,))

                cursor.execute("SELECT * FROM Pending_Delivery_Items WHERE Pending_ID = ?", (pending_id,))
                all_lines = [dict(r) for r in cursor.fetchall()]
                open_rem = [ln for ln in all_lines if str(ln.get('Line_Status', '')).upper() in ('IN_TRANSIT', 'PARTIAL')]
                any_received = any(_safe_float(ln.get('Received_Packs'), 0.0) > 1e-6 for ln in all_lines)

                if not open_rem:
                    new_parent_status = 'RECEIVED' if any_received else 'CANCELLED'
                    cursor.execute(
                        "UPDATE Pending_Deliveries SET Status = ?, Received_At = ? WHERE Pending_ID = ?",
                        (new_parent_status, now_ts, pending_id)
                    )
                elif any_received:
                    cursor.execute("UPDATE Pending_Deliveries SET Status = 'PARTIAL' WHERE Pending_ID = ?", (pending_id,))
                conn.commit()
            finally:
                conn.close()

            refund_note = " Reminder: Order was Prepaid — adjust Expenses once Shopee/Lazada refunds this cancelled item." if was_prepaid else ""
            msg_txt = f"Cancelled unreceived item '{ing_name}' on {pending_id}. Remaining items stay tracked.{refund_note}"
            return redirect(f"/portal/{username}/inventory?type={current_type}&msg={quote(msg_txt)}&alert_type=warning")

        if is_crew and action == 'reconcile_stock':
            return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Security Block: Physical inventory reconciliation is strictly reserved for Store Managers and Platform Owner Admins.')}")

        ingredients_df = client_db.read_tab('Ingredients')
        audit_ledger_df = client_db.read_tab('Inventory_Audit_Log')

        if audit_ledger_df is None or audit_ledger_df.empty:
            audit_ledger_df = pd.DataFrame(columns=['Audit_ID', 'Date', 'Ingredient_Name', 'Theoretical', 'Physical', 'Variance', 'Notes'])

        if not ingredients_df.empty:
            ingredients_df['Ingredient_ID'] = ingredients_df['Ingredient_ID'].astype(str)
            ingredients_df['Current_Stock'] = pd.to_numeric(ingredients_df['Current_Stock'], errors='coerce').fillna(0.0)
            if 'Brand' not in ingredients_df.columns:
                ingredients_df['Brand'] = ''

            # 1. PROCESS SUPPLY DELIVERIES (ARRIVED NOW OR IN-TRANSIT ONLINE ORDER)
            if action == 'receive_stock':
                ing_ids = request.form.getlist('ingredient_id[]')
                quantities = request.form.getlist('quantity[]')
                purchase_prices = request.form.getlist('purchase_price[]')
                pack_sizes = request.form.getlist('pack_size[]')
                discount_pcts = request.form.getlist('discount_pct[]')
                seller_notes = request.form.getlist('item_seller_note[]')

                supplier = _clean_text(request.form.get('supplier'), '')
                received_by = _clean_text(request.form.get('received_by'), '')
                delivery_notes = _clean_text(request.form.get('delivery_notes'), '')
                payment_method = _clean_text(request.form.get('payment_method'), 'Invoice/Terms') or 'Invoice/Terms'
                delivery_status = _clean_text(request.form.get('delivery_status'), 'RECEIVED').upper()
                if delivery_status not in ('RECEIVED', 'IN_TRANSIT'):
                    delivery_status = 'RECEIVED'
                expected_date = _clean_text(request.form.get('expected_date'), '')
                payment_timing = _clean_text(request.form.get('payment_timing'), 'PREPAID').upper()
                is_prepaid = 1 if payment_timing != 'COD' else 0

                shipping_fee = round(max(0.0, _safe_float(request.form.get('shipping_fee'), 0.0)), 2)
                transfer_fee = round(max(0.0, _safe_float(request.form.get('transfer_fee'), 0.0)), 2)

                if not supplier or not received_by:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Compliance Error: Supplier / Platform name and Staff identity are mandatory.')}")

                parsed_entries = []
                for idx_entry, (i_id, q_val, p_val) in enumerate(zip(ing_ids, quantities, purchase_prices)):
                    packs_received = _safe_float(q_val, 0.0)
                    if packs_received <= 0 or not str(i_id).strip():
                        continue
                    total_line_cost = max(0.0, _safe_float(p_val, 0.0))
                    disc_pct = 0.0
                    if idx_entry < len(discount_pcts) and str(discount_pcts[idx_entry]).strip():
                        disc_pct = max(0.0, min(100.0, _safe_float(discount_pcts[idx_entry], 0.0)))
                    pack_sz_val = _safe_float(pack_sizes[idx_entry], 0.0) if idx_entry < len(pack_sizes) else 0.0
                    s_note_val = _clean_text(seller_notes[idx_entry], '') if idx_entry < len(seller_notes) else ''

                    parsed_entries.append({
                        'ingredient_id': str(i_id).strip(),
                        'packs_received': packs_received,
                        'net_line_cost': total_line_cost,
                        'discount_pct': disc_pct,
                        'pack_size': pack_sz_val,
                        'line_seller_note': s_note_val,
                    })

                if not parsed_entries:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Please select at least one ingredient with a quantity greater than 0.')}")

                # BRANCH A: IN-TRANSIT ONLINE / PRE-ORDERED SHIPMENT
                if delivery_status == 'IN_TRANSIT':
                    staged_lines = []
                    staged_total_net = 0.0
                    staged_total_packs = 0.0
                    staged_summaries = []

                    for entry in parsed_entries:
                        idx = ingredients_df[ingredients_df['Ingredient_ID'] == entry['ingredient_id']].index
                        if idx.empty:
                            continue
                        row_idx = idx[0]
                        ing_name = _row_display_name(ingredients_df.loc[row_idx])
                        base_unit = str(ingredients_df.loc[row_idx, 'Unit'] if 'Unit' in ingredients_df.columns else 'pcs')
                        purchase_unit = str(ingredients_df.loc[row_idx, 'Purchase_Unit'] if 'Purchase_Unit' in ingredients_df.columns and pd.notna(ingredients_df.loc[row_idx, 'Purchase_Unit']) else 'pack')
                        default_pack_size = _safe_float(ingredients_df.loc[row_idx, 'Pack_Size'], 1.0) if 'Pack_Size' in ingredients_df.columns else 1.0
                        if default_pack_size <= 0:
                            default_pack_size = 1.0
                        pack_size = entry['pack_size'] if entry['pack_size'] > 0 else default_pack_size

                        packs_ord = entry['packs_received']
                        net_cost = round(entry['net_line_cost'], 2)
                        staged_total_net += net_cost
                        staged_total_packs += packs_ord

                        disp_qty = int(packs_ord) if packs_ord % 1 == 0 else packs_ord
                        s_tag = f" [{entry['line_seller_note']}]" if entry['line_seller_note'] else ""
                        staged_summaries.append(f"{disp_qty:,}x {purchase_unit} of {ing_name}{s_tag} (Net: PHP {net_cost:,.2f})")
                        staged_lines.append({
                            'ingredient_id': entry['ingredient_id'],
                            'ingredient_name': ing_name,
                            'base_unit': base_unit,
                            'purchase_unit': purchase_unit,
                            'pack_size': pack_size,
                            'default_pack_size': default_pack_size,
                            'ordered_packs': packs_ord,
                            'discount_pct': entry['discount_pct'],
                            'net_line_cost': net_cost,
                            'line_seller_note': entry['line_seller_note'],
                        })

                    if not staged_lines:
                        return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('No valid inventory items found for this in-transit order.')}")

                    staged_total_net = round(staged_total_net, 2)
                    expense_logged_flag = 1 if is_prepaid == 1 else 0

                    conn = sqlite3.connect(client_db_path, timeout=20.0)
                    try:
                        cursor = conn.cursor()
                        pending_id = _next_pending_delivery_id(cursor, date_str)
                        cursor.execute("""
                            INSERT INTO Pending_Deliveries (
                                Pending_ID, Order_Date, Expected_Date, Supplier, Ordered_By,
                                Payment_Method, Is_Prepaid, Expense_Logged, Delivery_Notes,
                                Total_Net_Cost, Shipping_Fee, Transfer_Fee, Status, Created_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'IN_TRANSIT', ?)
                        """, (
                            pending_id, date_str, expected_date, supplier, received_by,
                            payment_method, is_prepaid, expense_logged_flag, delivery_notes,
                            staged_total_net, shipping_fee, transfer_fee, now_ts
                        ))
                        for ln in staged_lines:
                            cursor.execute("""
                                INSERT INTO Pending_Delivery_Items (
                                    Pending_ID, Ingredient_ID, Ingredient_Name, Base_Unit, Purchase_Unit,
                                    Pack_Size, Default_Pack_Size, Ordered_Packs, Received_Packs,
                                    Discount_Pct, Net_Line_Cost, Line_Status, Line_Seller_Note
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 'IN_TRANSIT', ?)
                            """, (
                                pending_id, ln['ingredient_id'], ln['ingredient_name'], ln['base_unit'],
                                ln['purchase_unit'], ln['pack_size'], ln['default_pack_size'],
                                ln['ordered_packs'], ln['discount_pct'], ln['net_line_cost'],
                                ln['line_seller_note']
                            ))
                        conn.commit()
                    finally:
                        conn.close()

                    cost_price_col = 'Cost_Per_Unit' if 'Cost_Per_Unit' in ingredients_df.columns else 'Cost_Price'
                    if is_prepaid == 1:
                        _post_delivery_expenses(
                            client_db=client_db,
                            date_str=date_str,
                            supplier=supplier,
                            staff_name=received_by,
                            payment_method=payment_method,
                            delivery_notes=delivery_notes,
                            total_delivery_expense=staged_total_net,
                            shipping_fee=shipping_fee,
                            transfer_fee=transfer_fee,
                            item_summaries=staged_summaries,
                            cost_price_col=cost_price_col,
                            ref_prefix=f"Prepaid In-Transit {pending_id}"
                        )
                        total_outflow = round(staged_total_net + shipping_fee + transfer_fee, 2)
                        pay_note = f"Prepaid expense of PHP {total_outflow:,.2f} recorded today (will NOT double-count as parcels arrive)."
                    else:
                        pay_note = "COD / Pay-on-Arrival selected (PHP 0.00 expense logged today; each parcel's expense posts as it arrives)."

                    packs_disp = int(staged_total_packs) if staged_total_packs % 1 == 0 else round(staged_total_packs, 2)
                    feedback_msg = f"Logged In-Transit Order {pending_id} from {supplier} ({len(staged_lines)} item(s), {packs_disp:,} packs). Stock is untouched until arrival. {pay_note}"
                    alert_type = "info"
                    return redirect(f"/portal/{username}/inventory?type={current_type}&msg={quote(feedback_msg)}&alert_type={alert_type}")

                # BRANCH B: ARRIVED NOW
                meta_notes = f"Supplier: {supplier} (Rec'd by: {received_by}) | Pay-Method: {payment_method} | Notes: {delivery_notes}".strip(" | Notes: ")
                ingredients_df, audit_ledger_df, logged_count, total_packs_received, total_delivery_expense, item_summaries, cost_price_col = _apply_stock_intake_lines(
                    ingredients_df, audit_ledger_df, parsed_entries, date_str, meta_notes
                )

                if logged_count > 0:
                    client_db.save_tab('Ingredients', ingredients_df)
                    client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)

                    _post_delivery_expenses(
                        client_db=client_db,
                        date_str=date_str,
                        supplier=supplier,
                        staff_name=received_by,
                        payment_method=payment_method,
                        delivery_notes=delivery_notes,
                        total_delivery_expense=total_delivery_expense,
                        shipping_fee=shipping_fee,
                        transfer_fee=transfer_fee,
                        item_summaries=item_summaries,
                        cost_price_col=cost_price_col
                    )

                    extras = []
                    if shipping_fee > 0:
                        extras.append(f"Shipping Fee PHP {shipping_fee:,.2f}")
                    if transfer_fee > 0:
                        extras.append(f"Transfer Fee PHP {transfer_fee:,.2f}")
                    extra_str = ""
                    if extras:
                        total_outflow = round(total_delivery_expense + shipping_fee + transfer_fee, 2)
                        extra_str = f" Logged separately: {', '.join(extras)} (Total Outflow: PHP {total_outflow:,.2f})."

                    total_packs_disp = int(total_packs_received) if total_packs_received % 1 == 0 else round(total_packs_received, 2)
                    feedback_msg = f"Success: Processed delivery for {logged_count} line item(s) ({total_packs_disp:,} total packs/units) from supplier: {supplier}. Net invoice total of PHP {total_delivery_expense:,.2f} pushed to accounting.{extra_str}"
                    alert_type = "success"

            # 1B. TRUE PARTIAL OR FULL ARRIVAL CONFIRMATION FOR AN IN-TRANSIT / PARTIAL DELIVERY
            elif action == 'confirm_pending_delivery':
                pending_id = _clean_text(request.form.get('pending_id'), '')
                received_by = _clean_text(request.form.get('received_by'), session.get('staff_username', username)) or username
                recv_payment_method = _clean_text(request.form.get('payment_method'), '')
                recv_notes = _clean_text(request.form.get('arrival_notes'), '')
                recv_shipping_fee_raw = request.form.get('shipping_fee', None)
                recv_transfer_fee_raw = request.form.get('transfer_fee', None)

                item_row_ids = request.form.getlist('item_row_id[]')
                actual_qtys = request.form.getlist('actual_qty[]')
                actual_net_costs = request.form.getlist('actual_net_cost[]')
                cancel_row_ids = {int(_safe_float(x, 0)) for x in request.form.getlist('cancel_row_id[]') if int(_safe_float(x, 0)) > 0}

                if not pending_id:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Pending delivery ID is required.')}")

                conn = sqlite3.connect(client_db_path, timeout=20.0)
                conn.row_factory = sqlite3.Row
                try:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM Pending_Deliveries WHERE Pending_ID = ?", (pending_id,))
                    pd_row = cursor.fetchone()
                    if not pd_row:
                        err_txt = f"Pending delivery {pending_id} not found."
                        return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote(err_txt)}")
                    current_pd_status = str(pd_row['Status']).upper()
                    if current_pd_status not in ('IN_TRANSIT', 'PARTIAL'):
                        err_txt = f"Order {pending_id} was already marked {current_pd_status}."
                        return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote(err_txt)}")

                    cursor.execute("SELECT * FROM Pending_Delivery_Items WHERE Pending_ID = ? ORDER BY Item_Row_ID ASC", (pending_id,))
                    db_items = [dict(r) for r in cursor.fetchall()]
                finally:
                    conn.close()

                pd_dict = dict(pd_row)
                supplier = _clean_text(pd_dict.get('Supplier'), 'Supplier')
                orig_notes = _clean_text(pd_dict.get('Delivery_Notes'), '')
                payment_method = recv_payment_method or _clean_text(pd_dict.get('Payment_Method'), 'Cash')
                is_prepaid_order = (int(_safe_float(pd_dict.get('Is_Prepaid'), 0)) == 1) or (int(_safe_float(pd_dict.get('Expense_Logged'), 0)) == 1)

                # For COD parcels, shipping/transfer fees apply to THIS arriving parcel
                parcel_shipping_fee = round(max(0.0, _safe_float(recv_shipping_fee_raw, 0.0)), 2) if (not is_prepaid_order and recv_shipping_fee_raw is not None) else 0.0
                parcel_transfer_fee = round(max(0.0, _safe_float(recv_transfer_fee_raw, 0.0)), 2) if (not is_prepaid_order and recv_transfer_fee_raw is not None) else 0.0

                override_map = {}
                for rid_s, aq_s, ac_s in zip(item_row_ids, actual_qtys, actual_net_costs):
                    rid_int = int(_safe_float(rid_s, 0))
                    if rid_int > 0:
                        override_map[rid_int] = (
                            max(0.0, _safe_float(aq_s, 0.0)),
                            max(0.0, _safe_float(ac_s, 0.0))
                        )

                arrival_entries = []
                row_updates = {}
                cancelled_now_count = 0

                for d_item in db_items:
                    rid = int(d_item['Item_Row_ID'])
                    cur_l_status = _clean_text(d_item.get('Line_Status'), 'IN_TRANSIT').upper()
                    if cur_l_status in ('RECEIVED', 'CANCELLED'):
                        continue

                    ord_packs = _safe_float(d_item.get('Ordered_Packs'), 0.0)
                    prev_rec = max(0.0, _safe_float(d_item.get('Received_Packs'), 0.0))
                    rem_packs = max(0.0, ord_packs - prev_rec)

                    if rid in cancel_row_ids:
                        row_updates[rid] = (prev_rec, 'CANCELLED')
                        cancelled_now_count += 1
                        continue

                    if rid in override_map:
                        arriving_now, arriving_cost = override_map[rid]
                    else:
                        arriving_now, arriving_cost = 0.0, 0.0

                    if arriving_now > 1e-6:
                        new_rec = round(prev_rec + arriving_now, 4)
                        new_l_status = 'RECEIVED' if new_rec >= ord_packs - 1e-6 else 'PARTIAL'
                        row_updates[rid] = (new_rec, new_l_status)
                        arrival_entries.append({
                            'ingredient_id': str(d_item['Ingredient_ID']).strip(),
                            'packs_received': arriving_now,
                            'net_line_cost': arriving_cost,
                            'discount_pct': _safe_float(d_item.get('Discount_Pct'), 0.0),
                            'pack_size': _safe_float(d_item.get('Pack_Size'), 1.0),
                            'line_seller_note': _clean_text(d_item.get('Line_Seller_Note'), ''),
                        })

                if not arrival_entries and cancelled_now_count == 0:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error={quote('Check at least one item arriving now (qty > 0) or mark an out-of-stock item to cancel.')}")

                logged_count = 0
                total_packs_received = 0.0
                total_delivery_expense = 0.0
                item_summaries = []
                cost_price_col = 'Cost_Per_Unit'

                if arrival_entries:
                    combined_notes = " | ".join([n for n in [orig_notes, recv_notes] if n])
                    pay_tag = "Prepaid Online" if is_prepaid_order else f"COD ({payment_method})"
                    meta_notes = f"Arrived {pending_id} | Supplier: {supplier} (Rec'd by: {received_by}) | {pay_tag}" + (f" | Notes: {combined_notes}" if combined_notes else "")

                    ingredients_df, audit_ledger_df, logged_count, total_packs_received, total_delivery_expense, item_summaries, cost_price_col = _apply_stock_intake_lines(
                        ingredients_df, audit_ledger_df, arrival_entries, date_str, meta_notes
                    )
                    if logged_count > 0:
                        client_db.save_tab('Ingredients', ingredients_df)
                        client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)

                # Persist line-level Received_Packs & Line_Status, and compute whether parent order stays PARTIAL or closes as RECEIVED
                conn = sqlite3.connect(client_db_path, timeout=20.0)
                conn.row_factory = sqlite3.Row
                try:
                    cursor = conn.cursor()
                    for rid, (new_rec, new_l_status) in row_updates.items():
                        cursor.execute(
                            "UPDATE Pending_Delivery_Items SET Received_Packs = ?, Line_Status = ? WHERE Item_Row_ID = ?",
                            (new_rec, new_l_status, rid)
                        )

                    cursor.execute("SELECT * FROM Pending_Delivery_Items WHERE Pending_ID = ?", (pending_id,))
                    updated_lines = [dict(r) for r in cursor.fetchall()]
                    still_open = [ln for ln in updated_lines if str(ln.get('Line_Status', '')).upper() in ('IN_TRANSIT', 'PARTIAL')]
                    any_received_ever = any(_safe_float(ln.get('Received_Packs'), 0.0) > 1e-6 for ln in updated_lines)

                    if not still_open:
                        new_parent_status = 'RECEIVED' if any_received_ever else 'CANCELLED'
                        new_expense_logged = 1 if (is_prepaid_order or new_parent_status == 'RECEIVED') else 0
                    else:
                        new_parent_status = 'PARTIAL'
                        new_expense_logged = 1 if is_prepaid_order else 0

                    cursor.execute("""
                        UPDATE Pending_Deliveries
                        SET Status = ?, Received_At = ?, Received_By = ?, Payment_Method = ?, Expense_Logged = ?
                        WHERE Pending_ID = ?
                    """, (new_parent_status, now_ts, received_by, payment_method, new_expense_logged, pending_id))
                    conn.commit()
                    remaining_open_count = len(still_open)
                finally:
                    conn.close()

                # Post COD expense ONLY for this arriving parcel (Prepaid already expensed at checkout — zero double-counting)
                exp_note = ""
                if logged_count > 0:
                    if not is_prepaid_order:
                        combined_notes = " | ".join([n for n in [orig_notes, recv_notes] if n])
                        _post_delivery_expenses(
                            client_db=client_db,
                            date_str=date_str,
                            supplier=supplier,
                            staff_name=received_by,
                            payment_method=payment_method,
                            delivery_notes=combined_notes,
                            total_delivery_expense=total_delivery_expense,
                            shipping_fee=parcel_shipping_fee,
                            transfer_fee=parcel_transfer_fee,
                            item_summaries=item_summaries,
                            cost_price_col=cost_price_col,
                            ref_prefix=f"Arrived Parcel {pending_id}"
                        )
                        total_outflow = round(total_delivery_expense + parcel_shipping_fee + parcel_transfer_fee, 2)
                        exp_note = f" COD parcel expense of PHP {total_outflow:,.2f} posted to accounting."
                    else:
                        exp_note = " Prepaid expense was already logged at checkout (no duplicate expense added)."

                total_packs_disp = int(total_packs_received) if total_packs_received % 1 == 0 else round(total_packs_received, 2)
                cancel_part = f" Cancelled {cancelled_now_count} unavailable item(s)." if cancelled_now_count > 0 else ""

                if new_parent_status == 'PARTIAL':
                    feedback_msg = f"Partial Parcel Received ({pending_id}): Added {logged_count} line(s) ({total_packs_disp:,} packs) from {supplier} to stock & WAC.{cancel_part} {remaining_open_count} item(s) remain in transit.{exp_note}"
                    alert_type = "info"
                elif new_parent_status == 'RECEIVED':
                    feedback_msg = f"Order Complete ({pending_id}): Added {logged_count} line(s) ({total_packs_disp:,} packs) from {supplier} to base stock & WAC.{cancel_part} All items settled.{exp_note}"
                    alert_type = "success"
                else:
                    feedback_msg = f"Order {pending_id} closed as Cancelled.{cancel_part}"
                    alert_type = "warning"

            # 2. DUAL-INPUT PROPORTIONAL YIELD KITCHEN PREP ENGINE
            elif action == 'log_production_prep':
                prep_ing_id = request.form.get('prep_ingredient_id')
                prepped_by = request.form.get('prepped_by', '').strip()
                actual_produced_str = request.form.get('actual_yield_produced', '').strip()
                prep_batches_str = request.form.get('prep_quantity', '').strip()

                if not prep_ing_id or not prepped_by:
                    return redirect(f"/portal/{username}/inventory?type=PREPPED&error=Production Error: Target portion item and cook identity are mandatory.")

                prep_recipes_df = client_db.read_tab('Prep_Recipes')
                formula_df = prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'] == str(prep_ing_id)] if prep_recipes_df is not None and not prep_recipes_df.empty else pd.DataFrame()

                if formula_df.empty:
                    return redirect(f"/portal/{username}/inventory?type=PREPPED&error=Configuration Error: No recipe formula found for this item. Build its sub-recipe blueprint first.")

                standard_yield = 0.0
                if 'Batch_Yield' in formula_df.columns and pd.notna(formula_df['Batch_Yield'].iloc[0]) and float(formula_df['Batch_Yield'].iloc[0] or 0) > 0:
                    standard_yield = float(formula_df['Batch_Yield'].iloc[0])
                else:
                    standard_yield = pd.to_numeric(formula_df['Quantity_Required'], errors='coerce').fillna(0.0).sum()
                    if standard_yield <= 0:
                        standard_yield = 1.0

                total_yield_produced = 0.0
                prep_batches = 0.0

                try:
                    actual_val = float(actual_produced_str) if actual_produced_str else 0.0
                except ValueError:
                    actual_val = 0.0

                try:
                    batches_val = float(prep_batches_str) if prep_batches_str else 0.0
                except ValueError:
                    batches_val = 0.0

                if actual_val > 0:
                    total_yield_produced = actual_val
                    prep_batches = actual_val / standard_yield if standard_yield > 0 else 1.0
                elif batches_val > 0:
                    prep_batches = batches_val
                    total_yield_produced = batches_val * standard_yield
                else:
                    return redirect(f"/portal/{username}/inventory?type=PREPPED&error=Input Error: Provide either actual yield produced or number of batches.")

                insufficient_stocks = []
                for _, row in formula_df.iterrows():
                    raw_id = str(row['Raw_Ingredient_ID'])
                    req_qty = float(pd.to_numeric(row['Quantity_Required'], errors='coerce') or 0.0)
                    total_needed = req_qty * prep_batches

                    raw_idx = ingredients_df[ingredients_df['Ingredient_ID'] == raw_id].index
                    if not raw_idx.empty:
                        avail = float(ingredients_df.loc[raw_idx[0], 'Current_Stock'])
                        unit_str = str(ingredients_df.loc[raw_idx[0], 'Unit'] if 'Unit' in ingredients_df.columns else '')
                        if avail < total_needed:
                            r_name = _row_display_name(ingredients_df.loc[raw_idx[0]])
                            insufficient_stocks.append(f"{r_name} (Need: {total_needed:,.2f} {unit_str}, Available: {avail:,.2f} {unit_str})")
                    else:
                        insufficient_stocks.append(f"Raw Component ID {raw_id} missing from register.")

                if insufficient_stocks:
                    error_details = "; ".join(insufficient_stocks)
                    return redirect(f"/portal/{username}/inventory?type=PREPPED&error={quote('Shortage Warning: Cannot complete prep run. Deficits: ' + error_details)}")

                target_idx = ingredients_df[ingredients_df['Ingredient_ID'] == str(prep_ing_id)].index
                target_name = _row_display_name(ingredients_df.loc[target_idx[0]]) if not target_idx.empty else "Prepped Item"
                target_unit = ingredients_df.loc[target_idx[0], 'Unit'] if not target_idx.empty and 'Unit' in ingredients_df.columns else "units"

                logged_count = 0
                batch_id = f"PRP{datetime.now().strftime('%H%M%S')}"
                meta_notes = f"Prepped by {prepped_by}"

                for _, row in formula_df.iterrows():
                    raw_id = str(row['Raw_Ingredient_ID'])
                    req_qty = float(pd.to_numeric(row['Quantity_Required'], errors='coerce') or 0.0)
                    total_deducted = req_qty * prep_batches

                    raw_idx = ingredients_df[ingredients_df['Ingredient_ID'] == raw_id].index
                    current_raw_stock = float(ingredients_df.loc[raw_idx[0], 'Current_Stock'])
                    raw_unit = str(ingredients_df.loc[raw_idx[0], 'Unit'] if 'Unit' in ingredients_df.columns else '')
                    ingredients_df.loc[raw_idx[0], 'Current_Stock'] = current_raw_stock - total_deducted

                    raw_log_row = {
                        'Audit_ID': batch_id,
                        'Date': date_str,
                        'Ingredient_Name': _row_display_name(ingredients_df.loc[raw_idx[0]]),
                        'Theoretical': current_raw_stock,
                        'Physical': current_raw_stock - total_deducted,
                        'Variance': -total_deducted,
                        'Notes': f"Consumed {total_deducted:,.2f} {raw_unit} to produce {total_yield_produced:,.2f} {target_unit} ({prep_batches:.3f} batch eq.) of {target_name} | {meta_notes}"
                    }
                    audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([raw_log_row])], ignore_index=True)
                    logged_count += 1

                current_prep_stock = float(ingredients_df.loc[target_idx[0], 'Current_Stock'])
                ingredients_df.loc[target_idx[0], 'Current_Stock'] = current_prep_stock + total_yield_produced

                prep_credit_row = {
                    'Audit_ID': batch_id,
                    'Date': date_str,
                    'Ingredient_Name': target_name,
                    'Theoretical': current_prep_stock,
                    'Physical': current_prep_stock + total_yield_produced,
                    'Variance': total_yield_produced,
                    'Notes': f"Yielded output +{total_yield_produced:,.2f} {target_unit} ({prep_batches:.3f} batch eq.) | {meta_notes}"
                }
                audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([prep_credit_row])], ignore_index=True)
                logged_count += 1

                if logged_count > 0:
                    client_db.save_tab('Ingredients', ingredients_df)
                    client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)
                    feedback_msg = f"Kitchen Prep Logged: Successfully produced {total_yield_produced:,.2f} {target_unit} of {target_name} ({prep_batches:.3f} batch equivalent)."
                    alert_type = "success"

            # 3. PROCESS BIFURCATED SPOILAGE DISCARD ENGINE
            elif action == 'log_waste':
                waste_target = request.form.get('waste_target_type')
                wasted_by = request.form.get('wasted_by', '').strip()
                waste_reason = request.form.get('waste_reason', '').strip()
                additional_notes = request.form.get('operational_note', '').strip()

                if not wasted_by or not waste_reason:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error=Security Policy: Personnel identity and main Waste Reason are mandatory fields.")

                meta_notes = f"Reason: {waste_reason} (Logged by: {wasted_by}) | Notes: {additional_notes}".strip(" | Notes: ")
                logged_count = 0

                if waste_target == 'ingredients':
                    ing_ids = request.form.getlist('ingredient_id[]')
                    quantities = request.form.getlist('quantity[]')

                    for i_id, q_val in zip(ing_ids, quantities):
                        if not q_val or float(q_val or 0) <= 0: continue
                        qty = float(q_val)

                        idx = ingredients_df[ingredients_df['Ingredient_ID'] == str(i_id)].index
                        if not idx.empty:
                            current_amt = float(ingredients_df.loc[idx[0], 'Current_Stock'])
                            unit_label = ingredients_df.loc[idx[0], 'Unit'] if 'Unit' in ingredients_df.columns else ''
                            new_amt = max(0.0, current_amt - qty)
                            ingredients_df.loc[idx[0], 'Current_Stock'] = new_amt

                            new_row = {
                                'Audit_ID': f"WST{datetime.now().strftime('%M%S')}{logged_count}",
                                'Date': date_str,
                                'Ingredient_Name': _row_display_name(ingredients_df.loc[idx[0]]),
                                'Theoretical': current_amt,
                                'Physical': new_amt,
                                'Variance': -qty,
                                'Notes': f"Direct Loss: {qty:g} {unit_label} | {meta_notes}"
                            }
                            audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_row])], ignore_index=True)
                            logged_count += 1

                elif waste_target == 'prepped':
                    prep_ids = request.form.getlist('prepped_id[]')
                    prep_quantities = request.form.getlist('prepped_quantity[]')

                    for i_id, q_val in zip(prep_ids, prep_quantities):
                        if not q_val or float(q_val or 0) <= 0:
                            continue
                        qty = float(q_val)

                        idx = ingredients_df[ingredients_df['Ingredient_ID'] == str(i_id)].index
                        if not idx.empty:
                            current_amt = float(ingredients_df.loc[idx[0], 'Current_Stock'])
                            unit_label = ingredients_df.loc[idx[0], 'Unit'] if 'Unit' in ingredients_df.columns else ''
                            new_amt = max(0.0, current_amt - qty)
                            ingredients_df.loc[idx[0], 'Current_Stock'] = new_amt

                            new_row = {
                                'Audit_ID': f"WST{datetime.now().strftime('%M%S')}{logged_count}",
                                'Date': date_str,
                                'Ingredient_Name': _row_display_name(ingredients_df.loc[idx[0]]),
                                'Theoretical': current_amt,
                                'Physical': new_amt,
                                'Variance': -qty,
                                'Notes': f"Prepped Loss: {qty:g} {unit_label} | {meta_notes}"
                            }
                            audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_row])], ignore_index=True)
                            logged_count += 1

                elif waste_target == 'products':
                    prod_ids = request.form.getlist('product_id[]')
                    prod_quantities = request.form.getlist('product_quantity[]')
                    products_df = client_db.get_all_products()

                    for p_id, p_qty_str in zip(prod_ids, prod_quantities):
                        if not p_qty_str or float(p_qty_str or 0) <= 0: continue
                        p_qty = float(p_qty_str)

                        recipe_df = client_db.get_product_recipes(p_id)
                        p_name = p_id
                        if products_df is not None and not products_df.empty:
                            p_match = products_df[products_df['Product_ID'] == p_id]
                            if not p_match.empty:
                                p_name = p_match['Product_Name'].values[0]

                        if recipe_df is not None and not recipe_df.empty:
                            batch_id = f"PRD{datetime.now().strftime('%H%M%S')}_{p_id}"

                            for _, rec_row in recipe_df.iterrows():
                                ing_id = str(rec_row['Ingredient_ID'])
                                req_qty = float(rec_row['Quantity_Required'] or 0)
                                total_wasted_ing = req_qty * p_qty

                                idx = ingredients_df[ingredients_df['Ingredient_ID'] == ing_id].index
                                if not idx.empty:
                                    current_amt = float(ingredients_df.loc[idx[0], 'Current_Stock'])
                                    new_amt = max(0.0, current_amt - total_wasted_ing)
                                    ingredients_df.loc[idx[0], 'Current_Stock'] = new_amt

                                    new_row = {
                                        'Audit_ID': batch_id,
                                        'Date': date_str,
                                        'Ingredient_Name': _row_display_name(ingredients_df.loc[idx[0]]),
                                        'Theoretical': current_amt,
                                        'Physical': new_amt,
                                        'Variance': -total_wasted_ing,
                                        'Notes': f"Product Waste: {p_qty:g}x {p_name} | {meta_notes}"
                                    }
                                    audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_row])], ignore_index=True)
                                    logged_count += 1

                if logged_count > 0:
                    client_db.save_tab('Ingredients', ingredients_df)
                    client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)
                    feedback_msg = "Waste Log Complete: Deducted stock components successfully."
                    alert_type = "warning"

            # 4. PROCESS PHYSICAL RECONCILIATION AUDITS
            elif action == 'reconcile_stock':
                ing_ids = request.form.getlist('ingredient_id[]')
                quantities = request.form.getlist('quantity[]')
                variance_reasons = request.form.getlist('variance_reason[]')
                reconcile_by = request.form.get('reconcile_by', '').strip()
                reconcile_reason = request.form.get('reconcile_reason', '').strip()

                if not reconcile_by or not reconcile_reason:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error=Compliance Error: Auditor identity and Verification Scope are required fields.")

                meta_notes = f"Physical Count by {reconcile_by} ({reconcile_reason})"
                logged_count = 0
                total_variance_value = 0.0

                for i_id, q_val, v_reason in zip(ing_ids, quantities, variance_reasons):
                    if not q_val or q_val.strip() == "":
                        continue
                    physical_count = float(q_val)

                    idx = ingredients_df[ingredients_df['Ingredient_ID'] == str(i_id)].index
                    if not idx.empty:
                        ing_name = _row_display_name(ingredients_df.loc[idx[0]])
                        theoretical_count = float(ingredients_df.loc[idx[0], 'Current_Stock'])
                        base_unit = str(ingredients_df.loc[idx[0], 'Unit'] if 'Unit' in ingredients_df.columns else '')
                        cost_per_unit = float(ingredients_df.loc[idx[0], 'Cost_Per_Unit'] if 'Cost_Per_Unit' in ingredients_df.columns else 0.0)

                        variance = physical_count - theoretical_count
                        line_variance_cost = variance * cost_per_unit
                        total_variance_value += line_variance_cost

                        item_notes = f"{meta_notes} | Net Value: PHP {line_variance_cost:+,.2f} ({variance:+,.2f} {base_unit})"
                        if abs(variance) > 0.001:
                            justification = v_reason.strip() if v_reason.strip() else "Routine reconciliation variance."
                            item_notes += f" | Variance Reason: {justification}"

                        ingredients_df.loc[idx[0], 'Current_Stock'] = physical_count

                        new_audit_row = {
                            'Audit_ID': f"AUD{datetime.now().strftime('%M%S')}{logged_count}",
                            'Date': date_str,
                            'Ingredient_Name': ing_name,
                            'Theoretical': theoretical_count,
                            'Physical': physical_count,
                            'Variance': variance,
                            'Notes': item_notes
                        }
                        audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_audit_row])], ignore_index=True)
                        logged_count += 1

                if logged_count > 0:
                    client_db.save_tab('Ingredients', ingredients_df)
                    client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)
                    feedback_msg = f"Inventory Reconciled: Successfully updated {logged_count} items. Total net financial discrepancy: PHP {total_variance_value:+,.2f}."
                    alert_type = "info" if abs(total_variance_value) < 100.0 else "warning"

            client_db.update_all_product_costs()
            msg_encoded = quote(str(feedback_msg)) if feedback_msg else ''
            return redirect(f"/portal/{username}/inventory?type={current_type}&msg={msg_encoded}&alert_type={quote(str(alert_type))}")

    # ===== GET METHOD =====
    inventory_df = client_db.get_inventory_status()
    products_df = client_db.get_all_products()
    station_map = get_inventory_station_map(client_db_path)
    pending_deliveries, incoming_by_ing_id = _load_in_transit_deliveries(client_db_path)

    search_query = request.args.get('search', '').lower().strip()
    category_filter = request.args.get('category', 'All')
    station_filter = request.args.get('station', 'all').lower().strip()
    if station_filter not in ('all', 'bar', 'kitchen', 'outside', 'unassigned'):
        station_filter = 'all'
    filter_date = request.args.get('filter_date', '').strip()

    categories = []
    inventory_list = []
    products_list = []
    station_counts = {'all': 0, 'bar': 0, 'kitchen': 0, 'outside': 0, 'unassigned': 0}

    if not inventory_df.empty:
        if 'Ingredient_Type' not in inventory_df.columns:
            inventory_df['Ingredient_Type'] = 'RAW'
        if 'Brand' not in inventory_df.columns:
            inventory_df['Brand'] = ''
        inventory_df['Brand'] = inventory_df['Brand'].apply(_clean_brand)
        inventory_df['Display_Name'] = [
            format_ingredient_display_name(n, b)
            for n, b in zip(inventory_df['Ingredient_Name'], inventory_df['Brand'])
        ]

        filter_ing_type = 'RAW' if current_type in ('LOW_STOCK', 'FORECAST') else current_type
        inventory_df = inventory_df[inventory_df['Ingredient_Type'] == filter_ing_type]

        if 'Category' in inventory_df.columns:
            categories = sorted([c for c in inventory_df['Category'].dropna().unique() if str(c).strip()])
        if search_query:
            inventory_df = inventory_df[
                inventory_df['Ingredient_Name'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Brand'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Display_Name'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Ingredient_ID'].astype(str).str.lower().str.contains(search_query, regex=False)
            ]
        # Compute live station counts across all items of this tab before station filtering
        station_counts['all'] = int(len(inventory_df))
        for raw_iid in inventory_df['Ingredient_ID'].astype(str):
            assigned_locs = station_map.get(raw_iid.strip(), [])
            if not assigned_locs:
                station_counts['unassigned'] += 1
            else:
                if 'bar' in assigned_locs:
                    station_counts['bar'] += 1
                if 'kitchen' in assigned_locs:
                    station_counts['kitchen'] += 1
                if 'outside' in assigned_locs:
                    station_counts['outside'] += 1

        if category_filter != 'All':
            inventory_df = inventory_df[inventory_df['Category'] == category_filter]
        if station_filter == 'unassigned':
            inventory_df = inventory_df[
                inventory_df['Ingredient_ID'].astype(str).apply(lambda x: len(station_map.get(x.strip(), [])) == 0)
            ]
        elif station_filter in ('bar', 'kitchen', 'outside'):
            inventory_df = inventory_df[
                inventory_df['Ingredient_ID'].astype(str).apply(lambda x: station_filter in station_map.get(x.strip(), []))
            ]

        inventory_df = inventory_df.sort_values(by=['Ingredient_Name', 'Brand'], ascending=[True, True], na_position='last')
        inventory_list = inventory_df.to_dict(orient='records')
        # Fetch extra floor-counting columns (Count_Unit, Count_Unit_Size, Last_Sealed_Qty, Last_Open_Base, Par_Target) via SQLite
        extra_meta_map = {}
        conn_em = sqlite3.connect(client_db_path, timeout=20.0)
        try:
            cur_em = conn_em.cursor()
            cur_em.execute("""
                SELECT Ingredient_ID,
                       COALESCE(Count_Unit, ''),
                       COALESCE(Count_Unit_Size, 0.0),
                       COALESCE(Last_Sealed_Qty, -1.0),
                       COALESCE(Last_Open_Base, 0.0),
                       COALESCE(Par_Target, 0.0),
                       COALESCE(Open_Count_Mode, 'none')
                FROM Ingredients
            """)
            for eid, cu, cus, lsq, lob, pt, ocm in cur_em.fetchall():
                extra_meta_map[str(eid).strip()] = {
                    'Count_Unit': _clean_text(cu, ''),
                    'Count_Unit_Size': _safe_float(cus, 0.0),
                    'Last_Sealed_Qty': _safe_float(lsq, -1.0),
                    'Last_Open_Base': _safe_float(lob, 0.0),
                    'Par_Target': _safe_float(pt, 0.0),
                    'Open_Count_Mode': _clean_text(ocm, 'none').lower(),
                }
        finally:
            conn_em.close()

        for item in inventory_list:
            iid_str = str(item.get('Ingredient_ID', '')).strip()
            item['Raw_Ingredient_Name'] = item.get('Ingredient_Name', '')
            item['Ingredient_Name'] = item.get('Display_Name') or format_ingredient_display_name(item.get('Raw_Ingredient_Name', ''), item.get('Brand', ''))
            item['Incoming_Stock'] = incoming_by_ing_id.get(iid_str, 0.0)
            em = extra_meta_map.get(iid_str, {})
            item.update(em)
            split_info = _compute_sealed_open_split(item)
            item.update(split_info)
            assigned_st = station_map.get(iid_str, [])
            item['stations'] = assigned_st if isinstance(assigned_st, list) else []
            item['stations_csv'] = ','.join(item['stations'])

    if products_df is not None and not products_df.empty:
        products_list = products_df.to_dict(orient='records')

    full_ingredients_pool = client_db.read_tab('Ingredients')
    prep_recipes_df = client_db.read_tab('Prep_Recipes')
    prepped_dropdown_options = []
    all_raw_ingredients = []
    all_station_items = []

    if not full_ingredients_pool.empty:
        if 'Brand' not in full_ingredients_pool.columns:
            full_ingredients_pool['Brand'] = ''
        full_ingredients_pool['Brand'] = full_ingredients_pool['Brand'].apply(_clean_brand)
        full_ingredients_pool['Display_Name'] = [
            format_ingredient_display_name(n, b)
            for n, b in zip(full_ingredients_pool['Ingredient_Name'], full_ingredients_pool['Brand'])
        ]

        pool_sorted = full_ingredients_pool.sort_values(by=['Category', 'Ingredient_Name', 'Brand'], na_position='last')
        for _, row_i in pool_sorted.iterrows():
            iid = str(row_i['Ingredient_ID'])
            all_station_items.append({
                'Ingredient_ID': iid,
                'Ingredient_Name': str(row_i['Display_Name']),
                'Brand': str(row_i['Brand']),
                'Category': str(row_i.get('Category', 'General') or 'General').strip(),
                'Unit': str(row_i.get('Unit', 'pcs') or 'pcs').strip(),
                'Ingredient_Type': str(row_i.get('Ingredient_Type', 'RAW') or 'RAW').strip().upper(),
                'stations': station_map.get(iid, [])
            })

        raw_rows = full_ingredients_pool[full_ingredients_pool['Ingredient_Type'] != 'PREPPED'].sort_values(
            by=['Ingredient_Name', 'Brand'], na_position='last'
        )
        all_raw_ingredients = raw_rows.to_dict(orient='records')
        for r_item in all_raw_ingredients:
            r_item['Raw_Ingredient_Name'] = r_item.get('Ingredient_Name', '')
            r_item['Ingredient_Name'] = r_item.get('Display_Name') or format_ingredient_display_name(r_item.get('Raw_Ingredient_Name', ''), r_item.get('Brand', ''))

        prepped_rows = full_ingredients_pool[full_ingredients_pool['Ingredient_Type'] == 'PREPPED'].sort_values(
            by=['Ingredient_Name', 'Brand'], na_position='last'
        )
        for _, p_row in prepped_rows.iterrows():
            p_id = str(p_row['Ingredient_ID'])
            p_name = str(p_row['Display_Name'])
            p_unit = str(p_row.get('Unit', 'g'))
            p_yield = 1.0
            p_components = []

            if prep_recipes_df is not None and not prep_recipes_df.empty:
                f_df = prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'] == p_id]
                if not f_df.empty:
                    if 'Batch_Yield' in f_df.columns and pd.notna(f_df['Batch_Yield'].iloc[0]) and float(f_df['Batch_Yield'].iloc[0] or 0) > 0:
                        p_yield = float(f_df['Batch_Yield'].iloc[0])
                    else:
                        p_yield = pd.to_numeric(f_df['Quantity_Required'], errors='coerce').fillna(0.0).sum()
                        if p_yield <= 0:
                            p_yield = 1.0

                    for _, comp in f_df.iterrows():
                        raw_id = str(comp['Raw_Ingredient_ID'])
                        raw_match = full_ingredients_pool[full_ingredients_pool['Ingredient_ID'] == raw_id]
                        c_name = str(raw_match['Display_Name'].values[0]) if not raw_match.empty else raw_id
                        c_stock = float(raw_match['Current_Stock'].values[0]) if not raw_match.empty else 0.0
                        c_unit = str(raw_match['Unit'].values[0]) if not raw_match.empty and 'Unit' in raw_match.columns else str(comp.get('Unit', ''))

                        p_components.append({
                            'raw_id': raw_id,
                            'name': c_name,
                            'qty_per_batch': float(comp.get('Quantity_Required', 0.0) or 0.0),
                            'unit': c_unit,
                            'current_stock': c_stock
                        })

            prepped_dropdown_options.append({
                'Ingredient_ID': p_id,
                'Ingredient_Name': p_name,
                'Unit': p_unit,
                'Batch_Yield': p_yield,
                'has_formula': len(p_components) > 0,
                'components': p_components
            })

    yield_map = {opt['Ingredient_ID']: opt['Batch_Yield'] for opt in prepped_dropdown_options}
    for it in inventory_list:
        it['Batch_Yield'] = yield_map.get(str(it['Ingredient_ID']), 1.0)

    audit_df = client_db.read_tab('Inventory_Audit_Log')
    delivery_history_list = []
    waste_history_list = []
    production_history_list = []

    if audit_df is not None and not audit_df.empty:
        audit_df = audit_df.sort_index(ascending=False)
        if filter_date:
            audit_df = audit_df[audit_df['Date'] == filter_date]

        processed_prd_batches = {}
        processed_prp_batches = {}

        for _, row in audit_df.iterrows():
            a_id = str(row['Audit_ID'])
            date_val = str(row['Date'])
            ing_name = str(row['Ingredient_Name'])
            variance = float(row['Variance'] or 0.0)
            notes = str(row['Notes'] or '')

            if a_id.startswith('RCV') or a_id.startswith('AUD'):
                delivery_history_list.append({
                    'Audit_ID': a_id, 'Date': date_val, 'Ingredient_Name': ing_name, 'Variance': variance, 'Notes': notes
                })
            elif a_id.startswith('WST'):
                waste_history_list.append({
                    'is_product': False, 'Audit_ID': a_id, 'Date': date_val, 'Ingredient_Name': ing_name, 'Variance': variance, 'Notes': notes
                })
            elif a_id.startswith('PRD'):
                title_header = "Wasted Product"
                if "Product Waste:" in notes:
                    title_header = notes.split('|')[0].replace("Product Waste:", "").strip()
                group_composite_key = f"{date_val}_{title_header}"
                if group_composite_key not in processed_prd_batches:
                    clean_notes = notes.split('|')[-1].strip() if '|' in notes else notes
                    group_shell = {
                        'is_product': True, 'Audit_ID': a_id, 'Date': date_val, 'Title': title_header, 'Notes': clean_notes, 'components': []
                    }
                    processed_prd_batches[group_composite_key] = group_shell
                    waste_history_list.append(group_shell)
                processed_prd_batches[group_composite_key]['components'].append({
                    'name': ing_name, 'variance': variance
                })
            elif a_id.startswith('PRP'):
                group_key = f"{date_val}_{a_id}"
                if group_key not in processed_prp_batches:
                    group_shell = {
                        'Audit_ID': a_id, 'Date': date_val, 'Notes': notes.split('|')[-1].strip() if '|' in notes else notes, 'Lines': []
                    }
                    processed_prp_batches[group_key] = group_shell
                    production_history_list.append(group_shell)
                processed_prp_batches[group_key]['Lines'].append({
                    'name': ing_name, 'variance': variance
                })

    employee_drinks_history = []
    conn_ed = sqlite3.connect(client_db_path, timeout=20.0)
    conn_ed.row_factory = sqlite3.Row
    try:
        cur_ed = conn_ed.cursor()
        if filter_date:
            cur_ed.execute(
                "SELECT * FROM Employee_Drinks_Log WHERE Drink_Date = ? ORDER BY Submitted_At DESC LIMIT 80",
                (filter_date,)
            )
        else:
            cur_ed.execute(
                "SELECT * FROM Employee_Drinks_Log ORDER BY Submitted_At DESC LIMIT 60"
            )
        employee_drinks_history = [dict(r) for r in cur_ed.fetchall()]
    finally:
        conn_ed.close()

    pending_deliveries_json = json.dumps(pending_deliveries, default=str).replace('</', '<\\/')

    station_tokens = get_station_count_tokens(client_db_path)
    base_host = request.host_url.rstrip('/')
    station_links = []
    for st_key in ('bar', 'kitchen', 'outside'):
        st_count = sum(1 for it in all_station_items if st_key in it.get('stations', []))
        station_links.append({
            'key': st_key,
            'label': STATION_LABELS[st_key],
            'token': station_tokens[st_key],
            'url': f"{base_host}/count/{username}/{st_key}/{station_tokens[st_key]}",
            'item_count': st_count,
        })

    reorder_data = _build_low_stock_reorder_data(client_db_path, station_map, incoming_by_ing_id)

    fc_days = int(_safe_float(request.args.get('days', 30), 30))
    fc_lead = _safe_float(request.args.get('lead_days', 2.0), 2.0)
    fc_cover = _safe_float(request.args.get('cover_days', 5.0), 5.0)
    fc_safety = _safe_float(request.args.get('safety_pct', 25.0), 25.0)
    fc_selected_item = _clean_text(request.args.get('trend_item'), '')
    forecast_data = _build_forecast_and_trends_data(
        client_db_path, station_map, incoming_by_ing_id,
        days=fc_days, lead_days=fc_lead, cover_days=fc_cover, safety_pct=fc_safety
    )
    forecast_chart_json = json.dumps(forecast_data['chart_payload'], default=str).replace('</', '<\\/')

    return render_template(
        'inventory.html',
        username=username,
        is_owner=is_owner,
        is_manager=is_manager,
        is_crew=is_crew,
        active_role=active_role,
        inventory_status=inventory_list,
        all_products=products_list,
        all_raw_ingredients=all_raw_ingredients,
        all_station_items=all_station_items,
        categories=categories,
        delivery_history=delivery_history_list,
        waste_history=waste_history_list,
        production_history=production_history_list,
        employee_drinks_history=employee_drinks_history,
        pending_deliveries=pending_deliveries,
        pending_deliveries_json=pending_deliveries_json,
        prepped_options=prepped_dropdown_options,
        prepped_options_json=json.dumps(prepped_dropdown_options).replace('</', '<\\/'),
        current_type=current_type,
        msg=request.args.get('msg', feedback_msg),
        alert_type=request.args.get('alert_type', alert_type),
        current_search=search_query,
        current_category=category_filter,
        current_station=station_filter,
        station_counts=station_counts,
        current_filter_date=filter_date,
        store_settings=store_settings,
        station_links=station_links,
        reorder_data=reorder_data,
        low_stock_count=reorder_data['summary']['total_low_now'],
        low_stock_need_order_count=reorder_data['summary']['total_need_order'],
        forecast_data=forecast_data,
        forecast_chart_json=forecast_chart_json,
        forecast_selected_item=fc_selected_item
    )


@inventory_bp.route('/portal/<username>/inventory/print-forms', methods=['GET', 'POST'])
def print_inventory_forms(username):
    """Generates printable Inventory Count Sheets, Station-Filtered Stock Order Forms (PO), Stock Receiving Forms & Daily Wastage Logs."""
    username = username.lower().strip()
    if session.get('logged_in_user') != username and not session.get('is_admin'):
        return redirect('/login')

    client_db_path = f"data/client_{username}.db"
    client_db = InventoryDB(client_db_path)
    store_settings = get_store_settings(client_db_path, username)
    brand_name = str(store_settings.get('receipt_header_name', username.upper())).strip().upper()

    src = request.form if request.method == 'POST' else request.args
    form_type = src.get('form_type', 'inventory_sheet').lower().strip()
    station_filter = src.get('station', 'bar').lower().strip()
    prefill_beg = (src.get('prefill_beg', 'no').lower().strip() == 'yes')
    include_wastage = (src.get('include_wastage', 'no').lower().strip() == 'yes')
    blank_date = (src.get('blank_date', 'yes').lower().strip() == 'yes')
    include_prepped = (src.get('include_prepped', 'no').lower().strip() == 'yes')
    shift_label = src.get('shift_label', 'Full Day / AM-PM').strip() or 'Full Day'

    station_map = get_inventory_station_map(client_db_path)
    ingredients_df = client_db.read_tab('Ingredients')
    if ingredients_df is not None and not ingredients_df.empty:
        if 'Brand' not in ingredients_df.columns:
            ingredients_df['Brand'] = ''
        ingredients_df['Brand'] = ingredients_df['Brand'].apply(_clean_brand)

    station_titles = {
        'bar': 'BAR STATION INVENTORY COUNT SHEET',
        'kitchen': 'KITCHEN STATION INVENTORY COUNT SHEET',
        'outside': 'OUTSIDE STOCK / STOCKROOM COUNT SHEET'
    }

    target_stations = ['bar', 'kitchen', 'outside'] if station_filter == 'all' else [station_filter]
    sheets = []

    if form_type in ['inventory_sheet', 'both']:
        for st_key in target_stations:
            grouped_items = {}
            raw_grouped = {}
            prepped_grouped = {}
            category_split = {}

            if ingredients_df is not None and not ingredients_df.empty:
                df_active = ingredients_df.copy()
                if 'Active' in df_active.columns:
                    df_active = df_active[df_active['Active'].astype(str).str.strip().str.upper() != 'NO']
                df_sorted = df_active.sort_values(by=['Category', 'Ingredient_Name', 'Brand'], na_position='last')

                for _, row in df_sorted.iterrows():
                    iid = str(row['Ingredient_ID'])
                    assigned = station_map.get(iid, [])
                    if st_key not in assigned:
                        continue

                    cat = str(row.get('Category', 'General') or 'General').strip()
                    if cat.lower() == 'nan' or not cat:
                        cat = 'General'

                    ing_type = str(row.get('Ingredient_Type', 'RAW') or 'RAW').strip().upper()
                    is_prepped = (ing_type == 'PREPPED')

                    curr_stock = pd.to_numeric(row.get('Current_Stock', 0.0), errors='coerce')
                    curr_stock = 0.0 if pd.isna(curr_stock) else float(curr_stock)

                    item_payload = {
                        'id': iid,
                        'name': _row_display_name(row),
                        'unit': str(row.get('Unit', 'pcs') or 'pcs').strip(),
                        'type': 'PREPPED' if is_prepped else 'RAW',
                        'beg_stock': f"{curr_stock:g}" if prefill_beg else ''
                    }

                    grouped_items.setdefault(cat, []).append(item_payload)

                    if is_prepped:
                        prepped_grouped.setdefault(cat, []).append(item_payload)
                    else:
                        raw_grouped.setdefault(cat, []).append(item_payload)

                    cat_bucket = category_split.setdefault(cat, {'raw': [], 'prepped': []})
                    if is_prepped:
                        cat_bucket['prepped'].append(item_payload)
                    else:
                        cat_bucket['raw'].append(item_payload)

            sheets.append({
                'station_key': st_key,
                'title': station_titles.get(st_key, 'INVENTORY COUNT SHEET'),
                'grouped_items': grouped_items,
                'raw_grouped': raw_grouped,
                'prepped_grouped': prepped_grouped,
                'category_split': category_split,
                'has_raw': len(raw_grouped) > 0,
                'has_prepped': len(prepped_grouped) > 0,
                'has_items': len(grouped_items) > 0
            })

    order_items = []
    order_categories = []
    if form_type in ['stock_order', 'stock_receiving']:
        if ingredients_df is not None and not ingredients_df.empty:
            df_active = ingredients_df.copy()
            if 'Active' in df_active.columns:
                df_active = df_active[df_active['Active'].astype(str).str.strip().str.upper() != 'NO']
            df_sorted = df_active.sort_values(by=['Category', 'Ingredient_Name', 'Brand'], na_position='last')

            cat_set = set()
            for _, row in df_sorted.iterrows():
                iid = str(row['Ingredient_ID'])
                cat = str(row.get('Category', 'General') or 'General').strip()
                if cat.lower() == 'nan' or not cat:
                    cat = 'General'
                cat_set.add(cat)

                ing_type = str(row.get('Ingredient_Type', 'RAW') or 'RAW').strip().upper()
                is_prepped = (ing_type == 'PREPPED')

                base_unit = str(row.get('Unit', 'pcs') or 'pcs').strip()
                raw_punit = str(row.get('Purchase_Unit', '') or '').strip()
                if is_prepped or raw_punit.lower() in ('', 'nan', 'none'):
                    purchase_unit = base_unit
                else:
                    purchase_unit = raw_punit

                pack_size = pd.to_numeric(row.get('Pack_Size', 1.0), errors='coerce')
                pack_size = 1.0 if pd.isna(pack_size) or float(pack_size) <= 0 or is_prepped else float(pack_size)

                cost_per_unit = pd.to_numeric(row.get('Cost_Per_Unit', 0.0), errors='coerce')
                cost_per_unit = 0.0 if pd.isna(cost_per_unit) else float(cost_per_unit)

                purchase_cost = pd.to_numeric(row.get('Purchase_Cost', 0.0), errors='coerce')
                purchase_cost = 0.0 if pd.isna(purchase_cost) else float(purchase_cost)
                if is_prepped or purchase_cost <= 0:
                    purchase_cost = round(cost_per_unit * pack_size, 2)

                curr_stock = pd.to_numeric(row.get('Current_Stock', 0.0), errors='coerce')
                curr_stock = 0.0 if pd.isna(curr_stock) else float(curr_stock)

                min_stock = pd.to_numeric(row.get('Min_Stock', 0.0), errors='coerce')
                min_stock = 0.0 if pd.isna(min_stock) else float(min_stock)

                is_low = (min_stock > 0 and curr_stock <= min_stock)
                suggested_packs = 0
                if is_low:
                    deficit = max(0.0, min_stock - curr_stock)
                    suggested_packs = max(1, int(math.ceil(deficit / pack_size))) if pack_size > 0 else 1

                supplier = str(row.get('Supplier', '') or '').strip()
                if supplier.lower() in ('nan', 'none'):
                    supplier = ''

                pack_label = f"{purchase_unit} ({pack_size:g} {base_unit})" if (not is_prepped and pack_size > 1) else purchase_unit
                assigned_stations = station_map.get(iid, [])

                order_items.append({
                    'id': iid,
                    'name': _row_display_name(row),
                    'brand': _clean_brand(row.get('Brand', '')),
                    'category': cat,
                    'type': 'PREPPED' if is_prepped else 'RAW',
                    'stations': assigned_stations,
                    'stations_csv': ','.join(assigned_stations),
                    'unit': base_unit,
                    'purchase_unit': purchase_unit,
                    'pack_size': pack_size,
                    'pack_label': pack_label,
                    'unit_price': round(purchase_cost, 2),
                    'current_stock': round(curr_stock, 2),
                    'min_stock': round(min_stock, 2),
                    'is_low_stock': is_low,
                    'suggested_packs': suggested_packs,
                    'supplier': supplier
                })

            order_categories = sorted(list(cat_set))

    return render_template(
        'inventory_forms_print.html',
        username=username,
        brand_name=brand_name,
        form_type=form_type,
        sheets=sheets,
        order_items=order_items,
        order_items_json=json.dumps(order_items).replace('</', '<\\/'),
        order_categories=order_categories,
        prefill_beg=prefill_beg,
        include_wastage=include_wastage,
        blank_date=blank_date,
        include_prepped=include_prepped,
        shift_label=shift_label,
        today_str=datetime.now().strftime('%B %d, %Y'),
        po_number=f"PO-{datetime.now().strftime('%Y%m%d-%H%M')}"
    )


# ==============================================================================
# PUBLIC DIRECT BOOKMARKABLE STATION COUNT PORTAL (MOBILE 1:00 AM FLOOR COUNT)
# Zero costs, zero book stock, zero P&L exposed. Token-gated & revocable.
# ==============================================================================
@inventory_bp.route('/count/<username>/<station_key>/<token>', methods=['GET', 'POST'])
def public_station_count_portal(username, station_key, token):
    clean_user = _clean_text(username, '').lower()
    st_key = _clean_text(station_key, '').lower()
    clean_token = _clean_text(token, '')

    if not re.fullmatch(r'[a-z0-9_.-]+', clean_user) or st_key not in STATION_LABELS or not clean_token:
        return render_template(
            'station_count.html',
            invalid_link=True,
            error_msg='This station count link is invalid. Please ask your manager for the latest bookmark.'
        ), 404

    client_db_path = f"data/client_{clean_user}.db"
    if not os.path.exists(client_db_path):
        return render_template(
            'station_count.html',
            invalid_link=True,
            error_msg='Store database not found for this link.'
        ), 404

    ensure_counting_and_par_schema(client_db_path)
    stored_tokens = get_station_count_tokens(client_db_path)
    expected_token = stored_tokens.get(st_key, '')
    if not expected_token or not secrets.compare_digest(expected_token, clean_token):
        return render_template(
            'station_count.html',
            invalid_link=True,
            error_msg='This station link has expired or been reset by your manager. Please request the new link.'
        ), 403

    store_settings = get_store_settings(client_db_path) or {}
    brand_name = _clean_text(store_settings.get('receipt_header_name', clean_user.upper()), clean_user.upper())
    station_label = STATION_LABELS[st_key]
    station_map = get_inventory_station_map(client_db_path)

    # Load assigned station items (NO costs, NO book stock passed to template!)
    conn = sqlite3.connect(client_db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    station_items = []
    all_custom_ingredients = []
    waste_raw_items = []
    waste_prepped_items = []
    staff_names = []
    menu_products = []
    menu_modifiers = []
    last_submission = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM Ingredients ORDER BY Category ASC, Ingredient_Name ASC")
        all_rows = [dict(r) for r in cursor.fetchall()]

        for r in all_rows:
            if _clean_text(r.get('Active'), 'Yes').upper() == 'NO':
                continue
            iid = _clean_text(r.get('Ingredient_ID'), '')
            if not iid:
                continue
            raw_name_all = _clean_text(r.get('Ingredient_Name'), iid)
            brand_all = _clean_brand(r.get('Brand', ''))
            cat_all = _clean_text(r.get('Category'), 'General') or 'General'
            unit_all = _clean_text(r.get('Unit'), 'pcs') or 'pcs'
            disp_all = format_ingredient_display_name(raw_name_all, brand_all)
            ing_type_all = _clean_text(r.get('Ingredient_Type'), 'RAW').upper()
            assigned = station_map.get(iid, [])
            in_station_flag = (st_key in assigned)
            c_unit_all, c_size_all, _pk_all, _pu_all, b_unit_all = _resolve_effective_count_unit(r)

            all_custom_ingredients.append({
                'id': iid,
                'name': raw_name_all,
                'brand': brand_all,
                'display_name': disp_all,
                'category': cat_all,
                'unit': unit_all,
            })

            waste_entry_meta = {
                'id': iid,
                'name': raw_name_all,
                'display_name': disp_all,
                'category': cat_all,
                'base_unit': b_unit_all,
                'count_unit': c_unit_all,
                'count_unit_size': round(c_size_all, 4),
                'in_station': in_station_flag,
            }
            if ing_type_all == 'PREPPED':
                waste_prepped_items.append(waste_entry_meta)
            else:
                waste_raw_items.append(waste_entry_meta)

            if not in_station_flag:
                continue

            count_unit, count_size, pack_size, purchase_unit, base_unit = _resolve_effective_count_unit(r)
            open_mode = _clean_text(r.get('Open_Count_Mode'), 'none').lower()
            if open_mode not in ALLOWED_OPEN_COUNT_MODES:
                open_mode = 'none'
            tare_g = max(0.0, _safe_float(r.get('Tare_Weight_G'), 0.0))
            full_g = max(0.0, _safe_float(r.get('Full_Weight_G'), 0.0))

            raw_name = _clean_text(r.get('Ingredient_Name'), iid)
            brand = _clean_brand(r.get('Brand', ''))
            category = _clean_text(r.get('Category'), 'General') or 'General'

            station_items.append({
                'id': iid,
                'name': raw_name,
                'brand': brand,
                'display_name': format_ingredient_display_name(raw_name, brand),
                'category': category,
                'base_unit': base_unit,
                'count_unit': count_unit,
                'count_unit_size': round(count_size, 4),
                'open_mode': open_mode,
                'tare_g': round(tare_g, 2),
                'full_g': round(full_g, 2),
                '_current_stock_internal': _safe_float(r.get('Current_Stock'), 0.0),
                '_min_stock_internal': _safe_float(r.get('Min_Stock'), 0.0),
                '_raw_row': r,
            })

        waste_raw_items.sort(key=lambda x: (0 if x['in_station'] else 1, x['category'].lower(), x['display_name'].lower()))
        waste_prepped_items.sort(key=lambda x: (0 if x['in_station'] else 1, x['category'].lower(), x['display_name'].lower()))

        # Optional staff name suggestions from Staff table (names only)
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Staff'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Staff)")
            s_cols = {c[1] for c in cursor.fetchall()}
            name_col = next((c for c in ('Full_Name', 'Staff_Name', 'Name', 'Username') if c in s_cols), None)
            if name_col:
                cursor.execute(f"SELECT DISTINCT {name_col} FROM Staff WHERE {name_col} IS NOT NULL AND TRIM({name_col}) != '' ORDER BY {name_col} ASC")
                staff_names = [_clean_text(r[0], '') for r in cursor.fetchall() if _clean_text(r[0], '')]

        # Load active Menu Items (Products) for Employee Free Drinks — skip DIST_ wholesale SKUs, expose NO prices/costs
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Products'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Products)")
            p_cols = {c[1] for c in cursor.fetchall()}
            if 'Product_ID' in p_cols and 'Product_Name' in p_cols:
                has_p_cat = 'Category' in p_cols
                has_p_act = 'Active' in p_cols
                sel_cols = "Product_ID, Product_Name" + (", COALESCE(Category, 'Menu')" if has_p_cat else ", 'Menu'") + (", COALESCE(Active, 'Yes')" if has_p_act else ", 'Yes'")
                cursor.execute(f"SELECT {sel_cols} FROM Products ORDER BY Product_Name ASC")
                for pid_v, pname_v, pcat_v, pact_v in cursor.fetchall():
                    pid_s = _clean_text(pid_v, '')
                    pname_s = _clean_text(pname_v, '')
                    if not pid_s or not pname_s:
                        continue
                    if pid_s.upper().startswith('DIST_'):
                        continue
                    if _clean_text(pact_v, 'Yes').upper() == 'NO':
                        continue
                    menu_products.append({
                        'id': pid_s,
                        'name': pname_s,
                        'category': _clean_text(pcat_v, 'Menu') or 'Menu',
                    })
                menu_products.sort(key=lambda x: (x['category'].lower(), x['name'].lower()))

        # Load active Modifiers (Customizations / Add-ons) — expose NO prices/costs
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifiers'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Modifiers)")
            m_cols = {c[1] for c in cursor.fetchall()}
            m_id_col = next((c for c in ('Modifier_ID', 'ID', 'id') if c in m_cols), None)
            m_name_col = next((c for c in ('Modifier_Name', 'Name', 'Title') if c in m_cols), None)
            m_cat_col = next((c for c in ('Category', 'Group_Name', 'Modifier_Group') if c in m_cols), None)
            m_act_col = 'Active' if 'Active' in m_cols else None
            if m_id_col and m_name_col:
                sel_m = f"{m_id_col}, {m_name_col}" + (f", COALESCE({m_cat_col}, 'Add-ons')" if m_cat_col else ", 'Add-ons'") + (f", COALESCE({m_act_col}, 'Yes')" if m_act_col else ", 'Yes'")
                cursor.execute(f"SELECT {sel_m} FROM Modifiers ORDER BY {m_name_col} ASC")
                for mid_v, mname_v, mcat_v, mact_v in cursor.fetchall():
                    mid_s = _clean_text(mid_v, '')
                    mname_s = _clean_text(mname_v, '')
                    if not mid_s or not mname_s:
                        continue
                    if _clean_text(mact_v, 'Yes').upper() == 'NO':
                        continue
                    menu_modifiers.append({
                        'id': mid_s,
                        'name': mname_s,
                        'category': _clean_text(mcat_v, 'Add-ons') or 'Add-ons',
                    })
                menu_modifiers.sort(key=lambda x: (x['category'].lower(), x['name'].lower()))

        cursor.execute(
            "SELECT * FROM Station_Count_Logs WHERE Station_Key = ? ORDER BY Submitted_At DESC LIMIT 1",
            (st_key,)
        )
        last_row = cursor.fetchone()
        if last_row:
            last_submission = dict(last_row)
    finally:
        conn.close()

    # POST: HANDLE EITHER MOBILE WASTAGE LOG OR LIVE SHELF COUNT
    if request.method == 'POST':
        form_mode = _clean_text(request.form.get('form_mode'), 'count').lower()

        # BRANCH E: MOBILE EMPLOYEE FREE DRINKS LOG (WITH AUTO RECIPE & MODIFIER DEDUCTION)
        if form_mode == 'emp_drink':
            logged_by = _clean_text(request.form.get('emp_logged_by'), '')
            emp_names = request.form.getlist('emp_name[]')
            emp_pids = request.form.getlist('emp_product_id[]')
            emp_custom_items = request.form.getlist('emp_custom_item[]')
            emp_qtys = request.form.getlist('emp_qty[]')
            emp_mod_lists = request.form.getlist('emp_mod_ids[]')
            emp_custom_ings_jsons = request.form.getlist('emp_custom_ings_json[]')
            emp_custom_notes = request.form.getlist('emp_custom_notes[]')

            prod_map = {p['id']: p for p in menu_products}
            mod_map = {m['id']: m for m in menu_modifiers}
            custom_ing_map = {ci['id']: ci for ci in all_custom_ingredients}

            now_dt = datetime.now()
            date_str = now_dt.strftime('%Y-%m-%d')
            display_date = now_dt.strftime('%B %d, %Y')
            now_ts = now_dt.strftime('%Y-%m-%d %H:%M:%S')
            time_compact = now_dt.strftime('%M%S')

            drink_entries = []
            max_len = max(len(emp_names), len(emp_pids), len(emp_custom_items), 0)
            for idx_d in range(max_len):
                e_name = _clean_text(emp_names[idx_d] if idx_d < len(emp_names) else '', '')
                p_id_raw = _clean_text(emp_pids[idx_d] if idx_d < len(emp_pids) else '', '')
                c_item = _clean_text(emp_custom_items[idx_d] if idx_d < len(emp_custom_items) else '', '')
                qty_val = max(0.0, _safe_float(emp_qtys[idx_d] if idx_d < len(emp_qtys) else 1.0, 1.0))
                if qty_val <= 0:
                    qty_val = 1.0
                raw_mids = _clean_text(emp_mod_lists[idx_d] if idx_d < len(emp_mod_lists) else '', '')
                raw_c_ings_json = emp_custom_ings_jsons[idx_d] if idx_d < len(emp_custom_ings_jsons) else '[]'
                c_notes = _clean_text(emp_custom_notes[idx_d] if idx_d < len(emp_custom_notes) else '', '')

                if not e_name:
                    continue

                if p_id_raw and p_id_raw != '__CUSTOM__' and p_id_raw in prod_map:
                    final_pid = p_id_raw
                    final_item_name = prod_map[p_id_raw]['name']
                else:
                    final_pid = ''
                    final_item_name = c_item

                if not final_item_name:
                    continue

                sel_mids = [m.strip() for m in raw_mids.split(',') if m.strip() and m.strip() in mod_map]
                sel_mod_names = [mod_map[m]['name'] for m in sel_mids]

                parsed_custom_ings = []
                try:
                    c_list = json.loads(raw_c_ings_json) if raw_c_ings_json else []
                    if isinstance(c_list, list):
                        for ci_obj in c_list:
                            if not isinstance(ci_obj, dict):
                                continue
                            ci_id = _clean_text(ci_obj.get('id'), '')
                            ci_qty = max(0.0, _safe_float(ci_obj.get('qty'), 0.0))
                            if ci_id and ci_qty > 0 and ci_id in custom_ing_map:
                                ci_meta = custom_ing_map[ci_id]
                                parsed_custom_ings.append({
                                    'id': ci_id,
                                    'name': ci_meta['display_name'],
                                    'unit': ci_meta['unit'],
                                    'qty': round(ci_qty, 4),
                                })
                except Exception:
                    parsed_custom_ings = []

                cust_parts = []
                if parsed_custom_ings:
                    ci_labels = [f"+{ci['qty']:g}{ci['unit']} {ci['name']}" for ci in parsed_custom_ings]
                    cust_parts.append("Extra: " + ", ".join(ci_labels))
                if sel_mod_names:
                    cust_parts.append("Add-ons: " + ", ".join(sel_mod_names))
                if c_notes:
                    cust_parts.append(c_notes)
                customizations_full = " | ".join(cust_parts)

                drink_entries.append({
                    'employee_name': e_name,
                    'product_id': final_pid,
                    'item_name': final_item_name,
                    'quantity': round(qty_val, 2),
                    'modifier_ids': sel_mids,
                    'custom_ings': parsed_custom_ings,
                    'customizations': customizations_full,
                })

            if not drink_entries:
                safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
                categories_list = []
                for it in safe_items:
                    if it['category'] not in categories_list:
                        categories_list.append(it['category'])
                return render_template(
                    'station_count.html',
                    invalid_link=False,
                    submitted=False,
                    waste_submitted=False,
                    emp_drink_submitted=False,
                    active_mode='emp_drink',
                    username=clean_user,
                    brand_name=brand_name,
                    station_key=st_key,
                    station_label=station_label,
                    token=clean_token,
                    today_display=display_date,
                    today_iso=date_str,
                    items=safe_items,
                    categories=categories_list,
                    staff_names=staff_names,
                    menu_products=menu_products,
                    menu_modifiers=menu_modifiers,
                    custom_ingredients=all_custom_ingredients,
                    waste_raw_items=waste_raw_items,
                    waste_prepped_items=waste_prepped_items,
                    last_submission=last_submission,
                    error_msg='Please enter the employee name and select or type a drink item before submitting.'
                )

            if not logged_by:
                logged_by = drink_entries[0]['employee_name']

            conn_w = sqlite3.connect(client_db_path, timeout=20.0)
            conn_w.row_factory = sqlite3.Row
            conn_w.isolation_level = None
            drink_msg_lines = [
                f"Staff Free Drinks - {station_label}",
                f"{brand_name} | {display_date} ({now_dt.strftime('%I:%M %p')})",
                f"Logged by: {logged_by}",
                ""
            ]
            total_deducted_drinks = 0
            try:
                cur_w = conn_w.cursor()
                cur_w.execute("BEGIN IMMEDIATE")

                cur_w.execute("PRAGMA table_info(Ingredients)")
                ing_cols_w = {c[1] for c in cur_w.fetchall()}
                has_last_upd = 'Last_Updated' in ing_cols_w
                has_sealed_cols = {'Last_Sealed_Qty', 'Last_Open_Base'}.issubset(ing_cols_w)
                has_brand_col = 'Brand' in ing_cols_w

                cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Inventory_Audit_Log'")
                has_audit_tbl = bool(cur_w.fetchone())

                cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
                has_recipes_tbl = bool(cur_w.fetchone())

                cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifier_Recipes'")
                has_mod_recipes_tbl = bool(cur_w.fetchone())

                # Sequence for Employee_Drinks_Log IDs
                d_pref = f"EMP-{date_str.replace('-', '')}-"
                cur_w.execute("SELECT Drink_Log_ID FROM Employee_Drinks_Log WHERE Drink_Log_ID LIKE ?", (f"{d_pref}%",))
                max_dlog = 0
                for (did_val,) in cur_w.fetchall():
                    suf = str(did_val or '')[len(d_pref):]
                    if suf.isdigit():
                        max_dlog = max(max_dlog, int(suf))

                aud_seq = 0
                for de in drink_entries:
                    max_dlog += 1
                    drink_log_id = f"{d_pref}{max_dlog:03d}"

                    # Aggregate required ingredients from Product Recipe + Selected Modifiers
                    ing_deductions = {}
                    if de['product_id'] and has_recipes_tbl:
                        cur_w.execute(
                            "SELECT Ingredient_ID, Quantity_Required FROM Recipes WHERE TRIM(CAST(Product_ID AS TEXT)) = ?",
                            (de['product_id'],)
                        )
                        for r_ing, r_qty in cur_w.fetchall():
                            iid_k = _clean_text(r_ing, '')
                            req_amt = max(0.0, _safe_float(r_qty, 0.0)) * de['quantity']
                            if iid_k and req_amt > 0:
                                ing_deductions[iid_k] = ing_deductions.get(iid_k, 0.0) + req_amt

                    if de['modifier_ids'] and has_mod_recipes_tbl:
                        for mid_k in de['modifier_ids']:
                            cur_w.execute(
                                "SELECT Ingredient_ID, Quantity_Required FROM Modifier_Recipes WHERE TRIM(CAST(Modifier_ID AS TEXT)) = ?",
                                (mid_k,)
                            )
                            for r_ing, r_qty in cur_w.fetchall():
                                iid_k = _clean_text(r_ing, '')
                                req_amt = max(0.0, _safe_float(r_qty, 0.0)) * de['quantity']
                                if iid_k and req_amt > 0:
                                    ing_deductions[iid_k] = ing_deductions.get(iid_k, 0.0) + req_amt

                    for ci in de.get('custom_ings', []):
                        iid_k = ci['id']
                        req_amt = max(0.0, _safe_float(ci['qty'], 0.0)) * de['quantity']
                        if iid_k and req_amt > 0:
                            ing_deductions[iid_k] = ing_deductions.get(iid_k, 0.0) + req_amt

                    est_drink_cost = 0.0
                    deducted_any = 0
                    for iid_k, loss_amt in ing_deductions.items():
                        sel_ing_q = "SELECT Ingredient_Name, Current_Stock, COALESCE(Cost_Per_Unit, 0.0)" + (", COALESCE(Brand, '')" if has_brand_col else ", ''") + " FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?"
                        cur_w.execute(sel_ing_q, (iid_k,))
                        i_row = cur_w.fetchone()
                        if not i_row:
                            continue
                        disp_ing = format_ingredient_display_name(i_row[0], _clean_brand(i_row[3]))
                        cur_bal = _safe_float(i_row[1], 0.0)
                        cpu = _safe_float(i_row[2], 0.0)
                        new_bal = round(max(0.0, cur_bal - loss_amt), 4)
                        est_drink_cost += loss_amt * cpu

                        if has_last_upd and has_sealed_cols:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ?, Last_Sealed_Qty = -1.0, Last_Open_Base = 0.0, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_bal, now_ts, iid_k)
                            )
                        elif has_last_upd:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_bal, now_ts, iid_k)
                            )
                        else:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_bal, iid_k)
                            )

                        if has_audit_tbl:
                            emp_aud_id = f"EMP{time_compact}{aud_seq}"
                            aud_seq += 1
                            cust_note_tag = f" ({de['customizations']})" if de['customizations'] else ""
                            aud_note = f"Staff Drink: {de['quantity']:g}x {de['item_name']}{cust_note_tag} for {de['employee_name']} | Logged by: {logged_by} via Mobile {station_label}"
                            cur_w.execute("""
                                INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                            """, (
                                emp_aud_id, date_str, disp_ing,
                                round(cur_bal, 4), round(new_bal, 4),
                                round(-loss_amt, 4), aud_note
                            ))
                        deducted_any = 1

                    if deducted_any:
                        total_deducted_drinks += 1

                    cur_w.execute("""
                        INSERT INTO Employee_Drinks_Log (
                            Drink_Log_ID, Drink_Date, Station_Key, Employee_Name, Product_ID,
                            Item_Name, Quantity, Modifier_IDs, Customizations, Logged_By,
                            Stock_Deducted, Est_Cost, Submitted_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        drink_log_id, date_str, st_key, de['employee_name'], de['product_id'],
                        de['item_name'], de['quantity'], ",".join(de['modifier_ids']),
                        de['customizations'], logged_by, deducted_any,
                        round(est_drink_cost, 2), now_ts
                    ))

                    q_disp = int(de['quantity']) if de['quantity'] % 1 == 0 else de['quantity']
                    c_suffix = f" ({de['customizations']})" if de['customizations'] else ""
                    drink_msg_lines.append(f"- {de['employee_name']}: {q_disp}x {de['item_name']}{c_suffix}")

                cur_w.execute("COMMIT")
            except Exception as exc:
                try:
                    conn_w.execute("ROLLBACK")
                except Exception:
                    pass
                safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
                categories_list = []
                for it in safe_items:
                    if it['category'] not in categories_list:
                        categories_list.append(it['category'])
                return render_template(
                    'station_count.html',
                    invalid_link=False,
                    submitted=False,
                    waste_submitted=False,
                    emp_drink_submitted=False,
                    active_mode='emp_drink',
                    username=clean_user,
                    brand_name=brand_name,
                    station_key=st_key,
                    station_label=station_label,
                    token=clean_token,
                    today_display=display_date,
                    today_iso=date_str,
                    items=safe_items,
                    categories=categories_list,
                    staff_names=staff_names,
                    menu_products=menu_products,
                    menu_modifiers=menu_modifiers,
                    custom_ingredients=all_custom_ingredients,
                    waste_raw_items=waste_raw_items,
                    waste_prepped_items=waste_prepped_items,
                    last_submission=last_submission,
                    error_msg=f"Could not save staff drinks log: {str(exc)}"
                )
            finally:
                conn_w.close()

            drink_summary = "\n".join(drink_msg_lines).strip()
            return render_template(
                'station_count.html',
                invalid_link=False,
                submitted=False,
                waste_submitted=False,
                emp_drink_submitted=True,
                username=clean_user,
                brand_name=brand_name,
                station_key=st_key,
                station_label=station_label,
                token=clean_token,
                today_display=display_date,
                today_iso=date_str,
                submitted_at=now_dt.strftime('%I:%M %p'),
                counter_name=logged_by,
                drinks_logged=len(drink_entries),
                drinks_deducted=total_deducted_drinks,
                messenger_summary=drink_summary
            )

        # BRANCH W: MOBILE STATION WASTAGE FORM (RAW INGREDIENTS, PREPPED ITEMS, OR MENU ITEM RECIPES)
        if form_mode == 'waste':
            wasted_by = _clean_text(request.form.get('waste_counter_name'), '') or f"{station_label} Crew"
            waste_reason = _clean_text(request.form.get('waste_reason'), 'Spoilage / Spill') or 'Spoilage / Spill'
            waste_notes = _clean_text(request.form.get('waste_notes'), '')
            waste_scope = _clean_text(request.form.get('waste_scope'), 'raw').lower()
            if waste_scope not in ('raw', 'prepped', 'product'):
                waste_scope = 'raw'

            w_ids = request.form.getlist('waste_ing_id[]')
            w_qtys = request.form.getlist('waste_qty[]')
            w_umodes = request.form.getlist('waste_unit_mode[]')

            raw_by_id = {it['id']: it for it in waste_raw_items}
            prepped_by_id = {it['id']: it for it in waste_prepped_items}
            all_ing_by_id = {**raw_by_id, **prepped_by_id}
            prod_by_id = {p['id']: p for p in menu_products}

            now_dt = datetime.now()
            date_str = now_dt.strftime('%Y-%m-%d')
            display_date = now_dt.strftime('%B %d, %Y')
            now_ts = now_dt.strftime('%Y-%m-%d %H:%M:%S')
            time_compact = now_dt.strftime('%M%S')
            hhmmss = now_dt.strftime('%H%M%S')

            waste_entries = []
            if waste_scope == 'product':
                for idx_w, raw_pid in enumerate(w_ids):
                    pid = _clean_text(raw_pid, '')
                    q_num = max(0.0, _safe_float(w_qtys[idx_w] if idx_w < len(w_qtys) else 0.0, 0.0))
                    if not pid or q_num <= 0 or pid not in prod_by_id:
                        continue
                    pm = prod_by_id[pid]
                    q_disp = int(q_num) if q_num % 1 == 0 else round(q_num, 2)
                    waste_entries.append({
                        'scope': 'product',
                        'id': pid,
                        'display_name': pm['name'],
                        'qty': round(q_num, 4),
                        'qty_label': f"{q_disp}x {pm['name']}",
                    })
            else:
                lookup_pool = prepped_by_id if waste_scope == 'prepped' else raw_by_id
                for idx_w, raw_wid in enumerate(w_ids):
                    wid = _clean_text(raw_wid, '')
                    q_num = max(0.0, _safe_float(w_qtys[idx_w] if idx_w < len(w_qtys) else 0.0, 0.0))
                    u_mode = _clean_text(w_umodes[idx_w] if idx_w < len(w_umodes) else 'base', 'base').lower()
                    it = lookup_pool.get(wid) or all_ing_by_id.get(wid)
                    if not wid or q_num <= 0 or not it:
                        continue
                    if waste_scope == 'raw' and u_mode == 'count':
                        base_loss = round(q_num * it['count_unit_size'], 4)
                        qty_label = f"{q_num:g} {it['count_unit']} ({base_loss:g} {it['base_unit']})"
                    else:
                        base_loss = round(q_num, 4)
                        qty_label = f"{base_loss:g} {it['base_unit']}"
                    waste_entries.append({
                        'scope': waste_scope,
                        'id': wid,
                        'display_name': it['display_name'],
                        'base_unit': it['base_unit'],
                        'base_loss': base_loss,
                        'qty_label': qty_label,
                    })

            if not waste_entries:
                safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
                categories_list = []
                for it in safe_items:
                    if it['category'] not in categories_list:
                        categories_list.append(it['category'])
                return render_template(
                    'station_count.html',
                    invalid_link=False,
                    submitted=False,
                    waste_submitted=False,
                    active_mode='waste',
                    active_waste_scope=waste_scope,
                    username=clean_user,
                    brand_name=brand_name,
                    station_key=st_key,
                    station_label=station_label,
                    token=clean_token,
                    today_display=display_date,
                    today_iso=date_str,
                    items=safe_items,
                    categories=categories_list,
                    staff_names=staff_names,
                    menu_products=menu_products,
                    menu_modifiers=menu_modifiers,
                    custom_ingredients=all_custom_ingredients,
                    waste_raw_items=waste_raw_items,
                    waste_prepped_items=waste_prepped_items,
                    last_submission=last_submission,
                    error_msg='Please select at least one item and enter a waste quantity greater than 0.'
                )

            scope_labels = {
                'raw': 'Raw Ingredients',
                'prepped': 'Prepped Items',
                'product': 'Menu Item Recipes',
            }
            conn_w = sqlite3.connect(client_db_path, timeout=20.0)
            conn_w.isolation_level = None
            waste_msg_lines = [
                f"Wastage Report ({scope_labels.get(waste_scope, 'Raw')}) - {station_label}",
                f"{brand_name} | {display_date} ({now_dt.strftime('%I:%M %p')})",
                f"Logged by: {wasted_by} | Reason: {waste_reason}",
                ""
            ]
            try:
                cur_w = conn_w.cursor()
                cur_w.execute("BEGIN IMMEDIATE")
                cur_w.execute("PRAGMA table_info(Ingredients)")
                ing_cols_w = {c[1] for c in cur_w.fetchall()}
                has_last_upd = 'Last_Updated' in ing_cols_w
                has_sealed_cols = {'Last_Sealed_Qty', 'Last_Open_Base'}.issubset(ing_cols_w)
                has_brand_col = 'Brand' in ing_cols_w

                cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Inventory_Audit_Log'")
                has_audit_tbl = bool(cur_w.fetchone())
                cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
                has_recipes_tbl = bool(cur_w.fetchone())

                meta_notes = f"Reason: {waste_reason} (Logged by: {wasted_by} via Mobile {station_label})"
                if waste_notes:
                    meta_notes += f" | Notes: {waste_notes}"

                for idx_e, we in enumerate(waste_entries):
                    if we['scope'] == 'product':
                        batch_id = f"PRD{hhmmss}_{we['id']}"
                        recipe_rows = []
                        if has_recipes_tbl:
                            cur_w.execute(
                                "SELECT Ingredient_ID, Quantity_Required FROM Recipes WHERE TRIM(CAST(Product_ID AS TEXT)) = ?",
                                (we['id'],)
                            )
                            recipe_rows = cur_w.fetchall()

                        deducted_comp_cnt = 0
                        for r_ing, r_qty in recipe_rows:
                            iid_k = _clean_text(r_ing, '')
                            req_amt = max(0.0, _safe_float(r_qty, 0.0)) * we['qty']
                            if not iid_k or req_amt <= 0:
                                continue
                            sel_q = "SELECT Ingredient_Name, Current_Stock" + (", COALESCE(Brand, '')" if has_brand_col else ", ''") + " FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?"
                            cur_w.execute(sel_q, (iid_k,))
                            i_row = cur_w.fetchone()
                            if not i_row:
                                continue
                            disp_ing = format_ingredient_display_name(i_row[0], _clean_brand(i_row[2]))
                            cur_amt = _safe_float(i_row[1], 0.0)
                            new_amt = round(max(0.0, cur_amt - req_amt), 4)

                            if has_last_upd and has_sealed_cols:
                                cur_w.execute(
                                    "UPDATE Ingredients SET Current_Stock = ?, Last_Sealed_Qty = -1.0, Last_Open_Base = 0.0, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                    (new_amt, now_ts, iid_k)
                                )
                            elif has_last_upd:
                                cur_w.execute(
                                    "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                    (new_amt, now_ts, iid_k)
                                )
                            else:
                                cur_w.execute(
                                    "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                    (new_amt, iid_k)
                                )

                            if has_audit_tbl:
                                cur_w.execute("""
                                    INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes)
                                    VALUES (?, ?, ?, ?, ?, ?, ?)
                                """, (
                                    batch_id, date_str, disp_ing,
                                    round(cur_amt, 4), round(new_amt, 4),
                                    round(-req_amt, 4),
                                    f"Product Waste: {we['qty']:g}x {we['display_name']} | {meta_notes}"
                                ))
                            deducted_comp_cnt += 1

                        if deducted_comp_cnt == 0 and has_audit_tbl:
                            cur_w.execute("""
                                INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes)
                                VALUES (?, ?, ?, 0, 0, 0, ?)
                            """, (
                                batch_id, date_str, we['display_name'],
                                f"Product Waste: {we['qty']:g}x {we['display_name']} (No recipe mapped yet) | {meta_notes}"
                            ))
                        waste_msg_lines.append(f"- {we['qty_label']}")
                    else:
                        cur_w.execute(
                            "SELECT Current_Stock FROM Ingredients WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                            (we['id'],)
                        )
                        r_cur = cur_w.fetchone()
                        cur_amt = _safe_float(r_cur[0], 0.0) if r_cur else 0.0
                        new_amt = round(max(0.0, cur_amt - we['base_loss']), 4)

                        if has_last_upd and has_sealed_cols:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ?, Last_Sealed_Qty = -1.0, Last_Open_Base = 0.0, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_amt, now_ts, we['id'])
                            )
                        elif has_last_upd:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_amt, now_ts, we['id'])
                            )
                        else:
                            cur_w.execute(
                                "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                                (new_amt, we['id'])
                            )

                        if has_audit_tbl:
                            wst_id = f"WST{time_compact}{idx_e}"
                            loss_prefix = "Prepped Loss" if we['scope'] == 'prepped' else "Direct Loss"
                            cur_w.execute("""
                                INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                            """, (
                                wst_id, date_str, we['display_name'],
                                round(cur_amt, 4), round(new_amt, 4),
                                round(-we['base_loss'], 4),
                                f"{loss_prefix}: {we['qty_label']} | {meta_notes}"
                            ))
                        waste_msg_lines.append(f"- {we['display_name']}: {we['qty_label']}")

                cur_w.execute("COMMIT")
            except Exception as exc:
                try:
                    conn_w.execute("ROLLBACK")
                except Exception:
                    pass
                safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
                categories_list = []
                for it in safe_items:
                    if it['category'] not in categories_list:
                        categories_list.append(it['category'])
                return render_template(
                    'station_count.html',
                    invalid_link=False,
                    submitted=False,
                    waste_submitted=False,
                    active_mode='waste',
                    active_waste_scope=waste_scope,
                    username=clean_user,
                    brand_name=brand_name,
                    station_key=st_key,
                    station_label=station_label,
                    token=clean_token,
                    today_display=display_date,
                    today_iso=date_str,
                    items=safe_items,
                    categories=categories_list,
                    staff_names=staff_names,
                    menu_products=menu_products,
                    menu_modifiers=menu_modifiers,
                    custom_ingredients=all_custom_ingredients,
                    waste_raw_items=waste_raw_items,
                    waste_prepped_items=waste_prepped_items,
                    last_submission=last_submission,
                    error_msg=f"Could not save waste log: {str(exc)}"
                )
            finally:
                conn_w.close()

            if waste_notes:
                waste_msg_lines.extend(["", f"Notes: {waste_notes}"])
            waste_summary = "\n".join(waste_msg_lines).strip()

            return render_template(
                'station_count.html',
                invalid_link=False,
                submitted=False,
                waste_submitted=True,
                username=clean_user,
                brand_name=brand_name,
                station_key=st_key,
                station_label=station_label,
                token=clean_token,
                today_display=display_date,
                today_iso=date_str,
                submitted_at=now_dt.strftime('%I:%M %p'),
                counter_name=wasted_by,
                waste_reason=waste_reason,
                waste_scope_label=scope_labels.get(waste_scope, 'Raw Ingredients'),
                items_wasted=len(waste_entries),
                messenger_summary=waste_summary
            )

        counter_name = _clean_text(request.form.get('counter_name'), '')
        shift_label = _clean_text(request.form.get('shift_label'), '1:00 AM Closing Count') or '1:00 AM Closing Count'
        shift_notes = _clean_text(request.form.get('shift_notes'), '')
        if not counter_name:
            counter_name = f"{station_label} Crew"

        now_dt = datetime.now()
        date_str = now_dt.strftime('%Y-%m-%d')
        display_date = now_dt.strftime('%B %d, %Y')
        now_ts = now_dt.strftime('%Y-%m-%d %H:%M:%S')
        date_compact = now_dt.strftime('%y%m%d')

        updates_to_apply = []
        messenger_by_cat = {}
        low_triggered_count = 0

        for it in station_items:
            iid = it['id']
            raw_sealed = _clean_text(request.form.get(f'sealed_{iid}'), '')
            raw_open_main = _clean_text(request.form.get(f'open_{iid}'), '')
            raw_open_extras = [_clean_text(v, '') for v in request.form.getlist(f'open_extra_{iid}[]') if _clean_text(v, '') != '']

            # Skip uncounted items completely so blank rows NEVER overwrite stock to 0
            if raw_sealed == '' and raw_open_main == '' and not raw_open_extras:
                continue

            sealed_val = max(0.0, _safe_float(raw_sealed, 0.0)) if raw_sealed != '' else 0.0
            open_readings = []
            if raw_open_main != '':
                open_readings.append(_safe_float(raw_open_main, 0.0))
            for ex in raw_open_extras:
                open_readings.append(_safe_float(ex, 0.0))

            total_base, sealed_base, open_base, audit_breakdown, msg_qty_str = _compute_station_item_base_qty(
                it['_raw_row'], sealed_val, open_readings
            )

            old_stock = it['_current_stock_internal']
            variance = round(total_base - old_stock, 4)
            is_low_now = (it['_min_stock_internal'] > 0 and total_base <= it['_min_stock_internal'] + 1e-6)
            if is_low_now:
                low_triggered_count += 1

            updates_to_apply.append({
                'id': iid,
                'display_name': it['display_name'],
                'category': it['category'],
                'base_unit': it['base_unit'],
                'old_stock': old_stock,
                'new_stock': total_base,
                'sealed_qty': round(sealed_val, 4),
                'open_base': round(open_base, 4),
                'variance': variance,
                'audit_breakdown': audit_breakdown,
                'msg_qty_str': msg_qty_str,
            })
            messenger_by_cat.setdefault(it['category'], []).append(f"{it['display_name']} - {msg_qty_str}")

        if not updates_to_apply:
            safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
            categories_list = []
            for it in safe_items:
                if it['category'] not in categories_list:
                    categories_list.append(it['category'])
            return render_template(
                'station_count.html',
                invalid_link=False,
                submitted=False,
                username=clean_user,
                brand_name=brand_name,
                station_key=st_key,
                station_label=station_label,
                token=clean_token,
                today_display=display_date,
                today_iso=date_str,
                items=safe_items,
                categories=categories_list,
                staff_names=staff_names,
                menu_products=menu_products,
                menu_modifiers=menu_modifiers,
                custom_ingredients=all_custom_ingredients,
                waste_raw_items=waste_raw_items,
                waste_prepped_items=waste_prepped_items,
                last_submission=last_submission,
                error_msg='Please enter a count for at least one item before submitting.'
            )

        # Build clean zero-emoji Messenger summary grouped by category
        msg_lines = [
            f"Daily Inventory - {station_label}",
            f"{brand_name} | {display_date} ({shift_label})",
            f"Counted by: {counter_name}",
            ""
        ]
        for cat_name, entries in messenger_by_cat.items():
            msg_lines.append(f"[{cat_name}]")
            for entry in entries:
                msg_lines.append(entry)
            msg_lines.append("")
        if shift_notes:
            msg_lines.append(f"Notes: {shift_notes}")
        messenger_summary = "\n".join(msg_lines).strip()

        # Commit live stock updates + Inventory_Audit_Log + Station_Count_Logs in one atomic transaction
        conn_w = sqlite3.connect(client_db_path, timeout=20.0)
        conn_w.isolation_level = None
        try:
            cur_w = conn_w.cursor()
            cur_w.execute("BEGIN IMMEDIATE")

            cur_w.execute("PRAGMA table_info(Ingredients)")
            ing_cols_w = {c[1] for c in cur_w.fetchall()}
            has_last_upd = 'Last_Updated' in ing_cols_w

            cur_w.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Inventory_Audit_Log'")
            has_audit_tbl = bool(cur_w.fetchone())
            next_aud_seq = 1
            if has_audit_tbl:
                cur_w.execute("SELECT Audit_ID FROM Inventory_Audit_Log WHERE Audit_ID LIKE ?", (f"AUD{date_compact}%",))
                for (aid,) in cur_w.fetchall():
                    suf = str(aid or '')[len(f"AUD{date_compact}"):]
                    if suf.isdigit():
                        next_aud_seq = max(next_aud_seq, int(suf) + 1)

            has_sealed_cols = {'Last_Sealed_Qty', 'Last_Open_Base'}.issubset(ing_cols_w)
            for upd in updates_to_apply:
                if has_last_upd and has_sealed_cols:
                    cur_w.execute(
                        "UPDATE Ingredients SET Current_Stock = ?, Last_Sealed_Qty = ?, Last_Open_Base = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (upd['new_stock'], upd['sealed_qty'], upd['open_base'], now_ts, upd['id'])
                    )
                elif has_sealed_cols:
                    cur_w.execute(
                        "UPDATE Ingredients SET Current_Stock = ?, Last_Sealed_Qty = ?, Last_Open_Base = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (upd['new_stock'], upd['sealed_qty'], upd['open_base'], upd['id'])
                    )
                elif has_last_upd:
                    cur_w.execute(
                        "UPDATE Ingredients SET Current_Stock = ?, Last_Updated = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (upd['new_stock'], now_ts, upd['id'])
                    )
                else:
                    cur_w.execute(
                        "UPDATE Ingredients SET Current_Stock = ? WHERE TRIM(CAST(Ingredient_ID AS TEXT)) = ?",
                        (upd['new_stock'], upd['id'])
                    )

                if has_audit_tbl:
                    audit_id = f"AUD{date_compact}{next_aud_seq:03d}"
                    next_aud_seq += 1
                    note_txt = f"Mobile {station_label} Count by {counter_name} ({shift_label}) | {upd['audit_breakdown']}"
                    if shift_notes:
                        note_txt += f" | Note: {shift_notes}"
                    cur_w.execute("""
                        INSERT INTO Inventory_Audit_Log (Audit_ID, Date, Ingredient_Name, Theoretical, Physical, Variance, Notes)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (
                        audit_id, date_str, upd['display_name'],
                        round(upd['old_stock'], 4), round(upd['new_stock'], 4),
                        round(upd['variance'], 4), note_txt
                    ))

            # Log submission header in Station_Count_Logs
            cur_w.execute("SELECT Count_Log_ID FROM Station_Count_Logs WHERE Count_Log_ID LIKE ?", (f"CNT-{date_str.replace('-', '')}-%",))
            max_clog = 0
            c_pref = f"CNT-{date_str.replace('-', '')}-"
            for (cid_val,) in cur_w.fetchall():
                suf = str(cid_val or '')[len(c_pref):]
                if suf.isdigit():
                    max_clog = max(max_clog, int(suf))
            count_log_id = f"{c_pref}{max_clog + 1:03d}"

            cur_w.execute("""
                INSERT INTO Station_Count_Logs (
                    Count_Log_ID, Count_Date, Station_Key, Counter_Name, Shift_Label,
                    Items_Counted, Low_Stock_Triggered, Summary_Text, Notes, Submitted_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                count_log_id, date_str, st_key, counter_name, shift_label,
                len(updates_to_apply), low_triggered_count, messenger_summary, shift_notes, now_ts
            ))
            cur_w.execute("COMMIT")
        except Exception as exc:
            try:
                conn_w.execute("ROLLBACK")
            except Exception:
                pass
            safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
            categories_list = []
            for it in safe_items:
                if it['category'] not in categories_list:
                    categories_list.append(it['category'])
            return render_template(
                'station_count.html',
                invalid_link=False,
                submitted=False,
                username=clean_user,
                brand_name=brand_name,
                station_key=st_key,
                station_label=station_label,
                token=clean_token,
                today_display=display_date,
                today_iso=date_str,
                items=safe_items,
                categories=categories_list,
                staff_names=staff_names,
                menu_products=menu_products,
                menu_modifiers=menu_modifiers,
                custom_ingredients=all_custom_ingredients,
                waste_raw_items=waste_raw_items,
                waste_prepped_items=waste_prepped_items,
                last_submission=last_submission,
                error_msg=f"Could not save count: {str(exc)}"
            )
        finally:
            conn_w.close()

        return render_template(
            'station_count.html',
            invalid_link=False,
            submitted=True,
            username=clean_user,
            brand_name=brand_name,
            station_key=st_key,
            station_label=station_label,
            token=clean_token,
            today_display=display_date,
            today_iso=date_str,
            submitted_at=now_dt.strftime('%I:%M %p'),
            counter_name=counter_name,
            shift_label=shift_label,
            items_counted=len(updates_to_apply),
            count_log_id=count_log_id,
            messenger_summary=messenger_summary
        )

    # GET: Render clean blind count sheet for phone
    safe_items = [{k: v for k, v in it.items() if not k.startswith('_')} for it in station_items]
    categories_list = []
    for it in safe_items:
        if it['category'] not in categories_list:
            categories_list.append(it['category'])

    now_dt = datetime.now()
    return render_template(
        'station_count.html',
        invalid_link=False,
        submitted=False,
        username=clean_user,
        brand_name=brand_name,
        station_key=st_key,
        station_label=station_label,
        token=clean_token,
        today_display=now_dt.strftime('%B %d, %Y'),
        today_iso=now_dt.strftime('%Y-%m-%d'),
        items=safe_items,
        categories=categories_list,
        staff_names=staff_names,
        menu_products=menu_products,
        menu_modifiers=menu_modifiers,
        custom_ingredients=all_custom_ingredients,
        waste_raw_items=waste_raw_items,
        waste_prepped_items=waste_prepped_items,
        last_submission=last_submission,
        error_msg=''
    )
