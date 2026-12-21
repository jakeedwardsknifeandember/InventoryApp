# modules/database.py - FULL, COMPLETE RESTORED SQLITE ENGINE WITH CATEGORIES, MODIFIERS, AUDIT LOGGING, HYBRID DELETION, NaN-SAFE MATH, BRAND SUPPORT & MULTI-PASS PREP COSTING
import pandas as pd
import sqlite3
import math
import os
from datetime import datetime, timedelta


def _safe_float(val, default=0.0):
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


def _clean_brand(val):
    """Normalizes optional Brand text, stripping whitespace, smart quotes, and NaN/None placeholders."""
    if val is None:
        return ''
    try:
        if pd.isna(val):
            return ''
    except (ValueError, TypeError):
        pass
    text = str(val).strip()
    if text.lower() in ('nan', 'none', 'null'):
        return ''
    text = (
        text.replace('\u2018', "'")
            .replace('\u2019', "'")
            .replace('\u201c', '"')
            .replace('\u201d', '"')
    )
    return text


def format_ingredient_display_name(name, brand=''):
    """Returns 'Item Name (Brand)' if brand is present, otherwise plain 'Item Name' without parentheses."""
    clean_name = _clean_brand(name)
    clean_brand = _clean_brand(brand)
    if clean_brand:
        return f"{clean_name} ({clean_brand})"
    return clean_name


class InventoryDB:
    def __init__(self, db_file):
        self.db_file = db_file
        self.ensure_tables_exist()

    # ===== CORE SQLITE ENGINE =====
    def get_connection(self):
        os.makedirs(os.path.dirname(self.db_file), exist_ok=True)
        conn = sqlite3.connect(self.db_file, timeout=20.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def ensure_tables_exist(self):
        """Make sure all necessary tables exist in SQLite and run automated column migrations"""
        try:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            existing_tables = [row[0] for row in cursor.fetchall()]

            default_tabs = {
                'Products': pd.DataFrame(columns=[
                    'Product_ID', 'Product_Name', 'Parent_Item', 'Variant_Name', 'Category', 
                    'Selling_Price', 'Active', 'Cost_Price',
                    'Profit_Margin', 'Margin_Percentage'
                ]),
                'Categories': pd.DataFrame(columns=[
                    'Category_ID', 'Category_Name', 'Active'
                ]),
                'Modifiers': pd.DataFrame(columns=[
                    'Modifier_ID', 'Modifier_Name', 'Price', 'Active'
                ]),
                'Modifier_Recipes': pd.DataFrame(columns=[
                    'Modifier_ID', 'Ingredient_ID', 'Quantity_Required', 'Unit'
                ]),
                'Discounts': pd.DataFrame(columns=[
                    'Discount_ID', 'Discount_Name', 'Discount_Type', 'Value', 'Active'
                ]),
                'Ingredients': pd.DataFrame(columns=[
                    'Ingredient_ID', 'Ingredient_Name', 'Brand', 'Unit', 
                    'Category', 'Current_Stock', 'Min_Stock', 'Cost_Per_Unit',
                    'Supplier', 'Description', 'Active', 'Last_Updated',
                    'Ingredient_Type', 'Purchase_Unit', 'Pack_Size', 'Purchase_Cost'
                ]),
                'Recipes': pd.DataFrame(columns=[
                    'Recipe_ID', 'Product_ID', 'Ingredient_ID', 'Quantity_Required', 'Unit', 'Prep_Notes'
                ]),
                'Prep_Recipes': pd.DataFrame(columns=[
                    'Prep_Recipe_ID', 'Prepped_Ingredient_ID', 'Raw_Ingredient_ID', 'Quantity_Required', 'Unit',
                    'Batch_Yield', 'Prep_Notes'
                ]),
                'Sales': pd.DataFrame(columns=[
                    'Sale_ID', 'Product_ID', 'Quantity', 
                    'Sale_Date', 'Sale_Time', 'Total_Amount'
                ]),
                'Inventory_Log': pd.DataFrame(columns=[
                    'Log_ID', 'Ingredient_ID', 'Change_Type', 
                    'Quantity', 'Date', 'Notes'
                ]),
                'Inventory_Audit_Log': pd.DataFrame(columns=[
                    'Audit_ID', 'Date', 'Ingredient_Name', 'Theoretical', 'Physical', 'Variance', 'Notes'
                ]),
                'Expenses': pd.DataFrame(columns=[
                    'Expense_ID', 'Expense_Date', 'Expense_Type', 
                    'Description', 'Amount', 'Category', 'Payment_Method', 'Notes'
                ]),
                'Audit_Logs': pd.DataFrame(columns=[
                    'Log_ID', 'Timestamp', 'Username', 'Action_Type', 'Module', 'Details'
                ])
            }
            
            for tab_name, df in default_tabs.items():
                if tab_name not in existing_tables:
                    df.to_sql(tab_name, conn, index=False, if_exists='replace')
            
            # SCHEMA MIGRATIONS
            cursor.execute("PRAGMA table_info(Ingredients);")
            columns = [row[1] for row in cursor.fetchall()]
            if 'Brand' not in columns:
                cursor.execute("ALTER TABLE Ingredients ADD COLUMN Brand TEXT DEFAULT '';")
            if 'Ingredient_Type' not in columns:
                cursor.execute("ALTER TABLE Ingredients ADD COLUMN Ingredient_Type TEXT DEFAULT 'RAW';")
            if 'Purchase_Unit' not in columns:
                cursor.execute("ALTER TABLE Ingredients ADD COLUMN Purchase_Unit TEXT DEFAULT 'pack';")
            if 'Pack_Size' not in columns:
                cursor.execute("ALTER TABLE Ingredients ADD COLUMN Pack_Size REAL DEFAULT 1.0;")
            if 'Purchase_Cost' not in columns:
                cursor.execute("ALTER TABLE Ingredients ADD COLUMN Purchase_Cost REAL DEFAULT 0.0;")
            conn.commit()

            cursor.execute("PRAGMA table_info(Recipes);")
            rec_columns = [row[1] for row in cursor.fetchall()]
            if 'Prep_Notes' not in rec_columns:
                cursor.execute("ALTER TABLE Recipes ADD COLUMN Prep_Notes TEXT DEFAULT '';")
                conn.commit()

            cursor.execute("PRAGMA table_info(Prep_Recipes);")
            prep_columns = [row[1] for row in cursor.fetchall()]
            if 'Batch_Yield' not in prep_columns:
                cursor.execute("ALTER TABLE Prep_Recipes ADD COLUMN Batch_Yield REAL DEFAULT 1.0;")
            if 'Prep_Notes' not in prep_columns:
                cursor.execute("ALTER TABLE Prep_Recipes ADD COLUMN Prep_Notes TEXT DEFAULT '';")
            conn.commit()

            cursor.execute("PRAGMA table_info(Products);")
            prod_columns = [row[1] for row in cursor.fetchall()]
            if 'Parent_Item' not in prod_columns:
                cursor.execute("ALTER TABLE Products ADD COLUMN Parent_Item TEXT;")
                cursor.execute("ALTER TABLE Products ADD COLUMN Variant_Name TEXT DEFAULT 'Regular';")
                conn.commit()

            cursor.execute("SELECT COUNT(*) FROM Categories;")
            cat_count = cursor.fetchone()[0]
            if cat_count == 0:
                cursor.execute("SELECT DISTINCT Category FROM Products WHERE Category IS NOT NULL AND Category != '';")
                existing_cats = [row[0] for row in cursor.fetchall()]
                for idx, cat_name in enumerate(existing_cats, start=1):
                    cat_id = f"CAT{idx:03d}"
                    cursor.execute("INSERT INTO Categories (Category_ID, Category_Name, Active) VALUES (?, ?, 'Yes');", (cat_id, cat_name))
                conn.commit()

            conn.close()
        except Exception as e:
            print(f"Warning creating Database tables: {e}")

    def read_tab(self, tab_name):
        try:
            conn = self.get_connection()
            df = pd.read_sql(f"SELECT * FROM {tab_name}", conn)
            conn.close()
            return df
        except Exception as e:
            print(f"Could not read table '{tab_name}': {e}")
            return pd.DataFrame()

    def save_tab(self, tab_name, data_df):
        try:
            conn = self.get_connection()
            data_df.to_sql(tab_name, conn, if_exists='replace', index=False)
            conn.close()
            return True
        except Exception as e:
            print(f"Error saving table '{tab_name}': {e}")
            return False

    def is_file_locked(self, filepath):
        return False

    # ===== AUDIT LOGGING ENGINE =====
    def log_user_action(self, username, action_type, module, details):
        try:
            logs_df = self.read_tab('Audit_Logs')
            new_log = {
                'Log_ID': f"AUD{len(logs_df) + 1:06d}",
                'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'Username': username or 'System',
                'Action_Type': action_type,
                'Module': module,
                'Details': details
            }
            logs_df = pd.concat([logs_df, pd.DataFrame([new_log])], ignore_index=True)
            self.save_tab('Audit_Logs', logs_df)
        except Exception as e:
            print(f"Failed to record user action audit log: {e}")

    def get_audit_logs(self, limit=100, module=None, username=None):
        try:
            logs_df = self.read_tab('Audit_Logs')
            if logs_df.empty:
                return pd.DataFrame()
            
            if 'Timestamp' in logs_df.columns:
                logs_df['Timestamp'] = pd.to_datetime(logs_df['Timestamp'], errors='coerce')
                logs_df = logs_df.sort_values('Timestamp', ascending=False)
            
            if module and module != 'All':
                logs_df = logs_df[logs_df['Module'] == module]
            if username and username != 'All':
                logs_df = logs_df[logs_df['Username'] == username]
                
            return logs_df.head(limit)
        except Exception as e:
            print(f"Error reading audit logs: {e}")
            return pd.DataFrame()

    # ===== MODIFIER RECIPES ENGINE =====
    def get_modifier_recipes(self, modifier_id):
        mod_recipes_df = self.read_tab('Modifier_Recipes')
        ingredients_df = self.read_tab('Ingredients')
        
        if mod_recipes_df.empty:
            return pd.DataFrame()
        
        mod_items = mod_recipes_df[mod_recipes_df['Modifier_ID'] == modifier_id].copy()
        if mod_items.empty:
            return pd.DataFrame()
            
        if not ingredients_df.empty:
            merged = pd.merge(mod_items, ingredients_df, left_on='Ingredient_ID', right_on='Ingredient_ID', how='left')
            cols_to_return = ['Ingredient_ID', 'Ingredient_Name', 'Quantity_Required', 'Cost_Per_Unit']
            if 'Unit_x' in merged.columns and 'Unit_y' in merged.columns:
                merged['Unit'] = merged['Unit_x'].fillna(merged['Unit_y'])
                cols_to_return.append('Unit')
            elif 'Unit' in merged.columns:
                cols_to_return.append('Unit')
            return merged[cols_to_return]
        return mod_items

    def save_modifier_recipe(self, modifier_id, recipe_items, username="System"):
        try:
            mod_recipes_df = self.read_tab('Modifier_Recipes')
            if not mod_recipes_df.empty:
                mod_recipes_df = mod_recipes_df[mod_recipes_df['Modifier_ID'] != modifier_id]
            
            new_records = []
            for item in recipe_items:
                new_records.append({
                    'Modifier_ID': modifier_id,
                    'Ingredient_ID': item['ingredient_id'],
                    'Quantity_Required': item['quantity'],
                    'Unit': item.get('unit', '')
                })
            
            new_df = pd.DataFrame(new_records)
            mod_recipes_df = pd.concat([mod_recipes_df, new_df], ignore_index=True)
            success = self.save_tab('Modifier_Recipes', mod_recipes_df)
            
            if success:
                self.log_user_action(
                    username=username,
                    action_type="SAVE_MODIFIER_RECIPE",
                    module="Modifiers",
                    details=f"Saved recipe matrix for Modifier {modifier_id} ({len(recipe_items)} line components)"
                )
            return success
        except Exception as e:
            return False

    def update_inventory_from_modifier_sale(self, modifier_id, quantity_sold, username="System"):
        try:
            mod_recipes = self.get_modifier_recipes(modifier_id)
            if mod_recipes.empty:
                return True, f"No ingredients mapped to modifier {modifier_id}"

            inventory_df = self.read_tab('Ingredients')
            if inventory_df.empty:
                return False, "No ingredients in inventory"

            deductions = []
            insufficient_stock = []

            for _, recipe_item in mod_recipes.iterrows():
                ingredient_id = recipe_item['Ingredient_ID']
                quantity_needed = _safe_float(recipe_item['Quantity_Required'], 0.0)
                total_needed = quantity_needed * _safe_float(quantity_sold, 0.0)

                ingredient_idx = inventory_df[inventory_df['Ingredient_ID'] == ingredient_id].index
                if len(ingredient_idx) == 0:
                    insufficient_stock.append(f"{recipe_item.get('Ingredient_Name', ingredient_id)}: not in inventory")
                    continue

                idx = ingredient_idx[0]
                current_stock = _safe_float(inventory_df.at[idx, 'Current_Stock'], 0.0)

                if current_stock < total_needed:
                    insufficient_stock.append(
                        f"{recipe_item.get('Ingredient_Name', ingredient_id)}: need {total_needed}, have {current_stock}"
                    )
                else:
                    deductions.append({
                        'ingredient_id': ingredient_id,
                        'ingredient_name': recipe_item.get('Ingredient_Name', ingredient_id),
                        'deduction': total_needed,
                        'old_stock': current_stock,
                        'new_stock': current_stock - total_needed,
                        'index': idx
                    })

            if insufficient_stock:
                return False, f"Insufficient stock:\n" + "\n".join(insufficient_stock)

            for deduction in deductions:
                idx = deduction['index']
                inventory_df.at[idx, 'Current_Stock'] = deduction['new_stock']

            self.save_tab('Ingredients', inventory_df)
            self.log_inventory_change(product_id=f"MOD:{modifier_id}", quantity_sold=quantity_sold, deductions=deductions)
            return True, "Deducted modifier ingredients successfully"
        except Exception as e:
            return False, f"Error updating modifier inventory: {str(e)}"

    # ===== CATEGORY MANAGEMENT ENGINE =====
    def add_category(self, category_name, username="System"):
        try:
            cats_df = self.read_tab('Categories')
            category_name = category_name.strip()
            
            if not cats_df.empty and 'Category_Name' in cats_df.columns:
                existing = [str(n).lower().strip() for n in cats_df['Category_Name'].dropna()]
                if category_name.lower() in existing:
                    return False, f"Category '{category_name}' already exists."

            cat_id = f"CAT{len(cats_df) + 1:03d}"
            new_row = {'Category_ID': cat_id, 'Category_Name': category_name, 'Active': 'Yes'}
            cats_df = pd.concat([cats_df, pd.DataFrame([new_row])], ignore_index=True)
            self.save_tab('Categories', cats_df)
            
            self.log_user_action(username, "ADD_CATEGORY", "Categories", f"Added category '{category_name}' ({cat_id})")
            return True, f"Category '{category_name}' created successfully."
        except Exception as e:
            return False, f"Error adding category: {str(e)}"

    def update_category(self, category_id, new_name, username="System"):
        try:
            cats_df = self.read_tab('Categories')
            prods_df = self.read_tab('Products')
            new_name = new_name.strip()
            
            idx = cats_df[cats_df['Category_ID'] == category_id].index
            if len(idx) == 0:
                return False, "Category not found."
            
            old_name = cats_df.at[idx[0], 'Category_Name']
            cats_df.at[idx[0], 'Category_Name'] = new_name
            self.save_tab('Categories', cats_df)
            
            if not prods_df.empty and 'Category' in prods_df.columns:
                prods_df.loc[prods_df['Category'] == old_name, 'Category'] = new_name
                self.save_tab('Products', prods_df)

            self.log_user_action(username, "EDIT_CATEGORY", "Categories", f"Renamed category '{old_name}' to '{new_name}'")
            return True, "Category updated successfully."
        except Exception as e:
            return False, f"Error updating category: {str(e)}"

    def delete_category(self, category_id, username="System"):
        try:
            cats_df = self.read_tab('Categories')
            prods_df = self.read_tab('Products')
            
            idx = cats_df[cats_df['Category_ID'] == category_id].index
            if len(idx) == 0:
                return False, "Category not found."
            
            cat_name = cats_df.at[idx[0], 'Category_Name']
            
            if not prods_df.empty and 'Category' in prods_df.columns:
                prods_df.loc[prods_df['Category'] == cat_name, 'Category'] = 'Uncategorized'
                self.save_tab('Products', prods_df)

            cats_df = cats_df[cats_df['Category_ID'] != category_id]
            self.save_tab('Categories', cats_df)

            self.log_user_action(username, "DELETE_CATEGORY", "Categories", f"Deleted category '{cat_name}'. Products reassigned to Uncategorized.")
            return True, f"Category '{cat_name}' deleted. Linked products moved to Uncategorized."
        except Exception as e:
            return False, f"Error deleting category: {str(e)}"

    # ===== BUSINESS LOGIC WITH INTEGRATED AUDIT LOGGING =====
    def add_expense(self, expense_data, username="System"):
        try:
            expenses_df = self.read_tab('Expenses')
            
            if expenses_df.empty:
                expense_id = "EXP0001"
            else:
                exp_numbers = []
                for exp_id in expenses_df['Expense_ID'].dropna():
                    if isinstance(exp_id, str) and exp_id.startswith('EXP'):
                        try:
                            num = int(exp_id[3:])
                            exp_numbers.append(num)
                        except:
                            pass
                
                next_num = max(exp_numbers) + 1 if exp_numbers else 1
                expense_id = f"EXP{next_num:04d}"
            
            expense_data['Expense_ID'] = expense_id
            
            new_expense_df = pd.DataFrame([expense_data])
            expenses_df = pd.concat([expenses_df, new_expense_df], ignore_index=True)
            
            self.save_tab('Expenses', expenses_df)
            
            self.log_user_action(
                username=username,
                action_type="ADD_EXPENSE",
                module="Expenses",
                details=f"Added Expense {expense_id}: {expense_data.get('Description', '')} (PHP {expense_data.get('Amount', 0):.2f})"
            )
            
            return True, f"Expense added successfully (ID: {expense_id})"
            
        except Exception as e:
            return False, f"Error adding expense: {str(e)}"
    
    def get_expenses(self, start_date=None, end_date=None):
        try:
            expenses_df = self.read_tab('Expenses')
            
            if expenses_df.empty:
                return pd.DataFrame()
            
            if 'Expense_Date' in expenses_df.columns:
                expenses_df['Expense_Date'] = pd.to_datetime(expenses_df['Expense_Date'])
                
                if start_date:
                    start_date = pd.to_datetime(start_date)
                    expenses_df = expenses_df[expenses_df['Expense_Date'] >= start_date]
                
                if end_date:
                    end_date = pd.to_datetime(end_date)
                    expenses_df = expenses_df[expenses_df['Expense_Date'] <= end_date]
            
            return expenses_df.sort_values('Expense_Date', ascending=False)
            
        except Exception as e:
            return pd.DataFrame()
    
    def get_expense_summary(self, month=None, year=None):
        try:
            expenses_df = self.read_tab('Expenses')
            
            if expenses_df.empty:
                return pd.DataFrame()
            
            if 'Expense_Date' in expenses_df.columns:
                expenses_df['Expense_Date'] = pd.to_datetime(expenses_df['Expense_Date'])
                expenses_df['Year'] = expenses_df['Expense_Date'].dt.year
                expenses_df['Month'] = expenses_df['Expense_Date'].dt.month
                
                if year:
                    expenses_df = expenses_df[expenses_df['Year'] == year]
                if month:
                    expenses_df = expenses_df[expenses_df['Month'] == month]
            
            if 'Category' in expenses_df.columns:
                summary = expenses_df.groupby('Category').agg({
                    'Amount': ['sum', 'count']
                }).reset_index()
                
                summary.columns = ['Category', 'Total_Amount', 'Transaction_Count']
                return summary.sort_values('Total_Amount', ascending=False)
            
            return pd.DataFrame()
            
        except Exception as e:
            return pd.DataFrame()
    
    def delete_expense(self, expense_id, username="System"):
        try:
            expenses_df = self.read_tab('Expenses')
            
            if expenses_df.empty:
                return False, "No expenses found"
            
            initial_count = len(expenses_df)
            deleted_rows = expenses_df[expenses_df['Expense_ID'] == expense_id]
            expenses_df = expenses_df[expenses_df['Expense_ID'] != expense_id]
            
            if len(expenses_df) == initial_count:
                return False, f"Expense {expense_id} not found"
            
            self.save_tab('Expenses', expenses_df)
            
            desc = deleted_rows.iloc[0].get('Description', '') if not deleted_rows.empty else ''
            amt = deleted_rows.iloc[0].get('Amount', 0) if not deleted_rows.empty else 0
            
            self.log_user_action(
                username=username,
                action_type="DELETE_EXPENSE",
                module="Expenses",
                details=f"Deleted Expense {expense_id}: {desc} (PHP {amt:.2f})"
            )
            
            return True, f"Expense {expense_id} deleted successfully"
            
        except Exception as e:
            return False, f"Error deleting expense: {str(e)}"
    
    def add_sale(self, product_id, quantity, unit_price, username="System"):
        try:
            sales_df = self.read_tab('Sales')
            
            sale_id = f"SALE{len(sales_df) + 1:04d}"
            total_amt = quantity * unit_price
            
            new_sale = {
                'Sale_ID': sale_id,
                'Product_ID': product_id,
                'Quantity': quantity,
                'Sale_Date': datetime.now().strftime("%Y-%m-%d"),
                'Sale_Time': datetime.now().strftime("%H:%M:%S"),
                'Total_Amount': total_amt
            }
            
            sales_df = pd.concat([sales_df, pd.DataFrame([new_sale])], ignore_index=True)
            self.save_tab('Sales', sales_df)
            
            self.log_user_action(
                username=username,
                action_type="RECORD_SALE",
                module="Sales",
                details=f"Logged Sale {sale_id}: {quantity}x {product_id} at PHP {unit_price:.2f} each (Total: PHP {total_amt:.2f})"
            )
            
            return new_sale
        except Exception as e:
            return None
    
    def get_all_products(self):
        products_df = self.read_tab('Products')
        if products_df.empty:
            return pd.DataFrame()
        
        if 'Active' in products_df.columns:
            active_products = products_df[products_df['Active'].astype(str).str.upper() == 'YES']
        else:
            active_products = products_df
        
        return active_products
    
    def get_all_ingredients(self):
        ingredients_df = self.read_tab('Ingredients')
        if ingredients_df.empty:
            return pd.DataFrame()
            
        if 'Active' in ingredients_df.columns:
            active_ingredients = ingredients_df[ingredients_df['Active'].astype(str).str.upper() != 'NO']
            return active_ingredients
            
        return ingredients_df
    
    def get_product_recipes(self, product_id):
        recipes_df = self.read_tab('Recipes')
        ingredients_df = self.read_tab('Ingredients')
        
        if recipes_df.empty:
            return pd.DataFrame()
        
        product_recipes = recipes_df[recipes_df['Product_ID'] == product_id].copy()
        
        if product_recipes.empty:
            return pd.DataFrame()
        
        if not ingredients_df.empty:
            merged = pd.merge(product_recipes, ingredients_df, 
                            left_on='Ingredient_ID', right_on='Ingredient_ID', 
                            how='left')
            
            cols_to_return = ['Ingredient_ID', 'Ingredient_Name', 'Quantity_Required', 'Cost_Per_Unit']
            
            if 'Unit_x' in merged.columns and 'Unit_y' in merged.columns:
                merged['Unit'] = merged['Unit_x'].fillna(merged['Unit_y'])
                cols_to_return.append('Unit')
            elif 'Unit' in merged.columns:
                cols_to_return.append('Unit')
            elif 'Unit_y' in merged.columns:
                merged['Unit'] = merged['Unit_y']
                cols_to_return.append('Unit')

            if 'Prep_Notes' in merged.columns:
                cols_to_return.append('Prep_Notes')
                
            return merged[cols_to_return]
        else:
            return product_recipes
    
    def save_recipe(self, product_id, recipe_items, username="System"):
        try:
            recipes_df = self.read_tab('Recipes')
            
            if not recipes_df.empty:
                recipes_df = recipes_df[recipes_df['Product_ID'] != product_id]
            
            new_records = []
            for idx, item in enumerate(recipe_items):
                new_records.append({
                    'Recipe_ID': f"{product_id}-REC{idx+1:03d}",
                    'Product_ID': product_id,
                    'Ingredient_ID': item['ingredient_id'],
                    'Quantity_Required': item['quantity'],
                    'Unit': item.get('unit', ''),
                    'Prep_Notes': item.get('prep_note', '')
                })
            
            new_df = pd.DataFrame(new_records)
            recipes_df = pd.concat([recipes_df, new_df], ignore_index=True)
            
            success = self.save_tab('Recipes', recipes_df)
            
            if success:
                self.log_user_action(
                    username=username,
                    action_type="SAVE_RECIPE",
                    module="Recipes",
                    details=f"Saved recipe specification matrix for Product {product_id} ({len(recipe_items)} line components)"
                )
            
            return success
        except Exception as e:
            return False

    def delete_recipe(self, product_id, username="System"):
        try:
            recipes_df = self.read_tab('Recipes')
            if not recipes_df.empty:
                recipes_df = recipes_df[recipes_df['Product_ID'] != product_id]
                success = self.save_tab('Recipes', recipes_df)
                
                self.log_user_action(
                    username=username,
                    action_type="DELETE_RECIPE",
                    module="Recipes",
                    details=f"Deleted recipe matrix for Product {product_id}"
                )
                
                return success
            return True
        except Exception as e:
            return False
    
    def calculate_product_cost(self, product_id):
        recipe_items = self.get_product_recipes(product_id)
        
        if recipe_items.empty:
            return 0.0
        
        total_cost = 0.0
        for _, item in recipe_items.iterrows():
            unit_cost = _safe_float(item.get('Cost_Per_Unit'), 0.0)
            req_qty = _safe_float(item.get('Quantity_Required'), 0.0)
            total_cost += (unit_cost * req_qty)
        
        return total_cost
    
    def update_all_product_costs(self):
        try:
            products_df = self.read_tab('Products')
            ingredients_df = self.read_tab('Ingredients')
            prep_recipes_df = self.read_tab('Prep_Recipes')

            if products_df.empty:
                return products_df
            
            # 1. Multi-pass Kitchen Prep Costing (handles nested prep like Poolish -> Pizza Dough & kills NaN poison)
            if not prep_recipes_df.empty and not ingredients_df.empty:
                ingredients_df['Ingredient_ID'] = ingredients_df['Ingredient_ID'].astype(str)
                ingredients_df['Cost_Per_Unit'] = pd.to_numeric(ingredients_df['Cost_Per_Unit'], errors='coerce').fillna(0.0)

                cost_map = {
                    str(row['Ingredient_ID']): _safe_float(row['Cost_Per_Unit'], 0.0)
                    for _, row in ingredients_df.iterrows()
                }
                prepped_indices = ingredients_df[
                    ingredients_df['Ingredient_Type'].astype(str).str.upper() == 'PREPPED'
                ].index.tolist()

                for _pass in range(4):
                    for idx in prepped_indices:
                        ing_id = str(ingredients_df.at[idx, 'Ingredient_ID'])
                        formulas = prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'].astype(str) == ing_id]
                        if formulas.empty:
                            continue

                        batch_yield = 1.0
                        if 'Batch_Yield' in formulas.columns:
                            y_val = _safe_float(formulas['Batch_Yield'].iloc[0], 1.0)
                            if y_val > 0:
                                batch_yield = y_val

                        computed_prep_cost = 0.0
                        for _, form_row in formulas.iterrows():
                            raw_id = str(form_row['Raw_Ingredient_ID'])
                            req_qty = _safe_float(form_row['Quantity_Required'], 0.0)
                            raw_unit_cost = cost_map.get(raw_id, 0.0)
                            computed_prep_cost += (req_qty * raw_unit_cost)

                        amortized = computed_prep_cost / batch_yield
                        ingredients_df.at[idx, 'Cost_Per_Unit'] = amortized
                        cost_map[ing_id] = amortized
                
                self.save_tab('Ingredients', ingredients_df)
            
            # 2. NaN-safe Product BOM Cost Calculation
            costs = []
            for _, product in products_df.iterrows():
                product_id = product['Product_ID']
                cost = self.calculate_product_cost(product_id)
                costs.append(_safe_float(cost, 0.0))
            
            products_df['Cost_Price'] = costs
            
            if 'Selling_Price' in products_df.columns:
                products_df['Selling_Price'] = pd.to_numeric(products_df['Selling_Price'], errors='coerce').fillna(0.0)
                products_df['Cost_Price'] = pd.to_numeric(products_df['Cost_Price'], errors='coerce').fillna(0.0)
                
                products_df['Profit_Margin'] = products_df['Selling_Price'] - products_df['Cost_Price']
                
                products_df['Margin_Percentage'] = 0.0
                valid_sp = products_df['Selling_Price'] > 0
                products_df.loc[valid_sp, 'Margin_Percentage'] = (
                    products_df.loc[valid_sp, 'Profit_Margin'] / products_df.loc[valid_sp, 'Selling_Price'] * 100
                ).round(2)
            
            self.save_tab('Products', products_df)
            return products_df
        except Exception as e:
            print(f"Error updating product costs: {e}")
            return pd.DataFrame()
    
    def update_inventory_from_sale(self, product_id, quantity_sold, username="System"):
        try:
            recipe_items = self.get_product_recipes(product_id)
            
            if recipe_items.empty:
                return False, f"No recipe found for product {product_id}"
            
            inventory_df = self.read_tab('Ingredients')
            if inventory_df.empty:
                return False, "No ingredients in inventory"
            
            deductions = []
            insufficient_stock = []
            
            for _, recipe_item in recipe_items.iterrows():
                ingredient_id = recipe_item['Ingredient_ID']
                quantity_needed = _safe_float(recipe_item['Quantity_Required'], 0.0)
                total_needed = quantity_needed * _safe_float(quantity_sold, 0.0)
                
                ingredient_idx = inventory_df[inventory_df['Ingredient_ID'] == ingredient_id].index
                
                if len(ingredient_idx) == 0:
                    insufficient_stock.append(f"{recipe_item.get('Ingredient_Name', ingredient_id)}: not in inventory")
                    continue
                
                idx = ingredient_idx[0]
                current_stock = _safe_float(inventory_df.at[idx, 'Current_Stock'], 0.0)
                
                if current_stock < total_needed:
                    insufficient_stock.append(
                        f"{recipe_item.get('Ingredient_Name', ingredient_id)}: "
                        f"need {total_needed}, have {current_stock}"
                    )
                else:
                    deductions.append({
                        'ingredient_id': ingredient_id,
                        'ingredient_name': recipe_item.get('Ingredient_Name', ingredient_id),
                        'deduction': total_needed,
                        'old_stock': current_stock,
                        'new_stock': current_stock - total_needed,
                        'index': idx
                    })
            
            if insufficient_stock:
                return False, f"Insufficient stock:\n" + "\n".join(insufficient_stock)
            
            for deduction in deductions:
                idx = deduction['index']
                inventory_df.at[idx, 'Current_Stock'] = deduction['new_stock']
            
            self.save_tab('Ingredients', inventory_df)
            
            self.log_inventory_change(
                product_id=product_id,
                quantity_sold=quantity_sold,
                deductions=deductions
            )
            
            ingredient_names = [d['ingredient_name'] for d in deductions]
            return True, f"Deducted from: {', '.join(ingredient_names)}"
            
        except Exception as e:
            return False, f"Error updating inventory: {str(e)}"
    
    def delete_ingredient(self, ingredient_id, username="System"):
        try:
            ingredients_df = self.read_tab('Ingredients')
            
            ingredient_idx = ingredients_df[ingredients_df['Ingredient_ID'] == ingredient_id].index
            
            if len(ingredient_idx) == 0:
                return False, f"Ingredient {ingredient_id} not found"
            
            idx = ingredient_idx[0]
            ing_name = ingredients_df.at[idx, 'Ingredient_Name']
            
            recipes_df = self.read_tab('Recipes')
            prep_recipes_df = self.read_tab('Prep_Recipes')
            
            if not recipes_df.empty and not recipes_df[recipes_df['Ingredient_ID'] == ingredient_id].empty:
                return False, f"Cannot archive! This ingredient is linked inside active product formulas."
            if not prep_recipes_df.empty and (not prep_recipes_df[prep_recipes_df['Raw_Ingredient_ID'] == ingredient_id].empty or not prep_recipes_df[prep_recipes_df['Prepped_Ingredient_ID'] == ingredient_id].empty):
                return False, "Cannot archive! This ingredient is linked inside active sub-recipe portion templates."
            
            ingredients_df.at[idx, 'Active'] = 'No'
            
            self.save_tab('Ingredients', ingredients_df)
            
            self.log_user_action(
                username=username,
                action_type="ARCHIVE_INGREDIENT",
                module="Ingredients",
                details=f"Archived ingredient {ing_name} ({ingredient_id}) to preserve historical logs."
            )
            
            return True, f"Ingredient {ingredient_id} archived successfully"
            
        except Exception as e:
            return False, f"Error archiving ingredient: {str(e)}"

    def log_inventory_change(self, product_id, quantity_sold, deductions):
        try:
            logs_df = self.read_tab('Inventory_Log')
            
            for deduction in deductions:
                new_log = {
                    'Log_ID': f"LOG{len(logs_df) + 1:06d}",
                    'Ingredient_ID': deduction['ingredient_id'],
                    'Change_Type': 'SALE_DEDUCTION',
                    'Quantity': -deduction['deduction'],
                    'Date': datetime.now().strftime("%Y-%m-%d"),
                    'Notes': f"Product {product_id} x{quantity_sold}"
                }
                logs_df = pd.concat([logs_df, pd.DataFrame([new_log])], ignore_index=True)
            
            self.save_tab('Inventory_Log', logs_df)
            
        except Exception as e:
            pass
    
    def add_inventory_stock(self, ingredient_id, quantity_to_add, notes="", username="System"):
        try:
            inventory_df = self.read_tab('Ingredients')
            
            if inventory_df.empty:
                return False, "No ingredients found"
            
            ingredient_idx = inventory_df[inventory_df['Ingredient_ID'] == ingredient_id].index
            
            if len(ingredient_idx) == 0:
                return False, f"Ingredient {ingredient_id} not found"
            
            idx = ingredient_idx[0]
            old_stock = _safe_float(inventory_df.at[idx, 'Current_Stock'], 0.0)
            new_stock = old_stock + quantity_to_add
            
            inventory_df.at[idx, 'Current_Stock'] = new_stock
            self.save_tab('Ingredients', inventory_df)
            
            logs_df = self.read_tab('Inventory_Log')
            new_log = {
                'Log_ID': f"LOG{len(logs_df) + 1:06d}",
                'Ingredient_ID': ingredient_id,
                'Change_Type': 'STOCK_ADD',
                'Quantity': quantity_to_add,
                'Date': datetime.now().strftime("%Y-%m-%d"),
                'Notes': notes or f"Manual stock addition"
            }
            logs_df = pd.concat([logs_df, pd.DataFrame([new_log])], ignore_index=True)
            self.save_tab('Inventory_Log', logs_df)
            
            ingredient_name = inventory_df.at[idx, 'Ingredient_Name']
            
            self.log_user_action(
                username=username,
                action_type="ADD_STOCK",
                module="Ingredients",
                details=f"Injected +{quantity_to_add} stock to {ingredient_name} ({ingredient_id}). Old: {old_stock:.2f}, New: {new_stock:.2f}"
            )
            
            return True, f"Added {quantity_to_add} to {ingredient_name}. New stock: {new_stock}"
            
        except Exception as e:
            return False, f"Error adding stock: {str(e)}"
    
    def get_inventory_status(self):
        inventory_df = self.read_tab('Ingredients')
        
        if inventory_df.empty:
            return pd.DataFrame()
        
        inventory_df = inventory_df.copy()
        
        if 'Brand' not in inventory_df.columns:
            inventory_df['Brand'] = ''
        if 'Min_Stock' not in inventory_df.columns:
            inventory_df['Min_Stock'] = 0.0
        if 'Pack_Size' not in inventory_df.columns:
            inventory_df['Pack_Size'] = 1.0
        if 'Purchase_Unit' not in inventory_df.columns:
            inventory_df['Purchase_Unit'] = inventory_df.get('Unit', 'pack')
        if 'Purchase_Cost' not in inventory_df.columns:
            inventory_df['Purchase_Cost'] = 0.0

        inventory_df['Brand'] = inventory_df['Brand'].apply(_clean_brand)
        inventory_df['Display_Name'] = [
            format_ingredient_display_name(n, b)
            for n, b in zip(inventory_df.get('Ingredient_Name', ''), inventory_df['Brand'])
        ]
            
        inventory_df['Current_Stock'] = pd.to_numeric(inventory_df['Current_Stock'], errors='coerce').fillna(0.0)
        inventory_df['Min_Stock'] = pd.to_numeric(inventory_df['Min_Stock'], errors='coerce').fillna(0.0)
        inventory_df['Pack_Size'] = pd.to_numeric(inventory_df['Pack_Size'], errors='coerce').fillna(1.0)
        inventory_df['Purchase_Cost'] = pd.to_numeric(inventory_df['Purchase_Cost'], errors='coerce').fillna(0.0)
        
        inventory_df['Status'] = 'Normal'
        inventory_df['Days_Remaining'] = None
        
        low_stock_mask = inventory_df['Current_Stock'] <= inventory_df['Min_Stock']
        inventory_df.loc[low_stock_mask, 'Status'] = 'Low Stock'
        
        critical_mask = inventory_df['Current_Stock'] <= (inventory_df['Min_Stock'] * 0.5)
        inventory_df.loc[critical_mask, 'Status'] = 'Critical'
        
        return inventory_df
    
    def get_inventory_logs(self, days_back=30):
        logs_df = self.read_tab('Inventory_Log')
        
        if logs_df.empty:
            return pd.DataFrame()
        
        if 'Date' in logs_df.columns:
            try:
                logs_df['Date'] = pd.to_datetime(logs_df['Date'])
                cutoff_date = datetime.now() - timedelta(days=days_back)
                recent_logs = logs_df[logs_df['Date'] >= cutoff_date].copy()
                recent_logs = recent_logs.sort_values('Date', ascending=False)
                return recent_logs
            except:
                return logs_df.tail(100)
        
        return logs_df.tail(100)
    
    def add_product(self, product_data, username="System"):
        try:
            required_fields = ['Product_ID', 'Product_Name', 'Selling_Price', 'Active']
            for field in required_fields:
                if field not in product_data:
                    return False, f"Missing required field: {field}"
            
            products_df = self.read_tab('Products')
            
            if 'Product_ID' in products_df.columns:
                if product_data['Product_ID'] in products_df['Product_ID'].values:
                    return False, f"Product ID {product_data['Product_ID']} already exists"
            else:
                products_df['Product_ID'] = ''
            
            required_columns = ['Product_ID', 'Product_Name', 'Parent_Item', 'Variant_Name', 'Category', 'Selling_Price', 'Active', 
                               'Cost_Price', 'Profit_Margin', 'Margin_Percentage']
            
            for col in required_columns:
                if col not in products_df.columns:
                    products_df[col] = None
            
            new_product_row = {}
            for col in products_df.columns:
                if col in product_data:
                    new_product_row[col] = product_data[col]
                elif col == 'Cost_Price':
                    new_product_row[col] = 0.0
                elif col == 'Profit_Margin':
                    selling_price = _safe_float(product_data.get('Selling_Price'), 0.0)
                    cost_price = _safe_float(product_data.get('Cost_Price'), 0.0)
                    new_product_row[col] = selling_price - cost_price
                elif col == 'Margin_Percentage':
                    selling_price = _safe_float(product_data.get('Selling_Price'), 0.0)
                    cost_price = _safe_float(product_data.get('Cost_Price'), 0.0)
                    if selling_price > 0:
                        new_product_row[col] = ((selling_price - cost_price) / selling_price * 100)
                    else:
                        new_product_row[col] = 0.0
                else:
                    new_product_row[col] = None
            
            new_product_df = pd.DataFrame([new_product_row])
            products_df = pd.concat([products_df, new_product_df], ignore_index=True)
            
            success = self.save_tab('Products', products_df)
            
            if success:
                self.update_all_product_costs()
                
                self.log_user_action(
                    username=username,
                    action_type="ADD_PRODUCT",
                    module="Products",
                    details=f"Created new product variant {product_data['Product_Name']} ({product_data['Product_ID']}) set at Selling Price PHP {product_data['Selling_Price']:.2f}"
                )
                
                return True, f"Product '{product_data['Product_Name']}' added successfully"
            else:
                return False, "Failed to save product to database"
            
        except Exception as e:
            return False, f"Error adding product: {str(e)}"
    
    def update_product(self, product_id, updated_data, username="System"):
        try:
            products_df = self.read_tab('Products')
            
            product_idx = products_df[products_df['Product_ID'] == product_id].index
            
            if len(product_idx) == 0:
                return False, f"Product {product_id} not found"
            
            idx = product_idx[0]
            old_name = products_df.at[idx, 'Product_Name']
            
            changes = []
            for key, value in updated_data.items():
                if key in products_df.columns:
                    old_val = products_df.at[idx, key]
                    if str(old_val) != str(value):
                        changes.append(f"{key}: '{old_val}' -> '{value}'")
                    products_df.at[idx, key] = value
            
            self.save_tab('Products', products_df)
            
            if changes:
                self.log_user_action(
                    username=username,
                    action_type="EDIT_PRODUCT",
                    module="Products",
                    details=f"Updated product {old_name} ({product_id}): {', '.join(changes)}"
                )
                
            return True, f"Product {product_id} updated successfully"
            
        except Exception as e:
            return False, f"Error updating product: {str(e)}"
    
    def delete_product(self, product_id, username="System"):
        """
        Commercial Hybrid Deletion:
        1. If product has 0 historical sales -> Hard delete (purged from Products & Recipes)
        2. If product has historical sales -> Soft delete (archived with Active='No' to protect P&L)
        """
        try:
            products_df = self.read_tab('Products')
            sales_df = self.read_tab('Sales')
            
            product_idx = products_df[products_df['Product_ID'] == product_id].index
            if len(product_idx) == 0:
                return False, f"Product {product_id} not found."
            
            idx = product_idx[0]
            product_name = str(products_df.at[idx, 'Product_Name'])
            
            has_sales = False
            if not sales_df.empty and 'Product_ID' in sales_df.columns:
                has_sales = (sales_df['Product_ID'].astype(str) == str(product_id)).any()
            
            if not has_sales:
                products_df = products_df[products_df['Product_ID'] != product_id]
                self.save_tab('Products', products_df)
                
                recipes_df = self.read_tab('Recipes')
                if not recipes_df.empty and 'Product_ID' in recipes_df.columns:
                    recipes_df = recipes_df[recipes_df['Product_ID'] != product_id]
                    self.save_tab('Recipes', recipes_df)
                
                self.log_user_action(
                    username=username,
                    action_type="PERMANENT_DELETE_PRODUCT",
                    module="Products",
                    details=f"Permanently purged test product {product_name} ({product_id}) and recipe formulas (0 historical sales)."
                )
                return True, f"Product '{product_name}' had zero sales history and was permanently removed from the database."
            else:
                products_df.at[idx, 'Active'] = 'No'
                self.save_tab('Products', products_df)
                
                self.log_user_action(
                    username=username,
                    action_type="ARCHIVE_PRODUCT",
                    module="Products",
                    details=f"Archived product {product_name} ({product_id}) to safeguard historical sales ledgers."
                )
                return True, f"Product '{product_name}' has recorded sales transactions. It has been moved to Inactive/Archived to preserve financial audit reports."
                
        except Exception as e:
            return False, f"Error deleting product: {str(e)}"

    def reactivate_product(self, product_id, username="System"):
        """Restores an archived/inactive product back to active menu status"""
        try:
            products_df = self.read_tab('Products')
            product_idx = products_df[products_df['Product_ID'] == product_id].index
            if len(product_idx) == 0:
                return False, f"Product {product_id} not found."
            
            idx = product_idx[0]
            product_name = str(products_df.at[idx, 'Product_Name'])
            
            products_df.at[idx, 'Active'] = 'Yes'
            self.save_tab('Products', products_df)
            
            self.log_user_action(
                username=username,
                action_type="REACTIVATE_PRODUCT",
                module="Products",
                details=f"Reactivated product {product_name} ({product_id}) back to active menu status."
            )
            return True, f"Product '{product_name}' restored to active menu."
        except Exception as e:
            return False, f"Error reactivating product: {str(e)}"
    
    def add_ingredient(self, ingredient_data, username="System"):
        try:
            ingredients_df = self.read_tab('Ingredients')

            if 'Brand' not in ingredients_df.columns:
                ingredients_df['Brand'] = ''
            
            ingredient_data['Brand'] = _clean_brand(ingredient_data.get('Brand', ''))
            ingredient_data['Ingredient_Name'] = _clean_brand(ingredient_data.get('Ingredient_Name', ''))

            if 'Ingredient_Type' not in ingredient_data:
                ingredient_data['Ingredient_Type'] = 'RAW'
            if 'Purchase_Unit' not in ingredient_data or not ingredient_data['Purchase_Unit']:
                ingredient_data['Purchase_Unit'] = ingredient_data.get('Unit', 'pack')
            if 'Pack_Size' not in ingredient_data or not ingredient_data['Pack_Size']:
                ingredient_data['Pack_Size'] = 1.0
            if 'Purchase_Cost' not in ingredient_data or not ingredient_data['Purchase_Cost']:
                ingredient_data['Purchase_Cost'] = 0.0

            pack_size = _safe_float(ingredient_data['Pack_Size'], 1.0)
            if pack_size <= 0:
                pack_size = 1.0
                ingredient_data['Pack_Size'] = 1.0
                
            purchase_cost = _safe_float(ingredient_data.get('Purchase_Cost'), 0.0)
            cost_per_unit = _safe_float(ingredient_data.get('Cost_Per_Unit'), 0.0)
            
            if purchase_cost > 0 and cost_per_unit == 0:
                ingredient_data['Cost_Per_Unit'] = purchase_cost / pack_size
            elif cost_per_unit > 0 and purchase_cost == 0:
                ingredient_data['Purchase_Cost'] = cost_per_unit * pack_size
            
            if ingredient_data['Ingredient_ID'] in ingredients_df['Ingredient_ID'].values:
                return False, f"Ingredient ID {ingredient_data['Ingredient_ID']} already exists"
            
            display_name = format_ingredient_display_name(
                ingredient_data['Ingredient_Name'],
                ingredient_data['Brand']
            )

            if 'Ingredient_Name' in ingredients_df.columns and not ingredients_df.empty:
                new_key = (
                    ingredient_data['Ingredient_Name'].lower().strip(),
                    ingredient_data['Brand'].lower().strip()
                )
                existing_keys = {
                    (_clean_brand(n).lower(), _clean_brand(b).lower())
                    for n, b in zip(ingredients_df['Ingredient_Name'], ingredients_df['Brand'])
                }
                if new_key in existing_keys:
                    return False, f"An ingredient named '{display_name}' is already registered."
            
            new_ingredient_df = pd.DataFrame([ingredient_data])
            ingredients_df = pd.concat([ingredients_df, new_ingredient_df], ignore_index=True)
            
            self.save_tab('Ingredients', ingredients_df)
            
            log_desc = f"Registered new ingredient {display_name} ({ingredient_data['Ingredient_ID']}) [{ingredient_data.get('Ingredient_Type', 'RAW')}] Cost: PHP {ingredient_data.get('Cost_Per_Unit', 0):.4f}/{ingredient_data.get('Unit', 'pcs')}"
            if pack_size > 1.0:
                log_desc += f" (Pack: 1 {ingredient_data.get('Purchase_Unit', 'pack')} = {pack_size:g} {ingredient_data.get('Unit', 'pcs')} @ PHP {ingredient_data.get('Purchase_Cost', 0):.2f})"
                
            self.log_user_action(
                username=username,
                action_type="ADD_INGREDIENT",
                module="Ingredients",
                details=log_desc
            )
            
            return True, f"Ingredient '{display_name}' added successfully"
            
        except Exception as e:
            return False, f"Error adding ingredient: {str(e)}"
    
    def update_ingredient(self, ingredient_id, updated_data, username="System"):
        try:
            ingredients_df = self.read_tab('Ingredients')
            if 'Brand' not in ingredients_df.columns:
                ingredients_df['Brand'] = ''
            
            ingredient_idx = ingredients_df[ingredients_df['Ingredient_ID'] == ingredient_id].index
            
            if len(ingredient_idx) == 0:
                return False, f"Ingredient {ingredient_id} not found"
            
            idx = ingredient_idx[0]
            ing_name = _clean_brand(ingredients_df.at[idx, 'Ingredient_Name'])
            ing_brand = _clean_brand(ingredients_df.at[idx, 'Brand'])

            if 'Ingredient_Name' in updated_data:
                updated_data['Ingredient_Name'] = _clean_brand(updated_data['Ingredient_Name'])
            if 'Brand' in updated_data:
                updated_data['Brand'] = _clean_brand(updated_data['Brand'])
            
            if ('Ingredient_Name' in updated_data or 'Brand' in updated_data) and not ingredients_df.empty:
                target_name = updated_data.get('Ingredient_Name', ing_name)
                target_brand = updated_data.get('Brand', ing_brand)
                target_key = (target_name.lower().strip(), target_brand.lower().strip())
                other_rows = ingredients_df[ingredients_df['Ingredient_ID'] != ingredient_id]
                if 'Ingredient_Name' in other_rows.columns:
                    existing_other_keys = {
                        (_clean_brand(n).lower(), _clean_brand(b).lower())
                        for n, b in zip(other_rows['Ingredient_Name'], other_rows['Brand'])
                    }
                    if target_key in existing_other_keys:
                        dup_display = format_ingredient_display_name(target_name, target_brand)
                        return False, f"Cannot update! Another ingredient named '{dup_display}' already exists."
            
            changes = []
            for key, value in updated_data.items():
                if key in ingredients_df.columns:
                    old_val = ingredients_df.at[idx, key]
                    if str(old_val) != str(value):
                        changes.append(f"{key}: '{old_val}' -> '{value}'")
                    ingredients_df.at[idx, key] = value
            
            self.save_tab('Ingredients', ingredients_df)
            
            if changes:
                display_old = format_ingredient_display_name(ing_name, ing_brand)
                self.log_user_action(
                    username=username,
                    action_type="EDIT_INGREDIENT",
                    module="Ingredients",
                    details=f"Updated ingredient {display_old} ({ingredient_id}): {', '.join(changes)}"
                )
                
            return True, f"Ingredient {ingredient_id} updated successfully"
            
        except Exception as e:
            return False, f"Error updating ingredient: {str(e)}"
    
    def generate_product_id(self):
        products_df = self.read_tab('Products')
        
        if products_df.empty:
            return "PROD001"
        
        product_ids = products_df['Product_ID'].dropna()
        prod_numbers = []
        
        for pid in product_ids:
            if isinstance(pid, str) and pid.startswith('PROD'):
                try:
                    num = int(pid[4:])
                    prod_numbers.append(num)
                except:
                    pass
        
        next_num = max(prod_numbers) + 1 if prod_numbers else 1
        return f"PROD{next_num:03d}"
    
    def generate_ingredient_id(self):
        ingredients_df = self.read_tab('Ingredients')
        
        if ingredients_df.empty:
            return "ING001"
        
        ingredient_ids = ingredients_df['Ingredient_ID'].dropna()
        ing_numbers = []
        
        for iid in ingredient_ids:
            if isinstance(iid, str) and iid.startswith('ING'):
                try:
                    num = int(iid[3:])
                    ing_numbers.append(num)
                except:
                    pass
        
        next_num = max(ing_numbers) + 1 if ing_numbers else 1
        return f"ING{next_num:03d}"
    
    def add_ingredient_stock(self, ingredient_id, amount, notes, username):
        try:
            ingredients_df = self.read_tab('Ingredients')
            if 'Ingredient_ID' not in ingredients_df.columns:
                return False, "Ingredients table not found"
            
            idx = ingredients_df[ingredients_df['Ingredient_ID'] == ingredient_id].index
            if len(idx) == 0:
                return False, f"Ingredient {ingredient_id} not found"
            
            idx = idx[0]
            current_stock = _safe_float(inventory_df.at[idx, 'Current_Stock'], 0.0) if False else _safe_float(ingredients_df.at[idx, 'Current_Stock'], 0.0)
            ingredients_df.at[idx, 'Current_Stock'] = current_stock + amount
            self.save_tab('Ingredients', ingredients_df)
            
            logs_df = self.read_tab('Inventory_Log')
            new_log = {
                'Log_ID': f"LOG{len(logs_df) + 1:06d}",
                'Ingredient_ID': ingredient_id,
                'Change_Type': 'ADD_STOCK',
                'Quantity': amount,
                'Date': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'Notes': f"{notes} | Added by: {username}"
            }
            logs_df = pd.concat([logs_df, pd.DataFrame([new_log])], ignore_index=True)
            self.save_tab('Inventory_Log', logs_df)
            
            ingredient_name = ingredients_df.at[idx, 'Ingredient_Name']
            
            self.log_user_action(
                username=username,
                action_type="ADD_STOCK",
                module="Ingredients",
                details=f"Injected +{amount} stock to {ingredient_name} ({ingredient_id}) [Note: {notes}]"
            )
            
            return True, f"Successfully added {amount} to {ingredient_id}"
        except Exception as e:
            return False, str(e)