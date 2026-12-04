# routes/settings.py - Enterprise Settings Engine with Sub-Tab Routing, Color-Coded Excel/CSV Sync, Clickable Dropdowns, Strict Auto-ID, Carry-Down, 3-Mode Duplicate Protection, Cookie-Safe Warnings & Master Security PIN
from flask import Blueprint, request, redirect, session, render_template, send_file
from modules.database import InventoryDB
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
import sqlite3
import pandas as pd
from datetime import datetime
import os
import io
import re

settings_bp = Blueprint('settings', __name__)

USER_DB_PATH = "data/users.db"

# Column classification for color-coded Excel templates & exports
EDITABLE_COLUMNS_MAP = {
    'ingredients': {
        'Ingredient_Name', 'Unit', 'Category', 'Ingredient_Type',
        'Current_Stock', 'Min_Stock', 'Purchase_Cost', 'Pack_Size',
        'Purchase_Unit', 'Active', 'Supplier', 'Description'
    },
    'products': {
        'Parent_Item', 'Variant_Name', 'Category',
        'Selling_Price', 'Active'
    },
    'recipes': {
        'Product_Name', 'Ingredient_Name', 'Quantity_Required', 'Unit'
    },
    'prep_recipes': {
        'Prepped_Name', 'Raw_Ingredient_Name', 'Quantity_Required', 'Unit', 'Batch_Yield'
    }
}

def store_cookie_safe_warnings(skipped_rows, max_items=15):
    """Stores at most 15 truncated warning lines in Flask's session cookie so total cookie size stays well below the 4093-byte proxy limit."""
    if not skipped_rows:
        session.pop('skipped_errors', None)
        return
    trimmed = [str(msg)[:140] for msg in skipped_rows[:max_items]]
    remaining = len(skipped_rows) - max_items
    if remaining > 0:
        trimmed.append(f"...and {remaining} more row(s) skipped under the same policy.")
    session['skipped_errors'] = trimmed

def parse_clean_number(val, default=0.0):
    """Safely parses numbers even if they contain stray unit text like '1000g' or commas."""
    if val is None or pd.isna(val):
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        s = str(val).replace(',', '').strip()
        m = re.search(r'-?\d+(\.\d+)?', s)
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return default
        return default

def build_styled_excel_buffer(df, data_type, ref_lists=None):
    """Generates a color-coded .xlsx workbook with Green (Editable) / Gray (Auto) highlights, clickable dropdowns, and an Instructions tab."""
    buffer = io.BytesIO()
    editable_set = EDITABLE_COLUMNS_MAP.get(data_type, set())

    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Data', index=False)
        ws = writer.sheets['Data']

        green_header_fill = PatternFill(start_color='166534', end_color='166534', fill_type='solid')
        green_cell_fill = PatternFill(start_color='F0FDF4', end_color='F0FDF4', fill_type='solid')
        gray_header_fill = PatternFill(start_color='475569', end_color='475569', fill_type='solid')
        gray_cell_fill = PatternFill(start_color='F1F5F9', end_color='F1F5F9', fill_type='solid')

        header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
        cell_font = Font(name='Calibri', size=11, color='111827')
        thin_side = Side(style='thin', color='CBD5E1')
        cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        max_styled_row = max(len(df) + 1, 51)
        max_dropdown_row = max(len(df) + 100, 200)

        col_letter_map = {}
        for col_idx, col_name in enumerate(df.columns, start=1):
            is_editable = col_name in editable_set
            h_fill = green_header_fill if is_editable else gray_header_fill
            c_fill = green_cell_fill if is_editable else gray_cell_fill

            h_cell = ws.cell(row=1, column=col_idx)
            h_cell.fill = h_fill
            h_cell.font = header_font
            h_cell.alignment = Alignment(horizontal='center', vertical='center')
            h_cell.border = cell_border

            max_len = len(str(col_name))
            for r_idx in range(2, max_styled_row + 1):
                c = ws.cell(row=r_idx, column=col_idx)
                c.fill = c_fill
                c.font = cell_font
                c.border = cell_border
                if c.value is not None:
                    max_len = max(max_len, len(str(c.value)))

            col_letter = get_column_letter(col_idx)
            col_letter_map[col_name] = col_letter
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 16), 40)

        ws.row_dimensions[1].height = 24
        ws.freeze_panes = 'A2'

        # Sheet 2: Reference_List + Clickable Excel Dropdowns (for Recipes & Kitchen Prep)
        if ref_lists:
            ref_cols = {}
            max_ref_len = max((len(v) for v in ref_lists.values()), default=0)
            for k, vals in ref_lists.items():
                padded = list(vals) + [''] * (max_ref_len - len(vals))
                ref_cols[k] = padded

            if max_ref_len > 0:
                ref_df = pd.DataFrame(ref_cols)
                ref_df.to_excel(writer, sheet_name='Reference_List', index=False)
                ws_ref = writer.sheets['Reference_List']

                for r_cidx, r_cname in enumerate(ref_df.columns, start=1):
                    hc = ws_ref.cell(row=1, column=r_cidx)
                    hc.fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
                    hc.font = header_font
                    ws_ref.column_dimensions[get_column_letter(r_cidx)].width = 32

                dropdown_bindings = []
                if data_type == 'recipes':
                    dropdown_bindings = [
                        ('Product_Name', 'Products', 'A'),
                        ('Ingredient_Name', 'Ingredients', 'B')
                    ]
                elif data_type == 'prep_recipes':
                    dropdown_bindings = [
                        ('Prepped_Name', 'Prepped_Items', 'A'),
                        ('Raw_Ingredient_Name', 'Raw_Ingredients', 'B')
                    ]

                for target_col, ref_key, ref_letter in dropdown_bindings:
                    item_count = len(ref_lists.get(ref_key, []))
                    if target_col in col_letter_map and item_count > 0:
                        dv = DataValidation(
                            type="list",
                            formula1=f"=Reference_List!${ref_letter}$2:${ref_letter}${item_count + 1}",
                            allow_blank=True
                        )
                        dv.promptTitle = f"Select {target_col}"
                        dv.prompt = "Pick an exact registered item from the dropdown list."
                        ws.add_data_validation(dv)
                        t_letter = col_letter_map[target_col]
                        dv.add(f"{t_letter}2:{t_letter}{max_dropdown_row}")

        # Sheet 3: Staff Instructions Legend
        inst_rows = [
            ['COLOR GUIDE', 'MEANING', 'WHAT TO DO'],
            ['GREEN COLUMNS', 'Manual Entry / Editable', 'Fill out or pick from the dropdown menu in these columns.'],
            ['GRAY COLUMNS', 'Auto-Filled / System Calculated', 'DO NOT EDIT. Leave blank for new items; the app auto-fills IDs and costs on upload.'],
            ['', '', ''],
            ['IMPORTANT RULES', '', ''],
            ['1. Do not rename headers', 'Keep Row 1 column names on the Data tab exactly as they are.', ''],
            ['2. Upload directly', 'Save this Excel (.xlsx) file and upload it directly in Settings -> Bulk Excel & CSV Data Sync.', ''],
            ['3. Carry-Down Shortcut', 'For Recipes & Kitchen Prep, enter Product_Name (or Prepped_Name & Batch_Yield) on the first row only and leave blank for the remaining ingredients underneath. Do NOT sort rows if using blank carry-down.', ''],
            ['4. Exact Name Matching', 'Capitalization does not matter, but exact spelling and spaces must match your registered items (use the dropdowns to avoid typos).', '']
        ]
        inst_df = pd.DataFrame(inst_rows[1:], columns=inst_rows[0])
        inst_df.to_excel(writer, sheet_name='Instructions', index=False)
        ws_inst = writer.sheets['Instructions']

        for col_idx in range(1, 4):
            hc = ws_inst.cell(row=1, column=col_idx)
            hc.fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
            hc.font = header_font
            hc.alignment = Alignment(horizontal='left', vertical='center')

        ws_inst.cell(row=2, column=1).fill = green_header_fill
        ws_inst.cell(row=2, column=1).font = header_font
        ws_inst.cell(row=3, column=1).fill = gray_header_fill
        ws_inst.cell(row=3, column=1).font = header_font
        ws_inst.cell(row=5, column=1).font = Font(name='Calibri', size=11, bold=True, color='1E293B')

        ws_inst.column_dimensions['A'].width = 24
        ws_inst.column_dimensions['B'].width = 36
        ws_inst.column_dimensions['C'].width = 85

    buffer.seek(0)
    return buffer

def normalize_text_key(text):
    """Normalizes string by removing punctuation, brackets, dashes, and collapsing multiple spaces."""
    if not text or pd.isna(text):
        return ""
    s = str(text).strip().lower()
    s = re.sub(r'[\-_–—\(\)\[\]:/\\,]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()

def token_sorted_key(text):
    """Bag-of-words token-sorted key to resolve word order inversions."""
    norm = normalize_text_key(text)
    if not norm:
        return ""
    return " ".join(sorted(norm.split()))

def alphanumeric_text_key(text):
    """Strict alphanumeric key that strips all whitespace and punctuation."""
    if not text or pd.isna(text):
        return ""
    return re.sub(r'[^a-zA-Z0-9]', '', str(text).lower())

def build_entity_resolver(id_name_pairs):
    """Constructs a multi-stage entity resolver for Products/Ingredients upsert."""
    valid_ids = set()
    exact_map = {}
    norm_map = {}
    token_map = {}
    alpha_map = {}

    for item_id, name in id_name_pairs:
        if not item_id or pd.isna(item_id):
            continue
        iid = str(item_id).strip()
        valid_ids.add(iid)
        if name and pd.notna(name):
            n = str(name).strip()
            exact_map[n.lower()] = iid
            norm_map[normalize_text_key(n)] = iid
            token_map[token_sorted_key(n)] = iid
            alpha_map[alphanumeric_text_key(n)] = iid

    def resolve(val_id, val_name):
        if val_id and pd.notna(val_id):
            v_id_str = str(val_id).strip()
            if v_id_str in valid_ids:
                return v_id_str

        for cand in [val_id, val_name]:
            if not cand or pd.isna(cand):
                continue
            c = str(cand).strip()
            if not c:
                continue
            c_low = c.lower()
            if c_low in exact_map:
                return exact_map[c_low]
            c_norm = normalize_text_key(c)
            if c_norm in norm_map:
                return norm_map[c_norm]
            c_token = token_sorted_key(c)
            if c_token in token_map:
                return token_map[c_token]
            c_alpha = alphanumeric_text_key(c)
            if c_alpha in alpha_map:
                return alpha_map[c_alpha]

        return None

    return valid_ids, resolve

def build_strict_entity_resolver(id_name_pairs):
    """Strict case-insensitive exact-name (and exact-space) resolver for Recipe & Prep Recipe imports."""
    valid_ids = set()
    exact_lower_map = {}

    for item_id, name in id_name_pairs:
        if not item_id or pd.isna(item_id):
            continue
        iid = str(item_id).strip()
        valid_ids.add(iid)
        if name and pd.notna(name):
            exact_lower_map[str(name).strip().lower()] = iid

    def resolve_strict(val_id, val_name):
        if val_name and pd.notna(val_name):
            n_clean = str(val_name).strip().lower()
            if n_clean and n_clean not in ['nan', 'none', 'null']:
                if n_clean in exact_lower_map:
                    return exact_lower_map[n_clean]
                return None

        if val_id and pd.notna(val_id):
            id_clean = str(val_id).strip()
            if id_clean in valid_ids:
                return id_clean
            if id_clean.lower() in exact_lower_map:
                return exact_lower_map[id_clean.lower()]

        return None

    return valid_ids, resolve_strict

def ensure_store_settings_exist(client_db_path, username="STORE"):
    """Ensures the Store_Settings key-value table exists with complete anti-theft, master PIN, and thermal printer defaults."""
    conn = sqlite3.connect(client_db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)
    default_settings = {
        'enforce_blind_count': 'yes',
        'enforce_blind_till': 'yes',
        'master_admin_pin': '9999',
        'variance_alert_pct': '2.0',
        'variance_alert_value': '100.0',
        'receipt_header_name': username.upper(),
        'receipt_tagline': 'FOOD & BEVERAGE SERVICES',
        'receipt_address': 'San Jose del Monte, Bulacan',
        'receipt_contact': '+63 900 000 0000',
        'receipt_tin': 'TIN: 000-000-000-000 Non-VAT',
        'receipt_title': 'OFFICIAL ACKNOWLEDGMENT RECEIPT',
        'receipt_footer': 'Thank you for dining with us! Have a great day!',
        'receipt_wifi': 'WiFi: CafeGuest / Pass: coffee2026',
        'receipt_policy_note': 'Items served are non-refundable.',
        'receipt_width': '80mm',
        'receipt_feed_lines': '4',
        'receipt_show_tin': 'yes',
        'receipt_show_wifi': 'no',
        'receipt_show_signature': 'no'
    }
    for k, v in default_settings.items():
        cursor.execute("INSERT OR IGNORE INTO Store_Settings (Setting_Key, Setting_Value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()

def get_store_settings(client_db_path, username="STORE"):
    """Retrieves store governance and operational policies dictionary."""
    ensure_store_settings_exist(client_db_path, username)
    conn = sqlite3.connect(client_db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT Setting_Key, Setting_Value FROM Store_Settings")
    settings_dict = {row[0]: row[1] for row in cursor.fetchall()}
    conn.close()
    return settings_dict

def ensure_staff_table_exists(client_db_path):
    """Ensures Staff_Accounts table exists and migrates Full_Name, Display_Name, and PIN columns if missing."""
    conn = sqlite3.connect(client_db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Staff_Accounts (
            Staff_ID TEXT PRIMARY KEY,
            Full_Name TEXT,
            Display_Name TEXT,
            Username TEXT UNIQUE,
            Password TEXT,
            PIN TEXT,
            Role TEXT,
            Active TEXT DEFAULT 'Yes'
        )
    """)
    cursor.execute("PRAGMA table_info(Staff_Accounts)")
    existing_cols = [col[1] for col in cursor.fetchall()]
    if 'Full_Name' not in existing_cols:
        cursor.execute("ALTER TABLE Staff_Accounts ADD COLUMN Full_Name TEXT DEFAULT ''")
    if 'Display_Name' not in existing_cols:
        cursor.execute("ALTER TABLE Staff_Accounts ADD COLUMN Display_Name TEXT DEFAULT ''")
    if 'PIN' not in existing_cols:
        cursor.execute("ALTER TABLE Staff_Accounts ADD COLUMN PIN TEXT DEFAULT '1234'")

    conn.commit()
    conn.close()

def heal_database_integrity(conn):
    """Guarantees structural integrity across recipes, types, and mathematical pricing."""
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT DISTINCT Prepped_Ingredient_ID FROM Prep_Recipes
            WHERE Prepped_Ingredient_ID NOT IN (SELECT Ingredient_ID FROM Ingredients)
        """)
        orphaned_ids = [r[0] for r in cursor.fetchall() if r and r[0]]
        for orphan_id in orphaned_ids:
            cursor.execute("""
                INSERT INTO Ingredients (
                    Ingredient_ID, Ingredient_Name, Unit, Category, 
                    Ingredient_Type, Active, Current_Stock, Min_Stock, Cost_Per_Unit
                ) VALUES (?, ?, 'g', 'Prep', 'PREPPED', 'Yes', 0.0, 0.0, 0.0)
            """, (orphan_id, orphan_id))

        cursor.execute("""
            UPDATE Ingredients 
            SET Ingredient_Type = 'PREPPED'
            WHERE Ingredient_ID IN (SELECT DISTINCT Prepped_Ingredient_ID FROM Prep_Recipes)
        """)

        cursor.execute("""
            UPDATE Ingredients
            SET Cost_Per_Unit = ROUND(Purchase_Cost / Pack_Size, 4)
            WHERE (Ingredient_Type IS NULL OR UPPER(Ingredient_Type) = 'RAW')
              AND Purchase_Cost > 0 
              AND Pack_Size > 0
              AND (
                  Cost_Per_Unit IS NULL 
                  OR Cost_Per_Unit <= 0 
                  OR ABS(Cost_Per_Unit - (Purchase_Cost / Pack_Size)) > 0.0001
              )
        """)

        cursor.execute("""
            UPDATE Ingredients
            SET Purchase_Cost = ROUND(Cost_Per_Unit * Pack_Size, 2)
            WHERE (Ingredient_Type IS NULL OR UPPER(Ingredient_Type) = 'RAW')
              AND Cost_Per_Unit > 0
              AND (Purchase_Cost IS NULL OR Purchase_Cost <= 0)
              AND Pack_Size > 0
        """)

        conn.commit()
    except Exception as e:
        print(f"Database healing warning: {e}")

@settings_bp.route('/portal/<username>/settings', methods=['GET', 'POST'])
def web_settings_tab(username):
    username = username.lower().strip()
    
    if session.get('logged_in_user') != username: 
        return redirect('/login')
        
    if not session.get('staff_role') and session.get('logged_in_user') == username:
        session['staff_role'] = 'Platform Owner Admin'
        
    active_role = session.get('staff_role', 'Barista / Kitchen Crew')
    if active_role != 'Platform Owner Admin':
        return redirect(f"/portal/{username}?error=Access Denied: Administrative Settings panel is strictly reserved for the Master Platform Owner Admin.")
        
    client_db_path = f"data/client_{username}.db"
    ensure_staff_table_exists(client_db_path)
    client_db = InventoryDB(client_db_path)
    
    feedback_msg = None
    alert_type = "success"
    target_tab = "receipt"

    if request.method == 'POST':
        action = request.form.get('action_type')
        
        # 1. CHANGE MASTER PASSWORD (GOVERNANCE TAB)
        if action == 'change_password':
            target_tab = "governance"
            old_p = request.form.get('old_password')
            new_p = request.form.get('new_password')
            conn = sqlite3.connect(USER_DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT password FROM users WHERE username = ?", (username,))
            record = cursor.fetchone()
            
            if record and old_p == record[0]:
                cursor.execute("UPDATE users SET password = ? WHERE username = ?", (new_p, username))
                conn.commit()
                feedback_msg = "Success: Master portal login password updated successfully."
                alert_type = "success"
            else: 
                feedback_msg = "Error: The current password you entered is incorrect."
                alert_type = "danger"
            conn.close()

        # 2. ADD STAFF SUB-ACCOUNT (TEAM TAB)
        elif action == 'add_staff':
            target_tab = "team"
            full_name = request.form.get('full_name', '').strip()
            display_name = request.form.get('display_name', '').strip()
            staff_user = request.form.get('staff_username', '').lower().strip()
            staff_pass = request.form.get('staff_password', '').strip()
            staff_pin = request.form.get('staff_pin', '').strip()
            staff_role = request.form.get('staff_role', 'Barista / Kitchen Crew')

            if not staff_user or not staff_pass:
                feedback_msg = "Error: Username and Password are required."
                alert_type = "danger"
            elif staff_pin and (not staff_pin.isdigit() or len(staff_pin) != 4):
                feedback_msg = "Error: Quick Terminal PIN must be exactly 4 numeric digits."
                alert_type = "danger"
            else:
                if not staff_pin:
                    staff_pin = "1234"
                if not display_name:
                    display_name = full_name.split()[0] if full_name else staff_user.capitalize()

                conn = sqlite3.connect(client_db_path)
                cursor = conn.cursor()
                try:
                    cursor.execute("SELECT COUNT(*) FROM Staff_Accounts")
                    next_id = f"STF{cursor.fetchone()[0] + 1:03d}"
                    
                    cursor.execute(
                        """INSERT INTO Staff_Accounts (Staff_ID, Full_Name, Display_Name, Username, Password, PIN, Role, Active)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes')""",
                        (next_id, full_name, display_name, staff_user, staff_pass, staff_pin, staff_role)
                    )
                    conn.commit()
                    feedback_msg = f"Success: Provisioned crew key for '{display_name}' ({staff_role}) with PIN: {staff_pin}."
                    alert_type = "success"
                except sqlite3.IntegrityError:
                    feedback_msg = f"Error: A team sub-account named '{staff_user}' is already registered."
                    alert_type = "danger"
                conn.close()

        # 3. RESET STAFF PASSWORD & PIN (TEAM TAB)
        elif action == 'reset_staff_password':
            target_tab = "team"
            staff_id = request.form.get('staff_id')
            new_pass = request.form.get('new_password', '').strip()
            new_pin = request.form.get('new_pin', '').strip()
            
            if staff_id and (new_pass or new_pin):
                if new_pin and (not new_pin.isdigit() or len(new_pin) != 4):
                    feedback_msg = "Error: New Quick PIN must be exactly 4 numeric digits."
                    alert_type = "danger"
                else:
                    conn = sqlite3.connect(client_db_path)
                    cursor = conn.cursor()
                    if new_pass and new_pin:
                        cursor.execute("UPDATE Staff_Accounts SET Password = ?, PIN = ? WHERE Staff_ID = ?", (new_pass, new_pin, staff_id))
                    elif new_pass:
                        cursor.execute("UPDATE Staff_Accounts SET Password = ? WHERE Staff_ID = ?", (new_pass, staff_id))
                    elif new_pin:
                        cursor.execute("UPDATE Staff_Accounts SET PIN = ? WHERE Staff_ID = ?", (new_pin, staff_id))
                    conn.commit()
                    conn.close()
                    feedback_msg = "Security Override: Staff access token passkey and PIN updated successfully."
                    alert_type = "success"

        # 4. DELETE STAFF ACCOUNT (TEAM TAB)
        elif action == 'delete_staff':
            target_tab = "team"
            staff_id = request.form.get('staff_id')
            if staff_id:
                conn = sqlite3.connect(client_db_path)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM Staff_Accounts WHERE Staff_ID = ?", (staff_id,))
                conn.commit()
                conn.close()
                feedback_msg = "Access terminated: Crew token stripped from active registers cleanly."
                alert_type = "warning"

        # 5. BACKUP DATABASE FILE (DATA TAB)
        elif action == 'backup_database':
            try:
                date_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                return send_file(
                    client_db_path,
                    as_attachment=True,
                    download_name=f"matrix_backup_{username}_{date_stamp}.db"
                )
            except Exception as e:
                feedback_msg = f"Error executing file packaging: {str(e)}"
                alert_type = "danger"
                target_tab = "data"

        # 6. RESTORE DATABASE FILE (DATA TAB)
        elif action == 'restore_database':
            target_tab = "data"
            uploaded_file = request.files.get('backup_file')
            if not uploaded_file or uploaded_file.filename == '':
                feedback_msg = "Error: No database backup archive file selected for transmission."
                alert_type = "danger"
            elif not uploaded_file.filename.endswith('.db'):
                feedback_msg = "Error Security Violation: Invalid payload file format. The system only accepts valid operational SQLite .db assets."
                alert_type = "danger"
            else:
                try:
                    uploaded_file.save(client_db_path)
                    conn = sqlite3.connect(client_db_path)
                    ensure_staff_table_exists(client_db_path)
                    heal_database_integrity(conn)
                    conn.close()
                    client_db.update_all_product_costs()
                    feedback_msg = "System Restoration Successful: The database file has been successfully hot-swapped."
                    alert_type = "success"
                except Exception as e:
                    feedback_msg = f"Restoration Fault during file overwrite sequencing: {str(e)}"
                    alert_type = "danger"

        # 7. BULK EXCEL (.xlsx) & CSV IMPORT (DATA TAB)
        elif action == 'bulk_import':
            target_tab = "data"
            target_table = request.form.get('import_target')
            duplicate_policy = request.form.get('duplicate_policy', 'skip_existing').strip().lower()
            if duplicate_policy not in ['skip_existing', 'update_prices_lock_units', 'overwrite_all']:
                duplicate_policy = 'skip_existing'

            uploaded_file = request.files.get('csv_file')
            
            if not uploaded_file or uploaded_file.filename == '':
                feedback_msg = "Error: No Excel or CSV file attached for upload."
                alert_type = "danger"
            else:
                try:
                    raw_bytes = uploaded_file.stream.read()
                    fname_lower = uploaded_file.filename.lower()

                    if fname_lower.endswith(('.xlsx', '.xls')):
                        df = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=0)
                    else:
                        decoded_text = None
                        for enc in ['utf-8-sig', 'utf-8', 'cp1252', 'latin-1', 'iso-8859-1']:
                            try:
                                decoded_text = raw_bytes.decode(enc)
                                break
                            except UnicodeDecodeError:
                                continue
                        if decoded_text is None:
                            decoded_text = raw_bytes.decode('utf-8', errors='replace')
                        stream = io.StringIO(decoded_text, newline=None)
                        df = pd.read_csv(stream)

                    df = df.dropna(how='all')
                    conn = sqlite3.connect(client_db_path, timeout=20.0)

                    # SCENARIO A: PRODUCT RECIPES (STRICT CASE-INSENSITIVE NAME + CARRY-DOWN)
                    if target_table == 'recipes':
                        col_map = {str(col).lower().strip().replace(' ', '_'): col for col in df.columns}
                        
                        pid_col = col_map.get('product_id') or col_map.get('prod_id')
                        pname_col = col_map.get('product_name') or col_map.get('product') or col_map.get('name')
                        iid_col = col_map.get('ingredient_id') or col_map.get('ing_id')
                        iname_col = col_map.get('ingredient_name') or col_map.get('ingredient') or col_map.get('item_name')
                        qty_col = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty') or col_map.get('amount')
                        unit_col = col_map.get('unit') or col_map.get('uom')

                        products_db = pd.read_sql("SELECT Product_ID, Product_Name FROM Products", conn)
                        ingredients_db = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name, Unit FROM Ingredients", conn)

                        prod_pairs = list(zip(products_db['Product_ID'], products_db['Product_Name']))
                        _, resolve_product_strict = build_strict_entity_resolver(prod_pairs)

                        ing_pairs = list(zip(ingredients_db['Ingredient_ID'], ingredients_db['Ingredient_Name']))
                        _, resolve_ingredient_strict = build_strict_entity_resolver(ing_pairs)
                        ing_id_to_default_unit = {
                            str(iid).strip(): str(u).strip()
                            for iid, u in zip(ingredients_db['Ingredient_ID'], ingredients_db['Unit'])
                            if pd.notna(u) and str(u).strip()
                        }

                        recipes_by_product = {}
                        skipped_rows = []
                        last_resolved_pid = None

                        for row_idx, row in df.iterrows():
                            raw_pid = str(row[pid_col]).strip() if pid_col and pd.notna(row.get(pid_col)) else ""
                            raw_pname = str(row[pname_col]).strip() if pname_col and pd.notna(row.get(pname_col)) else ""
                            if raw_pid.lower() in ['nan', 'none', 'null']: raw_pid = ""
                            if raw_pname.lower() in ['nan', 'none', 'null']: raw_pname = ""

                            raw_iid = str(row[iid_col]).strip() if iid_col and pd.notna(row.get(iid_col)) else ""
                            raw_iname = str(row[iname_col]).strip() if iname_col and pd.notna(row.get(iname_col)) else ""
                            if raw_iid.lower() in ['nan', 'none', 'null']: raw_iid = ""
                            if raw_iname.lower() in ['nan', 'none', 'null']: raw_iname = ""

                            if not raw_pid and not raw_pname and not raw_iid and not raw_iname:
                                continue

                            if not raw_pid and not raw_pname:
                                if last_resolved_pid:
                                    resolved_pid = last_resolved_pid
                                else:
                                    skipped_rows.append(f"Row {row_idx+2}: Missing Product Name/ID and no previous product to carry down.")
                                    continue
                            else:
                                resolved_pid = resolve_product_strict(raw_pid, raw_pname)
                                if not resolved_pid:
                                    last_resolved_pid = None
                                    skipped_rows.append(f"Row {row_idx+2}: Exact match not found for Product '{raw_pname or raw_pid}'.")
                                    continue
                                last_resolved_pid = resolved_pid

                            resolved_iid = resolve_ingredient_strict(raw_iid, raw_iname)
                            if not resolved_iid:
                                skipped_rows.append(f"Row {row_idx+2}: Exact match not found for Ingredient '{raw_iname or raw_iid}'.")
                                continue

                            qty_val = parse_clean_number(row.get(qty_col), 0.0) if qty_col else 0.0
                            if qty_val <= 0:
                                skipped_rows.append(f"Row {row_idx+2}: Invalid quantity ({qty_val}) for product {resolved_pid}")
                                continue

                            raw_unit = str(row[unit_col]).strip() if unit_col and pd.notna(row.get(unit_col)) else ""
                            if raw_unit.lower() in ['nan', 'none', 'null', '']:
                                unit_val = ing_id_to_default_unit.get(resolved_iid, 'pcs')
                            else:
                                unit_val = raw_unit

                            recipes_by_product.setdefault(resolved_pid, []).append({
                                'ingredient_id': resolved_iid,
                                'quantity': qty_val,
                                'unit': unit_val
                            })

                        if recipes_by_product:
                            existing_recipes = pd.read_sql("SELECT * FROM Recipes", conn)
                            updated_pids = list(recipes_by_product.keys())
                            
                            if not existing_recipes.empty:
                                existing_recipes = existing_recipes[~existing_recipes['Product_ID'].isin(updated_pids)]

                            new_rows = []
                            total_lines = 0
                            for pid, items in recipes_by_product.items():
                                for idx, item in enumerate(items, start=1):
                                    new_rows.append({
                                        'Recipe_ID': f"{pid}-REC{idx:03d}",
                                        'Product_ID': pid,
                                        'Ingredient_ID': item['ingredient_id'],
                                        'Quantity_Required': item['quantity'],
                                        'Unit': item['unit']
                                    })
                                    total_lines += 1

                            combined_recipes = pd.concat([existing_recipes, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else existing_recipes
                            combined_recipes.to_sql('Recipes', conn, if_exists='replace', index=False)
                            conn.commit()
                            conn.close()

                            client_db.update_all_product_costs()
                            feedback_msg = f"Successfully imported recipes for {len(recipes_by_product)} products ({total_lines} lines)."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                feedback_msg += f" Notice: {len(skipped_rows)} recipe line(s) skipped due to unmatched items."
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.close()
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                feedback_msg = f"Import Notice: All {len(skipped_rows)} rows skipped because exact item names were not found."
                            else:
                                feedback_msg = "Error: No valid recipe rows found in uploaded file."
                            alert_type = "danger"

                    # SCENARIO B: KITCHEN PREP RECIPES (STRICT CASE-INSENSITIVE NAME + CARRY-DOWN)
                    elif target_table == 'prep_recipes':
                        col_map = {str(col).lower().strip().replace(' ', '_'): col for col in df.columns}
                        
                        prepped_id_col = col_map.get('prepped_id') or col_map.get('prepped_ingredient_id') or col_map.get('prep_id')
                        prepped_name_col = col_map.get('prepped_name') or col_map.get('prepped_item') or col_map.get('prep_name')
                        raw_id_col = col_map.get('raw_ingredient_id') or col_map.get('raw_id') or col_map.get('ingredient_id')
                        raw_name_col = col_map.get('raw_ingredient_name') or col_map.get('raw_name') or col_map.get('ingredient_name')
                        qty_col = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty')
                        unit_col = col_map.get('unit') or col_map.get('uom')
                        yield_col = col_map.get('batch_yield') or col_map.get('yield') or col_map.get('output_yield')

                        ingredients_db = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name, Unit FROM Ingredients", conn)
                        ing_pairs = list(zip(ingredients_db['Ingredient_ID'], ingredients_db['Ingredient_Name']))
                        _, resolve_ingredient_strict = build_strict_entity_resolver(ing_pairs)
                        ing_id_to_default_unit = {
                            str(iid).strip(): str(u).strip()
                            for iid, u in zip(ingredients_db['Ingredient_ID'], ingredients_db['Unit'])
                            if pd.notna(u) and str(u).strip()
                        }

                        prep_recipes_by_item = {}
                        skipped_rows = []
                        last_resolved_pid = None
                        last_yield_val = 1.0

                        for row_idx, row in df.iterrows():
                            raw_pid = str(row[prepped_id_col]).strip() if prepped_id_col and pd.notna(row.get(prepped_id_col)) else ""
                            raw_pname = str(row[prepped_name_col]).strip() if prepped_name_col and pd.notna(row.get(prepped_name_col)) else ""
                            if raw_pid.lower() in ['nan', 'none', 'null']: raw_pid = ""
                            if raw_pname.lower() in ['nan', 'none', 'null']: raw_pname = ""

                            raw_iid = str(row[raw_id_col]).strip() if raw_id_col and pd.notna(row.get(raw_id_col)) else ""
                            raw_iname = str(row[raw_name_col]).strip() if raw_name_col and pd.notna(row.get(raw_name_col)) else ""
                            if raw_iid.lower() in ['nan', 'none', 'null']: raw_iid = ""
                            if raw_iname.lower() in ['nan', 'none', 'null']: raw_iname = ""

                            if not raw_pid and not raw_pname and not raw_iid and not raw_iname:
                                continue

                            row_yield_provided = False
                            row_yield_val = None
                            if yield_col and pd.notna(row.get(yield_col)) and str(row.get(yield_col)).strip() != "":
                                parsed_y = parse_clean_number(row.get(yield_col), 0.0)
                                if parsed_y > 0:
                                    row_yield_val = parsed_y
                                    row_yield_provided = True

                            if not raw_pid and not raw_pname:
                                if last_resolved_pid:
                                    resolved_pid = last_resolved_pid
                                    yield_val = row_yield_val if row_yield_provided else last_yield_val
                                else:
                                    skipped_rows.append(f"Row {row_idx+2}: Missing Prepped Name/ID and no previous prep item to carry down.")
                                    continue
                            else:
                                resolved_pid = resolve_ingredient_strict(raw_pid, raw_pname)
                                if not resolved_pid:
                                    last_resolved_pid = None
                                    skipped_rows.append(f"Row {row_idx+2}: Exact match not found for Prepped Item '{raw_pname or raw_pid}'.")
                                    continue
                                last_resolved_pid = resolved_pid
                                yield_val = row_yield_val if row_yield_provided else 1.0
                                last_yield_val = yield_val

                            resolved_iid = resolve_ingredient_strict(raw_iid, raw_iname)
                            if not resolved_iid:
                                skipped_rows.append(f"Row {row_idx+2}: Exact match not found for Raw Ingredient '{raw_iname or raw_iid}'.")
                                continue

                            qty_val = parse_clean_number(row.get(qty_col), 0.0) if qty_col else 0.0
                            if qty_val <= 0:
                                skipped_rows.append(f"Row {row_idx+2}: Invalid quantity ({qty_val}) for prepped item {resolved_pid}")
                                continue

                            raw_unit = str(row[unit_col]).strip() if unit_col and pd.notna(row.get(unit_col)) else ""
                            if raw_unit.lower() in ['nan', 'none', 'null', '']:
                                unit_val = ing_id_to_default_unit.get(resolved_iid, 'g')
                            else:
                                unit_val = raw_unit

                            if resolved_pid not in prep_recipes_by_item:
                                prep_recipes_by_item[resolved_pid] = {
                                    'yield': yield_val,
                                    'items': []
                                }
                            elif row_yield_provided and row_yield_val:
                                prep_recipes_by_item[resolved_pid]['yield'] = row_yield_val

                            prep_recipes_by_item[resolved_pid]['items'].append({
                                'raw_ingredient_id': resolved_iid,
                                'quantity': qty_val,
                                'unit': unit_val
                            })

                        if prep_recipes_by_item:
                            existing_prep_recipes = pd.read_sql("SELECT * FROM Prep_Recipes", conn)
                            updated_prep_ids = list(prep_recipes_by_item.keys())

                            if not existing_prep_recipes.empty:
                                existing_prep_recipes = existing_prep_recipes[~existing_prep_recipes['Prepped_Ingredient_ID'].isin(updated_prep_ids)]

                            new_prep_rows = []
                            total_lines = 0
                            for pid, data in prep_recipes_by_item.items():
                                batch_yield = data['yield']
                                for idx, item in enumerate(data['items'], start=1):
                                    new_prep_rows.append({
                                        'Prep_Recipe_ID': f"{pid}-PREP{idx:03d}",
                                        'Prepped_Ingredient_ID': pid,
                                        'Raw_Ingredient_ID': item['raw_ingredient_id'],
                                        'Quantity_Required': item['quantity'],
                                        'Unit': item['unit'],
                                        'Batch_Yield': batch_yield
                                    })
                                    total_lines += 1

                            combined_prep_recipes = pd.concat([existing_prep_recipes, pd.DataFrame(new_prep_rows)], ignore_index=True) if new_prep_rows else existing_prep_recipes
                            combined_prep_recipes.to_sql('Prep_Recipes', conn, if_exists='replace', index=False)
                            
                            heal_database_integrity(conn)
                            conn.commit()
                            conn.close()

                            client_db.update_all_product_costs()
                            feedback_msg = f"Successfully imported kitchen prep blueprints for {len(prep_recipes_by_item)} items ({total_lines} lines)."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                feedback_msg += f" Notice: {len(skipped_rows)} line(s) skipped due to unmatched items."
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.close()
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                feedback_msg = f"Import Notice: All {len(skipped_rows)} rows skipped because exact item names were not found."
                            else:
                                feedback_msg = "Error: No valid kitchen prep rows found in uploaded file."
                            alert_type = "danger"

                    # SCENARIO C: INGREDIENTS OR PRODUCTS SAFE UPSERT WITH 3-MODE DUPLICATE PROTECTION
                    else:
                        cursor = conn.cursor()
                        is_ingredients = (target_table == 'ingredients')
                        target_table_name = 'Ingredients' if is_ingredients else 'Products'
                        id_col = 'Ingredient_ID' if is_ingredients else 'Product_ID'
                        name_col = 'Ingredient_Name' if is_ingredients else 'Product_Name'
                        prefix = "ING" if is_ingredients else "PROD"
                        
                        cursor.execute(f"PRAGMA table_info({target_table_name})")
                        valid_cols = [row[1] for row in cursor.fetchall()]

                        id_to_type = {}
                        id_to_unit = {}
                        if is_ingredients:
                            cursor.execute("SELECT Ingredient_ID, Ingredient_Name, Ingredient_Type, Unit FROM Ingredients")
                            existing_rows = cursor.fetchall()
                            id_to_type = {r[0]: (r[2] or 'RAW') for r in existing_rows if r and r[0]}
                            id_to_unit = {r[0]: str(r[3] or '').strip().lower() for r in existing_rows if r and r[0]}
                            occupied_ids = set(id_to_type.keys())
                            ing_pairs = [(r[0], r[1]) for r in existing_rows]
                            valid_ids, resolve_existing = build_entity_resolver(ing_pairs)
                        else:
                            cursor.execute("SELECT Product_ID, Product_Name FROM Products")
                            existing_rows = cursor.fetchall()
                            occupied_ids = set(r[0] for r in existing_rows if r and r[0])
                            prod_pairs = [(r[0], r[1]) for r in existing_rows]
                            valid_ids, resolve_existing = build_entity_resolver(prod_pairs)

                        cursor.execute(f"SELECT {id_col} FROM {target_table_name} WHERE {id_col} LIKE '{prefix}%'")
                        existing_ids = [r[0] for r in cursor.fetchall() if r and r[0]]
                        nums = []
                        for eid in existing_ids:
                            try:
                                nums.append(int(eid.replace(prefix, '')))
                            except ValueError:
                                pass
                        next_seq_num = max(nums) + 1 if nums else 1

                        inserted_count = 0
                        updated_count = 0
                        skipped_count = 0
                        skipped_rows = []

                        for row_idx, row in df.iterrows():
                            row_dict = {k: v for k, v in row.items() if pd.notna(v)}
                            
                            name_val = str(row_dict.get(name_col, '')).strip()
                            if name_val.lower() in ['nan', 'none', 'null']:
                                name_val = ''

                            # AUTO-GENERATE PRODUCT NAME FROM PARENT_ITEM + (VARIANT_NAME) WHEN BLANK
                            if not is_ingredients:
                                parent_val = str(row_dict.get('Parent_Item', '')).strip()
                                variant_val = str(row_dict.get('Variant_Name', '')).strip()
                                if parent_val.lower() in ['nan', 'none', 'null']:
                                    parent_val = ''
                                if variant_val.lower() in ['nan', 'none', 'null']:
                                    variant_val = ''

                                if not name_val and parent_val:
                                    if variant_val and variant_val.lower() != 'regular':
                                        name_val = f"{parent_val} ({variant_val})"
                                    else:
                                        name_val = parent_val
                                    row_dict[name_col] = name_val

                                if not name_val:
                                    continue

                                if not parent_val:
                                    row_dict['Parent_Item'] = name_val
                                if not variant_val:
                                    row_dict['Variant_Name'] = 'Regular'
                                if not str(row_dict.get('Active', '')).strip():
                                    row_dict['Active'] = 'Yes'
                            else:
                                if not name_val:
                                    continue
                            
                            csv_id = str(row_dict.get(id_col, '')).strip()

                            if is_ingredients:
                                ing_type_val = str(row_dict.get('Ingredient_Type', 'RAW') or 'RAW').strip().upper()
                                p_cost = parse_clean_number(row_dict.get('Purchase_Cost', 0.0), 0.0)
                                p_size = parse_clean_number(row_dict.get('Pack_Size', 1.0), 1.0)
                                if p_size <= 0:
                                    p_size = 1.0
                                c_unit = parse_clean_number(row_dict.get('Cost_Per_Unit', 0.0), 0.0)

                                row_dict['Pack_Size'] = p_size
                                if ing_type_val == 'PREPPED':
                                    # Prepped items derive cost from Prep_Recipes, never from manual spreadsheet prices
                                    row_dict['Purchase_Cost'] = 0.0
                                    row_dict['Cost_Per_Unit'] = 0.0
                                elif p_cost > 0:
                                    row_dict['Purchase_Cost'] = p_cost
                                    row_dict['Cost_Per_Unit'] = round(p_cost / p_size, 4)
                                elif c_unit > 0:
                                    row_dict['Cost_Per_Unit'] = c_unit
                                    row_dict['Purchase_Cost'] = round(c_unit * p_size, 2)
                            
                            target_id = resolve_existing(csv_id, name_val)

                            if target_id:
                                # MODE 1: ADD NEW ONLY — SKIP EXISTING
                                if duplicate_policy == 'skip_existing':
                                    skipped_count += 1
                                    skipped_rows.append(
                                        f"Row {row_idx+2}: Skipped existing '{name_val}' ({target_id})."
                                    )
                                    continue

                                # MODE 2: UPDATE PRICES ONLY — LOCK UNITS
                                elif duplicate_policy == 'update_prices_lock_units':
                                    if is_ingredients:
                                        existing_unit = id_to_unit.get(target_id, '')
                                        uploaded_unit = str(row_dict.get('Unit', '') or '').strip().lower()
                                        if uploaded_unit and existing_unit and uploaded_unit != existing_unit:
                                            skipped_count += 1
                                            skipped_rows.append(
                                                f"Row {row_idx+2}: Unit mismatch on '{name_val}' ({target_id}) — kept '{existing_unit}', ignored '{uploaded_unit}'."
                                            )
                                            continue

                                        price_only_cols = ['Purchase_Cost', 'Pack_Size', 'Cost_Per_Unit', 'Purchase_Unit']
                                        update_cols = [k for k in price_only_cols if k in row_dict and k in valid_cols]
                                    else:
                                        update_cols = [k for k in ['Selling_Price'] if k in row_dict and k in valid_cols]

                                    if update_cols:
                                        set_clause = ", ".join([f"{k} = ?" for k in update_cols])
                                        update_values = tuple([row_dict[k] for k in update_cols] + [target_id])
                                        cursor.execute(f"UPDATE {target_table_name} SET {set_clause} WHERE {id_col} = ?", update_values)
                                        updated_count += 1
                                    else:
                                        skipped_count += 1
                                    continue

                                # MODE 3: OVERWRITE ALL (FULL SYNC)
                                else:
                                    if is_ingredients:
                                        is_prepped = (id_to_type.get(target_id) == 'PREPPED')
                                        if is_prepped and 'Ingredient_Type' in row_dict and row_dict['Ingredient_Type'] != 'PREPPED':
                                            del row_dict['Ingredient_Type']

                                    update_cols = [k for k in row_dict.keys() if k in valid_cols and k != id_col]
                                    if update_cols:
                                        set_clause = ", ".join([f"{k} = ?" for k in update_cols])
                                        update_values = tuple([row_dict[k] for k in update_cols] + [target_id])
                                        cursor.execute(f"UPDATE {target_table_name} SET {set_clause} WHERE {id_col} = ?", update_values)
                                        updated_count += 1

                            else:
                                # BRAND NEW ITEM: INSERT
                                if csv_id and csv_id in occupied_ids:
                                    target_id = f"{prefix}{next_seq_num:03d}"
                                    next_seq_num += 1
                                elif csv_id and csv_id.lower() not in ['nan', 'none', 'null', '']:
                                    target_id = csv_id
                                else:
                                    target_id = f"{prefix}{next_seq_num:03d}"
                                    next_seq_num += 1

                                row_dict[id_col] = target_id
                                occupied_ids.add(target_id)

                                if is_ingredients and 'Ingredient_Type' not in row_dict:
                                    row_dict['Ingredient_Type'] = 'RAW'

                                insert_data = {k: v for k, v in row_dict.items() if k in valid_cols}
                                cols = ", ".join(insert_data.keys())
                                placeholders = ", ".join(["?"] * len(insert_data))
                                values = tuple(insert_data.values())
                                cursor.execute(f"INSERT INTO {target_table_name} ({cols}) VALUES ({placeholders})", values)
                                inserted_count += 1

                        heal_database_integrity(conn)
                        conn.commit()
                        conn.close()

                        client_db.update_all_product_costs()
                        feedback_msg = f"Import Complete ({target_table_name}): {inserted_count} new added, {updated_count} updated, {skipped_count} skipped."
                        if skipped_rows:
                            store_cookie_safe_warnings(skipped_rows)
                            alert_type = "warning"
                        else:
                            alert_type = "success"

                except Exception as e:
                    feedback_msg = f"File Format Error: {str(e)}"
                    alert_type = "danger"

        # 8. DOWNLOAD COLOR-CODED EXCEL TEMPLATES WITH DROPDOWNS (DATA TAB)
        elif action == 'download_template':
            template_type = request.form.get('template_type')
            
            try:
                conn = sqlite3.connect(client_db_path)
                ref_lists = None

                if template_type == 'recipes':
                    df = pd.DataFrame(columns=[
                        'Product_ID', 'Product_Name', 'Ingredient_ID', 'Ingredient_Name', 'Quantity_Required', 'Unit'
                    ])
                    prods = pd.read_sql("SELECT Product_Name FROM Products WHERE UPPER(COALESCE(Active, 'YES')) = 'YES' ORDER BY Product_Name", conn)
                    ings = pd.read_sql("SELECT Ingredient_Name FROM Ingredients ORDER BY Ingredient_Name", conn)
                    ref_lists = {
                        'Products': [str(x).strip() for x in prods['Product_Name'].dropna().tolist() if str(x).strip()],
                        'Ingredients': [str(x).strip() for x in ings['Ingredient_Name'].dropna().tolist() if str(x).strip()]
                    }
                elif template_type == 'prep_recipes':
                    df = pd.DataFrame(columns=[
                        'Prepped_ID', 'Prepped_Name', 'Raw_Ingredient_ID', 'Raw_Ingredient_Name', 'Quantity_Required', 'Unit', 'Batch_Yield'
                    ])
                    preps = pd.read_sql("SELECT Ingredient_Name FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) = 'PREPPED' ORDER BY Ingredient_Name", conn)
                    raws = pd.read_sql("SELECT Ingredient_Name FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) != 'PREPPED' ORDER BY Ingredient_Name", conn)
                    ref_lists = {
                        'Prepped_Items': [str(x).strip() for x in preps['Ingredient_Name'].dropna().tolist() if str(x).strip()],
                        'Raw_Ingredients': [str(x).strip() for x in raws['Ingredient_Name'].dropna().tolist() if str(x).strip()]
                    }
                elif template_type == 'ingredients':
                    df = pd.read_sql("SELECT * FROM Ingredients LIMIT 0", conn)
                else:
                    df = pd.read_sql("SELECT * FROM Products LIMIT 0", conn)
                conn.close()
                
                buffer = build_styled_excel_buffer(df, template_type, ref_lists=ref_lists)
                filename = f"template_{template_type}_{username}.xlsx"
                return send_file(
                    buffer,
                    as_attachment=True,
                    download_name=filename,
                    mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
                )
            except Exception as e:
                feedback_msg = f"Template Generation Error: {str(e)}"
                alert_type = "danger"
                target_tab = "data"

        # 9. EXPORT COLOR-CODED EXCEL DATA WITH DROPDOWNS (DATA TAB)
        elif action == 'export_csv':
            export_target = request.form.get('export_target')
            
            try:
                conn = sqlite3.connect(client_db_path)
                ref_lists = None

                if export_target == 'recipes':
                    query = """
                        SELECT 
                            r.Product_ID,
                            COALESCE(p.Product_Name, r.Product_ID) AS Product_Name,
                            r.Ingredient_ID,
                            COALESCE(i.Ingredient_Name, r.Ingredient_ID) AS Ingredient_Name,
                            r.Quantity_Required,
                            r.Unit
                        FROM Recipes r
                        LEFT JOIN Products p ON r.Product_ID = p.Product_ID
                        LEFT JOIN Ingredients i ON r.Ingredient_ID = i.Ingredient_ID
                        ORDER BY r.Product_ID, r.Ingredient_ID
                    """
                    df = pd.read_sql(query, conn)
                    prods = pd.read_sql("SELECT Product_Name FROM Products WHERE UPPER(COALESCE(Active, 'YES')) = 'YES' ORDER BY Product_Name", conn)
                    ings = pd.read_sql("SELECT Ingredient_Name FROM Ingredients ORDER BY Ingredient_Name", conn)
                    ref_lists = {
                        'Products': [str(x).strip() for x in prods['Product_Name'].dropna().tolist() if str(x).strip()],
                        'Ingredients': [str(x).strip() for x in ings['Ingredient_Name'].dropna().tolist() if str(x).strip()]
                    }
                    conn.close()
                    if not df.empty and 'Quantity_Required' in df.columns:
                        df['Quantity_Required'] = pd.to_numeric(df['Quantity_Required'], errors='coerce').fillna(0.0)

                elif export_target == 'prep_recipes':
                    query = """
                        SELECT 
                            pr.Prepped_Ingredient_ID AS Prepped_ID,
                            COALESCE(i_prep.Ingredient_Name, pr.Prepped_Ingredient_ID) AS Prepped_Name,
                            pr.Raw_Ingredient_ID,
                            COALESCE(i_raw.Ingredient_Name, pr.Raw_Ingredient_ID) AS Raw_Ingredient_Name,
                            pr.Quantity_Required,
                            pr.Unit,
                            pr.Batch_Yield
                        FROM Prep_Recipes pr
                        LEFT JOIN Ingredients i_prep ON pr.Prepped_Ingredient_ID = i_prep.Ingredient_ID
                        LEFT JOIN Ingredients i_raw ON pr.Raw_Ingredient_ID = i_raw.Ingredient_ID
                        ORDER BY pr.Prepped_Ingredient_ID, pr.Raw_Ingredient_ID
                    """
                    df = pd.read_sql(query, conn)
                    preps = pd.read_sql("SELECT Ingredient_Name FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) = 'PREPPED' ORDER BY Ingredient_Name", conn)
                    raws = pd.read_sql("SELECT Ingredient_Name FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) != 'PREPPED' ORDER BY Ingredient_Name", conn)
                    ref_lists = {
                        'Prepped_Items': [str(x).strip() for x in preps['Ingredient_Name'].dropna().tolist() if str(x).strip()],
                        'Raw_Ingredients': [str(x).strip() for x in raws['Ingredient_Name'].dropna().tolist() if str(x).strip()]
                    }
                    conn.close()
                    if not df.empty:
                        df['Quantity_Required'] = pd.to_numeric(df['Quantity_Required'], errors='coerce').fillna(0.0)
                        df['Batch_Yield'] = pd.to_numeric(df['Batch_Yield'], errors='coerce').fillna(1.0)

                elif export_target == 'ingredients':
                    df = pd.read_sql("SELECT * FROM Ingredients", conn)
                    conn.close()
                else:
                    df = pd.read_sql("SELECT * FROM Products", conn)
                    conn.close()
                
                buffer = build_styled_excel_buffer(df, export_target, ref_lists=ref_lists)
                filename = f"export_{export_target}_{username}_{datetime.now().strftime('%Y%m%d')}.xlsx"
                return send_file(
                    buffer,
                    as_attachment=True,
                    download_name=filename,
                    mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
                )
            except Exception as e:
                feedback_msg = f"Export Error: {str(e)}"
                alert_type = "danger"
                target_tab = "data"

        # 10. SELECTIVE RESET (DATA TAB)
        elif action == 'reset_database':
            target_tab = "data"
            confirm_input = request.form.get('secure_reset_token', '').strip().upper()
            if confirm_input == 'RESET':
                try:
                    conn = sqlite3.connect(client_db_path)
                    cursor = conn.cursor()
                    
                    tables_to_wipe = []
                    wiped_categories = []
                    
                    if request.form.get('wipe_transactions'):
                        tables_to_wipe.extend(['Sales', 'Inventory_Log', 'Inventory_Audit_Log', 'Expenses', 'Cash_Drawer_Logs'])
                        wiped_categories.append("Operational Activity Logs")
                        
                    if request.form.get('wipe_recipes'):
                        tables_to_wipe.extend(['Recipes', 'Prep_Recipes', 'Modifier_Recipes'])
                        wiped_categories.append("Linked Product Recipes & Kitchen Prep Sub-Recipes")
                        
                    if request.form.get('wipe_ingredients'):
                        tables_to_wipe.extend(['Ingredients'])
                        wiped_categories.append("Raw Material Ingredients List")
                        
                    if request.form.get('wipe_products'):
                        tables_to_wipe.extend(['Products', 'Modifiers', 'Modifier_Groups', 'Product_Modifiers'])
                        wiped_categories.append("Retail Finished Menu Product Catalogs & Modifiers")
                    
                    if not tables_to_wipe:
                        feedback_msg = "Maintenance Notice: Deletion sweep aborted because no data components were selected."
                        alert_type = "danger"
                        conn.close()
                    else:
                        for table in tables_to_wipe:
                            cursor.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
                            if cursor.fetchone():
                                cursor.execute(f"DELETE FROM {table}")
                        
                        conn.commit()
                        conn.isolation_level = None
                        cursor.execute("VACUUM")
                        conn.close()
                        
                        client_db.update_all_product_costs()
                        feedback_msg = f"Targeted Clean Sweep Complete: Cleared records from selected sectors: {', '.join(wiped_categories)}."
                        alert_type = "warning"
                except Exception as e:
                    feedback_msg = f"Maintenance Error pruning target schema configurations: {str(e)}"
                    alert_type = "danger"
            else:
                feedback_msg = "Safety Cancel: Database reset aborted. You must type the keyword 'RESET' exactly to clear storage tables."
                alert_type = "danger"

        # 11. SAVE INVENTORY & CASH AUDIT GOVERNANCE POLICY WITH MASTER PIN (GOVERNANCE TAB)
        elif action == 'save_audit_policy':
            target_tab = "governance"
            enforce_blind_count = 'yes' if request.form.get('enforce_blind_count') == 'yes' else 'no'
            enforce_blind_till = 'yes' if request.form.get('enforce_blind_till') == 'yes' else 'no'
            
            master_pin = request.form.get('master_admin_pin', '').strip()
            if not master_pin or not master_pin.isdigit() or len(master_pin) < 4 or len(master_pin) > 6:
                master_pin = '9999'

            try:
                alert_pct = float(request.form.get('variance_alert_pct', 2.0) or 2.0)
                if alert_pct < 0:
                    alert_pct = 0.0
            except (ValueError, TypeError):
                alert_pct = 2.0
                
            try:
                alert_val = float(request.form.get('variance_alert_value', 100.0) or 100.0)
                if alert_val < 0:
                    alert_val = 0.0
            except (ValueError, TypeError):
                alert_val = 100.0

            ensure_store_settings_exist(client_db_path, username)
            conn = sqlite3.connect(client_db_path)
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('enforce_blind_count', ?)", (enforce_blind_count,))
            cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('enforce_blind_till', ?)", (enforce_blind_till,))
            cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('master_admin_pin', ?)", (master_pin,))
            cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('variance_alert_pct', ?)", (str(alert_pct),))
            cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('variance_alert_value', ?)", (str(alert_val),))
            conn.commit()
            conn.close()

            feedback_msg = f"Success: Audit Governance & Master Security PIN ({master_pin}) saved successfully."
            alert_type = "success"

        # 12. SAVE THERMAL RECEIPT TEMPLATE & PRINTER HARDWARE CONFIG (RECEIPT TAB)
        elif action == 'save_receipt_config':
            target_tab = "receipt"
            receipt_header_name = request.form.get('receipt_header_name', '').strip()
            receipt_tagline = request.form.get('receipt_tagline', '').strip()
            receipt_address = request.form.get('receipt_address', '').strip()
            receipt_contact = request.form.get('receipt_contact', '').strip()
            receipt_tin = request.form.get('receipt_tin', '').strip()
            receipt_title = request.form.get('receipt_title', '').strip()
            receipt_footer = request.form.get('receipt_footer', '').strip()
            receipt_wifi = request.form.get('receipt_wifi', '').strip()
            receipt_policy_note = request.form.get('receipt_policy_note', '').strip()
            receipt_width = request.form.get('receipt_width', '80mm').strip()
            try:
                receipt_feed_lines = int(request.form.get('receipt_feed_lines', 4) or 4)
                if receipt_feed_lines < 1:
                    receipt_feed_lines = 1
                elif receipt_feed_lines > 10:
                    receipt_feed_lines = 10
            except (ValueError, TypeError):
                receipt_feed_lines = 4

            receipt_show_tin = 'yes' if request.form.get('receipt_show_tin') == 'yes' else 'no'
            receipt_show_wifi = 'yes' if request.form.get('receipt_show_wifi') == 'yes' else 'no'
            receipt_show_signature = 'yes' if request.form.get('receipt_show_signature') == 'yes' else 'no'

            receipt_settings_data = {
                'receipt_header_name': receipt_header_name or username.upper(),
                'receipt_tagline': receipt_tagline,
                'receipt_address': receipt_address,
                'receipt_contact': receipt_contact,
                'receipt_tin': receipt_tin,
                'receipt_title': receipt_title or 'OFFICIAL ACKNOWLEDGMENT RECEIPT',
                'receipt_footer': receipt_footer,
                'receipt_wifi': receipt_wifi,
                'receipt_policy_note': receipt_policy_note,
                'receipt_width': receipt_width,
                'receipt_feed_lines': str(receipt_feed_lines),
                'receipt_show_tin': receipt_show_tin,
                'receipt_show_wifi': receipt_show_wifi,
                'receipt_show_signature': receipt_show_signature
            }

            ensure_store_settings_exist(client_db_path, username)
            conn = sqlite3.connect(client_db_path)
            cursor = conn.cursor()
            for k, v in receipt_settings_data.items():
                cursor.execute("INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES (?, ?)", (k, v))
            conn.commit()
            conn.close()

            feedback_msg = "Success: Thermal Receipt Template & Printer Hardware configuration saved successfully."
            alert_type = "success"

        return redirect(f"/portal/{username}/settings?tab={target_tab}&msg={feedback_msg}&alert_type={alert_type}")

    # ===== GET METHOD: HEAL INTEGRITY & RETRIEVE NOTICES =====
    conn = sqlite3.connect(client_db_path)
    heal_database_integrity(conn)
    staff_df = pd.read_sql("SELECT * FROM Staff_Accounts", conn)
    conn.close()
    
    staff_list = staff_df.to_dict(orient='records') if not staff_df.empty else []
    skipped_errors = session.pop('skipped_errors', None)
    store_settings = get_store_settings(client_db_path, username)

    current_tab = request.args.get('tab', 'receipt').lower().strip()
    if current_tab not in ['receipt', 'governance', 'team', 'data']:
        current_tab = 'receipt'

    return render_template(
        'settings.html', 
        username=username, 
        current_tab=current_tab,
        msg=request.args.get('msg', feedback_msg),
        alert_type=request.args.get('alert_type', alert_type),
        staff_members=staff_list,
        skipped_errors=skipped_errors,
        store_settings=store_settings
    )