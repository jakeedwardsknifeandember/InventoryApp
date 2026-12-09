# routes/recipes.py - 3-Tab Recipes Studio with Atomic SQLite Transactions, Prep_Notes Support, Full Prep Deletion, Copy Formula & Steps, Searchable Comboboxes, Packaging Split, Smart Variant Procedures & NaN-Safe Math
from flask import Blueprint, request, redirect, session, render_template, flash
from werkzeug.utils import secure_filename
from modules.database import InventoryDB
import pandas as pd
import sqlite3
import json
import math
import os
import time

recipes_bp = Blueprint('recipes', __name__)

UPLOAD_FOLDER = os.path.join('static', 'uploads', 'recipes')
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp'}

def safe_float(val, default=0.0):
    """Safely converts any value to float, turning None, blanks, and pandas NaN/Inf into default (0.0)."""
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return default
        return num
    except (ValueError, TypeError):
        return default

def clean_note(val):
    """Safely cleans a Prep_Notes value into a stripped string."""
    if val is None:
        return ""
    try:
        if pd.isna(val):
            return ""
    except Exception:
        pass
    s = str(val).strip()
    return "" if s.lower() in ('nan', 'none', 'null') else s

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def ensure_recipe_guides_table(db_path):
    """Creates/migrates Recipe_Guides, Store_Settings, and Prep_Notes columns on Recipes & Prep_Recipes."""
    conn = sqlite3.connect(db_path, timeout=20.0)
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
    migrations = {
        'Description': "TEXT DEFAULT ''",
        'Storage': "TEXT DEFAULT ''",
        'Shelf_Life': "TEXT DEFAULT ''",
        'Prep_Time': "TEXT DEFAULT ''",
        'Steps_JSON': "TEXT DEFAULT '[]'"
    }
    for col, col_def in migrations.items():
        if col not in existing_cols:
            cursor.execute(f"ALTER TABLE Recipe_Guides ADD COLUMN {col} {col_def}")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)

    for tbl in ('Recipes', 'Prep_Recipes'):
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
        if cursor.fetchone():
            cursor.execute(f"PRAGMA table_info({tbl})")
            tbl_cols = {row[1] for row in cursor.fetchall()}
            if 'Prep_Notes' not in tbl_cols:
                cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN Prep_Notes TEXT DEFAULT ''")

    conn.commit()
    conn.close()

def get_recipe_prep_notes_map(db_path):
    """Loads (Product_ID, Ingredient_ID) -> Prep_Notes map directly from SQLite."""
    notes_map = {}
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(Recipes)")
            cols = {row[1] for row in cursor.fetchall()}
            if 'Prep_Notes' in cols:
                cursor.execute("SELECT Product_ID, Ingredient_ID, Prep_Notes FROM Recipes")
                for pid, iid, note in cursor.fetchall():
                    n = clean_note(note)
                    if n:
                        notes_map[(str(pid), str(iid))] = n
        conn.close()
    except Exception:
        pass
    return notes_map

def atomic_save_product_recipe(db_path, product_id, recipe_items):
    """Atomically updates ONLY this product's rows in Recipes (including Prep_Notes) without dropping the table."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Recipes (
            Recipe_ID TEXT,
            Product_ID TEXT,
            Ingredient_ID TEXT,
            Quantity_Required REAL,
            Unit TEXT,
            Prep_Notes TEXT DEFAULT ''
        )
    """)
    cursor.execute("PRAGMA table_info(Recipes)")
    if 'Prep_Notes' not in {row[1] for row in cursor.fetchall()}:
        cursor.execute("ALTER TABLE Recipes ADD COLUMN Prep_Notes TEXT DEFAULT ''")

    cursor.execute("BEGIN IMMEDIATE")
    try:
        cursor.execute("DELETE FROM Recipes WHERE Product_ID = ?", (str(product_id),))
        for idx, item in enumerate(recipe_items, start=1):
            cursor.execute(
                "INSERT INTO Recipes (Recipe_ID, Product_ID, Ingredient_ID, Quantity_Required, Unit, Prep_Notes) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"{product_id}-REC{idx:03d}",
                    str(product_id),
                    str(item['ingredient_id']),
                    float(item['quantity']),
                    str(item['unit']),
                    clean_note(item.get('prep_note', ''))
                )
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def atomic_save_prep_recipe(db_path, prepped_id, recipe_items, batch_yield):
    """Atomically updates ONLY this prepped item's rows in Prep_Recipes (including Prep_Notes) without dropping the table."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Prep_Recipes (
            Prep_Recipe_ID TEXT,
            Prepped_Ingredient_ID TEXT,
            Raw_Ingredient_ID TEXT,
            Quantity_Required REAL,
            Unit TEXT,
            Batch_Yield REAL,
            Prep_Notes TEXT DEFAULT ''
        )
    """)
    cursor.execute("PRAGMA table_info(Prep_Recipes)")
    if 'Prep_Notes' not in {row[1] for row in cursor.fetchall()}:
        cursor.execute("ALTER TABLE Prep_Recipes ADD COLUMN Prep_Notes TEXT DEFAULT ''")

    cursor.execute("BEGIN IMMEDIATE")
    try:
        cursor.execute("DELETE FROM Prep_Recipes WHERE Prepped_Ingredient_ID = ?", (str(prepped_id),))
        for idx, item in enumerate(recipe_items, start=1):
            cursor.execute(
                "INSERT INTO Prep_Recipes (Prep_Recipe_ID, Prepped_Ingredient_ID, Raw_Ingredient_ID, Quantity_Required, Unit, Batch_Yield, Prep_Notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    f"{prepped_id}-PREP{idx:03d}",
                    str(prepped_id),
                    str(item['ingredient_id']),
                    float(item['quantity']),
                    str(item['unit']),
                    float(batch_yield),
                    clean_note(item.get('prep_note', ''))
                )
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def atomic_delete_recipe(db_path, recipe_type, target_id):
    """Atomically deletes the targeted recipe rows, and for Kitchen Prep also removes the PREPPED item from Ingredients if unlinked."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()
    cursor.execute("BEGIN IMMEDIATE")
    msg = "Recipe formula deleted."
    alert_type = "success"
    try:
        tid = str(target_id)
        if recipe_type == 'prep':
            cursor.execute("DELETE FROM Prep_Recipes WHERE Prepped_Ingredient_ID = ?", (tid,))
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipe_Guides'")
            if cursor.fetchone():
                cursor.execute("DELETE FROM Recipe_Guides WHERE Target_ID = ?", (tid,))

            is_linked = False
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
            if cursor.fetchone():
                cursor.execute("SELECT COUNT(*) FROM Recipes WHERE Ingredient_ID = ?", (tid,))
                if cursor.fetchone()[0] > 0:
                    is_linked = True

            if not is_linked:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifier_Recipes'")
                if cursor.fetchone():
                    cursor.execute("SELECT COUNT(*) FROM Modifier_Recipes WHERE Ingredient_ID = ?", (tid,))
                    if cursor.fetchone()[0] > 0:
                        is_linked = True

            if not is_linked:
                cursor.execute("SELECT COUNT(*) FROM Prep_Recipes WHERE Raw_Ingredient_ID = ?", (tid,))
                if cursor.fetchone()[0] > 0:
                    is_linked = True

            if not is_linked:
                cursor.execute("DELETE FROM Ingredients WHERE Ingredient_ID = ?", (tid,))
                msg = f"Kitchen Prep item ({tid}) and its formula were permanently deleted."
                alert_type = "success"
            else:
                msg = f"Prep formula cleared, but ({tid}) was kept in Ingredients because it is still used in an active Menu Recipe."
                alert_type = "warning"
        else:
            cursor.execute("DELETE FROM Recipes WHERE Product_ID = ?", (tid,))
            msg = f"Menu recipe formula for ({tid}) cleared."
            alert_type = "success"
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return msg, alert_type

def get_bar_categories(db_path, all_categories):
    """Retrieves the list of categories assigned to the Bar tab. Auto-detects beverage categories on first run."""
    ensure_recipe_guides_table(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'bar_categories_json'")
    row = cursor.fetchone()
    conn.close()

    if row and row[0] is not None:
        try:
            saved = json.loads(row[0])
            if isinstance(saved, list):
                return saved
        except Exception:
            pass

    bar_keywords = ['coffee', 'espresso', 'tea', 'beverage', 'drink', 'frappe', 'milk', 'bar', 'latte', 'soda', 'juice']
    default_bar = [c for c in all_categories if any(kw in c.lower() for kw in bar_keywords)]
    return default_bar

def save_bar_categories(db_path, bar_cat_list):
    ensure_recipe_guides_table(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('bar_categories_json', ?)",
        (json.dumps(bar_cat_list),)
    )
    conn.commit()
    conn.close()

def get_recipe_guides_map(db_path):
    ensure_recipe_guides_table(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("SELECT Target_ID, Description, Procedures, Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON FROM Recipe_Guides")
    rows = cursor.fetchall()
    conn.close()

    guides = {}
    for r in rows:
        steps_list = []
        try:
            parsed = json.loads(r[7] or '[]')
            if isinstance(parsed, list):
                steps_list = parsed
        except Exception:
            steps_list = []

        if not steps_list and r[2]:
            steps_list = [{'text': line.strip(), 'image': ''} for line in str(r[2]).splitlines() if line.strip()]

        guides[str(r[0])] = {
            'description': r[1] or '',
            'procedures': r[2] or '',
            'image_path': r[3] or '',
            'storage': r[4] or '',
            'shelf_life': r[5] or '',
            'prep_time': r[6] or '',
            'steps': steps_list
        }
    return guides

def save_recipe_guide_meta(db_path, target_id, recipe_type, description, procedures, image_path=None, storage='', shelf_life='', prep_time='', steps_list=None):
    ensure_recipe_guides_table(db_path)
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("SELECT Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON FROM Recipe_Guides WHERE Target_ID = ?", (str(target_id),))
    existing = cursor.fetchone()

    final_img = image_path if image_path is not None else (existing[0] if existing else '')
    final_storage = storage if recipe_type == 'prep' else (existing[1] if existing else '')
    final_shelf = shelf_life if recipe_type == 'prep' else (existing[2] if existing else '')
    final_prep_time = prep_time if recipe_type == 'prep' else (existing[3] if existing else '')

    if steps_list is not None:
        final_steps_json = json.dumps(steps_list)
        final_procs = "\n".join([s['text'] for s in steps_list if s.get('text')])
    else:
        final_steps_json = existing[4] if existing else '[]'
        final_procs = procedures.strip()

    cursor.execute("""
        INSERT OR REPLACE INTO Recipe_Guides
        (Target_ID, Recipe_Type, Description, Procedures, Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        str(target_id), recipe_type, description.strip(), final_procs, final_img,
        final_storage.strip(), final_shelf.strip(), final_prep_time.strip(), final_steps_json
    ))
    conn.commit()
    conn.close()

def get_store_brand_name(db_path, username):
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()
        cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'receipt_header_name'")
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return str(row[0]).strip().upper()
    except Exception:
        pass
    return username.upper()

def convert_input_to_base_qty(qty_val, selected_unit, base_unit):
    """Converts user-entered recipe quantity into the ingredient's native base stock unit."""
    sel_u = str(selected_unit or '').strip().lower()
    base_u = str(base_unit or '').strip().lower()

    if (base_u == 'kg' and sel_u == 'g') or (base_u == 'l' and sel_u == 'ml'):
        return qty_val / 1000.0
    elif (base_u == 'g' and sel_u == 'kg') or (base_u == 'ml' and sel_u == 'l'):
        return qty_val * 1000.0
    return qty_val

def convert_base_to_display_qty(stored_qty, recipe_unit, base_unit):
    """Converts stored base-unit quantity back into the recipe's display unit without double-scaling."""
    rec_u = str(recipe_unit or '').strip().lower()
    base_u = str(base_unit or '').strip().lower()

    if (base_u == 'kg' and rec_u == 'g') or (base_u == 'l' and rec_u == 'ml'):
        return stored_qty * 1000.0
    elif (base_u == 'g' and rec_u == 'kg') or (base_u == 'ml' and rec_u == 'l'):
        return stored_qty / 1000.0
    return stored_qty


@recipes_bp.route('/portal/<username>/recipes', methods=['GET', 'POST'])
def web_recipes_tab(username):
    username = username.lower().strip()
    
    if session.get('logged_in_user') != username: 
        return redirect('/login')
        
    if session.get('staff_role') != 'Platform Owner Admin':
        flash('Unauthorized access: Recipes management is strictly reserved for Platform Owner Admins.', 'danger')
        return redirect(f"/portal/{username}")
    
    db_path = f"data/client_{username}.db"
    ensure_recipe_guides_table(db_path)
    db = InventoryDB(db_path)
    
    current_tab = request.args.get('tab', 'bar').lower().strip()
    if current_tab == 'product':
        current_tab = 'bar'
    if current_tab not in ['bar', 'kitchen', 'prep']:
        current_tab = 'bar'

    ingredients_df_master = db.read_tab('Ingredients')
    base_unit_map = {}
    if not ingredients_df_master.empty:
        for _, ing in ingredients_df_master.iterrows():
            base_unit_map[str(ing['Ingredient_ID'])] = str(ing.get('Unit', '') or '').strip().lower()

    # ==========================================
    # 1. POST METHOD: COMMIT CONFIGURATIONS (ATOMIC)
    # ==========================================
    if request.method == 'POST':
        action = request.form.get('action_type')
        recipe_type = request.form.get('recipe_type', current_tab).lower().strip()
        target_id = request.form.get('product_id')

        if action == 'save_station_categories':
            selected_bar_cats = request.form.getlist('bar_categories[]')
            save_bar_categories(db_path, selected_bar_cats)
            return redirect(f"/portal/{username}/recipes?tab={recipe_type}")
        
        if action == 'save_recipe':
            ing_ids = request.form.getlist('ingredient_id[]')
            qtys = request.form.getlist('quantity[]')
            units = request.form.getlist('unit[]')
            prep_notes = request.form.getlist('prep_note[]')
            description_text = request.form.get('description', '').strip()
            procedures_text = request.form.get('procedures', '').strip()
            
            batch_yield_val = safe_float(request.form.get('batch_yield', 1.0), 1.0)
            if batch_yield_val <= 0:
                batch_yield_val = 1.0
            
            recipe_items = []
            for idx, (i, q, u) in enumerate(zip(ing_ids, qtys, units)):
                i_clean = str(i or '').strip()
                if i_clean and q:
                    raw_val = safe_float(q, 0.0)
                    if raw_val <= 0:
                        continue
                    base_u = base_unit_map.get(i_clean, '')
                    stored_val = convert_input_to_base_qty(raw_val, u, base_u)
                    note_val = clean_note(prep_notes[idx]) if idx < len(prep_notes) else ''
                    recipe_items.append({
                        'ingredient_id': i_clean,
                        'quantity': stored_val,
                        'unit': u,
                        'prep_note': note_val
                    })
            
            if recipe_type in ['bar', 'kitchen', 'product']:
                atomic_save_product_recipe(db_path, target_id, recipe_items)
            elif recipe_type == 'prep':
                atomic_save_prep_recipe(db_path, target_id, recipe_items, batch_yield_val)

            uploaded_img_path = None
            photo_file = request.files.get('recipe_image')
            if photo_file and photo_file.filename and allowed_file(photo_file.filename):
                os.makedirs(UPLOAD_FOLDER, exist_ok=True)
                ext = photo_file.filename.rsplit('.', 1)[1].lower()
                safe_name = secure_filename(f"{username}_{target_id}_{int(time.time())}.{ext}")
                full_save_path = os.path.join(UPLOAD_FOLDER, safe_name)
                photo_file.save(full_save_path)
                uploaded_img_path = f"/static/uploads/recipes/{safe_name}"

            storage_val = request.form.get('storage', '').strip()
            shelf_life_val = request.form.get('shelf_life', '').strip()
            prep_time_val = request.form.get('prep_time', '').strip()
            steps_payload = None

            if recipe_type == 'prep':
                step_texts = request.form.getlist('step_text[]')
                step_existing_imgs = request.form.getlist('step_existing_img[]')
                step_files = request.files.getlist('step_image[]')
                steps_payload = []

                os.makedirs(UPLOAD_FOLDER, exist_ok=True)
                ts_tag = int(time.time())

                for idx, s_txt in enumerate(step_texts):
                    clean_txt = s_txt.strip()
                    existing_img = step_existing_imgs[idx].strip() if idx < len(step_existing_imgs) else ''
                    s_file = step_files[idx] if idx < len(step_files) else None

                    final_step_img = existing_img
                    if s_file and s_file.filename and allowed_file(s_file.filename):
                        ext = s_file.filename.rsplit('.', 1)[1].lower()
                        safe_step_name = secure_filename(f"{username}_{target_id}_step{idx+1}_{ts_tag}.{ext}")
                        s_file.save(os.path.join(UPLOAD_FOLDER, safe_step_name))
                        final_step_img = f"/static/uploads/recipes/{safe_step_name}"

                    if clean_txt or final_step_img:
                        steps_payload.append({
                            'text': clean_txt,
                            'image': final_step_img
                        })

            save_recipe_guide_meta(
                db_path, target_id, recipe_type, description_text, procedures_text,
                image_path=uploaded_img_path,
                storage=storage_val,
                shelf_life=shelf_life_val,
                prep_time=prep_time_val,
                steps_list=steps_payload
            )
            db.update_all_product_costs()
            return redirect(f"/portal/{username}/recipes?tab={recipe_type}&product_id={target_id}")
            
        elif action == 'delete_recipe':
            msg, alert_type = atomic_delete_recipe(db_path, recipe_type, target_id)
            db.update_all_product_costs()
            return redirect(f"/portal/{username}/recipes?tab={recipe_type}&msg={msg}&alert_type={alert_type}")

        elif action == 'clean_duplicate_prep':
            ing_df = db.read_tab('Ingredients')
            if not ing_df.empty and 'Ingredient_Type' in ing_df.columns:
                ing_df = ing_df.drop_duplicates(subset=['Ingredient_ID'], keep='first')
                db.save_tab('Ingredients', ing_df)
            return redirect(f"/portal/{username}/recipes?tab=prep")
            
        return redirect(f"/portal/{username}/recipes?tab={recipe_type}")

    # ==========================================
    # 2. GET METHOD: COMPUTE & RENDER WORKSPACE
    # ==========================================
    products_df = db.read_tab('Products')
    cats_df = db.read_tab('Categories')
    ingredients_df = ingredients_df_master
    prep_recipes_df = db.read_tab('Prep_Recipes')
    guides_map = get_recipe_guides_map(db_path)
    recipe_notes_map = get_recipe_prep_notes_map(db_path)

    master_cats_set = set()
    if not cats_df.empty and 'Category_Name' in cats_df.columns:
        for c in cats_df['Category_Name'].dropna().unique():
            if str(c).strip():
                master_cats_set.add(str(c).strip())
    if not products_df.empty and 'Category' in products_df.columns:
        for c in products_df['Category'].dropna().unique():
            if str(c).strip():
                master_cats_set.add(str(c).strip())
    all_store_categories = sorted(list(master_cats_set))
    bar_categories = get_bar_categories(db_path, all_store_categories)
    bar_cats_lower = {c.lower().strip() for c in bar_categories}

    ing_lookup = {}
    if not ingredients_df.empty:
        for _, ing in ingredients_df.iterrows():
            cat_str = str(ing.get('Category', 'General') or 'General').strip()
            ing_lookup[str(ing['Ingredient_ID'])] = {
                'name': str(ing['Ingredient_Name']),
                'base_unit': str(ing.get('Unit', '') or '').strip(),
                'cost': safe_float(ing.get('Cost_Per_Unit'), 0.0),
                'type': str(ing.get('Ingredient_Type', 'RAW') or 'RAW').strip(),
                'category': cat_str,
                'is_packaging': (cat_str.lower() == 'packaging')
            }

    dropdown_ingredients = []
    if not ingredients_df.empty:
        if current_tab == 'prep':
            filtered_ing_df = ingredients_df[ingredients_df['Ingredient_Type'] != 'PREPPED']
            dropdown_ingredients = filtered_ing_df.to_dict('records')
        else:
            dropdown_ingredients = ingredients_df.to_dict('records')

    ingredients_js = []
    for i in dropdown_ingredients:
        cat_val = str(i.get('Category', 'General') or 'General').strip()
        ingredients_js.append({
            'id': str(i['Ingredient_ID']),
            'name': str(i['Ingredient_Name']),
            'unit': str(i.get('Unit', 'pcs') or 'pcs').strip(),
            'category': cat_val,
            'is_packaging': (cat_val.lower() == 'packaging'),
            'cost': safe_float(i.get('Cost_Per_Unit'), 0.0)
        })
    ingredients_js.sort(key=lambda x: x['name'].lower())

    all_active_products = []
    if not products_df.empty and 'Active' in products_df.columns:
        active_prod_df = products_df[products_df['Active'].astype(str).str.upper() == 'YES']
        all_active_products = active_prod_df.to_dict('records')

    recipe_data = []
    grouped_recipes = {}
    categories = []
    tab_products_list = []
    product_prices_map = {}

    if current_tab in ['bar', 'kitchen']:
        for p in all_active_products:
            p_cat = str(p.get('Category', 'General') or 'General').strip()
            is_bar_item = (p_cat.lower() in bar_cats_lower)
            if current_tab == 'bar' and not is_bar_item:
                continue
            if current_tab == 'kitchen' and is_bar_item:
                continue
            tab_products_list.append(p)
            product_prices_map[str(p['Product_ID'])] = safe_float(p.get('Selling_Price'), 0.0)

        categories = sorted(list(set(str(p.get('Category', 'General') or 'General').strip() for p in tab_products_list))) if tab_products_list else []
        
        for p in tab_products_list:
            p_id = str(p['Product_ID'])
            df = db.get_product_recipes(p_id)
            items = []
            ingredient_items = []
            packaging_items = []
            ingredient_cost = 0.0
            packaging_cost = 0.0
            
            if df is not None and not df.empty:
                for _, row in df.iterrows():
                    ing_id = str(row.get('Ingredient_ID'))
                    qty = safe_float(row.get('Quantity_Required'), 0.0)
                    unit = str(row.get('Unit', '') or '').strip()
                    note_val = clean_note(row.get('Prep_Notes', '')) or recipe_notes_map.get((p_id, ing_id), '')
                    
                    lookup = ing_lookup.get(ing_id, {
                        'name': str(row.get('Ingredient_Name', ing_id)),
                        'base_unit': '',
                        'cost': safe_float(row.get('Cost_Per_Unit'), 0.0),
                        'is_packaging': False
                    })
                    cost = safe_float(lookup.get('cost'), 0.0)
                    total = qty * cost
                    display_qty = convert_base_to_display_qty(qty, unit, lookup['base_unit'])
                    is_pkg = bool(lookup.get('is_packaging', False))

                    item_dict = {
                        'ID': ing_id, 'Name': lookup['name'], 'Qty': display_qty, 
                        'Unit': unit, 'Base_Unit': lookup['base_unit'],
                        'Cost': cost, 'Total': total, 'Is_Packaging': is_pkg,
                        'Prep_Notes': note_val
                    }
                    items.append(item_dict)
                    if is_pkg:
                        packaging_items.append(item_dict)
                        packaging_cost += total
                    else:
                        ingredient_items.append(item_dict)
                        ingredient_cost += total
            
            total_cost = ingredient_cost + packaging_cost
            selling_price = safe_float(p.get('Selling_Price'), 0.0)
            profit = selling_price - total_cost
            margin = (profit / selling_price * 100.0) if selling_price > 0 else 0.0
            
            parent_item_name = str(p.get('Parent_Item') or p.get('Product_Name') or 'Uncategorized').strip()
            variant_item_name = str(p.get('Variant_Name') or 'Regular').strip()
            guide_meta = guides_map.get(p_id, {'description': '', 'procedures': '', 'image_path': '', 'steps': []})

            recipe_obj = {
                'Product_Name': p['Product_Name'], 
                'Product_ID': p_id, 
                'Parent_Item': parent_item_name,
                'Variant_Name': variant_item_name,
                'Category': p.get('Category', 'General') or 'General', 
                'Selling_Price': selling_price, 
                'Items': items,
                'Ingredient_Items': ingredient_items,
                'Packaging_Items': packaging_items,
                'Ingredient_Cost': ingredient_cost,
                'Packaging_Cost': packaging_cost,
                'Total_Cost': total_cost, 'Profit': profit, 'Margin': margin,
                'Description': guide_meta['description'],
                'Procedures': guide_meta['procedures'],
                'Image_Path': guide_meta['image_path'],
                'Steps': guide_meta['steps']
            }

            recipe_data.append(recipe_obj)
            grouped_recipes.setdefault(parent_item_name, []).append(recipe_obj)

    elif current_tab == 'prep' and not ingredients_df.empty:
        prepped_ingredients_df = ingredients_df[ingredients_df['Ingredient_Type'] == 'PREPPED']
        if 'Active' in prepped_ingredients_df.columns:
            prepped_ingredients_df = prepped_ingredients_df[prepped_ingredients_df['Active'].astype(str).str.strip().str.upper() != 'NO']
        categories = sorted(list(set(i.get('Category', 'General') for i in prepped_ingredients_df.to_dict('records') if i.get('Category')))) if not prepped_ingredients_df.empty else []
        
        for _, ing_row in prepped_ingredients_df.iterrows():
            ing_id = str(ing_row['Ingredient_ID'])
            items = []
            ingredient_items = []
            packaging_items = []
            ingredient_cost = 0.0
            packaging_cost = 0.0
            existing_yield = 1.0
            
            if not prep_recipes_df.empty:
                sub_formula = prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'] == ing_id]
                if not sub_formula.empty and 'Batch_Yield' in sub_formula.columns:
                    existing_yield = safe_float(sub_formula['Batch_Yield'].iloc[0], 1.0)
                    if existing_yield <= 0:
                        existing_yield = 1.0

                for _, row in sub_formula.iterrows():
                    raw_id = str(row.get('Raw_Ingredient_ID'))
                    qty = safe_float(row.get('Quantity_Required'), 0.0)
                    unit = str(row.get('Unit', '') or '').strip()
                    note_val = clean_note(row.get('Prep_Notes', ''))
                    
                    lookup = ing_lookup.get(raw_id, {'name': 'Unknown Raw Material', 'base_unit': '', 'cost': 0.0, 'is_packaging': False})
                    cost = safe_float(lookup.get('cost'), 0.0)
                    total = qty * cost
                    display_qty = convert_base_to_display_qty(qty, unit, lookup['base_unit'])
                    is_pkg = bool(lookup.get('is_packaging', False))

                    item_dict = {
                        'ID': raw_id, 'Name': lookup['name'], 'Qty': display_qty, 
                        'Unit': unit, 'Base_Unit': lookup['base_unit'],
                        'Cost': cost, 'Total': total, 'Is_Packaging': is_pkg,
                        'Prep_Notes': note_val
                    }
                    items.append(item_dict)
                    if is_pkg:
                        packaging_items.append(item_dict)
                        packaging_cost += total
                    else:
                        ingredient_items.append(item_dict)
                        ingredient_cost += total
            
            total_cost = ingredient_cost + packaging_cost
            guide_meta = guides_map.get(ing_id, {'description': '', 'procedures': '', 'image_path': '', 'storage': '', 'shelf_life': '', 'prep_time': '', 'steps': []})
            amortized_cost = (total_cost / existing_yield) if existing_yield > 0 else total_cost

            recipe_obj = {
                'Product_Name': ing_row['Ingredient_Name'], 'Product_ID': ing_id, 
                'Parent_Item': ing_row['Ingredient_Name'], 'Variant_Name': f"Batch ({existing_yield:g} {ing_row.get('Unit', '')})",
                'Category': ing_row.get('Category', 'General') or 'General',
                'Selling_Price': safe_float(ing_row.get('Cost_Per_Unit'), 0.0), 
                'Items': items,
                'Ingredient_Items': ingredient_items,
                'Packaging_Items': packaging_items,
                'Ingredient_Cost': ingredient_cost,
                'Packaging_Cost': packaging_cost,
                'Total_Cost': total_cost, 'Profit': 0.0, 'Margin': 0.0,
                'Batch_Yield': existing_yield,
                'Base_Unit': ing_row.get('Unit', 'pcs'),
                'Amortized_Cost': amortized_cost,
                'Description': guide_meta['description'],
                'Procedures': guide_meta['procedures'],
                'Image_Path': guide_meta['image_path'],
                'Storage': guide_meta['storage'],
                'Shelf_Life': guide_meta['shelf_life'],
                'Prep_Time': guide_meta['prep_time'],
                'Steps': guide_meta['steps']
            }

            recipe_data.append(recipe_obj)
            grouped_recipes[ing_row['Ingredient_Name']] = [recipe_obj]

    recipes_copy_map = {}
    for r in recipe_data:
        has_steps = bool(r.get('Procedures') or r.get('Steps'))
        if r['Items'] or has_steps:
            recipes_copy_map[r['Product_ID']] = {
                'name': r['Product_Name'],
                'items': [
                    {
                        'id': it['ID'],
                        'name': it['Name'],
                        'qty': it['Qty'],
                        'unit': it['Unit'],
                        'is_packaging': it['Is_Packaging'],
                        'prep_note': it.get('Prep_Notes', '')
                    }
                    for it in r['Items']
                ],
                'description': r.get('Description', ''),
                'procedures': r.get('Procedures', ''),
                'storage': r.get('Storage', ''),
                'shelf_life': r.get('Shelf_Life', ''),
                'prep_time': r.get('Prep_Time', ''),
                'steps': r.get('Steps', [])
            }

    return render_template(
        'recipes.html', 
        username=username, 
        recipe_data=recipe_data, 
        grouped_recipes=grouped_recipes,
        all_products=tab_products_list,
        categories=categories,
        all_store_categories=all_store_categories,
        bar_categories=bar_categories,
        current_tab=current_tab,
        ingredients=dropdown_ingredients,
        ingredients_json=json.dumps(ingredients_js),
        recipes_copy_json=json.dumps(recipes_copy_map),
        product_prices_json=json.dumps(product_prices_map),
        unallocated_prepped_items=[i for i in ingredients_df.to_dict('records') if i.get('Ingredient_Type') == 'PREPPED'] if not ingredients_df.empty else [],
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success')
    )


@recipes_bp.route('/portal/<username>/recipes/export-guide', methods=['GET', 'POST'])
def export_recipe_guide(username):
    """Generates Bar (Blueprint / 4-Quadrant Cheat Sheet with Smart Variant Procedures & Split Toggle), Kitchen Plating Guide, or Kitchen Prep Sheet."""
    username = username.lower().strip()
    if session.get('logged_in_user') != username and not session.get('is_admin'):
        return redirect('/login')

    db_path = f"data/client_{username}.db"
    ensure_recipe_guides_table(db_path)
    db = InventoryDB(db_path)

    data_src = request.form if request.method == 'POST' else request.args
    recipe_type = data_src.get('recipe_type', 'bar').lower().strip()
    if recipe_type == 'product':
        recipe_type = 'bar'
    if recipe_type not in ['bar', 'kitchen', 'prep']:
        recipe_type = 'bar'

    template_mode = data_src.get('template', 'cheatsheet').lower().strip()
    if recipe_type == 'kitchen':
        template_mode = 'kitchen_plating'
    elif recipe_type == 'prep':
        template_mode = 'kitchen_prep'
    elif template_mode not in ['blueprint', 'cheatsheet']:
        template_mode = 'cheatsheet'

    scope = data_src.get('scope', 'all').lower().strip()
    target_id = data_src.get('target_id', '').strip()
    target_category = data_src.get('category', 'All').strip()
    selected_ids = request.form.getlist('selected_ids[]') if request.method == 'POST' else request.args.getlist('selected_ids')

    brand_name = get_store_brand_name(db_path, username)
    guides_map = get_recipe_guides_map(db_path)
    recipe_notes_map = get_recipe_prep_notes_map(db_path)
    ingredients_df = db.read_tab('Ingredients')
    products_df = db.read_tab('Products')
    cats_df = db.read_tab('Categories')

    master_cats_set = set()
    if not cats_df.empty and 'Category_Name' in cats_df.columns:
        master_cats_set.update([str(c).strip() for c in cats_df['Category_Name'].dropna().unique() if str(c).strip()])
    if not products_df.empty and 'Category' in products_df.columns:
        master_cats_set.update([str(c).strip() for c in products_df['Category'].dropna().unique() if str(c).strip()])
    bar_cats_lower = {c.lower().strip() for c in get_bar_categories(db_path, sorted(list(master_cats_set)))}

    ing_meta_map = {}
    if not ingredients_df.empty:
        for _, ing in ingredients_df.iterrows():
            ing_meta_map[str(ing['Ingredient_ID'])] = {
                'name': str(ing['Ingredient_Name']),
                'base_unit': str(ing.get('Unit', '') or '').strip().lower(),
                'category': str(ing.get('Category', '') or '').strip().lower()
            }

    def format_ingredient_qty(qty_raw, rec_unit, base_unit):
        rec_u = str(rec_unit or '').strip()
        rec_u_low = rec_u.lower()
        display_qty = convert_base_to_display_qty(qty_raw, rec_u, base_unit)
        qty_str = f"{display_qty:g}"
        return f"{qty_str}{rec_u}" if rec_u_low in ['g', 'ml', 'kg', 'l'] else f"{qty_str} {rec_u}".strip()

    export_records = []

    if recipe_type in ['bar', 'kitchen']:
        if not products_df.empty:
            if 'Active' in products_df.columns:
                products_df = products_df[products_df['Active'].astype(str).str.upper() == 'YES']

            # For single Bar print, auto-include sibling variants sharing the same Parent_Item
            target_parent_lower = None
            if recipe_type == 'bar' and scope == 'single' and target_id:
                match_rows = products_df[products_df['Product_ID'].astype(str) == target_id]
                if not match_rows.empty:
                    t_row = match_rows.iloc[0]
                    target_parent_lower = str(t_row.get('Parent_Item') or t_row['Product_Name']).strip().lower()

            for _, p in products_df.iterrows():
                p_id = str(p['Product_ID'])
                p_cat = str(p.get('Category', 'General') or 'General').strip()
                p_parent = str(p.get('Parent_Item') or p['Product_Name']).strip()
                is_bar_item = (p_cat.lower() in bar_cats_lower)

                if recipe_type == 'bar' and not is_bar_item:
                    continue
                if recipe_type == 'kitchen' and is_bar_item:
                    continue

                if scope == 'single':
                    if recipe_type == 'bar' and target_parent_lower:
                        if p_parent.lower() != target_parent_lower:
                            continue
                    elif p_id != target_id:
                        continue
                elif scope == 'category' and target_category != 'All' and p_cat != target_category:
                    continue
                elif scope == 'selected' and p_id not in selected_ids:
                    continue

                rec_df = db.get_product_recipes(p_id)
                ing_list = []
                if rec_df is not None and not rec_df.empty:
                    for _, r in rec_df.iterrows():
                        i_id = str(r.get('Ingredient_ID'))
                        meta_i = ing_meta_map.get(i_id, {'name': str(r.get('Ingredient_Name', i_id)), 'base_unit': '', 'category': ''})

                        if meta_i['category'] == 'packaging':
                            continue

                        qty = safe_float(r.get('Quantity_Required'), 0.0)
                        unit = str(r.get('Unit', '') or '').strip()
                        note_val = clean_note(r.get('Prep_Notes', '')) or recipe_notes_map.get((p_id, i_id), '')
                        ing_list.append({
                            'name': meta_i['name'],
                            'prep_note': note_val,
                            'qty_display': format_ingredient_qty(qty, unit, meta_i['base_unit'])
                        })

                meta = guides_map.get(p_id, {'description': '', 'procedures': '', 'image_path': '', 'steps': []})
                steps = [line.strip() for line in meta['procedures'].splitlines() if line.strip()]

                export_records.append({
                    'id': p_id,
                    'title': str(p['Product_Name']),
                    'parent_item': p_parent,
                    'variant_name': str(p.get('Variant_Name') or 'Regular').strip(),
                    'category': p_cat,
                    'ingredients': ing_list,
                    'has_prep_notes': any(bool(x.get('prep_note')) for x in ing_list),
                    'description': meta['description'],
                    'procedures': steps,
                    'image_path': meta['image_path'],
                    'storage': '',
                    'shelf_life': '',
                    'prep_time': '',
                    'steps': meta['steps'],
                    'yield_display': ''
                })
    else:
        prep_recipes_df = db.read_tab('Prep_Recipes')
        if not ingredients_df.empty:
            prepped_df = ingredients_df[ingredients_df['Ingredient_Type'] == 'PREPPED']
            for _, ing_row in prepped_df.iterrows():
                ing_id = str(ing_row['Ingredient_ID'])
                p_cat = str(ing_row.get('Category', 'General') or 'General').strip()

                if scope == 'single' and ing_id != target_id:
                    continue
                elif scope == 'category' and target_category != 'All' and p_cat != target_category:
                    continue
                elif scope == 'selected' and ing_id not in selected_ids:
                    continue

                ing_list = []
                batch_yield = 1.0
                if not prep_recipes_df.empty:
                    sub = prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'] == ing_id]
                    if not sub.empty and 'Batch_Yield' in sub.columns:
                        batch_yield = safe_float(sub['Batch_Yield'].iloc[0], 1.0)
                        if batch_yield <= 0:
                            batch_yield = 1.0
                    for _, r in sub.iterrows():
                        raw_id = str(r.get('Raw_Ingredient_ID'))
                        meta_i = ing_meta_map.get(raw_id, {'name': raw_id, 'base_unit': '', 'category': ''})

                        if meta_i['category'] == 'packaging':
                            continue

                        qty = safe_float(r.get('Quantity_Required'), 0.0)
                        unit = str(r.get('Unit', '') or '').strip()
                        note_val = clean_note(r.get('Prep_Notes', ''))
                        ing_list.append({
                            'name': meta_i['name'],
                            'prep_note': note_val,
                            'qty_display': format_ingredient_qty(qty, unit, meta_i['base_unit'])
                        })

                meta = guides_map.get(ing_id, {'description': '', 'procedures': '', 'image_path': '', 'storage': '', 'shelf_life': '', 'prep_time': '', 'steps': []})
                base_unit = str(ing_row.get('Unit', 'pcs'))
                has_step_photos = any(bool(s.get('image')) for s in meta['steps'])

                export_records.append({
                    'id': ing_id,
                    'title': str(ing_row['Ingredient_Name']),
                    'parent_item': str(ing_row['Ingredient_Name']),
                    'variant_name': f"{batch_yield:g} {base_unit}",
                    'category': p_cat,
                    'ingredients': ing_list,
                    'has_prep_notes': any(bool(x.get('prep_note')) for x in ing_list),
                    'description': meta['description'],
                    'procedures': [s['text'] for s in meta['steps'] if s.get('text')],
                    'image_path': meta['image_path'],
                    'storage': meta['storage'] or '—',
                    'shelf_life': meta['shelf_life'] or '—',
                    'prep_time': meta['prep_time'] or '—',
                    'yield_display': f"{batch_yield:g} {base_unit}",
                    'steps': meta['steps'],
                    'has_step_photos': has_step_photos
                })

    # 1. GROUPED BAR EXPORT (Variants combined on 1 card with Smart Variant Procedures)
    grouped_export = []
    parent_buckets = {}
    for rec in export_records:
        parent_buckets.setdefault(rec['parent_item'], []).append(rec)

    for parent_name, variants in parent_buckets.items():
        all_ing_names = []
        ing_note_lookup = {}
        for v in variants:
            for item in v['ingredients']:
                if item['name'] not in all_ing_names:
                    all_ing_names.append(item['name'])
                if item.get('prep_note') and item['name'] not in ing_note_lookup:
                    ing_note_lookup[item['name']] = item['prep_note']

        matrix_rows = []
        for ing_name in all_ing_names:
            row_vals = []
            for v in variants:
                match = next((x['qty_display'] for x in v['ingredients'] if x['name'] == ing_name), '—')
                row_vals.append(match)
            display_label = f"{ing_name} ({ing_note_lookup[ing_name]})" if ing_name in ing_note_lookup else ing_name
            matrix_rows.append({'ingredient': display_label, 'values': row_vals})

        best_desc = next((v['description'] for v in variants if v['description']), '')
        best_img = next((v['image_path'] for v in variants if v['image_path']), '')

        variant_procs = [
            {'label': v['variant_name'], 'steps': v['procedures']}
            for v in variants if v['procedures']
        ]
        unique_proc_sets = {tuple(vp['steps']) for vp in variant_procs}
        has_distinct_procedures = (len(unique_proc_sets) > 1)
        shared_procs = variant_procs[0]['steps'] if (variant_procs and not has_distinct_procedures) else []

        grouped_export.append({
            'parent_name': parent_name,
            'category': variants[0]['category'],
            'description': best_desc,
            'image_path': best_img,
            'variants': [v['variant_name'] for v in variants],
            'rows': matrix_rows,
            'procedures': shared_procs,
            'variant_procedures': variant_procs if has_distinct_procedures else []
        })

    # 2. SPLIT BAR EXPORT (Each variant on its own dedicated card)
    split_export = []
    for rec in export_records:
        rows = []
        for item in rec['ingredients']:
            lbl = f"{item['name']} ({item['prep_note']})" if item.get('prep_note') else item['name']
            rows.append({'ingredient': lbl, 'values': [item['qty_display']]})
        split_export.append({
            'parent_name': rec['title'],
            'category': rec['category'],
            'description': rec['description'],
            'image_path': rec['image_path'],
            'variants': [rec['variant_name']],
            'rows': rows,
            'procedures': rec['procedures'],
            'variant_procedures': []
        })

    cheatsheet_pages = [grouped_export[i:i + 4] for i in range(0, len(grouped_export), 4)]
    split_cheatsheet_pages = [split_export[i:i + 4] for i in range(0, len(split_export), 4)]

    return render_template(
        'recipe_guide_print.html',
        username=username,
        brand_name=brand_name,
        template_mode=template_mode,
        recipe_type=recipe_type,
        export_records=export_records,
        grouped_export=grouped_export,
        cheatsheet_pages=cheatsheet_pages,
        split_export=split_export,
        split_cheatsheet_pages=split_cheatsheet_pages
    )