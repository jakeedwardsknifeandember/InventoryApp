# routes/reports.py - Enterprise Operational Command Center, Financial Ledger, Wholesale Rollup & Market List Planner
from flask import Blueprint, request, redirect, session, render_template, url_for
from modules.database import InventoryDB
from datetime import datetime, timedelta
from collections import defaultdict
import pandas as pd
import sqlite3
import json

reports_bp = Blueprint('reports', __name__)

def ensure_operational_tables_exist(db_path):
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Operational_Incidents (
            Incident_ID TEXT PRIMARY KEY,
            Date TEXT,
            Type TEXT,
            Staff_Involved TEXT,
            Description TEXT,
            Status TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Capital_Expenditures (
            CapEx_ID TEXT PRIMARY KEY,
            Date TEXT,
            Category TEXT,
            Description TEXT,
            Amount REAL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS Cash_Drawer_Logs (
            Drawer_Tx_ID TEXT PRIMARY KEY,
            Batch_ID TEXT,
            Date TEXT,
            Time TEXT,
            Starting_Float REAL,
            Cash_Sales REAL,
            Cash_Paid_Outs REAL,
            Expected_Cash REAL,
            Actual_Counted_Cash REAL,
            Discrepancy_Over_Short REAL,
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
    conn.commit()
    conn.close()

def load_distribution_frames(db_path):
    """Safely loads Dist_Orders, Dist_Order_Items, and Dist_Payments if the Distribution tables exist."""
    dist_orders_df = pd.DataFrame()
    dist_items_df = pd.DataFrame()
    dist_payments_df = pd.DataFrame()
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Orders'")
        if cursor.fetchone():
            dist_orders_df = pd.read_sql_query("SELECT * FROM Dist_Orders", conn)

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Order_Items'")
        if cursor.fetchone():
            dist_items_df = pd.read_sql_query("SELECT * FROM Dist_Order_Items", conn)

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Dist_Payments'")
        if cursor.fetchone():
            dist_payments_df = pd.read_sql_query("SELECT * FROM Dist_Payments", conn)

        conn.close()
    except Exception:
        pass

    if not dist_orders_df.empty:
        for num_col in ['Subtotal', 'Discount_Amount', 'Delivery_Fee', 'Grand_Total', 'Total_COGS', 'Gross_Profit', 'Amount_Paid', 'Balance_Due']:
            if num_col in dist_orders_df.columns:
                dist_orders_df[num_col] = pd.to_numeric(dist_orders_df[num_col], errors='coerce').fillna(0.0)
            else:
                dist_orders_df[num_col] = 0.0
        dist_orders_df['Status'] = dist_orders_df['Status'].astype(str).str.strip() if 'Status' in dist_orders_df.columns else 'Confirmed'
        parsed_od = pd.to_datetime(dist_orders_df['Order_Date'], errors='coerce') if 'Order_Date' in dist_orders_df.columns else pd.Series(pd.NaT, index=dist_orders_df.index)
        if 'Created_At' in dist_orders_df.columns:
            parsed_od = parsed_od.fillna(pd.to_datetime(dist_orders_df['Created_At'], errors='coerce'))
        dist_orders_df['Parsed_Date'] = parsed_od

    if not dist_items_df.empty:
        for num_col in ['Qty', 'Base_Deduct_Per_Unit', 'Total_Base_Deducted', 'Unit_Price', 'Unit_Cost_Snapshot', 'Line_Total', 'Line_COGS', 'Line_Profit']:
            if num_col in dist_items_df.columns:
                dist_items_df[num_col] = pd.to_numeric(dist_items_df[num_col], errors='coerce').fillna(0.0)
            else:
                dist_items_df[num_col] = 0.0

    if not dist_payments_df.empty:
        dist_payments_df['Amount'] = pd.to_numeric(dist_payments_df['Amount'], errors='coerce').fillna(0.0) if 'Amount' in dist_payments_df.columns else 0.0
        parsed_pd = pd.to_datetime(dist_payments_df['Payment_Date'], errors='coerce') if 'Payment_Date' in dist_payments_df.columns else pd.Series(pd.NaT, index=dist_payments_df.index)
        if 'Created_At' in dist_payments_df.columns:
            parsed_pd = parsed_pd.fillna(pd.to_datetime(dist_payments_df['Created_At'], errors='coerce'))
        dist_payments_df['Parsed_Date'] = parsed_pd

    return dist_orders_df, dist_items_df, dist_payments_df

def calculate_sales_cogs(sales_slice_df, db_path):
    if sales_slice_df is None or sales_slice_df.empty:
        return 0.0
        
    conn = sqlite3.connect(db_path, timeout=20.0)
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

    total_cogs = 0.0
    for _, s_row in sales_slice_df.iterrows():
        p_name = str(s_row.get('Product_Name', ''))
        if 'Discount:' in p_name:
            continue

        item_id = str(s_row.get('Product_ID', '')).strip()
        try:
            qty_sold = float(s_row.get('Quantity', 0.0) or 0.0)
        except (ValueError, TypeError):
            qty_sold = 0.0

        if qty_sold == 0:
            continue

        if item_id in prod_recipe_map and len(prod_recipe_map[item_id]) > 0:
            for iid, req_qty in prod_recipe_map[item_id]:
                total_cogs += qty_sold * req_qty * ing_cost_map.get(iid, 0.0)
        elif item_id in mod_recipe_map and len(mod_recipe_map[item_id]) > 0:
            for iid, req_qty in mod_recipe_map[item_id]:
                total_cogs += qty_sold * req_qty * ing_cost_map.get(iid, 0.0)
        elif item_id in prod_cost_map and prod_cost_map[item_id] > 0:
            total_cogs += qty_sold * prod_cost_map[item_id]
        elif 'Unit_Cost' in s_row and pd.notnull(s_row['Unit_Cost']):
            total_cogs += qty_sold * float(s_row['Unit_Cost'] or 0.0)

    return round(float(total_cogs), 2)

def build_market_planner_payload(db):
    """Compiles a read-only JSON payload of active products, recipes, prep sub-recipes, and ingredients for the Market List Planner."""
    products_df = db.read_tab('Products')
    recipes_df = db.read_tab('Recipes')
    prep_recipes_df = db.read_tab('Prep_Recipes')
    ingredients_df = db.read_tab('Ingredients')

    recipes_map = defaultdict(list)
    if recipes_df is not None and not recipes_df.empty:
        for _, r in recipes_df.iterrows():
            pid = str(r.get('Product_ID', '')).strip()
            iid = str(r.get('Ingredient_ID', '')).strip()
            qty = float(pd.to_numeric(r.get('Quantity_Required', 0.0), errors='coerce') or 0.0)
            if pid and iid and qty > 0:
                recipes_map[pid].append({'ing_id': iid, 'qty': qty})

    prep_map = {}
    if prep_recipes_df is not None and not prep_recipes_df.empty:
        for _, pr in prep_recipes_df.iterrows():
            prepped_id = str(pr.get('Prepped_Ingredient_ID', '')).strip()
            raw_id = str(pr.get('Raw_Ingredient_ID', '')).strip()
            qty = float(pd.to_numeric(pr.get('Quantity_Required', 0.0), errors='coerce') or 0.0)
            b_yield = float(pd.to_numeric(pr.get('Batch_Yield', 1.0), errors='coerce') or 1.0)
            if b_yield <= 0:
                b_yield = 1.0
            if prepped_id and raw_id and qty > 0:
                if prepped_id not in prep_map:
                    prep_map[prepped_id] = {'batch_yield': b_yield, 'items': []}
                prep_map[prepped_id]['items'].append({'raw_id': raw_id, 'qty': qty})

    ingredients_map = {}
    if ingredients_df is not None and not ingredients_df.empty:
        for _, ing in ingredients_df.iterrows():
            iid = str(ing.get('Ingredient_ID', '')).strip()
            if not iid:
                continue
            pack_size = float(pd.to_numeric(ing.get('Pack_Size', 0.0), errors='coerce') or 0.0) if 'Pack_Size' in ing else 0.0
            purchase_cost = float(pd.to_numeric(ing.get('Purchase_Cost', 0.0), errors='coerce') or 0.0) if 'Purchase_Cost' in ing else 0.0
            purchase_unit = str(ing.get('Purchase_Unit', '') or '').strip() if 'Purchase_Unit' in ing else ''
            if purchase_unit.lower() == 'nan':
                purchase_unit = ''
            supplier = str(ing.get('Supplier', '') or '').strip()
            if supplier.lower() == 'nan' or not supplier:
                supplier = 'Unassigned'
            cat = str(ing.get('Category', 'General') or 'General').strip()
            if cat.lower() == 'nan' or not cat:
                cat = 'General'

            ingredients_map[iid] = {
                'id': iid,
                'name': str(ing.get('Ingredient_Name', iid)).strip(),
                'category': cat,
                'unit': str(ing.get('Unit', 'pcs') or 'pcs').strip(),
                'current_stock': max(0.0, float(pd.to_numeric(ing.get('Current_Stock', 0.0), errors='coerce') or 0.0)),
                'cost_per_unit': float(pd.to_numeric(ing.get('Cost_Per_Unit', 0.0), errors='coerce') or 0.0),
                'supplier': supplier,
                'ingredient_type': str(ing.get('Ingredient_Type', 'RAW') or 'RAW').strip().upper(),
                'purchase_unit': purchase_unit or 'pack',
                'pack_size': pack_size,
                'purchase_cost': purchase_cost
            }

    products_list = []
    if products_df is not None and not products_df.empty:
        if 'Active' in products_df.columns:
            products_df = products_df[products_df['Active'].astype(str).str.upper().isin(['YES', 'TRUE', '1'])]
        for _, p in products_df.iterrows():
            pid = str(p.get('Product_ID', '')).strip()
            if not pid:
                continue
            cat = str(p.get('Category', 'General') or 'General').strip()
            if cat.lower() == 'nan' or not cat:
                cat = 'General'
            products_list.append({
                'id': pid,
                'name': str(p.get('Product_Name', pid)).strip(),
                'category': cat,
                'has_recipe': len(recipes_map.get(pid, [])) > 0
            })
        products_list.sort(key=lambda x: (x['category'], x['name']))

    return json.dumps({
        'products': products_list,
        'recipes': dict(recipes_map),
        'prep_recipes': prep_map,
        'ingredients': ingredients_map
    })

@reports_bp.route('/portal/<username>/reports', methods=['GET', 'POST'])
def web_reports_tab(username):
    username = username.lower().strip()
    if session.get('logged_in_user') != username: 
        return redirect('/login')

    db_path = f"data/client_{username}.db"
    ensure_operational_tables_exist(db_path)
    db = InventoryDB(db_path)
    
    feedback_msg = None
    alert_type = "success"

    # ==========================================
    # 1. POST METHOD: RECORD OPERATIONAL DATA
    # ==========================================
    if request.method == 'POST':
        action = request.form.get('action_type')
        
        if action == 'add_incident':
            incident_date = request.form.get('incident_date', datetime.now().strftime("%Y-%m-%d")).strip()
            incident_type = request.form.get('incident_type', 'Complaint').strip()
            staff_involved = request.form.get('staff_involved', 'N/A').strip()
            description = request.form.get('description', '').strip()
            status = request.form.get('status', 'Pending').strip()
            
            if not description:
                feedback_msg = "Error: Incident description field cannot be left empty."
                alert_type = "danger"
            else:
                try:
                    conn = sqlite3.connect(db_path)
                    cursor = conn.cursor()
                    cursor.execute("SELECT COUNT(*) FROM Operational_Incidents")
                    count = cursor.fetchone()[0]
                    incident_id = f"INC{count + 1:04d}"
                    
                    cursor.execute("""
                        INSERT INTO Operational_Incidents (Incident_ID, Date, Type, Staff_Involved, Description, Status)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (incident_id, incident_date, incident_type, staff_involved, description, status))
                    conn.commit()
                    conn.close()
                    
                    feedback_msg = f"Success: Incident Report {incident_id} successfully logged to operations ledger."
                    alert_type = "success"
                except Exception as e:
                    feedback_msg = f"Database Error logging incident: {str(e)}"
                    alert_type = "danger"
                    
        elif action == 'update_incident_status':
            inc_id = request.form.get('incident_id')
            new_status = request.form.get('new_status')
            try:
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                cursor.execute("UPDATE Operational_Incidents SET Status = ? WHERE Incident_ID = ?", (new_status, inc_id))
                conn.commit()
                conn.close()
                feedback_msg = f"Success: Status updated for {inc_id}."
                alert_type = "success"
            except Exception as e:
                feedback_msg = str(e)
                alert_type = "danger"

        elif action == 'add_capex':
            capex_date = request.form.get('capex_date', datetime.now().strftime("%Y-%m-%d")).strip()
            category = request.form.get('category', 'Equipment').strip()
            description = request.form.get('description', '').strip()
            amount_str = request.form.get('amount', '0.0')
            
            try:
                amount = float(amount_str)
                if amount <= 0 or not description:
                    feedback_msg = "Error: Amount must be positive and description is mandatory."
                    alert_type = "danger"
                else:
                    conn = sqlite3.connect(db_path)
                    cursor = conn.cursor()
                    cursor.execute("SELECT COUNT(*) FROM Capital_Expenditures")
                    count = cursor.fetchone()[0]
                    capex_id = f"CAP{count + 1:04d}"
                    
                    cursor.execute("""
                        INSERT INTO Capital_Expenditures (CapEx_ID, Date, Category, Description, Amount)
                        VALUES (?, ?, ?, ?, ?)
                    """, (capex_id, capex_date, category, description, amount))
                    conn.commit()
                    conn.close()
                    
                    feedback_msg = f"Success: Capital investment {capex_id} logged to the balance sheet."
                    alert_type = "success"
            except Exception as e:
                feedback_msg = f"Database Error logging CapEx: {str(e)}"
                alert_type = "danger"
                
        elif action == 'delete_capex':
            capex_id = request.form.get('capex_id')
            try:
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM Capital_Expenditures WHERE CapEx_ID = ?", (capex_id,))
                conn.commit()
                conn.close()
                feedback_msg = f"Removed: Capital investment {capex_id} successfully deleted from the tracker."
                alert_type = "warning"
            except Exception as e:
                feedback_msg = f"Database Error removing CapEx: {str(e)}"
                alert_type = "danger"

        return redirect(url_for('reports.web_reports_tab', username=username, msg=feedback_msg, alert_type=alert_type))

    # ==========================================
    # 2. GET METHOD: CORE BUSINESS ANALYTICS
    # ==========================================
    url_msg = request.args.get('msg')
    if url_msg:
        feedback_msg = url_msg
        alert_type = request.args.get('alert_type', 'success')

    sales_df = db.read_tab('Sales')
    expenses_df = db.read_tab('Expenses')
    products_df = db.read_tab('Products')
    audit_df = db.read_tab('Inventory_Audit_Log')  
    ingredients_df = db.read_tab('Ingredients')
    dist_orders_df, dist_items_df, dist_payments_df = load_distribution_frames(db_path)
    
    drawer_logs_df = pd.DataFrame()
    try:
        conn = sqlite3.connect(db_path, timeout=20.0)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Cash_Drawer_Logs'")
        if cursor.fetchone():
            drawer_logs_df = pd.read_sql_query("SELECT * FROM Cash_Drawer_Logs", conn)
        conn.close()
    except Exception:
        drawer_logs_df = pd.DataFrame()

    if not sales_df.empty:
        sales_df['Total_Amount'] = pd.to_numeric(sales_df['Total_Amount'], errors='coerce').fillna(0.0)
        sales_df['Quantity'] = pd.to_numeric(sales_df['Quantity'], errors='coerce').fillna(0.0)
        
        date_candidates = ['Sale_Date', 'sale_date', 'Sales_Date', 'Date', 'date', 'created_at', 'timestamp', 'transaction_date', 'DateTime']
        sales_df['Parsed_Date'] = pd.NaT
        for col in date_candidates:
            if col in sales_df.columns:
                parsed_col = pd.to_datetime(sales_df[col], errors='coerce')
                sales_df['Parsed_Date'] = sales_df['Parsed_Date'].fillna(parsed_col)

    if not expenses_df.empty:
        expenses_df['Amount'] = pd.to_numeric(expenses_df['Amount'], errors='coerce').fillna(0.0)
        date_candidates_exp = ['Expense_Date', 'Date', 'expense_date', 'date', 'created_at', 'timestamp']
        expenses_df['Parsed_Date'] = pd.NaT
        for col in date_candidates_exp:
            if col in expenses_df.columns:
                parsed_col = pd.to_datetime(expenses_df[col], errors='coerce')
                expenses_df['Parsed_Date'] = expenses_df['Parsed_Date'].fillna(parsed_col)

    if not audit_df.empty:
        audit_df['Variance'] = pd.to_numeric(audit_df['Variance'], errors='coerce').fillna(0.0)
        date_candidates_audit = ['Date', 'Log_Date', 'timestamp', 'created_at', 'sales_date', 'DateTime']
        audit_df['Parsed_Date'] = pd.NaT
        for col in date_candidates_audit:
            if col in audit_df.columns:
                parsed_col = pd.to_datetime(audit_df[col], errors='coerce')
                audit_df['Parsed_Date'] = audit_df['Parsed_Date'].fillna(parsed_col)

    if not drawer_logs_df.empty:
        num_drawer_cols = [
            'Starting_Float', 'Cash_Sales', 'Cash_Paid_Outs', 'Expected_Cash',
            'Actual_Counted_Cash', 'Discrepancy_Over_Short', 'GCash_Sales',
            'Maya_Sales', 'Card_Sales', 'Grab_Gross', 'Grab_Commission',
            'Grab_Net', 'Foodpanda_Gross', 'Foodpanda_Commission',
            'Foodpanda_Net', 'Total_Settled_Tenders', 'Tender_Variance'
        ]
        for num_col in num_drawer_cols:
            if num_col in drawer_logs_df.columns:
                drawer_logs_df[num_col] = pd.to_numeric(drawer_logs_df[num_col], errors='coerce').fillna(0.0)
        drawer_logs_df['Parsed_Date'] = pd.to_datetime(drawer_logs_df['Date'], errors='coerce')

    # Keep only Confirmed/Delivered wholesale orders for financial recognition
    active_dist_orders_all = pd.DataFrame()
    cancelled_dist_order_ids = set()
    if not dist_orders_df.empty:
        cancelled_dist_order_ids = set(
            dist_orders_df[dist_orders_df['Status'].str.lower() == 'cancelled']['Order_ID'].astype(str)
        )
        active_dist_orders_all = dist_orders_df[dist_orders_df['Status'].isin(['Confirmed', 'Delivered'])].copy()

    # --- ALL-TIME ROI CALCULATIONS BEFORE DATE FILTER (POS + WHOLESALE) ---
    all_time_pos_revenue = float(sales_df['Total_Amount'].sum()) if not sales_df.empty else 0.0
    all_time_dist_revenue = float(active_dist_orders_all['Grand_Total'].sum()) if not active_dist_orders_all.empty else 0.0
    all_time_revenue = all_time_pos_revenue + all_time_dist_revenue

    all_time_expenses = float(expenses_df['Amount'].sum()) if not expenses_df.empty else 0.0
    all_time_pos_cogs = calculate_sales_cogs(sales_df, db_path)
    all_time_dist_cogs = float(active_dist_orders_all['Total_COGS'].sum()) if not active_dist_orders_all.empty else 0.0
    all_time_cogs = all_time_pos_cogs + all_time_dist_cogs

    all_time_net_profit = all_time_revenue - all_time_cogs - all_time_expenses
    
    total_capex = 0.0
    capex_list = []
    try:
        conn = sqlite3.connect(db_path)
        capex_raw_df = pd.read_sql_query("SELECT * FROM Capital_Expenditures ORDER BY Date DESC", conn)
        conn.close()
        if not capex_raw_df.empty:
            total_capex = float(capex_raw_df['Amount'].sum())
            capex_list = capex_raw_df.to_dict(orient='records')
    except Exception:
        pass
        
    roi_percentage = (all_time_net_profit / total_capex) * 100.0 if total_capex > 0 else 0.0
    remaining_roi = max(0.0, total_capex - all_time_net_profit)

    # ==========================================
    # DATE RANGE & ADVANCED FILTER ENGINE
    # ==========================================
    selected_period = request.args.get('period', 'this_month')
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')

    now = datetime.now()
    today_start = now.date()
    current_year = now.year
    current_month = now.month

    start_bound = None
    end_bound = None

    if selected_period == 'today':
        start_bound = pd.to_datetime(today_start)
        end_bound = pd.to_datetime(today_start) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period in ['this_week', 'week']:
        start_bound = pd.to_datetime(today_start - timedelta(days=today_start.weekday()))
        end_bound = start_bound + pd.Timedelta(days=7) - pd.Timedelta(seconds=1)
    elif selected_period in ['this_month', 'month']:
        start_bound = pd.to_datetime(datetime(current_year, current_month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period == 'last_month':
        last_month = 12 if current_month == 1 else current_month - 1
        last_year = current_year - 1 if current_month == 1 else current_year
        start_bound = pd.to_datetime(datetime(last_year, last_month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period == 'custom' and start_date_str and end_date_str:
        try:
            start_bound = pd.to_datetime(start_date_str)
            end_bound = pd.to_datetime(end_date_str) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        except Exception:
            selected_period = 'this_month'
            start_bound = pd.to_datetime(datetime(current_year, current_month, 1))
            end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    elif selected_period in ['all_time', 'all']:
        start_bound = None
        end_bound = None
    else:
        selected_period = 'this_month'
        start_bound = pd.to_datetime(datetime(current_year, current_month, 1))
        end_bound = start_bound + pd.offsets.MonthEnd(1) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

    formatted_start_str = start_bound.strftime("%Y-%m-%d") if start_bound is not None else ""
    formatted_end_str = end_bound.strftime("%Y-%m-%d") if end_bound is not None else ""

    filtered_dist_orders = active_dist_orders_all.copy()
    filtered_dist_payments = dist_payments_df.copy()
    if not filtered_dist_payments.empty and cancelled_dist_order_ids:
        filtered_dist_payments = filtered_dist_payments[
            ~filtered_dist_payments['Order_ID'].astype(str).isin(cancelled_dist_order_ids)
        ]

    if start_bound is not None and end_bound is not None:
        if not sales_df.empty and 'Parsed_Date' in sales_df.columns:
            sales_df = sales_df[(sales_df['Parsed_Date'] >= start_bound) & (sales_df['Parsed_Date'] <= end_bound)]
        if not expenses_df.empty and 'Parsed_Date' in expenses_df.columns:
            expenses_df = expenses_df[(expenses_df['Parsed_Date'] >= start_bound) & (expenses_df['Parsed_Date'] <= end_bound)]
        if not audit_df.empty and 'Parsed_Date' in audit_df.columns:
            audit_df = audit_df[(audit_df['Parsed_Date'] >= start_bound) & (audit_df['Parsed_Date'] <= end_bound)]
        if not drawer_logs_df.empty and 'Parsed_Date' in drawer_logs_df.columns:
            drawer_logs_df = drawer_logs_df[(drawer_logs_df['Parsed_Date'] >= start_bound) & (drawer_logs_df['Parsed_Date'] <= end_bound)]
        if not filtered_dist_orders.empty and 'Parsed_Date' in filtered_dist_orders.columns:
            filtered_dist_orders = filtered_dist_orders[(filtered_dist_orders['Parsed_Date'] >= start_bound) & (filtered_dist_orders['Parsed_Date'] <= end_bound)]
        if not filtered_dist_payments.empty and 'Parsed_Date' in filtered_dist_payments.columns:
            filtered_dist_payments = filtered_dist_payments[(filtered_dist_payments['Parsed_Date'] >= start_bound) & (filtered_dist_payments['Parsed_Date'] <= end_bound)]

    filtered_dist_items = pd.DataFrame()
    if not filtered_dist_orders.empty and not dist_items_df.empty:
        valid_oids = set(filtered_dist_orders['Order_ID'].astype(str))
        filtered_dist_items = dist_items_df[dist_items_df['Order_ID'].astype(str).isin(valid_oids)].copy()

    # =================================================================
    # GROSS-TO-NET REVENUE BRIDGE (POS + WHOLESALE DISTRIBUTION)
    # =================================================================
    gross_sales = 0.0
    total_discounts = 0.0
    net_sales = 0.0
    total_sales_count = 0
    total_voids = 0.0

    if not sales_df.empty:
        is_discount_row = sales_df['Product_Name'].astype(str).str.contains('Discount:', case=False, na=False)
        
        discount_rows = sales_df[is_discount_row]
        net_discount_val = float(discount_rows['Total_Amount'].sum()) if not discount_rows.empty else 0.0
        total_discounts += abs(net_discount_val) if net_discount_val < -0.001 else 0.0
        
        product_rows = sales_df[~is_discount_row]
        
        void_mask = (product_rows['Quantity'] < 0) | (product_rows['Total_Amount'] < 0) | (product_rows['Product_Name'].astype(str).str.startswith('[VOID]'))
        total_voids = abs(float(product_rows[void_mask]['Total_Amount'].sum())) if not product_rows[void_mask].empty else 0.0

        positive_products = product_rows[product_rows['Quantity'] > 0]
        sum_products = float(positive_products['Total_Amount'].sum()) if not positive_products.empty else 0.0
        gross_sales += max(0.0, sum_products)
        
        sum_net = float(sales_df['Total_Amount'].sum())
        net_sales += 0.0 if abs(sum_net) < 0.001 else sum_net
        total_sales_count += len(positive_products)

    dist_cogs_period = 0.0
    if not filtered_dist_orders.empty:
        dist_gross = float((filtered_dist_orders['Subtotal'] + filtered_dist_orders['Delivery_Fee']).sum())
        dist_disc = float(filtered_dist_orders['Discount_Amount'].sum())
        dist_net = float(filtered_dist_orders['Grand_Total'].sum())
        dist_cogs_period = float(filtered_dist_orders['Total_COGS'].sum())

        gross_sales += max(0.0, dist_gross)
        total_discounts += max(0.0, dist_disc)
        net_sales += dist_net
        total_sales_count += len(filtered_dist_orders)

    net_sales = 0.0 if abs(net_sales) < 0.001 else round(net_sales, 2)
    gross_sales = round(gross_sales, 2)
    total_discounts = round(total_discounts, 2)

    total_cogs = calculate_sales_cogs(sales_df, db_path) + dist_cogs_period
    total_cogs = 0.0 if abs(total_cogs) < 0.001 else round(total_cogs, 2)
    total_expenses = float(expenses_df['Amount'].sum()) if not expenses_df.empty else 0.0

    # =================================================================
    # LOYVERSE-INSPIRED SALES DRILL-DOWN & ANALYTICS ENGINE (POS + WHOLESALE)
    # =================================================================
    sales_by_item = []
    sales_by_category = []
    sales_by_employee = []
    sales_by_modifier = []
    discounts_audit = []
    discounts_summary = []
    sales_trend_labels = []
    sales_trend_values = []

    ing_cat_lookup = {}
    if not ingredients_df.empty:
        for _, ing_r in ingredients_df.iterrows():
            iid = str(ing_r.get('Ingredient_ID', '')).strip()
            cat_val = str(ing_r.get('Category', 'Wholesale / Distribution') or 'Wholesale / Distribution').strip()
            if cat_val.lower() == 'nan' or not cat_val:
                cat_val = 'Wholesale / Distribution'
            if iid:
                ing_cat_lookup[iid] = cat_val

    if not sales_df.empty or not filtered_dist_orders.empty:
        prod_meta_map = {}
        if not products_df.empty:
            for _, p_row in products_df.iterrows():
                pid = str(p_row.get('Product_ID', '')).strip()
                prod_meta_map[pid] = {
                    'name': str(p_row.get('Product_Name', pid)).strip(),
                    'category': str(p_row.get('Category', 'General')).strip(),
                    'cost': float(pd.to_numeric(p_row.get('Cost_Price', 0.0), errors='coerce') or 0.0)
                }

        item_agg = defaultdict(lambda: {'qty': 0.0, 'gross': 0.0, 'cogs': 0.0, 'category': 'General', 'name': ''})
        emp_agg = defaultdict(lambda: {'orders': set(), 'gross': 0.0, 'discounts': 0.0, 'net': 0.0})
        disc_summary_map = defaultdict(lambda: {'count': 0, 'total': 0.0})
        trend_buckets = defaultdict(float)

        # A. POS Sales Contributions
        if not sales_df.empty:
            is_disc = sales_df['Product_Name'].astype(str).str.contains('Discount:', case=False, na=False)
            items_sales_df = sales_df[~is_disc].copy()
            
            for _, row in items_sales_df.iterrows():
                pid = str(row.get('Product_ID', '')).strip()
                raw_pname = str(row.get('Product_Name', '')).strip()
                qty = float(row.get('Quantity', 0.0) or 0.0)
                amt = float(row.get('Total_Amount', 0.0) or 0.0)

                clean_name = raw_pname.replace('[VOID]', '').strip()
                info = prod_meta_map.get(pid, {})
                cat = info.get('category', 'General')
                if clean_name.lower().startswith('modifier:') or 'modifier' in str(row.get('Reason', '')).lower():
                    cat = 'Modifiers'

                display_name = info.get('name', clean_name) if info.get('name') else clean_name
                unit_cost = info.get('cost', 0.0)
                line_cogs = qty * unit_cost if qty > 0 else 0.0

                item_agg[display_name]['qty'] += qty
                item_agg[display_name]['gross'] += amt
                item_agg[display_name]['cogs'] += line_cogs
                item_agg[display_name]['category'] = cat
                item_agg[display_name]['name'] = display_name

            for _, row in sales_df.iterrows():
                emp = str(row.get('Recorded_By', 'Counter Terminal')).strip().title()
                if not emp or emp.lower() in ['none', 'nan']:
                    emp = 'Floor Staff'
                raw_id = str(row.get('Sale_ID', ''))
                txn_root = raw_id.replace('VOID-', '').split('-')[0]
                amt = float(row.get('Total_Amount', 0.0) or 0.0)
                p_name = str(row.get('Product_Name', ''))

                emp_agg[emp]['orders'].add(txn_root)
                emp_agg[emp]['net'] += amt
                if 'discount:' in p_name.lower():
                    emp_agg[emp]['discounts'] += abs(amt)
                else:
                    emp_agg[emp]['gross'] += max(0.0, amt)

            disc_slice = sales_df[is_disc].copy()
            if not disc_slice.empty:
                for _, d_row in disc_slice.iterrows():
                    raw_label = str(d_row.get('Product_Name', 'Discount')).replace('Discount:', '').replace('[VOID]', '').strip()
                    amt_val = abs(float(d_row.get('Total_Amount', 0.0) or 0.0))
                    cashier_tag = str(d_row.get('Recorded_By', 'Floor Staff')).strip().title()
                    
                    type_name = raw_label.split('(')[0].strip() if '(' in raw_label else raw_label
                    disc_summary_map[type_name]['count'] += 1
                    disc_summary_map[type_name]['total'] += amt_val

                    discounts_audit.append({
                        'date': str(d_row.get('Sale_Date', '')),
                        'time': str(d_row.get('Sale_Time', '')),
                        'type': raw_label,
                        'amount': amt_val,
                        'cashier': cashier_tag
                    })

            if 'Parsed_Date' in sales_df.columns and sales_df['Parsed_Date'].notna().any():
                trend_df = sales_df.dropna(subset=['Parsed_Date']).sort_values('Parsed_Date').copy()
                if selected_period == 'today':
                    trend_df['Hour'] = trend_df['Parsed_Date'].dt.hour
                    for h_key, h_val in trend_df.groupby('Hour')['Total_Amount'].sum().items():
                        trend_buckets[int(h_key)] += float(h_val)
                else:
                    trend_df['Day_Key'] = trend_df['Parsed_Date'].dt.date
                    for d_key, d_val in trend_df.groupby('Day_Key')['Total_Amount'].sum().items():
                        trend_buckets[d_key] += float(d_val)

        # B. Wholesale Distribution Contributions
        if not filtered_dist_items.empty:
            for _, d_it in filtered_dist_items.iterrows():
                iid = str(d_it.get('Ingredient_ID', '')).strip()
                item_name = str(d_it.get('Item_Name', iid or 'Wholesale Item')).strip()
                sell_unit = str(d_it.get('Sell_Unit', '')).strip()
                display_key = f"{item_name} ({sell_unit})" if sell_unit else item_name
                cat_label = ing_cat_lookup.get(iid, 'Wholesale / Distribution')

                qty = float(d_it.get('Qty', 0.0) or 0.0)
                line_total = float(d_it.get('Line_Total', 0.0) or 0.0)
                line_cogs = float(d_it.get('Line_COGS', 0.0) or 0.0)

                item_agg[display_key]['qty'] += qty
                item_agg[display_key]['gross'] += line_total
                item_agg[display_key]['cogs'] += line_cogs
                item_agg[display_key]['category'] = cat_label
                item_agg[display_key]['name'] = display_key

        if not filtered_dist_orders.empty:
            for _, d_ord in filtered_dist_orders.iterrows():
                emp = str(d_ord.get('Created_By', 'Wholesale Desk')).strip().title()
                if not emp or emp.lower() in ['none', 'nan']:
                    emp = 'Wholesale Desk'
                oid = str(d_ord.get('Order_ID', ''))
                ord_gross = float(d_ord.get('Subtotal', 0.0) or 0.0) + float(d_ord.get('Delivery_Fee', 0.0) or 0.0)
                ord_disc = float(d_ord.get('Discount_Amount', 0.0) or 0.0)
                ord_net = float(d_ord.get('Grand_Total', 0.0) or 0.0)

                emp_agg[emp]['orders'].add(oid)
                emp_agg[emp]['gross'] += max(0.0, ord_gross)
                emp_agg[emp]['discounts'] += max(0.0, ord_disc)
                emp_agg[emp]['net'] += ord_net

                if ord_disc > 0.001:
                    client_lbl = str(d_ord.get('Client_Name', '')).strip()
                    disc_summary_map['Wholesale DR Discount']['count'] += 1
                    disc_summary_map['Wholesale DR Discount']['total'] += ord_disc
                    discounts_audit.append({
                        'date': str(d_ord.get('Order_Date', '')),
                        'time': str(d_ord.get('Created_At', ''))[11:19] if len(str(d_ord.get('Created_At', ''))) >= 19 else '',
                        'type': f"Wholesale DR ({oid} - {client_lbl})",
                        'amount': ord_disc,
                        'cashier': emp
                    })

                p_dt = d_ord.get('Parsed_Date')
                if pd.notna(p_dt):
                    if selected_period == 'today':
                        c_ts = pd.to_datetime(d_ord.get('Created_At', ''), errors='coerce')
                        h_key = int(c_ts.hour) if pd.notna(c_ts) else 12
                        trend_buckets[h_key] += ord_net
                    else:
                        trend_buckets[p_dt.date()] += ord_net

        total_catalog_gross = sum(v['gross'] for v in item_agg.values()) or 1.0

        for it_name, it_data in item_agg.items():
            if abs(it_data['qty']) < 0.0001 and abs(it_data['gross']) < 0.0001:
                continue
            margin = it_data['gross'] - it_data['cogs']
            margin_pct = (margin / it_data['gross'] * 100.0) if it_data['gross'] > 0 else 0.0
            sales_by_item.append({
                'name': it_name,
                'category': it_data['category'],
                'quantity': it_data['qty'],
                'gross_sales': it_data['gross'],
                'cogs': it_data['cogs'],
                'gross_margin': margin,
                'margin_pct': margin_pct
            })
        sales_by_item.sort(key=lambda x: x['gross_sales'], reverse=True)

        cat_agg = defaultdict(lambda: {'qty': 0.0, 'gross': 0.0, 'cogs': 0.0})
        for it in sales_by_item:
            c = it['category']
            cat_agg[c]['qty'] += it['quantity']
            cat_agg[c]['gross'] += it['gross_sales']
            cat_agg[c]['cogs'] += it['cogs']

        for c_name, c_data in cat_agg.items():
            c_margin = c_data['gross'] - c_data['cogs']
            c_margin_pct = (c_margin / c_data['gross'] * 100.0) if c_data['gross'] > 0 else 0.0
            share_pct = (c_data['gross'] / total_catalog_gross * 100.0)
            sales_by_category.append({
                'category': c_name,
                'quantity': c_data['qty'],
                'gross_sales': c_data['gross'],
                'cogs': c_data['cogs'],
                'gross_margin': c_margin,
                'margin_pct': c_margin_pct,
                'share_pct': share_pct
            })
        sales_by_category.sort(key=lambda x: x['gross_sales'], reverse=True)

        for emp_name, emp_data in emp_agg.items():
            ord_count = len(emp_data['orders'])
            avg_ticket = (emp_data['net'] / ord_count) if ord_count > 0 else 0.0
            sales_by_employee.append({
                'employee': emp_name,
                'orders_count': ord_count,
                'gross_sales': emp_data['gross'],
                'discounts': emp_data['discounts'],
                'net_sales': emp_data['net'],
                'avg_ticket': avg_ticket
            })
        sales_by_employee.sort(key=lambda x: x['net_sales'], reverse=True)

        sales_by_modifier = [it for it in sales_by_item if it['category'] == 'Modifiers' or it['name'].lower().startswith('modifier:')]

        for d_type, d_info in disc_summary_map.items():
            discounts_summary.append({
                'type': d_type,
                'count': d_info['count'],
                'total': d_info['total']
            })
        discounts_summary.sort(key=lambda x: x['total'], reverse=True)

        if trend_buckets:
            if selected_period == 'today':
                for h in range(7, 23):
                    sales_trend_labels.append(datetime(2000, 1, 1, h, 0).strftime('%I %p'))
                    sales_trend_values.append(round(float(trend_buckets.get(h, 0.0)), 2))
            else:
                for d_key in sorted(trend_buckets.keys()):
                    sales_trend_labels.append(d_key.strftime('%b %d'))
                    sales_trend_values.append(round(float(trend_buckets[d_key]), 2))

    if not sales_trend_labels:
        sales_trend_labels = ['Period Start', 'Period End']
        sales_trend_values = [0.0, 0.0]

    total_waste_cost = 0.0
    opportunity_cost = 0.0
    
    if not audit_df.empty and not ingredients_df.empty:
        audit_df['Audit_ID'] = audit_df['Audit_ID'].astype(str).str.strip()
        audit_df['Notes'] = audit_df['Notes'].astype(str).fillna('')
        audit_df['Ingredient_Name'] = audit_df['Ingredient_Name'].astype(str).str.strip()
        audit_df['Variance'] = pd.to_numeric(audit_df['Variance'], errors='coerce').fillna(0.0)
        
        waste_mask = (
            audit_df['Audit_ID'].str.startswith('WST') | 
            audit_df['Audit_ID'].str.startswith('PRD') |
            (audit_df['Audit_ID'].str.startswith('AUD') & (audit_df['Variance'] < 0))
        )
        waste_rows = audit_df[waste_mask]
        
        ingredients_df['Ingredient_Name_Clean'] = ingredients_df['Ingredient_Name'].astype(str).str.strip().str.lower()
        
        for _, row in waste_rows.iterrows():
            ing_name_clean = str(row['Ingredient_Name']).strip().lower()
            qty_lost = abs(float(row['Variance']))
            
            ing_match = ingredients_df[ingredients_df['Ingredient_Name_Clean'] == ing_name_clean]
            if not ing_match.empty:
                cost_per_unit = float(pd.to_numeric(ing_match['Cost_Per_Unit'], errors='coerce').fillna(0.0).iloc[0])
                row_financial_cost = qty_lost * cost_per_unit
                total_waste_cost += row_financial_cost
                
                retail_multiplier = 1.0
                if row['Audit_ID'].startswith('PRD') and not products_df.empty:
                    notes_upper = row['Notes'].upper()
                    for _, prod_row in products_df.iterrows():
                        p_id_str = str(prod_row['Product_ID']).upper()
                        p_name_str = str(prod_row['Product_Name']).upper()
                        if p_id_str in notes_upper or p_name_str in notes_upper:
                            s_price = float(prod_row['Selling_Price'])
                            c_price = float(prod_row['Cost_Price']) if float(prod_row['Cost_Price']) > 0 else 1.0
                            retail_multiplier = s_price / c_price
                            break
                elif row['Audit_ID'].startswith('WST') or row['Audit_ID'].startswith('AUD'):
                    retail_multiplier = 1.0  
                    
                opportunity_cost += (row_financial_cost * retail_multiplier)

    # =================================================================
    # MULTI-CHANNEL TENDER RECONCILIATION (POS DRAWER + WHOLESALE PAYMENTS)
    # =================================================================
    tender_summary = {
        'cash_sales': 0.0,
        'cash_paid_outs': 0.0,
        'expected_cash': 0.0,
        'actual_cash': 0.0,
        'over_short': 0.0,
        'gcash': 0.0,
        'maya': 0.0,
        'card': 0.0,
        'grab_gross': 0.0,
        'grab_comm': 0.0,
        'grab_net': 0.0,
        'panda_gross': 0.0,
        'panda_comm': 0.0,
        'panda_net': 0.0,
        'total_settled_tenders': 0.0,
        'total_commissions': 0.0,
        'tender_variance': 0.0,
        'has_entries': False,
        'log_count': 0
    }

    if not drawer_logs_df.empty:
        if 'Explanation_Notes' in drawer_logs_df.columns:
            drawer_logs_df = drawer_logs_df[
                ~drawer_logs_df['Explanation_Notes'].astype(str).str.contains(r'\[VOIDED\]', case=False, na=False)
            ]

        if not sales_df.empty and not drawer_logs_df.empty:
            temp_sales = sales_df.copy()
            temp_sales['Batch_Prefix'] = temp_sales['Sale_ID'].astype(str).str.replace('VOID-', '').str.split('-').str[0]
            batch_net_rev = temp_sales.groupby('Batch_Prefix')['Total_Amount'].sum()
            voided_batches = set(batch_net_rev[batch_net_rev.abs() < 0.001].index)
            
            drawer_logs_df = drawer_logs_df[~drawer_logs_df['Batch_ID'].isin(voided_batches)]

        if not drawer_logs_df.empty:
            tender_summary['cash_sales'] += float(drawer_logs_df['Cash_Sales'].sum())
            tender_summary['cash_paid_outs'] += float(drawer_logs_df['Cash_Paid_Outs'].sum())
            tender_summary['expected_cash'] += float(drawer_logs_df['Expected_Cash'].sum())
            tender_summary['actual_cash'] += float(drawer_logs_df['Actual_Counted_Cash'].sum())
            tender_summary['over_short'] += float(drawer_logs_df['Discrepancy_Over_Short'].sum())
            tender_summary['gcash'] += float(drawer_logs_df['GCash_Sales'].sum()) if 'GCash_Sales' in drawer_logs_df.columns else 0.0
            tender_summary['maya'] += float(drawer_logs_df['Maya_Sales'].sum()) if 'Maya_Sales' in drawer_logs_df.columns else 0.0
            tender_summary['card'] += float(drawer_logs_df['Card_Sales'].sum()) if 'Card_Sales' in drawer_logs_df.columns else 0.0
            tender_summary['grab_gross'] += float(drawer_logs_df['Grab_Gross'].sum()) if 'Grab_Gross' in drawer_logs_df.columns else 0.0
            tender_summary['grab_comm'] += float(drawer_logs_df['Grab_Commission'].sum()) if 'Grab_Commission' in drawer_logs_df.columns else 0.0
            tender_summary['grab_net'] += float(drawer_logs_df['Grab_Net'].sum()) if 'Grab_Net' in drawer_logs_df.columns else 0.0
            tender_summary['panda_gross'] += float(drawer_logs_df['Foodpanda_Gross'].sum()) if 'Foodpanda_Gross' in drawer_logs_df.columns else 0.0
            tender_summary['panda_comm'] += float(drawer_logs_df['Foodpanda_Commission'].sum()) if 'Foodpanda_Commission' in drawer_logs_df.columns else 0.0
            tender_summary['panda_net'] += float(drawer_logs_df['Foodpanda_Net'].sum()) if 'Foodpanda_Net' in drawer_logs_df.columns else 0.0
            tender_summary['log_count'] += len(drawer_logs_df)

    # Roll collected Wholesale Payments into Tender Reconciliation channels
    if not filtered_dist_payments.empty:
        for _, p_row in filtered_dist_payments.iterrows():
            amt = float(p_row.get('Amount', 0.0) or 0.0)
            if amt <= 0:
                continue
            method = str(p_row.get('Method', 'Cash') or 'Cash').strip().lower()
            if method == 'cash':
                tender_summary['cash_sales'] += amt
                tender_summary['expected_cash'] += amt
                tender_summary['actual_cash'] += amt
            elif method == 'gcash':
                tender_summary['gcash'] += amt
            elif method == 'maya':
                tender_summary['maya'] += amt
            else:
                # Bank Transfer, Check, Card, Other settled into Bank / Card channel
                tender_summary['card'] += amt
            tender_summary['log_count'] += 1

    tender_summary['total_commissions'] = tender_summary['grab_comm'] + tender_summary['panda_comm']
    computed_settled = (
        tender_summary['cash_sales'] + tender_summary['gcash'] + tender_summary['maya'] + 
        tender_summary['card'] + tender_summary['grab_net'] + tender_summary['panda_net']
    )
    tender_summary['total_settled_tenders'] = round(computed_settled, 2)
    tender_summary['tender_variance'] = round(computed_settled - net_sales, 2)
    tender_summary['has_entries'] = (computed_settled > 0 or tender_summary['actual_cash'] > 0 or tender_summary['expected_cash'] > 0)

    cash_discrepancy_over_short = tender_summary['over_short'] if tender_summary['has_entries'] else 0.0

    gross_profit_margin = net_sales - total_cogs
    gross_profit_margin = 0.0 if abs(gross_profit_margin) < 0.001 else round(gross_profit_margin, 2)

    net_profit = gross_profit_margin - total_expenses - total_waste_cost + cash_discrepancy_over_short
    net_profit = 0.0 if abs(net_profit) < 0.001 else round(net_profit, 2)

    warehouse_asset_value = 0.0
    if not ingredients_df.empty:
        ingredients_df['Current_Stock'] = pd.to_numeric(ingredients_df['Current_Stock'], errors='coerce').fillna(0.0)
        ingredients_df['Cost_Per_Unit'] = pd.to_numeric(ingredients_df['Cost_Per_Unit'], errors='coerce').fillna(0.0)
        warehouse_asset_value = float((ingredients_df['Current_Stock'] * ingredients_df['Cost_Per_Unit']).sum())

    total_assets = net_profit + warehouse_asset_value
    total_liabilities = 0.0 
    owners_equity = total_assets - total_liabilities

    if net_sales > 0:
        gross_margin_pct = (gross_profit_margin / net_sales) * 100.0
    elif not products_df.empty:
        p_temp = products_df.copy()
        p_temp['Selling_Price'] = pd.to_numeric(p_temp['Selling_Price'], errors='coerce').fillna(0.0)
        p_temp['Cost_Price'] = pd.to_numeric(p_temp['Cost_Price'], errors='coerce').fillna(0.0)
        valid_p = p_temp[p_temp['Selling_Price'] > 0]
        if not valid_p.empty:
            gross_margin_pct = float(((valid_p['Selling_Price'] - valid_p['Cost_Price']) / valid_p['Selling_Price']).mean() * 100.0)
        else:
            gross_margin_pct = 65.0
    else:
        gross_margin_pct = 65.0

    if gross_margin_pct <= 0:
        gross_margin_pct = 65.0

    if total_expenses > 0 and gross_margin_pct > 0:
        break_even_target = total_expenses / (gross_margin_pct / 100.0)
    else:
        break_even_target = 0.0

    daily_break_even = break_even_target / 30.0

    if total_sales_count > 0 and net_sales > 0:
        aov = net_sales / total_sales_count
    else:
        aov = 150.0 

    daily_tickets_needed = int(round(daily_break_even / aov)) if aov > 0 else 0

    if break_even_target > 0:
        bep_progress_pct = min(100.0, (net_sales / break_even_target) * 100.0)
    else:
        bep_progress_pct = 0.0

    if net_sales >= break_even_target and break_even_target > 0:
        bep_status_text = "PROFIT ZONE"
        bep_status_desc = f"Net revenue exceeds fixed operating costs by PHP {net_sales - break_even_target:,.2f}."
        bep_status_color = "#10b981"
        bep_badge_class = "bg-success"
    elif net_sales >= (break_even_target * 0.8) and break_even_target > 0:
        bep_status_text = "CAUTION ZONE"
        bep_status_desc = f"You need PHP {break_even_target - net_sales:,.2f} more in net sales to reach break-even."
        bep_status_color = "#f59e0b"
        bep_badge_class = "bg-warning text-dark"
    else:
        bep_status_text = "LOSS ZONE"
        needed = break_even_target - net_sales
        bep_status_desc = f"Current net revenue is PHP {needed:,.2f} short of covering operating overhead." if break_even_target > 0 else "Log operating expenses and products to calculate your break-even threshold."
        bep_status_color = "#ef4444"
        bep_badge_class = "bg-danger"

    menu_data_json = "[]"
    avg_qty_threshold = 0.0
    avg_margin_threshold = 0.0
    quadrant_counts = {"Stars": 0, "Plowhorses": 0, "Puzzles": 0, "Dogs": 0}
    action_notes = []

    if not products_df.empty:
        products_df['Selling_Price'] = pd.to_numeric(products_df['Selling_Price'], errors='coerce').fillna(0.0)
        products_df['Cost_Price'] = pd.to_numeric(products_df['Cost_Price'], errors='coerce').fillna(0.0)
        products_df['Profit_Margin'] = products_df['Selling_Price'] - products_df['Cost_Price']

        product_metrics = []
        for _, prod in products_df.iterrows():
            p_id = prod['Product_ID']
            prod_qty = float(sales_df[sales_df['Product_ID'] == p_id]['Quantity'].sum()) if not sales_df.empty else 0.0
            product_metrics.append({
                'id': p_id, 'name': prod['Product_Name'], 'qty': prod_qty,
                'margin': float(prod['Profit_Margin']), 'selling_price': float(prod['Selling_Price'])
            })

        if product_metrics:
            avg_qty_threshold = sum(p['qty'] for p in product_metrics) / len(product_metrics)
            avg_margin_threshold = sum(p['margin'] for p in product_metrics) / len(product_metrics)
            chart_points = []
            
            for p in product_metrics:
                if p['qty'] >= avg_qty_threshold and p['margin'] >= avg_margin_threshold: quadrant = "Stars"
                elif p['qty'] >= avg_qty_threshold and p['margin'] < avg_margin_threshold: quadrant = "Plowhorses"
                elif p['qty'] < avg_qty_threshold and p['margin'] >= avg_margin_threshold: quadrant = "Puzzles"
                else: quadrant = "Dogs"

                quadrant_counts[quadrant] += 1
                chart_points.append({'label': p['name'], 'x': p['qty'], 'y': p['margin'], 'quadrant': quadrant, 'selling_price': p['selling_price']})
                
                if quadrant == 'Plowhorses' and p['qty'] > 0:
                    action_notes.append(f"Plowhorse Alert: '{p['name']}' generates high sales volume but thin margins. Re-evaluate ingredient portions or optimize vendor sourcing costs.")
                elif quadrant == 'Puzzles':
                    action_notes.append(f"Puzzle Opportunity: '{p['name']}' has strong gross profitability but slow sales movement. Feature prominently or tie into promotional bundles.")
                    
            menu_data_json = json.dumps(chart_points)

    inflation_data = []
    full_audit_df = db.read_tab('Inventory_Audit_Log')
    
    if not full_audit_df.empty:
        rcv_df = full_audit_df[full_audit_df['Audit_ID'].astype(str).str.startswith('RCV')].copy()
        if not rcv_df.empty:
            rcv_df['Date'] = pd.to_datetime(rcv_df['Date'], errors='coerce')
            rcv_df['Extracted_Price'] = rcv_df['Notes'].astype(str).str.extract(r'Intake (?:Net )?Cost: PHP ([\d,\.]+)/')[0]
            rcv_df['Extracted_Price'] = pd.to_numeric(rcv_df['Extracted_Price'].astype(str).str.replace(',', ''), errors='coerce')
            rcv_df = rcv_df.dropna(subset=['Extracted_Price', 'Date'])
            rcv_df = rcv_df.sort_values('Date')
            
            if start_bound is not None and end_bound is not None:
                current_period_rcv = rcv_df[(rcv_df['Date'] >= start_bound) & (rcv_df['Date'] <= end_bound)]
            else:
                current_period_rcv = rcv_df
                
            active_ingredients = current_period_rcv['Ingredient_Name'].unique()
            
            baseline_map = {}
            if not ingredients_df.empty:
                for _, ing_r in ingredients_df.iterrows():
                    ing_n = str(ing_r.get('Ingredient_Name', '')).strip().lower()
                    cpu = float(pd.to_numeric(ing_r.get('Cost_Per_Unit', 0.0), errors='coerce') or 0.0)
                    if ing_n and cpu > 0:
                        baseline_map[ing_n] = cpu
            
            for name in active_ingredients:
                name_clean = str(name).strip().lower()
                ing_all_time = rcv_df[rcv_df['Ingredient_Name'] == name]
                ing_current = current_period_rcv[current_period_rcv['Ingredient_Name'] == name]
                
                if not ing_current.empty:
                    newest_price = float(ing_current.iloc[-1]['Extracted_Price'])
                    last_date_str = ing_current.iloc[-1]['Date'].strftime("%Y-%m-%d") if pd.notnull(ing_current.iloc[-1]['Date']) else datetime.now().strftime("%Y-%m-%d")
                    
                    if len(ing_all_time) > 1:
                        oldest_price = float(ing_all_time.iloc[0]['Extracted_Price'])
                    else:
                        oldest_price = float(baseline_map.get(name_clean, 0.0))
                    
                    if oldest_price > 0 and newest_price > oldest_price:
                        pct_change = ((newest_price - oldest_price) / oldest_price) * 100.0
                        inflation_data.append({
                            'name': name,
                            'old_price': oldest_price,
                            'new_price': newest_price,
                            'pct_change': pct_change,
                            'last_date': last_date_str
                        })
            
            inflation_data = sorted(inflation_data, key=lambda x: x['pct_change'], reverse=True)[:5]

    recent_sales = []
    if not sales_df.empty:
        sort_col = 'Parsed_Date' if 'Parsed_Date' in sales_df.columns and sales_df['Parsed_Date'].notna().any() else 'Sale_Date'
        sales_sorted = sales_df.sort_values(sort_col, ascending=False).head(12)
        for _, row in sales_sorted.iterrows():
            p_id = str(row.get('Product_ID', ''))
            stored_name = row.get('Product_Name')
            if stored_name and str(stored_name).strip() and str(stored_name).strip().lower() != 'nan':
                p_name = str(stored_name).strip()
            elif not products_df.empty and p_id in products_df['Product_ID'].values:
                p_name = products_df[products_df['Product_ID'] == p_id]['Product_Name'].values[0]
            else:
                p_name = p_id

            date_val = row.get('Parsed_Date')
            if pd.notnull(date_val):
                date_str = pd.to_datetime(date_val).strftime("%Y-%m-%d")
            else:
                date_str = str(row.get('Sale_Date', datetime.now().strftime("%Y-%m-%d")))
                
            recent_sales.append({
                'Sale_Date': date_str, 
                'Sale_Time': str(row.get('Sale_Time', '')),
                'Product_Name': p_name, 
                'Quantity': float(row.get('Quantity', 0.0) or 0.0), 
                'Total_Amount': float(row.get('Total_Amount', 0.0) or 0.0)
            })

    if not filtered_dist_orders.empty:
        item_count_map = {}
        if not filtered_dist_items.empty:
            item_count_map = filtered_dist_items.groupby('Order_ID')['Qty'].sum().to_dict()
        for _, d_ord in filtered_dist_orders.iterrows():
            oid = str(d_ord.get('Order_ID', ''))
            c_name = str(d_ord.get('Client_Name', 'Client')).strip()
            o_date = str(d_ord.get('Order_Date', datetime.now().strftime("%Y-%m-%d")))
            c_at = str(d_ord.get('Created_At', ''))
            o_time = c_at[11:19] if len(c_at) >= 19 else ''
            recent_sales.append({
                'Sale_Date': o_date,
                'Sale_Time': o_time,
                'Product_Name': f"Wholesale {oid} ({c_name})",
                'Quantity': float(item_count_map.get(oid, 1.0) or 1.0),
                'Total_Amount': float(d_ord.get('Grand_Total', 0.0) or 0.0)
            })

    recent_sales.sort(key=lambda x: (x['Sale_Date'], x['Sale_Time']), reverse=True)
    recent_sales = recent_sales[:12]

    incidents_list = []
    try:
        conn = sqlite3.connect(db_path)
        inc_df = pd.read_sql_query("SELECT * FROM Operational_Incidents ORDER BY Date DESC", conn)
        conn.close()
        if not inc_df.empty:
            incidents_list = inc_df.to_dict(orient='records')
    except Exception:
        pass

    # Standalone Read-Only Market List Planner Payload
    market_planner_data_json = build_market_planner_payload(db)

    return render_template(
        'reports.html',
        username=username,
        gross_sales=gross_sales,
        total_discounts=total_discounts,
        total_revenue=net_sales,
        total_cogs=total_cogs,
        gross_margin=gross_profit_margin,
        total_expenses=total_expenses,
        waste_cost=total_waste_cost,
        opportunity_cost=opportunity_cost,
        cash_over_short=cash_discrepancy_over_short,
        tender_summary=tender_summary,
        warehouse_asset=warehouse_asset_value,
        net_profit=net_profit,
        total_assets=total_assets,
        total_liabilities=total_liabilities,
        owners_equity=owners_equity,
        recent_sales=recent_sales,
        incidents=incidents_list,
        current_period=selected_period,
        start_date=start_date_str if start_date_str else formatted_start_str,
        end_date=end_date_str if end_date_str else formatted_end_str,
        menu_data_json=menu_data_json,
        avg_qty=avg_qty_threshold,
        avg_margin=avg_margin_threshold,
        quadrants=quadrant_counts,
        advice=action_notes[:4],
        inflation_data=inflation_data,
        msg=feedback_msg,
        alert_type=alert_type,
        now=now,
        gross_margin_pct=gross_margin_pct,
        break_even_target=break_even_target,
        daily_break_even=daily_break_even,
        aov=aov,
        daily_tickets_needed=daily_tickets_needed,
        bep_progress_pct=bep_progress_pct,
        bep_status_text=bep_status_text,
        bep_status_desc=bep_status_desc,
        bep_status_color=bep_status_color,
        bep_badge_class=bep_badge_class,
        total_capex=total_capex,
        all_time_net_profit=all_time_net_profit,
        roi_percentage=roi_percentage,
        remaining_roi=remaining_roi,
        capex_list=capex_list,
        sales_by_item=sales_by_item,
        sales_by_category=sales_by_category,
        sales_by_employee=sales_by_employee,
        sales_by_modifier=sales_by_modifier,
        discounts_audit=discounts_audit,
        discounts_summary=discounts_summary,
        total_voids=total_voids,
        sales_trend_labels_json=json.dumps(sales_trend_labels),
        sales_trend_values_json=json.dumps(sales_trend_values),
        market_planner_data_json=market_planner_data_json
    )