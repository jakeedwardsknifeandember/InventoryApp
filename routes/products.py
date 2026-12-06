# routes/products.py - Complete Product Catalog, Suggested Pricing, Multi-Category Printable Menu Sheet, Costing, Lifecycle & Relational Modifier Controller
from flask import Blueprint, request, redirect, session, render_template, flash, jsonify
from modules.database import InventoryDB
import pandas as pd
import sqlite3
import re

products_bp = Blueprint('products', __name__)

def get_target_food_cost_pct(db_path):
    """Retrieves saved Target Food Cost % from Store_Settings (defaults to 28.0%)."""
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Store_Settings (
                Setting_Key TEXT PRIMARY KEY,
                Setting_Value TEXT
            )
        """)
        cursor.execute("SELECT Setting_Value FROM Store_Settings WHERE Setting_Key = 'target_food_cost_pct'")
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            val = float(row[0])
            if 1.0 <= val <= 99.0:
                return val
    except Exception:
        pass
    return 28.0

def save_target_food_cost_pct(db_path, pct_val):
    conn = sqlite3.connect(db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Store_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT
        )
    """)
    cursor.execute(
        "INSERT OR REPLACE INTO Store_Settings (Setting_Key, Setting_Value) VALUES ('target_food_cost_pct', ?)",
        (str(round(float(pct_val), 2)),)
    )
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

def ensure_product_modifier_tables(db_path):
    """Ensures Modifier_Groups, Modifiers (with Group_ID migration), and Product_Modifiers relational tables exist."""
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Modifier_Groups (
                Group_ID TEXT PRIMARY KEY,
                Group_Name TEXT NOT NULL,
                Selection_Type TEXT DEFAULT 'multiple',
                Active TEXT DEFAULT 'Yes'
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Modifiers (
                Modifier_ID TEXT PRIMARY KEY,
                Group_ID TEXT DEFAULT '',
                Modifier_Name TEXT,
                Category TEXT DEFAULT 'General',
                Price REAL DEFAULT 0.0,
                Active TEXT DEFAULT 'Yes'
            )
        """)

        cursor.execute("PRAGMA table_info(Modifiers)")
        cols = [col[1] for col in cursor.fetchall()]
        if 'Group_ID' not in cols:
            cursor.execute("ALTER TABLE Modifiers ADD COLUMN Group_ID TEXT DEFAULT ''")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Product_Modifiers (
                Product_ID TEXT,
                Group_ID TEXT,
                PRIMARY KEY (Product_ID, Group_ID)
            )
        """)

        cursor.execute("SELECT COUNT(*) FROM Modifiers WHERE Group_ID IS NULL OR TRIM(Group_ID) = ''")
        orphaned_count = cursor.fetchone()[0]
        if orphaned_count > 0:
            cursor.execute("SELECT Group_ID FROM Modifier_Groups WHERE Group_Name = 'Add-ons & Upgrades'")
            row = cursor.fetchone()
            if row:
                grp_id = row[0]
            else:
                grp_id = 'MODGRP001'
                cursor.execute("INSERT OR IGNORE INTO Modifier_Groups (Group_ID, Group_Name, Selection_Type, Active) VALUES (?, 'Add-ons & Upgrades', 'multiple', 'Yes')", (grp_id,))
            cursor.execute("UPDATE Modifiers SET Group_ID = ? WHERE Group_ID IS NULL OR TRIM(Group_ID) = ''", (grp_id,))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Product modifier tables migration error: {e}")

def heal_product_variants(db_path):
    """Automatically repairs NULL/blank Parent_Item & Variant_Name and extracts 'Parent (Variant)' names so variants stay grouped."""
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()
        cursor.execute("SELECT Product_ID, Product_Name, Parent_Item, Variant_Name FROM Products")
        rows = cursor.fetchall()

        for pid, pname, parent, variant in rows:
            pname_s = str(pname or '').strip()
            parent_s = str(parent or '').strip()
            variant_s = str(variant or '').strip()

            if variant_s.lower() in ('', 'none', 'nan', 'null'):
                variant_s = 'Regular'
            if parent_s.lower() in ('', 'none', 'nan', 'null'):
                parent_s = pname_s

            # Auto-extract "Parent (Variant)" when Parent_Item was flattened to Product_Name
            if parent_s.lower() == pname_s.lower():
                m_paren = re.match(r'^(.+?)\s*\(([^)]+)\)\s*$', pname_s)
                if m_paren:
                    parent_s = m_paren.group(1).strip()
                    variant_s = m_paren.group(2).strip()
                else:
                    m_prefix = re.match(r'^(Hot|Iced|Warm|Cold)\s*[-–:]\s*(.+)$', pname_s, re.IGNORECASE)
                    if m_prefix:
                        parent_s = m_prefix.group(2).strip()
                        if variant_s == 'Regular':
                            variant_s = m_prefix.group(1).capitalize()

            if parent_s != str(parent or '') or variant_s != str(variant or ''):
                cursor.execute(
                    "UPDATE Products SET Parent_Item = ?, Variant_Name = ? WHERE Product_ID = ?",
                    (parent_s, variant_s, pid)
                )

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Product variant healing warning: {e}")

def sync_product_categories(db_path):
    """Automatically synchronizes unique product categories into the Categories table."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        cursor.execute("SELECT DISTINCT Category FROM Products WHERE Category IS NOT NULL AND TRIM(Category) != '';")
        prod_cats = [r[0].strip() for r in cursor.fetchall() if r and r[0]]
        
        cursor.execute("SELECT Category_Name FROM Categories;")
        existing_cats = [r[0].strip().lower() for r in cursor.fetchall() if r and r[0]]
        
        cursor.execute("SELECT Category_ID FROM Categories WHERE Category_ID LIKE 'CAT%';")
        existing_ids = [r[0] for r in cursor.fetchall() if r and r[0]]
        nums = []
        for cid in existing_ids:
            try:
                nums.append(int(cid.replace('CAT', '')))
            except ValueError:
                pass
        next_num = max(nums) + 1 if nums else 1

        for cat in prod_cats:
            if cat.lower() not in existing_cats:
                cat_id = f"CAT{next_num:03d}"
                cursor.execute("INSERT INTO Categories (Category_ID, Category_Name, Active) VALUES (?, ?, 'Yes')", (cat_id, cat))
                existing_cats.append(cat.lower())
                next_num += 1
                
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Category auto-sync error: {e}")

@products_bp.route('/portal/<username>/products/inline-update', methods=['POST'])
def inline_update_product(username):
    """Instant AJAX endpoint for inline editing Selling Price, Category, or Target Food Cost %."""
    username = username.lower().strip()
    if session.get('logged_in_user') != username and not session.get('is_admin'):
        return jsonify({'status': 'error', 'message': 'Unauthorized'}), 401
    
    if session.get('staff_role') != 'Platform Owner Admin':
        return jsonify({'status': 'error', 'message': 'Strictly reserved for Platform Owner Admin'}), 403

    client_db_path = f"data/client_{username}.db"
    db = InventoryDB(client_db_path)

    try:
        payload = request.get_json(force=True)
    except Exception:
        return jsonify({'status': 'error', 'message': 'Malformed JSON payload'}), 400

    update_type = payload.get('type')

    if update_type == 'target_food_cost':
        try:
            new_pct = float(payload.get('target_pct', 28.0))
        except (ValueError, TypeError):
            return jsonify({'status': 'error', 'message': 'Invalid percentage'}), 400
        if new_pct < 1.0 or new_pct > 99.0:
            return jsonify({'status': 'error', 'message': 'Target Food Cost % must be between 1% and 99%'}), 400
        save_target_food_cost_pct(client_db_path, new_pct)
        return jsonify({'status': 'success', 'target_pct': new_pct})

    if update_type == 'price':
        product_id = str(payload.get('product_id', '')).strip()
        try:
            new_price = float(payload.get('price', 0.0))
        except (ValueError, TypeError):
            return jsonify({'status': 'error', 'message': 'Invalid price value'}), 400

        if new_price < 0:
            return jsonify({'status': 'error', 'message': 'Price cannot be negative'}), 400

        conn = sqlite3.connect(client_db_path, timeout=20.0)
        cursor = conn.cursor()

        cursor.execute("SELECT Cost_Price FROM Products WHERE Product_ID = ?", (product_id,))
        row = cursor.fetchone()
        cost_price = float(row[0] or 0.0) if row else 0.0

        margin_pct = ((new_price - cost_price) / new_price * 100.0) if new_price > 0 else 0.0

        cursor.execute("""
            UPDATE Products 
            SET Selling_Price = ?, Margin_Percentage = ? 
            WHERE Product_ID = ?
        """, (new_price, margin_pct, product_id))

        conn.commit()
        conn.close()

        db.update_all_product_costs()

        return jsonify({
            'status': 'success',
            'product_id': product_id,
            'selling_price': new_price,
            'cost_price': cost_price,
            'margin_pct': margin_pct
        })

    elif update_type == 'category':
        new_category = str(payload.get('category', '')).strip()
        target_type = payload.get('target_type', 'product')
        parent_item = str(payload.get('parent_item', '')).strip()
        product_id = str(payload.get('product_id', '')).strip()

        if not new_category:
            return jsonify({'status': 'error', 'message': 'Category name cannot be empty'}), 400

        conn = sqlite3.connect(client_db_path, timeout=20.0)
        cursor = conn.cursor()

        if target_type == 'parent' and parent_item:
            cursor.execute("""
                UPDATE Products 
                SET Category = ? 
                WHERE LOWER(TRIM(Parent_Item)) = LOWER(TRIM(?))
            """, (new_category, parent_item))
        elif product_id:
            cursor.execute("""
                UPDATE Products 
                SET Category = ? 
                WHERE Product_ID = ?
            """, (new_category, product_id))

        conn.commit()
        conn.close()

        sync_product_categories(client_db_path)

        return jsonify({
            'status': 'success',
            'new_category': new_category,
            'message': f"Category updated to '{new_category}' successfully."
        })

    return jsonify({'status': 'error', 'message': 'Invalid update type'}), 400

@products_bp.route('/portal/<username>/products', methods=['GET', 'POST'])
def web_products_tab(username):
    username = username.lower().strip()
    
    if session.get('logged_in_user') != username: 
        return redirect('/login')

    if session.get('staff_role') != 'Platform Owner Admin':
        flash('Unauthorized access: Products management is strictly reserved for Platform Owner Admins.', 'danger')
        return redirect(f"/portal/{username}")
    
    client_db_path = f"data/client_{username}.db"
    db = InventoryDB(client_db_path)
    ensure_product_modifier_tables(client_db_path)
    heal_product_variants(client_db_path)
    sync_product_categories(client_db_path)
    
    current_status = request.args.get('status', 'Yes')
    operator = session.get('logged_in_user', username)
    target_food_cost_pct = get_target_food_cost_pct(client_db_path)
    
    if request.method == 'POST':
        action = request.form.get('action_type')
        
        if action == 'add_product':
            parent_item = request.form.get('parent_item', '').strip()
            variant_name = request.form.get('variant_name', 'Regular').strip()
            
            if not variant_name or variant_name.lower() in ['none', 'nan', 'null', '']:
                variant_name = 'Regular'
            
            if not parent_item:
                parent_item = request.form.get('name', '').strip() 
                
            product_name = f"{parent_item} ({variant_name})" if variant_name.lower() != 'regular' else parent_item
            
            df_check = db.read_tab('Products')
            if not df_check.empty and 'Parent_Item' in df_check.columns and 'Variant_Name' in df_check.columns:
                conflict = df_check[(df_check['Parent_Item'].astype(str).str.lower() == parent_item.lower()) & 
                                    (df_check['Variant_Name'].astype(str).str.lower() == variant_name.lower())]
                if not conflict.empty:
                    return redirect(f"/portal/{username}/products?error=Variant '{variant_name}' already exists under the '{parent_item}' product line.&status={current_status}")
                    
            new_prod_id = db.generate_product_id()
            success, msg = db.add_product({
                'Product_ID': new_prod_id,
                'Product_Name': product_name,
                'Parent_Item': parent_item,
                'Variant_Name': variant_name,
                'Category': request.form.get('category', 'General'),
                'Selling_Price': float(request.form.get('selling_price', 0) or 0.0),
                'Active': request.form.get('status', 'Yes')
            }, username=operator)

            if success:
                selected_mod_groups = request.form.getlist('modifier_groups[]')
                if selected_mod_groups:
                    conn = sqlite3.connect(client_db_path, timeout=20.0)
                    cursor = conn.cursor()
                    for gid in selected_mod_groups:
                        cursor.execute("INSERT OR IGNORE INTO Product_Modifiers (Product_ID, Group_ID) VALUES (?, ?)", (new_prod_id, gid))
                    conn.commit()
                    conn.close()
            
            db.update_all_product_costs()
            heal_product_variants(client_db_path)
            sync_product_categories(client_db_path)
            alert_type = 'success' if success else 'danger'
            return redirect(f"/portal/{username}/products?status=Yes&msg={msg}&alert_type={alert_type}")
            
        elif action == 'edit_product':
            parent_item = request.form.get('parent_item', '').strip()
            variant_name = request.form.get('variant_name', 'Regular').strip()
            product_id = request.form.get('product_id')
            
            if not variant_name or variant_name.lower() in ['none', 'nan', 'null', '']:
                variant_name = 'Regular'
            
            if not parent_item:
                parent_item = request.form.get('name', '').strip() 
                
            product_name = f"{parent_item} ({variant_name})" if variant_name.lower() != 'regular' else parent_item
            
            df_check = db.read_tab('Products')
            if not df_check.empty and 'Parent_Item' in df_check.columns and 'Variant_Name' in df_check.columns:
                other_prods = df_check[df_check['Product_ID'] != product_id]
                conflict = other_prods[(other_prods['Parent_Item'].astype(str).str.lower() == parent_item.lower()) & 
                                       (other_prods['Variant_Name'].astype(str).str.lower() == variant_name.lower())]
                if not conflict.empty:
                    return redirect(f"/portal/{username}/products?error=Another variant named '{variant_name}' already exists under the '{parent_item}' product line.&status={current_status}")
                    
            success, msg = db.update_product(product_id, {
                'Product_Name': product_name,
                'Parent_Item': parent_item,
                'Variant_Name': variant_name,
                'Category': request.form.get('category', 'General'),
                'Selling_Price': float(request.form.get('selling_price', 0) or 0.0),
                'Active': request.form.get('status', 'Yes')
            }, username=operator)

            selected_mod_groups = request.form.getlist('modifier_groups[]')
            conn = sqlite3.connect(client_db_path, timeout=20.0)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM Product_Modifiers WHERE Product_ID = ?", (product_id,))
            for gid in selected_mod_groups:
                cursor.execute("INSERT OR IGNORE INTO Product_Modifiers (Product_ID, Group_ID) VALUES (?, ?)", (product_id, gid))
            conn.commit()
            conn.close()
            
            db.update_all_product_costs()
            heal_product_variants(client_db_path)
            sync_product_categories(client_db_path)
            alert_type = 'success' if success else 'danger'
            return redirect(f"/portal/{username}/products?status={current_status}&msg={msg}&alert_type={alert_type}")
            
        elif action == 'delete_product':
            product_id = request.form.get('product_id')
            success, msg = db.delete_product(product_id, username=operator)
            
            conn = sqlite3.connect(client_db_path, timeout=20.0)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM Product_Modifiers WHERE Product_ID = ?", (product_id,))
            conn.commit()
            conn.close()

            db.update_all_product_costs()
            alert_type = 'success' if success else 'danger'
            return redirect(f"/portal/{username}/products?status={current_status}&msg={msg}&alert_type={alert_type}")

        elif action == 'reactivate_product':
            product_id = request.form.get('product_id')
            if hasattr(db, 'reactivate_product'):
                success, msg = db.reactivate_product(product_id, username=operator)
            else:
                success, msg = db.update_product(product_id, {'Active': 'Yes'}, username=operator)
                if success:
                    msg = f"Product {product_id} reactivated and restored to active menu."
            db.update_all_product_costs()
            alert_type = 'success' if success else 'danger'
            return redirect(f"/portal/{username}/products?status=Yes&msg={msg}&alert_type={alert_type}")

        return redirect(f"/portal/{username}/products?status={current_status}")

    all_modifier_groups = []
    product_modifiers_map = {}

    conn = sqlite3.connect(client_db_path, timeout=20.0)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT mg.Group_ID, mg.Group_Name, mg.Selection_Type, COUNT(m.Modifier_ID)
        FROM Modifier_Groups mg
        LEFT JOIN Modifiers m ON mg.Group_ID = m.Group_ID AND (m.Active = 'Yes' OR m.Active = 'YES')
        WHERE (mg.Active = 'Yes' OR mg.Active = 'YES')
        GROUP BY mg.Group_ID, mg.Group_Name, mg.Selection_Type
        ORDER BY mg.Group_Name ASC
    """)
    for gid, gname, stype, opt_cnt in cursor.fetchall():
        all_modifier_groups.append({
            'Group_ID': gid,
            'Group_Name': gname,
            'Selection_Type': stype or 'multiple',
            'Option_Count': opt_cnt
        })

    cursor.execute("SELECT Product_ID, Group_ID FROM Product_Modifiers")
    for pid, gid in cursor.fetchall():
        pid_s = str(pid).strip()
        if pid_s not in product_modifiers_map:
            product_modifiers_map[pid_s] = []
        product_modifiers_map[pid_s].append(str(gid).strip())

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Categories (
            Category_ID TEXT PRIMARY KEY,
            Category_Name TEXT,
            Active TEXT DEFAULT 'Yes'
        )
    """)
    cursor.execute("""
        SELECT DISTINCT TRIM(Category_Name) 
        FROM Categories 
        WHERE (Active = 'Yes' OR Active = 'YES' OR Active = '1' OR Active IS NULL)
          AND Category_Name IS NOT NULL 
          AND TRIM(Category_Name) != ''
        ORDER BY Category_Name ASC
    """)
    master_categories = [r[0] for r in cursor.fetchall() if r and r[0]]
    conn.close()

    search = request.args.get('search', '').lower()
    status = request.args.get('status', 'Yes')
    category = request.args.get('category', 'All')
    sort_by = request.args.get('sort_by', 'id')
    order = request.args.get('order', 'asc')

    df = db.read_tab('Products')
    
    all_products_raw = []
    grouped_products = {}
    unique_parents = []
    total_count = 0

    prod_categories = []
    target_ratio = target_food_cost_pct / 100.0 if target_food_cost_pct > 0 else 0.28

    if not df.empty:
        df['Selling_Price'] = pd.to_numeric(df['Selling_Price'], errors='coerce').fillna(0.0)
        df['Cost_Price'] = pd.to_numeric(df['Cost_Price'], errors='coerce').fillna(0.0)
        df['Margin_Percentage'] = pd.to_numeric(df['Margin_Percentage'], errors='coerce').fillna(0.0)

        df['Cash_Profit'] = df['Selling_Price'] - df['Cost_Price']
        df['Suggested_Price'] = (df['Cost_Price'] / target_ratio).round(2)
        df['Food_Cost_Pct'] = 0.0
        mask = df['Selling_Price'] > 0
        df.loc[mask, 'Food_Cost_Pct'] = (df.loc[mask, 'Cost_Price'] / df.loc[mask, 'Selling_Price']) * 100.0

        if 'Category' in df.columns:
            prod_categories = [str(c).strip() for c in df['Category'].dropna().unique() if str(c).strip()]

    seen_cats = set()
    categories = []
    for c in master_categories + prod_categories:
        if c.lower() not in seen_cats:
            seen_cats.add(c.lower())
            categories.append(c)
    categories.sort(key=lambda s: s.lower())

    if not df.empty:
        if 'Parent_Item' not in df.columns:
            df['Parent_Item'] = None
        if 'Variant_Name' not in df.columns:
            df['Variant_Name'] = 'Regular'

        for idx, row in df.iterrows():
            raw_p = row.get('Parent_Item')
            raw_v = row.get('Variant_Name')
            raw_name = str(row.get('Product_Name') or '').strip()

            v_str = str(raw_v).strip() if pd.notna(raw_v) else ''
            if v_str.lower() in ['', 'nan', 'none', 'null']:
                v_str = 'Regular'

            p_str = str(raw_p).strip() if pd.notna(raw_p) else ''
            if p_str.lower() in ['', 'nan', 'none', 'null'] or p_str.lower() == raw_name.lower():
                m_paren = re.match(r'^(.+?)\s*\(([^)]+)\)\s*$', raw_name)
                if m_paren:
                    p_str = m_paren.group(1).strip()
                    v_str = m_paren.group(2).strip()
                else:
                    match = re.match(r'^(Hot|Iced|Warm|Cold)\s*[-–:]\s*(.+)$', raw_name, re.IGNORECASE)
                    if match:
                        p_str = match.group(2).strip()
                        if v_str == 'Regular':
                            v_str = match.group(1).capitalize()
                    else:
                        p_str = raw_name

            df.at[idx, 'Parent_Item'] = p_str
            df.at[idx, 'Variant_Name'] = v_str

        all_products_raw = df.to_dict('records')

        if search:
            df = df[df['Product_Name'].astype(str).str.lower().str.contains(search) | 
                    df['Product_ID'].astype(str).str.lower().str.contains(search) |
                    df['Parent_Item'].astype(str).str.lower().str.contains(search)]

        if status != 'All':
            df = df[df['Active'].astype(str).str.upper() == status.upper()]

        if category != 'All':
            df = df[df['Category'] == category]

        ascending = (order == 'asc')
        if sort_by == 'id':
            df = df.sort_values('Product_ID', ascending=ascending)
        elif sort_by == 'name':
            df = df.sort_values(['Parent_Item', 'Variant_Name'], ascending=[ascending, True])
        elif sort_by == 'category':
            df = df.sort_values(['Category', 'Parent_Item'], ascending=[ascending, True])
        elif sort_by == 'price':
            df = df.sort_values('Selling_Price', ascending=ascending)
        elif sort_by == 'cost':
            df = df.sort_values('Cost_Price', ascending=ascending)
        elif sort_by == 'suggested':
            df = df.sort_values('Suggested_Price', ascending=ascending)
        elif sort_by == 'margin':
            df = df.sort_values('Margin_Percentage', ascending=ascending)
        elif sort_by == 'food_cost':
            df = df.sort_values('Food_Cost_Pct', ascending=ascending)
        elif sort_by == 'status':
            df = df.sort_values(['Active', 'Parent_Item'], ascending=[ascending, True])
        else:
            df = df.sort_values('Product_ID', ascending=True)

        total_count = len(df)
        
        products_list = df.to_dict('records')
        for p in products_list:
            parent = str(p.get('Parent_Item') or p.get('Product_Name') or 'General Item').strip()
            if parent not in grouped_products:
                grouped_products[parent] = []
            grouped_products[parent].append(p)
            
        unique_parents = sorted(list(set(df['Parent_Item'].dropna().tolist())))

    return render_template(
        'products.html', 
        username=username, 
        grouped_products=grouped_products,
        unique_parents=unique_parents,
        all_products_raw=all_products_raw,
        categories=categories,
        all_modifier_groups=all_modifier_groups,
        product_modifiers_map=product_modifiers_map,
        total_count=total_count,
        target_food_cost_pct=target_food_cost_pct,
        error_msg=request.args.get('error', ''),
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        current_search=request.args.get('search', ''),
        current_status=status,
        current_category=category,
        current_sort=sort_by,
        current_order=order
    )


@products_bp.route('/portal/<username>/products/print-menu', methods=['GET', 'POST'])
def print_menu_sheet(username):
    """Generates a customizable printable Menu & Pricing Sheet with multi-category toggles and column toggles."""
    username = username.lower().strip()
    if session.get('logged_in_user') != username and not session.get('is_admin'):
        return redirect('/login')

    client_db_path = f"data/client_{username}.db"
    db = InventoryDB(client_db_path)
    brand_name = get_store_brand_name(client_db_path, username)

    src = request.form if request.method == 'POST' else request.args
    selected_categories = request.form.getlist('selected_categories[]') if request.method == 'POST' else request.args.getlist('selected_categories')
    selected_cats_clean = [c.strip() for c in selected_categories if c.strip()]

    status_filter = src.get('status', 'Yes').strip()
    target_pct = float(src.get('target_food_cost_pct', get_target_food_cost_pct(client_db_path)) or 28.0)
    if target_pct <= 0:
        target_pct = 28.0
    target_ratio = target_pct / 100.0

    show_price = (src.get('show_price', 'no').lower() == 'yes')
    show_cost = (src.get('show_cost', 'no').lower() == 'yes')
    show_suggested = (src.get('show_suggested', 'no').lower() == 'yes')
    show_margin = (src.get('show_margin', 'no').lower() == 'yes')
    show_food_cost = (src.get('show_food_cost', 'no').lower() == 'yes')

    df = db.read_tab('Products')
    grouped_menu = {}
    all_available_categories = []

    if not df.empty:
        df['Selling_Price'] = pd.to_numeric(df['Selling_Price'], errors='coerce').fillna(0.0)
        df['Cost_Price'] = pd.to_numeric(df['Cost_Price'], errors='coerce').fillna(0.0)
        df['Margin_Percentage'] = pd.to_numeric(df['Margin_Percentage'], errors='coerce').fillna(0.0)

        if status_filter != 'All':
            df = df[df['Active'].astype(str).str.upper() == status_filter.upper()]

        df = df.sort_values(['Category', 'Product_Name'], ascending=[True, True])
        all_available_categories = sorted(list({str(c).strip() for c in df['Category'].dropna().unique() if str(c).strip()}))

        if not selected_cats_clean:
            selected_cats_clean = list(all_available_categories)

        for _, row in df.iterrows():
            cat = str(row.get('Category', 'General') or 'General').strip()
            sell_p = float(row['Selling_Price'])
            cost_p = float(row['Cost_Price'])
            sugg_p = round(cost_p / target_ratio, 2) if cost_p > 0 else 0.0
            margin_amt = sell_p - cost_p
            margin_pct = (margin_amt / sell_p * 100.0) if sell_p > 0 else 0.0
            fc_pct = (cost_p / sell_p * 100.0) if sell_p > 0 else 0.0

            grouped_menu.setdefault(cat, []).append({
                'id': str(row['Product_ID']),
                'name': str(row['Product_Name']),
                'selling_price': sell_p,
                'cost_price': cost_p,
                'suggested_price': sugg_p,
                'margin_amt': margin_amt,
                'margin_pct': margin_pct,
                'food_cost_pct': fc_pct,
                'underpriced': (sugg_p > 0 and sell_p < sugg_p)
            })

    return render_template(
        'products_menu_print.html',
        username=username,
        brand_name=brand_name,
        grouped_menu=grouped_menu,
        all_available_categories=all_available_categories,
        selected_categories=selected_cats_clean,
        target_pct=target_pct,
        show_price=show_price,
        show_cost=show_cost,
        show_suggested=show_suggested,
        show_margin=show_margin,
        show_food_cost=show_food_cost
    )