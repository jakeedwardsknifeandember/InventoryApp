# routes/consultancy.py - Isolated Partner HQ Layer (Master Recipe Dashboard with Parent/Variant Grouping, Live Search/Sort Data, Parent+Variants Cloning, Grouped Print Matrix, Master Pantry, Master Categories, 4-File Excel Sync, PH VAT Suggester & Batch Scaler)
from flask import Blueprint, request, redirect, session, render_template, jsonify, send_file
from werkzeug.security import generate_password_hash, check_password_hash
from modules.database import InventoryDB
from routes.admin import get_users_db_connection
from routes.settings import build_styled_excel_buffer, ensure_prep_notes_columns, ensure_recipe_guides_table
from urllib.parse import quote
from datetime import datetime
import pandas as pd
import sqlite3
import json
import os
import io
import re
import math

consultancy_bp = Blueprint('consultancy', __name__, url_prefix='/consultancy')

CONSULTANCY_DB_PATH = "data/consultancy_hq.db"

DEFAULT_RECIPE_CATEGORIES = [
    'Espresso Based',
    'Milk Based',
    'Matcha',
    'Blended',
    'Refresher',
    'Signature Favorites',
    'Pastries & Bakery',
    'All Day Breakfast',
    'Pasta',
    'Pizza',
    'Smash Burgers',
    'Starters',
    'Sharing Favorites',
    'Steak',
    'Sauces, Syrups & Preps',
    'General'
]

DEFAULT_PANTRY_CATEGORIES = [
    'Dairy',
    'Non Dairy',
    'Dry',
    'Fresh',
    'Liquid',
    'Liquor',
    'Powder',
    'Syrup',
    'Sauce',
    'Garnish',
    'Breads',
    'Pasta',
    'Raw / Frozen',
    'Prep',
    'Packaging',
    'General'
]

DEFAULT_UNITS = ['g', 'ml', 'pcs', 'oz', 'shot', 'tbsp', 'tsp', 'kg', 'L']

# ==============================================================================
# PARTNER HQ ROLE-BASED ACCESS CONTROL (RBAC) PRESETS & PERMISSION KEYS
# ==============================================================================
PARTNER_PERMISSION_DEFS = [
    ('recipes', 'Master Recipes, Pantry & Client Cloning'),
    ('proposals', 'Proposals & Contracts'),
    ('funds', 'Partner Fund Tracker'),
    ('checklists', 'Project Checklists'),
    ('calendar', 'Shared Calendar'),
    ('clients_view', 'Client Stores & 1-Click Store Access'),
    ('clients_manage', 'Provision/Edit Client Stores & /admin Logins'),
    ('clients_delete', 'Purge Client Databases (Destructive)'),
    ('manage_partners', 'Partner Accounts, Roles & HQ Backup/Restore'),
]
ALL_PERM_KEYS = [k for k, _ in PARTNER_PERMISSION_DEFS]

ROLE_TIER_PRESETS = {
    'SUPER_ADMIN': {
        'label': 'Super Admin',
        'description': 'Full command over all Consultancy HQ modules, Client Stores, /admin support logins, backups, and Partner RBAC.',
        'perms': {k: True for k in ALL_PERM_KEYS},
    },
    'MANAGING_PARTNER': {
        'label': 'Managing Partner',
        'description': 'Full consultancy operations (Recipes, Proposals, Funds, Checklists, Calendar) + 1-click client store access.',
        'perms': {
            'recipes': True,
            'proposals': True,
            'funds': True,
            'checklists': True,
            'calendar': True,
            'clients_view': True,
            'clients_manage': False,
            'clients_delete': False,
            'manage_partners': False,
        },
    },
    'CONSULTANT_TRAINER': {
        'label': 'Consultant / Trainer',
        'description': 'Field operations only: Master Recipes, Project Checklists, and Shared Calendar. Finance, Proposals & SaaS Admin hidden.',
        'perms': {
            'recipes': True,
            'proposals': False,
            'funds': False,
            'checklists': True,
            'calendar': True,
            'clients_view': False,
            'clients_manage': False,
            'clients_delete': False,
            'manage_partners': False,
        },
    },
}


def _resolve_partner_permissions(role_tier, raw_perms_json):
    """Normalizes role_tier and merges saved custom permission toggles cleanly."""
    tier = _clean_text(role_tier, 'MANAGING_PARTNER').upper()
    if tier not in ROLE_TIER_PRESETS:
        tier = 'MANAGING_PARTNER'
    base = dict(ROLE_TIER_PRESETS[tier]['perms'])
    if tier == 'SUPER_ADMIN':
        return tier, {k: True for k in ALL_PERM_KEYS}
    try:
        parsed = json.loads(raw_perms_json or '{}')
        if isinstance(parsed, dict) and parsed:
            for k in ALL_PERM_KEYS:
                if k in parsed:
                    base[k] = bool(parsed[k])
    except Exception:
        pass
    return tier, base


def _partner_has_perm(partner, perm_key):
    """Checks whether an active partner dict holds a given RBAC permission."""
    if not partner:
        return False
    if partner.get('is_super_admin'):
        return True
    perms = partner.get('permissions') or {}
    return bool(perms.get(perm_key, False))


# ==============================================================================
# DEFENSIVE HELPERS
# ==============================================================================
def _clean_text(val, default=''):
    """Normalizes whitespace, smart quotes, and stringified nulls ('nan', 'None')."""
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
    except Exception:
        pass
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
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
    except Exception:
        pass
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


def _normalize_unit(unit_val, default='g'):
    """Normalizes common unit casing (e.g., mL -> ml, G -> g, PCS -> pcs) to align with store exports."""
    u = _clean_text(unit_val, default)
    if not u:
        return default
    low = u.lower()
    mapping = {
        'ml': 'ml',
        'l': 'L',
        'g': 'g',
        'kg': 'kg',
        'pcs': 'pcs',
        'pc': 'pcs',
        'oz': 'oz',
        'shot': 'shot',
        'tbsp': 'tbsp',
        'tsp': 'tsp',
    }
    return mapping.get(low, u)


def _convert_input_to_base_qty(qty_val, selected_unit, base_unit):
    """Matches routes/recipes.py base-unit conversion when saving into client store Recipes/Prep_Recipes."""
    sel_u = _clean_text(selected_unit, '').lower()
    base_u = _clean_text(base_unit, '').lower()
    if (base_u == 'kg' and sel_u == 'g') or (base_u == 'l' and sel_u == 'ml'):
        return qty_val / 1000.0
    elif (base_u == 'g' and sel_u == 'kg') or (base_u == 'ml' and sel_u == 'l'):
        return qty_val * 1000.0
    return qty_val


def _convert_base_to_display_qty(stored_qty, recipe_unit, base_unit):
    """Converts stored client base-unit quantity back into display recipe unit when pulling from a client store."""
    rec_u = _clean_text(recipe_unit, '').lower()
    base_u = _clean_text(base_unit, '').lower()
    if (base_u == 'kg' and rec_u == 'g') or (base_u == 'l' and rec_u == 'ml'):
        return stored_qty * 1000.0
    elif (base_u == 'g' and rec_u == 'kg') or (base_u == 'ml' and rec_u == 'l'):
        return stored_qty / 1000.0
    return stored_qty


def _format_product_display_name(recipe_name, variant_name):
    """Formats client-store Product_Name cleanly without double-parenthesizing or appending (Regular)."""
    r_name = _clean_text(recipe_name, '')
    v_name = _clean_text(variant_name, '')
    if not v_name or v_name.lower() == 'regular':
        return r_name
    suffix = f"({v_name})"
    if r_name.lower().endswith(suffix.lower()):
        return r_name
    return f"{r_name} ({v_name})"


def _is_packaging_line(line_dict, pantry_cat_by_id=None, pantry_cat_by_name=None):
    """Detects whether an ingredient line belongs to Packaging (for Hide Packaging print toggle)."""
    cat = _clean_text(line_dict.get('Ingredient_Category'), '').lower()
    if cat == 'packaging':
        return True
    if pantry_cat_by_id:
        mid = _clean_text(line_dict.get('Master_Ing_ID'), '')
        if mid and _clean_text(pantry_cat_by_id.get(mid), '').lower() == 'packaging':
            return True
    if pantry_cat_by_name:
        nm = _clean_text(line_dict.get('Ingredient_Name'), '').lower()
        if nm and _clean_text(pantry_cat_by_name.get(nm), '').lower() == 'packaging':
            return True
    return False


def _table_info_map(cursor, table_name):
    """Returns dict of {col_name: col_type_upper} for an existing SQLite table."""
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {row[1]: str(row[2] or '').upper() for row in cursor.fetchall()}


def _next_seq_id(cursor, table_name, id_col, prefix, pad=4):
    """Generates collision-free sequential IDs using MAX numeric suffix."""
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


def _hq_redir(path, msg=None, error=None, alert_type='success', extra_params=None):
    params = []
    if extra_params:
        for k, v in extra_params.items():
            if v is not None and str(v) != '':
                params.append(f"{quote(str(k))}={quote(str(v))}")
    if msg:
        params.append(f"msg={quote(str(msg))}")
        params.append(f"alert_type={quote(str(alert_type))}")
    if error:
        params.append(f"error={quote(str(error))}")
    qs = f"?{'&'.join(params)}" if params else ""
    return redirect(f"{path}{qs}")


def _compute_suggested_price(total_cost, target_fc_pct, vat_mode='VAT_INCLUSIVE'):
    """Computes exact and nearest-PHP-5 suggested menu selling price."""
    cost = max(0.0, _safe_float(total_cost, 0.0))
    fc_pct = max(1.0, min(95.0, _safe_float(target_fc_pct, 28.0)))
    if cost <= 0:
        return 0.0, 0.0
    net_suggested = cost / (fc_pct / 100.0)
    if str(vat_mode or 'VAT_INCLUSIVE').upper() == 'VAT_INCLUSIVE':
        exact_price = net_suggested * 1.12
    else:
        exact_price = net_suggested
    rounded_5 = math.ceil(exact_price / 5.0) * 5.0
    return round(exact_price, 2), round(float(rounded_5), 2)


def _register_master_category(cur, cat_name, scope, now_str=None):
    """Safely registers a category into Master_Categories if not already present."""
    clean_c = _clean_text(cat_name, '')
    sc = _clean_text(scope, 'MENU').upper()
    if sc not in ('MENU', 'PANTRY') or not clean_c:
        return
    cur.execute(
        "SELECT Category_ID FROM Master_Categories WHERE LOWER(Category_Name) = ? AND UPPER(Scope) = ?",
        (clean_c.lower(), sc)
    )
    if not cur.fetchone():
        cid = _next_seq_id(cur, 'Master_Categories', 'Category_ID', 'MCAT-', pad=4)
        cur.execute(
            "INSERT INTO Master_Categories (Category_ID, Category_Name, Scope, Created_At) VALUES (?, ?, ?, ?)",
            (cid, clean_c, sc, now_str or datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        )


# ==============================================================================
# ISOLATED CONSULTANCY HQ DATABASE INITIALIZATION & SAFE MIGRATIONS
# ==============================================================================
def get_hq_connection():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(CONSULTANCY_DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_consultancy_tables():
    """Creates and safely migrates all Consultancy HQ tables in data/consultancy_hq.db."""
    conn = get_hq_connection()
    try:
        cursor = conn.cursor()
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Partner_Users (
                Partner_ID TEXT PRIMARY KEY,
                Username TEXT UNIQUE NOT NULL,
                Display_Name TEXT NOT NULL,
                Role TEXT DEFAULT 'Managing Partner',
                Role_Tier TEXT DEFAULT 'MANAGING_PARTNER',
                Permissions_JSON TEXT DEFAULT '{}',
                Password_Hash TEXT NOT NULL,
                Active TEXT DEFAULT 'Yes',
                Created_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Master_Categories (
                Category_ID TEXT PRIMARY KEY,
                Category_Name TEXT NOT NULL,
                Scope TEXT NOT NULL DEFAULT 'MENU',
                Created_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Master_Ingredients (
                Master_Ing_ID TEXT PRIMARY KEY,
                Ingredient_Name TEXT NOT NULL,
                Brand TEXT DEFAULT '',
                Category TEXT DEFAULT 'General',
                Unit TEXT NOT NULL DEFAULT 'g',
                Purchase_Unit TEXT DEFAULT 'Pack',
                Pack_Size REAL DEFAULT 1.0,
                Pack_Cost REAL DEFAULT 0.0,
                Yield_Pct REAL DEFAULT 100.0,
                Unit_Cost REAL DEFAULT 0.0,
                Supplier TEXT DEFAULT '',
                Notes TEXT DEFAULT '',
                Updated_By TEXT DEFAULT '',
                Updated_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Master_Recipes (
                Recipe_ID TEXT PRIMARY KEY,
                Recipe_Name TEXT NOT NULL,
                Parent_Item TEXT DEFAULT '',
                Variant_Name TEXT DEFAULT 'Regular',
                Category TEXT DEFAULT 'Espresso Based',
                Recipe_Type TEXT DEFAULT 'MENU_ITEM',
                Serving_Size TEXT DEFAULT '1 serving',
                Batch_Yield REAL DEFAULT 1.0,
                Yield_Unit TEXT DEFAULT 'g',
                Target_Selling_Price REAL DEFAULT 0.0,
                Target_Food_Cost_Pct REAL DEFAULT 28.0,
                Vat_Mode TEXT DEFAULT 'VAT_INCLUSIVE',
                Total_Cost REAL DEFAULT 0.0,
                Food_Cost_Pct REAL DEFAULT 0.0,
                Gross_Margin REAL DEFAULT 0.0,
                Prep_Procedures TEXT DEFAULT '',
                Plating_Guide TEXT DEFAULT '',
                Equipment_Notes TEXT DEFAULT '',
                Storage_Location TEXT DEFAULT '',
                Shelf_Life TEXT DEFAULT '',
                Prep_Time TEXT DEFAULT '',
                Storage_Shelf_Life TEXT DEFAULT '',
                Allergens TEXT DEFAULT '',
                Status TEXT DEFAULT 'Active',
                Created_By TEXT DEFAULT '',
                Updated_By TEXT DEFAULT '',
                Created_At TEXT DEFAULT '',
                Updated_At TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Master_Recipe_Ingredients (
                Line_ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Recipe_ID TEXT NOT NULL,
                Source_Type TEXT DEFAULT 'INGREDIENT',
                Master_Ing_ID TEXT DEFAULT '',
                Linked_Sub_Recipe_ID TEXT DEFAULT '',
                Ingredient_Name TEXT NOT NULL,
                Brand TEXT DEFAULT '',
                Ingredient_Category TEXT DEFAULT 'General',
                Quantity REAL NOT NULL DEFAULT 0.0,
                Unit TEXT NOT NULL DEFAULT 'g',
                Ref_Unit_Cost REAL NOT NULL DEFAULT 0.0,
                Ref_Pack_Size REAL DEFAULT 1.0,
                Ref_Pack_Cost REAL DEFAULT 0.0,
                Ref_Purchase_Unit TEXT DEFAULT 'Pack',
                Line_Cost REAL NOT NULL DEFAULT 0.0,
                Prep_Note TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Master_Clone_History (
                Clone_ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Recipe_ID TEXT NOT NULL,
                Recipe_Name TEXT NOT NULL,
                Target_Client TEXT NOT NULL,
                Target_Type TEXT DEFAULT 'MENU_ITEM',
                Created_Item_ID TEXT DEFAULT '',
                Ingredients_Matched INTEGER DEFAULT 0,
                Ingredients_Created INTEGER DEFAULT 0,
                Cloned_By TEXT DEFAULT '',
                Cloned_At TEXT DEFAULT ''
            )
        """)

        # Non-destructive schema upgrades for existing Consultancy HQ databases
        mi_cols = _table_info_map(cursor, 'Master_Ingredients')
        if 'Yield_Pct' not in mi_cols:
            cursor.execute("ALTER TABLE Master_Ingredients ADD COLUMN Yield_Pct REAL DEFAULT 100.0")
        cursor.execute("UPDATE Master_Ingredients SET Yield_Pct = 100.0 WHERE Yield_Pct IS NULL OR Yield_Pct <= 0")

        mr_cols = _table_info_map(cursor, 'Master_Recipes')
        for col_name, col_def in [
            ('Parent_Item', "TEXT DEFAULT ''"),
            ('Target_Food_Cost_Pct', 'REAL DEFAULT 28.0'),
            ('Vat_Mode', "TEXT DEFAULT 'VAT_INCLUSIVE'"),
            ('Storage_Location', "TEXT DEFAULT ''"),
            ('Shelf_Life', "TEXT DEFAULT ''"),
            ('Prep_Time', "TEXT DEFAULT ''"),
        ]:
            if col_name not in mr_cols:
                cursor.execute(f"ALTER TABLE Master_Recipes ADD COLUMN {col_name} {col_def}")

        cursor.execute("UPDATE Master_Recipes SET Parent_Item = Recipe_Name WHERE TRIM(COALESCE(Parent_Item, '')) = ''")

        mri_cols = _table_info_map(cursor, 'Master_Recipe_Ingredients')
        for col_name, col_def in [
            ('Source_Type', "TEXT DEFAULT 'INGREDIENT'"),
            ('Master_Ing_ID', "TEXT DEFAULT ''"),
            ('Linked_Sub_Recipe_ID', "TEXT DEFAULT ''"),
        ]:
            if col_name not in mri_cols:
                cursor.execute(f"ALTER TABLE Master_Recipe_Ingredients ADD COLUMN {col_name} {col_def}")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mr_lines_recipe ON Master_Recipe_Ingredients(Recipe_ID)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mr_lines_pantry ON Master_Recipe_Ingredients(Master_Ing_ID)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mr_lines_sub ON Master_Recipe_Ingredients(Linked_Sub_Recipe_ID)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mr_clones_recipe ON Master_Clone_History(Recipe_ID)")

        cursor.execute("SELECT COUNT(*) FROM Master_Categories")
        if cursor.fetchone()[0] == 0:
            for c_name in DEFAULT_RECIPE_CATEGORIES:
                _register_master_category(cursor, c_name, 'MENU', now_str)
            for p_name in DEFAULT_PANTRY_CATEGORIES:
                _register_master_category(cursor, p_name, 'PANTRY', now_str)
            cursor.execute("SELECT DISTINCT Category FROM Master_Recipes WHERE TRIM(COALESCE(Category, '')) != ''")
            for (c_val,) in cursor.fetchall():
                _register_master_category(cursor, c_val, 'MENU', now_str)
            cursor.execute("SELECT DISTINCT Category FROM Master_Ingredients WHERE TRIM(COALESCE(Category, '')) != ''")
            for (p_val,) in cursor.fetchall():
                _register_master_category(cursor, p_val, 'PANTRY', now_str)

        # Non-destructive RBAC column migration for existing Partner_Users tables
        pu_cols = _table_info_map(cursor, 'Partner_Users')
        if 'Role_Tier' not in pu_cols:
            cursor.execute("ALTER TABLE Partner_Users ADD COLUMN Role_Tier TEXT DEFAULT ''")
        if 'Permissions_JSON' not in pu_cols:
            cursor.execute("ALTER TABLE Partner_Users ADD COLUMN Permissions_JSON TEXT DEFAULT ''")

        cursor.execute("SELECT COUNT(*) FROM Partner_Users")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO Partner_Users (
                    Partner_ID, Username, Display_Name, Role, Role_Tier, Permissions_JSON, Password_Hash, Active, Created_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                'PRT-001',
                'partner',
                'Founding Partner',
                'Super Admin',
                'SUPER_ADMIN',
                json.dumps(ROLE_TIER_PRESETS['SUPER_ADMIN']['perms']),
                generate_password_hash('ember2026'),
                'Yes',
                now_str
            ))
        else:
            cursor.execute("SELECT COUNT(*) FROM Partner_Users WHERE UPPER(COALESCE(Role_Tier, '')) = 'SUPER_ADMIN' AND UPPER(COALESCE(Active, 'Yes')) = 'YES'")
            if int(cursor.fetchone()[0] or 0) == 0:
                cursor.execute("SELECT Partner_ID FROM Partner_Users WHERE Partner_ID = 'PRT-001' OR LOWER(Username) = 'partner' ORDER BY Partner_ID ASC LIMIT 1")
                founder = cursor.fetchone()
                if not founder:
                    cursor.execute("SELECT Partner_ID FROM Partner_Users WHERE UPPER(COALESCE(Active, 'Yes')) = 'YES' ORDER BY Partner_ID ASC LIMIT 1")
                    founder = cursor.fetchone()
                if founder:
                    cursor.execute(
                        "UPDATE Partner_Users SET Role_Tier = 'SUPER_ADMIN', Permissions_JSON = ? WHERE Partner_ID = ?",
                        (json.dumps(ROLE_TIER_PRESETS['SUPER_ADMIN']['perms']), founder[0])
                    )
            cursor.execute("SELECT Partner_ID, Role, Role_Tier, Permissions_JSON FROM Partner_Users")
            for pr_id, pr_role, pr_tier, pr_pjson in cursor.fetchall():
                t_clean = _clean_text(pr_tier, '').upper()
                if t_clean not in ROLE_TIER_PRESETS:
                    rl_low = _clean_text(pr_role, '').lower()
                    if 'super' in rl_low or 'founder' in rl_low:
                        t_clean = 'SUPER_ADMIN'
                    elif 'trainer' in rl_low or 'consultant' in rl_low:
                        t_clean = 'CONSULTANT_TRAINER'
                    else:
                        t_clean = 'MANAGING_PARTNER'
                p_clean = _clean_text(pr_pjson, '')
                if not p_clean or p_clean == '{}':
                    p_clean = json.dumps(ROLE_TIER_PRESETS[t_clean]['perms'])
                if t_clean != _clean_text(pr_tier, '').upper() or p_clean != _clean_text(pr_pjson, ''):
                    cursor.execute(
                        "UPDATE Partner_Users SET Role_Tier = ?, Permissions_JSON = ? WHERE Partner_ID = ?",
                        (t_clean, p_clean, pr_id)
                    )
        try:
            from routes.consultancy_proposals import ensure_proposal_tables
            ensure_proposal_tables(conn)
        except Exception:
            pass
        try:
            from routes.consultancy_funds import ensure_fund_tables
            ensure_fund_tables(conn)
        except Exception:
            pass
        try:
            from routes.consultancy_checklists import ensure_checklist_tables
            ensure_checklist_tables(conn)
        except Exception:
            pass
        try:
            from routes.consultancy_calendar import ensure_calendar_tables
            ensure_calendar_tables(conn)
        except Exception:
            pass
        conn.commit()
    finally:
        conn.close()


# ==============================================================================
# TWO-PASS CASCADING COST ENGINE (PANTRY -> SUB-RECIPES [NESTED] -> MENU ITEMS)
# ==============================================================================
def _recalculate_single_recipe_totals(cur, recipe_id):
    """Sums Master_Recipe_Ingredients.Line_Cost and updates Total_Cost, Food_Cost_Pct, Gross_Margin."""
    cur.execute(
        "SELECT Target_Selling_Price FROM Master_Recipes WHERE Recipe_ID = ?",
        (recipe_id,)
    )
    row = cur.fetchone()
    if not row:
        return 0.0
    target_price = max(0.0, _safe_float(row['Target_Selling_Price'], 0.0))

    cur.execute(
        "SELECT COALESCE(SUM(Line_Cost), 0.0) AS total_c FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?",
        (recipe_id,)
    )
    total_cost = round(_safe_float(cur.fetchone()['total_c'], 0.0), 2)
    gross_margin = round(target_price - total_cost, 2) if target_price > 0 else 0.0
    fc_pct = round((total_cost / target_price) * 100.0, 1) if target_price > 0 else 0.0

    cur.execute("""
        UPDATE Master_Recipes
        SET Total_Cost = ?, Food_Cost_Pct = ?, Gross_Margin = ?
        WHERE Recipe_ID = ?
    """, (total_cost, fc_pct, gross_margin, recipe_id))
    return total_cost


def _recalculate_all_master_recipes(cur, touched_pantry_ids=None):
    """
    Synchronizes Pantry costs -> Sub-Recipes (2 iterations for nested sub-recipes) -> Menu Items.
    Returns number of recipes whose costs were refreshed.
    """
    cur.execute("SELECT * FROM Master_Ingredients")
    pantry_rows = [dict(r) for r in cur.fetchall()]
    pantry_by_id = {p['Master_Ing_ID']: p for p in pantry_rows}
    pantry_by_key = {}
    pantry_by_name_only = {}
    for p in pantry_rows:
        nm_low = _clean_text(p['Ingredient_Name'], '').lower()
        br_low = _clean_text(p['Brand'], '').lower()
        pantry_by_key[(nm_low, br_low)] = p
        pantry_by_name_only.setdefault(nm_low, p)

    affected_recipes = set()

    cur.execute("SELECT * FROM Master_Recipe_Ingredients")
    all_lines = [dict(r) for r in cur.fetchall()]
    for ln in all_lines:
        src_type = _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper()
        if src_type != 'INGREDIENT':
            continue
        p_id = _clean_text(ln.get('Master_Ing_ID'), '')
        pantry_match = pantry_by_id.get(p_id) if p_id else None
        if not pantry_match:
            key = (_clean_text(ln.get('Ingredient_Name'), '').lower(), _clean_text(ln.get('Brand'), '').lower())
            pantry_match = pantry_by_key.get(key) or pantry_by_name_only.get(key[0])

        if pantry_match:
            if touched_pantry_ids is None or pantry_match['Master_Ing_ID'] in touched_pantry_ids:
                u_cost = max(0.0, _safe_float(pantry_match.get('Unit_Cost'), 0.0))
                p_size = max(0.0001, _safe_float(pantry_match.get('Pack_Size'), 1.0))
                p_cost = max(0.0, _safe_float(pantry_match.get('Pack_Cost'), 0.0))
                p_unit = _clean_text(pantry_match.get('Purchase_Unit'), 'Pack') or 'Pack'
                qty = max(0.0, _safe_float(ln.get('Quantity'), 0.0))
                eff_qty = _convert_input_to_base_qty(qty, ln.get('Unit', ''), pantry_match.get('Unit', ''))
                new_line_cost = round(eff_qty * u_cost, 4)

                cur.execute("""
                    UPDATE Master_Recipe_Ingredients
                    SET Master_Ing_ID = ?, Ingredient_Name = ?, Brand = ?, Ingredient_Category = ?,
                        Ref_Unit_Cost = ?, Ref_Pack_Size = ?, Ref_Pack_Cost = ?, Ref_Purchase_Unit = ?,
                        Line_Cost = ?
                    WHERE Line_ID = ?
                """, (
                    pantry_match['Master_Ing_ID'],
                    pantry_match['Ingredient_Name'],
                    pantry_match['Brand'],
                    pantry_match['Category'],
                    round(u_cost, 6),
                    round(p_size, 4),
                    round(p_cost, 2),
                    p_unit,
                    new_line_cost,
                    ln['Line_ID']
                ))
                affected_recipes.add(ln['Recipe_ID'])

    for _pass in range(2):
        cur.execute("SELECT Recipe_ID, Recipe_Name, Variant_Name, Batch_Yield, Yield_Unit FROM Master_Recipes WHERE UPPER(Recipe_Type) = 'SUB_RECIPE'")
        sub_rows = [dict(r) for r in cur.fetchall()]
        sub_cost_map = {}
        for sr in sub_rows:
            s_id = sr['Recipe_ID']
            s_total = _recalculate_single_recipe_totals(cur, s_id)
            b_yield = max(0.001, _safe_float(sr.get('Batch_Yield'), 1.0))
            sub_display = _format_product_display_name(sr['Recipe_Name'], sr.get('Variant_Name', ''))
            sub_cost_map[s_id] = {
                'name': sub_display,
                'unit': _normalize_unit(sr.get('Yield_Unit'), 'g'),
                'unit_cost': round(s_total / b_yield, 6),
                'batch_yield': b_yield,
                'batch_cost': s_total,
            }

        cur.execute("SELECT * FROM Master_Recipe_Ingredients WHERE UPPER(Source_Type) = 'SUB_RECIPE'")
        for ln in [dict(r) for r in cur.fetchall()]:
            linked_id = _clean_text(ln.get('Linked_Sub_Recipe_ID'), '')
            sub_info = sub_cost_map.get(linked_id)
            if not sub_info:
                continue
            qty = max(0.0, _safe_float(ln.get('Quantity'), 0.0))
            eff_qty = _convert_input_to_base_qty(qty, ln.get('Unit', ''), sub_info['unit'])
            new_line_cost = round(eff_qty * sub_info['unit_cost'], 4)
            cur.execute("""
                UPDATE Master_Recipe_Ingredients
                SET Ingredient_Name = ?, Unit = ?, Ref_Unit_Cost = ?,
                    Ref_Pack_Size = ?, Ref_Pack_Cost = ?, Ref_Purchase_Unit = ?, Line_Cost = ?
                WHERE Line_ID = ?
            """, (
                sub_info['name'],
                sub_info['unit'],
                sub_info['unit_cost'],
                sub_info['batch_yield'],
                sub_info['batch_cost'],
                'batch',
                new_line_cost,
                ln['Line_ID']
            ))
            affected_recipes.add(ln['Recipe_ID'])

    cur.execute("SELECT Recipe_ID FROM Master_Recipes WHERE UPPER(Recipe_Type) != 'SUB_RECIPE'")
    for r in cur.fetchall():
        _recalculate_single_recipe_totals(cur, r['Recipe_ID'])

    return len(affected_recipes)


# ==============================================================================
# PARTNER SESSION GUARD (100% SEPARATE FROM CLIENT PORTAL SESSIONS)
# ==============================================================================
def _current_partner():
    pid = session.get('consultancy_partner_id')
    if not pid:
        return None
    try:
        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT Partner_ID, Username, Display_Name, Role, Role_Tier, Permissions_JSON, Active FROM Partner_Users WHERE Partner_ID = ?",
                (pid,)
            )
            row = cur.fetchone()
        finally:
            conn.close()
        if not row or _clean_text(row['Active'], 'Yes').upper() != 'YES':
            session.pop('consultancy_partner_id', None)
            session.pop('consultancy_username', None)
            session.pop('consultancy_name', None)
            session.pop('consultancy_role', None)
            return None
        tier, perms = _resolve_partner_permissions(row['Role_Tier'], row['Permissions_JSON'])
        session['consultancy_username'] = row['Username']
        session['consultancy_name'] = row['Display_Name']
        session['consultancy_role'] = row['Role']
        return {
            'partner_id': row['Partner_ID'],
            'username': row['Username'],
            'display_name': row['Display_Name'],
            'role': row['Role'],
            'role_tier': tier,
            'role_label': ROLE_TIER_PRESETS[tier]['label'],
            'is_super_admin': (tier == 'SUPER_ADMIN'),
            'permissions': perms,
        }
    except Exception:
        return {
            'partner_id': pid,
            'username': session.get('consultancy_username', ''),
            'display_name': session.get('consultancy_name', 'Partner'),
            'role': session.get('consultancy_role', 'Partner'),
            'role_tier': 'MANAGING_PARTNER',
            'role_label': 'Managing Partner',
            'is_super_admin': False,
            'permissions': dict(ROLE_TIER_PRESETS['MANAGING_PARTNER']['perms']),
        }


def _list_available_clients():
    """Reads registered client stores from users.db whose SQLite file exists on disk."""
    clients = []
    try:
        conn = get_users_db_connection()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cols = _table_info_map(cur, 'users')
        if not cols:
            conn.close()
            return clients

        select_cols = ['username']
        if 'database_file' in cols:
            select_cols.append('database_file')
        if 'subscription_status' in cols:
            select_cols.append('subscription_status')
        if 'business_mode' in cols:
            select_cols.append('business_mode')

        cur.execute(f"SELECT {', '.join(select_cols)} FROM users ORDER BY username ASC")
        for row in cur.fetchall():
            d = dict(row)
            uname = _clean_text(d.get('username'), '').lower()
            if not uname:
                continue
            db_file = _clean_text(d.get('database_file'), '') or f"data/client_{uname}.db"
            if not os.path.exists(db_file):
                alt_path = f"data/client_{uname}.db"
                if os.path.exists(alt_path):
                    db_file = alt_path
                else:
                    continue
            clients.append({
                'username': uname,
                'database_file': db_file,
                'status': _clean_text(d.get('subscription_status'), 'Active'),
                'business_mode': _clean_text(d.get('business_mode'), 'hybrid').lower()
            })
        conn.close()
    except Exception:
        pass
    return clients


def _resolve_client_db_path(target_client):
    target_client = _clean_text(target_client, '').lower()
    if not target_client:
        return None
    for cl in _list_available_clients():
        if cl['username'] == target_client:
            return cl['database_file']
    candidate = f"data/client_{target_client}.db"
    return candidate if os.path.exists(candidate) else None


def _load_master_recipe(cursor, recipe_id):
    cursor.execute("SELECT * FROM Master_Recipes WHERE Recipe_ID = ?", (recipe_id,))
    row = cursor.fetchone()
    if not row:
        return None
    recipe = dict(row)
    if not _clean_text(recipe.get('Parent_Item'), ''):
        recipe['Parent_Item'] = recipe['Recipe_Name']
    cursor.execute(
        "SELECT * FROM Master_Recipe_Ingredients WHERE Recipe_ID = ? ORDER BY Line_ID ASC",
        (recipe_id,)
    )
    recipe['ingredients'] = [dict(r) for r in cursor.fetchall()]
    exact_p, round_p = _compute_suggested_price(
        recipe.get('Total_Cost', 0.0),
        recipe.get('Target_Food_Cost_Pct', 28.0),
        recipe.get('Vat_Mode', 'VAT_INCLUSIVE')
    )
    recipe['suggested_price_exact'] = exact_p
    recipe['suggested_price_rounded'] = round_p
    return recipe


def _match_client_ingredient(client_rows, master_name, master_brand, prefer_type=None):
    """Matches a master ingredient or sub-recipe against client's Ingredients rows."""
    m_name = _clean_text(master_name, '').lower()
    m_brand = _clean_text(master_brand, '').lower()

    pool = client_rows
    if prefer_type:
        typed = [r for r in client_rows if _clean_text(r.get('Ingredient_Type'), 'RAW').upper() == prefer_type.upper()]
        if typed:
            pool = typed

    for row in pool:
        c_name = _clean_text(row.get('Ingredient_Name'), '').lower()
        c_brand = _clean_text(row.get('Brand'), '').lower()
        if c_name == m_name and c_brand == m_brand:
            return row

    if m_brand:
        combined = f"{m_name} ({m_brand})"
        for row in pool:
            if _clean_text(row.get('Ingredient_Name'), '').lower() == combined:
                return row

    name_matches = [r for r in pool if _clean_text(r.get('Ingredient_Name'), '').lower() == m_name]
    if len(name_matches) == 1:
        return name_matches[0]
    for row in name_matches:
        c_brand = _clean_text(row.get('Brand'), '').lower()
        if not c_brand or not m_brand:
            return row

    return None


def _safe_insert_row(cursor, table_name, data_map):
    """Inserts only columns that exist in table_name, skipping None values."""
    col_info = _table_info_map(cursor, table_name)
    valid_cols = []
    valid_vals = []
    for k, v in data_map.items():
        if k in col_info and v is not None:
            valid_cols.append(k)
            valid_vals.append(v)
    if not valid_cols:
        return
    placeholders = ", ".join(["?"] * len(valid_cols))
    col_sql = ", ".join(valid_cols)
    cursor.execute(f"INSERT INTO {table_name} ({col_sql}) VALUES ({placeholders})", valid_vals)


def _sync_client_recipe_guide(cl_cur, target_id, recipe_type, recipe):
    """Writes Procedures, Description (Plating/Equipment), Storage, Shelf_Life, Prep_Time, and Steps_JSON into client Recipe_Guides."""
    cl_cur.execute("""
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
    rg_cols = _table_info_map(cl_cur, 'Recipe_Guides')
    for col, col_def in {
        'Description': "TEXT DEFAULT ''",
        'Storage': "TEXT DEFAULT ''",
        'Shelf_Life': "TEXT DEFAULT ''",
        'Prep_Time': "TEXT DEFAULT ''",
        'Steps_JSON': "TEXT DEFAULT '[]'"
    }.items():
        if col not in rg_cols:
            cl_cur.execute(f"ALTER TABLE Recipe_Guides ADD COLUMN {col} {col_def}")

    procs_raw = (recipe.get('Prep_Procedures') or '').strip()
    steps_clean = [ln.strip() for ln in procs_raw.splitlines() if ln.strip()]
    steps_json = json.dumps([{'text': s, 'image': ''} for s in steps_clean])

    desc_parts = []
    plating = (recipe.get('Plating_Guide') or '').strip()
    equip = (recipe.get('Equipment_Notes') or '').strip()
    if plating:
        desc_parts.append(plating)
    if equip:
        desc_parts.append(f"Equipment / Calibration: {equip}")
    description_text = "\n\n".join(desc_parts)

    storage_loc = _clean_text(recipe.get('Storage_Location'), '')
    shelf_life = _clean_text(recipe.get('Shelf_Life'), '')
    prep_time = _clean_text(recipe.get('Prep_Time'), '')
    legacy_storage = _clean_text(recipe.get('Storage_Shelf_Life'), '')
    if not storage_loc and not shelf_life and legacy_storage:
        storage_loc = legacy_storage

    if not any([description_text, procs_raw, storage_loc, shelf_life, prep_time]):
        return

    guide_type = 'prep' if recipe_type == 'SUB_RECIPE' else 'product'
    cl_cur.execute("""
        INSERT OR REPLACE INTO Recipe_Guides
        (Target_ID, Recipe_Type, Description, Procedures, Image_Path, Storage, Shelf_Life, Prep_Time, Steps_JSON)
        VALUES (?, ?, ?, ?, '', ?, ?, ?, ?)
    """, (
        str(target_id), guide_type, description_text, "\n".join(steps_clean),
        storage_loc, shelf_life, prep_time, steps_json
    ))


def _clone_recipe_within_tx(hq_cur, cl_cur, client_ings, recipe, target_client, actor, now_str, overrides=None, skip_existing_product=False, visited_subs=None):
    """
    Clones a single Master Recipe (Menu Item or Sub-Recipe) into an open client SQLite transaction.
    Works on empty or populated client stores, preserves Parent_Item/Variant_Name, Prep_Notes,
    unit conversions, and Recipe_Guides (Procedures, Storage, Shelf_Life, Prep_Time).
    """
    if visited_subs is None:
        visited_subs = set()
    overrides = overrides or {}

    recipe_id = recipe['Recipe_ID']
    recipe_type = _clean_text(recipe.get('Recipe_Type'), 'MENU_ITEM').upper()

    base_parent = _clean_text(recipe.get('Parent_Item'), '') or _clean_text(recipe.get('Recipe_Name'), '')
    base_variant = _clean_text(recipe.get('Variant_Name'), '') or 'Regular'
    default_product_name = _format_product_display_name(recipe['Recipe_Name'], base_variant)

    final_parent = _clean_text(overrides.get('clone_parent_item'), '') or base_parent
    final_variant = _clean_text(overrides.get('clone_variant_name'), '') or base_variant
    override_name = _clean_text(overrides.get('clone_name'), '')
    final_name = override_name or (
        default_product_name if recipe_type != 'SUB_RECIPE' else _clean_text(recipe['Recipe_Name'], '')
    )

    final_category = _clean_text(overrides.get('clone_category'), '') or _clean_text(recipe.get('Category'), 'General') or 'General'
    final_price = _safe_float(overrides.get('clone_selling_price'), 0.0)
    if final_price <= 0:
        final_price = _safe_float(recipe.get('Target_Selling_Price'), 0.0)
    final_yield = _safe_float(overrides.get('clone_batch_yield'), 0.0)
    if final_yield <= 0:
        final_yield = max(0.001, _safe_float(recipe.get('Batch_Yield'), 1.0))

    if skip_existing_product:
        if recipe_type == 'SUB_RECIPE':
            existing_sub = _match_client_ingredient(client_ings, final_name, '', prefer_type='PREPPED')
            if existing_sub:
                return {
                    'skipped': True,
                    'reason': 'Sub-recipe already exists in client store',
                    'recipe_id': recipe_id,
                    'recipe_name': final_name,
                    'recipe_type': recipe_type,
                    'created_item_id': str(existing_sub['Ingredient_ID']),
                    'matched_count': 0,
                    'created_count': 0,
                    'auto_cloned_subs': []
                }
        else:
            prod_cols = _table_info_map(cl_cur, 'Products')
            if prod_cols and 'Product_Name' in prod_cols:
                cl_cur.execute("SELECT Product_ID FROM Products WHERE LOWER(TRIM(Product_Name)) = ?", (final_name.lower(),))
                ex_p = cl_cur.fetchone()
                if ex_p:
                    return {
                        'skipped': True,
                        'reason': 'Product already exists in client store',
                        'recipe_id': recipe_id,
                        'recipe_name': final_name,
                        'recipe_type': recipe_type,
                        'created_item_id': str(ex_p['Product_ID']),
                        'matched_count': 0,
                        'created_count': 0,
                        'auto_cloned_subs': []
                    }

    for tbl in ('Recipes', 'Prep_Recipes'):
        t_cols = _table_info_map(cl_cur, tbl)
        if t_cols and 'Prep_Notes' not in t_cols:
            cl_cur.execute(f"ALTER TABLE {tbl} ADD COLUMN Prep_Notes TEXT DEFAULT ''")

    matched_count = 0
    created_count = 0
    auto_cloned_subs = []
    linked_components = []
    total_client_cost = 0.0

    for ln in recipe.get('ingredients', []):
        src_type = _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper()
        linked_sub_id = _clean_text(ln.get('Linked_Sub_Recipe_ID'), '')
        qty = _safe_float(ln.get('Quantity'), 0.0)
        ln_unit = _normalize_unit(ln.get('Unit'), 'g')
        ln_note = _clean_text(ln.get('Prep_Note'), '')
        if qty <= 0:
            continue

        if src_type == 'SUB_RECIPE' and linked_sub_id and linked_sub_id not in visited_subs:
            sub_recipe = _load_master_recipe(hq_cur, linked_sub_id)
            sub_name = (
                _format_product_display_name(sub_recipe['Recipe_Name'], sub_recipe.get('Variant_Name', ''))
                if sub_recipe else ln['Ingredient_Name']
            )
            match = _match_client_ingredient(client_ings, sub_name, '', prefer_type='PREPPED')
            if match:
                matched_count += 1
                target_ing_id = str(match['Ingredient_ID'])
                base_u = _clean_text(match.get('Unit'), ln_unit)
                cpu = _safe_float(match.get('Cost_Per_Unit'), 0.0)
                if cpu <= 0:
                    cpu = _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
            elif sub_recipe and sub_recipe.get('ingredients'):
                visited_subs.add(linked_sub_id)
                sub_res = _clone_recipe_within_tx(
                    hq_cur=hq_cur,
                    cl_cur=cl_cur,
                    client_ings=client_ings,
                    recipe=sub_recipe,
                    target_client=target_client,
                    actor=actor,
                    now_str=now_str,
                    overrides=None,
                    skip_existing_product=False,
                    visited_subs=visited_subs
                )
                target_ing_id = sub_res['created_item_id']
                created_count += 1
                auto_cloned_subs.append(sub_res)
                added_row = next((r for r in client_ings if str(r.get('Ingredient_ID')) == target_ing_id), None)
                base_u = _clean_text(added_row.get('Unit'), ln_unit) if added_row else ln_unit
                cpu = _safe_float(added_row.get('Cost_Per_Unit'), _safe_float(ln.get('Ref_Unit_Cost'), 0.0)) if added_row else _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
            else:
                target_ing_id = _next_seq_id(cl_cur, 'Ingredients', 'Ingredient_ID', 'ING', pad=4)
                base_u = ln_unit
                cpu = _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
                fallback_payload = {
                    'Ingredient_ID': target_ing_id,
                    'Ingredient_Name': ln['Ingredient_Name'],
                    'Brand': '',
                    'Category': ln.get('Ingredient_Category') or 'Prep',
                    'Unit': base_u,
                    'Current_Stock': 0.0,
                    'Min_Stock': 0.0,
                    'Cost_Per_Unit': round(cpu, 4),
                    'Purchase_Unit': base_u,
                    'Pack_Size': 1.0,
                    'Purchase_Cost': round(cpu, 2),
                    'Supplier': 'In-House Prep',
                    'Ingredient_Type': 'PREPPED',
                    'Active': 'Yes',
                    'Last_Updated': now_str
                }
                _safe_insert_row(cl_cur, 'Ingredients', fallback_payload)
                client_ings.append(fallback_payload)
                created_count += 1

            stored_qty = _convert_input_to_base_qty(qty, ln_unit, base_u)
            total_client_cost += stored_qty * cpu
            linked_components.append({'ing_id': target_ing_id, 'qty': stored_qty, 'unit': ln_unit, 'prep_note': ln_note})
            continue

        match = _match_client_ingredient(client_ings, ln['Ingredient_Name'], ln.get('Brand', ''))
        if match:
            matched_count += 1
            target_ing_id = str(match['Ingredient_ID'])
            base_u = _clean_text(match.get('Unit'), ln_unit)
            cpu = _safe_float(match.get('Cost_Per_Unit'), 0.0)
            if cpu <= 0:
                cpu = _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
        else:
            created_count += 1
            target_ing_id = _next_seq_id(cl_cur, 'Ingredients', 'Ingredient_ID', 'ING', pad=4)
            base_u = ln_unit
            cpu = _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
            p_size = max(0.0001, _safe_float(ln.get('Ref_Pack_Size'), 1.0))
            p_cost = _safe_float(ln.get('Ref_Pack_Cost'), round(cpu * p_size, 2))
            new_ing_payload = {
                'Ingredient_ID': target_ing_id,
                'Ingredient_Name': ln['Ingredient_Name'],
                'Brand': ln.get('Brand', ''),
                'Category': ln.get('Ingredient_Category') or 'General',
                'Unit': base_u,
                'Current_Stock': 0.0,
                'Min_Stock': 0.0,
                'Cost_Per_Unit': round(cpu, 4),
                'Purchase_Unit': ln.get('Ref_Purchase_Unit') or 'Pack',
                'Pack_Size': p_size,
                'Purchase_Cost': round(p_cost, 2),
                'Supplier': 'Master Template (Set Supplier)',
                'Ingredient_Type': 'RAW',
                'Active': 'Yes',
                'Last_Updated': now_str
            }
            _safe_insert_row(cl_cur, 'Ingredients', new_ing_payload)
            client_ings.append(new_ing_payload)

        stored_qty = _convert_input_to_base_qty(qty, ln_unit, base_u)
        total_client_cost += stored_qty * cpu
        linked_components.append({'ing_id': target_ing_id, 'qty': stored_qty, 'unit': ln_unit, 'prep_note': ln_note})

    total_client_cost = round(total_client_cost, 2)

    if recipe_type == 'SUB_RECIPE':
        prep_cols = _table_info_map(cl_cur, 'Prep_Recipes')
        if not prep_cols:
            raise ValueError(f"Client store '{target_client}' does not have a Prep_Recipes table.")

        yield_unit = _normalize_unit(recipe.get('Yield_Unit'), 'g')
        unit_cost_prepped = round(total_client_cost / final_yield, 4) if final_yield > 0 else 0.0

        created_item_id = _next_seq_id(cl_cur, 'Ingredients', 'Ingredient_ID', 'ING', pad=4)
        prepped_payload = {
            'Ingredient_ID': created_item_id,
            'Ingredient_Name': final_name,
            'Brand': '',
            'Category': final_category if final_category else 'Prep',
            'Unit': yield_unit,
            'Current_Stock': 0.0,
            'Min_Stock': 0.0,
            'Cost_Per_Unit': unit_cost_prepped,
            'Purchase_Unit': yield_unit,
            'Pack_Size': 1.0,
            'Purchase_Cost': total_client_cost,
            'Supplier': 'In-House Prep',
            'Ingredient_Type': 'PREPPED',
            'Active': 'Yes',
            'Last_Updated': now_str
        }
        _safe_insert_row(cl_cur, 'Ingredients', prepped_payload)
        client_ings.append(prepped_payload)

        pk_is_text = ('Prep_Recipe_ID' in prep_cols and 'INT' not in prep_cols.get('Prep_Recipe_ID', ''))
        for idx, comp in enumerate(linked_components, start=1):
            pr_payload = {
                'Prepped_Ingredient_ID': created_item_id,
                'Raw_Ingredient_ID': comp['ing_id'],
                'Quantity_Required': comp['qty'],
                'Batch_Yield': final_yield,
                'Unit': comp['unit'],
                'Prep_Notes': comp['prep_note']
            }
            if pk_is_text:
                pr_payload['Prep_Recipe_ID'] = f"{created_item_id}-PREP{idx:03d}"
            _safe_insert_row(cl_cur, 'Prep_Recipes', pr_payload)

        _sync_client_recipe_guide(cl_cur, created_item_id, 'SUB_RECIPE', recipe)

    else:
        prod_cols = _table_info_map(cl_cur, 'Products')
        rec_cols = _table_info_map(cl_cur, 'Recipes')
        if not prod_cols or not rec_cols:
            raise ValueError(f"Client store '{target_client}' is missing Products or Recipes tables.")

        cat_cols = _table_info_map(cl_cur, 'Categories')
        if cat_cols:
            cat_name_col = 'Category_Name' if 'Category_Name' in cat_cols else ('Name' if 'Name' in cat_cols else None)
            if cat_name_col:
                cl_cur.execute(f"SELECT 1 FROM Categories WHERE LOWER({cat_name_col}) = ?", (final_category.lower(),))
                if not cl_cur.fetchone():
                    cat_payload = {cat_name_col: final_category, 'Active': 'Yes'}
                    if 'Category_ID' in cat_cols and 'INT' not in cat_cols.get('Category_ID', ''):
                        cat_payload['Category_ID'] = _next_seq_id(cl_cur, 'Categories', 'Category_ID', 'CAT', pad=3)
                    _safe_insert_row(cl_cur, 'Categories', cat_payload)

        created_item_id = _next_seq_id(cl_cur, 'Products', 'Product_ID', 'PROD', pad=4)
        profit_margin = round(final_price - total_client_cost, 2) if final_price > 0 else 0.0
        margin_pct = round((profit_margin / final_price) * 100.0, 2) if final_price > 0 else 0.0

        _safe_insert_row(cl_cur, 'Products', {
            'Product_ID': created_item_id,
            'Product_Name': final_name,
            'Parent_Item': final_parent,
            'Variant_Name': final_variant,
            'Category': final_category,
            'Selling_Price': round(final_price, 2),
            'Cost_Price': total_client_cost,
            'Profit_Margin': profit_margin,
            'Margin_Percentage': margin_pct,
            'Active': 'Yes'
        })

        rec_pk_is_text = ('Recipe_ID' in rec_cols and 'INT' not in rec_cols.get('Recipe_ID', ''))
        for idx, comp in enumerate(linked_components, start=1):
            rec_payload = {
                'Product_ID': created_item_id,
                'Ingredient_ID': comp['ing_id'],
                'Quantity_Required': comp['qty'],
                'Unit': comp['unit'],
                'Prep_Notes': comp['prep_note']
            }
            if rec_pk_is_text:
                rec_payload['Recipe_ID'] = f"{created_item_id}-REC{idx:03d}"
            _safe_insert_row(cl_cur, 'Recipes', rec_payload)

        _sync_client_recipe_guide(cl_cur, created_item_id, 'MENU_ITEM', recipe)

    audit_cols = _table_info_map(cl_cur, 'Audit_Logs')
    if audit_cols and {'Log_ID', 'Timestamp', 'Username', 'Action_Type', 'Module', 'Details'}.issubset(audit_cols):
        log_id = _next_seq_id(cl_cur, 'Audit_Logs', 'Log_ID', 'AUD', pad=6)
        cl_cur.execute(
            "INSERT INTO Audit_Logs (Log_ID, Timestamp, Username, Action_Type, Module, Details) VALUES (?, ?, ?, ?, ?, ?)",
            (
                log_id, now_str, actor, 'CLONE_MASTER_RECIPE', 'Recipes',
                f"Cloned Master Recipe {recipe_id} ({final_name}) -> {created_item_id} | Matched: {matched_count}, Created: {created_count}"
            )
        )

    return {
        'skipped': False,
        'recipe_id': recipe_id,
        'recipe_name': final_name,
        'recipe_type': recipe_type,
        'created_item_id': created_item_id,
        'matched_count': matched_count,
        'created_count': created_count,
        'auto_cloned_subs': auto_cloned_subs
    }


# ==============================================================================
# AUTHENTICATION ROUTES
# ==============================================================================
@consultancy_bp.route('/login', methods=['GET', 'POST'])
def consultancy_login():
    ensure_consultancy_tables()
    if _current_partner():
        return redirect('/consultancy')

    error_msg = ''
    if request.method == 'POST':
        uname = _clean_text(request.form.get('username'), '').lower()
        pwd = request.form.get('password') or ''

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Partner_Users WHERE LOWER(Username) = ?", (uname,))
            row = cur.fetchone()
        finally:
            conn.close()

        if not row or _clean_text(row['Active'], 'Yes').upper() != 'YES':
            error_msg = 'Invalid partner credentials or account inactive.'
        elif not check_password_hash(row['Password_Hash'], pwd):
            error_msg = 'Invalid partner credentials or account inactive.'
        else:
            session['consultancy_partner_id'] = row['Partner_ID']
            session['consultancy_username'] = row['Username']
            session['consultancy_name'] = row['Display_Name']
            session['consultancy_role'] = row['Role']
            return redirect('/consultancy')

    return render_template('consultancy_login.html', error_msg=error_msg)


@consultancy_bp.route('/logout')
def consultancy_logout():
    session.pop('consultancy_partner_id', None)
    session.pop('consultancy_username', None)
    session.pop('consultancy_name', None)
    session.pop('consultancy_role', None)
    return redirect('/consultancy/login')


# ==============================================================================
# PARTNER HQ OVERVIEW DASHBOARD
# ==============================================================================
@consultancy_bp.route('/')
def consultancy_home():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')

    from datetime import date as _date, timedelta as _timedelta
    today_dt = _date.today()
    today_iso = today_dt.strftime('%Y-%m-%d')
    tomorrow_iso = (today_dt + _timedelta(days=1)).strftime('%Y-%m-%d')
    next7_dt = today_dt + _timedelta(days=7)
    next7_iso = next7_dt.strftime('%Y-%m-%d')

    # Defaults for cross-module executive telemetry
    fund_summary = {
        'total_cash': 0.0,
        'free_cash': 0.0,
        'free_cash_basis': 'total',
        'emergency_target': 0.0,
        'ar_pending': 0.0,
        'oop_pending': 0.0,
        'bounced_count': 0,
        'active_wallets_count': 0,
        'wallets': [],
    }
    proposal_summary = {
        'total': 0,
        'open_count': 0,
        'open_value': 0.0,
        'active_signed_count': 0,
        'active_signed_value': 0.0,
        'active_retainers': 0,
        'expiring_soon': 0,
    }
    active_checklists = []
    checklist_summary = {
        'total_projects': 0,
        'active_count': 0,
        'completed_count': 0,
        'blocked_tasks': 0,
        'crit_preopen_open': 0,
    }
    next_7_events = []
    hq_alerts = []
    recent_proposals = []

    conn = get_hq_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM Master_Recipes ORDER BY Updated_At DESC, Recipe_ID DESC")
        recipes = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM Master_Clone_History ORDER BY Clone_ID DESC LIMIT 15")
        recent_clones = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT Partner_ID, Username, Display_Name, Role, Role_Tier, Permissions_JSON, Active, Created_At FROM Partner_Users ORDER BY Partner_ID ASC")
        partners = []
        for _pr in cur.fetchall():
            _d = dict(_pr)
            _t, _pm = _resolve_partner_permissions(_d.get('Role_Tier'), _d.get('Permissions_JSON'))
            _d['role_tier'] = _t
            _d['role_label'] = ROLE_TIER_PRESETS[_t]['label']
            _d['permissions'] = _pm
            partners.append(_d)

        cur.execute("SELECT COUNT(*) FROM Master_Clone_History")
        total_clones = cur.fetchone()[0]

        cur.execute("SELECT COUNT(*) FROM Master_Ingredients")
        pantry_count = cur.fetchone()[0]

        # ------------------------------------------------------------------
        # 1. KE SHARED FUND CASH POOL (Strictly KE_SHARED — never solo ledgers)
        # ------------------------------------------------------------------
        try:
            from routes.consultancy_funds import _compute_scope_snapshot
            ke_snap = _compute_scope_snapshot(cur, 'KE_SHARED')
            ke_k = ke_snap['kpis']
            bounced_ars = [ar for ar in ke_snap['receivables'] if ar.get('Status') == 'Bounced']
            due_soon_ars = [
                ar for ar in ke_snap['receivables']
                if ar.get('Status') in ('Pending', 'Deposited')
                and _clean_text(ar.get('Due_Date'), '')
                and _clean_text(ar.get('Due_Date'), '')[:10] <= next7_iso
            ]
            fund_summary = {
                'total_cash': ke_k['total_cash'],
                'free_cash': ke_k['free_unrestricted_cash'],
                'free_cash_basis': ke_k.get('free_cash_basis', 'total'),
                'emergency_target': ke_k['emergency_target'],
                'ar_pending': ke_k['ar_pending'],
                'oop_pending': ke_k['total_oop_pending'],
                'bounced_count': len(bounced_ars),
                'active_wallets_count': len(ke_snap['wallets']),
                'wallets': ke_snap['wallets'],
            }
            for bar in bounced_ars:
                hq_alerts.append({
                    'severity': 'danger',
                    'badge': 'Bounced PDC',
                    'title': f"{bar['Client_Name']} — {bar['Label']} (PHP {_safe_float(bar.get('Amount'), 0.0):,.2f})",
                    'detail': f"KE Shared receivable {bar['Receivable_ID']} marked Bounced. Follow up replacement & penalty fee.",
                    'link': '/consultancy/funds?scope=KE_SHARED&tab=receivables',
                    'link_label': 'Open AR',
                })
            for dar in due_soon_ars[:4]:
                dd = _clean_text(dar.get('Due_Date'), '')[:10]
                is_over = (dd < today_iso)
                hq_alerts.append({
                    'severity': 'danger' if is_over else 'warning',
                    'badge': 'AR Overdue' if is_over else 'AR Due Soon',
                    'title': f"{dar['Client_Name']} — {dar['Label']} (PHP {_safe_float(dar.get('Amount'), 0.0):,.2f})",
                    'detail': f"Due {dd} via {dar.get('Payment_Method', 'Bank Transfer')} (KE Shared Fund).",
                    'link': '/consultancy/funds?scope=KE_SHARED&tab=receivables',
                    'link_label': 'Clear AR',
                })
            if ke_k['total_oop_pending'] > 0:
                hq_alerts.append({
                    'severity': 'warning',
                    'badge': 'OOP Reimb.',
                    'title': f"PHP {ke_k['total_oop_pending']:,.2f} owed in partner out-of-pocket reimbursements",
                    'detail': 'Pending partner reimbursements inside KE Shared Fund journal.',
                    'link': '/consultancy/funds?scope=KE_SHARED&tab=pnl',
                    'link_label': 'Review',
                })
        except Exception:
            pass

        # ------------------------------------------------------------------
        # 2. PROPOSALS & CONTRACTS PIPELINE (Phase 2A)
        # ------------------------------------------------------------------
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Consultancy_Proposals'")
        if cur.fetchone():
            cur.execute("""
                SELECT Proposal_ID, Proposal_Code, Title, Engagement_Type, Status,
                       Client_Company, Total_Contract_Value, Valid_Until, Effective_Date, Issue_Date
                FROM Consultancy_Proposals
                ORDER BY Proposal_ID DESC
            """)
            prop_rows = [dict(r) for r in cur.fetchall()]
            recent_proposals = prop_rows[:5]
            open_props = [p for p in prop_rows if p.get('Status') in ('Draft', 'Sent')]
            signed_props = [p for p in prop_rows if p.get('Status') in ('Signed', 'Active')]
            retainers_active = [
                p for p in signed_props
                if _clean_text(p.get('Engagement_Type'), '').upper() == 'RETAINER'
            ]
            expiring_props = []
            for p in prop_rows:
                if p.get('Status') == 'Sent':
                    vu = _clean_text(p.get('Valid_Until'), '')[:10]
                    if vu and vu <= next7_iso:
                        expiring_props.append(p)
                        hq_alerts.append({
                            'severity': 'warning',
                            'badge': 'Quote Expiring',
                            'title': f"{p['Proposal_Code']} — {p['Client_Company']} (PHP {_safe_float(p.get('Total_Contract_Value'), 0.0):,.0f})",
                            'detail': f"Sent proposal valid until {vu}. Follow up client approval before expiry.",
                            'link': '/consultancy/proposals',
                            'link_label': 'Open Proposal',
                        })
            proposal_summary = {
                'total': len(prop_rows),
                'open_count': len(open_props),
                'open_value': round(sum(_safe_float(p.get('Total_Contract_Value'), 0.0) for p in open_props), 2),
                'active_signed_count': len(signed_props),
                'active_signed_value': round(sum(_safe_float(p.get('Total_Contract_Value'), 0.0) for p in signed_props), 2),
                'active_retainers': len(retainers_active),
                'expiring_soon': len(expiring_props),
            }

        # ------------------------------------------------------------------
        # 3. ACTIVE PROJECT CHECKLISTS (Phase 3)
        # ------------------------------------------------------------------
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Checklist_Projects'")
        if cur.fetchone():
            from routes.consultancy_checklists import _compute_project_summary
            cur.execute("SELECT * FROM Checklist_Projects ORDER BY CASE WHEN TRIM(COALESCE(Target_Launch_Date, '')) = '' THEN '9999-99-99' ELSE Target_Launch_Date END ASC, Project_ID DESC")
            all_chk = [_compute_project_summary(cur, r) for r in cur.fetchall()]
            active_checklists = [p for p in all_chk if p.get('Status') in ('Pre-Opening', 'In Training', 'Soft Opening')]
            checklist_summary = {
                'total_projects': len(all_chk),
                'active_count': len(active_checklists),
                'completed_count': sum(1 for p in all_chk if p.get('Status') == 'Completed'),
                'blocked_tasks': sum(p['stats']['blocked_items'] for p in active_checklists),
                'crit_preopen_open': sum(p['stats']['pre_open_crit_open'] for p in active_checklists),
            }
            for cp in active_checklists:
                if cp['stats']['blocked_items'] > 0:
                    hq_alerts.append({
                        'severity': 'danger',
                        'badge': 'Blocked Task',
                        'title': f"{cp['Client_Name']} ({cp['Project_Code']}) has {cp['stats']['blocked_items']} blocked task(s)",
                        'detail': f"Status: {cp['Status']} | Progress: {cp['stats']['progress_pct']:.0f}%. Resolve site or client blockers.",
                        'link': f"/consultancy/checklists/{cp['Project_ID']}",
                        'link_label': 'Fix Blockers',
                    })
                elif cp.get('Status') == 'Pre-Opening' and cp['stats']['pre_open_crit_open'] > 0:
                    hq_alerts.append({
                        'severity': 'warning',
                        'badge': 'Site Gate Open',
                        'title': f"{cp['Client_Name']} — {cp['stats']['pre_open_crit_open']} critical pre-opening item(s) pending",
                        'detail': f"Start: {cp.get('Start_Date') or 'TBD'} | Launch: {cp.get('Target_Launch_Date') or 'TBD'}. Verify Go/No-Go gate.",
                        'link': f"/consultancy/checklists/{cp['Project_ID']}",
                        'link_label': 'Check Gate',
                    })

        # ------------------------------------------------------------------
        # 4. NEXT 7 DAYS OF SHARED CALENDAR (Phase 3B)
        # ------------------------------------------------------------------
        try:
            from routes.consultancy_calendar import _collect_calendar_events
            raw_7d = _collect_calendar_events(cur, today_dt, next7_dt, include_pdc=_partner_has_perm(partner, 'funds'))
            for ev in raw_7d:
                if ev.get('status') == 'Cancelled':
                    continue
                d_iso = ev['date']
                if d_iso == today_iso:
                    ev['day_tag'] = 'TODAY'
                elif d_iso == tomorrow_iso:
                    ev['day_tag'] = 'TOMORROW'
                else:
                    try:
                        ev['day_tag'] = datetime.strptime(d_iso, '%Y-%m-%d').strftime('%a, %b %d')
                    except Exception:
                        ev['day_tag'] = d_iso
                next_7_events.append(ev)

            today_cal = [e for e in next_7_events if e['date'] == today_iso and e['source'] != 'KE_PDC_DUE']
            if today_cal:
                hq_alerts.append({
                    'severity': 'info',
                    'badge': 'Today',
                    'title': f"{len(today_cal)} scheduled engagement(s) on today's calendar",
                    'detail': '; '.join(e['title'] for e in today_cal[:2]) + (f" (+{len(today_cal) - 2} more)" if len(today_cal) > 2 else ''),
                    'link': f"/consultancy/calendar?month={today_dt.strftime('%Y-%m')}&view=agenda",
                    'link_label': 'View Today',
                })
        except Exception:
            pass
    finally:
        conn.close()

    filtered_alerts = []
    for _al in hq_alerts:
        _lnk = _al.get('link', '')
        if '/consultancy/funds' in _lnk and not _partner_has_perm(partner, 'funds'):
            continue
        if '/consultancy/proposals' in _lnk and not _partner_has_perm(partner, 'proposals'):
            continue
        if '/consultancy/checklists' in _lnk and not _partner_has_perm(partner, 'checklists'):
            continue
        if '/consultancy/calendar' in _lnk and not _partner_has_perm(partner, 'calendar'):
            continue
        filtered_alerts.append(_al)
    hq_alerts = filtered_alerts

    # Sort alerts: danger -> warning -> info
    sev_rank = {'danger': 0, 'warning': 1, 'info': 2}
    hq_alerts.sort(key=lambda a: sev_rank.get(a.get('severity', 'info'), 9))

    clients = _list_available_clients()
    active_recipes = [r for r in recipes if _clean_text(r.get('Status'), 'Active') == 'Active']
    menu_count = sum(1 for r in recipes if _clean_text(r.get('Recipe_Type'), 'MENU_ITEM') == 'MENU_ITEM')
    sub_count = sum(1 for r in recipes if _clean_text(r.get('Recipe_Type'), '') == 'SUB_RECIPE')
    priced_menu = [r for r in recipes if _safe_float(r.get('Target_Selling_Price'), 0.0) > 0]
    avg_fc_pct = round(sum(_safe_float(r.get('Food_Cost_Pct'), 0.0) for r in priced_menu) / len(priced_menu), 1) if priced_menu else 0.0

    kpis = {
        'total_recipes': len(recipes),
        'active_recipes': len(active_recipes),
        'menu_count': menu_count,
        'sub_count': sub_count,
        'pantry_count': pantry_count,
        'avg_food_cost_pct': avg_fc_pct,
        'total_clones': total_clones,
        'active_clients': len(clients),
    }

    return render_template(
        'consultancy_dashboard.html',
        partner=partner,
        active_nav='overview',
        kpis=kpis,
        fund_summary=fund_summary,
        proposal_summary=proposal_summary,
        checklist_summary=checklist_summary,
        active_checklists=active_checklists[:5],
        next_7_events=next_7_events[:10],
        next_7_total=len(next_7_events),
        hq_alerts=hq_alerts[:8],
        hq_alerts_total=len(hq_alerts),
        recent_proposals=recent_proposals,
        recent_recipes=recipes[:6],
        recent_clones=recent_clones,
        partners=partners,
        partners_map={p['Partner_ID']: p for p in partners},
        role_presets=ROLE_TIER_PRESETS,
        permission_defs=PARTNER_PERMISSION_DEFS,
        clients=clients,
        today_iso=today_iso,
        today_month=today_dt.strftime('%Y-%m'),
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', '')
    )


# ==============================================================================
# PARTNER USER MANAGEMENT
# ==============================================================================
@consultancy_bp.route('/partners', methods=['POST'])
def manage_partners():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'manage_partners'):
        return _hq_redir('/consultancy', error='Permission Denied: Managing Partner accounts & roles requires Super Admin permission.')

    action = _clean_text(request.form.get('action_type'), '')
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    def _collect_form_perms(role_tier_val):
        tier_c = _clean_text(role_tier_val, 'MANAGING_PARTNER').upper()
        if tier_c not in ROLE_TIER_PRESETS:
            tier_c = 'MANAGING_PARTNER'
        if tier_c == 'SUPER_ADMIN':
            return tier_c, {k: True for k in ALL_PERM_KEYS}
        checked = set(request.form.getlist('perms[]'))
        if checked or request.form.get('custom_perms_submitted') == 'yes':
            return tier_c, {k: (k in checked) for k in ALL_PERM_KEYS}
        return tier_c, dict(ROLE_TIER_PRESETS[tier_c]['perms'])

    conn = get_hq_connection()
    try:
        cur = conn.cursor()

        if action == 'add_partner':
            uname = _clean_text(request.form.get('username'), '').lower()
            dname = _clean_text(request.form.get('display_name'), '')
            role_tier, perms_dict = _collect_form_perms(request.form.get('role_tier', 'MANAGING_PARTNER'))
            role = _clean_text(request.form.get('role'), '') or ROLE_TIER_PRESETS[role_tier]['label']
            pwd = request.form.get('password') or ''

            if not uname or not dname or len(pwd) < 6:
                return _hq_redir('/consultancy', error='Username, Display Name, and a password of at least 6 characters are required.')

            cur.execute("SELECT Partner_ID FROM Partner_Users WHERE LOWER(Username) = ?", (uname,))
            if cur.fetchone():
                return _hq_redir('/consultancy', error=f"Partner username '{uname}' already exists.")

            pid = _next_seq_id(cur, 'Partner_Users', 'Partner_ID', 'PRT-', pad=3)
            cur.execute("""
                INSERT INTO Partner_Users (
                    Partner_ID, Username, Display_Name, Role, Role_Tier, Permissions_JSON, Password_Hash, Active, Created_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes', ?)
            """, (pid, uname, dname, role, role_tier, json.dumps(perms_dict), generate_password_hash(pwd), now_str))
            conn.commit()
            return _hq_redir('/consultancy', msg=f"Added partner account '{dname}' (@{uname}) as {ROLE_TIER_PRESETS[role_tier]['label']}.")

        elif action == 'edit_partner_permissions':
            target_pid = _clean_text(request.form.get('partner_id'), '')
            dname = _clean_text(request.form.get('display_name'), '')
            role_tier, perms_dict = _collect_form_perms(request.form.get('role_tier', 'MANAGING_PARTNER'))
            role = _clean_text(request.form.get('role'), '') or ROLE_TIER_PRESETS[role_tier]['label']

            cur.execute("SELECT Partner_ID, Display_Name, Role_Tier, Active FROM Partner_Users WHERE Partner_ID = ?", (target_pid,))
            row = cur.fetchone()
            if not row:
                return _hq_redir('/consultancy', error='Partner account not found.')

            if _clean_text(row['Role_Tier'], '').upper() == 'SUPER_ADMIN' and role_tier != 'SUPER_ADMIN':
                cur.execute("SELECT COUNT(*) FROM Partner_Users WHERE UPPER(Role_Tier) = 'SUPER_ADMIN' AND UPPER(Active) = 'YES' AND Partner_ID != ?", (target_pid,))
                if int(cur.fetchone()[0] or 0) == 0:
                    return _hq_redir('/consultancy', error='System Protection: You cannot demote the last active Super Admin account.')

            cur.execute("""
                UPDATE Partner_Users
                SET Display_Name = ?, Role = ?, Role_Tier = ?, Permissions_JSON = ?
                WHERE Partner_ID = ?
            """, (dname or row['Display_Name'], role, role_tier, json.dumps(perms_dict), target_pid))
            conn.commit()
            return _hq_redir('/consultancy', msg=f"Updated role & module permissions for '{dname or row['Display_Name']}' ({ROLE_TIER_PRESETS[role_tier]['label']}).")

        elif action == 'change_password':
            target_pid = _clean_text(request.form.get('partner_id'), '')
            new_pwd = request.form.get('new_password') or ''
            if not target_pid or len(new_pwd) < 6:
                return _hq_redir('/consultancy', error='New password must be at least 6 characters.')

            cur.execute(
                "UPDATE Partner_Users SET Password_Hash = ? WHERE Partner_ID = ?",
                (generate_password_hash(new_pwd), target_pid)
            )
            conn.commit()
            return _hq_redir('/consultancy', msg=f"Password updated for {target_pid}.")

        elif action == 'toggle_partner':
            target_pid = _clean_text(request.form.get('partner_id'), '')
            if target_pid == partner['partner_id']:
                return _hq_redir('/consultancy', error='You cannot deactivate your own active partner account.')

            cur.execute("SELECT Active, Display_Name, Role_Tier FROM Partner_Users WHERE Partner_ID = ?", (target_pid,))
            row = cur.fetchone()
            if not row:
                return _hq_redir('/consultancy', error='Partner account not found.')

            new_state = 'No' if _clean_text(row['Active'], 'Yes').upper() == 'YES' else 'Yes'
            if new_state == 'No' and _clean_text(row['Role_Tier'], '').upper() == 'SUPER_ADMIN':
                cur.execute("SELECT COUNT(*) FROM Partner_Users WHERE UPPER(Role_Tier) = 'SUPER_ADMIN' AND UPPER(Active) = 'YES' AND Partner_ID != ?", (target_pid,))
                if int(cur.fetchone()[0] or 0) == 0:
                    return _hq_redir('/consultancy', error='System Protection: Cannot disable the last active Super Admin account.')

            cur.execute("UPDATE Partner_Users SET Active = ? WHERE Partner_ID = ?", (new_state, target_pid))
            conn.commit()
            return _hq_redir('/consultancy', msg=f"Updated '{row['Display_Name']}' status to {'Active' if new_state == 'Yes' else 'Disabled'}.", alert_type='warning')

        return _hq_redir('/consultancy', error='Unsupported partner action.')
    finally:
        conn.close()


# ==============================================================================
# MASTER CATEGORIES CRUD (MENU & PANTRY SCOPES WITH CASCADE RENAME)
# ==============================================================================
@consultancy_bp.route('/categories', methods=['POST'])
def manage_master_categories():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    action = _clean_text(request.form.get('action_type'), '')
    return_view = _clean_text(request.form.get('return_view'), 'recipes').lower()
    if return_view not in ('recipes', 'pantry'):
        return_view = 'recipes'
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = get_hq_connection()
    conn.isolation_level = None
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        if action == 'add_category':
            cat_name = _clean_text(request.form.get('category_name'), '')
            scope = _clean_text(request.form.get('scope'), 'MENU').upper()
            if scope not in ('MENU', 'PANTRY') or not cat_name:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='Category name and valid scope are required.', extra_params={'view': return_view})

            cur.execute(
                "SELECT Category_ID FROM Master_Categories WHERE LOWER(Category_Name) = ? AND UPPER(Scope) = ?",
                (cat_name.lower(), scope)
            )
            if cur.fetchone():
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error=f"Category '{cat_name}' already exists under {scope}.", extra_params={'view': return_view})

            _register_master_category(cur, cat_name, scope, now_str)
            conn.execute("COMMIT")
            return _hq_redir('/consultancy/recipes', msg=f"Added {scope.title()} category '{cat_name}'.", extra_params={'view': return_view})

        elif action == 'rename_category':
            cat_id = _clean_text(request.form.get('category_id'), '')
            new_name = _clean_text(request.form.get('new_name'), '')
            if not cat_id or not new_name:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='New category name is required.', extra_params={'view': return_view})

            cur.execute("SELECT Category_Name, Scope FROM Master_Categories WHERE Category_ID = ?", (cat_id,))
            row = cur.fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='Category not found.', extra_params={'view': return_view})

            old_name = row['Category_Name']
            scope = _clean_text(row['Scope'], 'MENU').upper()

            cur.execute(
                "SELECT Category_ID FROM Master_Categories WHERE LOWER(Category_Name) = ? AND UPPER(Scope) = ? AND Category_ID != ?",
                (new_name.lower(), scope, cat_id)
            )
            if cur.fetchone():
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error=f"Another {scope.title()} category named '{new_name}' already exists.", extra_params={'view': return_view})

            cur.execute("UPDATE Master_Categories SET Category_Name = ? WHERE Category_ID = ?", (new_name, cat_id))
            if scope == 'MENU':
                cur.execute("UPDATE Master_Recipes SET Category = ? WHERE LOWER(Category) = ?", (new_name, old_name.lower()))
            else:
                cur.execute("UPDATE Master_Ingredients SET Category = ? WHERE LOWER(Category) = ?", (new_name, old_name.lower()))
                cur.execute("UPDATE Master_Recipe_Ingredients SET Ingredient_Category = ? WHERE LOWER(Ingredient_Category) = ?", (new_name, old_name.lower()))

            conn.execute("COMMIT")
            return _hq_redir('/consultancy/recipes', msg=f"Renamed '{old_name}' to '{new_name}' across all linked records.", extra_params={'view': return_view})

        elif action == 'delete_category':
            cat_id = _clean_text(request.form.get('category_id'), '')
            cur.execute("SELECT Category_Name FROM Master_Categories WHERE Category_ID = ?", (cat_id,))
            row = cur.fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='Category not found.', extra_params={'view': return_view})
            cur.execute("DELETE FROM Master_Categories WHERE Category_ID = ?", (cat_id,))
            conn.execute("COMMIT")
            return _hq_redir('/consultancy/recipes', msg=f"Removed category '{row['Category_Name']}' from Master Categories list.", alert_type='warning', extra_params={'view': return_view})

        conn.execute("ROLLBACK")
        return _hq_redir('/consultancy/recipes', error=f"Unsupported category action: {action}", extra_params={'view': return_view})
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Category error: {str(exc)}", extra_params={'view': return_view})
    finally:
        conn.close()


# ==============================================================================
# MASTER INGREDIENT PANTRY CRUD + CASCADING PRICE RECALCULATION
# ==============================================================================
@consultancy_bp.route('/pantry', methods=['POST'])
def manage_master_pantry():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    action = _clean_text(request.form.get('action_type'), '')
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    actor = partner['display_name']

    conn = get_hq_connection()
    conn.isolation_level = None
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        if action in ('add_pantry_item', 'edit_pantry_item'):
            ing_id = _clean_text(request.form.get('master_ing_id'), '')
            name = _clean_text(request.form.get('ingredient_name'), '')
            brand = _clean_text(request.form.get('brand'), '')
            category = _clean_text(request.form.get('category'), 'General') or 'General'
            unit = _normalize_unit(request.form.get('unit'), 'g')
            purchase_unit = _clean_text(request.form.get('purchase_unit'), 'Pack') or 'Pack'
            pack_size = max(0.0001, _safe_float(request.form.get('pack_size'), 1.0))
            pack_cost = max(0.0, _safe_float(request.form.get('pack_cost'), 0.0))
            yield_pct = max(1.0, min(100.0, _safe_float(request.form.get('yield_pct'), 100.0)))
            unit_cost = max(0.0, _safe_float(request.form.get('unit_cost'), 0.0))
            supplier = _clean_text(request.form.get('supplier'), '')
            notes = _clean_text(request.form.get('notes'), '')

            if not name:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='Ingredient Name is required.', extra_params={'view': 'pantry'})

            ep_usable_qty = pack_size * (yield_pct / 100.0)
            if pack_cost > 0 and ep_usable_qty > 0 and (unit_cost <= 0 or request.form.get('cost_basis', 'pack') == 'pack'):
                unit_cost = pack_cost / ep_usable_qty
            elif unit_cost > 0 and pack_cost <= 0:
                pack_cost = round(unit_cost * ep_usable_qty, 2)

            _register_master_category(cur, category, 'PANTRY', now_str)

            if action == 'add_pantry_item':
                cur.execute(
                    "SELECT Master_Ing_ID FROM Master_Ingredients WHERE LOWER(Ingredient_Name) = ? AND LOWER(Brand) = ?",
                    (name.lower(), brand.lower())
                )
                if cur.fetchone():
                    conn.execute("ROLLBACK")
                    return _hq_redir(
                        '/consultancy/recipes',
                        error=f"'{name}' ({brand or 'Unbranded'}) already exists in your Master Pantry.",
                        extra_params={'view': 'pantry'}
                    )
                ing_id = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                cur.execute("""
                    INSERT INTO Master_Ingredients (
                        Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                        Pack_Size, Pack_Cost, Yield_Pct, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ing_id, name, brand, category, unit, purchase_unit,
                    round(pack_size, 4), round(pack_cost, 2), round(yield_pct, 1), round(unit_cost, 6),
                    supplier, notes, actor, now_str
                ))
                recalc_cnt = _recalculate_all_master_recipes(cur, touched_pantry_ids={ing_id})
                conn.execute("COMMIT")
                yield_tag = f" (EP @ {yield_pct:g}% yield)" if yield_pct < 99.95 else ""
                suffix = f" Auto-updated {recalc_cnt} matching master recipe(s)." if recalc_cnt > 0 else ""
                return _hq_redir(
                    '/consultancy/recipes',
                    msg=f"Added '{name}' ({ing_id}) to Master Pantry at PHP {unit_cost:.4f}/{unit}{yield_tag}.{suffix}",
                    extra_params={'view': 'pantry'}
                )
            else:
                cur.execute("SELECT Master_Ing_ID FROM Master_Ingredients WHERE Master_Ing_ID = ?", (ing_id,))
                if not cur.fetchone():
                    conn.execute("ROLLBACK")
                    return _hq_redir('/consultancy/recipes', error=f"Pantry item {ing_id} not found.", extra_params={'view': 'pantry'})

                cur.execute("""
                    UPDATE Master_Ingredients
                    SET Ingredient_Name = ?, Brand = ?, Category = ?, Unit = ?, Purchase_Unit = ?,
                        Pack_Size = ?, Pack_Cost = ?, Yield_Pct = ?, Unit_Cost = ?, Supplier = ?, Notes = ?,
                        Updated_By = ?, Updated_At = ?
                    WHERE Master_Ing_ID = ?
                """, (
                    name, brand, category, unit, purchase_unit,
                    round(pack_size, 4), round(pack_cost, 2), round(yield_pct, 1), round(unit_cost, 6),
                    supplier, notes, actor, now_str, ing_id
                ))
                recalc_cnt = _recalculate_all_master_recipes(cur, touched_pantry_ids={ing_id})
                conn.execute("COMMIT")
                yield_tag = f" (EP @ {yield_pct:g}% yield)" if yield_pct < 99.95 else ""
                return _hq_redir(
                    '/consultancy/recipes',
                    msg=f"Updated '{name}' to PHP {unit_cost:.4f}/{unit}{yield_tag}. Automatically recalculated {recalc_cnt} linked master recipe(s).",
                    extra_params={'view': 'pantry'}
                )

        elif action == 'delete_pantry_item':
            ing_id = _clean_text(request.form.get('master_ing_id'), '')
            cur.execute("SELECT Ingredient_Name FROM Master_Ingredients WHERE Master_Ing_ID = ?", (ing_id,))
            row = cur.fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error='Pantry item not found.', extra_params={'view': 'pantry'})
            cur.execute("UPDATE Master_Recipe_Ingredients SET Master_Ing_ID = '' WHERE Master_Ing_ID = ?", (ing_id,))
            cur.execute("DELETE FROM Master_Ingredients WHERE Master_Ing_ID = ?", (ing_id,))
            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Removed '{row['Ingredient_Name']}' from Master Pantry (existing recipes kept their last saved cost).",
                alert_type='warning',
                extra_params={'view': 'pantry'}
            )

        elif action == 'sync_recipes_to_pantry':
            cur.execute("SELECT * FROM Master_Ingredients")
            existing_map = {
                (_clean_text(r['Ingredient_Name'], '').lower(), _clean_text(r['Brand'], '').lower()): r['Master_Ing_ID']
                for r in cur.fetchall()
            }
            cur.execute("SELECT * FROM Master_Recipe_Ingredients WHERE UPPER(COALESCE(Source_Type, 'INGREDIENT')) = 'INGREDIENT'")
            created_pantry = 0
            linked_lines = 0
            for ln in [dict(r) for r in cur.fetchall()]:
                nm = _clean_text(ln.get('Ingredient_Name'), '')
                br = _clean_text(ln.get('Brand'), '')
                if not nm:
                    continue
                key = (nm.lower(), br.lower())
                if key not in existing_map:
                    new_mid = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                    u_cost = max(0.0, _safe_float(ln.get('Ref_Unit_Cost'), 0.0))
                    p_size = max(0.0001, _safe_float(ln.get('Ref_Pack_Size'), 1.0))
                    p_cost = max(0.0, _safe_float(ln.get('Ref_Pack_Cost'), round(u_cost * p_size, 2)))
                    p_cat = _clean_text(ln.get('Ingredient_Category'), 'General') or 'General'
                    _register_master_category(cur, p_cat, 'PANTRY', now_str)
                    cur.execute("""
                        INSERT INTO Master_Ingredients (
                            Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                            Pack_Size, Pack_Cost, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'Imported from existing master recipes', ?, ?)
                    """, (
                        new_mid, nm, br, p_cat,
                        _normalize_unit(ln.get('Unit'), 'g'),
                        _clean_text(ln.get('Ref_Purchase_Unit'), 'Pack') or 'Pack',
                        round(p_size, 4), round(p_cost, 2), round(u_cost, 6),
                        actor, now_str
                    ))
                    existing_map[key] = new_mid
                    created_pantry += 1

                if _clean_text(ln.get('Master_Ing_ID'), '') != existing_map[key]:
                    cur.execute(
                        "UPDATE Master_Recipe_Ingredients SET Master_Ing_ID = ? WHERE Line_ID = ?",
                        (existing_map[key], ln['Line_ID'])
                    )
                    linked_lines += 1

            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Pantry Sync Complete: Added {created_pantry} new pantry ingredient(s) and linked {linked_lines} recipe line(s).",
                extra_params={'view': 'pantry'}
            )

        conn.execute("ROLLBACK")
        return _hq_redir('/consultancy/recipes', error=f"Unsupported pantry action: {action}", extra_params={'view': 'pantry'})
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Pantry database error: {str(exc)}", extra_params={'view': 'pantry'})
    finally:
        conn.close()


# ==============================================================================
# 4-FILE EXCEL EXPORT (MATCHES CLIENT SETTINGS BULK SYNC FORMAT 1-TO-1)
# ==============================================================================
@consultancy_bp.route('/recipes/export-excel', methods=['POST'])
def export_master_excel():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    export_target = _clean_text(request.form.get('export_target'), 'ingredients').lower()
    if export_target not in ('ingredients', 'products', 'recipes', 'prep_recipes'):
        return _hq_redir('/consultancy/recipes', error='Invalid export target selected.')

    selected_ids = {str(x).strip() for x in request.form.getlist('selected_ids[]') if str(x).strip()}
    date_tag = datetime.now().strftime('%Y%m%d')

    conn = get_hq_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM Master_Ingredients ORDER BY Category ASC, Ingredient_Name ASC")
        all_pantry = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM Master_Recipes ORDER BY Category ASC, Parent_Item ASC, Recipe_Name ASC, Variant_Name ASC")
        all_recipes = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM Master_Recipe_Ingredients ORDER BY Line_ID ASC")
        all_lines = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    lines_by_recipe = {}
    for ln in all_lines:
        lines_by_recipe.setdefault(ln['Recipe_ID'], []).append(ln)

    if selected_ids:
        active_recipe_ids = set(selected_ids)
        changed = True
        while changed:
            changed = False
            for rid in list(active_recipe_ids):
                for ln in lines_by_recipe.get(rid, []):
                    sid = _clean_text(ln.get('Linked_Sub_Recipe_ID'), '')
                    if sid and sid not in active_recipe_ids:
                        active_recipe_ids.add(sid)
                        changed = True
        scoped_recipes = [r for r in all_recipes if r['Recipe_ID'] in active_recipe_ids]
        used_pantry_ids = {
            _clean_text(ln.get('Master_Ing_ID'), '')
            for r in scoped_recipes for ln in lines_by_recipe.get(r['Recipe_ID'], [])
            if _clean_text(ln.get('Master_Ing_ID'), '')
        }
        used_ing_names = {
            _clean_text(ln.get('Ingredient_Name'), '').lower()
            for r in scoped_recipes for ln in lines_by_recipe.get(r['Recipe_ID'], [])
            if _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper() == 'INGREDIENT'
        }
        scoped_pantry = [
            p for p in all_pantry
            if p['Master_Ing_ID'] in used_pantry_ids or _clean_text(p['Ingredient_Name'], '').lower() in used_ing_names
        ]
    else:
        scoped_recipes = all_recipes
        scoped_pantry = all_pantry

    menu_recipes = [r for r in scoped_recipes if _clean_text(r.get('Recipe_Type'), 'MENU_ITEM').upper() != 'SUB_RECIPE']
    sub_recipes = [r for r in scoped_recipes if _clean_text(r.get('Recipe_Type'), 'MENU_ITEM').upper() == 'SUB_RECIPE']

    ing_export_id_map = {}
    ing_export_rows = []
    seq_ing = 1
    for p in scoped_pantry:
        eid = f"ING{seq_ing:03d}"
        seq_ing += 1
        ing_export_id_map[p['Master_Ing_ID']] = eid
        ing_export_id_map[f"name::{_clean_text(p['Ingredient_Name'], '').lower()}"] = eid
        ing_export_rows.append({
            'Ingredient_ID': eid,
            'Ingredient_Name': p['Ingredient_Name'],
            'Unit': _normalize_unit(p.get('Unit'), 'g'),
            'Category': p.get('Category') or 'General',
            'Ingredient_Type': 'RAW',
            'Current_Stock': 0.0,
            'Min_Stock': 0.0,
            'Purchase_Cost': round(_safe_float(p.get('Pack_Cost'), 0.0), 5),
            'Pack_Size': round(_safe_float(p.get('Pack_Size'), 1.0), 4),
            'Cost_Per_Unit': round(_safe_float(p.get('Unit_Cost'), 0.0), 6),
            'Active': 'Yes',
            'Purchase_Unit': p.get('Purchase_Unit') or 'Pack'
        })

    sub_export_id_map = {}
    for sr in sub_recipes:
        eid = f"ING{seq_ing:03d}"
        seq_ing += 1
        sub_export_id_map[sr['Recipe_ID']] = eid
        sub_name = _format_product_display_name(sr['Recipe_Name'], sr.get('Variant_Name', ''))
        b_yield = max(0.001, _safe_float(sr.get('Batch_Yield'), 1.0))
        u_cost = round(_safe_float(sr.get('Total_Cost'), 0.0) / b_yield, 6)
        ing_export_rows.append({
            'Ingredient_ID': eid,
            'Ingredient_Name': sub_name,
            'Unit': _normalize_unit(sr.get('Yield_Unit'), 'g'),
            'Category': sr.get('Category') or 'Prep',
            'Ingredient_Type': 'PREPPED',
            'Current_Stock': 0.0,
            'Min_Stock': 0.0,
            'Purchase_Cost': 0.0,
            'Pack_Size': 1.0,
            'Cost_Per_Unit': u_cost,
            'Active': 'Yes',
            'Purchase_Unit': _normalize_unit(sr.get('Yield_Unit'), 'g')
        })

    prod_export_id_map = {}
    prod_export_rows = []
    for idx, mr in enumerate(menu_recipes, start=1):
        pid = f"PROD{idx:03d}"
        prod_export_id_map[mr['Recipe_ID']] = pid
        variant = _clean_text(mr.get('Variant_Name'), '') or 'Regular'
        parent = _clean_text(mr.get('Parent_Item'), '') or mr['Recipe_Name']
        prod_name = _format_product_display_name(mr['Recipe_Name'], variant)
        sell_p = round(_safe_float(mr.get('Target_Selling_Price'), 0.0), 2)
        cost_p = round(_safe_float(mr.get('Total_Cost'), 0.0), 2)
        profit_m = round(sell_p - cost_p, 2) if sell_p > 0 else 0.0
        margin_pct = round((profit_m / sell_p) * 100.0, 2) if sell_p > 0 else 0.0
        prod_export_rows.append({
            'Product_ID': pid,
            'Product_Name': prod_name,
            'Parent_Item': parent,
            'Variant_Name': variant,
            'Category': mr.get('Category') or 'General',
            'Selling_Price': sell_p,
            'Cost_Price': cost_p,
            'Margin_Percentage': margin_pct,
            'Active': 'Yes' if _clean_text(mr.get('Status'), 'Active') != 'Archived' else 'No',
            'Profit_Margin': profit_m
        })

    ref_lists = None
    proc_df = None

    if export_target == 'ingredients':
        cols = ['Ingredient_ID', 'Ingredient_Name', 'Unit', 'Category', 'Ingredient_Type', 'Current_Stock', 'Min_Stock', 'Purchase_Cost', 'Pack_Size', 'Cost_Per_Unit', 'Active', 'Purchase_Unit']
        df = pd.DataFrame(ing_export_rows, columns=cols)

    elif export_target == 'products':
        cols = ['Product_ID', 'Product_Name', 'Parent_Item', 'Variant_Name', 'Category', 'Selling_Price', 'Cost_Price', 'Margin_Percentage', 'Active', 'Profit_Margin']
        df = pd.DataFrame(prod_export_rows, columns=cols)

    elif export_target == 'recipes':
        rec_rows = []
        proc_rows = []
        for mr in menu_recipes:
            pid = prod_export_id_map[mr['Recipe_ID']]
            prod_name = _format_product_display_name(mr['Recipe_Name'], mr.get('Variant_Name', ''))
            for ln in lines_by_recipe.get(mr['Recipe_ID'], []):
                if _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper() == 'SUB_RECIPE':
                    eid = sub_export_id_map.get(_clean_text(ln.get('Linked_Sub_Recipe_ID'), ''), '')
                else:
                    eid = (
                        ing_export_id_map.get(_clean_text(ln.get('Master_Ing_ID'), ''), '')
                        or ing_export_id_map.get(f"name::{_clean_text(ln.get('Ingredient_Name'), '').lower()}", '')
                    )
                rec_rows.append({
                    'Product_ID': pid,
                    'Product_Name': prod_name,
                    'Ingredient_ID': eid,
                    'Ingredient_Name': ln['Ingredient_Name'],
                    'Quantity_Required': round(_safe_float(ln.get('Quantity'), 0.0), 4),
                    'Unit': _normalize_unit(ln.get('Unit'), 'g'),
                    'Prep_Notes': _clean_text(ln.get('Prep_Note'), '')
                })

            steps = [s.strip() for s in (mr.get('Prep_Procedures') or '').splitlines() if s.strip()]
            desc_val = _clean_text(mr.get('Plating_Guide'), '')
            if steps:
                for s_idx, step_txt in enumerate(steps, start=1):
                    proc_rows.append({
                        'Product_ID': pid if s_idx == 1 else '',
                        'Product_Name': prod_name if s_idx == 1 else '',
                        'Description': desc_val if s_idx == 1 else '',
                        'Step_No': s_idx,
                        'Instruction': step_txt
                    })
            elif desc_val:
                proc_rows.append({
                    'Product_ID': pid,
                    'Product_Name': prod_name,
                    'Description': desc_val,
                    'Step_No': 1,
                    'Instruction': ''
                })

        df = pd.DataFrame(rec_rows, columns=['Product_ID', 'Product_Name', 'Ingredient_ID', 'Ingredient_Name', 'Quantity_Required', 'Unit', 'Prep_Notes'])
        proc_df = pd.DataFrame(proc_rows, columns=['Product_ID', 'Product_Name', 'Description', 'Step_No', 'Instruction'])
        ref_lists = {
            'Products': sorted(list({r['Product_Name'] for r in prod_export_rows})),
            'Ingredients': sorted(list({r['Ingredient_Name'] for r in ing_export_rows}))
        }

    else:
        prep_rows = []
        proc_rows = []
        for sr in sub_recipes:
            prepped_id = sub_export_id_map[sr['Recipe_ID']]
            prepped_name = _format_product_display_name(sr['Recipe_Name'], sr.get('Variant_Name', ''))
            b_yield = max(0.001, _safe_float(sr.get('Batch_Yield'), 1.0))
            for ln in lines_by_recipe.get(sr['Recipe_ID'], []):
                if _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper() == 'SUB_RECIPE':
                    raw_id = sub_export_id_map.get(_clean_text(ln.get('Linked_Sub_Recipe_ID'), ''), '')
                else:
                    raw_id = (
                        ing_export_id_map.get(_clean_text(ln.get('Master_Ing_ID'), ''), '')
                        or ing_export_id_map.get(f"name::{_clean_text(ln.get('Ingredient_Name'), '').lower()}", '')
                    )
                prep_rows.append({
                    'Prepped_ID': prepped_id,
                    'Prepped_Name': prepped_name,
                    'Raw_Ingredient_ID': raw_id,
                    'Raw_Ingredient_Name': ln['Ingredient_Name'],
                    'Quantity_Required': round(_safe_float(ln.get('Quantity'), 0.0), 4),
                    'Unit': _normalize_unit(ln.get('Unit'), 'g'),
                    'Batch_Yield': b_yield,
                    'Prep_Notes': _clean_text(ln.get('Prep_Note'), '')
                })

            steps = [s.strip() for s in (sr.get('Prep_Procedures') or '').splitlines() if s.strip()]
            st_loc = _clean_text(sr.get('Storage_Location'), '') or _clean_text(sr.get('Storage_Shelf_Life'), '')
            sh_life = _clean_text(sr.get('Shelf_Life'), '')
            p_time = _clean_text(sr.get('Prep_Time'), '')
            if steps:
                for s_idx, step_txt in enumerate(steps, start=1):
                    proc_rows.append({
                        'Prepped_ID': prepped_id if s_idx == 1 else '',
                        'Prepped_Name': prepped_name if s_idx == 1 else '',
                        'Storage': st_loc if s_idx == 1 else '',
                        'Shelf_Life': sh_life if s_idx == 1 else '',
                        'Prep_Time': p_time if s_idx == 1 else '',
                        'Step_No': s_idx,
                        'Instruction': step_txt
                    })
            elif st_loc or sh_life or p_time:
                proc_rows.append({
                    'Prepped_ID': prepped_id,
                    'Prepped_Name': prepped_name,
                    'Storage': st_loc,
                    'Shelf_Life': sh_life,
                    'Prep_Time': p_time,
                    'Step_No': 1,
                    'Instruction': ''
                })

        df = pd.DataFrame(prep_rows, columns=['Prepped_ID', 'Prepped_Name', 'Raw_Ingredient_ID', 'Raw_Ingredient_Name', 'Quantity_Required', 'Unit', 'Batch_Yield', 'Prep_Notes'])
        proc_df = pd.DataFrame(proc_rows, columns=['Prepped_ID', 'Prepped_Name', 'Storage', 'Shelf_Life', 'Prep_Time', 'Step_No', 'Instruction'])
        ref_lists = {
            'Prepped_Items': sorted(list({r['Ingredient_Name'] for r in ing_export_rows if r['Ingredient_Type'] == 'PREPPED'})),
            'Raw_Ingredients': sorted(list({r['Ingredient_Name'] for r in ing_export_rows if r['Ingredient_Type'] == 'RAW'}))
        }

    buffer = build_styled_excel_buffer(df, export_target, ref_lists=ref_lists, procedures_df=proc_df)
    scope_suffix = 'selected' if selected_ids else 'master'
    filename = f"export_{export_target}_{scope_suffix}_{date_tag}.xlsx"
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


# ==============================================================================
# 4-FILE EXCEL / CSV IMPORT INTO CONSULTANCY HQ (CLIENT EXPORT COMPATIBLE)
# ==============================================================================
@consultancy_bp.route('/recipes/import-excel', methods=['POST'])
def import_master_excel():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    import_target = _clean_text(request.form.get('import_target'), 'ingredients').lower()
    dup_policy = _clean_text(request.form.get('duplicate_policy'), 'update_existing').lower()
    if dup_policy not in ('skip_existing', 'update_existing'):
        dup_policy = 'update_existing'

    uploaded_file = request.files.get('excel_file')
    return_view = 'pantry' if import_target == 'ingredients' else 'recipes'

    if not uploaded_file or not uploaded_file.filename:
        return _hq_redir('/consultancy/recipes', error='Select an .xlsx or .csv file to import.', extra_params={'view': return_view})

    raw_bytes = uploaded_file.stream.read()
    fname_lower = uploaded_file.filename.lower()
    is_excel = fname_lower.endswith(('.xlsx', '.xls'))

    try:
        if is_excel:
            xls = pd.ExcelFile(io.BytesIO(raw_bytes))
            data_sheet = next((s for s in xls.sheet_names if str(s).strip().lower() == 'data'), xls.sheet_names[0])
            df = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=data_sheet).dropna(how='all')
            proc_sheet = next((s for s in xls.sheet_names if str(s).strip().lower() == 'procedures'), None)
            proc_df = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=proc_sheet).dropna(how='all') if proc_sheet else pd.DataFrame()
        else:
            decoded_text = None
            for enc in ['utf-8-sig', 'utf-8', 'cp1252', 'latin-1']:
                try:
                    decoded_text = raw_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            decoded_text = decoded_text or raw_bytes.decode('utf-8', errors='replace')
            df = pd.read_csv(io.StringIO(decoded_text, newline=None)).dropna(how='all')
            proc_df = pd.DataFrame()
    except Exception as exc:
        return _hq_redir('/consultancy/recipes', error=f"Could not read file: {str(exc)}", extra_params={'view': return_view})

    if df.empty and proc_df.empty:
        return _hq_redir('/consultancy/recipes', error='The uploaded file has no data rows.', extra_params={'view': return_view})

    col_map = {str(c).lower().strip().replace(' ', '_'): c for c in df.columns}
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    actor = partner['display_name']

    conn = get_hq_connection()
    conn.isolation_level = None
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        if import_target == 'ingredients':
            name_c = col_map.get('ingredient_name') or col_map.get('name')
            brand_c = col_map.get('brand')
            unit_c = col_map.get('unit') or col_map.get('uom')
            cat_c = col_map.get('category')
            type_c = col_map.get('ingredient_type') or col_map.get('type')
            pcost_c = col_map.get('purchase_cost') or col_map.get('pack_cost')
            psize_c = col_map.get('pack_size')
            ucost_c = col_map.get('cost_per_unit') or col_map.get('unit_cost')
            punit_c = col_map.get('purchase_unit')
            supp_c = col_map.get('supplier')

            if not name_c:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error="Missing required column 'Ingredient_Name'.", extra_params={'view': 'pantry'})

            raw_added = raw_updated = raw_skipped = prep_created = 0

            for _, row in df.iterrows():
                nm = _clean_text(row.get(name_c), '')
                if not nm:
                    continue
                br = _clean_text(row.get(brand_c), '') if brand_c else ''
                unit_v = _normalize_unit(row.get(unit_c) if unit_c else 'g', 'g')
                cat_v = _clean_text(row.get(cat_c), 'General') if cat_c else 'General'
                cat_v = cat_v or 'General'
                ing_type = _clean_text(row.get(type_c), 'RAW').upper() if type_c else 'RAW'

                if ing_type == 'PREPPED':
                    _register_master_category(cur, cat_v, 'MENU', now_str)
                    cur.execute(
                        "SELECT Recipe_ID FROM Master_Recipes WHERE UPPER(Recipe_Type) = 'SUB_RECIPE' AND LOWER(Recipe_Name) = ?",
                        (nm.lower(),)
                    )
                    if not cur.fetchone():
                        rid = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                        cur.execute("""
                            INSERT INTO Master_Recipes (
                                Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                                Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                                Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                                Status, Created_By, Updated_By, Created_At, Updated_At
                            ) VALUES (?, ?, ?, 'Regular', ?, 'SUB_RECIPE', '1 batch', 1.0, ?, 0.0, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, 'Active', ?, ?, ?, ?)
                        """, (rid, nm, nm, cat_v, unit_v, actor, actor, now_str, now_str))
                        prep_created += 1
                    continue

                _register_master_category(cur, cat_v, 'PANTRY', now_str)
                p_size = max(0.0001, _safe_float(row.get(psize_c) if psize_c else 1.0, 1.0))
                p_cost = max(0.0, _safe_float(row.get(pcost_c) if pcost_c else 0.0, 0.0))
                u_cost = max(0.0, _safe_float(row.get(ucost_c) if ucost_c else 0.0, 0.0))
                if p_cost > 0 and p_size > 0 and (u_cost <= 0 or abs(u_cost - (p_cost / p_size)) > 0.0005):
                    u_cost = p_cost / p_size
                elif u_cost > 0 and p_cost <= 0:
                    p_cost = round(u_cost * p_size, 2)
                p_unit = _clean_text(row.get(punit_c), 'Pack') if punit_c else 'Pack'
                p_unit = p_unit or 'Pack'
                supp = _clean_text(row.get(supp_c), '') if supp_c else ''

                cur.execute(
                    "SELECT Master_Ing_ID FROM Master_Ingredients WHERE LOWER(Ingredient_Name) = ? AND LOWER(Brand) = ?",
                    (nm.lower(), br.lower())
                )
                ex = cur.fetchone()
                if ex:
                    if dup_policy == 'skip_existing':
                        raw_skipped += 1
                    else:
                        cur.execute("""
                            UPDATE Master_Ingredients
                            SET Category = ?, Unit = ?, Purchase_Unit = ?, Pack_Size = ?,
                                Pack_Cost = ?, Unit_Cost = ?, Supplier = ?, Updated_By = ?, Updated_At = ?
                            WHERE Master_Ing_ID = ?
                        """, (cat_v, unit_v, p_unit, round(p_size, 4), round(p_cost, 2), round(u_cost, 6), supp, actor, now_str, ex['Master_Ing_ID']))
                        raw_updated += 1
                else:
                    mid = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                    cur.execute("""
                        INSERT INTO Master_Ingredients (
                            Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                            Pack_Size, Pack_Cost, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Imported from Excel', ?, ?)
                    """, (mid, nm, br, cat_v, unit_v, p_unit, round(p_size, 4), round(p_cost, 2), round(u_cost, 6), supp, actor, now_str))
                    raw_added += 1

            _recalculate_all_master_recipes(cur, touched_pantry_ids=None)
            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Pantry Import Complete: {raw_added} raw added, {raw_updated} updated, {raw_skipped} skipped, and {prep_created} Prepped Sub-Recipe header(s) prepared.",
                extra_params={'view': 'pantry'}
            )

        elif import_target == 'products':
            pname_c = col_map.get('product_name') or col_map.get('name')
            parent_c = col_map.get('parent_item')
            var_c = col_map.get('variant_name')
            cat_c = col_map.get('category')
            price_c = col_map.get('selling_price') or col_map.get('target_selling_price')
            active_c = col_map.get('active')

            if not pname_c and not parent_c:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error="Missing 'Product_Name' or 'Parent_Item' column.")

            added = updated = skipped = 0
            for _, row in df.iterrows():
                raw_pname = _clean_text(row.get(pname_c), '') if pname_c else ''
                raw_parent = _clean_text(row.get(parent_c), '') if parent_c else ''
                raw_var = _clean_text(row.get(var_c), '') if var_c else ''
                if not raw_pname and not raw_parent:
                    continue

                variant = raw_var or 'Regular'
                parent = raw_parent or raw_pname
                recipe_nm = raw_pname or parent
                if variant.lower() != 'regular' and recipe_nm.lower().endswith(f"({variant.lower()})"):
                    recipe_nm = recipe_nm[:-(len(variant) + 2)].strip()

                cat_v = _clean_text(row.get(cat_c), 'General') if cat_c else 'General'
                cat_v = cat_v or 'General'
                _register_master_category(cur, cat_v, 'MENU', now_str)

                sell_p = max(0.0, _safe_float(row.get(price_c) if price_c else 0.0, 0.0))
                status_v = 'Archived' if (active_c and _clean_text(row.get(active_c), 'Yes').upper() == 'NO') else 'Active'

                full_disp = _format_product_display_name(recipe_nm, variant).lower()
                cur.execute("SELECT Recipe_ID, Recipe_Name, Variant_Name FROM Master_Recipes WHERE UPPER(Recipe_Type) != 'SUB_RECIPE'")
                matched_rid = None
                for ex_r in cur.fetchall():
                    ex_full = _format_product_display_name(ex_r['Recipe_Name'], ex_r['Variant_Name']).lower()
                    if ex_full == full_disp or (ex_r['Recipe_Name'].lower() == recipe_nm.lower() and _clean_text(ex_r['Variant_Name'], 'Regular').lower() == variant.lower()):
                        matched_rid = ex_r['Recipe_ID']
                        break

                if matched_rid:
                    if dup_policy == 'skip_existing':
                        skipped += 1
                    else:
                        cur.execute("""
                            UPDATE Master_Recipes
                            SET Recipe_Name = ?, Parent_Item = ?, Variant_Name = ?, Category = ?,
                                Target_Selling_Price = ?, Status = ?, Updated_By = ?, Updated_At = ?
                            WHERE Recipe_ID = ?
                        """, (recipe_nm, parent, variant, cat_v, round(sell_p, 2), status_v, actor, now_str, matched_rid))
                        updated += 1
                else:
                    rid = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                    cur.execute("""
                        INSERT INTO Master_Recipes (
                            Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                            Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                            Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                            Status, Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, 'MENU_ITEM', '1 serving', 1.0, 'g', ?, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, ?, ?, ?, ?, ?)
                    """, (rid, recipe_nm, parent, variant, cat_v, round(sell_p, 2), status_v, actor, actor, now_str, now_str))
                    added += 1

            _recalculate_all_master_recipes(cur, touched_pantry_ids=set())
            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Products Import Complete: {added} new Master Menu Item(s), {updated} updated, {skipped} skipped. Next, upload your Recipes (.xlsx) file to attach ingredients & procedures."
            )

        elif import_target == 'prep_recipes':
            pname_c = col_map.get('prepped_name') or col_map.get('prepped_item') or col_map.get('prep_name')
            rname_c = col_map.get('raw_ingredient_name') or col_map.get('raw_name') or col_map.get('ingredient_name')
            qty_c = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty')
            unit_c = col_map.get('unit') or col_map.get('uom')
            yield_c = col_map.get('batch_yield') or col_map.get('yield')
            note_c = col_map.get('prep_notes') or col_map.get('prep_note') or col_map.get('notes')

            if not pname_c or not rname_c or not qty_c:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error="Missing required columns ('Prepped_Name', 'Raw_Ingredient_Name', 'Quantity_Required').")

            cur.execute("SELECT * FROM Master_Ingredients")
            pantry_by_name = {_clean_text(r['Ingredient_Name'], '').lower(): dict(r) for r in cur.fetchall()}

            cur.execute("SELECT * FROM Master_Recipes WHERE UPPER(Recipe_Type) = 'SUB_RECIPE'")
            sub_by_name = {_clean_text(r['Recipe_Name'], '').lower(): dict(r) for r in cur.fetchall()}

            grouped_bom = {}
            last_prepped = ''
            last_yield = 1.0
            for _, row in df.iterrows():
                p_nm = _clean_text(row.get(pname_c), '')
                r_nm = _clean_text(row.get(rname_c), '')
                if not p_nm and not r_nm:
                    continue
                if p_nm:
                    last_prepped = p_nm
                    y_raw = _safe_float(row.get(yield_c) if yield_c else 0.0, 0.0)
                    last_yield = y_raw if y_raw > 0 else 1.0
                else:
                    p_nm = last_prepped
                    y_raw = _safe_float(row.get(yield_c) if yield_c else 0.0, 0.0)
                    if y_raw > 0:
                        last_yield = y_raw
                if not p_nm or not r_nm:
                    continue
                qty_v = _safe_float(row.get(qty_c), 0.0)
                if qty_v <= 0:
                    continue
                u_val = _normalize_unit(row.get(unit_c) if unit_c else 'g', 'g')
                n_val = _clean_text(row.get(note_c), '') if note_c else ''

                entry = grouped_bom.setdefault(p_nm, {'yield': last_yield, 'lines': []})
                if last_yield > 0 and entry['yield'] <= 1.0:
                    entry['yield'] = last_yield
                entry['lines'].append({'raw_name': r_nm, 'qty': qty_v, 'unit': u_val, 'note': n_val})

            for p_nm, info in grouped_bom.items():
                key = p_nm.lower()
                if key not in sub_by_name:
                    rid = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                    _register_master_category(cur, 'Prep', 'MENU', now_str)
                    cur.execute("""
                        INSERT INTO Master_Recipes (
                            Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                            Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                            Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                            Status, Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, 'Regular', 'Prep', 'SUB_RECIPE', '1 batch', ?, 'g', 0.0, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, 'Active', ?, ?, ?, ?)
                    """, (rid, p_nm, p_nm, info['yield'], actor, actor, now_str, now_str))
                    sub_by_name[key] = {'Recipe_ID': rid, 'Recipe_Name': p_nm, 'Batch_Yield': info['yield'], 'Yield_Unit': 'g'}
                else:
                    cur.execute(
                        "UPDATE Master_Recipes SET Batch_Yield = ?, Updated_By = ?, Updated_At = ? WHERE Recipe_ID = ?",
                        (info['yield'], actor, now_str, sub_by_name[key]['Recipe_ID'])
                    )

            saved_subs = 0
            total_lines = 0
            for p_nm, info in grouped_bom.items():
                rid = sub_by_name[p_nm.lower()]['Recipe_ID']
                if dup_policy == 'skip_existing':
                    cur.execute("SELECT COUNT(*) FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
                    if cur.fetchone()[0] > 0:
                        continue
                cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
                for ln in info['lines']:
                    r_low = ln['raw_name'].lower()
                    if r_low in sub_by_name and sub_by_name[r_low]['Recipe_ID'] != rid:
                        s_ref = sub_by_name[r_low]
                        cur.execute("""
                            INSERT INTO Master_Recipe_Ingredients (
                                Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                                Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                                Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                            ) VALUES (?, 'SUB_RECIPE', '', ?, ?, 'In-House Sub-Recipe', 'Prep', ?, ?, 0.0, 1.0, 0.0, 'batch', 0.0, ?)
                        """, (rid, s_ref['Recipe_ID'], ln['raw_name'], round(ln['qty'], 4), ln['unit'], ln['note']))
                    else:
                        p_ref = pantry_by_name.get(r_low)
                        if not p_ref:
                            new_mid = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                            cur.execute("""
                                INSERT INTO Master_Ingredients (
                                    Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                                    Pack_Size, Pack_Cost, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                                ) VALUES (?, ?, '', 'General', ?, 'Pack', 1.0, 0.0, 0.0, '', 'Auto-created during Prep Recipe import', ?, ?)
                            """, (new_mid, ln['raw_name'], ln['unit'], actor, now_str))
                            p_ref = {'Master_Ing_ID': new_mid, 'Ingredient_Name': ln['raw_name'], 'Brand': '', 'Category': 'General', 'Unit': ln['unit'], 'Purchase_Unit': 'Pack', 'Pack_Size': 1.0, 'Pack_Cost': 0.0, 'Unit_Cost': 0.0}
                            pantry_by_name[r_low] = p_ref

                        u_cost = _safe_float(p_ref.get('Unit_Cost'), 0.0)
                        eff_qty = _convert_input_to_base_qty(ln['qty'], ln['unit'], p_ref.get('Unit', ln['unit']))
                        cur.execute("""
                            INSERT INTO Master_Recipe_Ingredients (
                                Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                                Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                                Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                            ) VALUES (?, 'INGREDIENT', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            rid, p_ref['Master_Ing_ID'], p_ref['Ingredient_Name'], p_ref.get('Brand', ''),
                            p_ref.get('Category', 'General'), round(ln['qty'], 4), ln['unit'],
                            round(u_cost, 6), round(_safe_float(p_ref.get('Pack_Size'), 1.0), 4),
                            round(_safe_float(p_ref.get('Pack_Cost'), 0.0), 2),
                            p_ref.get('Purchase_Unit', 'Pack'), round(eff_qty * u_cost, 4), ln['note']
                        ))
                    total_lines += 1
                saved_subs += 1

            proc_updated = 0
            if not proc_df.empty:
                pcol = {str(c).lower().strip().replace(' ', '_'): c for c in proc_df.columns}
                pn_c = pcol.get('prepped_name') or pcol.get('prepped_item') or pcol.get('prep_name')
                st_c = pcol.get('storage')
                sl_c = pcol.get('shelf_life')
                pt_c = pcol.get('prep_time')
                in_c = pcol.get('instruction') or pcol.get('step') or pcol.get('procedure')
                if pn_c:
                    proc_groups = {}
                    cur_p = ''
                    for _, prow in proc_df.iterrows():
                        nm_p = _clean_text(prow.get(pn_c), '')
                        if nm_p:
                            cur_p = nm_p
                        if not cur_p:
                            continue
                        g = proc_groups.setdefault(cur_p, {'storage': '', 'shelf': '', 'time': '', 'steps': []})
                        if st_c and _clean_text(prow.get(st_c), ''):
                            g['storage'] = _clean_text(prow.get(st_c), '')
                        if sl_c and _clean_text(prow.get(sl_c), ''):
                            g['shelf'] = _clean_text(prow.get(sl_c), '')
                        if pt_c and _clean_text(prow.get(pt_c), ''):
                            g['time'] = _clean_text(prow.get(pt_c), '')
                        if in_c and _clean_text(prow.get(in_c), ''):
                            g['steps'].append(_clean_text(prow.get(in_c), ''))

                    for p_nm, g in proc_groups.items():
                        s_ref = sub_by_name.get(p_nm.lower())
                        if not s_ref:
                            continue
                        combined_storage = " | ".join([x for x in [g['storage'], g['shelf'], g['time']] if x])
                        cur.execute("""
                            UPDATE Master_Recipes
                            SET Prep_Procedures = CASE WHEN ? != '' THEN ? ELSE Prep_Procedures END,
                                Storage_Location = CASE WHEN ? != '' THEN ? ELSE Storage_Location END,
                                Shelf_Life = CASE WHEN ? != '' THEN ? ELSE Shelf_Life END,
                                Prep_Time = CASE WHEN ? != '' THEN ? ELSE Prep_Time END,
                                Storage_Shelf_Life = CASE WHEN ? != '' THEN ? ELSE Storage_Shelf_Life END
                            WHERE Recipe_ID = ?
                        """, (
                            "\n".join(g['steps']), "\n".join(g['steps']),
                            g['storage'], g['storage'],
                            g['shelf'], g['shelf'],
                            g['time'], g['time'],
                            combined_storage, combined_storage,
                            s_ref['Recipe_ID']
                        ))
                        proc_updated += 1

            _recalculate_all_master_recipes(cur, touched_pantry_ids=None)
            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Prep Sub-Recipes Import Complete: {saved_subs} sub-recipe(s) ({total_lines} BOM lines) and {proc_updated} procedure guide(s) synced."
            )

        elif import_target == 'recipes':
            pname_c = col_map.get('product_name') or col_map.get('product') or col_map.get('name')
            iname_c = col_map.get('ingredient_name') or col_map.get('ingredient') or col_map.get('item_name')
            qty_c = col_map.get('quantity_required') or col_map.get('quantity') or col_map.get('qty')
            unit_c = col_map.get('unit') or col_map.get('uom')
            note_c = col_map.get('prep_notes') or col_map.get('prep_note') or col_map.get('notes')

            if not pname_c or not iname_c or not qty_c:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error="Missing required columns ('Product_Name', 'Ingredient_Name', 'Quantity_Required').")

            cur.execute("SELECT * FROM Master_Ingredients")
            pantry_by_name = {_clean_text(r['Ingredient_Name'], '').lower(): dict(r) for r in cur.fetchall()}

            cur.execute("SELECT * FROM Master_Recipes")
            sub_by_name = {}
            menu_by_full = {}
            for r in [dict(x) for x in cur.fetchall()]:
                if _clean_text(r.get('Recipe_Type'), 'MENU_ITEM').upper() == 'SUB_RECIPE':
                    sub_by_name[_clean_text(r['Recipe_Name'], '').lower()] = r
                    sub_by_name[_format_product_display_name(r['Recipe_Name'], r.get('Variant_Name', '')).lower()] = r
                else:
                    menu_by_full[_format_product_display_name(r['Recipe_Name'], r.get('Variant_Name', '')).lower()] = r
                    menu_by_full[_clean_text(r['Recipe_Name'], '').lower()] = r

            grouped_bom = {}
            last_prod = ''
            for _, row in df.iterrows():
                p_nm = _clean_text(row.get(pname_c), '')
                i_nm = _clean_text(row.get(iname_c), '')
                if not p_nm and not i_nm:
                    continue
                if p_nm:
                    last_prod = p_nm
                else:
                    p_nm = last_prod
                if not p_nm or not i_nm:
                    continue
                qty_v = _safe_float(row.get(qty_c), 0.0)
                if qty_v <= 0:
                    continue
                u_val = _normalize_unit(row.get(unit_c) if unit_c else 'g', 'g')
                n_val = _clean_text(row.get(note_c), '') if note_c else ''
                grouped_bom.setdefault(p_nm, []).append({'ing_name': i_nm, 'qty': qty_v, 'unit': u_val, 'note': n_val})

            saved_menus = 0
            total_lines = 0
            for p_nm, lines_list in grouped_bom.items():
                m_ref = menu_by_full.get(p_nm.lower())
                if not m_ref:
                    m_match = re.match(r'^(.*?)\s*\(([^()]+)\)\s*$', p_nm)
                    if m_match:
                        base_r, var_r = m_match.group(1).strip(), m_match.group(2).strip()
                    else:
                        base_r, var_r = p_nm, 'Regular'
                    rid = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                    cur.execute("""
                        INSERT INTO Master_Recipes (
                            Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                            Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                            Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                            Status, Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, 'General', 'MENU_ITEM', '1 serving', 1.0, 'g', 0.0, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, 'Active', ?, ?, ?, ?)
                    """, (rid, base_r, base_r, var_r, actor, actor, now_str, now_str))
                    m_ref = {'Recipe_ID': rid, 'Recipe_Name': base_r, 'Variant_Name': var_r}
                    menu_by_full[p_nm.lower()] = m_ref

                rid = m_ref['Recipe_ID']
                if dup_policy == 'skip_existing':
                    cur.execute("SELECT COUNT(*) FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
                    if cur.fetchone()[0] > 0:
                        continue

                cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
                for ln in lines_list:
                    i_low = ln['ing_name'].lower()
                    if i_low in sub_by_name:
                        s_ref = sub_by_name[i_low]
                        cur.execute("""
                            INSERT INTO Master_Recipe_Ingredients (
                                Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                                Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                                Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                            ) VALUES (?, 'SUB_RECIPE', '', ?, ?, 'In-House Sub-Recipe', 'Prep', ?, ?, 0.0, 1.0, 0.0, 'batch', 0.0, ?)
                        """, (rid, s_ref['Recipe_ID'], ln['ing_name'], round(ln['qty'], 4), ln['unit'], ln['note']))
                    else:
                        p_ref = pantry_by_name.get(i_low)
                        if not p_ref:
                            new_mid = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                            cur.execute("""
                                INSERT INTO Master_Ingredients (
                                    Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                                    Pack_Size, Pack_Cost, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                                ) VALUES (?, ?, '', 'General', ?, 'Pack', 1.0, 0.0, 0.0, '', 'Auto-created during Recipe import', ?, ?)
                            """, (new_mid, ln['ing_name'], ln['unit'], actor, now_str))
                            p_ref = {'Master_Ing_ID': new_mid, 'Ingredient_Name': ln['ing_name'], 'Brand': '', 'Category': 'General', 'Unit': ln['unit'], 'Purchase_Unit': 'Pack', 'Pack_Size': 1.0, 'Pack_Cost': 0.0, 'Unit_Cost': 0.0}
                            pantry_by_name[i_low] = p_ref

                        u_cost = _safe_float(p_ref.get('Unit_Cost'), 0.0)
                        eff_qty = _convert_input_to_base_qty(ln['qty'], ln['unit'], p_ref.get('Unit', ln['unit']))
                        cur.execute("""
                            INSERT INTO Master_Recipe_Ingredients (
                                Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                                Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                                Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                            ) VALUES (?, 'INGREDIENT', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            rid, p_ref['Master_Ing_ID'], p_ref['Ingredient_Name'], p_ref.get('Brand', ''),
                            p_ref.get('Category', 'General'), round(ln['qty'], 4), ln['unit'],
                            round(u_cost, 6), round(_safe_float(p_ref.get('Pack_Size'), 1.0), 4),
                            round(_safe_float(p_ref.get('Pack_Cost'), 0.0), 2),
                            p_ref.get('Purchase_Unit', 'Pack'), round(eff_qty * u_cost, 4), ln['note']
                        ))
                    total_lines += 1
                saved_menus += 1

            proc_updated = 0
            if not proc_df.empty:
                pcol = {str(c).lower().strip().replace(' ', '_'): c for c in proc_df.columns}
                pn_c = pcol.get('product_name') or pcol.get('product') or pcol.get('name')
                ds_c = pcol.get('description')
                in_c = pcol.get('instruction') or pcol.get('step') or pcol.get('procedure')
                if pn_c:
                    proc_groups = {}
                    cur_p = ''
                    for _, prow in proc_df.iterrows():
                        nm_p = _clean_text(prow.get(pn_c), '')
                        if nm_p:
                            cur_p = nm_p
                        if not cur_p:
                            continue
                        g = proc_groups.setdefault(cur_p, {'desc': '', 'steps': []})
                        if ds_c and _clean_text(prow.get(ds_c), ''):
                            g['desc'] = _clean_text(prow.get(ds_c), '')
                        if in_c and _clean_text(prow.get(in_c), ''):
                            g['steps'].append(_clean_text(prow.get(in_c), ''))

                    for p_nm, g in proc_groups.items():
                        m_ref = menu_by_full.get(p_nm.lower())
                        if not m_ref:
                            continue
                        steps_txt = "\n".join(g['steps'])
                        cur.execute("""
                            UPDATE Master_Recipes
                            SET Prep_Procedures = CASE WHEN ? != '' THEN ? ELSE Prep_Procedures END,
                                Plating_Guide = CASE WHEN ? != '' THEN ? ELSE Plating_Guide END
                            WHERE Recipe_ID = ?
                        """, (steps_txt, steps_txt, g['desc'], g['desc'], m_ref['Recipe_ID']))
                        proc_updated += 1

            _recalculate_all_master_recipes(cur, touched_pantry_ids=None)
            conn.execute("COMMIT")
            return _hq_redir(
                '/consultancy/recipes',
                msg=f"Menu Recipes Import Complete: {saved_menus} recipe(s) ({total_lines} BOM lines) and {proc_updated} procedure guide(s) synced with live costs."
            )

        conn.execute("ROLLBACK")
        return _hq_redir('/consultancy/recipes', error=f"Unsupported import target: {import_target}")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Import failed: {str(exc)}", extra_params={'view': return_view})
    finally:
        conn.close()


# ==============================================================================
# MASTER RECIPE DASHBOARD (GROUPED PARENT + VARIANTS, LIVE SEARCH/SORT READY)
# ==============================================================================
@consultancy_bp.route('/recipes', methods=['GET', 'POST'])
def master_recipes_page():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Master Recipes.')

    if request.method == 'POST':
        action = _clean_text(request.form.get('action_type'), '')
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        actor = partner['display_name']

        conn = get_hq_connection()
        conn.isolation_level = None
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            if action in ('create_recipe', 'edit_recipe'):
                recipe_id = _clean_text(request.form.get('recipe_id'), '')
                recipe_name = _clean_text(request.form.get('recipe_name'), '')
                parent_item = _clean_text(request.form.get('parent_item'), '') or recipe_name
                variant_name = _clean_text(request.form.get('variant_name'), '') or 'Regular'
                category = _clean_text(request.form.get('category'), 'Espresso Based') or 'Espresso Based'
                recipe_type = _clean_text(request.form.get('recipe_type'), 'MENU_ITEM').upper()
                if recipe_type not in ('MENU_ITEM', 'SUB_RECIPE'):
                    recipe_type = 'MENU_ITEM'

                serving_size = _clean_text(request.form.get('serving_size'), '1 serving') or '1 serving'
                batch_yield = max(0.001, _safe_float(request.form.get('batch_yield'), 1.0))
                yield_unit = _normalize_unit(request.form.get('yield_unit'), 'g')
                target_price = max(0.0, _safe_float(request.form.get('target_selling_price'), 0.0))
                target_fc_pct = max(5.0, min(90.0, _safe_float(request.form.get('target_food_cost_pct'), 28.0)))
                vat_mode = _clean_text(request.form.get('vat_mode'), 'VAT_INCLUSIVE').upper()
                if vat_mode not in ('VAT_INCLUSIVE', 'NON_VAT'):
                    vat_mode = 'VAT_INCLUSIVE'

                prep_procedures = (request.form.get('prep_procedures') or '').strip()
                plating_guide = (request.form.get('plating_guide') or '').strip()
                equipment_notes = (request.form.get('equipment_notes') or '').strip()
                storage_location = _clean_text(request.form.get('storage_location'), '')
                shelf_life = _clean_text(request.form.get('shelf_life'), '')
                prep_time = _clean_text(request.form.get('prep_time'), '')
                storage_shelf_life = (request.form.get('storage_shelf_life') or '').strip()
                if not storage_shelf_life and (storage_location or shelf_life or prep_time):
                    storage_shelf_life = " | ".join([x for x in [storage_location, shelf_life, prep_time] if x])

                allergens = _clean_text(request.form.get('allergens'), '')
                status = _clean_text(request.form.get('status'), 'Active')
                if status not in ('Active', 'R&D Draft', 'Archived'):
                    status = 'Active'
                auto_save_pantry = (request.form.get('auto_save_pantry') == 'yes')

                if not recipe_name:
                    conn.execute("ROLLBACK")
                    return _hq_redir('/consultancy/recipes', error='Recipe Name is required.')

                _register_master_category(cur, category, 'MENU', now_str)

                cur.execute("SELECT * FROM Master_Ingredients")
                pantry_rows = [dict(r) for r in cur.fetchall()]
                pantry_by_id = {p['Master_Ing_ID']: p for p in pantry_rows}
                pantry_by_key = {(_clean_text(p['Ingredient_Name'], '').lower(), _clean_text(p['Brand'], '').lower()): p for p in pantry_rows}

                cur.execute("SELECT Recipe_ID, Recipe_Name, Variant_Name, Batch_Yield, Yield_Unit, Total_Cost FROM Master_Recipes WHERE UPPER(Recipe_Type) = 'SUB_RECIPE'")
                sub_by_id = {r['Recipe_ID']: dict(r) for r in cur.fetchall()}

                ing_source_types = request.form.getlist('ing_source_type[]')
                ing_master_ids = request.form.getlist('ing_master_ing_id[]')
                ing_linked_subs = request.form.getlist('ing_linked_sub_id[]')
                ing_names = request.form.getlist('ing_name[]')
                ing_brands = request.form.getlist('ing_brand[]')
                ing_cats = request.form.getlist('ing_category[]')
                ing_qtys = request.form.getlist('ing_qty[]')
                ing_units = request.form.getlist('ing_unit[]')
                ing_pack_sizes = request.form.getlist('ing_pack_size[]')
                ing_pack_costs = request.form.getlist('ing_pack_cost[]')
                ing_punits = request.form.getlist('ing_purchase_unit[]')
                ing_unit_costs = request.form.getlist('ing_unit_cost[]')
                ing_notes = request.form.getlist('ing_prep_note[]')

                parsed_lines = []
                total_cost = 0.0
                row_total = max(len(ing_names), len(ing_qtys), len(ing_linked_subs))

                for i in range(row_total):
                    src_type = _clean_text(ing_source_types[i] if i < len(ing_source_types) else 'INGREDIENT', 'INGREDIENT').upper()
                    if src_type not in ('INGREDIENT', 'SUB_RECIPE'):
                        src_type = 'INGREDIENT'
                    qty = _safe_float(ing_qtys[i] if i < len(ing_qtys) else 0.0, 0.0)
                    if qty <= 0:
                        continue

                    note_i = _clean_text(ing_notes[i] if i < len(ing_notes) else '', '')

                    if src_type == 'SUB_RECIPE':
                        linked_sub_id = _clean_text(ing_linked_subs[i] if i < len(ing_linked_subs) else '', '')
                        if not linked_sub_id or linked_sub_id == recipe_id:
                            continue
                        sub_ref = sub_by_id.get(linked_sub_id)
                        if not sub_ref:
                            continue
                        s_yield = max(0.001, _safe_float(sub_ref.get('Batch_Yield'), 1.0))
                        s_total = max(0.0, _safe_float(sub_ref.get('Total_Cost'), 0.0))
                        u_cost = s_total / s_yield
                        nm = _format_product_display_name(sub_ref['Recipe_Name'], sub_ref.get('Variant_Name', ''))
                        unit_i = _normalize_unit(sub_ref.get('Yield_Unit'), 'g')
                        l_cost = round(qty * u_cost, 4)
                        total_cost += l_cost
                        parsed_lines.append({
                            'Source_Type': 'SUB_RECIPE',
                            'Master_Ing_ID': '',
                            'Linked_Sub_Recipe_ID': linked_sub_id,
                            'Ingredient_Name': nm,
                            'Brand': 'In-House Sub-Recipe',
                            'Ingredient_Category': 'Prep',
                            'Quantity': round(qty, 4),
                            'Unit': unit_i,
                            'Ref_Unit_Cost': round(u_cost, 6),
                            'Ref_Pack_Size': round(s_yield, 4),
                            'Ref_Pack_Cost': round(s_total, 2),
                            'Ref_Purchase_Unit': 'batch',
                            'Line_Cost': l_cost,
                            'Prep_Note': note_i
                        })
                        continue

                    master_ing_id = _clean_text(ing_master_ids[i] if i < len(ing_master_ids) else '', '')
                    nm = _clean_text(ing_names[i] if i < len(ing_names) else '', '')
                    if not nm and master_ing_id and master_ing_id in pantry_by_id:
                        nm = pantry_by_id[master_ing_id]['Ingredient_Name']
                    if not nm:
                        continue

                    br = _clean_text(ing_brands[i] if i < len(ing_brands) else '', '')
                    cat_i = _clean_text(ing_cats[i] if i < len(ing_cats) else 'General', 'General') or 'General'
                    unit_i = _normalize_unit(ing_units[i] if i < len(ing_units) else 'g', 'g')
                    p_size = max(0.0001, _safe_float(ing_pack_sizes[i] if i < len(ing_pack_sizes) else 1.0, 1.0))
                    p_cost = max(0.0, _safe_float(ing_pack_costs[i] if i < len(ing_pack_costs) else 0.0, 0.0))
                    p_unit = _clean_text(ing_punits[i] if i < len(ing_punits) else 'Pack', 'Pack') or 'Pack'
                    u_cost = max(0.0, _safe_float(ing_unit_costs[i] if i < len(ing_unit_costs) else 0.0, 0.0))
                    if u_cost <= 0 and p_cost > 0 and p_size > 0:
                        u_cost = p_cost / p_size
                    elif p_cost <= 0 and u_cost > 0:
                        p_cost = round(u_cost * p_size, 2)

                    key = (nm.lower(), br.lower())
                    if not master_ing_id and key in pantry_by_key:
                        master_ing_id = pantry_by_key[key]['Master_Ing_ID']
                    elif auto_save_pantry and not master_ing_id and key not in pantry_by_key:
                        master_ing_id = _next_seq_id(cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
                        _register_master_category(cur, cat_i, 'PANTRY', now_str)
                        new_p = {
                            'Master_Ing_ID': master_ing_id,
                            'Ingredient_Name': nm,
                            'Brand': br,
                            'Category': cat_i,
                            'Unit': unit_i,
                            'Purchase_Unit': p_unit,
                            'Pack_Size': round(p_size, 4),
                            'Pack_Cost': round(p_cost, 2),
                            'Unit_Cost': round(u_cost, 6),
                        }
                        cur.execute("""
                            INSERT INTO Master_Ingredients (
                                Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                                Pack_Size, Pack_Cost, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'Auto-saved from recipe builder', ?, ?)
                        """, (
                            master_ing_id, nm, br, cat_i, unit_i, p_unit,
                            round(p_size, 4), round(p_cost, 2), round(u_cost, 6),
                            actor, now_str
                        ))
                        pantry_by_key[key] = new_p
                        pantry_by_id[master_ing_id] = new_p

                    l_cost = round(qty * u_cost, 4)
                    total_cost += l_cost
                    parsed_lines.append({
                        'Source_Type': 'INGREDIENT',
                        'Master_Ing_ID': master_ing_id,
                        'Linked_Sub_Recipe_ID': '',
                        'Ingredient_Name': nm,
                        'Brand': br,
                        'Ingredient_Category': cat_i,
                        'Quantity': round(qty, 4),
                        'Unit': unit_i,
                        'Ref_Unit_Cost': round(u_cost, 6),
                        'Ref_Pack_Size': round(p_size, 4),
                        'Ref_Pack_Cost': round(p_cost, 2),
                        'Ref_Purchase_Unit': p_unit,
                        'Line_Cost': l_cost,
                        'Prep_Note': note_i
                    })

                if not parsed_lines:
                    conn.execute("ROLLBACK")
                    return _hq_redir('/consultancy/recipes', error='Add at least one ingredient or sub-recipe with quantity greater than 0.')

                total_cost = round(total_cost, 2)
                gross_margin = round(target_price - total_cost, 2) if target_price > 0 else 0.0
                food_cost_pct = round((total_cost / target_price) * 100.0, 1) if target_price > 0 else 0.0

                if action == 'create_recipe':
                    recipe_id = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                    cur.execute("""
                        INSERT INTO Master_Recipes (
                            Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                            Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                            Target_Food_Cost_Pct, Vat_Mode,
                            Total_Cost, Food_Cost_Pct, Gross_Margin,
                            Prep_Procedures, Plating_Guide, Equipment_Notes,
                            Storage_Location, Shelf_Life, Prep_Time, Storage_Shelf_Life,
                            Allergens, Status,
                            Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        recipe_id, recipe_name, parent_item, variant_name, category, recipe_type,
                        serving_size, batch_yield, yield_unit, round(target_price, 2),
                        round(target_fc_pct, 1), vat_mode,
                        total_cost, food_cost_pct, gross_margin,
                        prep_procedures, plating_guide, equipment_notes,
                        storage_location, shelf_life, prep_time, storage_shelf_life,
                        allergens, status,
                        actor, actor, now_str, now_str
                    ))
                    action_msg = f"Saved new Master Recipe '{recipe_name}' ({recipe_id})."
                else:
                    cur.execute("SELECT Recipe_ID FROM Master_Recipes WHERE Recipe_ID = ?", (recipe_id,))
                    if not cur.fetchone():
                        conn.execute("ROLLBACK")
                        return _hq_redir('/consultancy/recipes', error=f"Master Recipe {recipe_id} not found.")
                    cur.execute("""
                        UPDATE Master_Recipes
                        SET Recipe_Name = ?, Parent_Item = ?, Variant_Name = ?, Category = ?, Recipe_Type = ?,
                            Serving_Size = ?, Batch_Yield = ?, Yield_Unit = ?, Target_Selling_Price = ?,
                            Target_Food_Cost_Pct = ?, Vat_Mode = ?,
                            Total_Cost = ?, Food_Cost_Pct = ?, Gross_Margin = ?,
                            Prep_Procedures = ?, Plating_Guide = ?, Equipment_Notes = ?,
                            Storage_Location = ?, Shelf_Life = ?, Prep_Time = ?, Storage_Shelf_Life = ?,
                            Allergens = ?, Status = ?,
                            Updated_By = ?, Updated_At = ?
                        WHERE Recipe_ID = ?
                    """, (
                        recipe_name, parent_item, variant_name, category, recipe_type,
                        serving_size, batch_yield, yield_unit, round(target_price, 2),
                        round(target_fc_pct, 1), vat_mode,
                        total_cost, food_cost_pct, gross_margin,
                        prep_procedures, plating_guide, equipment_notes,
                        storage_location, shelf_life, prep_time, storage_shelf_life,
                        allergens, status,
                        actor, now_str, recipe_id
                    ))
                    cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (recipe_id,))
                    action_msg = f"Updated Master Recipe '{recipe_name}' ({recipe_id})."

                for ln in parsed_lines:
                    cur.execute("""
                        INSERT INTO Master_Recipe_Ingredients (
                            Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                            Ingredient_Name, Brand, Ingredient_Category,
                            Quantity, Unit, Ref_Unit_Cost, Ref_Pack_Size,
                            Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        recipe_id, ln['Source_Type'], ln['Master_Ing_ID'], ln['Linked_Sub_Recipe_ID'],
                        ln['Ingredient_Name'], ln['Brand'], ln['Ingredient_Category'],
                        ln['Quantity'], ln['Unit'], ln['Ref_Unit_Cost'], ln['Ref_Pack_Size'],
                        ln['Ref_Pack_Cost'], ln['Ref_Purchase_Unit'], ln['Line_Cost'], ln['Prep_Note']
                    ))

                if recipe_type == 'SUB_RECIPE':
                    _recalculate_all_master_recipes(cur, touched_pantry_ids=set())

                conn.execute("COMMIT")
                return _hq_redir('/consultancy/recipes', msg=action_msg)

            elif action == 'duplicate_recipe':
                src_id = _clean_text(request.form.get('recipe_id'), '')
                src = _load_master_recipe(cur, src_id)
                if not src:
                    conn.execute("ROLLBACK")
                    return _hq_redir('/consultancy/recipes', error=f"Source recipe {src_id} not found.")

                new_id = _next_seq_id(cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
                new_name = f"{src['Recipe_Name']} (Copy)"
                cur.execute("""
                    INSERT INTO Master_Recipes (
                        Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                        Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                        Target_Food_Cost_Pct, Vat_Mode,
                        Total_Cost, Food_Cost_Pct, Gross_Margin,
                        Prep_Procedures, Plating_Guide, Equipment_Notes,
                        Storage_Location, Shelf_Life, Prep_Time, Storage_Shelf_Life,
                        Allergens, Status,
                        Created_By, Updated_By, Created_At, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    new_id, new_name, src.get('Parent_Item', src['Recipe_Name']), src['Variant_Name'],
                    src['Category'], src['Recipe_Type'], src['Serving_Size'], src['Batch_Yield'],
                    src['Yield_Unit'], src['Target_Selling_Price'], src.get('Target_Food_Cost_Pct', 28.0),
                    src.get('Vat_Mode', 'VAT_INCLUSIVE'), src['Total_Cost'], src['Food_Cost_Pct'],
                    src['Gross_Margin'], src['Prep_Procedures'], src['Plating_Guide'],
                    src['Equipment_Notes'], src.get('Storage_Location', ''), src.get('Shelf_Life', ''),
                    src.get('Prep_Time', ''), src['Storage_Shelf_Life'], src['Allergens'], 'R&D Draft',
                    actor, actor, now_str, now_str
                ))
                for ln in src['ingredients']:
                    cur.execute("""
                        INSERT INTO Master_Recipe_Ingredients (
                            Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                            Ingredient_Name, Brand, Ingredient_Category,
                            Quantity, Unit, Ref_Unit_Cost, Ref_Pack_Size,
                            Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        new_id, ln.get('Source_Type', 'INGREDIENT'), ln.get('Master_Ing_ID', ''),
                        ln.get('Linked_Sub_Recipe_ID', ''), ln['Ingredient_Name'], ln['Brand'],
                        ln['Ingredient_Category'], ln['Quantity'], ln['Unit'], ln['Ref_Unit_Cost'],
                        ln['Ref_Pack_Size'], ln['Ref_Pack_Cost'], ln['Ref_Purchase_Unit'],
                        ln['Line_Cost'], ln['Prep_Note']
                    ))
                conn.execute("COMMIT")
                return _hq_redir('/consultancy/recipes', msg=f"Duplicated into '{new_name}' ({new_id}).")

            elif action == 'delete_recipe':
                target_id = _clean_text(request.form.get('recipe_id'), '')
                cur.execute("SELECT Recipe_Name FROM Master_Recipes WHERE Recipe_ID = ?", (target_id,))
                row = cur.fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    return _hq_redir('/consultancy/recipes', error='Recipe not found.')
                cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (target_id,))
                cur.execute("DELETE FROM Master_Recipes WHERE Recipe_ID = ?", (target_id,))
                conn.execute("COMMIT")
                return _hq_redir('/consultancy/recipes', msg=f"Deleted Master Recipe '{row['Recipe_Name']}' ({target_id}).", alert_type='warning')

            else:
                conn.execute("ROLLBACK")
                return _hq_redir('/consultancy/recipes', error=f"Unsupported action: {action}")

        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return _hq_redir('/consultancy/recipes', error=f"Database error: {str(exc)}")
        finally:
            conn.close()

    # GET: Deliver full rosters for instant client-side live search, auto-filtering & column sorting
    active_view = _clean_text(request.args.get('view'), 'recipes').lower()
    if active_view not in ('recipes', 'pantry'):
        active_view = 'recipes'

    search_q = _clean_text(request.args.get('search'), '').lower()
    cat_filter = _clean_text(request.args.get('category'), 'All') or 'All'
    type_filter = _clean_text(request.args.get('recipe_type'), 'All').upper()
    status_filter = _clean_text(request.args.get('status'), 'All')
    pantry_search = _clean_text(request.args.get('pantry_search'), '').lower()
    pantry_cat_filter = _clean_text(request.args.get('pantry_category'), 'All') or 'All'

    conn = get_hq_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM Master_Recipes ORDER BY Category ASC, Parent_Item ASC, Recipe_Name ASC, Variant_Name ASC")
        all_recipes = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM Master_Recipe_Ingredients ORDER BY Line_ID ASC")
        lines_by_recipe = {}
        pantry_usage_counts = {}
        for lr in cur.fetchall():
            d = dict(lr)
            lines_by_recipe.setdefault(d['Recipe_ID'], []).append(d)
            mid = _clean_text(d.get('Master_Ing_ID'), '')
            if mid:
                pantry_usage_counts[mid] = pantry_usage_counts.get(mid, 0) + 1

        cur.execute("SELECT Recipe_ID, COUNT(*) AS cnt FROM Master_Clone_History GROUP BY Recipe_ID")
        clone_counts = {r['Recipe_ID']: r['cnt'] for r in cur.fetchall()}

        cur.execute("SELECT * FROM Master_Ingredients ORDER BY Category ASC, Ingredient_Name ASC, Brand ASC")
        all_pantry = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM Master_Categories ORDER BY Scope ASC, Category_Name ASC")
        all_master_cats = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    menu_cat_rows = [c for c in all_master_cats if _clean_text(c.get('Scope'), 'MENU').upper() == 'MENU']
    pantry_cat_rows = [c for c in all_master_cats if _clean_text(c.get('Scope'), '').upper() == 'PANTRY']

    existing_cats = {c['Category_Name'] for c in menu_cat_rows}
    recipes_map = {}
    sub_recipes_list = []

    group_buckets = {}
    group_order = []

    for rec in all_recipes:
        rid = rec['Recipe_ID']
        r_type = _clean_text(rec.get('Recipe_Type'), 'MENU_ITEM').upper()
        if not _clean_text(rec.get('Parent_Item'), ''):
            rec['Parent_Item'] = rec['Recipe_Name']
        rec['ingredients'] = lines_by_recipe.get(rid, [])
        rec['ingredient_count'] = len(rec['ingredients'])
        rec['clone_count'] = clone_counts.get(rid, 0)
        rec['sub_recipe_links'] = sum(
            1 for ln in rec['ingredients']
            if _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper() == 'SUB_RECIPE'
        )
        exact_p, round_p = _compute_suggested_price(
            rec.get('Total_Cost', 0.0),
            rec.get('Target_Food_Cost_Pct', 28.0),
            rec.get('Vat_Mode', 'VAT_INCLUSIVE')
        )
        rec['suggested_price_exact'] = exact_p
        rec['suggested_price_rounded'] = round_p

        ing_hay = " ".join(f"{ln.get('Ingredient_Name', '')} {ln.get('Brand', '')}" for ln in rec['ingredients']).lower()
        rec['search_text'] = f"{rid} {rec.get('Recipe_Name', '')} {rec.get('Parent_Item', '')} {rec.get('Variant_Name', '')} {rec.get('Category', '')} {rec.get('Allergens', '')} {ing_hay}".lower()

        if rec.get('Category'):
            existing_cats.add(rec['Category'])
        recipes_map[rid] = rec

        if r_type == 'SUB_RECIPE':
            b_yield = max(0.001, _safe_float(rec.get('Batch_Yield'), 1.0))
            u_cost_y = round(_safe_float(rec.get('Total_Cost'), 0.0) / b_yield, 6)
            display_nm = _format_product_display_name(rec['Recipe_Name'], rec.get('Variant_Name', ''))
            sub_recipes_list.append({
                'Recipe_ID': rid,
                'Display_Name': display_nm,
                'Batch_Yield': b_yield,
                'Yield_Unit': _normalize_unit(rec.get('Yield_Unit'), 'g'),
                'Total_Cost': round(_safe_float(rec.get('Total_Cost'), 0.0), 2),
                'Unit_Cost_Per_Yield': u_cost_y
            })
            g_key = f"SUB::{rid}"
        else:
            g_key = f"MENU::{_clean_text(rec['Parent_Item'], rec['Recipe_Name']).lower()}"

        if g_key not in group_buckets:
            group_buckets[g_key] = []
            group_order.append(g_key)
        group_buckets[g_key].append(rec)

    parent_groups = []
    parent_groups_map = {}
    for idx_g, g_key in enumerate(group_order):
        v_list = group_buckets[g_key]
        v_list.sort(key=lambda x: (_clean_text(x.get('Variant_Name'), 'Regular').lower(), x['Recipe_ID']))
        primary = v_list[0]
        r_type = _clean_text(primary.get('Recipe_Type'), 'MENU_ITEM').upper()
        costs = [_safe_float(v.get('Total_Cost'), 0.0) for v in v_list]
        prices = [_safe_float(v.get('Target_Selling_Price'), 0.0) for v in v_list]
        priced_fcs = [_safe_float(v.get('Food_Cost_Pct'), 0.0) for v in v_list if _safe_float(v.get('Target_Selling_Price'), 0.0) > 0]
        statuses = sorted(list({_clean_text(v.get('Status'), 'Active') for v in v_list}))
        cats_in_group = sorted(list({_clean_text(v.get('Category'), 'General') for v in v_list}))

        group_id_slug = f"GRP-{idx_g + 1:04d}"
        grp_obj = {
            'group_id': group_id_slug,
            'group_key': g_key,
            'parent_name': primary['Parent_Item'] if r_type != 'SUB_RECIPE' else primary['Recipe_Name'],
            'category': primary.get('Category') or 'General',
            'categories_all': cats_in_group,
            'recipe_type': r_type,
            'variants': v_list,
            'variant_count': len(v_list),
            'recipe_ids': [v['Recipe_ID'] for v in v_list],
            'first_ref_id': primary['Recipe_ID'],
            'min_cost': round(min(costs), 2) if costs else 0.0,
            'max_cost': round(max(costs), 2) if costs else 0.0,
            'min_price': round(min(prices), 2) if prices else 0.0,
            'max_price': round(max(prices), 2) if prices else 0.0,
            'min_fc': round(min(priced_fcs), 1) if priced_fcs else 0.0,
            'max_fc': round(max(priced_fcs), 1) if priced_fcs else 0.0,
            'statuses': statuses,
            'total_clones': sum(int(v.get('clone_count', 0)) for v in v_list),
            'search_text': " ".join(v['search_text'] for v in v_list),
        }
        parent_groups.append(grp_obj)
        parent_groups_map[group_id_slug] = {
            'group_id': group_id_slug,
            'parent_name': grp_obj['parent_name'],
            'category': grp_obj['category'],
            'recipe_type': r_type,
            'recipe_ids': grp_obj['recipe_ids'],
            'variant_count': grp_obj['variant_count'],
            'first_ref_id': grp_obj['first_ref_id'],
        }

    pantry_cats = {c['Category_Name'] for c in pantry_cat_rows}
    pantry_map = {}
    for p in all_pantry:
        p['Yield_Pct'] = max(1.0, min(100.0, _safe_float(p.get('Yield_Pct'), 100.0)))
        p['ep_usable_qty'] = round(max(0.0001, _safe_float(p.get('Pack_Size'), 1.0)) * (p['Yield_Pct'] / 100.0), 4)
        p['used_in_count'] = pantry_usage_counts.get(p['Master_Ing_ID'], 0)
        p['search_text'] = f"{p['Master_Ing_ID']} {p.get('Ingredient_Name', '')} {p.get('Brand', '')} {p.get('Category', '')} {p.get('Supplier', '')} {p.get('Notes', '')}".lower()
        if p.get('Category'):
            pantry_cats.add(p['Category'])
        pantry_map[p['Master_Ing_ID']] = p

    clients = _list_available_clients()

    return render_template(
        'consultancy_recipes.html',
        partner=partner,
        active_nav='recipes',
        active_view=active_view,
        parent_groups=parent_groups,
        parent_groups_map=parent_groups_map,
        all_recipes_count=len(all_recipes),
        recipes_map=recipes_map,
        sub_recipes_list=sub_recipes_list,
        pantry_items=all_pantry,
        all_pantry_items=all_pantry,
        pantry_map=pantry_map,
        categories=sorted(existing_cats),
        pantry_categories=sorted(pantry_cats),
        menu_cat_rows=menu_cat_rows,
        pantry_cat_rows=pantry_cat_rows,
        units=DEFAULT_UNITS,
        clients=clients,
        current_search=search_q,
        current_category=cat_filter,
        current_type=type_filter,
        current_status=status_filter,
        current_pantry_search=pantry_search,
        current_pantry_category=pantry_cat_filter,
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', '')
    )


# ==============================================================================
# PRINTABLE RECIPE CARD (SINGLE & CLIENT-STORE-STYLE GROUPED PARENT MATRIX)
# ==============================================================================
@consultancy_bp.route('/recipes/<recipe_id>/print')
def print_master_recipe(recipe_id):
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    scale_mult = max(0.1, min(100.0, _safe_float(request.args.get('scale'), 1.0)))
    req_mode = _clean_text(request.args.get('mode'), '').lower()

    conn = get_hq_connection()
    try:
        cur = conn.cursor()
        recipe = _load_master_recipe(cur, recipe_id)
        if not recipe:
            return _hq_redir('/consultancy/recipes', error=f"Master Recipe {recipe_id} not found.")

        cur.execute("SELECT Master_Ing_ID, Ingredient_Name, Category FROM Master_Ingredients")
        pantry_cat_by_id = {}
        pantry_cat_by_name = {}
        for r in cur.fetchall():
            pantry_cat_by_id[r['Master_Ing_ID']] = r['Category']
            pantry_cat_by_name[_clean_text(r['Ingredient_Name'], '').lower()] = r['Category']

        for ln in recipe['ingredients']:
            ln['is_packaging'] = _is_packaging_line(ln, pantry_cat_by_id, pantry_cat_by_name)

        sibling_variants = []
        r_type = _clean_text(recipe.get('Recipe_Type'), 'MENU_ITEM').upper()
        parent_name = _clean_text(recipe.get('Parent_Item'), '') or recipe['Recipe_Name']
        if r_type != 'SUB_RECIPE':
            cur.execute("""
                SELECT Recipe_ID FROM Master_Recipes
                WHERE UPPER(Recipe_Type) != 'SUB_RECIPE'
                  AND LOWER(TRIM(COALESCE(NULLIF(Parent_Item, ''), Recipe_Name))) = ?
                ORDER BY Variant_Name ASC, Recipe_ID ASC
            """, (parent_name.lower(),))
            sib_ids = [r['Recipe_ID'] for r in cur.fetchall()]
            for sid in sib_ids:
                loaded = _load_master_recipe(cur, sid)
                if loaded:
                    for ln in loaded['ingredients']:
                        ln['is_packaging'] = _is_packaging_line(ln, pantry_cat_by_id, pantry_cat_by_name)
                    sibling_variants.append(loaded)
        if not sibling_variants:
            sibling_variants = [recipe]
    finally:
        conn.close()

    ing_order = []
    ing_meta = {}
    for v in sibling_variants:
        for ln in v['ingredients']:
            key = _clean_text(ln['Ingredient_Name'], '').lower()
            if key not in ing_meta:
                ing_order.append(key)
                ing_meta[key] = {
                    'name': ln['Ingredient_Name'],
                    'brand': _clean_text(ln.get('Brand'), ''),
                    'is_packaging': bool(ln.get('is_packaging')),
                    'is_sub': _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper() == 'SUB_RECIPE',
                    'prep_note': _clean_text(ln.get('Prep_Note'), ''),
                }
            else:
                if not ing_meta[key]['prep_note'] and _clean_text(ln.get('Prep_Note'), ''):
                    ing_meta[key]['prep_note'] = _clean_text(ln.get('Prep_Note'), '')
                if ln.get('is_packaging'):
                    ing_meta[key]['is_packaging'] = True

    grouped_matrix = []
    for key in ing_order:
        cells = []
        for v in sibling_variants:
            match = next((x for x in v['ingredients'] if _clean_text(x['Ingredient_Name'], '').lower() == key), None)
            if match:
                cells.append({
                    'qty': _safe_float(match.get('Quantity'), 0.0),
                    'unit': _normalize_unit(match.get('Unit'), 'g'),
                    'line_cost': _safe_float(match.get('Line_Cost'), 0.0),
                })
            else:
                cells.append(None)
        grouped_matrix.append({
            'meta': ing_meta[key],
            'cells': cells
        })

    variant_procs = []
    for v in sibling_variants:
        steps = [s.strip() for s in (v.get('Prep_Procedures') or '').splitlines() if s.strip()]
        if steps:
            variant_procs.append({
                'label': _clean_text(v.get('Variant_Name'), 'Regular'),
                'recipe_id': v['Recipe_ID'],
                'steps': steps
            })
    unique_proc_sets = {tuple(vp['steps']) for vp in variant_procs}
    has_distinct_procedures = len(unique_proc_sets) > 1
    shared_procedures = variant_procs[0]['steps'] if (variant_procs and not has_distinct_procedures) else []

    grouped_plating = next((v.get('Plating_Guide') for v in sibling_variants if _clean_text(v.get('Plating_Guide'), '')), '')
    grouped_equipment = next((v.get('Equipment_Notes') for v in sibling_variants if _clean_text(v.get('Equipment_Notes'), '')), '')
    grouped_storage = next((v.get('Storage_Shelf_Life') for v in sibling_variants if _clean_text(v.get('Storage_Shelf_Life'), '')), '')
    grouped_allergens = ", ".join(sorted(list({
        a.strip() for v in sibling_variants for a in _clean_text(v.get('Allergens'), '').split(',') if a.strip()
    }))) or 'None declared'

    cat_low = _clean_text(recipe.get('Category'), '').lower()
    is_drink_category = any(kw in cat_low for kw in ['coffee', 'espresso', 'tea', 'milk', 'matcha', 'blended', 'frappe', 'refresher', 'drink', 'beverage', 'bar', 'latte', 'soda', 'juice'])

    has_multiple_variants = len(sibling_variants) > 1
    if req_mode in ('grouped', 'single'):
        initial_view_mode = req_mode if (req_mode == 'single' or has_multiple_variants) else 'single'
    else:
        initial_view_mode = 'grouped' if has_multiple_variants else 'single'

    return render_template(
        'consultancy_recipe_print.html',
        partner=partner,
        recipe=recipe,
        parent_name=parent_name,
        sibling_variants=sibling_variants,
        has_multiple_variants=has_multiple_variants,
        initial_view_mode=initial_view_mode,
        grouped_matrix=grouped_matrix,
        shared_procedures=shared_procedures,
        variant_procedures=variant_procs if has_distinct_procedures else [],
        grouped_plating=grouped_plating,
        grouped_equipment=grouped_equipment,
        grouped_storage=grouped_storage,
        grouped_allergens=grouped_allergens,
        is_drink_category=is_drink_category,
        initial_scale=scale_mult,
        today_str=datetime.now().strftime('%B %d, %Y')
    )


# ==============================================================================
# 1-CLICK SINGLE CLONE DRY-RUN PREVIEW API (READ-ONLY CHECK ON TARGET STORE)
# ==============================================================================
@consultancy_bp.route('/recipes/<recipe_id>/preview-clone')
def preview_clone_recipe(recipe_id):
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return jsonify({'ok': False, 'error': 'Partner session expired. Please log in again.'}), 401
    if not _partner_has_perm(partner, 'recipes'):
        return jsonify({'ok': False, 'error': 'Access Denied: Master Recipes permission required.'}), 403

    target_client = _clean_text(request.args.get('client'), '').lower()
    target_db_path = _resolve_client_db_path(target_client)
    if not target_db_path:
        return jsonify({'ok': False, 'error': f"Client store database for '{target_client}' not found."}), 404

    hq_conn = get_hq_connection()
    try:
        hq_cur = hq_conn.cursor()
        recipe = _load_master_recipe(hq_cur, recipe_id)
    finally:
        hq_conn.close()

    if not recipe:
        return jsonify({'ok': False, 'error': f"Master Recipe {recipe_id} not found."}), 404

    cl_conn = sqlite3.connect(target_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    try:
        cl_cur = cl_conn.cursor()
        ing_cols = _table_info_map(cl_cur, 'Ingredients')
        if not ing_cols:
            return jsonify({'ok': False, 'error': f"Target store '{target_client}' has no Ingredients table."}), 400

        cl_cur.execute("SELECT * FROM Ingredients")
        client_ings = [dict(r) for r in cl_cur.fetchall()]

        preview_lines = []
        matched_count = 0
        new_count = 0
        auto_sub_count = 0
        est_client_cost = 0.0

        for ln in recipe['ingredients']:
            src_type = _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper()
            prefer_t = 'PREPPED' if src_type == 'SUB_RECIPE' else None
            match = _match_client_ingredient(client_ings, ln['Ingredient_Name'], ln.get('Brand', ''), prefer_type=prefer_t)
            qty = _safe_float(ln['Quantity'], 0.0)
            ln_unit = _normalize_unit(ln.get('Unit'), 'g')

            if match:
                matched_count += 1
                base_u = _clean_text(match.get('Unit'), ln_unit)
                client_cpu = _safe_float(match.get('Cost_Per_Unit'), 0.0)
                if client_cpu <= 0:
                    client_cpu = _safe_float(ln['Ref_Unit_Cost'], 0.0)
                eff_qty = _convert_input_to_base_qty(qty, ln_unit, base_u)
                line_est = round(eff_qty * client_cpu, 4)
                est_client_cost += line_est
                preview_lines.append({
                    'master_name': ln['Ingredient_Name'],
                    'brand': ln.get('Brand', ''),
                    'source_type': src_type,
                    'qty': qty,
                    'unit': ln_unit,
                    'status': 'MATCHED',
                    'client_ing_id': str(match.get('Ingredient_ID', '')),
                    'client_ing_name': _clean_text(match.get('Ingredient_Name'), ''),
                    'client_unit': base_u,
                    'unit_cost_used': round(client_cpu, 4),
                    'line_cost': round(line_est, 2)
                })
            else:
                new_count += 1
                if src_type == 'SUB_RECIPE':
                    auto_sub_count += 1
                ref_cpu = _safe_float(ln['Ref_Unit_Cost'], 0.0)
                line_est = round(qty * ref_cpu, 4)
                est_client_cost += line_est
                preview_lines.append({
                    'master_name': ln['Ingredient_Name'],
                    'brand': ln.get('Brand', ''),
                    'source_type': src_type,
                    'qty': qty,
                    'unit': ln_unit,
                    'status': 'AUTO_SUB' if src_type == 'SUB_RECIPE' else 'NEW',
                    'client_ing_id': 'Auto-Clone Sub-Recipe' if src_type == 'SUB_RECIPE' else 'Auto-Create',
                    'client_ing_name': ln['Ingredient_Name'],
                    'client_unit': ln_unit,
                    'unit_cost_used': round(ref_cpu, 4),
                    'line_cost': round(line_est, 2)
                })

        return jsonify({
            'ok': True,
            'target_client': target_client,
            'target_store_empty': len(client_ings) == 0,
            'recipe_type': recipe['Recipe_Type'],
            'matched_count': matched_count,
            'new_count': new_count,
            'auto_sub_count': auto_sub_count,
            'estimated_client_cost': round(est_client_cost, 2),
            'lines': preview_lines
        })
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500
    finally:
        cl_conn.close()


# ==============================================================================
# 1-CLICK SINGLE CLONE EXECUTION (ATOMIC WRITE TO TARGET CLIENT DATABASE)
# ==============================================================================
@consultancy_bp.route('/recipes/<recipe_id>/clone', methods=['POST'])
def clone_recipe_to_client(recipe_id):
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    target_client = _clean_text(request.form.get('target_client'), '').lower()
    target_db_path = _resolve_client_db_path(target_client)
    if not target_db_path:
        return _hq_redir('/consultancy/recipes', error=f"Client store '{target_client}' database not found.")

    hq_conn = get_hq_connection()
    cl_conn = sqlite3.connect(target_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    cl_conn.isolation_level = None

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    overrides = {
        'clone_name': _clean_text(request.form.get('clone_name'), ''),
        'clone_parent_item': _clean_text(request.form.get('clone_parent_item'), ''),
        'clone_variant_name': _clean_text(request.form.get('clone_variant_name'), ''),
        'clone_category': _clean_text(request.form.get('clone_category'), ''),
        'clone_selling_price': _safe_float(request.form.get('clone_selling_price'), 0.0),
        'clone_batch_yield': _safe_float(request.form.get('clone_batch_yield'), 0.0),
    }

    try:
        hq_cur = hq_conn.cursor()
        recipe = _load_master_recipe(hq_cur, recipe_id)
        if not recipe:
            return _hq_redir('/consultancy/recipes', error=f"Master Recipe {recipe_id} not found.")
        if not recipe['ingredients']:
            return _hq_redir('/consultancy/recipes', error='Cannot clone a Master Recipe that has no ingredients.')

        cl_cur = cl_conn.cursor()
        cl_cur.execute("BEGIN IMMEDIATE")
        ing_cols = _table_info_map(cl_cur, 'Ingredients')
        if not ing_cols:
            cl_conn.execute("ROLLBACK")
            return _hq_redir('/consultancy/recipes', error=f"Client store '{target_client}' is missing the Ingredients table.")

        cl_cur.execute("SELECT * FROM Ingredients")
        client_ings = [dict(r) for r in cl_cur.fetchall()]

        res = _clone_recipe_within_tx(
            hq_cur=hq_cur,
            cl_cur=cl_cur,
            client_ings=client_ings,
            recipe=recipe,
            target_client=target_client,
            actor=partner['display_name'],
            now_str=now_str,
            overrides=overrides,
            skip_existing_product=False
        )
        cl_conn.execute("COMMIT")
    except Exception as exc:
        try:
            cl_conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Clone failed (no changes made to {target_client}): {str(exc)}")
    finally:
        cl_conn.close()
        hq_conn.close()

    try:
        InventoryDB(target_db_path).update_all_product_costs()
    except Exception:
        pass

    hq_conn = get_hq_connection()
    try:
        entries_to_log = list(res.get('auto_cloned_subs', [])) + [res]
        for ent in entries_to_log:
            if ent.get('skipped'):
                continue
            hq_conn.execute("""
                INSERT INTO Master_Clone_History (
                    Recipe_ID, Recipe_Name, Target_Client, Target_Type, Created_Item_ID,
                    Ingredients_Matched, Ingredients_Created, Cloned_By, Cloned_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ent['recipe_id'], ent['recipe_name'], target_client, ent['recipe_type'],
                ent['created_item_id'], ent['matched_count'], ent['created_count'],
                partner['display_name'], now_str
            ))
        hq_conn.commit()
    finally:
        hq_conn.close()

    kind_label = "Prepped Sub-Recipe" if res['recipe_type'] == 'SUB_RECIPE' else "Menu Product"
    sub_note = f" (also auto-cloned {len(res['auto_cloned_subs'])} linked sub-recipe(s))" if res.get('auto_cloned_subs') else ""
    return _hq_redir(
        '/consultancy/recipes',
        msg=f"Cloned '{res['recipe_name']}' as {kind_label} ({res['created_item_id']}) to '{target_client}': {res['matched_count']} matched, {res['created_count']} created, procedures synced{sub_note}."
    )


# ==============================================================================
# BULK & PARENT-GROUP CLONE PREVIEW & EXECUTION (WITH PER-VARIANT PRICE OVERRIDE)
# ==============================================================================
@consultancy_bp.route('/recipes/preview-bulk-clone', methods=['POST'])
def preview_bulk_clone():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return jsonify({'ok': False, 'error': 'Partner session expired.'}), 401
    if not _partner_has_perm(partner, 'recipes'):
        return jsonify({'ok': False, 'error': 'Access Denied: Master Recipes permission required.'}), 403

    payload = request.get_json(silent=True) or {}
    target_client = _clean_text(payload.get('target_client'), '').lower()
    recipe_ids = [str(x).strip() for x in (payload.get('recipe_ids') or []) if str(x).strip()]

    if not target_client or not recipe_ids:
        return jsonify({'ok': False, 'error': 'Select a client store and at least one master recipe.'}), 400

    target_db_path = _resolve_client_db_path(target_client)
    if not target_db_path:
        return jsonify({'ok': False, 'error': f"Client store '{target_client}' database not found."}), 404

    hq_conn = get_hq_connection()
    cl_conn = sqlite3.connect(target_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    try:
        hq_cur = hq_conn.cursor()
        cl_cur = cl_conn.cursor()

        cl_cur.execute("SELECT * FROM Ingredients")
        client_ings = [dict(r) for r in cl_cur.fetchall()]

        existing_prod_names = set()
        if _table_info_map(cl_cur, 'Products'):
            cl_cur.execute("SELECT Product_Name FROM Products")
            existing_prod_names = {_clean_text(r['Product_Name'], '').lower() for r in cl_cur.fetchall()}

        items_summary = []
        unique_new_ings = set()
        unique_matched_ings = set()
        auto_subs = []

        for rid in recipe_ids:
            rec = _load_master_recipe(hq_cur, rid)
            if not rec:
                continue
            r_type = _clean_text(rec.get('Recipe_Type'), 'MENU_ITEM').upper()
            full_name = _format_product_display_name(rec['Recipe_Name'], rec.get('Variant_Name', ''))

            already_exists = False
            if r_type == 'SUB_RECIPE':
                already_exists = bool(_match_client_ingredient(client_ings, full_name, '', prefer_type='PREPPED'))
            else:
                already_exists = full_name.lower() in existing_prod_names

            est_cost = 0.0
            for ln in rec.get('ingredients', []):
                s_type = _clean_text(ln.get('Source_Type'), 'INGREDIENT').upper()
                qty = _safe_float(ln.get('Quantity'), 0.0)
                ln_unit = _normalize_unit(ln.get('Unit'), 'g')
                m = _match_client_ingredient(client_ings, ln['Ingredient_Name'], ln.get('Brand', ''), prefer_type='PREPPED' if s_type == 'SUB_RECIPE' else None)
                key = (ln['Ingredient_Name'].lower(), _clean_text(ln.get('Brand'), '').lower())
                if m:
                    unique_matched_ings.add(key)
                    base_u = _clean_text(m.get('Unit'), ln_unit)
                    cpu = _safe_float(m.get('Cost_Per_Unit'), 0.0) or _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
                    est_cost += _convert_input_to_base_qty(qty, ln_unit, base_u) * cpu
                else:
                    unique_new_ings.add(key)
                    cpu = _safe_float(ln.get('Ref_Unit_Cost'), 0.0)
                    est_cost += qty * cpu
                    if s_type == 'SUB_RECIPE' and ln.get('Linked_Sub_Recipe_ID') and ln['Linked_Sub_Recipe_ID'] not in recipe_ids:
                        auto_subs.append(ln['Ingredient_Name'])

            items_summary.append({
                'recipe_id': rid,
                'name': full_name,
                'parent_item': rec.get('Parent_Item', rec['Recipe_Name']),
                'variant_name': rec.get('Variant_Name', 'Regular'),
                'type': r_type,
                'category': rec.get('Category', 'General'),
                'already_exists': already_exists,
                'estimated_client_cost': round(est_cost, 2),
                'target_price': round(_safe_float(rec.get('Target_Selling_Price'), 0.0), 2)
            })

        return jsonify({
            'ok': True,
            'target_client': target_client,
            'target_store_empty': len(client_ings) == 0,
            'selected_count': len(items_summary),
            'already_exists_count': sum(1 for x in items_summary if x['already_exists']),
            'matched_ing_count': len(unique_matched_ings),
            'new_ing_count': len(unique_new_ings),
            'auto_sub_dependencies': sorted(list(set(auto_subs))),
            'items': items_summary
        })
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500
    finally:
        cl_conn.close()
        hq_conn.close()


@consultancy_bp.route('/recipes/bulk-clone', methods=['POST'])
def bulk_clone_recipes():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    target_client = _clean_text(request.form.get('target_client'), '').lower()
    recipe_ids = [str(x).strip() for x in request.form.getlist('recipe_ids[]') if str(x).strip()]
    skip_existing = (request.form.get('skip_existing') == 'yes')
    override_category = _clean_text(request.form.get('override_category'), '')

    if not target_client or not recipe_ids:
        return _hq_redir('/consultancy/recipes', error='Select a target client store and at least one master recipe for cloning.')

    target_db_path = _resolve_client_db_path(target_client)
    if not target_db_path:
        return _hq_redir('/consultancy/recipes', error=f"Client store '{target_client}' database not found.")

    hq_conn = get_hq_connection()
    cl_conn = sqlite3.connect(target_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    cl_conn.isolation_level = None

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    deployed_entries = []
    skipped_count = 0

    try:
        hq_cur = hq_conn.cursor()
        loaded = []
        for rid in recipe_ids:
            rec = _load_master_recipe(hq_cur, rid)
            if rec and rec.get('ingredients'):
                loaded.append(rec)

        if not loaded:
            return _hq_redir('/consultancy/recipes', error='None of the selected recipes had valid ingredients to clone.')

        loaded.sort(key=lambda r: 0 if _clean_text(r.get('Recipe_Type'), '').upper() == 'SUB_RECIPE' else 1)

        cl_cur = cl_conn.cursor()
        cl_cur.execute("BEGIN IMMEDIATE")
        if not _table_info_map(cl_cur, 'Ingredients'):
            cl_conn.execute("ROLLBACK")
            return _hq_redir('/consultancy/recipes', error=f"Client store '{target_client}' is missing the Ingredients table.")

        cl_cur.execute("SELECT * FROM Ingredients")
        client_ings = [dict(r) for r in cl_cur.fetchall()]

        visited_subs = set()
        for rec in loaded:
            rid = rec['Recipe_ID']
            per_overrides = {}
            if override_category:
                per_overrides['clone_category'] = override_category
            p_ovr = request.form.get(f"price_override_{rid}")
            if p_ovr is not None and str(p_ovr).strip() != '':
                per_overrides['clone_selling_price'] = _safe_float(p_ovr, 0.0)

            res = _clone_recipe_within_tx(
                hq_cur=hq_cur,
                cl_cur=cl_cur,
                client_ings=client_ings,
                recipe=rec,
                target_client=target_client,
                actor=partner['display_name'],
                now_str=now_str,
                overrides=per_overrides if per_overrides else None,
                skip_existing_product=skip_existing,
                visited_subs=visited_subs
            )
            if res.get('skipped'):
                skipped_count += 1
            else:
                deployed_entries.extend(res.get('auto_cloned_subs', []))
                deployed_entries.append(res)

        cl_conn.execute("COMMIT")
    except Exception as exc:
        try:
            cl_conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Clone failed (rolled back cleanly): {str(exc)}")
    finally:
        cl_conn.close()
        hq_conn.close()

    try:
        InventoryDB(target_db_path).update_all_product_costs()
    except Exception:
        pass

    hq_conn = get_hq_connection()
    try:
        for ent in deployed_entries:
            hq_conn.execute("""
                INSERT INTO Master_Clone_History (
                    Recipe_ID, Recipe_Name, Target_Client, Target_Type, Created_Item_ID,
                    Ingredients_Matched, Ingredients_Created, Cloned_By, Cloned_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ent['recipe_id'], ent['recipe_name'], target_client, ent['recipe_type'],
                ent['created_item_id'], ent['matched_count'], ent['created_count'],
                partner['display_name'], now_str
            ))
        hq_conn.commit()
    finally:
        hq_conn.close()

    skip_note = f" ({skipped_count} existing skipped)" if skipped_count > 0 else ""
    return _hq_redir(
        '/consultancy/recipes',
        msg=f"Deployment Complete: Cloned {len(deployed_entries)} recipe(s) & procedures to '{target_client}'{skip_note}."
    )
# ==============================================================================
# 1-CLICK CONSULTANCY HQ DATABASE BACKUP (ONLINE SNAPSHOT, ZERO LOCK RISK)
# ==============================================================================
@consultancy_bp.route('/backup')
def download_hq_backup():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'manage_partners'):
        return _hq_redir('/consultancy', error='Permission Denied: Downloading Consultancy HQ database backups requires Super Admin permission.')

    import tempfile
    ts_tag = datetime.now().strftime('%Y%m%d_%H%M%S')
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        src_conn = get_hq_connection()
        dst_conn = sqlite3.connect(tmp_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        with open(tmp_path, 'rb') as f:
            raw_db = f.read()

        buf = io.BytesIO(raw_db)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"knife_and_ember_hq_backup_{ts_tag}.db",
            mimetype='application/octet-stream'
        )
    except Exception as exc:
        return _hq_redir('/consultancy', error=f"Backup failed: {str(exc)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

# ==============================================================================
# IN-APP CONSULTANCY HQ DATABASE RESTORE (WITH VALIDATION & SAFETY SNAPSHOT)
# ==============================================================================
@consultancy_bp.route('/restore', methods=['POST'])
def restore_hq_backup():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'manage_partners'):
        return _hq_redir('/consultancy', error='Permission Denied: Restoring Consultancy HQ database backups requires Super Admin permission.')

    confirm_token = _clean_text(request.form.get('confirm_restore_token'), '').upper()
    if confirm_token != 'RESTORE':
        return _hq_redir('/consultancy', error="Restore cancelled: Type 'RESTORE' exactly to confirm replacing Consultancy HQ data.")

    uploaded_file = request.files.get('backup_file')
    if not uploaded_file or not uploaded_file.filename:
        return _hq_redir('/consultancy', error='Select a Consultancy HQ .db backup file to restore.')

    if not uploaded_file.filename.lower().endswith('.db'):
        return _hq_redir('/consultancy', error='Invalid file type: Only SQLite .db backup files are accepted.')

    raw_bytes = uploaded_file.stream.read()
    if len(raw_bytes) < 100 or not raw_bytes.startswith(b'SQLite format 3\x00'):
        return _hq_redir('/consultancy', error='Invalid SQLite database file: The uploaded file is corrupted or not a valid .db snapshot.')

    import tempfile
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        with open(tmp_path, 'wb') as tf:
            tf.write(raw_bytes)

        # 1. Validate SQLite integrity & Consultancy HQ schema BEFORE touching live HQ DB
        val_conn = sqlite3.connect(tmp_path, timeout=20.0)
        try:
            v_cur = val_conn.cursor()
            v_cur.execute("PRAGMA integrity_check")
            integ_row = v_cur.fetchone()
            if not integ_row or str(integ_row[0]).strip().lower() != 'ok':
                return _hq_redir('/consultancy', error='Backup integrity check failed. Restore aborted to protect live HQ data.')

            v_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            found_tables = {r[0] for r in v_cur.fetchall()}

            required_hq_tables = {'Partner_Users', 'Master_Recipes'}
            if not required_hq_tables.issubset(found_tables):
                if {'Products', 'Ingredients'}.issubset(found_tables) or 'Sales' in found_tables:
                    return _hq_redir(
                        '/consultancy',
                        error='Wrong database detected: That file is a Client Store database, not a Consultancy HQ backup. Use Settings -> Restore inside that client portal instead.'
                    )
                if 'users' in found_tables:
                    return _hq_redir(
                        '/consultancy',
                        error='Wrong database detected: That file is the master tenant users.db file, not a Consultancy HQ backup.'
                    )
                return _hq_redir(
                    '/consultancy',
                    error='Invalid Consultancy HQ backup: Required tables (Partner_Users, Master_Recipes) were not found in the uploaded file.'
                )

            v_cur.execute("SELECT COUNT(*) FROM Partner_Users WHERE UPPER(COALESCE(Active, 'Yes')) = 'YES'")
            active_partners_in_backup = int(v_cur.fetchone()[0] or 0)
            if active_partners_in_backup == 0:
                return _hq_redir('/consultancy', error='Restore aborted: Uploaded backup has no active partner accounts and would lock you out.')
        finally:
            val_conn.close()

        # 2. Save rolling pre-restore safety snapshot of current live HQ DB
        os.makedirs(os.path.dirname(CONSULTANCY_DB_PATH) or 'data', exist_ok=True)
        pre_restore_path = f"{os.path.splitext(CONSULTANCY_DB_PATH)[0]}.pre_restore.db"
        if os.path.exists(CONSULTANCY_DB_PATH):
            live_src = sqlite3.connect(CONSULTANCY_DB_PATH, timeout=20.0)
            snap_dst = sqlite3.connect(pre_restore_path, timeout=20.0)
            try:
                live_src.backup(snap_dst)
            finally:
                snap_dst.close()
                live_src.close()

        # 3. Restore uploaded snapshot into live CONSULTANCY_DB_PATH via SQLite online backup API
        up_src = sqlite3.connect(tmp_path, timeout=20.0)
        live_dst = sqlite3.connect(CONSULTANCY_DB_PATH, timeout=20.0)
        try:
            up_src.backup(live_dst)
        finally:
            live_dst.close()
            up_src.close()

        # 4. Run non-destructive migrations in case an older HQ backup was restored
        ensure_consultancy_tables()

        # 5. Gather restored counts & validate current partner session against restored Partner_Users
        chk_conn = get_hq_connection()
        try:
            c_cur = chk_conn.cursor()
            c_cur.execute("SELECT COUNT(*) FROM Master_Recipes")
            restored_recipes = int(c_cur.fetchone()[0] or 0)
            c_cur.execute("SELECT COUNT(*) FROM Master_Ingredients")
            restored_pantry = int(c_cur.fetchone()[0] or 0)
            c_cur.execute("SELECT COUNT(*) FROM Partner_Users WHERE UPPER(COALESCE(Active, 'Yes')) = 'YES'")
            restored_partners = int(c_cur.fetchone()[0] or 0)

            c_cur.execute(
                "SELECT Partner_ID, Username, Display_Name, Role, Active FROM Partner_Users WHERE LOWER(Username) = ?",
                (_clean_text(partner.get('username'), '').lower(),)
            )
            matched_partner = c_cur.fetchone()
        finally:
            chk_conn.close()

        if matched_partner and _clean_text(matched_partner['Active'], 'Yes').upper() == 'YES':
            session['consultancy_partner_id'] = matched_partner['Partner_ID']
            session['consultancy_username'] = matched_partner['Username']
            session['consultancy_name'] = matched_partner['Display_Name']
            session['consultancy_role'] = matched_partner['Role']
            return _hq_redir(
                '/consultancy',
                msg=f"Consultancy HQ Restored: {restored_recipes} Master Recipe(s), {restored_pantry} Pantry Ingredient(s), and {restored_partners} Active Partner(s). A pre-restore safety snapshot was saved automatically."
            )
        else:
            session.pop('consultancy_partner_id', None)
            session.pop('consultancy_username', None)
            session.pop('consultancy_name', None)
            session.pop('consultancy_role', None)
            return redirect('/consultancy/login')

    except Exception as exc:
        return _hq_redir('/consultancy', error=f"Restore failed: {str(exc)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


# ==============================================================================
# PRINTABLE CLIENT MENU COSTING & PRICING SUMMARY (MULTI-RECIPE PROPOSAL SHEET)
# ==============================================================================
@consultancy_bp.route('/recipes/costing-summary', methods=['GET', 'POST'])
def print_menu_costing_summary():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    if request.method == 'POST':
        selected_ids = [str(x).strip() for x in request.form.getlist('selected_ids[]') if str(x).strip()]
        cat_filter = _clean_text(request.form.get('category'), 'All') or 'All'
        include_subs = (request.form.get('include_subs') == 'yes')
    else:
        selected_ids = [str(x).strip() for x in request.args.getlist('selected_ids') if str(x).strip()]
        cat_filter = _clean_text(request.args.get('category'), 'All') or 'All'
        include_subs = (request.args.get('include_subs') == 'yes')

    conn = get_hq_connection()
    try:
        cur = conn.cursor()
        if selected_ids:
            placeholders = ", ".join(["?"] * len(selected_ids))
            cur.execute(
                f"SELECT * FROM Master_Recipes WHERE Recipe_ID IN ({placeholders}) ORDER BY Category ASC, Parent_Item ASC, Recipe_Name ASC, Variant_Name ASC",
                selected_ids
            )
            rows = [dict(r) for r in cur.fetchall()]
        else:
            cur.execute(
                "SELECT * FROM Master_Recipes WHERE COALESCE(Status, 'Active') != 'Archived' ORDER BY Category ASC, Parent_Item ASC, Recipe_Name ASC, Variant_Name ASC"
            )
            rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    filtered = []
    for rec in rows:
        r_type = _clean_text(rec.get('Recipe_Type'), 'MENU_ITEM').upper()
        if not selected_ids:
            if r_type == 'SUB_RECIPE' and not include_subs:
                continue
            if cat_filter != 'All' and _clean_text(rec.get('Category'), 'General') != cat_filter:
                continue

        cost = round(_safe_float(rec.get('Total_Cost'), 0.0), 2)
        price = round(_safe_float(rec.get('Target_Selling_Price'), 0.0), 2)
        target_fc = max(5.0, min(90.0, _safe_float(rec.get('Target_Food_Cost_Pct'), 28.0)))
        vat_mode = _clean_text(rec.get('Vat_Mode'), 'VAT_INCLUSIVE').upper()
        exact_sugg, round_sugg = _compute_suggested_price(cost, target_fc, vat_mode)
        gross_margin = round(price - cost, 2) if price > 0 else 0.0
        fc_pct = round((cost / price) * 100.0, 1) if price > 0 else 0.0
        net_vat_price = round(price / 1.12, 2) if price > 0 else 0.0
        fc_net_vat = round((cost / net_vat_price) * 100.0, 1) if net_vat_price > 0 else 0.0
        margin_pct = round((gross_margin / price) * 100.0, 1) if price > 0 else 0.0

        display_name = (
            _format_product_display_name(rec['Recipe_Name'], rec.get('Variant_Name', ''))
            if r_type != 'SUB_RECIPE' else rec['Recipe_Name']
        )

        filtered.append({
            'Recipe_ID': rec['Recipe_ID'],
            'Display_Name': display_name,
            'Parent_Item': _clean_text(rec.get('Parent_Item'), rec['Recipe_Name']),
            'Variant_Name': _clean_text(rec.get('Variant_Name'), 'Regular'),
            'Category': _clean_text(rec.get('Category'), 'General') or 'General',
            'Recipe_Type': r_type,
            'Status': _clean_text(rec.get('Status'), 'Active'),
            'Batch_Yield': _safe_float(rec.get('Batch_Yield'), 1.0),
            'Yield_Unit': _normalize_unit(rec.get('Yield_Unit'), 'g'),
            'Total_Cost': cost,
            'Target_Selling_Price': price,
            'Net_Vat_Price': net_vat_price,
            'Gross_Margin': gross_margin,
            'Margin_Pct': margin_pct,
            'Food_Cost_Pct': fc_pct,
            'Food_Cost_Net_Vat_Pct': fc_net_vat,
            'Target_Food_Cost_Pct': target_fc,
            'Suggested_Price': round_sugg,
            'Over_Target': (price > 0 and fc_pct > target_fc),
        })

    # Group by category with category subtotals
    cat_buckets = {}
    cat_order = []
    for item in filtered:
        c = item['Category']
        if c not in cat_buckets:
            cat_buckets[c] = []
            cat_order.append(c)
        cat_buckets[c].append(item)

    grouped_categories = []
    for c_name in cat_order:
        c_items = cat_buckets[c_name]
        priced = [x for x in c_items if x['Target_Selling_Price'] > 0 and x['Recipe_Type'] != 'SUB_RECIPE']
        sum_cost = sum(x['Total_Cost'] for x in priced)
        sum_price = sum(x['Target_Selling_Price'] for x in priced)
        sum_net = sum(x['Net_Vat_Price'] for x in priced)
        blended_fc = round((sum_cost / sum_price) * 100.0, 1) if sum_price > 0 else 0.0
        blended_fc_net = round((sum_cost / sum_net) * 100.0, 1) if sum_net > 0 else 0.0
        avg_cost = round(sum_cost / len(priced), 2) if priced else 0.0
        avg_price = round(sum_price / len(priced), 2) if priced else 0.0
        grouped_categories.append({
            'category': c_name,
            'items': c_items,
            'item_count': len(c_items),
            'priced_count': len(priced),
            'avg_cost': avg_cost,
            'avg_price': avg_price,
            'blended_fc': blended_fc,
            'blended_fc_net': blended_fc_net,
        })

    all_priced = [x for x in filtered if x['Target_Selling_Price'] > 0 and x['Recipe_Type'] != 'SUB_RECIPE']
    tot_cost_p = sum(x['Total_Cost'] for x in all_priced)
    tot_price_p = sum(x['Target_Selling_Price'] for x in all_priced)
    tot_net_p = sum(x['Net_Vat_Price'] for x in all_priced)
    tot_margin_p = sum(x['Gross_Margin'] for x in all_priced)

    summary_kpis = {
        'total_items': len(filtered),
        'priced_items': len(all_priced),
        'category_count': len(grouped_categories),
        'avg_cost': round(tot_cost_p / len(all_priced), 2) if all_priced else 0.0,
        'avg_price': round(tot_price_p / len(all_priced), 2) if all_priced else 0.0,
        'avg_margin': round(tot_margin_p / len(all_priced), 2) if all_priced else 0.0,
        'blended_fc_pct': round((tot_cost_p / tot_price_p) * 100.0, 1) if tot_price_p > 0 else 0.0,
        'blended_fc_net_vat_pct': round((tot_cost_p / tot_net_p) * 100.0, 1) if tot_net_p > 0 else 0.0,
        'blended_margin_pct': round((tot_margin_p / tot_price_p) * 100.0, 1) if tot_price_p > 0 else 0.0,
        'over_target_count': sum(1 for x in all_priced if x['Over_Target']),
    }

    return render_template(
        'consultancy_costing_summary.html',
        partner=partner,
        grouped_categories=grouped_categories,
        summary_kpis=summary_kpis,
        scope_label=(f"Selected Package ({len(filtered)} items)" if selected_ids else (f"Category: {cat_filter}" if cat_filter != 'All' else "Full Active Master Menu")),
        today_str=datetime.now().strftime('%B %d, %Y')
    )


# ==============================================================================
# PULL FROM CLIENT STORE (REVERSE CLONE: CLIENT STORE -> CONSULTANCY HQ)
# ==============================================================================
@consultancy_bp.route('/recipes/list-client-items')
def list_client_items_for_pull():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return jsonify({'ok': False, 'error': 'Partner session expired. Please log in again.'}), 401
    if not _partner_has_perm(partner, 'recipes'):
        return jsonify({'ok': False, 'error': 'Access Denied: Master Recipes permission required.'}), 403

    source_client = _clean_text(request.args.get('client'), '').lower()
    source_db_path = _resolve_client_db_path(source_client)
    if not source_db_path:
        return jsonify({'ok': False, 'error': f"Client store database for '{source_client}' not found."}), 404

    hq_conn = get_hq_connection()
    try:
        hq_cur = hq_conn.cursor()
        hq_cur.execute("SELECT Recipe_ID, Recipe_Name, Variant_Name, Recipe_Type FROM Master_Recipes")
        hq_menu_names = set()
        hq_sub_names = set()
        for r in hq_cur.fetchall():
            rt = _clean_text(r['Recipe_Type'], 'MENU_ITEM').upper()
            full_nm = _format_product_display_name(r['Recipe_Name'], r['Variant_Name']).lower()
            if rt == 'SUB_RECIPE':
                hq_sub_names.add(_clean_text(r['Recipe_Name'], '').lower())
                hq_sub_names.add(full_nm)
            else:
                hq_menu_names.add(full_nm)
                hq_menu_names.add(_clean_text(r['Recipe_Name'], '').lower())
    finally:
        hq_conn.close()

    cl_conn = sqlite3.connect(source_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    try:
        cl_cur = cl_conn.cursor()

        rec_counts = {}
        if _table_info_map(cl_cur, 'Recipes'):
            cl_cur.execute("SELECT Product_ID, COUNT(*) AS cnt FROM Recipes GROUP BY Product_ID")
            rec_counts = {str(r['Product_ID']): int(r['cnt']) for r in cl_cur.fetchall()}

        prep_counts = {}
        if _table_info_map(cl_cur, 'Prep_Recipes'):
            cl_cur.execute("SELECT Prepped_Ingredient_ID, COUNT(*) AS cnt FROM Prep_Recipes GROUP BY Prepped_Ingredient_ID")
            prep_counts = {str(r['Prepped_Ingredient_ID']): int(r['cnt']) for r in cl_cur.fetchall()}

        guide_ids = set()
        if _table_info_map(cl_cur, 'Recipe_Guides'):
            cl_cur.execute("SELECT Target_ID FROM Recipe_Guides WHERE TRIM(COALESCE(Procedures, '')) != '' OR TRIM(COALESCE(Description, '')) != ''")
            guide_ids = {str(r['Target_ID']) for r in cl_cur.fetchall()}

        items = []

        # 1. Menu Products
        if _table_info_map(cl_cur, 'Products'):
            cl_cur.execute("SELECT * FROM Products ORDER BY Category ASC, Product_Name ASC")
            for r in cl_cur.fetchall():
                d = dict(r)
                if _clean_text(d.get('Active'), 'Yes').upper() == 'NO':
                    continue
                pid = str(d.get('Product_ID', ''))
                pname = _clean_text(d.get('Product_Name'), '')
                if not pid or not pname:
                    continue
                b_cnt = rec_counts.get(pid, 0)
                items.append({
                    'pull_key': f"product::{pid}",
                    'item_id': pid,
                    'item_type': 'MENU_ITEM',
                    'name': pname,
                    'parent_item': _clean_text(d.get('Parent_Item'), pname) or pname,
                    'variant_name': _clean_text(d.get('Variant_Name'), 'Regular') or 'Regular',
                    'category': _clean_text(d.get('Category'), 'General') or 'General',
                    'cost_price': round(_safe_float(d.get('Cost_Price'), 0.0), 2),
                    'selling_price': round(_safe_float(d.get('Selling_Price'), 0.0), 2),
                    'bom_lines': b_cnt,
                    'has_guide': pid in guide_ids,
                    'exists_in_hq': pname.lower() in hq_menu_names
                })

        # 2. Prepped Sub-Recipes
        if _table_info_map(cl_cur, 'Ingredients'):
            cl_cur.execute("SELECT * FROM Ingredients WHERE UPPER(COALESCE(Ingredient_Type, 'RAW')) = 'PREPPED' ORDER BY Category ASC, Ingredient_Name ASC")
            for r in cl_cur.fetchall():
                d = dict(r)
                if _clean_text(d.get('Active'), 'Yes').upper() == 'NO':
                    continue
                iid = str(d.get('Ingredient_ID', ''))
                iname = _clean_text(d.get('Ingredient_Name'), '')
                if not iid or not iname:
                    continue
                b_cnt = prep_counts.get(iid, 0)
                items.append({
                    'pull_key': f"prep::{iid}",
                    'item_id': iid,
                    'item_type': 'SUB_RECIPE',
                    'name': iname,
                    'parent_item': iname,
                    'variant_name': 'Regular',
                    'category': _clean_text(d.get('Category'), 'Prep') or 'Prep',
                    'cost_price': round(_safe_float(d.get('Cost_Per_Unit'), 0.0), 4),
                    'selling_price': 0.0,
                    'bom_lines': b_cnt,
                    'has_guide': iid in guide_ids,
                    'exists_in_hq': iname.lower() in hq_sub_names
                })

        return jsonify({
            'ok': True,
            'source_client': source_client,
            'total_items': len(items),
            'items': items
        })
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500
    finally:
        cl_conn.close()


def _pull_single_client_item_into_hq(hq_cur, cl_cur, client_ing_by_id, guides_by_id, pantry_by_key, sub_by_name, item_kind, item_id, source_client, actor, now_str, dup_policy, visited_preps):
    """
    Pulls a single client store Product or PREPPED Ingredient (plus BOM, Prep_Notes, Recipe_Guides,
    and any referenced RAW/PREPPED ingredients) into Consultancy HQ inside an open transaction.
    """
    def _ensure_pantry_for_raw(raw_row):
        nm = _clean_text(raw_row.get('Ingredient_Name'), '')
        br = _clean_text(raw_row.get('Brand'), '')
        key = (nm.lower(), br.lower())
        if key in pantry_by_key:
            return pantry_by_key[key], False
        # Fallback match ignoring brand if blank
        if not br:
            for (k_nm, _k_br), p_obj in pantry_by_key.items():
                if k_nm == nm.lower():
                    return p_obj, False

        cat_i = _clean_text(raw_row.get('Category'), 'General') or 'General'
        unit_i = _normalize_unit(raw_row.get('Unit'), 'g')
        p_unit = _clean_text(raw_row.get('Purchase_Unit'), 'Pack') or 'Pack'
        p_size = max(0.0001, _safe_float(raw_row.get('Pack_Size'), 1.0))
        p_cost = max(0.0, _safe_float(raw_row.get('Purchase_Cost'), 0.0))
        u_cost = max(0.0, _safe_float(raw_row.get('Cost_Per_Unit'), 0.0))
        if u_cost <= 0 and p_cost > 0:
            u_cost = p_cost / p_size
        elif p_cost <= 0 and u_cost > 0:
            p_cost = round(u_cost * p_size, 2)
        supp = _clean_text(raw_row.get('Supplier'), '')

        _register_master_category(hq_cur, cat_i, 'PANTRY', now_str)
        new_mid = _next_seq_id(hq_cur, 'Master_Ingredients', 'Master_Ing_ID', 'MI-', pad=4)
        hq_cur.execute("""
            INSERT INTO Master_Ingredients (
                Master_Ing_ID, Ingredient_Name, Brand, Category, Unit, Purchase_Unit,
                Pack_Size, Pack_Cost, Yield_Pct, Unit_Cost, Supplier, Notes, Updated_By, Updated_At
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 100.0, ?, ?, ?, ?, ?)
        """, (
            new_mid, nm, br, cat_i, unit_i, p_unit,
            round(p_size, 4), round(p_cost, 2), round(u_cost, 6), supp,
            f"Pulled from client store '{source_client}'", actor, now_str
        ))
        new_obj = {
            'Master_Ing_ID': new_mid, 'Ingredient_Name': nm, 'Brand': br, 'Category': cat_i,
            'Unit': unit_i, 'Purchase_Unit': p_unit, 'Pack_Size': p_size, 'Pack_Cost': p_cost,
            'Yield_Pct': 100.0, 'Unit_Cost': u_cost
        }
        pantry_by_key[key] = new_obj
        return new_obj, True

    def _extract_guide_fields(tid):
        g = guides_by_id.get(str(tid))
        if not g:
            return '', '', '', '', '', ''
        desc = _clean_text(g.get('Description'), '')
        procs = _clean_text(g.get('Procedures'), '')
        if not procs and g.get('Steps_JSON'):
            try:
                parsed = json.loads(g['Steps_JSON'])
                if isinstance(parsed, list):
                    procs = "\n".join(
                        _clean_text(s.get('text'), '') for s in parsed if isinstance(s, dict) and _clean_text(s.get('text'), '')
                    )
            except Exception:
                pass
        st_loc = _clean_text(g.get('Storage'), '')
        sh_life = _clean_text(g.get('Shelf_Life'), '')
        p_time = _clean_text(g.get('Prep_Time'), '')
        combined_s = " | ".join([x for x in [st_loc, sh_life, p_time] if x])
        return procs, desc, st_loc, sh_life, p_time, combined_s

    pantry_created = 0
    auto_pulled_subs = 0

    if item_kind == 'prep':
        if str(item_id) in visited_preps:
            ex_row = client_ing_by_id.get(str(item_id))
            ex_sub = sub_by_name.get(_clean_text(ex_row.get('Ingredient_Name'), '').lower()) if ex_row else None
            return {'status': 'reused', 'recipe_id': ex_sub['Recipe_ID'] if ex_sub else '', 'pantry_created': 0, 'auto_subs': 0}

        visited_preps.add(str(item_id))
        prep_ing = client_ing_by_id.get(str(item_id))
        if not prep_ing:
            return {'status': 'skipped', 'recipe_id': '', 'pantry_created': 0, 'auto_subs': 0}

        p_name = _clean_text(prep_ing.get('Ingredient_Name'), '')
        p_cat = _clean_text(prep_ing.get('Category'), 'Prep') or 'Prep'
        y_unit = _normalize_unit(prep_ing.get('Unit'), 'g')
        _register_master_category(hq_cur, p_cat, 'MENU', now_str)

        # Fetch Prep_Recipes BOM rows
        bom_rows = []
        batch_yield = 1.0
        if _table_info_map(cl_cur, 'Prep_Recipes'):
            cl_cur.execute("SELECT * FROM Prep_Recipes WHERE Prepped_Ingredient_ID = ?", (str(item_id),))
            bom_rows = [dict(r) for r in cl_cur.fetchall()]
            if bom_rows:
                by_val = _safe_float(bom_rows[0].get('Batch_Yield'), 1.0)
                if by_val > 0:
                    batch_yield = by_val

        ex_sub = sub_by_name.get(p_name.lower())
        if ex_sub and dup_policy == 'skip_existing':
            return {'status': 'skipped', 'recipe_id': ex_sub['Recipe_ID'], 'pantry_created': 0, 'auto_subs': 0}

        procs, desc, st_loc, sh_life, p_time, combined_s = _extract_guide_fields(item_id)

        if ex_sub:
            rid = ex_sub['Recipe_ID']
            hq_cur.execute("""
                UPDATE Master_Recipes
                SET Category = ?, Batch_Yield = ?, Yield_Unit = ?,
                    Prep_Procedures = CASE WHEN ? != '' THEN ? ELSE Prep_Procedures END,
                    Plating_Guide = CASE WHEN ? != '' THEN ? ELSE Plating_Guide END,
                    Storage_Location = CASE WHEN ? != '' THEN ? ELSE Storage_Location END,
                    Shelf_Life = CASE WHEN ? != '' THEN ? ELSE Shelf_Life END,
                    Prep_Time = CASE WHEN ? != '' THEN ? ELSE Prep_Time END,
                    Storage_Shelf_Life = CASE WHEN ? != '' THEN ? ELSE Storage_Shelf_Life END,
                    Updated_By = ?, Updated_At = ?
                WHERE Recipe_ID = ?
            """, (
                p_cat, batch_yield, y_unit,
                procs, procs, desc, desc,
                st_loc, st_loc, sh_life, sh_life, p_time, p_time, combined_s, combined_s,
                actor, now_str, rid
            ))
            hq_cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
            status_out = 'updated'
        else:
            rid = _next_seq_id(hq_cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
            hq_cur.execute("""
                INSERT INTO Master_Recipes (
                    Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                    Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                    Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                    Prep_Procedures, Plating_Guide, Equipment_Notes,
                    Storage_Location, Shelf_Life, Prep_Time, Storage_Shelf_Life,
                    Allergens, Status, Created_By, Updated_By, Created_At, Updated_At
                ) VALUES (?, ?, ?, 'Regular', ?, 'SUB_RECIPE', '1 batch', ?, ?, 0.0, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, ?, ?, '', ?, ?, ?, ?, '', 'Active', ?, ?, ?, ?)
            """, (
                rid, p_name, p_name, p_cat, batch_yield, y_unit,
                procs, desc, st_loc, sh_life, p_time, combined_s,
                actor, actor, now_str, now_str
            ))
            sub_by_name[p_name.lower()] = {'Recipe_ID': rid, 'Recipe_Name': p_name, 'Batch_Yield': batch_yield, 'Yield_Unit': y_unit}
            status_out = 'created'

        for br_row in bom_rows:
            raw_id = str(br_row.get('Raw_Ingredient_ID', ''))
            raw_obj = client_ing_by_id.get(raw_id)
            if not raw_obj:
                continue
            stored_qty = _safe_float(br_row.get('Quantity_Required'), 0.0)
            if stored_qty <= 0:
                continue
            rec_unit = _normalize_unit(br_row.get('Unit') or raw_obj.get('Unit'), 'g')
            base_u = _normalize_unit(raw_obj.get('Unit'), rec_unit)
            disp_qty = _convert_base_to_display_qty(stored_qty, rec_unit, base_u)
            prep_note = _clean_text(br_row.get('Prep_Notes'), '')

            if _clean_text(raw_obj.get('Ingredient_Type'), 'RAW').upper() == 'PREPPED' and raw_id != str(item_id):
                sub_res = _pull_single_client_item_into_hq(
                    hq_cur, cl_cur, client_ing_by_id, guides_by_id, pantry_by_key, sub_by_name,
                    'prep', raw_id, source_client, actor, now_str, 'skip_existing', visited_preps
                )
                pantry_created += sub_res['pantry_created']
                if sub_res['status'] == 'created':
                    auto_pulled_subs += 1
                linked_rid = sub_res['recipe_id']
                hq_cur.execute("""
                    INSERT INTO Master_Recipe_Ingredients (
                        Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                        Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                        Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                    ) VALUES (?, 'SUB_RECIPE', '', ?, ?, 'In-House Sub-Recipe', 'Prep', ?, ?, 0.0, 1.0, 0.0, 'batch', 0.0, ?)
                """, (rid, linked_rid, _clean_text(raw_obj.get('Ingredient_Name'), ''), round(disp_qty, 4), rec_unit, prep_note))
            else:
                p_obj, was_new = _ensure_pantry_for_raw(raw_obj)
                if was_new:
                    pantry_created += 1
                u_cost = _safe_float(p_obj.get('Unit_Cost'), 0.0)
                eff_qty = _convert_input_to_base_qty(disp_qty, rec_unit, p_obj.get('Unit', rec_unit))
                hq_cur.execute("""
                    INSERT INTO Master_Recipe_Ingredients (
                        Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                        Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                        Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                    ) VALUES (?, 'INGREDIENT', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    rid, p_obj['Master_Ing_ID'], p_obj['Ingredient_Name'], p_obj.get('Brand', ''),
                    p_obj.get('Category', 'General'), round(disp_qty, 4), rec_unit,
                    round(u_cost, 6), round(_safe_float(p_obj.get('Pack_Size'), 1.0), 4),
                    round(_safe_float(p_obj.get('Pack_Cost'), 0.0), 2),
                    p_obj.get('Purchase_Unit', 'Pack'), round(eff_qty * u_cost, 4), prep_note
                ))

        return {'status': status_out, 'recipe_id': rid, 'pantry_created': pantry_created, 'auto_subs': auto_pulled_subs}

    # Otherwise: pull MENU_ITEM Product
    cl_cur.execute("SELECT * FROM Products WHERE Product_ID = ?", (str(item_id),))
    p_row = cl_cur.fetchone()
    if not p_row:
        return {'status': 'skipped', 'recipe_id': '', 'pantry_created': 0, 'auto_subs': 0}
    prod = dict(p_row)
    raw_pname = _clean_text(prod.get('Product_Name'), '')
    parent = _clean_text(prod.get('Parent_Item'), raw_pname) or raw_pname
    variant = _clean_text(prod.get('Variant_Name'), 'Regular') or 'Regular'
    recipe_nm = raw_pname
    if variant.lower() != 'regular' and recipe_nm.lower().endswith(f"({variant.lower()})"):
        recipe_nm = recipe_nm[:-(len(variant) + 2)].strip()
    cat_v = _clean_text(prod.get('Category'), 'General') or 'General'
    sell_p = max(0.0, _safe_float(prod.get('Selling_Price'), 0.0))
    _register_master_category(hq_cur, cat_v, 'MENU', now_str)

    full_disp = _format_product_display_name(recipe_nm, variant).lower()
    hq_cur.execute("SELECT Recipe_ID, Recipe_Name, Variant_Name FROM Master_Recipes WHERE UPPER(Recipe_Type) != 'SUB_RECIPE'")
    matched_rid = None
    for ex_r in hq_cur.fetchall():
        ex_full = _format_product_display_name(ex_r['Recipe_Name'], ex_r['Variant_Name']).lower()
        if ex_full == full_disp:
            matched_rid = ex_r['Recipe_ID']
            break

    if matched_rid and dup_policy == 'skip_existing':
        return {'status': 'skipped', 'recipe_id': matched_rid, 'pantry_created': 0, 'auto_subs': 0}

    procs, desc, st_loc, sh_life, p_time, combined_s = _extract_guide_fields(item_id)

    if matched_rid:
        rid = matched_rid
        hq_cur.execute("""
            UPDATE Master_Recipes
            SET Recipe_Name = ?, Parent_Item = ?, Variant_Name = ?, Category = ?, Target_Selling_Price = ?,
                Prep_Procedures = CASE WHEN ? != '' THEN ? ELSE Prep_Procedures END,
                Plating_Guide = CASE WHEN ? != '' THEN ? ELSE Plating_Guide END,
                Updated_By = ?, Updated_At = ?
            WHERE Recipe_ID = ?
        """, (recipe_nm, parent, variant, cat_v, round(sell_p, 2), procs, procs, desc, desc, actor, now_str, rid))
        hq_cur.execute("DELETE FROM Master_Recipe_Ingredients WHERE Recipe_ID = ?", (rid,))
        status_out = 'updated'
    else:
        rid = _next_seq_id(hq_cur, 'Master_Recipes', 'Recipe_ID', 'MR-', pad=4)
        hq_cur.execute("""
            INSERT INTO Master_Recipes (
                Recipe_ID, Recipe_Name, Parent_Item, Variant_Name, Category, Recipe_Type,
                Serving_Size, Batch_Yield, Yield_Unit, Target_Selling_Price,
                Target_Food_Cost_Pct, Vat_Mode, Total_Cost, Food_Cost_Pct, Gross_Margin,
                Prep_Procedures, Plating_Guide, Equipment_Notes,
                Storage_Location, Shelf_Life, Prep_Time, Storage_Shelf_Life,
                Allergens, Status, Created_By, Updated_By, Created_At, Updated_At
            ) VALUES (?, ?, ?, ?, ?, 'MENU_ITEM', '1 serving', 1.0, 'g', ?, 28.0, 'VAT_INCLUSIVE', 0.0, 0.0, 0.0, ?, ?, '', ?, ?, ?, ?, '', 'Active', ?, ?, ?, ?)
        """, (
            rid, recipe_nm, parent, variant, cat_v, round(sell_p, 2),
            procs, desc, st_loc, sh_life, p_time, combined_s,
            actor, actor, now_str, now_str
        ))
        status_out = 'created'

    bom_rows = []
    if _table_info_map(cl_cur, 'Recipes'):
        cl_cur.execute("SELECT * FROM Recipes WHERE Product_ID = ?", (str(item_id),))
        bom_rows = [dict(r) for r in cl_cur.fetchall()]

    for br_row in bom_rows:
        ing_id = str(br_row.get('Ingredient_ID', ''))
        ing_obj = client_ing_by_id.get(ing_id)
        if not ing_obj:
            continue
        stored_qty = _safe_float(br_row.get('Quantity_Required'), 0.0)
        if stored_qty <= 0:
            continue
        rec_unit = _normalize_unit(br_row.get('Unit') or ing_obj.get('Unit'), 'g')
        base_u = _normalize_unit(ing_obj.get('Unit'), rec_unit)
        disp_qty = _convert_base_to_display_qty(stored_qty, rec_unit, base_u)
        prep_note = _clean_text(br_row.get('Prep_Notes'), '')

        if _clean_text(ing_obj.get('Ingredient_Type'), 'RAW').upper() == 'PREPPED':
            sub_res = _pull_single_client_item_into_hq(
                hq_cur, cl_cur, client_ing_by_id, guides_by_id, pantry_by_key, sub_by_name,
                'prep', ing_id, source_client, actor, now_str, 'skip_existing', visited_preps
            )
            pantry_created += sub_res['pantry_created']
            if sub_res['status'] == 'created':
                auto_pulled_subs += 1
            linked_rid = sub_res['recipe_id']
            hq_cur.execute("""
                INSERT INTO Master_Recipe_Ingredients (
                    Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                    Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                    Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                ) VALUES (?, 'SUB_RECIPE', '', ?, ?, 'In-House Sub-Recipe', 'Prep', ?, ?, 0.0, 1.0, 0.0, 'batch', 0.0, ?)
            """, (rid, linked_rid, _clean_text(ing_obj.get('Ingredient_Name'), ''), round(disp_qty, 4), rec_unit, prep_note))
        else:
            p_obj, was_new = _ensure_pantry_for_raw(ing_obj)
            if was_new:
                pantry_created += 1
            u_cost = _safe_float(p_obj.get('Unit_Cost'), 0.0)
            eff_qty = _convert_input_to_base_qty(disp_qty, rec_unit, p_obj.get('Unit', rec_unit))
            hq_cur.execute("""
                INSERT INTO Master_Recipe_Ingredients (
                    Recipe_ID, Source_Type, Master_Ing_ID, Linked_Sub_Recipe_ID,
                    Ingredient_Name, Brand, Ingredient_Category, Quantity, Unit,
                    Ref_Unit_Cost, Ref_Pack_Size, Ref_Pack_Cost, Ref_Purchase_Unit, Line_Cost, Prep_Note
                ) VALUES (?, 'INGREDIENT', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                rid, p_obj['Master_Ing_ID'], p_obj['Ingredient_Name'], p_obj.get('Brand', ''),
                p_obj.get('Category', 'General'), round(disp_qty, 4), rec_unit,
                round(u_cost, 6), round(_safe_float(p_obj.get('Pack_Size'), 1.0), 4),
                round(_safe_float(p_obj.get('Pack_Cost'), 0.0), 2),
                p_obj.get('Purchase_Unit', 'Pack'), round(eff_qty * u_cost, 4), prep_note
            ))

    return {'status': status_out, 'recipe_id': rid, 'pantry_created': pantry_created, 'auto_subs': auto_pulled_subs}


@consultancy_bp.route('/recipes/pull-from-client', methods=['POST'])
def pull_recipes_from_client():
    ensure_consultancy_tables()
    partner = _current_partner()
    if not partner:
        return redirect('/consultancy/login')
    if not _partner_has_perm(partner, 'recipes'):
        return _hq_redir('/consultancy', error='Access Denied: Master Recipes permission required.')

    source_client = _clean_text(request.form.get('source_client'), '').lower()
    pull_keys = [str(x).strip() for x in request.form.getlist('pull_keys[]') if str(x).strip()]
    dup_policy = _clean_text(request.form.get('duplicate_policy'), 'skip_existing').lower()
    if dup_policy not in ('skip_existing', 'update_existing'):
        dup_policy = 'skip_existing'

    if not source_client or not pull_keys:
        return _hq_redir('/consultancy/recipes', error='Select a client store and at least one item to pull into Consultancy HQ.')

    source_db_path = _resolve_client_db_path(source_client)
    if not source_db_path:
        return _hq_redir('/consultancy/recipes', error=f"Client store '{source_client}' database not found.")

    cl_conn = sqlite3.connect(source_db_path, timeout=20.0)
    cl_conn.row_factory = sqlite3.Row
    hq_conn = get_hq_connection()
    hq_conn.isolation_level = None

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    actor = partner['display_name']

    try:
        cl_cur = cl_conn.cursor()
        client_ing_by_id = {}
        if _table_info_map(cl_cur, 'Ingredients'):
            cl_cur.execute("SELECT * FROM Ingredients")
            client_ing_by_id = {str(r['Ingredient_ID']): dict(r) for r in cl_cur.fetchall()}

        guides_by_id = {}
        if _table_info_map(cl_cur, 'Recipe_Guides'):
            cl_cur.execute("SELECT * FROM Recipe_Guides")
            guides_by_id = {str(r['Target_ID']): dict(r) for r in cl_cur.fetchall()}

        hq_cur = hq_conn.cursor()
        hq_cur.execute("BEGIN IMMEDIATE")

        hq_cur.execute("SELECT * FROM Master_Ingredients")
        pantry_by_key = {
            (_clean_text(r['Ingredient_Name'], '').lower(), _clean_text(r['Brand'], '').lower()): dict(r)
            for r in hq_cur.fetchall()
        }

        hq_cur.execute("SELECT Recipe_ID, Recipe_Name, Batch_Yield, Yield_Unit FROM Master_Recipes WHERE UPPER(Recipe_Type) = 'SUB_RECIPE'")
        sub_by_name = {_clean_text(r['Recipe_Name'], '').lower(): dict(r) for r in hq_cur.fetchall()}

        # Pull prepped items before menu products
        parsed_targets = []
        for pk in pull_keys:
            if '::' in pk:
                kind, iid = pk.split('::', 1)
                if kind in ('prep', 'product') and iid:
                    parsed_targets.append((kind, iid))
        parsed_targets.sort(key=lambda x: 0 if x[0] == 'prep' else 1)

        created_cnt = updated_cnt = skipped_cnt = pantry_added = auto_subs = 0
        visited_preps = set()

        for kind, iid in parsed_targets:
            res = _pull_single_client_item_into_hq(
                hq_cur, cl_cur, client_ing_by_id, guides_by_id, pantry_by_key, sub_by_name,
                kind, iid, source_client, actor, now_str, dup_policy, visited_preps
            )
            pantry_added += res['pantry_created']
            auto_subs += res['auto_subs']
            if res['status'] == 'created':
                created_cnt += 1
            elif res['status'] == 'updated':
                updated_cnt += 1
            elif res['status'] == 'skipped':
                skipped_cnt += 1

        _recalculate_all_master_recipes(hq_cur, touched_pantry_ids=None)
        hq_conn.execute("COMMIT")
    except Exception as exc:
        try:
            hq_conn.execute("ROLLBACK")
        except Exception:
            pass
        return _hq_redir('/consultancy/recipes', error=f"Reverse clone failed: {str(exc)}")
    finally:
        cl_conn.close()
        hq_conn.close()

    extra_parts = []
    if pantry_added > 0:
        extra_parts.append(f"{pantry_added} new pantry item(s)")
    if auto_subs > 0:
        extra_parts.append(f"{auto_subs} auto-pulled sub-recipe(s)")
    if skipped_cnt > 0:
        extra_parts.append(f"{skipped_cnt} skipped")
    extra_str = f" ({', '.join(extra_parts)})" if extra_parts else ""

    return _hq_redir(
        '/consultancy/recipes',
        msg=f"Pulled from '{source_client.upper()}': {created_cnt} created, {updated_cnt} updated in Master Library{extra_str}."
    )
# Mount Phase 2A: Proposal & Agreement Builder routes onto consultancy_bp (zero changes to app.py)
from routes.consultancy_proposals import register_proposal_routes
register_proposal_routes(consultancy_bp)
# Mount Phase 2B: Multi-Ledger Partner Fund Tracker routes onto consultancy_bp (zero changes to app.py)
from routes.consultancy_funds import register_fund_routes
register_fund_routes(consultancy_bp)
# Mount Phase 3: Modular Project Checklists & Handover Certificate routes onto consultancy_bp (zero changes to app.py)
from routes.consultancy_checklists import register_checklist_routes
register_checklist_routes(consultancy_bp)
# Mount Phase 3B: Shared Client Visit & Training Calendar routes onto consultancy_bp (zero changes to app.py)
from routes.consultancy_calendar import register_calendar_routes
register_calendar_routes(consultancy_bp)
# Mount Super-Super Admin Client Stores & /admin Credential Manager routes onto consultancy_bp (zero changes to app.py)
from routes.consultancy_clients import register_client_admin_routes
register_client_admin_routes(consultancy_bp)
