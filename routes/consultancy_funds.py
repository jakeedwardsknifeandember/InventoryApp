# routes/consultancy_funds.py - Phase 2B: Multi-Ledger Partner Fund Tracker (KE Shared + Jake Solo + Myrvyne Solo),
# Clean Journal Entry Chart of Accounts, Editable Suggested Allocation %, MariBank/BPI/GCash Wallet Reconciliation,
# Out-of-Pocket Reimbursements, Phase 2A Signed Proposal / PDC Queue Sync, Owner+Admin Override Access Logs, Excel Export & Printable A4 Financial Statement.
from flask import request, redirect, session, render_template, send_file
from datetime import datetime, date
from urllib.parse import quote
import pandas as pd
import sqlite3
import json
import math
import io
import re

LEDGER_SCOPES = [
    ('KE_SHARED', 'KE Shared Fund', 'Joint Knife & Ember projects, shared expenses, and reserves'),
    ('PERSONAL_JAKE', 'Jake — Solo', 'Personal retainers, solo consulting, and individual expenses (100% separate from KE)'),
    ('PERSONAL_MYRVYNE', 'Myrvyne — Solo', 'Personal menu dev projects and individual expenses (100% separate from KE)'),
]
LEDGER_SCOPE_MAP = {k: (lbl, sub) for k, lbl, sub in LEDGER_SCOPES}

JOURNAL_ACCOUNTS = {
    'INFLOW': [
        'Client Revenue — Project / Retainer',
        'Client Reimbursement (Pass-Through)',
        'Bank Interest / Other Income',
        'Partner Capital Injection',
    ],
    'EXPENSE': [
        'Marketing, Ads & Content',
        'Travel, Site Visits & Client Ops',
        'Software & Subscriptions',
        'Uniforms & Branded Merch',
        'Meals & Representation',
        'R&D Supplies & Printing',
        'Equipment & Smallwares',
        'Taxes, Permits & Professional Services',
        'Bank & Transfer Fees',
        'Miscellaneous OpEx',
    ],
    'PAYOUT': [
        'Partner Prof. Fee (Draw)',
        'Sales / Closer Commission',
        'Partner / Crew Labor',
        'Partner Expense Reimbursement',
    ],
    'TRANSFER': [
        'Internal Transfer (Wallet to Wallet)',
    ],
}

PARTNER_NAMES = ['Jake', 'Myrvyne']

# System Admin logins that retain full view & edit override on locked solo ledgers.
# Pin strictly to specific admin username(s) — NOT a shared role like 'Managing Partner'.
# Currently set to 'partner' (PRT-001 Founding Partner). If you later create a personal login
# exclusively for yourself, replace 'partner' with that username (and disable or restrict @partner).
DEVELOPER_ADMIN_USERNAMES = {'partner'}

DEFAULT_WALLETS = [
    ('WLT-KE-BPI', 'KE_SHARED', 'BPI Checking (KE Portion)', 'BANK', 0.0, 0, 'PDC check-clearing bridge / legacy KE operating cash'),
    ('WLT-KE-MARI', 'KE_SHARED', 'MariBank (KE Reserve / Main)', 'DIGITAL_BANK', 0.0, 1, 'Interest-earning dedicated KE reserve / primary hub'),
    ('WLT-KE-GCASH', 'KE_SHARED', 'GCash / Petty Cash (KE)', 'EWALLET', 0.0, 0, 'Quick on-site mobile payments'),
    ('WLT-JK-BPI', 'PERSONAL_JAKE', 'BPI Checking (Jake Personal)', 'BANK', 0.0, 0, 'Personal checking / retainer PDC clearing'),
    ('WLT-JK-MARI', 'PERSONAL_JAKE', 'MariBank (Jake Personal)', 'DIGITAL_BANK', 0.0, 1, 'Personal savings & operating reserve'),
    ('WLT-JK-GCASH', 'PERSONAL_JAKE', 'GCash / Cash (Jake)', 'EWALLET', 0.0, 0, 'Personal e-wallet & cash'),
    ('WLT-MY-BANK', 'PERSONAL_MYRVYNE', 'Primary Bank (Myrvyne)', 'BANK', 0.0, 0, 'Personal bank account for solo menu projects'),
    ('WLT-MY-GCASH', 'PERSONAL_MYRVYNE', 'GCash / Cash (Myrvyne)', 'EWALLET', 0.0, 0, 'Personal e-wallet & cash'),
]

DEFAULT_ALLOCATION_RULES = [
    # KE Shared: Data-driven 7-bucket baseline (40/10/20/10/10/5/5 = 100%)
    ('AR-KE-01', 'KE_SHARED', 'Professional Fee', 40.0, ['Partner Prof. Fee (Draw)'], 1),
    ('AR-KE-02', 'KE_SHARED', 'Marketing, Ads & Content', 10.0, ['Marketing, Ads & Content'], 2),
    ('AR-KE-03', 'KE_SHARED', 'Ops, Travel, SaaS & Admin', 20.0, [
        'Travel, Site Visits & Client Ops', 'Software & Subscriptions', 'Uniforms & Branded Merch',
        'Meals & Representation', 'R&D Supplies & Printing', 'Equipment & Smallwares',
        'Taxes, Permits & Professional Services', 'Bank & Transfer Fees', 'Miscellaneous OpEx'
    ], 3),
    ('AR-KE-04', 'KE_SHARED', 'Labor', 10.0, ['Partner / Crew Labor'], 4),
    ('AR-KE-05', 'KE_SHARED', 'Closer Commission', 10.0, ['Sales / Closer Commission'], 5),
    ('AR-KE-06', 'KE_SHARED', 'Long Term Fund (MariBank)', 5.0, ['__RESERVE_LTF__'], 6),
    ('AR-KE-07', 'KE_SHARED', 'Emergency Fund', 5.0, ['__RESERVE_EF__'], 7),
    # Personal Solo Defaults (Editable!)
    ('AR-JK-01', 'PERSONAL_JAKE', 'Owner Take-Home', 60.0, ['Partner Prof. Fee (Draw)', 'Sales / Closer Commission'], 1),
    ('AR-JK-02', 'PERSONAL_JAKE', 'Ops, Travel & Client Costs', 20.0, [
        'Travel, Site Visits & Client Ops', 'Meals & Representation', 'Marketing, Ads & Content',
        'R&D Supplies & Printing', 'Uniforms & Branded Merch', 'Miscellaneous OpEx', 'Bank & Transfer Fees'
    ], 2),
    ('AR-JK-03', 'PERSONAL_JAKE', 'Tax & Personal Reserve', 15.0, ['__RESERVE_LTF__', 'Taxes, Permits & Professional Services'], 3),
    ('AR-JK-04', 'PERSONAL_JAKE', 'Software & Tools', 5.0, ['Software & Subscriptions', 'Equipment & Smallwares'], 4),
    ('AR-MY-01', 'PERSONAL_MYRVYNE', 'Owner Take-Home', 60.0, ['Partner Prof. Fee (Draw)', 'Sales / Closer Commission'], 1),
    ('AR-MY-02', 'PERSONAL_MYRVYNE', 'R&D, Ingredients & Ops', 20.0, [
        'R&D Supplies & Printing', 'Travel, Site Visits & Client Ops', 'Meals & Representation',
        'Marketing, Ads & Content', 'Uniforms & Branded Merch', 'Miscellaneous OpEx', 'Bank & Transfer Fees'
    ], 2),
    ('AR-MY-03', 'PERSONAL_MYRVYNE', 'Tax & Personal Reserve', 15.0, ['__RESERVE_LTF__', 'Taxes, Permits & Professional Services'], 3),
    ('AR-MY-04', 'PERSONAL_MYRVYNE', 'Software & Tools', 5.0, ['Software & Subscriptions', 'Equipment & Smallwares'], 4),
]

LEGACY_2026_KE_ENTRIES = [
    ('2026-01-15', 'INFLOW', 'Client Revenue — Project / Retainer', 40000.0, 'WLT-KE-BPI', '', '', 'Brew Box', 'Brew Box', ''),
    ('2026-01-15', 'PAYOUT', 'Partner Prof. Fee (Draw)', 8000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Professional Fee'),
    ('2026-01-15', 'PAYOUT', 'Partner Prof. Fee (Draw)', 8000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Professional Fee'),
    ('2026-01-15', 'PAYOUT', 'Partner / Crew Labor', 2000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Labor'),
    ('2026-01-15', 'PAYOUT', 'Partner / Crew Labor', 2000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Labor'),
    ('2026-01-15', 'PAYOUT', 'Sales / Closer Commission', 4000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Closer Commission'),
    ('2026-01-15', 'TRANSFER', 'Internal Transfer (Wallet to Wallet)', 2000.0, 'WLT-KE-BPI', 'WLT-KE-MARI', '', 'KE General Overhead', 'Transfer to MariBank Long Term Fund', 'Legacy Excel Tag: Long Term Fund deposit to MariBank'),
    ('2026-02-02', 'EXPENSE', 'Software & Subscriptions', 365.72, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-03-02', 'EXPENSE', 'Software & Subscriptions', 842.95, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-03-18', 'EXPENSE', 'Travel, Site Visits & Client Ops', 3000.0, 'WLT-KE-BPI', '', '', 'Anesi', 'Bulacan - Carmona Anesi', 'Legacy Excel Tag: Marketing'),
    ('2026-03-18', 'EXPENSE', 'Meals & Representation', 1040.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Army Navy Slex', 'Legacy Excel Tag: Marketing'),
    ('2026-03-18', 'EXPENSE', 'Marketing, Ads & Content', 5807.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Class Ads', 'Legacy Excel Tag: Marketing'),
    ('2026-03-19', 'EXPENSE', 'Marketing, Ads & Content', 2500.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Class ads', 'Legacy Excel Tag: Marketing'),
    ('2026-04-01', 'EXPENSE', 'Software & Subscriptions', 888.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-04-06', 'INFLOW', 'Client Revenue — Project / Retainer', 100000.0, 'WLT-KE-BPI', '', '', 'Anesi', 'Anesi', ''),
    ('2026-04-06', 'PAYOUT', 'Partner Prof. Fee (Draw)', 20000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Professional Fee'),
    ('2026-04-06', 'PAYOUT', 'Partner Prof. Fee (Draw)', 20000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Professional Fee'),
    ('2026-04-06', 'PAYOUT', 'Sales / Closer Commission', 5000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Closer Commission'),
    ('2026-04-06', 'PAYOUT', 'Sales / Closer Commission', 5000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Closer Commission'),
    ('2026-04-06', 'TRANSFER', 'Internal Transfer (Wallet to Wallet)', 5000.0, 'WLT-KE-BPI', 'WLT-KE-MARI', '', 'KE General Overhead', 'Transfer to MariBank Long Term Fund', 'Legacy Excel Tag: Long Term Fund deposit to MariBank'),
    ('2026-04-21', 'EXPENSE', 'Travel, Site Visits & Client Ops', 5000.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Bulacan - Tagaytay', 'Legacy Excel Tag: Marketing'),
    ('2026-04-24', 'INFLOW', 'Client Revenue — Project / Retainer', 100000.0, 'WLT-KE-BPI', '', '', 'Cafe Silvina', 'Cafe Silvina', 'Legacy Excel: Revenue sheet had 2024-04-24 typo; Operating Fund date 2026-04-24 used'),
    ('2026-04-24', 'PAYOUT', 'Partner Prof. Fee (Draw)', 20000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Professional Fee'),
    ('2026-04-24', 'PAYOUT', 'Partner Prof. Fee (Draw)', 20000.0, 'WLT-KE-BPI', '', 'Myrvyne', 'KE General Overhead', 'Myrvyne', 'Legacy Excel Tag: Professional Fee'),
    ('2026-04-24', 'PAYOUT', 'Sales / Closer Commission', 10000.0, 'WLT-KE-BPI', '', 'Jake', 'KE General Overhead', 'Jake', 'Legacy Excel Tag: Closer Commission'),
    ('2026-04-24', 'TRANSFER', 'Internal Transfer (Wallet to Wallet)', 5000.0, 'WLT-KE-BPI', 'WLT-KE-MARI', '', 'KE General Overhead', 'Transfer to MariBank Long Term Fund', 'Legacy Excel Tag: Long Term Fund deposit to MariBank'),
    ('2026-04-24', 'EXPENSE', 'Bank & Transfer Fees', 20.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'UB to BPI', 'Legacy Excel Tag: Marketing'),
    ('2026-05-01', 'EXPENSE', 'Software & Subscriptions', 896.41, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-05-15', 'EXPENSE', 'Travel, Site Visits & Client Ops', 5000.0, 'WLT-KE-BPI', '', '', 'Boss Merbs', 'Boss merbs Munti - Cavs - Tags - Day Rate - Newspaper', 'Legacy Excel Tag: Marketing'),
    ('2026-05-15', 'EXPENSE', 'Travel, Site Visits & Client Ops', 4500.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Bulacan - Tagaytay - Day Rate', 'Legacy Excel Tag: Marketing'),
    ('2026-06-01', 'EXPENSE', 'Software & Subscriptions', 897.66, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-07-01', 'EXPENSE', 'Software & Subscriptions', 896.56, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-08-03', 'EXPENSE', 'Software & Subscriptions', 894.25, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-08-06', 'EXPENSE', 'Marketing, Ads & Content', 18000.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Unmute Studios', 'Legacy Excel Tag: Marketing'),
    ('2026-08-06', 'EXPENSE', 'Uniforms & Branded Merch', 1300.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Tshirt', 'Legacy Excel Tag: Marketing'),
    ('2026-08-06', 'EXPENSE', 'Marketing, Ads & Content', 18000.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Photo Video', 'Legacy Excel Tag: Marketing'),
    ('2026-08-24', 'EXPENSE', 'Travel, Site Visits & Client Ops', 1500.0, 'WLT-KE-BPI', '', '', 'Riva Cafe', 'Riva Visit 8-23-26', 'Legacy Excel Tag: Marketing'),
    ('2026-09-01', 'EXPENSE', 'Software & Subscriptions', 911.84, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-09-05', 'EXPENSE', 'Meals & Representation', 645.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Starbucks Evia', 'Legacy Excel Tag: Marketing'),
    ('2026-09-30', 'EXPENSE', 'Travel, Site Visits & Client Ops', 2000.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Myrvs Transpo', 'Legacy Excel Tag: Marketing'),
    ('2026-09-30', 'EXPENSE', 'Uniforms & Branded Merch', 1900.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Shirt Print', 'Legacy Excel Tag: Marketing'),
    ('2026-09-30', 'EXPENSE', 'Travel, Site Visits & Client Ops', 500.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Jake Transpo', 'Legacy Excel Tag: Marketing'),
    ('2026-09-30', 'EXPENSE', 'Uniforms & Branded Merch', 3121.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'TIktok Shirts', 'Legacy Excel Tag: Marketing'),
    ('2026-10-03', 'EXPENSE', 'Software & Subscriptions', 916.61, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-10-20', 'EXPENSE', 'Travel, Site Visits & Client Ops', 5000.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Stainless Transpo', 'Legacy Excel Tag: Marketing'),
    ('2026-11-01', 'EXPENSE', 'Software & Subscriptions', 930.82, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-11-03', 'EXPENSE', 'Uniforms & Branded Merch', 950.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Uniform Print GCASH', 'Legacy Excel Tag: Marketing | Note: GCASH mentioned in description; booked in BPI Operating ledger to match Excel balance'),
    ('2026-11-03', 'EXPENSE', 'Uniforms & Branded Merch', 950.0, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Uniform Print BPI', 'Legacy Excel Tag: Marketing'),
    ('2026-12-01', 'EXPENSE', 'Software & Subscriptions', 931.3, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Google Workspace', 'Legacy Excel Tag: Marketing'),
    ('2026-11-23', 'EXPENSE', 'Meals & Representation', 1361.61, 'WLT-KE-BPI', '', '', 'KE General Overhead', 'Hungry Homies', 'Legacy Excel Tag: Marketing'),
]


def _clean_text(val, default=''):
    if val is None:
        return default
    t = str(val).strip()
    if t.lower() in ('nan', 'none', 'null'):
        return default
    return t


def _safe_float(val, default=0.0):
    if val is None:
        return default
    if isinstance(val, (int, float)):
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    t = _clean_text(val, '')
    if not t:
        return default
    cleaned = re.sub(r'[^0-9.\-]', '', t.replace(',', ''))
    if not cleaned or cleaned in ('-', '.', '-.'):
        return default
    try:
        num = float(cleaned)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except (ValueError, TypeError):
        return default


def _next_seq_id(cur, table_name, id_col, prefix, pad=4):
    cur.execute(f"SELECT {id_col} FROM {table_name} WHERE {id_col} LIKE ?", (f"{prefix}%",))
    mx = 0
    plen = len(prefix)
    for (eid,) in cur.fetchall():
        if eid and str(eid)[plen:].isdigit():
            v = int(str(eid)[plen:])
            if v > mx:
                mx = v
    return f"{prefix}{mx + 1:0{pad}d}"


def _redir(path, msg=None, error=None, alert_type='success', extra=None):
    params = []
    if extra:
        for k, v in extra.items():
            if v is not None and str(v) != '':
                params.append(f"{quote(str(k))}={quote(str(v))}")
    if msg:
        params.append(f"msg={quote(str(msg))}")
        params.append(f"alert_type={quote(str(alert_type))}")
    if error:
        params.append(f"error={quote(str(error))}")
    qs = f"?{'&'.join(params)}" if params else ""
    return redirect(f"{path}{qs}")


def _add_months_5th(base_date_str, months_ahead):
    """Returns YYYY-MM-05 offset by months_ahead from base_date_str (or today)."""
    try:
        dt = datetime.strptime(str(base_date_str)[:10], '%Y-%m-%d').date()
    except Exception:
        dt = date.today()
    total_m = (dt.year * 12 + (dt.month - 1)) + months_ahead
    y = total_m // 12
    m = (total_m % 12) + 1
    return f"{y:04d}-{m:02d}-05"


def ensure_fund_tables(conn):
    """Creates and idempotently seeds Phase 2B Multi-Ledger Fund Tracker tables inside consultancy_hq.db."""
    cur = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Ledger_Settings (
            Scope_Key TEXT PRIMARY KEY,
            Display_Name TEXT NOT NULL,
            Subtitle TEXT DEFAULT '',
            Owner_Username TEXT DEFAULT '',
            Is_Private INTEGER DEFAULT 0,
            Emergency_Reserve_Target REAL DEFAULT 0.0,
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Wallets (
            Wallet_ID TEXT PRIMARY KEY,
            Ledger_Scope TEXT NOT NULL DEFAULT 'KE_SHARED',
            Wallet_Name TEXT NOT NULL,
            Wallet_Type TEXT DEFAULT 'BANK',
            Opening_Balance REAL DEFAULT 0.0,
            Is_Reserve INTEGER DEFAULT 0,
            Notes TEXT DEFAULT '',
            Active TEXT DEFAULT 'Yes'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Allocation_Rules (
            Rule_ID TEXT PRIMARY KEY,
            Ledger_Scope TEXT NOT NULL DEFAULT 'KE_SHARED',
            Bucket_Name TEXT NOT NULL,
            Target_Pct REAL NOT NULL DEFAULT 0.0,
            Mapped_Accounts_JSON TEXT DEFAULT '[]',
            Sort_Order INTEGER DEFAULT 1
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Journal_Entries (
            Entry_ID TEXT PRIMARY KEY,
            Ledger_Scope TEXT NOT NULL DEFAULT 'KE_SHARED',
            Txn_Date TEXT NOT NULL,
            Entry_Type TEXT NOT NULL,
            Account_Name TEXT NOT NULL,
            Amount REAL NOT NULL DEFAULT 0.0,
            Wallet_ID TEXT DEFAULT '',
            To_Wallet_ID TEXT DEFAULT '',
            Paid_By_Partner TEXT DEFAULT '',
            Reimbursed_Status TEXT DEFAULT 'N/A',
            Recipient_Partner TEXT DEFAULT '',
            Project_Name TEXT DEFAULT 'KE General Overhead',
            Description TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Linked_Proposal_ID TEXT DEFAULT '',
            Linked_Receivable_ID TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Receivables (
            Receivable_ID TEXT PRIMARY KEY,
            Ledger_Scope TEXT NOT NULL DEFAULT 'KE_SHARED',
            Proposal_ID TEXT DEFAULT '',
            Proposal_Code TEXT DEFAULT '',
            Client_Name TEXT NOT NULL,
            Label TEXT NOT NULL,
            Due_Date TEXT DEFAULT '',
            Amount REAL NOT NULL DEFAULT 0.0,
            Payment_Method TEXT DEFAULT 'Bank Transfer',
            Check_Number TEXT DEFAULT '',
            Status TEXT DEFAULT 'Pending',
            Cleared_Wallet_ID TEXT DEFAULT '',
            Cleared_Entry_ID TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Created_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Seed_Log (
            Seed_Key TEXT PRIMARY KEY,
            Applied_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Fund_Access_Logs (
            Log_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Ledger_Scope TEXT NOT NULL,
            Actor_Username TEXT NOT NULL,
            Actor_Display_Name TEXT DEFAULT '',
            Access_Type TEXT NOT NULL,
            Action_Detail TEXT DEFAULT '',
            Is_Admin_Override INTEGER DEFAULT 0,
            Logged_At TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_fund_je_scope_date ON Fund_Journal_Entries(Ledger_Scope, Txn_Date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_fund_ar_scope ON Fund_Receivables(Ledger_Scope, Status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_fund_log_scope_id ON Fund_Access_Logs(Ledger_Scope, Log_ID DESC)")

    # Seed Ledger Settings
    cur.execute("SELECT COUNT(*) FROM Fund_Ledger_Settings")
    if cur.fetchone()[0] == 0:
        for sc_key, sc_lbl, sc_sub in LEDGER_SCOPES:
            ef_target = 12000.0 if sc_key == 'KE_SHARED' else 0.0
            cur.execute("""
                INSERT INTO Fund_Ledger_Settings (
                    Scope_Key, Display_Name, Subtitle, Owner_Username, Is_Private, Emergency_Reserve_Target, Updated_At
                ) VALUES (?, ?, ?, '', 0, ?, ?)
            """, (sc_key, sc_lbl, sc_sub, ef_target, now_str))

    # Seed Default Wallets
    cur.execute("SELECT COUNT(*) FROM Fund_Wallets")
    if cur.fetchone()[0] == 0:
        for wid, sc, wname, wtype, open_b, is_res, notes in DEFAULT_WALLETS:
            cur.execute("""
                INSERT INTO Fund_Wallets (
                    Wallet_ID, Ledger_Scope, Wallet_Name, Wallet_Type, Opening_Balance, Is_Reserve, Notes, Active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes')
            """, (wid, sc, wname, wtype, open_b, is_res, notes))

    # Seed Editable Allocation Rules (40/10/20/10/10/5/5 default for KE_SHARED)
    cur.execute("SELECT COUNT(*) FROM Fund_Allocation_Rules")
    if cur.fetchone()[0] == 0:
        for rid, sc, bname, pct, mapped, sord in DEFAULT_ALLOCATION_RULES:
            cur.execute("""
                INSERT INTO Fund_Allocation_Rules (
                    Rule_ID, Ledger_Scope, Bucket_Name, Target_Pct, Mapped_Accounts_JSON, Sort_Order
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (rid, sc, bname, pct, json.dumps(mapped), sord))

    # Idempotently seed the verified 2026 Million Fund Tracker.xlsx history ONCE into KE_SHARED
    cur.execute("SELECT 1 FROM Fund_Seed_Log WHERE Seed_Key = 'LEGACY_2026_MILLION_FUND'")
    if not cur.fetchone():
        for idx, row in enumerate(LEGACY_2026_KE_ENTRIES, start=1):
            dstr, etype, acct, amt, w_id, to_w_id, recip, proj, desc, note = row
            eid = f"JE-{idx:04d}"
            cur.execute("""
                INSERT OR IGNORE INTO Fund_Journal_Entries (
                    Entry_ID, Ledger_Scope, Txn_Date, Entry_Type, Account_Name, Amount,
                    Wallet_ID, To_Wallet_ID, Paid_By_Partner, Reimbursed_Status,
                    Recipient_Partner, Project_Name, Description, Notes,
                    Linked_Proposal_ID, Linked_Receivable_ID, Created_By, Created_At
                ) VALUES (?, 'KE_SHARED', ?, ?, ?, ?, ?, ?, '', 'N/A', ?, ?, ?, ?, '', '', '2026 Excel Import', ?)
            """, (eid, dstr, etype, acct, amt, w_id, to_w_id, recip, proj, desc, note, now_str))
        cur.execute(
            "INSERT INTO Fund_Seed_Log (Seed_Key, Applied_At) VALUES ('LEGACY_2026_MILLION_FUND', ?)",
            (now_str,)
        )


def _format_admin_handles():
    """Formats configured System Admin override usernames for internal diagnostics."""
    return ', '.join(f"@{u}" for u in sorted(DEVELOPER_ADMIN_USERNAMES)) if DEVELOPER_ADMIN_USERNAMES else 'none configured'


def _is_developer_admin(partner):
    if (partner or {}).get('is_super_admin'):
        return True
    cur_u = _clean_text((partner or {}).get('username'), '').lower()
    return bool(cur_u and cur_u in DEVELOPER_ADMIN_USERNAMES)


def _evaluate_scope_access(scope_settings, partner):
    """
    Evaluates Privacy Lock access and returns (allowed: bool, mode: str).
    Modes:
      - 'open'           : ledger is unlocked or has no assigned owner
      - 'owner'          : locked ledger accessed by its assigned Owner_Username
      - 'admin_override' : locked ledger accessed by a developer/admin in DEVELOPER_ADMIN_USERNAMES
      - 'denied'         : locked ledger blocked for non-owner, non-admin login
    """
    if not scope_settings:
        return True, 'open'
    if not int(scope_settings.get('Is_Private') or 0):
        return True, 'open'
    owner_u = _clean_text(scope_settings.get('Owner_Username'), '').lower()
    if not owner_u:
        return True, 'open'
    cur_u = _clean_text((partner or {}).get('username'), '').lower()
    if cur_u == owner_u:
        return True, 'owner'
    if _is_developer_admin(partner):
        return True, 'admin_override'
    return False, 'denied'


def _check_scope_access(scope_settings, partner):
    """Boolean wrapper retained for backwards compatibility."""
    allowed, _mode = _evaluate_scope_access(scope_settings, partner)
    return allowed


def _append_admin_note(notes_str, partner, verb='System Admin override'):
    """Appends a concise non-duplicating override marker to a journal entry Notes field."""
    base = _clean_text(notes_str, '')
    uname = _clean_text((partner or {}).get('username'), '').lower() or 'admin'
    tag = f"[{verb} by @{uname}]"
    if tag.lower() in base.lower():
        return base
    return f"{base} | {tag}" if base else tag


def _log_access_event(cur, scope_key, partner, access_type, detail='', is_admin_override=0, logged_at=None):
    """Writes an access/audit log record into Fund_Access_Logs."""
    ts = logged_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    actor_u = _clean_text((partner or {}).get('username'), '').lower() or 'unknown'
    actor_name = _clean_text((partner or {}).get('display_name'), actor_u)
    cur.execute("""
        INSERT INTO Fund_Access_Logs (
            Ledger_Scope, Actor_Username, Actor_Display_Name,
            Access_Type, Action_Detail, Is_Admin_Override, Logged_At
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        scope_key, actor_u, actor_name,
        _clean_text(access_type, 'VIEW').upper(),
        _clean_text(detail, '')[:400],
        1 if is_admin_override else 0,
        ts
    ))


def _fetch_access_logs(cur, scope_key, limit=25):
    cur.execute("""
        SELECT Log_ID, Ledger_Scope, Actor_Username, Actor_Display_Name,
               Access_Type, Action_Detail, Is_Admin_Override, Logged_At
        FROM Fund_Access_Logs
        WHERE Ledger_Scope = ?
        ORDER BY Log_ID DESC
        LIMIT ?
    """, (scope_key, int(limit)))
    return [dict(r) for r in cur.fetchall()]


def _compute_scope_snapshot(cur, scope_key):
    """Computes complete real-time wallets, KPIs, P&L, Allocation vs Actual, Project P&L, Partner Payouts & Receivables."""
    cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (scope_key,))
    st_row = cur.fetchone()
    scope_settings = dict(st_row) if st_row else {
        'Scope_Key': scope_key,
        'Display_Name': LEDGER_SCOPE_MAP.get(scope_key, (scope_key, ''))[0],
        'Subtitle': LEDGER_SCOPE_MAP.get(scope_key, ('', ''))[1],
        'Owner_Username': '',
        'Is_Private': 0,
        'Emergency_Reserve_Target': 0.0,
    }

    cur.execute(
        "SELECT * FROM Fund_Wallets WHERE Ledger_Scope = ? ORDER BY CASE WHEN Active = 'Yes' THEN 0 ELSE 1 END, Is_Reserve ASC, Wallet_ID ASC",
        (scope_key,)
    )
    all_wallets = [dict(r) for r in cur.fetchall()]
    all_wallet_map = {w['Wallet_ID']: w for w in all_wallets}
    wallet_bal = {w['Wallet_ID']: _safe_float(w.get('Opening_Balance'), 0.0) for w in all_wallets}
    wallet_tx_count = {w['Wallet_ID']: 0 for w in all_wallets}

    cur.execute(
        "SELECT * FROM Fund_Journal_Entries WHERE Ledger_Scope = ? ORDER BY Txn_Date DESC, Entry_ID DESC",
        (scope_key,)
    )
    entries = [dict(r) for r in cur.fetchall()]

    total_inflows = 0.0
    total_reimb_in = 0.0
    total_opex = 0.0
    total_payouts = 0.0
    total_oop_pending = 0.0

    account_totals = {}
    project_buckets = {}
    partner_stats = {p: {'prof_fee': 0.0, 'commission': 0.0, 'labor': 0.0, 'reimbursed': 0.0, 'oop_owed': 0.0} for p in PARTNER_NAMES}

    for e in entries:
        amt = _safe_float(e.get('Amount'), 0.0)
        et = _clean_text(e.get('Entry_Type'), '').upper()
        acct = _clean_text(e.get('Account_Name'), 'Miscellaneous OpEx')
        w_id = _clean_text(e.get('Wallet_ID'), '')
        to_w_id = _clean_text(e.get('To_Wallet_ID'), '')
        paid_by = _clean_text(e.get('Paid_By_Partner'), '')
        r_stat = _clean_text(e.get('Reimbursed_Status'), 'N/A').upper()
        recip = _clean_text(e.get('Recipient_Partner'), '')
        proj = _clean_text(e.get('Project_Name'), 'General Overhead') or 'General Overhead'

        if w_id in wallet_tx_count:
            wallet_tx_count[w_id] += 1
        if to_w_id and to_w_id in wallet_tx_count and to_w_id != w_id:
            wallet_tx_count[to_w_id] += 1

        e['wallet_label'] = (
            f"Out-of-Pocket ({paid_by})" if paid_by and not w_id
            else (all_wallet_map[w_id]['Wallet_Name'] if w_id in all_wallet_map else (w_id or '—'))
        )
        e['to_wallet_label'] = all_wallet_map[to_w_id]['Wallet_Name'] if to_w_id in all_wallet_map else to_w_id

        pb = project_buckets.setdefault(proj, {
            'project': proj, 'revenue': 0.0, 'opex': 0.0, 'payouts': 0.0, 'txns': 0
        })
        pb['txns'] += 1

        if et == 'INFLOW':
            total_inflows += amt
            if 'reimbursement' in acct.lower():
                total_reimb_in += amt
            pb['revenue'] += amt
            if w_id in wallet_bal:
                wallet_bal[w_id] += amt
            account_totals[acct] = account_totals.get(acct, 0.0) + amt

        elif et == 'EXPENSE':
            total_opex += amt
            pb['opex'] += amt
            if w_id and w_id in wallet_bal:
                wallet_bal[w_id] -= amt
            elif paid_by:
                p_obj = partner_stats.setdefault(paid_by, {'prof_fee': 0.0, 'commission': 0.0, 'labor': 0.0, 'reimbursed': 0.0, 'oop_owed': 0.0})
                if r_stat == 'PENDING':
                    total_oop_pending += amt
                    p_obj['oop_owed'] += amt
            account_totals[acct] = account_totals.get(acct, 0.0) + amt

        elif et == 'PAYOUT':
            total_payouts += amt
            pb['payouts'] += amt
            if w_id and w_id in wallet_bal:
                wallet_bal[w_id] -= amt
            account_totals[acct] = account_totals.get(acct, 0.0) + amt
            if recip:
                p_obj = partner_stats.setdefault(recip, {'prof_fee': 0.0, 'commission': 0.0, 'labor': 0.0, 'reimbursed': 0.0, 'oop_owed': 0.0})
                al = acct.lower()
                if 'prof' in al:
                    p_obj['prof_fee'] += amt
                elif 'closer' in al or 'commission' in al:
                    p_obj['commission'] += amt
                elif 'labor' in al:
                    p_obj['labor'] += amt
                elif 'reimburse' in al:
                    p_obj['reimbursed'] += amt

        elif et == 'TRANSFER':
            if w_id in wallet_bal:
                wallet_bal[w_id] -= amt
            if to_w_id in wallet_bal:
                wallet_bal[to_w_id] += amt

        e['search_text'] = (
            f"{e['Entry_ID']} {e['Txn_Date']} {et} {acct} {proj} {e.get('Description', '')} "
            f"{e.get('Notes', '')} {e['wallet_label']} {recip} {paid_by}"
        ).lower()

    wallets = []
    hidden_wallets = []
    reserve_wallets_cash = 0.0
    operating_wallets_cash = 0.0
    active_op_wallets_count = 0

    for w in all_wallets:
        b = round(wallet_bal.get(w['Wallet_ID'], 0.0), 2)
        if abs(b) < 0.005:
            b = 0.0
        w['current_balance'] = b
        w['tx_count'] = wallet_tx_count.get(w['Wallet_ID'], 0)
        if _clean_text(w.get('Active'), 'Yes').upper() == 'YES':
            wallets.append(w)
            if int(w.get('Is_Reserve') or 0):
                reserve_wallets_cash += b
            else:
                operating_wallets_cash += b
                active_op_wallets_count += 1
        else:
            hidden_wallets.append(w)

    wallet_map = {w['Wallet_ID']: w for w in wallets}
    reserve_wallets_cash = 0.0 if abs(reserve_wallets_cash) < 0.005 else round(reserve_wallets_cash, 2)
    operating_wallets_cash = 0.0 if abs(operating_wallets_cash) < 0.005 else round(operating_wallets_cash, 2)
    total_cash = round(reserve_wallets_cash + operating_wallets_cash, 2)
    if abs(total_cash) < 0.005:
        total_cash = 0.0
    ef_target = round(_safe_float(scope_settings.get('Emergency_Reserve_Target'), 0.0), 2)
    if active_op_wallets_count == 0 or (operating_wallets_cash == 0.0 and reserve_wallets_cash > 0.0):
        free_cash = round(total_cash - ef_target, 2)
        free_cash_basis = 'total'
    else:
        free_cash = round(operating_wallets_cash - ef_target, 2)
        free_cash_basis = 'operating'
    if abs(free_cash) < 0.005:
        free_cash = 0.0

    # Allocation rules vs Actuals
    cur.execute("SELECT * FROM Fund_Allocation_Rules WHERE Ledger_Scope = ? ORDER BY Sort_Order ASC, Rule_ID ASC", (scope_key,))
    alloc_rules = []
    pct_sum = 0.0
    for r in cur.fetchall():
        d = dict(r)
        try:
            mapped = json.loads(d.get('Mapped_Accounts_JSON') or '[]')
        except Exception:
            mapped = []
        d['mapped_accounts'] = mapped
        pct = _safe_float(d.get('Target_Pct'), 0.0)
        pct_sum += pct
        target_php = round(total_inflows * (pct / 100.0), 2)

        actual_php = 0.0
        for m in mapped:
            if m == '__RESERVE_LTF__':
                actual_php += reserve_wallets_cash
            elif m == '__RESERVE_EF__':
                actual_php += operating_wallets_cash
            else:
                actual_php += account_totals.get(m, 0.0)
        actual_php = round(actual_php, 2)
        actual_pct = round((actual_php / total_inflows) * 100.0, 1) if total_inflows > 0 else 0.0
        d['target_php'] = target_php
        d['actual_php'] = actual_php
        d['actual_pct'] = actual_pct
        d['variance_php'] = round(target_php - actual_php, 2)
        alloc_rules.append(d)

    # Build Expense Breakdown list (sorted descending)
    opex_breakdown = []
    for acct_name in JOURNAL_ACCOUNTS['EXPENSE']:
        val = round(account_totals.get(acct_name, 0.0), 2)
        if val > 0:
            opex_breakdown.append({
                'account': acct_name,
                'amount': val,
                'pct_of_rev': round((val / total_inflows) * 100.0, 1) if total_inflows > 0 else 0.0,
                'pct_of_opex': round((val / total_opex) * 100.0, 1) if total_opex > 0 else 0.0,
            })
    opex_breakdown.sort(key=lambda x: -x['amount'])

    # Build Project P&L list
    projects_pnl = []
    for p_name, pb in project_buckets.items():
        rev = round(pb['revenue'], 2)
        ox = round(pb['opex'], 2)
        po = round(pb['payouts'], 2)
        op_profit = round(rev - ox, 2)
        net_after_draws = round(rev - ox - po, 2)
        margin_pct = round((op_profit / rev) * 100.0, 1) if rev > 0 else 0.0
        projects_pnl.append({
            'project': p_name,
            'txns': pb['txns'],
            'revenue': rev,
            'opex': ox,
            'operating_profit': op_profit,
            'payouts': po,
            'net_left': net_after_draws,
            'op_margin_pct': margin_pct,
        })
    projects_pnl.sort(key=lambda x: (-x['revenue'], -x['opex'], x['project']))

    # Receivables & PDC Queue
    cur.execute(
        "SELECT * FROM Fund_Receivables WHERE Ledger_Scope = ? ORDER BY CASE Status WHEN 'Bounced' THEN 0 WHEN 'Pending' THEN 1 WHEN 'Deposited' THEN 2 ELSE 3 END, Due_Date ASC, Receivable_ID ASC",
        (scope_key,)
    )
    receivables = [dict(r) for r in cur.fetchall()]
    ar_pending = round(sum(_safe_float(x['Amount'], 0.0) for x in receivables if x['Status'] in ('Pending', 'Deposited', 'Bounced')), 2)
    ar_cleared = round(sum(_safe_float(x['Amount'], 0.0) for x in receivables if x['Status'] == 'Cleared'), 2)

    partner_rows = []
    for p_nm, st in partner_stats.items():
        tot_paid = round(st['prof_fee'] + st['commission'] + st['labor'] + st['reimbursed'], 2)
        partner_rows.append({
            'partner': p_nm,
            'prof_fee': round(st['prof_fee'], 2),
            'commission': round(st['commission'], 2),
            'labor': round(st['labor'], 2),
            'reimbursed': round(st['reimbursed'], 2),
            'total_paid': tot_paid,
            'oop_owed': round(st['oop_owed'], 2),
        })

    # Unpaid Labor note specifically for KE_SHARED legacy audit awareness
    labor_alloc_target = 0.0
    for ar in alloc_rules:
        if ar['Bucket_Name'].lower().startswith('labor'):
            labor_alloc_target = ar['target_php']
    labor_paid = round(account_totals.get('Partner / Crew Labor', 0.0), 2)
    labor_unpaid_note = round(max(0.0, labor_alloc_target - labor_paid), 2) if scope_key == 'KE_SHARED' else 0.0

    kpis = {
        'total_inflows': round(total_inflows, 2),
        'total_reimb_in': round(total_reimb_in, 2),
        'total_opex': round(total_opex, 2),
        'total_payouts': round(total_payouts, 2),
        'operating_profit': round(total_inflows - total_opex, 2),
        'operating_wallets_cash': round(operating_wallets_cash, 2),
        'reserve_wallets_cash': round(reserve_wallets_cash, 2),
        'total_cash': total_cash,
        'emergency_target': ef_target,
        'free_unrestricted_cash': free_cash,
        'free_cash_basis': free_cash_basis,
        'total_oop_pending': round(total_oop_pending, 2),
        'ar_pending': ar_pending,
        'ar_cleared': ar_cleared,
        'alloc_pct_sum': round(pct_sum, 1),
        'labor_unpaid_note': labor_unpaid_note,
    }

    return {
        'scope_key': scope_key,
        'scope_settings': scope_settings,
        'wallets': wallets,
        'hidden_wallets': hidden_wallets,
        'all_wallets': all_wallets,
        'wallet_map': wallet_map,
        'entries': entries,
        'alloc_rules': alloc_rules,
        'opex_breakdown': opex_breakdown,
        'projects_pnl': projects_pnl,
        'partner_rows': partner_rows,
        'receivables': receivables,
        'kpis': kpis,
        'known_projects': sorted(list({x['project'] for x in projects_pnl if x['project']})),
    }


def register_fund_routes(bp):
    """Mounts all Phase 2B Partner Fund Tracker & Multi-Ledger routes onto consultancy_bp."""
    from routes.consultancy import get_hq_connection, ensure_consultancy_tables, _current_partner, _partner_has_perm

    @bp.route('/funds', methods=['GET', 'POST'])
    def consultancy_funds_page():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'funds'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Partner Fund Tracker.')

        if request.method == 'POST':
            active_scope = _clean_text(request.form.get('ledger_scope') or request.args.get('scope'), 'KE_SHARED').upper()
            active_tab = _clean_text(request.form.get('return_tab') or request.args.get('tab'), 'overview').lower()
        else:
            active_scope = _clean_text(request.args.get('scope'), 'KE_SHARED').upper()
            active_tab = _clean_text(request.args.get('tab'), 'overview').lower()
        if active_scope not in LEDGER_SCOPE_MAP:
            active_scope = 'KE_SHARED'
        if active_tab not in ('overview', 'journal', 'receivables', 'pnl'):
            active_tab = 'overview'

        conn = get_hq_connection()
        if request.method == 'POST':
            conn.isolation_level = None
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            actor = partner['display_name']

            try:
                cur = conn.cursor()
                cur.execute("BEGIN IMMEDIATE")

                # Verify privacy access (owner or DEVELOPER_ADMIN_USERNAMES override) before modifying a locked ledger
                cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (active_scope,))
                sc_row = cur.fetchone()
                sc_dict = dict(sc_row) if sc_row else None
                allowed, access_mode = _evaluate_scope_access(sc_dict, partner)
                admin_override_active = (access_mode == 'admin_override')
                if not allowed:
                    _log_access_event(
                        cur, active_scope, partner, 'DENIED',
                        f"Blocked POST action '{action}' on locked ledger",
                        is_admin_override=0, logged_at=now_str
                    )
                    conn.execute("COMMIT")
                    return _redir(
                        '/consultancy/funds',
                        error="This personal ledger is locked to its assigned owner and System Admin.",
                        extra={'scope': 'KE_SHARED'}
                    )

                if action in ('add_entry', 'edit_entry'):
                    entry_id = _clean_text(request.form.get('entry_id'), '')
                    txn_date = _clean_text(request.form.get('txn_date'), date.today().strftime('%Y-%m-%d'))
                    etype = _clean_text(request.form.get('entry_type'), 'EXPENSE').upper()
                    if etype not in JOURNAL_ACCOUNTS:
                        etype = 'EXPENSE'
                    acct_name = _clean_text(request.form.get('account_name'), JOURNAL_ACCOUNTS[etype][0])
                    amount = round(abs(_safe_float(request.form.get('amount'), 0.0)), 2)
                    raw_wallet = _clean_text(request.form.get('wallet_id'), '')
                    to_wallet = _clean_text(request.form.get('to_wallet_id'), '') if etype == 'TRANSFER' else ''
                    recip = _clean_text(request.form.get('recipient_partner'), '') if etype == 'PAYOUT' else ''
                    proj = _clean_text(request.form.get('project_name'), 'General Overhead') or 'General Overhead'
                    desc = _clean_text(request.form.get('description'), '')
                    notes = _clean_text(request.form.get('notes'), '')

                    if amount <= 0:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Amount must be greater than zero.', extra={'scope': active_scope, 'tab': active_tab})

                    paid_by_partner = ''
                    reimb_status = 'N/A'
                    wallet_id = raw_wallet
                    if etype == 'EXPENSE' and raw_wallet.startswith('OOP::'):
                        paid_by_partner = raw_wallet.split('::', 1)[1].strip()
                        wallet_id = ''
                        reimb_status = 'PENDING'
                    elif etype == 'TRANSFER':
                        if not wallet_id or not to_wallet or wallet_id == to_wallet:
                            conn.execute("ROLLBACK")
                            return _redir('/consultancy/funds', error='Select two different wallets for an internal transfer.', extra={'scope': active_scope, 'tab': active_tab})

                    if admin_override_active:
                        notes = _append_admin_note(
                            notes, partner,
                            'Added via System Admin override' if action == 'add_entry' else 'Edited via System Admin override'
                        )

                    if action == 'add_entry':
                        entry_id = _next_seq_id(cur, 'Fund_Journal_Entries', 'Entry_ID', 'JE-', pad=4)
                        cur.execute("""
                            INSERT INTO Fund_Journal_Entries (
                                Entry_ID, Ledger_Scope, Txn_Date, Entry_Type, Account_Name, Amount,
                                Wallet_ID, To_Wallet_ID, Paid_By_Partner, Reimbursed_Status,
                                Recipient_Partner, Project_Name, Description, Notes,
                                Linked_Proposal_ID, Linked_Receivable_ID, Created_By, Created_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?)
                        """, (
                            entry_id, active_scope, txn_date, etype, acct_name, amount,
                            wallet_id, to_wallet, paid_by_partner, reimb_status,
                            recip, proj, desc, notes, actor, now_str
                        ))
                        msg = f"Logged {etype} ({entry_id}): PHP {amount:,.2f} under '{acct_name}'."
                        if admin_override_active:
                            _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Added {etype} {entry_id} (PHP {amount:,.2f} — {acct_name})", 1, now_str)
                    else:
                        cur.execute("SELECT Entry_ID FROM Fund_Journal_Entries WHERE Entry_ID = ? AND Ledger_Scope = ?", (entry_id, active_scope))
                        if not cur.fetchone():
                            conn.execute("ROLLBACK")
                            return _redir('/consultancy/funds', error='Journal entry not found.', extra={'scope': active_scope, 'tab': active_tab})
                        cur.execute("""
                            UPDATE Fund_Journal_Entries
                            SET Txn_Date = ?, Entry_Type = ?, Account_Name = ?, Amount = ?,
                                Wallet_ID = ?, To_Wallet_ID = ?, Paid_By_Partner = ?,
                                Reimbursed_Status = CASE WHEN ? = 'PENDING' AND Reimbursed_Status = 'REIMBURSED' THEN 'REIMBURSED' ELSE ? END,
                                Recipient_Partner = ?, Project_Name = ?, Description = ?, Notes = ?
                            WHERE Entry_ID = ? AND Ledger_Scope = ?
                        """, (
                            txn_date, etype, acct_name, amount,
                            wallet_id, to_wallet, paid_by_partner,
                            reimb_status, reimb_status,
                            recip, proj, desc, notes, entry_id, active_scope
                        ))
                        msg = f"Updated journal entry {entry_id}."
                        if admin_override_active:
                            _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Edited {etype} {entry_id} (PHP {amount:,.2f} — {acct_name})", 1, now_str)

                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=msg, extra={'scope': active_scope, 'tab': active_tab})

                elif action == 'delete_entry':
                    eid = _clean_text(request.form.get('entry_id'), '')
                    cur.execute("SELECT Linked_Receivable_ID FROM Fund_Journal_Entries WHERE Entry_ID = ? AND Ledger_Scope = ?", (eid, active_scope))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Journal entry not found.', extra={'scope': active_scope, 'tab': 'journal'})
                    if row['Linked_Receivable_ID']:
                        cur.execute("UPDATE Fund_Receivables SET Status = 'Pending', Cleared_Entry_ID = '' WHERE Receivable_ID = ?", (row['Linked_Receivable_ID'],))
                    cur.execute("DELETE FROM Fund_Journal_Entries WHERE Entry_ID = ? AND Ledger_Scope = ?", (eid, active_scope))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Deleted journal entry {eid}", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Deleted journal entry {eid}.", alert_type='warning', extra={'scope': active_scope, 'tab': 'journal'})

                elif action == 'reimburse_oop':
                    eid = _clean_text(request.form.get('entry_id'), '')
                    pay_wallet = _clean_text(request.form.get('pay_wallet_id'), '')
                    cur.execute("SELECT * FROM Fund_Journal_Entries WHERE Entry_ID = ? AND Ledger_Scope = ?", (eid, active_scope))
                    src = cur.fetchone()
                    if not src or src['Reimbursed_Status'] != 'PENDING' or not pay_wallet:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Invalid reimbursement request.', extra={'scope': active_scope, 'tab': 'journal'})
                    new_id = _next_seq_id(cur, 'Fund_Journal_Entries', 'Entry_ID', 'JE-', pad=4)
                    cur.execute("""
                        INSERT INTO Fund_Journal_Entries (
                            Entry_ID, Ledger_Scope, Txn_Date, Entry_Type, Account_Name, Amount,
                            Wallet_ID, To_Wallet_ID, Paid_By_Partner, Reimbursed_Status,
                            Recipient_Partner, Project_Name, Description, Notes,
                            Linked_Proposal_ID, Linked_Receivable_ID, Created_By, Created_At
                        ) VALUES (?, ?, ?, 'PAYOUT', 'Partner Expense Reimbursement', ?, ?, '', '', 'N/A', ?, ?, ?, ?, '', '', ?, ?)
                    """, (
                        new_id, active_scope, date.today().strftime('%Y-%m-%d'),
                        _safe_float(src['Amount'], 0.0), pay_wallet, src['Paid_By_Partner'],
                        src['Project_Name'], f"Reimbursed {src['Entry_ID']}: {src['Description']}",
                        _append_admin_note(f"Auto-generated reimbursement for out-of-pocket expense {src['Entry_ID']}", partner, 'System Admin override') if admin_override_active else f"Auto-generated reimbursement for out-of-pocket expense {src['Entry_ID']}",
                        actor, now_str
                    ))
                    cur.execute("UPDATE Fund_Journal_Entries SET Reimbursed_Status = 'REIMBURSED' WHERE Entry_ID = ?", (eid,))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Reimbursed {src['Paid_By_Partner']} PHP {_safe_float(src['Amount'], 0.0):,.2f} ({eid} -> {new_id})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Reimbursed {src['Paid_By_Partner']} PHP {_safe_float(src['Amount'], 0.0):,.2f} ({new_id}).", extra={'scope': active_scope, 'tab': 'journal'})

                elif action == 'save_allocation_rules':
                    rule_ids = request.form.getlist('rule_id[]')
                    rule_names = request.form.getlist('bucket_name[]')
                    rule_pcts = request.form.getlist('target_pct[]')
                    ef_target = max(0.0, _safe_float(request.form.get('emergency_reserve_target'), 0.0))

                    total_p = sum(max(0.0, _safe_float(p, 0.0)) for p in rule_pcts)
                    if abs(total_p - 100.0) > 0.05:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error=f"Allocation percentages must sum to 100% (currently {total_p:.1f}%).", extra={'scope': active_scope, 'tab': 'overview'})

                    for rid, nm, pct_s in zip(rule_ids, rule_names, rule_pcts):
                        pct_v = round(max(0.0, min(100.0, _safe_float(pct_s, 0.0))), 2)
                        cur.execute(
                            "UPDATE Fund_Allocation_Rules SET Bucket_Name = ?, Target_Pct = ? WHERE Rule_ID = ? AND Ledger_Scope = ?",
                            (_clean_text(nm, 'Bucket'), pct_v, _clean_text(rid, ''), active_scope)
                        )
                    cur.execute(
                        "UPDATE Fund_Ledger_Settings SET Emergency_Reserve_Target = ?, Updated_At = ? WHERE Scope_Key = ?",
                        (round(ef_target, 2), now_str, active_scope)
                    )
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Updated Suggested Allocation % rules & reserve floor (PHP {ef_target:,.2f})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg='Saved updated Suggested Allocation % rule & reserve target.', extra={'scope': active_scope, 'tab': 'overview'})

                elif action == 'add_wallet':
                    wname = _clean_text(request.form.get('wallet_name'), '')
                    wtype = _clean_text(request.form.get('wallet_type'), 'BANK').upper()
                    open_b = _safe_float(request.form.get('opening_balance'), 0.0)
                    is_res = 1 if request.form.get('is_reserve') == 'yes' else 0
                    wnotes = _clean_text(request.form.get('notes'), '')
                    if not wname:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Wallet name is required.', extra={'scope': active_scope, 'tab': 'overview'})
                    wid = _next_seq_id(cur, 'Fund_Wallets', 'Wallet_ID', 'WLT-', pad=4)
                    cur.execute("""
                        INSERT INTO Fund_Wallets (Wallet_ID, Ledger_Scope, Wallet_Name, Wallet_Type, Opening_Balance, Is_Reserve, Notes, Active)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes')
                    """, (wid, active_scope, wname, wtype, round(open_b, 2), is_res, wnotes))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Added wallet '{wname}' ({wid}, opening PHP {open_b:,.2f})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Added wallet '{wname}' ({wid}).", extra={'scope': active_scope, 'tab': 'overview'})

                elif action == 'update_wallet_opening':
                    wid = _clean_text(request.form.get('wallet_id'), '')
                    open_b = _safe_float(request.form.get('opening_balance'), 0.0)
                    wname = _clean_text(request.form.get('wallet_name'), '')
                    is_res = 1 if request.form.get('is_reserve') == 'yes' else 0
                    cur.execute(
                        "UPDATE Fund_Wallets SET Wallet_Name = ?, Opening_Balance = ?, Is_Reserve = ? WHERE Wallet_ID = ? AND Ledger_Scope = ?",
                        (wname, round(open_b, 2), is_res, wid, active_scope)
                    )
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Updated wallet '{wname}' ({wid}, opening PHP {open_b:,.2f})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Updated wallet '{wname}'.", extra={'scope': active_scope, 'tab': 'overview'})

                elif action == 'delete_wallet':
                    wid = _clean_text(request.form.get('wallet_id'), '')
                    cur.execute("SELECT * FROM Fund_Wallets WHERE Wallet_ID = ? AND Ledger_Scope = ?", (wid, active_scope))
                    w_row = cur.fetchone()
                    if not w_row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Wallet not found.', extra={'scope': active_scope, 'tab': 'overview'})
                    w_row = dict(w_row)

                    cur.execute("SELECT COUNT(*) FROM Fund_Wallets WHERE Ledger_Scope = ? AND Active = 'Yes'", (active_scope,))
                    active_cnt = int(cur.fetchone()[0] or 0)
                    if active_cnt <= 1 and _clean_text(w_row.get('Active'), 'Yes').upper() == 'YES':
                        conn.execute("ROLLBACK")
                        return _redir(
                            '/consultancy/funds',
                            error='You must keep at least one active wallet in this ledger. Add another wallet before removing this one.',
                            extra={'scope': active_scope, 'tab': 'overview'}
                        )

                    # Compute exact current balance & historical references before deleting/hiding
                    snap_chk = _compute_scope_snapshot(cur, active_scope)
                    w_info = next((x for x in snap_chk['all_wallets'] if x['Wallet_ID'] == wid), None)
                    cur_bal = float(w_info['current_balance']) if w_info else 0.0
                    if abs(cur_bal) >= 0.01:
                        conn.execute("ROLLBACK")
                        return _redir(
                            '/consultancy/funds',
                            error=f"Cannot remove '{w_row['Wallet_Name']}' while its balance is PHP {cur_bal:,.2f}. Transfer or zero out the balance first so Total Real Cash Pool stays accurate.",
                            extra={'scope': active_scope, 'tab': 'overview'}
                        )

                    cur.execute(
                        "SELECT COUNT(*) FROM Fund_Journal_Entries WHERE Ledger_Scope = ? AND (Wallet_ID = ? OR To_Wallet_ID = ?)",
                        (active_scope, wid, wid)
                    )
                    je_refs = int(cur.fetchone()[0] or 0)
                    cur.execute(
                        "SELECT COUNT(*) FROM Fund_Receivables WHERE Ledger_Scope = ? AND Cleared_Wallet_ID = ?",
                        (active_scope, wid)
                    )
                    ar_refs = int(cur.fetchone()[0] or 0)
                    total_refs = je_refs + ar_refs

                    if total_refs == 0:
                        cur.execute("DELETE FROM Fund_Wallets WHERE Wallet_ID = ? AND Ledger_Scope = ?", (wid, active_scope))
                        msg = f"Deleted wallet '{w_row['Wallet_Name']}'."
                        log_txt = f"Deleted unused wallet '{w_row['Wallet_Name']}' ({wid})"
                    else:
                        cur.execute(
                            "UPDATE Fund_Wallets SET Active = 'No' WHERE Wallet_ID = ? AND Ledger_Scope = ?",
                            (wid, active_scope)
                        )
                        msg = f"Hidden wallet '{w_row['Wallet_Name']}' (PHP 0.00 balance; {total_refs} historical record(s) preserved). You can restore it anytime in Manage Wallets."
                        log_txt = f"Hidden wallet '{w_row['Wallet_Name']}' ({wid}, {total_refs} historical refs preserved)"

                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', log_txt, 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=msg, alert_type='warning', extra={'scope': active_scope, 'tab': 'overview'})

                elif action == 'restore_wallet':
                    wid = _clean_text(request.form.get('wallet_id'), '')
                    cur.execute("SELECT Wallet_Name FROM Fund_Wallets WHERE Wallet_ID = ? AND Ledger_Scope = ?", (wid, active_scope))
                    w_row = cur.fetchone()
                    if not w_row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Hidden wallet not found.', extra={'scope': active_scope, 'tab': 'overview'})
                    cur.execute("UPDATE Fund_Wallets SET Active = 'Yes' WHERE Wallet_ID = ? AND Ledger_Scope = ?", (wid, active_scope))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Restored wallet '{w_row['Wallet_Name']}' ({wid})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Restored wallet '{w_row['Wallet_Name']}' to active wallets.", extra={'scope': active_scope, 'tab': 'overview'})

                elif action == 'save_ledger_settings':
                    dname = _clean_text(request.form.get('display_name'), LEDGER_SCOPE_MAP[active_scope][0])
                    sub_txt = _clean_text(request.form.get('subtitle'), '')
                    owner_u = _clean_text(request.form.get('owner_username'), '').lower()
                    is_priv = 1 if request.form.get('is_private') == 'yes' else 0
                    if is_priv and not owner_u:
                        owner_u = _clean_text(partner.get('username'), '').lower()
                    cur.execute("""
                        UPDATE Fund_Ledger_Settings
                        SET Display_Name = ?,
                            Subtitle = CASE WHEN ? != '' THEN ? ELSE Subtitle END,
                            Owner_Username = ?, Is_Private = ?, Updated_At = ?
                        WHERE Scope_Key = ?
                    """, (dname, sub_txt, sub_txt, owner_u, is_priv, now_str, active_scope))
                    lock_txt = f"LOCKED (owner @{owner_u} + System Admin)" if (is_priv and owner_u) else "OPEN (shared visibility)"
                    _log_access_event(
                        cur, active_scope, partner, 'LOCK_CHANGE',
                        f"Set '{dname}' to {lock_txt}",
                        is_admin_override=1 if admin_override_active else 0,
                        logged_at=now_str
                    )
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Saved ledger privacy/settings for '{dname}'.", extra={'scope': active_scope, 'tab': active_tab})

                elif action == 'add_receivable':
                    client_nm = _clean_text(request.form.get('client_name'), '')
                    label = _clean_text(request.form.get('label'), 'Payment Tranche')
                    due_d = _clean_text(request.form.get('due_date'), date.today().strftime('%Y-%m-%d'))
                    amt = round(max(0.0, _safe_float(request.form.get('amount'), 0.0)), 2)
                    pmeth = _clean_text(request.form.get('payment_method'), 'Bank Transfer')
                    chk_no = _clean_text(request.form.get('check_number'), '')
                    notes = _clean_text(request.form.get('notes'), '')
                    if not client_nm or amt <= 0:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Client name and positive amount are required.', extra={'scope': active_scope, 'tab': 'receivables'})
                    ar_id = _next_seq_id(cur, 'Fund_Receivables', 'Receivable_ID', 'AR-', pad=4)
                    cur.execute("""
                        INSERT INTO Fund_Receivables (
                            Receivable_ID, Ledger_Scope, Proposal_ID, Proposal_Code, Client_Name,
                            Label, Due_Date, Amount, Payment_Method, Check_Number, Status,
                            Cleared_Wallet_ID, Cleared_Entry_ID, Notes, Created_At
                        ) VALUES (?, ?, '', '', ?, ?, ?, ?, ?, ?, 'Pending', '', '', ?, ?)
                    """, (ar_id, active_scope, client_nm, label, due_d, amt, pmeth, chk_no, notes, now_str))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Added receivable {ar_id} ({client_nm} — {label}, PHP {amt:,.2f})", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Added receivable '{label}' ({ar_id}) for {client_nm}.", extra={'scope': active_scope, 'tab': 'receivables'})

                elif action == 'sync_proposal_to_ar':
                    prop_id = _clean_text(request.form.get('proposal_id'), '')
                    target_scope = _clean_text(request.form.get('target_scope'), active_scope).upper()
                    if target_scope not in LEDGER_SCOPE_MAP:
                        target_scope = active_scope

                    cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (target_scope,))
                    tgt_sc_row = cur.fetchone()
                    tgt_allowed, tgt_mode = _evaluate_scope_access(dict(tgt_sc_row) if tgt_sc_row else None, partner)
                    if not tgt_allowed:
                        _log_access_event(cur, target_scope, partner, 'DENIED', f"Blocked proposal sync ({prop_id}) into locked ledger", 0, now_str)
                        conn.execute("COMMIT")
                        return _redir(
                            '/consultancy/funds',
                            error="Target ledger is locked to its assigned owner and System Admin.",
                            extra={'scope': active_scope, 'tab': 'receivables'}
                        )
                    target_admin_override = (tgt_mode == 'admin_override')

                    cur.execute("SELECT * FROM Consultancy_Proposals WHERE Proposal_ID = ?", (prop_id,))
                    pr = cur.fetchone()
                    if not pr:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Proposal not found.', extra={'scope': active_scope, 'tab': 'receivables'})
                    pr = dict(pr)

                    cur.execute("SELECT COUNT(*) FROM Fund_Receivables WHERE Proposal_ID = ?", (prop_id,))
                    if cur.fetchone()[0] > 0:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error=f"Proposal {pr['Proposal_Code']} is already synced into Receivables.", extra={'scope': active_scope, 'tab': 'receivables'})

                    created_ar = 0
                    et = _clean_text(pr.get('Engagement_Type'), 'ONE_TIME').upper()
                    base_d = _clean_text(pr.get('Effective_Date'), '') or _clean_text(pr.get('Issue_Date'), date.today().strftime('%Y-%m-%d'))
                    client_nm = _clean_text(pr.get('Client_Company'), 'Client')

                    if et == 'RETAINER' and _clean_text(pr.get('Payment_Mode'), 'PDC').upper() == 'PDC':
                        term_m = max(1, int(pr.get('Retainer_Term_Months') or 12))
                        setup_f = _safe_float(pr.get('Retainer_Setup_Fee'), 0.0)
                        comb_m = _safe_float(pr.get('Retainer_Monthly_Fee'), 0.0) + _safe_float(pr.get('Retainer_AddSite_Monthly'), 0.0)
                        cr_mult = (1.0 + _safe_float(pr.get('Content_Restriction_Pct'), 10.0) / 100.0) if int(pr.get('Content_Restriction_Enabled') or 0) else 1.0
                        disc = _safe_float(pr.get('Discount_Amount'), 0.0)

                        upfront = round(max(0.0, setup_f - disc) * cr_mult, 2)
                        left_d = max(0.0, disc - setup_f)
                        rec_cycles = max(0, term_m - 1)
                        rec_tot = round(max(0.0, rec_cycles * comb_m - left_d) * cr_mult, 2)
                        m_amt = round(rec_tot / rec_cycles, 2) if rec_cycles > 0 else 0.0

                        if upfront > 0:
                            ar_id = _next_seq_id(cur, 'Fund_Receivables', 'Receivable_ID', 'AR-', pad=4)
                            cur.execute("""
                                INSERT INTO Fund_Receivables (
                                    Receivable_ID, Ledger_Scope, Proposal_ID, Proposal_Code, Client_Name,
                                    Label, Due_Date, Amount, Payment_Method, Check_Number, Status,
                                    Cleared_Wallet_ID, Cleared_Entry_ID, Notes, Created_At
                                ) VALUES (?, ?, ?, ?, ?, 'Month 1 FSMS Setup', ?, ?, 'Bank Transfer', '', 'Pending', '', '', ?, ?)
                            """, (ar_id, target_scope, prop_id, pr['Proposal_Code'], client_nm, base_d, upfront, f"Synced from {pr['Proposal_Code']}", now_str))
                            created_ar += 1

                        chk_prefix = _clean_text(pr.get('PDC_Check_Numbers'), '')
                        for m_idx in range(1, term_m):
                            due_dt = _add_months_5th(base_d, m_idx)
                            ar_id = _next_seq_id(cur, 'Fund_Receivables', 'Receivable_ID', 'AR-', pad=4)
                            cur.execute("""
                                INSERT INTO Fund_Receivables (
                                    Receivable_ID, Ledger_Scope, Proposal_ID, Proposal_Code, Client_Name,
                                    Label, Due_Date, Amount, Payment_Method, Check_Number, Status,
                                    Cleared_Wallet_ID, Cleared_Entry_ID, Notes, Created_At
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PDC', ?, 'Pending', '', '', ?, ?)
                            """, (
                                ar_id, target_scope, prop_id, pr['Proposal_Code'], client_nm,
                                f"Month {m_idx + 1} Retainer PDC", due_dt, m_amt,
                                f"{chk_prefix} (#{m_idx})" if chk_prefix else '',
                                f"Auto-expanded from {pr['Proposal_Code']}", now_str
                            ))
                            created_ar += 1
                    else:
                        try:
                            tranches = json.loads(pr.get('Payment_Tranches_JSON') or '[]')
                        except Exception:
                            tranches = []
                        if not tranches:
                            tranches = [{'label': 'Full Contract Balance', 'amount': _safe_float(pr.get('Total_Contract_Value'), 0.0), 'due_when': ''}]
                        for tr in tranches:
                            amt_t = round(_safe_float(tr.get('amount'), 0.0), 2)
                            if amt_t <= 0:
                                continue
                            ar_id = _next_seq_id(cur, 'Fund_Receivables', 'Receivable_ID', 'AR-', pad=4)
                            cur.execute("""
                                INSERT INTO Fund_Receivables (
                                    Receivable_ID, Ledger_Scope, Proposal_ID, Proposal_Code, Client_Name,
                                    Label, Due_Date, Amount, Payment_Method, Check_Number, Status,
                                    Cleared_Wallet_ID, Cleared_Entry_ID, Notes, Created_At
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'Pending', '', '', ?, ?)
                            """, (
                                ar_id, target_scope, prop_id, pr['Proposal_Code'], client_nm,
                                _clean_text(tr.get('label'), 'Milestone'), base_d, amt_t,
                                'PDC' if pr.get('Payment_Mode') == 'PDC' else 'Bank Transfer',
                                _clean_text(tr.get('due_when'), f"Synced from {pr['Proposal_Code']}"), now_str
                            ))
                            created_ar += 1

                    if target_admin_override:
                        _log_access_event(cur, target_scope, partner, 'ADMIN_EDIT', f"Synced {created_ar} AR/PDC item(s) from {pr['Proposal_Code']}", 1, now_str)
                    conn.execute("COMMIT")
                    t_lbl = LEDGER_SCOPE_MAP[target_scope][0]
                    return _redir('/consultancy/funds', msg=f"Synced {created_ar} receivable/PDC item(s) from {pr['Proposal_Code']} into {t_lbl}.", extra={'scope': target_scope, 'tab': 'receivables'})

                elif action == 'update_receivable_status':
                    ar_id = _clean_text(request.form.get('receivable_id'), '')
                    new_st = _clean_text(request.form.get('new_status'), 'Pending')
                    clear_wallet = _clean_text(request.form.get('clear_wallet_id'), '')
                    add_bounce_fee = (request.form.get('add_bounce_fee') == 'yes')

                    cur.execute("SELECT * FROM Fund_Receivables WHERE Receivable_ID = ? AND Ledger_Scope = ?", (ar_id, active_scope))
                    ar = cur.fetchone()
                    if not ar:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/funds', error='Receivable item not found.', extra={'scope': active_scope, 'tab': 'receivables'})
                    ar = dict(ar)

                    if new_st == 'Cleared' and ar['Status'] != 'Cleared':
                        if not clear_wallet:
                            conn.execute("ROLLBACK")
                            return _redir('/consultancy/funds', error='Select the bank/wallet that received the cleared payment.', extra={'scope': active_scope, 'tab': 'receivables'})
                        eid = _next_seq_id(cur, 'Fund_Journal_Entries', 'Entry_ID', 'JE-', pad=4)
                        cur.execute("""
                            INSERT INTO Fund_Journal_Entries (
                                Entry_ID, Ledger_Scope, Txn_Date, Entry_Type, Account_Name, Amount,
                                Wallet_ID, To_Wallet_ID, Paid_By_Partner, Reimbursed_Status,
                                Recipient_Partner, Project_Name, Description, Notes,
                                Linked_Proposal_ID, Linked_Receivable_ID, Created_By, Created_At
                            ) VALUES (?, ?, ?, 'INFLOW', 'Client Revenue — Project / Retainer', ?, ?, '', '', 'N/A', '', ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            eid, active_scope, date.today().strftime('%Y-%m-%d'),
                            _safe_float(ar['Amount'], 0.0), clear_wallet, ar['Client_Name'],
                            f"{ar['Client_Name']} — {ar['Label']}",
                            _append_admin_note(f"Cleared {ar['Payment_Method']} {ar.get('Check_Number', '')} ({ar_id})", partner, 'System Admin override') if admin_override_active else f"Cleared {ar['Payment_Method']} {ar.get('Check_Number', '')} ({ar_id})",
                            ar.get('Proposal_ID', ''), ar_id, actor, now_str
                        ))
                        cur.execute(
                            "UPDATE Fund_Receivables SET Status = 'Cleared', Cleared_Wallet_ID = ?, Cleared_Entry_ID = ? WHERE Receivable_ID = ?",
                            (clear_wallet, eid, ar_id)
                        )
                        msg = f"Marked {ar_id} Cleared & auto-posted Inflow {eid} (PHP {_safe_float(ar['Amount'], 0.0):,.2f})."
                    elif new_st == 'Bounced':
                        cur.execute("UPDATE Fund_Receivables SET Status = 'Bounced' WHERE Receivable_ID = ?", (ar_id,))
                        if add_bounce_fee:
                            fee_id = _next_seq_id(cur, 'Fund_Receivables', 'Receivable_ID', 'AR-', pad=4)
                            cur.execute("""
                                INSERT INTO Fund_Receivables (
                                    Receivable_ID, Ledger_Scope, Proposal_ID, Proposal_Code, Client_Name,
                                    Label, Due_Date, Amount, Payment_Method, Check_Number, Status,
                                    Cleared_Wallet_ID, Cleared_Entry_ID, Notes, Created_At
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, 2500.0, 'Bank Transfer', '', 'Pending', '', '', ?, ?)
                            """, (
                                fee_id, active_scope, ar.get('Proposal_ID', ''), ar.get('Proposal_Code', ''),
                                ar['Client_Name'], f"DAIF Dishonor Replacement Fee ({ar_id})",
                                date.today().strftime('%Y-%m-%d'),
                                f"Per contract penalty clause for bounced check {ar.get('Check_Number', '')}", now_str
                            ))
                        msg = f"Marked {ar_id} as Bounced." + (" Added PHP 2,500 replacement fee receivable." if add_bounce_fee else "")
                    else:
                        cur.execute("UPDATE Fund_Receivables SET Status = ? WHERE Receivable_ID = ?", (new_st, ar_id))
                        msg = f"Updated {ar_id} status to {new_st}."

                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Updated receivable {ar_id} -> {new_st}" + (" (+PHP 2,500 fee)" if (new_st == 'Bounced' and add_bounce_fee) else ""), 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=msg, alert_type=('warning' if new_st == 'Bounced' else 'success'), extra={'scope': active_scope, 'tab': 'receivables'})

                elif action == 'delete_receivable':
                    ar_id = _clean_text(request.form.get('receivable_id'), '')
                    cur.execute("DELETE FROM Fund_Receivables WHERE Receivable_ID = ? AND Ledger_Scope = ? AND Status != 'Cleared'", (ar_id, active_scope))
                    if admin_override_active:
                        _log_access_event(cur, active_scope, partner, 'ADMIN_EDIT', f"Deleted receivable {ar_id}", 1, now_str)
                    conn.execute("COMMIT")
                    return _redir('/consultancy/funds', msg=f"Removed receivable {ar_id}.", alert_type='warning', extra={'scope': active_scope, 'tab': 'receivables'})

                conn.execute("ROLLBACK")
                return _redir('/consultancy/funds', error=f"Unsupported fund action: {action}", extra={'scope': active_scope, 'tab': active_tab})
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return _redir('/consultancy/funds', error=f"Fund Tracker error: {str(exc)}", extra={'scope': active_scope, 'tab': active_tab})
            finally:
                conn.close()

        # GET: Render active ledger
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Fund_Ledger_Settings ORDER BY CASE Scope_Key WHEN 'KE_SHARED' THEN 1 WHEN 'PERSONAL_JAKE' THEN 2 ELSE 3 END")
            all_scopes = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (active_scope,))
            active_sc_row = cur.fetchone()
            active_sc_dict = dict(active_sc_row) if active_sc_row else None
            access_allowed, access_mode = _evaluate_scope_access(active_sc_dict, partner)
            admin_override_active = (access_mode == 'admin_override')
            scope_is_locked = bool(active_sc_dict and int(active_sc_dict.get('Is_Private') or 0) and _clean_text(active_sc_dict.get('Owner_Username'), ''))

            if admin_override_active:
                _log_access_event(cur, active_scope, partner, 'ADMIN_VIEW', f"Viewed tab: {active_tab}", 1)
                conn.commit()
            elif not access_allowed:
                _log_access_event(cur, active_scope, partner, 'DENIED', f"Blocked GET view on tab: {active_tab}", 0)
                conn.commit()

            snap = _compute_scope_snapshot(cur, active_scope) if access_allowed else None
            access_logs = _fetch_access_logs(cur, active_scope, limit=25) if access_allowed else []

            # Available Signed/Active proposals not yet synced to receivables
            cur.execute("""
                SELECT Proposal_ID, Proposal_Code, Title, Client_Company, Engagement_Type, Status, Total_Contract_Value
                FROM Consultancy_Proposals
                WHERE Status IN ('Signed', 'Active', 'Completed')
                  AND Proposal_ID NOT IN (SELECT DISTINCT COALESCE(Proposal_ID, '') FROM Fund_Receivables WHERE TRIM(COALESCE(Proposal_ID, '')) != '')
                ORDER BY Proposal_ID DESC
            """)
            unsynced_proposals = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT Username, Display_Name FROM Partner_Users WHERE Active = 'Yes' ORDER BY Partner_ID ASC")
            partner_users = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        return render_template(
            'consultancy_funds.html',
            partner=partner,
            active_nav='funds',
            active_scope=active_scope,
            active_tab=active_tab,
            all_scopes=all_scopes,
            access_allowed=access_allowed,
            access_mode=access_mode,
            admin_override_active=admin_override_active,
            scope_is_locked=scope_is_locked,
            admin_handles=_format_admin_handles(),
            access_logs=access_logs,
            snap=snap,
            journal_accounts=JOURNAL_ACCOUNTS,
            partner_names=PARTNER_NAMES,
            unsynced_proposals=unsynced_proposals,
            partner_users=partner_users,
            today_iso=date.today().strftime('%Y-%m-%d'),
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    @bp.route('/funds/export-excel')
    def export_funds_excel():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'funds'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Partner Fund Tracker.')

        scope_key = _clean_text(request.args.get('scope'), 'KE_SHARED').upper()
        if scope_key not in LEDGER_SCOPE_MAP:
            scope_key = 'KE_SHARED'

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (scope_key,))
            sc_row = cur.fetchone()
            allowed_exp, mode_exp = _evaluate_scope_access(dict(sc_row) if sc_row else None, partner)
            if not allowed_exp:
                _log_access_event(cur, scope_key, partner, 'DENIED', 'Blocked Excel export on locked ledger', 0)
                conn.commit()
                return _redir('/consultancy/funds', error="Access restricted to owner and System Admin.", extra={'scope': 'KE_SHARED'})
            if mode_exp == 'admin_override':
                _log_access_event(cur, scope_key, partner, 'EXPORT_EXCEL', 'Exported ledger .xlsx workbook via System Admin override', 1)
                conn.commit()
            snap = _compute_scope_snapshot(cur, scope_key)
            access_logs_exp = _fetch_access_logs(cur, scope_key, limit=200)
        finally:
            conn.close()

        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine='openpyxl') as writer:
            pd.DataFrame([{
                'Ledger': snap['scope_settings']['Display_Name'],
                'Total_Inflows': snap['kpis']['total_inflows'],
                'Total_OpEx': snap['kpis']['total_opex'],
                'Operating_Profit': snap['kpis']['operating_profit'],
                'Partner_Payouts': snap['kpis']['total_payouts'],
                'Operating_Wallets_Cash': snap['kpis']['operating_wallets_cash'],
                'Reserve_Wallets_Cash': snap['kpis']['reserve_wallets_cash'],
                'Total_Cash_Pool': snap['kpis']['total_cash'],
                'Emergency_Reserve_Target': snap['kpis']['emergency_target'],
                'Free_Unrestricted_Cash': snap['kpis']['free_unrestricted_cash'],
                'Pending_OOP_Reimbursements': snap['kpis']['total_oop_pending'],
                'Pending_Receivables_PDCs': snap['kpis']['ar_pending'],
            }]).to_excel(writer, sheet_name='Summary', index=False)

            pd.DataFrame([{
                'Entry_ID': e['Entry_ID'], 'Date': e['Txn_Date'], 'Type': e['Entry_Type'],
                'Account': e['Account_Name'], 'Amount_PHP': e['Amount'],
                'Wallet': e['wallet_label'], 'To_Wallet': e['to_wallet_label'],
                'Project': e['Project_Name'], 'Recipient': e['Recipient_Partner'],
                'Out_Of_Pocket_By': e['Paid_By_Partner'], 'Reimb_Status': e['Reimbursed_Status'],
                'Description': e['Description'], 'Notes': e['Notes'],
            } for e in snap['entries']]).to_excel(writer, sheet_name='Journal_Entries', index=False)

            pd.DataFrame([{
                'Wallet_ID': w['Wallet_ID'], 'Wallet_Name': w['Wallet_Name'], 'Type': w['Wallet_Type'],
                'Is_Reserve': 'Yes' if int(w.get('Is_Reserve') or 0) else 'No',
                'Opening_Balance': w['Opening_Balance'], 'Current_Balance': w['current_balance'],
            } for w in snap['wallets']]).to_excel(writer, sheet_name='Wallets', index=False)

            pd.DataFrame([{
                'Bucket': r['Bucket_Name'], 'Target_Pct': r['Target_Pct'],
                'Target_PHP': r['target_php'], 'Actual_PHP': r['actual_php'],
                'Actual_Pct': r['actual_pct'], 'Variance_PHP': r['variance_php'],
            } for r in snap['alloc_rules']]).to_excel(writer, sheet_name='Allocation_vs_Actual', index=False)

            pd.DataFrame(snap['projects_pnl']).to_excel(writer, sheet_name='Project_PnL', index=False)
            pd.DataFrame(snap['partner_rows']).to_excel(writer, sheet_name='Partners', index=False)
            pd.DataFrame(snap['receivables']).to_excel(writer, sheet_name='Receivables_PDC', index=False)
            pd.DataFrame([{
                'Log_ID': lg['Log_ID'], 'Logged_At': lg['Logged_At'],
                'Actor_Username': lg['Actor_Username'], 'Actor_Name': lg['Actor_Display_Name'],
                'Access_Type': lg['Access_Type'], 'Admin_Override': 'Yes' if lg['Is_Admin_Override'] else 'No',
                'Details': lg['Action_Detail'],
            } for lg in access_logs_exp]).to_excel(writer, sheet_name='Access_Log', index=False)

        buf.seek(0)
        ts = datetime.now().strftime('%Y%m%d')
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"knife_and_ember_funds_{scope_key.lower()}_{ts}.xlsx",
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    @bp.route('/funds/print')
    def print_funds_statement():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'funds'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Partner Fund Tracker.')

        scope_key = _clean_text(request.args.get('scope'), 'KE_SHARED').upper()
        if scope_key not in LEDGER_SCOPE_MAP:
            scope_key = 'KE_SHARED'

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Fund_Ledger_Settings WHERE Scope_Key = ?", (scope_key,))
            sc_row = cur.fetchone()
            allowed_prt, mode_prt = _evaluate_scope_access(dict(sc_row) if sc_row else None, partner)
            if not allowed_prt:
                _log_access_event(cur, scope_key, partner, 'DENIED', 'Blocked PDF statement view on locked ledger', 0)
                conn.commit()
                return _redir('/consultancy/funds', error="Access restricted to owner and System Admin.", extra={'scope': 'KE_SHARED'})
            if mode_prt == 'admin_override':
                _log_access_event(cur, scope_key, partner, 'PRINT_STATEMENT', 'Opened printable A4 financial statement via System Admin override', 1)
                conn.commit()
            snap = _compute_scope_snapshot(cur, scope_key)
        finally:
            conn.close()

        return render_template(
            'consultancy_funds_print.html',
            partner=partner,
            snap=snap,
            today_str=datetime.now().strftime('%B %d, %Y')
        )
