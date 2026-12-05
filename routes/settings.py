# routes/settings.py - Enterprise Settings Engine with Sub-Tab Routing, Color-Coded Excel/CSV Sync, Prep_Notes & Procedures Tab Support, Clickable Dropdowns, Safe Auto-Matching, Interactive Fix & Confirm Staging, 3-Mode Duplicate Protection, Cookie-Safe Warnings & Master Security PIN
from flask import Blueprint, request, redirect, session, render_template, send_file
from modules.database import InventoryDB
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from difflib import SequenceMatcher
import sqlite3
import pandas as pd
from datetime import datetime
import json
import os
import io
import re

settings_bp = Blueprint('settings', __name__)

USER_DB_PATH = "data/users.db"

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
        'Product_Name', 'Ingredient_Name', 'Quantity_Required', 'Unit', 'Prep_Notes'
    },
    'prep_recipes': {
        'Prepped_Name', 'Raw_Ingredient_Name', 'Quantity_Required', 'Unit', 'Batch_Yield', 'Prep_Notes'
    },
    'procedures': {
        'Product_Name', 'Prepped_Name', 'Description', 'Storage', 'Shelf_Life', 'Prep_Time', 'Step_No', 'Instruction'
    }
}

def ensure_prep_notes_columns(conn):
    """Safely adds Prep_Notes column to Recipes and Prep_Recipes if missing."""
    cursor = conn.cursor()
    for tbl in ('Recipes', 'Prep_Recipes'):
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
        if cursor.fetchone():
            cursor.execute(f"PRAGMA table_info({tbl})")
            cols = {row[1] for row in cursor.fetchall()}
            if 'Prep_Notes' not in cols:
                cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN Prep_Notes TEXT DEFAULT ''")
    conn.commit()

def ensure_recipe_guides_table(conn):
    """Ensures Recipe_Guides table exists with all required columns."""
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Recipe_Guides (
            Target_ID TEXT PRIMARY KEY,
            Recipe_Type TEXT DEFAULT 'product',
            Description TEXT DEFAULT '',
            Procedures TEXT DEFAULT '',
            Image_Path TEXT DEFAULT '',
            Storage TEXT DEFAULT '',
            Shelf_Life TEXT DEFAULT '',
            Prep_Time TEXT DEFAULT '',
            Steps_JSON TEXT DEFAULT '[]'
        )
    """)
    cursor.execute("PRAGMA table_info(Recipe_Guides)")
    existing_cols = {row[1] for row in cursor.fetchall()}
    for col, col_def in {
        'Description': "TEXT DEFAULT ''",
        'Storage': "TEXT DEFAULT ''",
        'Shelf_Life': "TEXT DEFAULT ''",
        'Prep_Time': "TEXT DEFAULT ''",
        'Steps_JSON': "TEXT DEFAULT '[]'"
    }.items():
        if col not in existing_cols:
            cursor.execute(f"ALTER TABLE Recipe_Guides ADD COLUMN {col} {col_def}")
    conn.commit()

def get_pending_import_path(username):
    os.makedirs("data", exist_ok=True)
    return os.path.join("data", f"pending_import_{username}.json")

def clear_pending_import(username):
    path = get_pending_import_path(username)
    if os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass

def store_cookie_safe_warnings(skipped_rows, max_items=15):
    if not skipped_rows:
        session.pop('skipped_errors', None)
        return
    trimmed = [str(msg)[:140] for msg in skipped_rows[:max_items]]
    remaining = len(skipped_rows) - max_items
    if remaining > 0:
        trimmed.append(f"...and {remaining} more row(s) skipped under the same policy.")
    session['skipped_errors'] = trimmed

def parse_clean_number(val, default=0.0):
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

def clean_note_text(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ('nan', 'none', 'null') else s

def normalize_text_key(text):
    if not text or pd.isna(text):
        return ""
    s = str(text).strip().lower()
    s = re.sub(r'[\-_–—\(\)\[\]:/\\,]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()

def singularize_word(word):
    if len(word) <= 3:
        return word
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if word.endswith('oes') and len(word) > 4:
        return word[:-2]
    if word.endswith('s') and not word.endswith('ss') and not word.endswith('us'):
        return word[:-1]
    return word

def token_sorted_key(text):
    norm = normalize_text_key(text)
    if not norm:
        return ""
    return " ".join(sorted(norm.split()))

def singular_token_sorted_key(text):
    norm = normalize_text_key(text)
    if not norm:
        return ""
    tokens = [singularize_word(w) for w in norm.split()]
    return " ".join(sorted(tokens))

def alphanumeric_text_key(text):
    if not text or pd.isna(text):
        return ""
    return re.sub(r'[^a-zA-Z0-9]', '', str(text).lower())

def build_entity_resolver(id_name_pairs):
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

def build_safe_recipe_resolver(id_name_pairs):
    valid_ids = set()
    exact_map = {}
    norm_map = {}
    token_map = {}
    singular_token_map = {}

    for item_id, name in id_name_pairs:
        if not item_id or pd.isna(item_id):
            continue
        iid = str(item_id).strip()
        valid_ids.add(iid)
        if name and pd.notna(name):
            n = str(name).strip()
            exact_map.setdefault(n.lower(), iid)
            norm_map.setdefault(normalize_text_key(n), iid)
            token_map.setdefault(token_sorted_key(n), iid)
            singular_token_map.setdefault(singular_token_sorted_key(n), iid)

    def resolve_safe(val_id, val_name):
        if val_id and pd.notna(val_id):
            id_clean = str(val_id).strip()
            if id_clean in valid_ids:
                return id_clean

        for cand in [val_name, val_id]:
            if not cand or pd.isna(cand):
                continue
            c = str(cand).strip()
            if not c or c.lower() in ['nan', 'none', 'null']:
                continue
            if c.lower() in exact_map:
                return exact_map[c.lower()]
            if normalize_text_key(c) in norm_map:
                return norm_map[normalize_text_key(c)]
            if token_sorted_key(c) in token_map:
                return token_map[token_sorted_key(c)]
            if singular_token_sorted_key(c) in singular_token_map:
                return singular_token_map[singular_token_sorted_key(c)]

        return None

    return valid_ids, resolve_safe

def find_best_suggestion(raw_name, id_name_pairs):
    q_norm = normalize_text_key(raw_name)
    q_alpha = alphanumeric_text_key(raw_name)
    if not q_norm:
        return None, "", 0.0

    best_id = None
    best_name = ""
    best_score = 0.0

    for iid, name in id_name_pairs:
        if not iid or not name or pd.isna(name):
            continue
        n_str = str(name).strip()
        s1 = SequenceMatcher(None, q_norm, normalize_text_key(n_str)).ratio()
        s2 = SequenceMatcher(None, q_alpha, alphanumeric_text_key(n_str)).ratio()
        score = max(s1, s2)
        if score > best_score:
            best_score = score
            best_id = str(iid).strip()
            best_name = n_str

    if best_score >= 0.55:
        return best_id, best_name, round(best_score * 100, 1)
    return None, "", 0.0

def commit_recipes_to_db(conn, recipes_by_product):
    ensure_prep_notes_columns(conn)
    existing_recipes = pd.read_sql("SELECT * FROM Recipes", conn)
    if 'Prep_Notes' not in existing_recipes.columns:
        existing_recipes['Prep_Notes'] = ''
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
                'Unit': item['unit'],
                'Prep_Notes': clean_note_text(item.get('prep_note', ''))
            })
            total_lines += 1

    combined = pd.concat([existing_recipes, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else existing_recipes
    combined.to_sql('Recipes', conn, if_exists='replace', index=False)
    return len(recipes_by_product), total_lines

def commit_prep_recipes_to_db(conn, prep_recipes_by_item):
    ensure_prep_notes_columns(conn)
    existing_prep = pd.read_sql("SELECT * FROM Prep_Recipes", conn)
    if 'Prep_Notes' not in existing_prep.columns:
        existing_prep['Prep_Notes'] = ''
    updated_pids = list(prep_recipes_by_item.keys())
    if not existing_prep.empty:
        existing_prep = existing_prep[~existing_prep['Prepped_Ingredient_ID'].isin(updated_pids)]

    new_rows = []
    total_lines = 0
    for pid, data in prep_recipes_by_item.items():
        batch_yield = data['yield']
        for idx, item in enumerate(data['items'], start=1):
            new_rows.append({
                'Prep_Recipe_ID': f"{pid}-PREP{idx:03d}",
                'Prepped_Ingredient_ID': pid,
                'Raw_Ingredient_ID': item['raw_ingredient_id'],
                'Quantity_Required': item['quantity'],
                'Unit': item['unit'],
                'Batch_Yield': batch_yield,
                'Prep_Notes': clean_note_text(item.get('prep_note', ''))
            })
            total_lines += 1

    combined = pd.concat([existing_prep, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else existing_prep
    combined.to_sql('Prep_Recipes', conn, if_exists='replace', index=False)
    return len(prep_recipes_by_item), total_lines

def import_procedures_sheet(conn, raw_bytes, target_table, resolver_fn):
    """Reads an optional 'Procedures' tab from an uploaded .xlsx file and updates Recipe_Guides while preserving existing photos."""
    try:
        xls = pd.ExcelFile(io.BytesIO(raw_bytes))
    except Exception:
        return 0

    proc_sheet_name = next((s for s in xls.sheet_names if str(s).strip().lower() == 'procedures'), None)
    if not proc_sheet_name:
        return 0

    df_p = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=proc_sheet_name).dropna(how='all')
    if df_p.empty:
        return 0

    ensure_recipe_guides_table(conn)
    col_map = {str(c).lower().strip().replace(' ', '_'): c for c in df_p.columns}

    if target_table == 'recipes':
        id_col = col_map.get('product_id') or col_map.get('prod_id')
        name_col = col_map.get('product_name') or col_map.get('product') or col_map.get('name')
    else:
        id_col = col_map.get('prepped_id') or col_map.get('prepped_ingredient_id') or col_map.get('prep_id')
        name_col = col_map.get('prepped_name') or col_map.get('prepped_item') or col_map.get('prep_name')

    desc_col = col_map.get('description')
    storage_col = col_map.get('storage')
    shelf_col = col_map.get('shelf_life')
    time_col = col_map.get('prep_time')
    inst_col = col_map.get('instruction') or col_map.get('step') or col_map.get('procedure') or col_map.get('procedures')

    grouped = {}
    last_tid = None

    for _, row in df_p.iterrows():
        raw_id = clean_note_text(row.get(id_col)) if id_col else ""
        raw_name = clean_note_text(row.get(name_col)) if name_col else ""

        if not raw_id and not raw_name:
            tid = last_tid
        else:
            tid = resolver_fn(raw_id, raw_name)
            last_tid = tid

        if not tid:
            continue

        entry = grouped.setdefault(tid, {
            'description': '',
            'storage': '',
            'shelf_life': '',
            'prep_time': '',
            'steps': []
        })

        if desc_col and clean_note_text(row.get(desc_col)):
            entry['description'] = clean_note_text(row.get(desc_col))
        if storage_col and clean_note_text(row.get(storage_col)):
            entry['storage'] = clean_note_text(row.get(storage_col))
        if shelf_col and clean_note_text(row.get(shelf_col)):
            entry['shelf_life'] = clean_note_text(row.get(shelf_col))
        if time_col and clean_note_text(row.get(time_col)):
            entry['prep_time'] = clean_note_text(row.get(time_col))

        inst_txt = clean_note_text(row.get(inst_col)) if inst_col else ""
        if inst_txt:
            entry['steps'].append(inst_txt)

    cursor = conn.cursor()
    updated_guides = 0
    for tid, data in grouped.items():
        if not data['steps'] and not data['description'] and not data['storage'] and not data['shelf_life'] and not data['prep_time']:
            continue

        cursor.execute(
            "SELECT Recipe_Type, Description, Procedures, Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON FROM Recipe_Guides WHERE Target_ID = ?",
            (str(tid),)
        )
        existing = cursor.fetchone()

        r_type = existing[0] if existing and existing[0] else ('prep' if target_table == 'prep_recipes' else 'product')
        final_desc = data['description'] if data['description'] else (existing[1] if existing else '')
        final_img = existing[3] if existing else ''
        final_storage = data['storage'] if data['storage'] else (existing[4] if existing else '')
        final_shelf = data['shelf_life'] if data['shelf_life'] else (existing[5] if existing else '')
        final_time = data['prep_time'] if data['prep_time'] else (existing[6] if existing else '')

        existing_steps = []
        if existing and existing[7]:
            try:
                existing_steps = json.loads(existing[7])
            except Exception:
                existing_steps = []

        if data['steps']:
            final_procs = "\n".join(data['steps'])
            new_steps_json_list = []
            for idx, txt in enumerate(data['steps']):
                preserved_img = existing_steps[idx].get('image', '') if idx < len(existing_steps) and isinstance(existing_steps[idx], dict) else ''
                new_steps_json_list.append({'text': txt, 'image': preserved_img})
            final_steps_json = json.dumps(new_steps_json_list)
        else:
            final_procs = existing[2] if existing else ''
            final_steps_json = existing[7] if existing else '[]'

        cursor.execute("""
            INSERT OR REPLACE INTO Recipe_Guides
            (Target_ID, Recipe_Type, Description, Procedures, Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            str(tid), r_type, final_desc, final_procs, final_img,
            final_storage, final_shelf, final_time, final_steps_json
        ))
        updated_guides += 1

    conn.commit()
    return updated_guides

def build_procedures_export_df(conn, export_target):
    """Builds the vertical Procedures DataFrame (one row per step) for Menu Recipes or Kitchen Prep exports."""
    ensure_recipe_guides_table(conn)
    cursor = conn.cursor()
    cursor.execute("SELECT Target_ID, Description, Procedures, Storage, Shelf_Life, Prep_Time, Steps_JSON FROM Recipe_Guides")
    guides_map = {str(r[0]): r for r in cursor.fetchall()}

    rows = []
    if export_target == 'recipes':
        prods = pd.read_sql("SELECT Product_ID, Product_Name FROM Products WHERE UPPER(COALESCE(Active, 'YES')) = 'YES' ORDER BY Product_Name", conn)
        for _, p in prods.iterrows():
            pid = str(p['Product_ID'])
            pname = str(p['Product_Name'])
            g = guides_map.get(pid)
            desc = (g[1] or '') if g else ''
            procs = [ln.strip() for ln in str(g[2] or '').splitlines() if ln.strip()] if g else []
            if procs:
                for idx, step_txt in enumerate(procs, start=1):
                    rows.append({
                        'Product_ID': pid if idx == 1 else '',
                        'Product_Name': pname if idx == 1 else '',
                        'Description': desc if idx == 1 else '',
                        'Step_No': idx,
                        'Instruction': step_txt
                    })
            elif desc:
                rows.append({
                    'Product_ID': pid,
                    'Product_Name': pname,
                    'Description': desc,
                    'Step_No': 1,
                    'Instruction': ''
                })
        return pd.DataFrame(rows, columns=['Product_ID', 'Product_Name', 'Description', 'Step_No', 'Instruction'])
    else:
        preps = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) = 'PREPPED' ORDER BY Ingredient_Name", conn)
        for _, p in preps.iterrows():
            pid = str(p['Ingredient_ID'])
            pname = str(p['Ingredient_Name'])
            g = guides_map.get(pid)
            storage = (g[3] or '') if g else ''
            shelf = (g[4] or '') if g else ''
            ptime = (g[5] or '') if g else ''
            steps = []
            if g and g[6]:
                try:
                    parsed = json.loads(g[6])
                    if isinstance(parsed, list):
                        steps = [s.get('text', '').strip() for s in parsed if isinstance(s, dict) and s.get('text', '').strip()]
                except Exception:
                    pass
            if not steps and g and g[2]:
                steps = [ln.strip() for ln in str(g[2]).splitlines() if ln.strip()]

            if steps:
                for idx, step_txt in enumerate(steps, start=1):
                    rows.append({
                        'Prepped_ID': pid if idx == 1 else '',
                        'Prepped_Name': pname if idx == 1 else '',
                        'Storage': storage if idx == 1 else '',
                        'Shelf_Life': shelf if idx == 1 else '',
                        'Prep_Time': ptime if idx == 1 else '',
                        'Step_No': idx,
                        'Instruction': step_txt
                    })
            elif storage or shelf or ptime:
                rows.append({
                    'Prepped_ID': pid,
                    'Prepped_Name': pname,
                    'Storage': storage,
                    'Shelf_Life': shelf,
                    'Prep_Time': ptime,
                    'Step_No': 1,
                    'Instruction': ''
                })
        return pd.DataFrame(rows, columns=['Prepped_ID', 'Prepped_Name', 'Storage', 'Shelf_Life', 'Prep_Time', 'Step_No', 'Instruction'])

def build_styled_excel_buffer(df, data_type, ref_lists=None, procedures_df=None):
    """Generates a color-coded .xlsx workbook with Data, optional Procedures tab, Reference_List dropdowns, and Instructions."""
    buffer = io.BytesIO()
    editable_set = EDITABLE_COLUMNS_MAP.get(data_type, set())
    proc_editable_set = EDITABLE_COLUMNS_MAP.get('procedures', set())

    green_header_fill = PatternFill(start_color='166534', end_color='166534', fill_type='solid')
    green_cell_fill = PatternFill(start_color='F0FDF4', end_color='F0FDF4', fill_type='solid')
    gray_header_fill = PatternFill(start_color='475569', end_color='475569', fill_type='solid')
    gray_cell_fill = PatternFill(start_color='F1F5F9', end_color='F1F5F9', fill_type='solid')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    cell_font = Font(name='Calibri', size=11, color='111827')
    thin_side = Side(style='thin', color='CBD5E1')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    def style_worksheet(ws, frame, edit_cols):
        max_styled_row = max(len(frame) + 1, 51)
        col_letters = {}
        for col_idx, col_name in enumerate(frame.columns, start=1):
            is_ed = col_name in edit_cols
            h_cell = ws.cell(row=1, column=col_idx)
            h_cell.fill = green_header_fill if is_ed else gray_header_fill
            h_cell.font = header_font
            h_cell.alignment = Alignment(horizontal='center', vertical='center')
            h_cell.border = cell_border

            max_len = len(str(col_name))
            for r_idx in range(2, max_styled_row + 1):
                c = ws.cell(row=r_idx, column=col_idx)
                c.fill = green_cell_fill if is_ed else gray_cell_fill
                c.font = cell_font
                c.border = cell_border
                if c.value is not None:
                    max_len = max(max_len, len(str(c.value)))

            col_letter = get_column_letter(col_idx)
            col_letters[col_name] = col_letter
            width_cap = 65 if col_name == 'Instruction' else 40
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 16), width_cap)

        ws.row_dimensions[1].height = 24
        ws.freeze_panes = 'A2'
        return col_letters

    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Data', index=False)
        ws = writer.sheets['Data']
        col_letter_map = style_worksheet(ws, df, editable_set)
        max_dropdown_row = max(len(df) + 100, 200)

        ws_proc = None
        proc_letter_map = {}
        if procedures_df is not None:
            procedures_df.to_excel(writer, sheet_name='Procedures', index=False)
            ws_proc = writer.sheets['Procedures']
            proc_letter_map = style_worksheet(ws_proc, procedures_df, proc_editable_set)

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

                for r_cidx, _ in enumerate(ref_df.columns, start=1):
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

                if ws_proc is not None and dropdown_bindings:
                    p_col, p_ref_key, p_ref_letter = dropdown_bindings[0]
                    p_count = len(ref_lists.get(p_ref_key, []))
                    if p_col in proc_letter_map and p_count > 0:
                        dv_p = DataValidation(
                            type="list",
                            formula1=f"=Reference_List!${p_ref_letter}$2:${p_ref_letter}${p_count + 1}",
                            allow_blank=True
                        )
                        ws_proc.add_data_validation(dv_p)
                        pl = proc_letter_map[p_col]
                        dv_p.add(f"{pl}2:{pl}{max_dropdown_row}")

        inst_rows = [
            ['COLOR GUIDE', 'MEANING', 'WHAT TO DO'],
            ['GREEN COLUMNS', 'Manual Entry / Editable', 'Fill out or pick from the dropdown menu in these columns.'],
            ['GRAY COLUMNS', 'Auto-Filled / System Calculated', 'DO NOT EDIT. Leave blank for new items; the app auto-fills IDs and costs on upload.'],
            ['', '', ''],
            ['IMPORTANT RULES', '', ''],
            ['1. Do not rename headers', 'Keep Row 1 column names on Data and Procedures tabs exactly as they are.', ''],
            ['2. Upload directly', 'Save this Excel (.xlsx) file and upload it directly in Settings -> Bulk Excel & CSV Data Sync.', ''],
            ['3. Carry-Down Shortcut', 'Enter Product_Name (or Prepped_Name) on the first row only and leave blank for the remaining rows underneath.', ''],
            ['4. Procedures Tab', 'Write one preparation step per row on the Procedures tab. Existing dish and step photos are preserved automatically on upload.', '']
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

def ensure_store_settings_exist(client_db_path, username="STORE"):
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
    ensure_store_settings_exist(client_db_path, username)
    conn = sqlite3.connect(client_db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT Setting_Key, Setting_Value FROM Store_Settings")
    settings_dict = {row[0]: row[1] for row in cursor.fetchall()}
    conn.close()
    return settings_dict

def ensure_staff_table_exists(client_db_path):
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

        elif action == 'cancel_staged_import':
            target_tab = "data"
            clear_pending_import(username)
            feedback_msg = "Pending recipe import cancelled. No database changes were made."
            alert_type = "warning"

        elif action == 'confirm_staged_import':
            target_tab = "data"
            staging_path = get_pending_import_path(username)
            if not os.path.exists(staging_path):
                feedback_msg = "Error: No pending staged import found. Please upload your file again."
                alert_type = "danger"
            else:
                try:
                    with open(staging_path, 'r', encoding='utf-8') as f:
                        staged = json.load(f)

                    st_table = staged.get('target_table')
                    parsed_rows = staged.get('parsed_rows', [])
                    unmatched_items = staged.get('unmatched_items', [])
                    skipped_rows = list(staged.get('skipped_rows', []))

                    conn = sqlite3.connect(client_db_path, timeout=20.0)
                    cursor = conn.cursor()

                    cursor.execute("SELECT Ingredient_ID FROM Ingredients WHERE Ingredient_ID LIKE 'ING%'")
                    existing_ing_ids = [r[0] for r in cursor.fetchall() if r and r[0]]
                    nums = []
                    for eid in existing_ing_ids:
                        try:
                            nums.append(int(eid.replace('ING', '')))
                        except ValueError:
                            pass
                    next_ing_num = max(nums) + 1 if nums else 1

                    ing_df = pd.read_sql("SELECT Ingredient_ID, Unit FROM Ingredients", conn)
                    ing_unit_map = {
                        str(iid).strip(): str(u).strip()
                        for iid, u in zip(ing_df['Ingredient_ID'], ing_df['Unit'])
                        if pd.notna(u) and str(u).strip()
                    }

                    resolution_map = {}
                    created_ing_count = 0

                    for idx, item in enumerate(unmatched_items):
                        item_key = item['key']
                        role = item['role']
                        res_action = request.form.get(f'res_action_{idx}', 'skip').strip().lower()

                        if res_action == 'map':
                            mapped_id = request.form.get(f'res_map_id_{idx}', '').strip()
                            resolution_map[item_key] = mapped_id if mapped_id else None
                        elif res_action == 'create' and role in ['ingredient', 'prepped', 'raw_ingredient']:
                            new_name = request.form.get(f'res_new_name_{idx}', item['raw_name']).strip() or item['raw_name']
                            new_unit = request.form.get(f'res_new_unit_{idx}', item.get('default_unit', 'g')).strip() or 'g'
                            new_type = request.form.get(f'res_new_type_{idx}', item.get('default_ing_type', 'RAW')).strip().upper()
                            if new_type not in ['RAW', 'PREPPED']:
                                new_type = 'PREPPED' if role == 'prepped' else 'RAW'
                            new_cat = 'Prep' if new_type == 'PREPPED' else 'General'

                            new_id = f"ING{next_ing_num:03d}"
                            next_ing_num += 1
                            cursor.execute("""
                                INSERT INTO Ingredients (
                                    Ingredient_ID, Ingredient_Name, Unit, Category,
                                    Ingredient_Type, Current_Stock, Min_Stock,
                                    Purchase_Cost, Pack_Size, Cost_Per_Unit, Active, Purchase_Unit
                                ) VALUES (?, ?, ?, ?, ?, 0.0, 0.0, 0.0, 1.0, 0.0, 'Yes', 'Pack')
                            """, (new_id, new_name, new_unit, new_cat, new_type))
                            ing_unit_map[new_id] = new_unit
                            resolution_map[item_key] = new_id
                            created_ing_count += 1
                        else:
                            resolution_map[item_key] = None

                    if st_table == 'recipes':
                        recipes_by_product = {}
                        for r in parsed_rows:
                            pid = r.get('prod_id') or resolution_map.get(r.get('prod_key'))
                            iid = r.get('ing_id') or resolution_map.get(r.get('ing_key'))
                            if not pid:
                                skipped_rows.append(f"Row {r['row_num']}: Skipped Product '{r['prod_raw']}'.")
                                continue
                            if not iid:
                                skipped_rows.append(f"Row {r['row_num']}: Skipped Ingredient '{r['ing_raw']}'.")
                                continue
                            unit_val = r.get('unit') or ing_unit_map.get(iid, 'pcs')
                            recipes_by_product.setdefault(pid, []).append({
                                'ingredient_id': iid,
                                'quantity': float(r['qty']),
                                'unit': unit_val,
                                'prep_note': r.get('prep_note', '')
                            })

                        if recipes_by_product:
                            prod_cnt, line_cnt = commit_recipes_to_db(conn, recipes_by_product)
                            conn.commit()
                            conn.close()
                            client_db.update_all_product_costs()
                            clear_pending_import(username)
                            feedback_msg = f"Import Complete: Saved recipes for {prod_cnt} products ({line_cnt} lines)."
                            if created_ing_count > 0:
                                feedback_msg += f" Created {created_ing_count} new ingredient(s) automatically."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.commit()
                            conn.close()
                            clear_pending_import(username)
                            store_cookie_safe_warnings(skipped_rows)
                            feedback_msg = "Import Notice: No recipe rows were saved because all unmatched items were skipped."
                            alert_type = "warning"

                    elif st_table == 'prep_recipes':
                        prep_by_item = {}
                        for r in parsed_rows:
                            pid = r.get('prep_id') or resolution_map.get(r.get('prep_key'))
                            iid = r.get('raw_id') or resolution_map.get(r.get('raw_key'))
                            if not pid:
                                skipped_rows.append(f"Row {r['row_num']}: Skipped Prepped Item '{r['prep_raw']}'.")
                                continue
                            if not iid:
                                skipped_rows.append(f"Row {r['row_num']}: Skipped Raw Ingredient '{r['raw_raw']}'.")
                                continue
                            unit_val = r.get('unit') or ing_unit_map.get(iid, 'g')
                            if pid not in prep_by_item:
                                prep_by_item[pid] = {'yield': float(r.get('yield_val', 1.0)), 'items': []}
                            prep_by_item[pid]['items'].append({
                                'raw_ingredient_id': iid,
                                'quantity': float(r['qty']),
                                'unit': unit_val,
                                'prep_note': r.get('prep_note', '')
                            })

                        if prep_by_item:
                            prep_cnt, line_cnt = commit_prep_recipes_to_db(conn, prep_by_item)
                            heal_database_integrity(conn)
                            conn.commit()
                            conn.close()
                            client_db.update_all_product_costs()
                            clear_pending_import(username)
                            feedback_msg = f"Import Complete: Saved kitchen prep blueprints for {prep_cnt} items ({line_cnt} lines)."
                            if created_ing_count > 0:
                                feedback_msg += f" Created {created_ing_count} new ingredient(s) automatically."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.commit()
                            conn.close()
                            clear_pending_import(username)
                            store_cookie_safe_warnings(skipped_rows)
                            feedback_msg = "Import Notice: No prep recipe rows were saved because all unmatched items were skipped."
                            alert_type = "warning"

                except Exception as e:
                    feedback_msg = f"Staged Import Error: {str(e)}"
                    alert_type = "danger"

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
                    is_excel = fname_lower.endswith(('.xlsx', '.xls'))

                    if is_excel:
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
                    ensure_prep_notes_columns(conn)

                    # SCENARIO A: PRODUCT RECIPES
                    if target_table == 'recipes':
                        col_map = {str(col).lower().strip().replace(' ', '_'): col for col in df.columns}
                        
                        pid_col = col_map.get('product_id') or col_map.get('prod_id')
                        pname_col = col_map.get('product_name') or col_map.get('product') or col_map.get('name')
                        iid_col = col_map.get('ingredient_id') or col_map.get('ing_id')
                        iname_col = col_map.get('ingredient_name') or col_map.get('ingredient') or col_map.get('item_name')
                        qty_col = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty') or col_map.get('amount')
                        unit_col = col_map.get('unit') or col_map.get('uom')
                        note_col = col_map.get('prep_notes') or col_map.get('prep_note') or col_map.get('prep') or col_map.get('notes') or col_map.get('cut')

                        products_db = pd.read_sql("SELECT Product_ID, Product_Name FROM Products", conn)
                        ingredients_db = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name, Unit FROM Ingredients", conn)

                        prod_pairs = list(zip(products_db['Product_ID'], products_db['Product_Name']))
                        _, resolve_product_safe = build_safe_recipe_resolver(prod_pairs)

                        ing_pairs = list(zip(ingredients_db['Ingredient_ID'], ingredients_db['Ingredient_Name']))
                        _, resolve_ingredient_safe = build_safe_recipe_resolver(ing_pairs)
                        ing_id_to_default_unit = {
                            str(iid).strip(): str(u).strip()
                            for iid, u in zip(ingredients_db['Ingredient_ID'], ingredients_db['Unit'])
                            if pd.notna(u) and str(u).strip()
                        }

                        proc_updated = import_procedures_sheet(conn, raw_bytes, 'recipes', resolve_product_safe) if is_excel else 0

                        parsed_rows = []
                        unmatched_map = {}
                        skipped_rows = []
                        last_prod_id = None
                        last_prod_raw = ""
                        last_prod_key = None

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
                                if last_prod_id or last_prod_key:
                                    resolved_pid = last_prod_id
                                    prod_label = last_prod_raw
                                    prod_key = last_prod_key
                                else:
                                    skipped_rows.append(f"Row {row_idx+2}: Missing Product Name/ID and no previous product to carry down.")
                                    continue
                            else:
                                prod_label = raw_pname or raw_pid
                                resolved_pid = resolve_product_safe(raw_pid, raw_pname)
                                prod_key = None
                                if not resolved_pid:
                                    prod_key = f"product::{prod_label.lower()}"
                                    if prod_key not in unmatched_map:
                                        s_id, s_name, s_score = find_best_suggestion(prod_label, prod_pairs)
                                        unmatched_map[prod_key] = {
                                            'key': prod_key, 'role': 'product', 'raw_name': prod_label,
                                            'count': 0, 'default_unit': '', 'default_ing_type': '',
                                            'suggested_id': s_id, 'suggested_name': s_name, 'suggested_score': s_score
                                        }
                                    unmatched_map[prod_key]['count'] += 1
                                last_prod_id = resolved_pid
                                last_prod_raw = prod_label
                                last_prod_key = prod_key

                            qty_val = parse_clean_number(row.get(qty_col), 0.0) if qty_col else 0.0
                            if qty_val <= 0:
                                skipped_rows.append(f"Row {row_idx+2}: Invalid quantity ({qty_val}) for '{prod_label}'.")
                                continue

                            raw_unit = str(row[unit_col]).strip() if unit_col and pd.notna(row.get(unit_col)) else ""
                            if raw_unit.lower() in ['nan', 'none', 'null']:
                                raw_unit = ""

                            note_val = clean_note_text(row.get(note_col)) if note_col else ""

                            ing_label = raw_iname or raw_iid
                            resolved_iid = resolve_ingredient_safe(raw_iid, raw_iname)
                            ing_key = None
                            if not resolved_iid:
                                ing_key = f"ingredient::{ing_label.lower()}"
                                if ing_key not in unmatched_map:
                                    s_id, s_name, s_score = find_best_suggestion(ing_label, ing_pairs)
                                    unmatched_map[ing_key] = {
                                        'key': ing_key, 'role': 'ingredient', 'raw_name': ing_label,
                                        'count': 0, 'default_unit': raw_unit or 'g', 'default_ing_type': 'RAW',
                                        'suggested_id': s_id, 'suggested_name': s_name, 'suggested_score': s_score
                                    }
                                unmatched_map[ing_key]['count'] += 1

                            parsed_rows.append({
                                'row_num': row_idx + 2,
                                'prod_raw': prod_label,
                                'prod_id': resolved_pid,
                                'prod_key': prod_key,
                                'ing_raw': ing_label,
                                'ing_id': resolved_iid,
                                'ing_key': ing_key,
                                'qty': qty_val,
                                'unit': raw_unit or (ing_id_to_default_unit.get(resolved_iid, '') if resolved_iid else ''),
                                'prep_note': note_val
                            })

                        if unmatched_map:
                            conn.close()
                            staging_payload = {
                                'target_table': 'recipes',
                                'filename': uploaded_file.filename,
                                'parsed_rows': parsed_rows,
                                'unmatched_items': list(unmatched_map.values()),
                                'skipped_rows': skipped_rows
                            }
                            with open(get_pending_import_path(username), 'w', encoding='utf-8') as f:
                                json.dump(staging_payload, f)
                            return redirect(f"/portal/{username}/settings?tab=data&msg=Action Required: Review and fix {len(unmatched_map)} unmatched item(s) below to complete your recipe import.&alert_type=warning")

                        recipes_by_product = {}
                        for r in parsed_rows:
                            recipes_by_product.setdefault(r['prod_id'], []).append({
                                'ingredient_id': r['ing_id'],
                                'quantity': r['qty'],
                                'unit': r['unit'] or ing_id_to_default_unit.get(r['ing_id'], 'pcs'),
                                'prep_note': r.get('prep_note', '')
                            })

                        if recipes_by_product or proc_updated > 0:
                            prod_cnt, line_cnt = (0, 0)
                            if recipes_by_product:
                                prod_cnt, line_cnt = commit_recipes_to_db(conn, recipes_by_product)
                            conn.commit()
                            conn.close()
                            client_db.update_all_product_costs()
                            clear_pending_import(username)
                            feedback_msg = f"Successfully imported recipes for {prod_cnt} products ({line_cnt} lines)."
                            if proc_updated > 0:
                                feedback_msg += f" Updated procedures for {proc_updated} item(s)."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.close()
                            feedback_msg = "Error: No valid recipe rows found in uploaded file."
                            alert_type = "danger"

                    # SCENARIO B: KITCHEN PREP RECIPES
                    elif target_table == 'prep_recipes':
                        col_map = {str(col).lower().strip().replace(' ', '_'): col for col in df.columns}
                        
                        prepped_id_col = col_map.get('prepped_id') or col_map.get('prepped_ingredient_id') or col_map.get('prep_id')
                        prepped_name_col = col_map.get('prepped_name') or col_map.get('prepped_item') or col_map.get('prep_name')
                        raw_id_col = col_map.get('raw_ingredient_id') or col_map.get('raw_id') or col_map.get('ingredient_id')
                        raw_name_col = col_map.get('raw_ingredient_name') or col_map.get('raw_name') or col_map.get('ingredient_name')
                        qty_col = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty')
                        unit_col = col_map.get('unit') or col_map.get('uom')
                        yield_col = col_map.get('batch_yield') or col_map.get('yield') or col_map.get('output_yield')
                        note_col = col_map.get('prep_notes') or col_map.get('prep_note') or col_map.get('prep') or col_map.get('notes') or col_map.get('cut')

                        ingredients_db = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name, Unit FROM Ingredients", conn)
                        ing_pairs = list(zip(ingredients_db['Ingredient_ID'], ingredients_db['Ingredient_Name']))
                        _, resolve_ingredient_safe = build_safe_recipe_resolver(ing_pairs)
                        ing_id_to_default_unit = {
                            str(iid).strip(): str(u).strip()
                            for iid, u in zip(ingredients_db['Ingredient_ID'], ingredients_db['Unit'])
                            if pd.notna(u) and str(u).strip()
                        }

                        proc_updated = import_procedures_sheet(conn, raw_bytes, 'prep_recipes', resolve_ingredient_safe) if is_excel else 0

                        parsed_rows = []
                        unmatched_map = {}
                        skipped_rows = []
                        last_prep_id = None
                        last_prep_raw = ""
                        last_prep_key = None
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
                                if last_prep_id or last_prep_key:
                                    resolved_pid = last_prep_id
                                    prep_label = last_prep_raw
                                    prep_key = last_prep_key
                                    yield_val = row_yield_val if row_yield_provided else last_yield_val
                                else:
                                    skipped_rows.append(f"Row {row_idx+2}: Missing Prepped Name/ID and no previous prep item to carry down.")
                                    continue
                            else:
                                prep_label = raw_pname or raw_pid
                                resolved_pid = resolve_ingredient_safe(raw_pid, raw_pname)
                                prep_key = None
                                yield_val = row_yield_val if row_yield_provided else 1.0
                                if not resolved_pid:
                                    prep_key = f"prepped::{prep_label.lower()}"
                                    if prep_key not in unmatched_map:
                                        s_id, s_name, s_score = find_best_suggestion(prep_label, ing_pairs)
                                        unmatched_map[prep_key] = {
                                            'key': prep_key, 'role': 'prepped', 'raw_name': prep_label,
                                            'count': 0, 'default_unit': 'g', 'default_ing_type': 'PREPPED',
                                            'suggested_id': s_id, 'suggested_name': s_name, 'suggested_score': s_score
                                        }
                                    unmatched_map[prep_key]['count'] += 1
                                last_prep_id = resolved_pid
                                last_prep_raw = prep_label
                                last_prep_key = prep_key
                                last_yield_val = yield_val

                            qty_val = parse_clean_number(row.get(qty_col), 0.0) if qty_col else 0.0
                            if qty_val <= 0:
                                skipped_rows.append(f"Row {row_idx+2}: Invalid quantity ({qty_val}) for '{prep_label}'.")
                                continue

                            raw_unit = str(row[unit_col]).strip() if unit_col and pd.notna(row.get(unit_col)) else ""
                            if raw_unit.lower() in ['nan', 'none', 'null']:
                                raw_unit = ""

                            note_val = clean_note_text(row.get(note_col)) if note_col else ""

                            raw_label = raw_iname or raw_iid
                            resolved_iid = resolve_ingredient_safe(raw_iid, raw_iname)
                            raw_key = None
                            if not resolved_iid:
                                raw_key = f"raw_ingredient::{raw_label.lower()}"
                                if raw_key not in unmatched_map:
                                    s_id, s_name, s_score = find_best_suggestion(raw_label, ing_pairs)
                                    unmatched_map[raw_key] = {
                                        'key': raw_key, 'role': 'raw_ingredient', 'raw_name': raw_label,
                                        'count': 0, 'default_unit': raw_unit or 'g', 'default_ing_type': 'RAW',
                                        'suggested_id': s_id, 'suggested_name': s_name, 'suggested_score': s_score
                                    }
                                unmatched_map[raw_key]['count'] += 1

                            parsed_rows.append({
                                'row_num': row_idx + 2,
                                'prep_raw': prep_label,
                                'prep_id': resolved_pid,
                                'prep_key': prep_key,
                                'raw_raw': raw_label,
                                'raw_id': resolved_iid,
                                'raw_key': raw_key,
                                'qty': qty_val,
                                'unit': raw_unit or (ing_id_to_default_unit.get(resolved_iid, '') if resolved_iid else ''),
                                'yield_val': yield_val,
                                'prep_note': note_val
                            })

                        if unmatched_map:
                            conn.close()
                            staging_payload = {
                                'target_table': 'prep_recipes',
                                'filename': uploaded_file.filename,
                                'parsed_rows': parsed_rows,
                                'unmatched_items': list(unmatched_map.values()),
                                'skipped_rows': skipped_rows
                            }
                            with open(get_pending_import_path(username), 'w', encoding='utf-8') as f:
                                json.dump(staging_payload, f)
                            return redirect(f"/portal/{username}/settings?tab=data&msg=Action Required: Review and fix {len(unmatched_map)} unmatched item(s) below to complete your kitchen prep import.&alert_type=warning")

                        prep_by_item = {}
                        for r in parsed_rows:
                            pid = r['prep_id']
                            if pid not in prep_by_item:
                                prep_by_item[pid] = {'yield': r['yield_val'], 'items': []}
                            prep_by_item[pid]['items'].append({
                                'raw_ingredient_id': r['raw_id'],
                                'quantity': r['qty'],
                                'unit': r['unit'] or ing_id_to_default_unit.get(r['raw_id'], 'g'),
                                'prep_note': r.get('prep_note', '')
                            })

                        if prep_by_item or proc_updated > 0:
                            prep_cnt, line_cnt = (0, 0)
                            if prep_by_item:
                                prep_cnt, line_cnt = commit_prep_recipes_to_db(conn, prep_by_item)
                            heal_database_integrity(conn)
                            conn.commit()
                            conn.close()
                            client_db.update_all_product_costs()
                            clear_pending_import(username)
                            feedback_msg = f"Successfully imported kitchen prep blueprints for {prep_cnt} items ({line_cnt} lines)."
                            if proc_updated > 0:
                                feedback_msg += f" Updated procedures for {proc_updated} prep item(s)."
                            if skipped_rows:
                                store_cookie_safe_warnings(skipped_rows)
                                alert_type = "warning"
                            else:
                                alert_type = "success"
                        else:
                            conn.close()
                            feedback_msg = "Error: No valid kitchen prep rows found in uploaded file."
                            alert_type = "danger"

                    # SCENARIO C: INGREDIENTS OR PRODUCTS SAFE UPSERT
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
                                if duplicate_policy == 'skip_existing':
                                    skipped_count += 1
                                    skipped_rows.append(
                                        f"Row {row_idx+2}: Skipped existing '{name_val}' ({target_id})."
                                    )
                                    continue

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

        elif action == 'download_template':
            template_type = request.form.get('template_type')
            
            try:
                conn = sqlite3.connect(client_db_path)
                ref_lists = None
                proc_df = None

                if template_type == 'recipes':
                    df = pd.DataFrame(columns=[
                        'Product_ID', 'Product_Name', 'Ingredient_ID', 'Ingredient_Name', 'Quantity_Required', 'Unit', 'Prep_Notes'
                    ])
                    proc_df = pd.DataFrame(columns=['Product_ID', 'Product_Name', 'Description', 'Step_No', 'Instruction'])
                    prods = pd.read_sql("SELECT Product_Name FROM Products WHERE UPPER(COALESCE(Active, 'YES')) = 'YES' ORDER BY Product_Name", conn)
                    ings = pd.read_sql("SELECT Ingredient_Name FROM Ingredients ORDER BY Ingredient_Name", conn)
                    ref_lists = {
                        'Products': [str(x).strip() for x in prods['Product_Name'].dropna().tolist() if str(x).strip()],
                        'Ingredients': [str(x).strip() for x in ings['Ingredient_Name'].dropna().tolist() if str(x).strip()]
                    }
                elif template_type == 'prep_recipes':
                    df = pd.DataFrame(columns=[
                        'Prepped_ID', 'Prepped_Name', 'Raw_Ingredient_ID', 'Raw_Ingredient_Name', 'Quantity_Required', 'Unit', 'Batch_Yield', 'Prep_Notes'
                    ])
                    proc_df = pd.DataFrame(columns=['Prepped_ID', 'Prepped_Name', 'Storage', 'Shelf_Life', 'Prep_Time', 'Step_No', 'Instruction'])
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
                
                buffer = build_styled_excel_buffer(df, template_type, ref_lists=ref_lists, procedures_df=proc_df)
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

        elif action == 'export_csv':
            export_target = request.form.get('export_target')
            
            try:
                conn = sqlite3.connect(client_db_path)
                ensure_prep_notes_columns(conn)
                ref_lists = None
                proc_df = None

                if export_target == 'recipes':
                    query = """
                        SELECT 
                            r.Product_ID,
                            COALESCE(p.Product_Name, r.Product_ID) AS Product_Name,
                            r.Ingredient_ID,
                            COALESCE(i.Ingredient_Name, r.Ingredient_ID) AS Ingredient_Name,
                            r.Quantity_Required,
                            r.Unit,
                            COALESCE(r.Prep_Notes, '') AS Prep_Notes
                        FROM Recipes r
                        LEFT JOIN Products p ON r.Product_ID = p.Product_ID
                        LEFT JOIN Ingredients i ON r.Ingredient_ID = i.Ingredient_ID
                        ORDER BY r.Product_ID, r.Ingredient_ID
                    """
                    df = pd.read_sql(query, conn)
                    proc_df = build_procedures_export_df(conn, 'recipes')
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
                            pr.Batch_Yield,
                            COALESCE(pr.Prep_Notes, '') AS Prep_Notes
                        FROM Prep_Recipes pr
                        LEFT JOIN Ingredients i_prep ON pr.Prepped_Ingredient_ID = i_prep.Ingredient_ID
                        LEFT JOIN Ingredients i_raw ON pr.Raw_Ingredient_ID = i_raw.Ingredient_ID
                        ORDER BY pr.Prepped_Ingredient_ID, pr.Raw_Ingredient_ID
                    """
                    df = pd.read_sql(query, conn)
                    proc_df = build_procedures_export_df(conn, 'prep_recipes')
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
                
                buffer = build_styled_excel_buffer(df, export_target, ref_lists=ref_lists, procedures_df=proc_df)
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

    # ===== GET METHOD =====
    conn = sqlite3.connect(client_db_path)
    heal_database_integrity(conn)
    staff_df = pd.read_sql("SELECT * FROM Staff_Accounts", conn)

    pending_import = None
    all_ingredients_opts = []
    all_products_opts = []
    staging_path = get_pending_import_path(username)
    if os.path.exists(staging_path):
        try:
            with open(staging_path, 'r', encoding='utf-8') as f:
                pending_import = json.load(f)
            ing_df = pd.read_sql("SELECT Ingredient_ID, Ingredient_Name, Unit, Ingredient_Type FROM Ingredients ORDER BY Ingredient_Name ASC", conn)
            all_ingredients_opts = ing_df.to_dict(orient='records') if not ing_df.empty else []
            prod_df = pd.read_sql("SELECT Product_ID, Product_Name FROM Products ORDER BY Product_Name ASC", conn)
            all_products_opts = prod_df.to_dict(orient='records') if not prod_df.empty else []
        except Exception:
            clear_pending_import(username)
            pending_import = None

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
        store_settings=store_settings,
        pending_import=pending_import,
        all_ingredients_opts=all_ingredients_opts,
        all_products_opts=all_products_opts
    )