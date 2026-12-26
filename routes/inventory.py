# routes/inventory.py - Stock Inventory Module with RBAC, Brand Display Support, Dynamic Packaging, Per-Line Supplier Discounts, Auto Bank/Transfer Fee Expense, Dual-Input Yield Prep, Dual-Layout Count Sheets, Station-Filtered Stock Order (Latest Supplier Price) & Stock Receiving Forms
from flask import Blueprint, request, redirect, session, render_template
from modules.database import InventoryDB, _clean_brand, format_ingredient_display_name
from routes.settings import get_store_settings
from urllib.parse import quote
import pandas as pd
import sqlite3
import json
import math
from datetime import datetime

inventory_bp = Blueprint('inventory', __name__)


def _row_display_name(row):
    """Returns 'Ingredient_Name (Brand)' when Brand is set, or plain 'Ingredient_Name' when unbranded."""
    raw_name = row['Ingredient_Name'] if 'Ingredient_Name' in row else ''
    raw_brand = row['Brand'] if 'Brand' in row else ''
    return format_ingredient_display_name(raw_name, raw_brand)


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


@inventory_bp.route('/portal/<username>/inventory', methods=['GET', 'POST'])
def web_inventory_tab(username):
    username = username.lower().strip()
    if session.get('logged_in_user') != username:
        return redirect('/login')

    client_db_path = f"data/client_{username}.db"
    client_db = InventoryDB(client_db_path)
    store_settings = get_store_settings(client_db_path)

    # 1. RBAC SECURITY ROLE RESOLUTION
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

    current_type = request.args.get('type', 'RAW').upper().strip()
    if current_type not in ['RAW', 'PREPPED']:
        current_type = 'RAW'

    # STRICT CREW LOCKDOWN: Crew accounts cannot access Bulk Warehouse Operations
    if is_crew:
        current_type = 'PREPPED'

    # ===== POST METHODS: OPERATIONAL WAREHOUSE & KITCHEN LINE MUTATIONS =====
    if request.method == 'POST':
        action = request.form.get('action_type')
        date_str = datetime.now().strftime("%Y-%m-%d")

        # 0. SAVE STATION LOCATION ASSIGNMENTS (BAR / KITCHEN / OUTSIDE STOCK)
        if action == 'save_station_assignments':
            if is_crew:
                return redirect(f"/portal/{username}/inventory?type={current_type}&error=Security Block: Station assignments are reserved for Managers and Admins.")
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

        # Crew Security Gate: Crew cannot perform physical raw count reconciliation
        if is_crew and action == 'reconcile_stock':
            return redirect(f"/portal/{username}/inventory?type={current_type}&error=Security Block: Physical inventory reconciliation is strictly reserved for Store Managers and Platform Owner Admins.")

        ingredients_df = client_db.read_tab('Ingredients')
        audit_ledger_df = client_db.read_tab('Inventory_Audit_Log')

        if audit_ledger_df is None or audit_ledger_df.empty:
            audit_ledger_df = pd.DataFrame(columns=['Audit_ID', 'Date', 'Ingredient_Name', 'Theoretical', 'Physical', 'Variance', 'Notes'])

        if not ingredients_df.empty:
            ingredients_df['Ingredient_ID'] = ingredients_df['Ingredient_ID'].astype(str)
            ingredients_df['Current_Stock'] = pd.to_numeric(ingredients_df['Current_Stock'], errors='coerce').fillna(0.0)
            if 'Brand' not in ingredients_df.columns:
                ingredients_df['Brand'] = ''

            # 1. PROCESS SUPPLY DELIVERIES (WEIGHTED AVG ON NET COST + PRESERVED LIST PRICE + SEPARATE TRANSFER FEE EXPENSE)
            if action == 'receive_stock':
                ing_ids = request.form.getlist('ingredient_id[]')
                quantities = request.form.getlist('quantity[]')
                purchase_prices = request.form.getlist('purchase_price[]')
                pack_sizes = request.form.getlist('pack_size[]')
                discount_pcts = request.form.getlist('discount_pct[]')

                supplier = request.form.get('supplier', '').strip()
                received_by = request.form.get('received_by', '').strip()
                delivery_notes = request.form.get('delivery_notes', '').strip()
                payment_method = request.form.get('payment_method', 'Invoice/Terms').strip()

                raw_transfer_fee = str(request.form.get('transfer_fee', '0') or '0').strip().replace(',', '')
                try:
                    transfer_fee = round(max(0.0, float(raw_transfer_fee)), 2)
                    if math.isnan(transfer_fee) or math.isinf(transfer_fee):
                        transfer_fee = 0.0
                except (ValueError, TypeError):
                    transfer_fee = 0.0

                if not supplier or not received_by:
                    return redirect(f"/portal/{username}/inventory?type={current_type}&error=Compliance Error: Supplier name and Receiver identity are mandatory.")

                logged_count = 0
                total_packs_received = 0.0
                total_delivery_expense = 0.0
                item_summaries = []
                meta_notes = f"Supplier: {supplier} (Rec'd by: {received_by}) | Pay-Method: {payment_method} | Notes: {delivery_notes}".strip(" | Notes: ")

                cost_price_col = 'Cost_Per_Unit' if 'Cost_Per_Unit' in ingredients_df.columns else ('Cost_Price' if 'Cost_Price' in ingredients_df.columns else 'Cost_Per_Unit')

                for idx_entry, (i_id, q_val, p_val) in enumerate(zip(ing_ids, quantities, purchase_prices)):
                    try:
                        packs_received = float(q_val or 0.0)
                    except (ValueError, TypeError):
                        continue
                    if packs_received <= 0:
                        continue

                    try:
                        total_line_cost = max(0.0, float(p_val or 0.0))
                    except (ValueError, TypeError):
                        total_line_cost = 0.0

                    disc_pct = 0.0
                    if idx_entry < len(discount_pcts) and str(discount_pcts[idx_entry]).strip():
                        try:
                            disc_pct = max(0.0, min(100.0, float(discount_pcts[idx_entry])))
                        except (ValueError, TypeError):
                            disc_pct = 0.0

                    idx = ingredients_df[ingredients_df['Ingredient_ID'] == str(i_id)].index
                    if not idx.empty:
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

                        pack_size = default_pack_size
                        if idx_entry < len(pack_sizes) and str(pack_sizes[idx_entry]).strip():
                            try:
                                user_override = float(pack_sizes[idx_entry])
                                if user_override > 0:
                                    pack_size = user_override
                            except (ValueError, TypeError):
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

                        # Costing side: Weighted Average Cost uses true Net Discounted Cost for Recipe BOMs & Food Cost %
                        ingredients_df.loc[row_idx, cost_price_col] = round(new_weighted_cost, 4)
                        ingredients_df.loc[row_idx, 'Current_Stock'] = current_stock_bal + base_qty

                        # Ordering side: Preserve pre-discount list price in Purchase_Cost so future supplier discounts do not double-discount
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

                        item_summaries.append(f"{display_qty:,}x {purchase_unit} of {ing_name}{override_note}{disc_note} (Net: PHP {total_line_cost:,.2f})")

                        new_row = {
                            'Audit_ID': f"RCV{datetime.now().strftime('%M%S')}{logged_count}",
                            'Date': date_str,
                            'Ingredient_Name': ing_name,
                            'Theoretical': current_stock_bal,
                            'Physical': current_stock_bal + base_qty,
                            'Variance': base_qty,
                            'Notes': f"Intake Net Cost: PHP {incoming_unit_price:,.4f}/{base_unit} ({display_qty} {purchase_unit} = {base_qty:g} {base_unit}){override_note}{disc_note} | {meta_notes}"
                        }
                        audit_ledger_df = pd.concat([audit_ledger_df, pd.DataFrame([new_row])], ignore_index=True)
                        logged_count += 1

                if logged_count > 0:
                    client_db.save_tab('Ingredients', ingredients_df)
                    client_db.save_tab('Inventory_Audit_Log', audit_ledger_df)

                    if total_delivery_expense > 0:
                        description_string = f"Automated: Stock Intake from {supplier} ({', '.join(item_summaries)})"
                        client_db.add_expense({
                            'Expense_Date': date_str,
                            'Expense_Type': 'Operational',
                            'Description': description_string,
                            'Amount': total_delivery_expense,
                            'Category': 'Supplier Deliveries',
                            'Payment_Method': payment_method,
                            'Notes': f"Auto-weighted net cost matrix recalculated via {cost_price_col}; pre-discount Purchase_Cost list price preserved."
                        })

                    fee_msg_suffix = ""
                    if transfer_fee > 0:
                        fee_desc = f"Bank / E-Wallet Transfer Fee: {supplier} Delivery ({delivery_notes})" if delivery_notes else f"Bank / E-Wallet Transfer Fee: {supplier} Stock Delivery"
                        client_db.add_expense({
                            'Expense_Date': date_str,
                            'Expense_Type': 'Operational',
                            'Description': fee_desc,
                            'Amount': transfer_fee,
                            'Category': 'Bank & Transfer Fees',
                            'Payment_Method': payment_method,
                            'Notes': f"Auto-logged transfer fee on bulk stock delivery from {supplier} (Rec'd by: {received_by}). Kept separate from item WAC."
                        })
                        total_outflow = total_delivery_expense + transfer_fee
                        fee_msg_suffix = f" Bank/transfer fee of PHP {transfer_fee:,.2f} logged separately under Bank & Transfer Fees (Total Outflow: PHP {total_outflow:,.2f})."

                    total_packs_disp = int(total_packs_received) if total_packs_received % 1 == 0 else round(total_packs_received, 2)
                    feedback_msg = f"Success: Processed delivery for {logged_count} line item(s) ({total_packs_disp:,} total packs/units) from supplier: {supplier}. Net invoice total of PHP {total_delivery_expense:,.2f} pushed to accounting.{fee_msg_suffix}"
                    alert_type = "success"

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

            # 4. PROCESS PHYSICAL RECONCILIATION AUDITS (MANAGERS / OWNERS ONLY)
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

    # ===== GET METHOD: RENDER DATA LAYOUT FILTERS =====
    inventory_df = client_db.get_inventory_status()
    products_df = client_db.get_all_products()
    station_map = get_inventory_station_map(client_db_path)

    search_query = request.args.get('search', '').lower().strip()
    category_filter = request.args.get('category', 'All')
    filter_date = request.args.get('filter_date', '').strip()

    categories = []
    inventory_list = []
    products_list = []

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

        inventory_df = inventory_df[inventory_df['Ingredient_Type'] == current_type]

        if 'Category' in inventory_df.columns:
            categories = sorted([c for c in inventory_df['Category'].dropna().unique() if str(c).strip()])
        if search_query:
            inventory_df = inventory_df[
                inventory_df['Ingredient_Name'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Brand'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Display_Name'].astype(str).str.lower().str.contains(search_query, regex=False) |
                inventory_df['Ingredient_ID'].astype(str).str.lower().str.contains(search_query, regex=False)
            ]
        if category_filter != 'All':
            inventory_df = inventory_df[inventory_df['Category'] == category_filter]

        inventory_df = inventory_df.sort_values(by=['Ingredient_Name', 'Brand'], ascending=[True, True], na_position='last')
        inventory_list = inventory_df.to_dict(orient='records')
        for item in inventory_list:
            item['Raw_Ingredient_Name'] = item.get('Ingredient_Name', '')
            item['Ingredient_Name'] = item.get('Display_Name') or format_ingredient_display_name(item.get('Raw_Ingredient_Name', ''), item.get('Brand', ''))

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
        prepped_options=prepped_dropdown_options,
        prepped_options_json=json.dumps(prepped_dropdown_options),
        current_type=current_type,
        msg=request.args.get('msg', feedback_msg),
        alert_type=request.args.get('alert_type', alert_type),
        current_search=search_query,
        current_category=category_filter,
        current_filter_date=filter_date,
        store_settings=store_settings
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

    # Build master item roster for Stock Order Form & Stock Receiving Form (with Station tags & Brand display)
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
        order_items_json=json.dumps(order_items),
        order_categories=order_categories,
        prefill_beg=prefill_beg,
        include_wastage=include_wastage,
        blank_date=blank_date,
        include_prepped=include_prepped,
        shift_label=shift_label,
        today_str=datetime.now().strftime('%B %d, %Y'),
        po_number=f"PO-{datetime.now().strftime('%Y%m%d-%H%M')}"
    )