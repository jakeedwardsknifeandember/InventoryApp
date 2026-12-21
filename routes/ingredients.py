# routes/ingredients.py - Enterprise Raw Materials, Prepped Sub-Assembly, Brand Support & Dual-Tier (Piece + Case) Direct-Sale POS Controller
from flask import Blueprint, request, redirect, session, render_template, flash
from modules.database import InventoryDB, _clean_brand, format_ingredient_display_name
from urllib.parse import quote
import pandas as pd
import sqlite3
from collections import defaultdict

ingredients_bp = Blueprint('ingredients', __name__)


def heal_duplicate_ingredients(client_db_path):
    """
    Automatically detects and merges case-insensitive duplicate ingredients
    sharing the exact same (Ingredient_Name, Brand) pair while preserving
    distinct brands of the same item (e.g., Milk [Laciate] vs Milk [Jersey]):
    1. Sums their combined physical inventory stock into one master record.
    2. Re-points all Recipes, Modifier_Recipes, and Prep_Recipes to the master ID.
    3. Purges the duplicate record, breaking UI validation deadlocks.
    """
    try:
        conn = sqlite3.connect(client_db_path, timeout=20.0)
        cursor = conn.cursor()

        cursor.execute("PRAGMA table_info(Ingredients)")
        ing_cols = [row[1] for row in cursor.fetchall()]
        if 'Brand' not in ing_cols:
            cursor.execute("ALTER TABLE Ingredients ADD COLUMN Brand TEXT DEFAULT ''")
            conn.commit()

        cursor.execute(
            "SELECT Ingredient_ID, Ingredient_Name, Brand, Current_Stock, Cost_Per_Unit, Purchase_Cost, Pack_Size FROM Ingredients"
        )
        rows = cursor.fetchall()

        grouped = defaultdict(list)
        for r in rows:
            clean_name = _clean_brand(r[1])
            clean_brand = _clean_brand(r[2])
            norm_key = (clean_name.lower(), clean_brand.lower())
            grouped[norm_key].append({
                'id': str(r[0]),
                'name': clean_name,
                'brand': clean_brand,
                'stock': float(r[3] or 0.0),
                'cost': float(r[4] or 0.0),
                'p_cost': float(r[5] or 0.0),
                'pack_size': float(r[6] or 1.0)
            })

        for norm_key, items in grouped.items():
            if len(items) > 1:
                primary = items[0]
                for it in items:
                    if it['name'] and it['name'] != it['name'].upper() and it['name'][0].isupper():
                        primary = it
                        break

                duplicates = [it for it in items if it['id'] != primary['id']]
                combined_stock = sum(it['stock'] for it in items)

                best_cost = primary['cost']
                best_pcost = primary['p_cost']
                best_pack = primary['pack_size']
                for it in items:
                    if it['cost'] > 0 and best_cost == 0:
                        best_cost = it['cost']
                        best_pcost = it['p_cost']
                        best_pack = it['pack_size']

                cursor.execute("""
                    UPDATE Ingredients 
                    SET Current_Stock = ?, Cost_Per_Unit = ?, Purchase_Cost = ?, Pack_Size = ?
                    WHERE Ingredient_ID = ?
                """, (combined_stock, best_cost, best_pcost, best_pack, primary['id']))

                for dup in duplicates:
                    dup_id = dup['id']

                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
                    if cursor.fetchone():
                        cursor.execute("SELECT Product_ID FROM Recipes WHERE Ingredient_ID = ?", (dup_id,))
                        for (pid,) in cursor.fetchall():
                            cursor.execute("SELECT COUNT(*) FROM Recipes WHERE Product_ID = ? AND Ingredient_ID = ?", (pid, primary['id']))
                            if cursor.fetchone()[0] == 0:
                                cursor.execute("UPDATE Recipes SET Ingredient_ID = ? WHERE Product_ID = ? AND Ingredient_ID = ?", (primary['id'], pid, dup_id))
                            else:
                                cursor.execute("DELETE FROM Recipes WHERE Product_ID = ? AND Ingredient_ID = ?", (pid, dup_id))

                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifier_Recipes'")
                    if cursor.fetchone():
                        cursor.execute("SELECT Modifier_ID FROM Modifier_Recipes WHERE Ingredient_ID = ?", (dup_id,))
                        for (mid,) in cursor.fetchall():
                            cursor.execute("SELECT COUNT(*) FROM Modifier_Recipes WHERE Modifier_ID = ? AND Ingredient_ID = ?", (mid, primary['id']))
                            if cursor.fetchone()[0] == 0:
                                cursor.execute("UPDATE Modifier_Recipes SET Ingredient_ID = ? WHERE Modifier_ID = ? AND Ingredient_ID = ?", (primary['id'], mid, dup_id))
                            else:
                                cursor.execute("DELETE FROM Modifier_Recipes WHERE Modifier_ID = ? AND Ingredient_ID = ?", (mid, dup_id))

                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Prep_Recipes'")
                    if cursor.fetchone():
                        cursor.execute("UPDATE Prep_Recipes SET Raw_Ingredient_ID = ? WHERE Raw_Ingredient_ID = ?", (primary['id'], dup_id))
                        cursor.execute("UPDATE Prep_Recipes SET Prepped_Ingredient_ID = ? WHERE Prepped_Ingredient_ID = ?", (primary['id'], dup_id))

                    cursor.execute("DELETE FROM Ingredients WHERE Ingredient_ID = ?", (dup_id,))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Duplicate healing warning: {e}")


def permanently_delete_ingredient(client_db_path, ingredient_id):
    """Permanently deletes an ingredient if it is not linked to any active Product Recipe, Prep Recipe, or Modifier Recipe."""
    conn = sqlite3.connect(client_db_path, timeout=20.0)
    cursor = conn.cursor()

    cursor.execute("SELECT Ingredient_Type FROM Ingredients WHERE Ingredient_ID = ?", (ingredient_id,))
    row = cursor.fetchone()
    ing_type = str(row[0]).upper().strip() if row and row[0] else 'RAW'
    if ing_type not in ['RAW', 'PREPPED']:
        ing_type = 'RAW'

    # 1. Check Finished Product Recipes (including active Direct-Sale POS links)
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Recipes'")
    if cursor.fetchone():
        cursor.execute("SELECT COUNT(*) FROM Recipes WHERE Ingredient_ID = ?", (ingredient_id,))
        if cursor.fetchone()[0] > 0:
            conn.close()
            return False, "Cannot delete! This ingredient is linked to a Menu Product or Direct-Sale POS item. Turn off 'Sell on POS' or unlink its recipe first.", ing_type

    # 2. Check Kitchen Prep Sub-Recipes
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Prep_Recipes'")
    if cursor.fetchone():
        cursor.execute(
            "SELECT COUNT(*) FROM Prep_Recipes WHERE Raw_Ingredient_ID = ? OR Prepped_Ingredient_ID = ?",
            (ingredient_id, ingredient_id)
        )
        if cursor.fetchone()[0] > 0:
            conn.close()
            return False, "Cannot delete! This ingredient is currently linked inside a Kitchen Prep Sub-Recipe.", ing_type

    # 3. Check Modifier Recipes
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Modifier_Recipes'")
    if cursor.fetchone():
        cursor.execute("SELECT COUNT(*) FROM Modifier_Recipes WHERE Ingredient_ID = ?", (ingredient_id,))
        if cursor.fetchone()[0] > 0:
            conn.close()
            return False, "Cannot delete! This ingredient is currently linked to a Modifier Add-on Recipe.", ing_type

    cursor.execute("DELETE FROM Ingredients WHERE Ingredient_ID = ?", (ingredient_id,))
    conn.commit()
    conn.close()
    return True, "Ingredient permanently deleted.", ing_type


def _safe_float_val(val, default=0.0):
    try:
        if val is None or str(val).strip() == '':
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def sync_direct_sale_pos_product(db, ingredient_id, ing_name, base_unit, pack_size, purchase_unit,
                                 sell_on_pos, selling_price, pos_category, variant_name, deduct_qty,
                                 brand='', enable_bulk_pos=False, bulk_selling_price=0.0,
                                 bulk_variant_name='', bulk_deduct_qty=0.0, username="System"):
    """
    Creates, updates, or archives/deletes Direct-Sale POS Products sharing one warehouse stock ledger:
      - Tier 1 (Single / Retail): DIST_<Ingredient_ID>
      - Tier 2 (Bulk / Case):     DIST_CASE_<Ingredient_ID>
    """
    dist_pid = f"DIST_{ingredient_id}"
    bulk_pid = f"DIST_CASE_{ingredient_id}"

    products_df = db.read_tab('Products')
    existing_pids = set(products_df['Product_ID'].astype(str).values) if (products_df is not None and not products_df.empty and 'Product_ID' in products_df.columns) else set()
    dist_exists = dist_pid in existing_pids
    bulk_exists = bulk_pid in existing_pids

    if not sell_on_pos:
        if dist_exists:
            db.delete_product(dist_pid, username=username)
        if bulk_exists:
            db.delete_product(bulk_pid, username=username)
        return

    clean_cat = (pos_category or 'Distribution / Supplies').strip() or 'Distribution / Supplies'
    clean_brand = _clean_brand(brand)
    display_base = format_ingredient_display_name(ing_name, clean_brand)

    # Ensure POS Category exists in Categories table
    cats_df = db.read_tab('Categories')
    existing_cats = [str(c).strip().lower() for c in cats_df['Category_Name'].dropna()] if not cats_df.empty and 'Category_Name' in cats_df.columns else []
    if clean_cat.lower() not in existing_cats:
        db.add_category(clean_cat, username=username)

    def _upsert_pos_tier(target_pid, exists_flag, tier_variant, tier_price, tier_deduct, prep_note):
        clean_var = (tier_variant or 'Pack').strip() or 'Pack'
        clean_price = max(0.0, _safe_float_val(tier_price, 0.0))
        clean_deduct = _safe_float_val(tier_deduct, 1.0)
        if clean_deduct <= 0:
            clean_deduct = 1.0

        if clean_var.lower() != 'regular':
            display_name = f"{display_base} - {clean_var}" if clean_brand else f"{display_base} ({clean_var})"
        else:
            display_name = display_base

        if exists_flag:
            db.update_product(target_pid, {
                'Product_Name': display_name,
                'Parent_Item': display_base,
                'Variant_Name': clean_var,
                'Category': clean_cat,
                'Selling_Price': round(clean_price, 2),
                'Active': 'Yes'
            }, username=username)
        else:
            db.add_product({
                'Product_ID': target_pid,
                'Product_Name': display_name,
                'Parent_Item': display_base,
                'Variant_Name': clean_var,
                'Category': clean_cat,
                'Selling_Price': round(clean_price, 2),
                'Active': 'Yes'
            }, username=username)

        db.save_recipe(target_pid, [{
            'ingredient_id': ingredient_id,
            'quantity': clean_deduct,
            'unit': base_unit,
            'prep_note': prep_note
        }], username=username)

    # 1. Upsert Tier 1 (Single / Retail)
    default_single_deduct = 1.0 if base_unit.lower() in ('pcs', 'portion', 'serving') else max(1.0, _safe_float_val(pack_size, 1.0))
    single_deduct = _safe_float_val(deduct_qty, default_single_deduct)
    if single_deduct <= 0:
        single_deduct = default_single_deduct
    single_variant = (variant_name or ('Piece' if base_unit.lower() in ('pcs', 'portion', 'serving') else (purchase_unit or 'Pack'))).strip()

    _upsert_pos_tier(
        target_pid=dist_pid,
        exists_flag=dist_exists,
        tier_variant=single_variant,
        tier_price=selling_price,
        tier_deduct=single_deduct,
        prep_note='Direct POS Sale / Single Tier'
    )

    # 2. Upsert or Deactivate Tier 2 (Bulk / Case Wholesale)
    clean_bulk_price = max(0.0, _safe_float_val(bulk_selling_price, 0.0))
    if enable_bulk_pos and clean_bulk_price > 0:
        default_bulk_deduct = max(1.0, _safe_float_val(pack_size, 12.0))
        b_deduct = _safe_float_val(bulk_deduct_qty, default_bulk_deduct)
        if b_deduct <= 0:
            b_deduct = default_bulk_deduct
        default_bulk_label = f"{purchase_unit or 'Case'} ({b_deduct:g} {base_unit})" if b_deduct > 1 else (purchase_unit or 'Case')
        b_variant = (bulk_variant_name or default_bulk_label).strip()

        _upsert_pos_tier(
            target_pid=bulk_pid,
            exists_flag=bulk_exists,
            tier_variant=b_variant,
            tier_price=clean_bulk_price,
            tier_deduct=b_deduct,
            prep_note='Direct POS Sale / Bulk Case Tier'
        )
    else:
        if bulk_exists:
            db.delete_product(bulk_pid, username=username)


@ingredients_bp.route('/portal/<username>/ingredients', methods=['GET', 'POST'])
def web_ingredients_tab(username):
    username = username.lower().strip()

    if session.get('logged_in_user') != username:
        return redirect('/login')

    if session.get('staff_role') != 'Platform Owner Admin':
        flash('Unauthorized access: Ingredients management is strictly reserved for Platform Owner Admins.', 'danger')
        return redirect(f"/portal/{username}")

    client_db_path = f"data/client_{username}.db"
    db = InventoryDB(client_db_path)
    heal_duplicate_ingredients(client_db_path)
    actor = session.get('staff_username', username)

    if request.method == 'POST':
        action = request.form.get('action_type')
        ingredient_id = request.form.get('ingredient_id')
        redirect_type = request.form.get('ingredient_type', 'RAW')

        # 1. ACTION: REGISTER NEW INGREDIENT WITH BRAND, PACK CONVERSION & DUAL-TIER POS SALE
        if action == 'add_ingredient':
            base_unit = request.form.get('unit', 'g').strip()
            purchase_unit = request.form.get('purchase_unit', 'pack').strip()
            ing_name = _clean_brand(request.form.get('name', ''))
            ing_brand = _clean_brand(request.form.get('brand', ''))
            ing_type = request.form.get('ingredient_type', 'RAW')

            pack_size = _safe_float_val(request.form.get('pack_size', 1.0), 1.0)
            if pack_size <= 0:
                pack_size = 1.0

            purchase_cost = _safe_float_val(request.form.get('purchase_cost', 0.0), 0.0)
            cost_per_base = _safe_float_val(request.form.get('cost', 0.0), 0.0)

            if purchase_cost > 0 and (cost_per_base == 0 or request.form.get('auto_calc') == 'yes'):
                cost_per_base = purchase_cost / pack_size
            elif cost_per_base > 0 and purchase_cost == 0:
                purchase_cost = cost_per_base * pack_size

            new_ing_id = db.generate_ingredient_id()
            success, msg = db.add_ingredient({
                'Ingredient_ID': new_ing_id,
                'Ingredient_Name': ing_name,
                'Brand': ing_brand,
                'Category': request.form.get('category', 'General'),
                'Unit': base_unit,
                'Purchase_Unit': purchase_unit,
                'Pack_Size': pack_size,
                'Purchase_Cost': purchase_cost,
                'Current_Stock': _safe_float_val(request.form.get('stock', 0), 0.0),
                'Min_Stock': _safe_float_val(request.form.get('min_stock', 0), 0.0),
                'Cost_Per_Unit': cost_per_base,
                'Active': 'Yes',
                'Ingredient_Type': ing_type
            }, username=actor)

            if not success:
                return redirect(f"/portal/{username}/ingredients?type={redirect_type}&error={quote(str(msg))}")

            if request.form.get('sell_on_pos') == 'yes':
                eff_pack = pack_size if ing_type != 'PREPPED' else 1.0
                eff_punit = purchase_unit if ing_type != 'PREPPED' else base_unit
                sync_direct_sale_pos_product(
                    db=db,
                    ingredient_id=new_ing_id,
                    ing_name=ing_name,
                    base_unit=base_unit,
                    pack_size=eff_pack,
                    purchase_unit=eff_punit,
                    sell_on_pos=True,
                    selling_price=request.form.get('pos_selling_price', 0.0),
                    pos_category=request.form.get('pos_category', 'Distribution / Supplies'),
                    variant_name=request.form.get('pos_variant_name', ''),
                    deduct_qty=request.form.get('pos_deduct_qty', 1.0 if base_unit.lower() in ('pcs', 'portion', 'serving') else eff_pack),
                    brand=ing_brand,
                    enable_bulk_pos=(request.form.get('enable_bulk_pos') == 'yes'),
                    bulk_selling_price=request.form.get('bulk_selling_price', 0.0),
                    bulk_variant_name=request.form.get('bulk_variant_name', ''),
                    bulk_deduct_qty=request.form.get('bulk_deduct_qty', eff_pack),
                    username=actor
                )

        # 2. ACTION: QUICK STOCK INTAKE
        elif action == 'add_stock':
            additional = _safe_float_val(request.form.get('quantity', 0), 0.0)
            df = db.read_tab('Ingredients')
            if not df.empty and ingredient_id:
                row = df[df['Ingredient_ID'] == ingredient_id]
                if not row.empty:
                    current = _safe_float_val(row.iloc[0].get('Current_Stock', 0), 0.0)
                    db.update_ingredient(ingredient_id, {'Current_Stock': current + additional}, username=actor)

        # 3. ACTION: MODIFY EXISTING INGREDIENT CONVERSION METRICS, BRAND & DUAL-TIER POS SALE LINK
        elif action == 'edit_ingredient':
            if ingredient_id:
                base_unit = request.form.get('unit', 'g').strip()
                purchase_unit = request.form.get('purchase_unit', 'pack').strip()
                ing_name = _clean_brand(request.form.get('name', ''))
                ing_brand = _clean_brand(request.form.get('brand', ''))
                ing_type = request.form.get('ingredient_type', 'RAW')

                pack_size = _safe_float_val(request.form.get('pack_size', 1.0), 1.0)
                if pack_size <= 0:
                    pack_size = 1.0

                purchase_cost = _safe_float_val(request.form.get('purchase_cost', 0.0), 0.0)
                cost_per_base = _safe_float_val(request.form.get('cost', 0.0), 0.0)

                if purchase_cost > 0:
                    cost_per_base = purchase_cost / pack_size
                elif cost_per_base > 0 and purchase_cost == 0:
                    purchase_cost = cost_per_base * pack_size

                success, msg = db.update_ingredient(ingredient_id, {
                    'Ingredient_Name': ing_name,
                    'Brand': ing_brand,
                    'Category': request.form.get('category', 'General'),
                    'Unit': base_unit,
                    'Purchase_Unit': purchase_unit,
                    'Pack_Size': pack_size,
                    'Purchase_Cost': purchase_cost,
                    'Min_Stock': _safe_float_val(request.form.get('min_stock', 0), 0.0),
                    'Cost_Per_Unit': cost_per_base,
                    'Ingredient_Type': ing_type
                }, username=actor)

                if not success:
                    return redirect(f"/portal/{username}/ingredients?type={redirect_type}&error={quote(str(msg))}")

                sell_on_pos = (request.form.get('sell_on_pos') == 'yes')
                eff_pack = pack_size if ing_type != 'PREPPED' else 1.0
                eff_punit = purchase_unit if ing_type != 'PREPPED' else base_unit
                sync_direct_sale_pos_product(
                    db=db,
                    ingredient_id=ingredient_id,
                    ing_name=ing_name,
                    base_unit=base_unit,
                    pack_size=eff_pack,
                    purchase_unit=eff_punit,
                    sell_on_pos=sell_on_pos,
                    selling_price=request.form.get('pos_selling_price', 0.0),
                    pos_category=request.form.get('pos_category', 'Distribution / Supplies'),
                    variant_name=request.form.get('pos_variant_name', ''),
                    deduct_qty=request.form.get('pos_deduct_qty', 1.0 if base_unit.lower() in ('pcs', 'portion', 'serving') else eff_pack),
                    brand=ing_brand,
                    enable_bulk_pos=(request.form.get('enable_bulk_pos') == 'yes'),
                    bulk_selling_price=request.form.get('bulk_selling_price', 0.0),
                    bulk_variant_name=request.form.get('bulk_variant_name', ''),
                    bulk_deduct_qty=request.form.get('bulk_deduct_qty', eff_pack),
                    username=actor
                )

        # 4. ACTION: PERMANENTLY DELETE UNLINKED INGREDIENT
        elif action == 'delete_ingredient':
            if ingredient_id:
                success, msg, redirect_type = permanently_delete_ingredient(client_db_path, ingredient_id)
                if not success:
                    return redirect(f"/portal/{username}/ingredients?type={redirect_type}&error={quote(str(msg))}")

        db.update_all_product_costs()
        heal_duplicate_ingredients(client_db_path)
        return redirect(f"/portal/{username}/ingredients?type={redirect_type}")

    # ===== GET DATA =====
    heal_duplicate_ingredients(client_db_path)
    df = db.get_inventory_status()
    products_df = db.read_tab('Products')
    recipes_df = db.read_tab('Recipes')
    cats_df = db.read_tab('Categories')

    # Build POS Categories list for the Direct-Sale dropdown
    pos_categories = []
    if cats_df is not None and not cats_df.empty and 'Category_Name' in cats_df.columns:
        pos_categories = sorted([str(c).strip() for c in cats_df['Category_Name'].dropna().unique() if str(c).strip()])
    if 'Distribution / Supplies' not in pos_categories:
        pos_categories.insert(0, 'Distribution / Supplies')

    # Build recipe deduction lookup map: {Product_ID: Quantity_Required}
    recipe_deduct_map = {}
    if recipes_df is not None and not recipes_df.empty and 'Product_ID' in recipes_df.columns:
        for _, r_row in recipes_df.iterrows():
            rpid = str(r_row.get('Product_ID', ''))
            if rpid.startswith('DIST_'):
                recipe_deduct_map[rpid] = float(pd.to_numeric(r_row.get('Quantity_Required', 0.0), errors='coerce') or 0.0)

    # Build Direct-Sale POS link lookup maps:
    #   pos_link_map:  Tier 1 (DIST_<Ingredient_ID>)
    #   bulk_link_map: Tier 2 (DIST_CASE_<Ingredient_ID>)
    pos_link_map = {}
    bulk_link_map = {}
    if products_df is not None and not products_df.empty:
        for _, p_row in products_df.iterrows():
            pid = str(p_row.get('Product_ID', ''))
            is_active = str(p_row.get('Active', 'Yes')).strip().upper() == 'YES'
            if not is_active:
                continue

            payload = {
                'selling_price': float(pd.to_numeric(p_row.get('Selling_Price', 0.0), errors='coerce') or 0.0),
                'category': str(p_row.get('Category', 'Distribution / Supplies') or 'Distribution / Supplies').strip(),
                'variant_name': str(p_row.get('Variant_Name', 'Pack') or 'Pack').strip(),
                'deduct_qty': recipe_deduct_map.get(pid, 0.0),
                'margin_pct': float(pd.to_numeric(p_row.get('Margin_Percentage', 0.0), errors='coerce') or 0.0)
            }

            if pid.startswith('DIST_CASE_'):
                bulk_link_map[pid[10:]] = payload
            elif pid.startswith('DIST_'):
                pos_link_map[pid[5:]] = payload

    categories = []
    brands = []
    ingredients_list = []

    current_type = request.args.get('type', 'RAW').upper().strip()
    if current_type not in ['RAW', 'PREPPED']:
        current_type = 'RAW'

    if not df.empty:
        if 'Active' in df.columns:
            df = df[df['Active'].astype(str).str.strip().str.upper() != 'NO']

        df['Min_Stock'] = pd.to_numeric(df['Min_Stock'], errors='coerce').fillna(0.0)
        df['Cost_Per_Unit'] = pd.to_numeric(df['Cost_Per_Unit'], errors='coerce').fillna(0.0)
        df['Current_Stock'] = pd.to_numeric(df['Current_Stock'], errors='coerce').fillna(0.0)
        df['Pack_Size'] = pd.to_numeric(df['Pack_Size'], errors='coerce').fillna(1.0)
        df['Purchase_Cost'] = pd.to_numeric(df['Purchase_Cost'], errors='coerce').fillna(0.0)

        if 'Brand' not in df.columns:
            df['Brand'] = ''
        df['Brand'] = df['Brand'].apply(_clean_brand)
        df['Display_Name'] = [
            format_ingredient_display_name(n, b)
            for n, b in zip(df['Ingredient_Name'], df['Brand'])
        ]

        if 'Ingredient_Type' not in df.columns:
            df['Ingredient_Type'] = 'RAW'
        if 'Purchase_Unit' not in df.columns:
            df['Purchase_Unit'] = df['Unit']

        if 'Category' in df.columns:
            categories = sorted([c for c in df['Category'].dropna().unique() if str(c).strip()])
        brands = sorted([b for b in df['Brand'].unique() if b])

        df = df[df['Ingredient_Type'] == current_type]

        if 'Ingredient_Name' in df.columns:
            df = df.sort_values(['Ingredient_Name', 'Brand'], ascending=[True, True])

        ingredients_list = df.to_dict('records')
        for item in ingredients_list:
            iid = str(item['Ingredient_ID'])
            base_u = str(item.get('Unit', 'pcs') or 'pcs').strip()
            p_unit = str(item.get('Purchase_Unit') or base_u).strip()
            p_size = float(item.get('Pack_Size', 1.0) or 1.0)
            is_prepped = (str(item.get('Ingredient_Type', 'RAW')).upper() == 'PREPPED')
            is_count_unit = base_u.lower() in ('pcs', 'portion', 'serving')

            default_single_deduct = 1.0 if (is_count_unit or is_prepped) else p_size
            default_single_label = 'Piece' if is_count_unit else (base_u if is_prepped else p_unit)

            link = pos_link_map.get(iid)
            if link:
                item['pos_enabled'] = True
                item['pos_selling_price'] = link['selling_price']
                item['pos_category'] = link['category']
                item['pos_variant_name'] = link['variant_name']
                item['pos_deduct_qty'] = link['deduct_qty'] if link['deduct_qty'] > 0 else default_single_deduct
                item['pos_margin_pct'] = link['margin_pct']
            else:
                item['pos_enabled'] = False
                item['pos_selling_price'] = 0.0
                item['pos_category'] = 'Distribution / Supplies'
                item['pos_variant_name'] = default_single_label
                item['pos_deduct_qty'] = default_single_deduct
                item['pos_margin_pct'] = 0.0

            default_bulk_deduct = p_size if (not is_prepped and p_size > 1) else 12.0
            default_bulk_label = f"{p_unit} ({default_bulk_deduct:g} {base_u})" if (not is_prepped and p_size > 1) else f"Case ({default_bulk_deduct:g} {base_u})"

            bulk = bulk_link_map.get(iid)
            if bulk:
                b_deduct = bulk['deduct_qty'] if bulk['deduct_qty'] > 0 else default_bulk_deduct
                units_per_case = (b_deduct / item['pos_deduct_qty']) if item['pos_deduct_qty'] > 0 else b_deduct
                item['bulk_enabled'] = True
                item['bulk_selling_price'] = bulk['selling_price']
                item['bulk_variant_name'] = bulk['variant_name']
                item['bulk_deduct_qty'] = b_deduct
                item['bulk_margin_pct'] = bulk['margin_pct']
                item['bulk_unit_equiv_price'] = round(bulk['selling_price'] / units_per_case, 2) if units_per_case > 0 else bulk['selling_price']
            else:
                item['bulk_enabled'] = False
                item['bulk_selling_price'] = 0.0
                item['bulk_variant_name'] = default_bulk_label
                item['bulk_deduct_qty'] = default_bulk_deduct
                item['bulk_margin_pct'] = 0.0
                item['bulk_unit_equiv_price'] = 0.0

    return render_template(
        'ingredients.html',
        username=username,
        ingredients=ingredients_list,
        categories=categories,
        brands=brands,
        pos_categories=pos_categories,
        current_type=current_type,
        error_msg=request.args.get('error', '')
    )