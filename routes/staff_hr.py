# routes/staff_hr.py - Phase 1: Client Store Staff & HR Management Module
# Strictly Manager / Owner Only (Platform Owner Admin & Store Manager).
# Features:
#   Tab 1: Staff Roster & Compliance (Regular/Probationary/Part-Timer/Trainee, Editable + Auto 2026 PH Statutory Brackets,
#          3-Mo / 5-Mo Probationary Review Alerts, RA 10611 Health Certificate Expiry Tracker, UTAK Name Mappings)
#   Tab 2: Smart Shift Scheduler (Editable Opening/Mid/Closing Templates, Weekly Grid, Live Clopening <10h &
#          2-Offs-Per-Cutoff Alerts, 1-Click Fair-Rotation Auto-Scheduler, Printable A4 Shift Board)
#   Tab 3: Attendance (DTR), UTAK POS CSV Importer with Pre-Import Audit Queue (Multi-Break Merging, Overnight NSD Math,
#          Glitched Break >90m Auto-Cap, Missing Clock-Out Fixer, Non-Payroll Account Ignore), Bulk Pre-Fill from Schedule,
#          and Pre-Loaded Official 2026 & 2027 Philippine Holidays + Local Holiday Manager.
from flask import Blueprint, render_template, request, redirect, session, flash, jsonify
from datetime import datetime, date, timedelta
from urllib.parse import quote
import calendar as pycal
import sqlite3
import json
import math
import csv
import io
import os
import re
import uuid

staff_hr_bp = Blueprint('staff_hr', __name__)

# In-memory staged UTAK CSV previews keyed by (tenant_username, token) so large CSVs never bloat Flask cookie sessions
_UTAK_IMPORT_STAGING = {}

EMPLOYMENT_TYPES = ['Regular', 'Probationary', 'Part-Timer', 'Trainee']
PAY_BASES = ['Daily', 'Monthly', 'Hourly']
STATIONS = ['Barista', 'Kitchen', 'FOH / Cashier', 'Shift Lead', 'Admin / Support']
STATUTORY_MODES = [
    ('AUTO', 'Auto (2026 PH Brackets)'),
    ('CUSTOM', 'Custom Fixed Amount'),
    ('EXEMPT', 'Exempt / No Deduction'),
]
STATUTORY_CUTOFFS = [
    ('SPLIT', 'Split 50/50 (Both Cutoffs)'),
    ('FIRST', '1st Cutoff Only (15th Payout)'),
    ('SECOND', '2nd Cutoff Only (30th Payout)'),
]
DTR_STATUSES = ['Present', 'Rest Day', 'Absent', 'Leave', 'Holiday Unworked', 'Incomplete']
HOLIDAY_TYPES = [
    ('REGULAR', 'Regular Holiday (200% Worked / 100% Unworked)'),
    ('SPECIAL_NON_WORKING', 'Special Non-Working (130% Worked / No Work No Pay)'),
    ('SPECIAL_WORKING', 'Special Working Day (100% Ordinary Rate)'),
]

DEFAULT_HR_SETTINGS = {
    'cutoff_1_day': 10,
    'cutoff_2_day': 25,
    'payout_1_day': 15,
    'payout_2_day': 30,
    'work_hours_per_day': 8.0,
    'monthly_days_factor': 26.0,
    'grace_period_mins': 5,
    'min_rest_gap_hours': 10.0,
    'target_offs_per_cutoff': 2,
    'nsd_start_hour': 22,
    'nsd_end_hour': 6,
    'ot_regular_pct': 125.0,
    'ot_rest_special_pct': 169.0,
    'ot_regular_holiday_pct': 260.0,
    'nsd_pct': 10.0,
    'holiday_regular_worked_pct': 200.0,
    'holiday_regular_rest_pct': 260.0,
    'holiday_special_worked_pct': 130.0,
    'holiday_special_rest_pct': 150.0,
    'enforce_day_before_rule': 1,
    'late_penalty_mode': 'PER_MINUTE',
    'late_flat_per_min': 0.0,
    # Editable 2026 PH Statutory Bracket Parameters
    'sss_ee_pct': 5.0,
    'sss_er_pct': 10.0,
    'sss_min_msc': 5000.0,
    'sss_max_msc': 35000.0,
    'philhealth_total_pct': 5.0,
    'philhealth_floor': 10000.0,
    'philhealth_ceiling': 100000.0,
    'pagibig_ee_pct': 2.0,
    'pagibig_er_pct': 2.0,
    'pagibig_salary_cap': 10000.0,
}

DEFAULT_SHIFT_TEMPLATES = [
    ('OPEN', 'Opening Shift', '07:00', '16:00', 60, '#10b981', 1, 1, 1, 0, 0, 1),
    ('MID', 'Mid Shift', '11:00', '20:00', 60, '#3b82f6', 1, 1, 0, 1, 0, 2),
    ('CLOSE', 'Closing Shift', '15:00', '00:00', 60, '#f59e0b', 1, 1, 1, 0, 0, 3),
    ('OFF', 'Rest Day (OFF)', '', '', 0, '#6b7280', 0, 0, 0, 0, 1, 4),
]

# Official 2026 (Proclamation No. 1006, 1189, 1264) & 2027 (Proclamation No. 1427) Philippine Holidays
PH_DEFAULT_HOLIDAYS = [
    # --- 2026 ---
    ('2026-01-01', "New Year's Day", 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-02-17', 'Chinese New Year', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-02-25', 'EDSA People Power Revolution Anniversary', 'SPECIAL_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-03-20', "Eid'l Fitr (Feast of Ramadhan)", 'REGULAR', 'NATIONAL', 'Proclamation No. 1189, s. 2026'),
    ('2026-04-02', 'Maundy Thursday', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-04-03', 'Good Friday', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-04-04', 'Black Saturday', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-04-09', 'Araw ng Kagitingan (Day of Valor)', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-05-01', 'Labor Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-05-27', "Eid'l Adha (Feast of Sacrifice)", 'REGULAR', 'NATIONAL', 'Proclamation No. 1264, s. 2026'),
    ('2026-06-12', 'Independence Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-08-21', 'Ninoy Aquino Day', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-08-31', 'National Heroes Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-11-01', "All Saints' Day", 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-11-02', "All Souls' Day", 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-11-30', 'Bonifacio Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-12-08', 'Feast of the Immaculate Conception of Mary', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-12-24', 'Christmas Eve', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-12-25', 'Christmas Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-12-30', 'Rizal Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    ('2026-12-31', 'Last Day of the Year', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1006, s. 2025'),
    # --- 2027 (Proclamation No. 1427, s. 2026) ---
    ('2027-01-01', "New Year's Day", 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-02-06', 'Chinese New Year', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-02-25', 'EDSA People Power Revolution Anniversary', 'SPECIAL_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-03-10', "Eid'l Fitr (Tentative — Awaiting Proclamation)", 'REGULAR', 'NATIONAL', 'Estimated Islamic Calendar (Editable)'),
    ('2027-03-25', 'Maundy Thursday', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-03-26', 'Good Friday', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-03-27', 'Black Saturday', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-04-09', 'Araw ng Kagitingan (Day of Valor)', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-05-01', 'Labor Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-05-17', "Eid'l Adha (Tentative — Awaiting Proclamation)", 'REGULAR', 'NATIONAL', 'Estimated Islamic Calendar (Editable)'),
    ('2027-06-12', 'Independence Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-08-21', 'Ninoy Aquino Day', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-08-30', 'National Heroes Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-11-01', "All Saints' Day", 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-11-02', "All Souls' Day", 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-11-30', 'Bonifacio Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-12-08', 'Feast of the Immaculate Conception of Mary', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-12-24', 'Christmas Eve', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-12-25', 'Christmas Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-12-30', 'Rizal Day', 'REGULAR', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
    ('2027-12-31', 'Last Day of the Year', 'SPECIAL_NON_WORKING', 'NATIONAL', 'Proclamation No. 1427, s. 2026'),
]


# ==============================================================================
# DEFENSIVE HELPERS
# ==============================================================================
def _clean(val, default=''):
    if val is None:
        return default
    t = str(val).strip()
    if t.lower() in ('nan', 'none', 'null'):
        return default
    return (
        t.replace('\u2018', "'")
         .replace('\u2019', "'")
         .replace('\u201c', '"')
         .replace('\u201d', '"')
    )


def _f(val, default=0.0):
    if val is None:
        return default
    if isinstance(val, (int, float)):
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    t = _clean(val, '')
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


def _i(val, default=0):
    return int(round(_f(val, float(default))))


def _parse_iso_date(val):
    s = _clean(val, '')
    if not s:
        return None
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except Exception:
            continue
    return None


def _parse_time_to_24h(val):
    """Normalizes '9:37 AM', '10:08 PM', or '15:00' into strict 'HH:MM' 24-hour string."""
    s = _clean(val, '').upper()
    if not s:
        return ''
    for fmt in ('%I:%M %p', '%I:%M:%S %p', '%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(s, fmt).strftime('%H:%M')
        except Exception:
            continue
    return ''


def _fmt_12h(hhmm):
    s = _clean(hhmm, '')
    if not s or ':' not in s:
        return ''
    try:
        return datetime.strptime(s[:5], '%H:%M').strftime('%I:%M %p').lstrip('0')
    except Exception:
        return s


def _combine_dt(date_iso, hhmm, next_day_if_before=None):
    d = _parse_iso_date(date_iso)
    t = _parse_time_to_24h(hhmm)
    if not d or not t:
        return None
    dt = datetime.strptime(f"{d.strftime('%Y-%m-%d')} {t}", '%Y-%m-%d %H:%M')
    if next_day_if_before is not None and dt <= next_day_if_before:
        dt += timedelta(days=1)
    return dt


def _compute_nsd_minutes(start_dt, end_dt, nsd_start_hr=22, nsd_end_hr=6):
    """
    Computes exact minutes overlapping the Philippine Night Shift Differential window
    (default 10:00 PM to 6:00 AM), handling multi-day/overnight shifts cleanly.
    """
    if not start_dt or not end_dt or end_dt <= start_dt:
        return 0
    total_mins = 0
    day_cursor = start_dt.date() - timedelta(days=1)
    last_day = end_dt.date() + timedelta(days=1)
    while day_cursor <= last_day:
        w_start = datetime(day_cursor.year, day_cursor.month, day_cursor.day, int(nsd_start_hr), 0)
        next_d = day_cursor + timedelta(days=1)
        w_end = datetime(next_d.year, next_d.month, next_d.day, int(nsd_end_hr), 0)
        ov_s = max(start_dt, w_start)
        ov_e = min(end_dt, w_end)
        if ov_e > ov_s:
            total_mins += int((ov_e - ov_s).total_seconds() // 60)
        day_cursor += timedelta(days=1)
    return total_mins


def _get_client_db_path(username):
    return f"data/client_{username.lower().strip()}.db"


def _get_conn(username):
    db_path = _get_client_db_path(username)
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    return conn


def _next_seq_id(cur, table_name, id_col, prefix, pad=3):
    cur.execute(f"SELECT {id_col} FROM {table_name} WHERE {id_col} LIKE ?", (f"{prefix}%",))
    mx = 0
    plen = len(prefix)
    for (eid,) in cur.fetchall():
        if eid and str(eid)[plen:].isdigit():
            v = int(str(eid)[plen:])
            if v > mx:
                mx = v
    return f"{prefix}{mx + 1:0{pad}d}"


def _guard_hr_access(username):
    """Enforces Store Owner / Store Manager access only. Crew is redirected to POS."""
    uname = _clean(username, '').lower()
    if session.get('logged_in_user') != uname:
        return redirect('/login')
    if session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
        flash('Access Restricted: Staff & HR Management is for Store Owners and Managers only.', 'warning')
        return redirect(f"/portal/{uname}/pos")
    return None


def _hr_redir(username, tab='roster', msg=None, error=None, alert_type='success', extra=None):
    params = [f"tab={quote(str(tab))}"]
    if extra:
        for k, v in extra.items():
            if v is not None and str(v) != '':
                params.append(f"{quote(str(k))}={quote(str(v))}")
    if msg:
        params.append(f"msg={quote(str(msg))}")
        params.append(f"alert_type={quote(str(alert_type))}")
    if error:
        params.append(f"error={quote(str(error))}")
    return redirect(f"/portal/{username}/staff?{'&'.join(params)}")


# ==============================================================================
# DATABASE INITIALIZATION & SEEDING (PER CLIENT TENANT DB)
# ==============================================================================
def ensure_hr_tables(conn):
    cur = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Settings (
            Setting_Key TEXT PRIMARY KEY,
            Setting_Value TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Employees (
            Emp_ID TEXT PRIMARY KEY,
            Full_Name TEXT NOT NULL,
            Display_Name TEXT NOT NULL,
            Utak_Name TEXT DEFAULT '',
            Station TEXT DEFAULT 'Barista',
            Position TEXT DEFAULT 'Staff',
            Employment_Type TEXT DEFAULT 'Regular',
            Pay_Basis TEXT DEFAULT 'Daily',
            Base_Rate REAL DEFAULT 0.0,
            Allowance_Per_Cutoff REAL DEFAULT 0.0,
            Statutory_Mode TEXT DEFAULT 'AUTO',
            Statutory_Cutoff TEXT DEFAULT 'SPLIT',
            Custom_SSS REAL DEFAULT 0.0,
            Custom_PhilHealth REAL DEFAULT 0.0,
            Custom_PagIBIG REAL DEFAULT 0.0,
            Hire_Date TEXT DEFAULT '',
            Health_Cert_Expiry TEXT DEFAULT '',
            SSS_No TEXT DEFAULT '',
            PhilHealth_No TEXT DEFAULT '',
            PagIBIG_No TEXT DEFAULT '',
            TIN_No TEXT DEFAULT '',
            Contact_No TEXT DEFAULT '',
            Status TEXT DEFAULT 'Active',
            Termination_Date TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Utak_Mappings (
            Utak_Name TEXT PRIMARY KEY,
            Emp_ID TEXT DEFAULT '',
            Ignore_Flag INTEGER DEFAULT 0,
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Shift_Templates (
            Shift_Code TEXT PRIMARY KEY,
            Shift_Name TEXT NOT NULL,
            Start_Time TEXT DEFAULT '',
            End_Time TEXT DEFAULT '',
            Break_Mins INTEGER DEFAULT 60,
            Color_Hex TEXT DEFAULT '#3b82f6',
            Req_Barista INTEGER DEFAULT 1,
            Req_Kitchen INTEGER DEFAULT 1,
            Req_FOH INTEGER DEFAULT 0,
            Req_Lead INTEGER DEFAULT 0,
            Is_Off INTEGER DEFAULT 0,
            Sort_Order INTEGER DEFAULT 1
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Schedules (
            Sched_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Emp_ID TEXT NOT NULL,
            Work_Date TEXT NOT NULL,
            Shift_Code TEXT NOT NULL DEFAULT 'OFF',
            Custom_Start TEXT DEFAULT '',
            Custom_End TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            UNIQUE(Emp_ID, Work_Date)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Attendance_DTR (
            DTR_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Emp_ID TEXT NOT NULL,
            Work_Date TEXT NOT NULL,
            Time_In TEXT DEFAULT '',
            Out_Date TEXT DEFAULT '',
            Time_Out TEXT DEFAULT '',
            Break_Mins INTEGER DEFAULT 0,
            Worked_Mins INTEGER DEFAULT 0,
            Late_Mins INTEGER DEFAULT 0,
            Undertime_Mins INTEGER DEFAULT 0,
            OT_Mins INTEGER DEFAULT 0,
            NSD_Mins INTEGER DEFAULT 0,
            Status TEXT DEFAULT 'Present',
            Source TEXT DEFAULT 'MANUAL',
            Flag_Note TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Updated_By TEXT DEFAULT '',
            Updated_At TEXT DEFAULT '',
            UNIQUE(Emp_ID, Work_Date)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Holidays (
            Holiday_Date TEXT PRIMARY KEY,
            Holiday_Name TEXT NOT NULL,
            Holiday_Type TEXT NOT NULL DEFAULT 'REGULAR',
            Scope TEXT DEFAULT 'NATIONAL',
            Source_Note TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_sched_date ON HR_Schedules(Work_Date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_dtr_date ON HR_Attendance_DTR(Work_Date)")

    # Seed HR_Settings defaults idempotently
    for k, v in DEFAULT_HR_SETTINGS.items():
        cur.execute("INSERT OR IGNORE INTO HR_Settings (Setting_Key, Setting_Value) VALUES (?, ?)", (k, str(v)))

    # Seed Shift Templates once if empty
    cur.execute("SELECT COUNT(*) FROM HR_Shift_Templates")
    if cur.fetchone()[0] == 0:
        for row in DEFAULT_SHIFT_TEMPLATES:
            cur.execute("""
                INSERT INTO HR_Shift_Templates (
                    Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                    Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, row)

    # Seed Official 2026 & 2027 Philippine Holidays idempotently
    for h_date, h_name, h_type, h_scope, h_src in PH_DEFAULT_HOLIDAYS:
        cur.execute("""
            INSERT OR IGNORE INTO HR_Holidays (Holiday_Date, Holiday_Name, Holiday_Type, Scope, Source_Note)
            VALUES (?, ?, ?, ?, ?)
        """, (h_date, h_name, h_type, h_scope, h_src))

    conn.commit()


def load_hr_settings(cur):
    cur.execute("SELECT Setting_Key, Setting_Value FROM HR_Settings")
    raw = {r['Setting_Key']: r['Setting_Value'] for r in cur.fetchall()}
    out = {}
    for k, default_v in DEFAULT_HR_SETTINGS.items():
        rv = raw.get(k)
        if rv is None:
            out[k] = default_v
        elif isinstance(default_v, int):
            out[k] = _i(rv, default_v)
        elif isinstance(default_v, float):
            out[k] = _f(rv, default_v)
        else:
            out[k] = _clean(rv, default_v)
    return out


# ==============================================================================
# 2026 PHILIPPINE STATUTORY BRACKET ENGINE (AUTO + EDITABLE)
# ==============================================================================
def compute_monthly_equivalent_salary(pay_basis, base_rate, settings):
    """Converts Monthly / Daily / Hourly pay into estimated monthly basic salary for statutory bracket lookup."""
    rate = max(0.0, _f(base_rate, 0.0))
    basis = _clean(pay_basis, 'Daily').title()
    hrs_day = max(1.0, _f(settings.get('work_hours_per_day'), 8.0))
    days_mo = max(1.0, _f(settings.get('monthly_days_factor'), 26.0))
    if basis == 'Monthly':
        return round(rate, 2)
    elif basis == 'Hourly':
        return round(rate * hrs_day * days_mo, 2)
    return round(rate * days_mo, 2)


def compute_ph_statutory_monthly(emp, settings):
    """
    Computes monthly Employee (EE) and Employer (ER) statutory contributions using editable 2026 PH defaults:
      - SSS (2026 RA 11199): 15% of MSC (5,000 floor to 35,000 ceiling in 500 steps) -> 5% EE, 10% ER + EC (10 or 30)
      - PhilHealth (2026): 5% of monthly basic (10,000 floor to 100,000 ceiling) -> 2.5% EE, 2.5% ER
      - Pag-IBIG (2026): 2% EE (1% if <= 1,500), 2% ER, capped at 10,000 MFS -> max PHP 200/mo each
    Respects Statutory_Mode: AUTO | CUSTOM | EXEMPT.
    """
    mode = _clean(emp.get('Statutory_Mode'), 'AUTO').upper()
    monthly_basic = compute_monthly_equivalent_salary(emp.get('Pay_Basis'), emp.get('Base_Rate'), settings)

    if mode == 'EXEMPT' or monthly_basic <= 0:
        return {
            'monthly_basic': monthly_basic,
            'sss_msc': 0.0,
            'sss_ee': 0.0, 'sss_er': 0.0, 'sss_ec': 0.0,
            'philhealth_ee': 0.0, 'philhealth_er': 0.0,
            'pagibig_ee': 0.0, 'pagibig_er': 0.0,
            'total_ee_monthly': 0.0, 'total_er_monthly': 0.0,
        }

    if mode == 'CUSTOM':
        s_ee = round(max(0.0, _f(emp.get('Custom_SSS'), 0.0)), 2)
        p_ee = round(max(0.0, _f(emp.get('Custom_PhilHealth'), 0.0)), 2)
        h_ee = round(max(0.0, _f(emp.get('Custom_PagIBIG'), 0.0)), 2)
        return {
            'monthly_basic': monthly_basic,
            'sss_msc': 0.0,
            'sss_ee': s_ee, 'sss_er': 0.0, 'sss_ec': 0.0,
            'philhealth_ee': p_ee, 'philhealth_er': 0.0,
            'pagibig_ee': h_ee, 'pagibig_er': 0.0,
            'total_ee_monthly': round(s_ee + p_ee + h_ee, 2),
            'total_er_monthly': 0.0,
        }

    # AUTO 2026 PH Brackets
    sss_min = max(1000.0, _f(settings.get('sss_min_msc'), 5000.0))
    sss_max = max(sss_min, _f(settings.get('sss_max_msc'), 35000.0))
    sss_ee_pct = max(0.0, _f(settings.get('sss_ee_pct'), 5.0)) / 100.0
    sss_er_pct = max(0.0, _f(settings.get('sss_er_pct'), 10.0)) / 100.0

    # Official SSS bracket rounding: midpoint cutoff at +250 (e.g., 5,250..5,749.99 -> 5,500 MSC)
    if monthly_basic < (sss_min + 250.0):
        msc = sss_min
    elif monthly_basic >= (sss_max - 250.0):
        msc = sss_max
    else:
        msc = math.floor((monthly_basic + 250.0) / 500.0) * 500.0
        msc = max(sss_min, min(sss_max, msc))

    sss_ee = round(msc * sss_ee_pct, 2)
    sss_er = round(msc * sss_er_pct, 2)
    sss_ec = 30.0 if msc >= 15000.0 else 10.0

    # PhilHealth
    ph_pct = max(0.0, _f(settings.get('philhealth_total_pct'), 5.0)) / 100.0
    ph_floor = max(0.0, _f(settings.get('philhealth_floor'), 10000.0))
    ph_ceil = max(ph_floor, _f(settings.get('philhealth_ceiling'), 100000.0))
    ph_base = max(ph_floor, min(ph_ceil, monthly_basic))
    ph_total = round(ph_base * ph_pct, 2)
    ph_ee = round(ph_total / 2.0, 2)
    ph_er = round(ph_total - ph_ee, 2)

    # Pag-IBIG / HDMF
    hdmf_cap = max(1000.0, _f(settings.get('pagibig_salary_cap'), 10000.0))
    hdmf_ee_pct = (1.0 if monthly_basic <= 1500.0 else max(0.0, _f(settings.get('pagibig_ee_pct'), 2.0))) / 100.0
    hdmf_er_pct = max(0.0, _f(settings.get('pagibig_er_pct'), 2.0)) / 100.0
    hdmf_base = min(monthly_basic, hdmf_cap)
    hdmf_ee = round(hdmf_base * hdmf_ee_pct, 2)
    hdmf_er = round(hdmf_base * hdmf_er_pct, 2)

    return {
        'monthly_basic': monthly_basic,
        'sss_msc': msc,
        'sss_ee': sss_ee, 'sss_er': sss_er, 'sss_ec': sss_ec,
        'philhealth_ee': ph_ee, 'philhealth_er': ph_er,
        'pagibig_ee': hdmf_ee, 'pagibig_er': hdmf_er,
        'total_ee_monthly': round(sss_ee + ph_ee + hdmf_ee, 2),
        'total_er_monthly': round(sss_er + sss_ec + ph_er + hdmf_er, 2),
    }


# ==============================================================================
# SEMI-MONTHLY CUTOFF RANGE RESOLVER (DEFAULT 10/25 CUTOFF -> 15/30 PAYOUT)
# ==============================================================================
def get_cutoff_bounds(ref_date, settings):
    """
    Given any date and store cutoff days (default 10 & 25, payouts 15 & 30), returns:
      (start_date, end_date, cutoff_label, payout_label)
    Default 10/25 logic:
      - Day <= 10: 26th of previous month to 10th of current month (Payout: 15th of current month)
      - 11 <= Day <= 25: 11th to 25th of current month (Payout: 30th/end of current month)
      - Day >= 26: 26th of current month to 10th of next month (Payout: 15th of next month)
    """
    c1 = max(1, min(28, int(settings.get('cutoff_1_day', 10))))
    c2 = max(c1 + 1, min(31, int(settings.get('cutoff_2_day', 25))))
    p1 = max(1, min(28, int(settings.get('payout_1_day', 15))))
    p2 = max(1, min(31, int(settings.get('payout_2_day', 30))))

    y, m, d = ref_date.year, ref_date.month, ref_date.day

    def _clamp(yr, mo, day_num):
        last_d = pycal.monthrange(yr, mo)[1]
        return date(yr, mo, min(day_num, last_d))

    if d <= c1:
        prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
        prev_c2 = _clamp(prev_y, prev_m, c2)
        s_dt = prev_c2 + timedelta(days=1)
        e_dt = _clamp(y, m, c1)
        pay_dt = _clamp(y, m, p1)
        lbl = f"1st Cutoff ({s_dt.strftime('%b %d')} – {e_dt.strftime('%b %d, %Y')})"
    elif d <= c2:
        s_dt = _clamp(y, m, c1) + timedelta(days=1)
        e_dt = _clamp(y, m, c2)
        pay_dt = _clamp(y, m, p2)
        lbl = f"2nd Cutoff ({s_dt.strftime('%b %d')} – {e_dt.strftime('%b %d, %Y')})"
    else:
        nxt_y, nxt_m = (y + 1, 1) if m == 12 else (y, m + 1)
        s_dt = _clamp(y, m, c2) + timedelta(days=1)
        e_dt = _clamp(nxt_y, nxt_m, c1)
        pay_dt = _clamp(nxt_y, nxt_m, p1)
        lbl = f"1st Cutoff ({s_dt.strftime('%b %d')} – {e_dt.strftime('%b %d, %Y')})"

    return s_dt, e_dt, lbl, pay_dt.strftime('%b %d, %Y')


# ==============================================================================
# DTR CALCULATION ENGINE (OVERNIGHT, NSD, LATE, UNDERTIME, OT)
# ==============================================================================
def calculate_dtr_metrics(work_date_iso, time_in_str, out_date_iso, time_out_str, break_mins, sched_shift, settings):
    """
    Calculates Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins (10PM-6AM).
    Handles overnight shifts cleanly (e.g., 3:40 PM -> 1:01 AM next day).
    """
    t_in = _parse_time_to_24h(time_in_str)
    t_out = _parse_time_to_24h(time_out_str)
    brk = max(0, _i(break_mins, 0))
    std_work_mins = int(round(max(1.0, _f(settings.get('work_hours_per_day'), 8.0)) * 60))
    grace = max(0, _i(settings.get('grace_period_mins'), 5))
    nsd_s = _i(settings.get('nsd_start_hour'), 22)
    nsd_e = _i(settings.get('nsd_end_hour'), 6)

    if not t_in or not t_out:
        return {
            'time_in': t_in, 'out_date': _clean(out_date_iso, work_date_iso), 'time_out': t_out,
            'break_mins': brk, 'worked_mins': 0, 'late_mins': 0, 'undertime_mins': 0,
            'ot_mins': 0, 'nsd_mins': 0, 'status': 'Incomplete' if t_in else 'Absent'
        }

    in_dt = _combine_dt(work_date_iso, t_in)
    if not in_dt:
        return {
            'time_in': '', 'out_date': work_date_iso, 'time_out': '',
            'break_mins': 0, 'worked_mins': 0, 'late_mins': 0, 'undertime_mins': 0,
            'ot_mins': 0, 'nsd_mins': 0, 'status': 'Absent'
        }

    if out_date_iso and _parse_iso_date(out_date_iso):
        out_dt = _combine_dt(out_date_iso, t_out)
        if out_dt and out_dt <= in_dt:
            out_dt = _combine_dt(work_date_iso, t_out, next_day_if_before=in_dt)
    else:
        out_dt = _combine_dt(work_date_iso, t_out, next_day_if_before=in_dt)

    gross_mins = max(0, int((out_dt - in_dt).total_seconds() // 60))
    worked_mins = max(0, gross_mins - brk)

    # NSD minutes across actual work window (proportionally exclude break if break occurred inside NSD or cap at worked_mins)
    raw_nsd = _compute_nsd_minutes(in_dt, out_dt, nsd_s, nsd_e)
    nsd_mins = min(raw_nsd, worked_mins)

    late_mins = 0
    undertime_mins = 0
    ot_mins = 0

    if sched_shift and not int(sched_shift.get('Is_Off') or 0) and sched_shift.get('Start_Time') and sched_shift.get('End_Time'):
        s_in = _combine_dt(work_date_iso, sched_shift['Start_Time'])
        s_out = _combine_dt(work_date_iso, sched_shift['End_Time'], next_day_if_before=s_in)
        if s_in and s_out:
            diff_in = int((in_dt - s_in).total_seconds() // 60)
            if diff_in > grace:
                late_mins = diff_in
            diff_out = int((s_out - out_dt).total_seconds() // 60)
            if diff_out > 0:
                undertime_mins = diff_out
            # OT beyond scheduled work hours (or standard 8h)
            sched_brk = max(0, _i(sched_shift.get('Break_Mins'), 60))
            sched_net = max(60, int((s_out - s_in).total_seconds() // 60) - sched_brk)
            target_mins = min(std_work_mins, sched_net) if sched_net > 0 else std_work_mins
            if worked_mins > target_mins:
                ot_mins = worked_mins - target_mins
    else:
        # No scheduled shift (or working on a Rest Day / unscheduled day): compare against standard 8h day
        if worked_mins > std_work_mins:
            ot_mins = worked_mins - std_work_mins
        elif worked_mins < std_work_mins:
            undertime_mins = std_work_mins - worked_mins

    return {
        'time_in': t_in,
        'out_date': out_dt.strftime('%Y-%m-%d'),
        'time_out': t_out,
        'break_mins': brk,
        'worked_mins': worked_mins,
        'late_mins': late_mins,
        'undertime_mins': undertime_mins,
        'ot_mins': ot_mins,
        'nsd_mins': nsd_mins,
        'status': 'Present',
    }


# ==============================================================================
# UTAK POS CSV PARSER (HANDLES MULTI-BREAK CONTINUATIONS, OVERNIGHT, GLITCHES)
# ==============================================================================
def parse_utak_staff_csv(raw_bytes):
    """
    Parses UTAK POS 'Staff Details' CSV export cleanly:
      - Merges continuation break rows (where In Date is blank) into the parent shift
      - Sums multi-break minutes accurately
      - Flags missing clock-outs (Out Date / Out time blank)
      - Flags glitched/forgotten break-outs (> 90 mins or Break Out == Shift Out)
      - Extracts unique staff names & date range
    """
    decoded = None
    for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            decoded = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        decoded = raw_bytes.decode('utf-8', errors='replace')

    reader = csv.DictReader(io.StringIO(decoded))
    if not reader.fieldnames:
        raise ValueError("CSV file appears empty or missing header row.")

    col_lookup = {str(c).strip().lower(): c for c in reader.fieldnames}
    required = ['staff', 'in date', 'in time']
    if not all(k in col_lookup for k in required):
        raise ValueError("File does not match UTAK Staff Details CSV format (expected columns: Staff, In Date, In Time, Out Date, Out time...).")

    def _get(row, key_low):
        orig = col_lookup.get(key_low)
        return _clean(row.get(orig), '') if orig else ''

    shifts = []
    last_shift_by_staff = {}

    for row in reader:
        staff_nm = _get(row, 'staff')
        if not staff_nm:
            continue

        in_date_raw = _get(row, 'in date')
        in_time_raw = _get(row, 'in time')
        out_date_raw = _get(row, 'out date')
        out_time_raw = _get(row, 'out time')

        brk_h = _i(_get(row, 'total break duration hours'), 0)
        brk_m = _i(_get(row, 'total break duration mins'), 0)
        row_brk_mins = max(0, brk_h * 60 + brk_m)
        brk_in_t = _get(row, 'break in time')
        brk_out_t = _get(row, 'break out time')

        if not in_date_raw:
            # Continuation row for additional break on previous shift for the same staff
            parent = last_shift_by_staff.get(staff_nm)
            if parent:
                parent['break_mins'] += row_brk_mins
                parent['break_count'] += (1 if (brk_in_t or row_brk_mins > 0) else 0)
                if brk_out_t and parent['out_time_raw'] and brk_out_t.upper() == parent['out_time_raw'].upper():
                    parent['break_equals_out'] = True
            continue

        in_d_obj = _parse_iso_date(in_date_raw)
        if not in_d_obj:
            continue
        in_date_iso = in_d_obj.strftime('%Y-%m-%d')
        out_d_obj = _parse_iso_date(out_date_raw) if out_date_raw else None
        out_date_iso = out_d_obj.strftime('%Y-%m-%d') if out_d_obj else ''

        dur_h = _i(_get(row, 'total duration hours'), 0)
        dur_m = _i(_get(row, 'total duration mins'), 0)
        utak_dur_mins = max(0, dur_h * 60 + dur_m)

        rec = {
            'row_idx': len(shifts),
            'utak_name': staff_nm,
            'work_date': in_date_iso,
            'time_in': _parse_time_to_24h(in_time_raw),
            'time_in_raw': in_time_raw,
            'out_date': out_date_iso,
            'time_out': _parse_time_to_24h(out_time_raw),
            'out_time_raw': out_time_raw,
            'break_mins': row_brk_mins,
            'break_count': 1 if (brk_in_t or row_brk_mins > 0) else 0,
            'break_equals_out': bool(brk_out_t and out_time_raw and brk_out_t.upper() == out_time_raw.upper()),
            'utak_dur_mins': utak_dur_mins,
            'missing_out': not bool(out_date_iso and _parse_time_to_24h(out_time_raw)),
            'overnight': bool(out_date_iso and out_date_iso != in_date_iso),
            'glitched_break': False,
        }
        shifts.append(rec)
        last_shift_by_staff[staff_nm] = rec

    # Post-pass: flag glitched breaks (> 90 mins or break ended right at clock-out with >= 90m)
    unique_names = sorted(list({s['utak_name'] for s in shifts}))
    glitched_cnt = 0
    missing_out_cnt = 0
    overnight_cnt = 0
    for s in shifts:
        if s['break_mins'] > 90 or (s['break_equals_out'] and s['break_mins'] >= 65):
            s['glitched_break'] = True
            glitched_cnt += 1
        if s['missing_out']:
            missing_out_cnt += 1
        if s['overnight']:
            overnight_cnt += 1

    min_date = min((s['work_date'] for s in shifts), default='')
    max_date = max((s['work_date'] for s in shifts), default='')

    return {
        'shifts': shifts,
        'unique_names': unique_names,
        'total_shifts': len(shifts),
        'glitched_breaks_count': glitched_cnt,
        'missing_out_count': missing_out_cnt,
        'overnight_count': overnight_cnt,
        'min_date': min_date,
        'max_date': max_date,
    }


# ==============================================================================
# SMART SCHEDULER: CLOPENING DETECTOR, 2-OFFS CHECKER & FAIR AUTO-ROTATOR
# ==============================================================================
def analyze_schedule_warnings(employees, week_dates, sched_grid, templates_map, cutoff_offs_map, prev_sun_sched, settings):
    """
    Analyzes a weekly schedule grid and returns:
      - clopening_cells: set of (Emp_ID, Work_Date_ISO) with rest gap < min_rest_gap_hours
      - clopening_alerts: list of human-readable warning dicts
      - offs_alerts: list of full-time employees whose offs in the active cutoff != target_offs_per_cutoff (default 2)
      - coverage_alerts: list of (date_iso, shift_code, station, have, need) gaps
    """
    min_gap_hrs = max(4.0, _f(settings.get('min_rest_gap_hours'), 10.0))
    target_offs = max(0, _i(settings.get('target_offs_per_cutoff'), 2))

    clopening_cells = set()
    clopening_alerts = []
    offs_alerts = []
    coverage_alerts = []

    emp_map = {e['Emp_ID']: e for e in employees}

    for emp in employees:
        eid = emp['Emp_ID']
        is_part_timer = (_clean(emp.get('Employment_Type'), '').lower() == 'part-timer')

        # 1. Check 2-Offs-Per-Cutoff (skip Part-Timers!)
        if not is_part_timer:
            off_cnt = int(cutoff_offs_map.get(eid, 0))
            if off_cnt < target_offs:
                offs_alerts.append({
                    'emp_id': eid,
                    'emp_name': emp['Display_Name'],
                    'off_count': off_cnt,
                    'target': target_offs,
                    'severity': 'danger',
                    'message': f"{emp['Display_Name']} has only {off_cnt} OFF day(s) in this cutoff (target: {target_offs}). Risk of burnout / DOLE rest-day violation."
                })
            elif off_cnt > target_offs:
                offs_alerts.append({
                    'emp_id': eid,
                    'emp_name': emp['Display_Name'],
                    'off_count': off_cnt,
                    'target': target_offs,
                    'severity': 'warning',
                    'message': f"{emp['Display_Name']} has {off_cnt} OFF days in this cutoff (more than target {target_offs})."
                })

        # 2. Check Clopenings (including Sunday prev week -> Monday current week!)
        prev_end_dt = None
        prev_label = ''
        prev_code = prev_sun_sched.get(eid)
        if prev_code and prev_code in templates_map and not int(templates_map[prev_code].get('Is_Off') or 0):
            ps_date = (week_dates[0] - timedelta(days=1)).strftime('%Y-%m-%d')
            p_in = _combine_dt(ps_date, templates_map[prev_code]['Start_Time'])
            p_out = _combine_dt(ps_date, templates_map[prev_code]['End_Time'], next_day_if_before=p_in)
            if p_out:
                prev_end_dt = p_out
                prev_label = f"{(week_dates[0] - timedelta(days=1)).strftime('%a')} ({prev_code})"

        for d_obj in week_dates:
            d_iso = d_obj.strftime('%Y-%m-%d')
            code = (sched_grid.get(eid) or {}).get(d_iso, 'OFF')
            tmpl = templates_map.get(code)
            if not tmpl or int(tmpl.get('Is_Off') or 0) or not tmpl.get('Start_Time'):
                prev_end_dt = None
                prev_label = ''
                continue

            cur_in = _combine_dt(d_iso, tmpl['Start_Time'])
            cur_out = _combine_dt(d_iso, tmpl['End_Time'], next_day_if_before=cur_in)
            if prev_end_dt and cur_in:
                gap_hrs = round((cur_in - prev_end_dt).total_seconds() / 3600.0, 1)
                if gap_hrs < min_gap_hrs:
                    clopening_cells.add((eid, d_iso))
                    clopening_alerts.append({
                        'emp_id': eid,
                        'emp_name': emp['Display_Name'],
                        'date': d_iso,
                        'day_label': d_obj.strftime('%a %b %d'),
                        'gap_hours': gap_hrs,
                        'message': f"CLOPENING: {emp['Display_Name']} goes from {prev_label} to {d_obj.strftime('%a')} ({code}) with only {gap_hrs:g}h rest (min {min_gap_hrs:g}h)."
                    })
            prev_end_dt = cur_out
            prev_label = f"{d_obj.strftime('%a')} ({code})"

    # 3. Check Station Headcount Coverage per active shift per day
    active_work_templates = [t for t in templates_map.values() if not int(t.get('Is_Off') or 0)]
    for d_obj in week_dates:
        d_iso = d_obj.strftime('%Y-%m-%d')
        for t in active_work_templates:
            sc = t['Shift_Code']
            counts = {'Barista': 0, 'Kitchen': 0, 'FOH / Cashier': 0, 'Shift Lead': 0}
            for emp in employees:
                if (sched_grid.get(emp['Emp_ID']) or {}).get(d_iso) == sc:
                    st = _clean(emp.get('Station'), 'Barista')
                    if st in counts:
                        counts[st] += 1
            checks = [
                ('Barista', int(t.get('Req_Barista') or 0)),
                ('Kitchen', int(t.get('Req_Kitchen') or 0)),
                ('FOH / Cashier', int(t.get('Req_FOH') or 0)),
                ('Shift Lead', int(t.get('Req_Lead') or 0)),
            ]
            for st_name, req_n in checks:
                if req_n > 0 and counts[st_name] < req_n:
                    coverage_alerts.append({
                        'date': d_iso,
                        'day_label': d_obj.strftime('%a %b %d'),
                        'shift_code': sc,
                        'station': st_name,
                        'have': counts[st_name],
                        'need': req_n,
                    })

    return clopening_cells, clopening_alerts, offs_alerts, coverage_alerts


def generate_fair_weekly_schedule(employees, week_dates, templates_list, prev_week_counts, prev_sun_sched, settings):
    """
    Fair-Rotation Weekly Auto-Scheduler:
      1. Gives every full-time employee exactly 1 OFF day this week (= 2 per semi-monthly cutoff),
         staggered cleanly across Mon-Sun so the same station never loses everyone on one day.
      2. Rotates Opening / Mid / Closing fairly using previous week's Closing/Opening counts
         so nobody gets stuck on Closing every week.
      3. Enforces zero clopenings (>= min_rest_gap_hours) — including from Sunday of the previous week.
      4. Respects station headcount targets (Barista, Kitchen, FOH/Cashier, Shift Lead).
    """
    work_shifts = [t for t in templates_list if not int(t.get('Is_Off') or 0)]
    if not work_shifts:
        return {}
    work_shifts.sort(key=lambda x: (_parse_time_to_24h(x.get('Start_Time')) or '00:00'))
    templates_map = {t['Shift_Code']: t for t in templates_list}
    min_gap_hrs = max(4.0, _f(settings.get('min_rest_gap_hours'), 10.0))

    # Group employees by station to stagger rest days evenly within each station
    by_station = {}
    for emp in employees:
        by_station.setdefault(_clean(emp.get('Station'), 'Barista'), []).append(emp)

    # Rotate rest-day offset week-by-week using ISO week number so rest days are fair across weeks
    wk_num = week_dates[0].isocalendar()[1]
    off_day_idx = {}
    for st_name, st_emps in by_station.items():
        # Prefer weekdays Mon-Fri for rest days when possible, expanding to Sat-Sun if >5 staff in a station
        preferred_days = [0, 1, 2, 3, 4, 5, 6]
        for idx, emp in enumerate(st_emps):
            is_pt = (_clean(emp.get('Employment_Type'), '').lower() == 'part-timer')
            if is_pt:
                # Part-timers default to 3 days off (work 4 days: Thu-Sun peak or rotated)
                off_day_idx[emp['Emp_ID']] = {(idx + wk_num) % 7, (idx + wk_num + 1) % 7, (idx + wk_num + 2) % 7}
            else:
                off_day_idx[emp['Emp_ID']] = {preferred_days[(idx + wk_num) % 7]}

    # Assign each employee a primary weekly shift track that rotates cleanly from last week's most frequent shift
    shift_codes = [t['Shift_Code'] for t in work_shifts]
    n_shifts = len(shift_codes)
    assigned_grid = {emp['Emp_ID']: {} for emp in employees}
    week_shift_counts = {emp['Emp_ID']: {sc: 0 for sc in shift_codes} for emp in employees}

    def _is_safe_after(prev_end_dt, d_iso, cand_code):
        if not prev_end_dt:
            return True
        t = templates_map.get(cand_code)
        if not t or not t.get('Start_Time'):
            return True
        cand_in = _combine_dt(d_iso, t['Start_Time'])
        if not cand_in:
            return True
        return ((cand_in - prev_end_dt).total_seconds() / 3600.0) >= min_gap_hrs

    # Track last shift end datetime for each employee (seeded from previous Sunday!)
    last_end = {}
    prev_sun_iso = (week_dates[0] - timedelta(days=1)).strftime('%Y-%m-%d')
    for emp in employees:
        eid = emp['Emp_ID']
        p_code = prev_sun_sched.get(eid)
        if p_code and p_code in templates_map and not int(templates_map[p_code].get('Is_Off') or 0):
            p_in = _combine_dt(prev_sun_iso, templates_map[p_code]['Start_Time'])
            last_end[eid] = _combine_dt(prev_sun_iso, templates_map[p_code]['End_Time'], next_day_if_before=p_in)
        else:
            last_end[eid] = None

    # Day-by-day fair assignment prioritizing station requirements & zero clopenings
    for day_i, d_obj in enumerate(week_dates):
        d_iso = d_obj.strftime('%Y-%m-%d')
        available = []
        for emp in employees:
            eid = emp['Emp_ID']
            if day_i in off_day_idx.get(eid, set()):
                assigned_grid[eid][d_iso] = 'OFF'
                last_end[eid] = None
            else:
                available.append(emp)

        # Remaining demand per (shift_code, station)
        demand = {}
        for t in work_shifts:
            sc = t['Shift_Code']
            demand[sc] = {
                'Barista': int(t.get('Req_Barista') or 0),
                'Kitchen': int(t.get('Req_Kitchen') or 0),
                'FOH / Cashier': int(t.get('Req_FOH') or 0),
                'Shift Lead': int(t.get('Req_Lead') or 0),
            }

        # Sort available employees: most constrained (latest previous end time) first so they get safe shifts
        available.sort(key=lambda e: (0 if last_end.get(e['Emp_ID']) else 1, -(last_end[e['Emp_ID']].timestamp()) if last_end.get(e['Emp_ID']) else 0, e['Emp_ID']))

        for emp in available:
            eid = emp['Emp_ID']
            st_name = _clean(emp.get('Station'), 'Barista')
            prev_c = prev_week_counts.get(eid, {})

            # Score each candidate shift:
            # 1) Must avoid clopening if any safe shift exists
            # 2) Prefer shifts where this employee's station still has unmet headcount demand
            # 3) Rotate fairly: penalize shifts the employee worked heavily last week or already worked many times this week
            best_code = shift_codes[0]
            best_score = (999, 999, 999)
            for sc_idx, sc in enumerate(shift_codes):
                safe = _is_safe_after(last_end.get(eid), d_iso, sc)
                clopen_pen = 0 if safe else 100
                need_left = demand.get(sc, {}).get(st_name, 0)
                demand_pen = 0 if need_left > 0 else 10
                fair_score = (week_shift_counts[eid][sc] * 3) + prev_c.get(sc, 0) + ((sc_idx + wk_num + hash(eid)) % n_shifts) * 0.1
                score = (clopen_pen, demand_pen, fair_score)
                if score < best_score:
                    best_score = score
                    best_code = sc

            assigned_grid[eid][d_iso] = best_code
            week_shift_counts[eid][best_code] += 1
            if st_name in demand.get(best_code, {}) and demand[best_code][st_name] > 0:
                demand[best_code][st_name] -= 1

            t_chosen = templates_map[best_code]
            c_in = _combine_dt(d_iso, t_chosen['Start_Time'])
            last_end[eid] = _combine_dt(d_iso, t_chosen['End_Time'], next_day_if_before=c_in)

    return assigned_grid


# ==============================================================================
# MAIN STAFF & HR ROUTE (SUB-TABS: ROSTER, SCHEDULER, DTR & HOLIDAYS)
# ==============================================================================
@staff_hr_bp.route('/portal/<username>/staff', methods=['GET', 'POST'])
def staff_hr_home(username):
    guard = _guard_hr_access(username)
    if guard:
        return guard
    username = username.lower().strip()

    active_tab = _clean(request.form.get('return_tab') or request.args.get('tab'), 'roster').lower()
    if active_tab not in ('roster', 'schedule', 'dtr', 'holidays'):
        active_tab = 'roster'

    conn = _get_conn(username)
    ensure_hr_tables(conn)

    today = date.today()
    today_iso = today.strftime('%Y-%m-%d')
    actor = _clean(session.get('staff_username'), username)

    # Determine selected week (Monday-start) & DTR cutoff reference date
    week_param = _clean(request.form.get('return_week') or request.args.get('week'), '')
    wk_ref = _parse_iso_date(week_param) or today
    week_monday = wk_ref - timedelta(days=wk_ref.weekday())
    week_iso = week_monday.strftime('%Y-%m-%d')

    dtr_ref_param = _clean(request.form.get('return_cutoff_ref') or request.args.get('cutoff_ref'), '')
    dtr_ref_dt = _parse_iso_date(dtr_ref_param) or today
    dtr_ref_iso = dtr_ref_dt.strftime('%Y-%m-%d')

    if request.method == 'POST':
        action = _clean(request.form.get('action_type'), '')
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        extra_nav = {'week': week_iso, 'cutoff_ref': dtr_ref_iso}

        try:
            cur = conn.cursor()
            settings = load_hr_settings(cur)

            # ------------------------------------------------------------------
            # 1. STORE HR SETTINGS (CUTOFFS, RATES, CLOPENING, STATUTORY CAPS)
            # ------------------------------------------------------------------
            if action == 'save_hr_settings':
                for k, default_v in DEFAULT_HR_SETTINGS.items():
                    if k in request.form:
                        raw_v = request.form.get(k)
                        val_clean = str(_i(raw_v, default_v)) if isinstance(default_v, int) else (str(_f(raw_v, default_v)) if isinstance(default_v, float) else _clean(raw_v, default_v))
                        cur.execute("INSERT OR REPLACE INTO HR_Settings (Setting_Key, Setting_Value) VALUES (?, ?)", (k, val_clean))
                cur.execute(
                    "INSERT OR REPLACE INTO HR_Settings (Setting_Key, Setting_Value) VALUES ('enforce_day_before_rule', ?)",
                    ('1' if request.form.get('enforce_day_before_rule') == 'yes' else '0',)
                )
                conn.commit()
                return _hr_redir(username, tab=active_tab, msg='Saved HR Cutoff, Scheduling, Payroll & 2026 PH Statutory Settings.', extra=extra_nav)

            # ------------------------------------------------------------------
            # 2. ROSTER CRUD (ADD / EDIT / TERMINATE / REACTIVATE STAFF)
            # ------------------------------------------------------------------
            elif action in ('add_employee', 'edit_employee'):
                emp_id = _clean(request.form.get('emp_id'), '')
                full_name = _clean(request.form.get('full_name'), '')
                display_name = _clean(request.form.get('display_name'), '') or (full_name.split()[0] if full_name else '')
                utak_name = _clean(request.form.get('utak_name'), '') or display_name
                station = _clean(request.form.get('station'), 'Barista') or 'Barista'
                position = _clean(request.form.get('position'), station) or station
                emp_type = _clean(request.form.get('employment_type'), 'Regular')
                if emp_type not in EMPLOYMENT_TYPES:
                    emp_type = 'Regular'
                pay_basis = _clean(request.form.get('pay_basis'), 'Daily')
                if pay_basis not in PAY_BASES:
                    pay_basis = 'Daily'
                base_rate = round(max(0.0, _f(request.form.get('base_rate'), 0.0)), 2)
                allowance = round(max(0.0, _f(request.form.get('allowance_per_cutoff'), 0.0)), 2)
                stat_mode = _clean(request.form.get('statutory_mode'), 'AUTO' if emp_type == 'Regular' else 'EXEMPT').upper()
                if stat_mode not in ('AUTO', 'CUSTOM', 'EXEMPT'):
                    stat_mode = 'AUTO'
                stat_cutoff = _clean(request.form.get('statutory_cutoff'), 'SPLIT').upper()
                if stat_cutoff not in ('SPLIT', 'FIRST', 'SECOND'):
                    stat_cutoff = 'SPLIT'
                c_sss = round(max(0.0, _f(request.form.get('custom_sss'), 0.0)), 2)
                c_ph = round(max(0.0, _f(request.form.get('custom_philhealth'), 0.0)), 2)
                c_hdmf = round(max(0.0, _f(request.form.get('custom_pagibig'), 0.0)), 2)
                hire_date = _clean(request.form.get('hire_date'), '')
                health_exp = _clean(request.form.get('health_cert_expiry'), '')
                sss_no = _clean(request.form.get('sss_no'), '')
                ph_no = _clean(request.form.get('philhealth_no'), '')
                hdmf_no = _clean(request.form.get('pagibig_no'), '')
                tin_no = _clean(request.form.get('tin_no'), '')
                contact = _clean(request.form.get('contact_no'), '')
                notes = _clean(request.form.get('notes'), '')

                if not full_name:
                    return _hr_redir(username, tab='roster', error='Employee Full Name is required.', extra=extra_nav)

                if action == 'add_employee':
                    emp_id = _next_seq_id(cur, 'HR_Employees', 'Emp_ID', 'EMP-', pad=3)
                    cur.execute("""
                        INSERT INTO HR_Employees (
                            Emp_ID, Full_Name, Display_Name, Utak_Name, Station, Position, Employment_Type,
                            Pay_Basis, Base_Rate, Allowance_Per_Cutoff, Statutory_Mode, Statutory_Cutoff,
                            Custom_SSS, Custom_PhilHealth, Custom_PagIBIG, Hire_Date, Health_Cert_Expiry,
                            SSS_No, PhilHealth_No, PagIBIG_No, TIN_No, Contact_No, Status, Termination_Date,
                            Notes, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Active', '', ?, ?, ?)
                    """, (
                        emp_id, full_name, display_name, utak_name, station, position, emp_type,
                        pay_basis, base_rate, allowance, stat_mode, stat_cutoff,
                        c_sss, c_ph, c_hdmf, hire_date, health_exp,
                        sss_no, ph_no, hdmf_no, tin_no, contact, notes, now_str, now_str
                    ))
                    if utak_name:
                        cur.execute(
                            "INSERT OR REPLACE INTO HR_Utak_Mappings (Utak_Name, Emp_ID, Ignore_Flag, Updated_At) VALUES (?, ?, 0, ?)",
                            (utak_name, emp_id, now_str)
                        )
                    conn.commit()
                    return _hr_redir(username, tab='roster', msg=f"Added employee '{full_name}' ({emp_id}).", extra=extra_nav)
                else:
                    cur.execute("""
                        UPDATE HR_Employees
                        SET Full_Name=?, Display_Name=?, Utak_Name=?, Station=?, Position=?, Employment_Type=?,
                            Pay_Basis=?, Base_Rate=?, Allowance_Per_Cutoff=?, Statutory_Mode=?, Statutory_Cutoff=?,
                            Custom_SSS=?, Custom_PhilHealth=?, Custom_PagIBIG=?, Hire_Date=?, Health_Cert_Expiry=?,
                            SSS_No=?, PhilHealth_No=?, PagIBIG_No=?, TIN_No=?, Contact_No=?, Notes=?, Updated_At=?
                        WHERE Emp_ID=?
                    """, (
                        full_name, display_name, utak_name, station, position, emp_type,
                        pay_basis, base_rate, allowance, stat_mode, stat_cutoff,
                        c_sss, c_ph, c_hdmf, hire_date, health_exp,
                        sss_no, ph_no, hdmf_no, tin_no, contact, notes, now_str, emp_id
                    ))
                    if utak_name:
                        cur.execute(
                            "INSERT OR REPLACE INTO HR_Utak_Mappings (Utak_Name, Emp_ID, Ignore_Flag, Updated_At) VALUES (?, ?, 0, ?)",
                            (utak_name, emp_id, now_str)
                        )
                    conn.commit()
                    return _hr_redir(username, tab='roster', msg=f"Updated employee profile '{full_name}' ({emp_id}).", extra=extra_nav)

            elif action == 'set_employee_status':
                emp_id = _clean(request.form.get('emp_id'), '')
                new_status = _clean(request.form.get('new_status'), 'Active')
                if new_status not in ('Active', 'Inactive', 'Terminated'):
                    new_status = 'Active'
                term_date = today_iso if new_status == 'Terminated' else ''
                cur.execute(
                    "UPDATE HR_Employees SET Status = ?, Termination_Date = ?, Updated_At = ? WHERE Emp_ID = ?",
                    (new_status, term_date, now_str, emp_id)
                )
                conn.commit()
                return _hr_redir(username, tab='roster', msg=f"Updated {emp_id} status to {new_status}.", alert_type=('warning' if new_status != 'Active' else 'success'), extra=extra_nav)

            elif action == 'delete_employee':
                emp_id = _clean(request.form.get('emp_id'), '')
                cur.execute("DELETE FROM HR_Schedules WHERE Emp_ID = ?", (emp_id,))
                cur.execute("DELETE FROM HR_Attendance_DTR WHERE Emp_ID = ?", (emp_id,))
                cur.execute("DELETE FROM HR_Utak_Mappings WHERE Emp_ID = ?", (emp_id,))
                cur.execute("DELETE FROM HR_Employees WHERE Emp_ID = ?", (emp_id,))
                conn.commit()
                return _hr_redir(username, tab='roster', msg=f"Removed employee {emp_id} and linked records.", alert_type='warning', extra=extra_nav)

            # ------------------------------------------------------------------
            # 3. SHIFT TEMPLATES & WEEKLY SCHEDULE SAVE / AUTO-GENERATE
            # ------------------------------------------------------------------
            elif action == 'save_shift_template':
                raw_code = _clean(request.form.get('shift_code'), '').upper()
                code = "".join(c for c in raw_code if c.isalnum() or c == '_')[:10]
                sname = _clean(request.form.get('shift_name'), '')
                st_t = _parse_time_to_24h(request.form.get('start_time'))
                en_t = _parse_time_to_24h(request.form.get('end_time'))
                brk = max(0, _i(request.form.get('break_mins'), 60))
                color = _clean(request.form.get('color_hex'), '#3b82f6') or '#3b82f6'
                r_bar = max(0, _i(request.form.get('req_barista'), 1))
                r_kit = max(0, _i(request.form.get('req_kitchen'), 1))
                r_foh = max(0, _i(request.form.get('req_foh'), 0))
                r_lead = max(0, _i(request.form.get('req_lead'), 0))
                if not code or not sname:
                    return _hr_redir(username, tab='schedule', error='Shift Code and Shift Name are required.', extra=extra_nav)
                is_off = 1 if code == 'OFF' else 0
                cur.execute("""
                    INSERT INTO HR_Shift_Templates (
                        Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                        Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 10)
                    ON CONFLICT(Shift_Code) DO UPDATE SET
                        Shift_Name=excluded.Shift_Name, Start_Time=excluded.Start_Time, End_Time=excluded.End_Time,
                        Break_Mins=excluded.Break_Mins, Color_Hex=excluded.Color_Hex,
                        Req_Barista=excluded.Req_Barista, Req_Kitchen=excluded.Req_Kitchen,
                        Req_FOH=excluded.Req_FOH, Req_Lead=excluded.Req_Lead
                """, (code, sname, st_t, en_t, brk, color, r_bar, r_kit, r_foh, r_lead, is_off))
                conn.commit()
                return _hr_redir(username, tab='schedule', msg=f"Saved shift template '{code} — {sname}'.", extra=extra_nav)

            elif action == 'save_week_schedule':
                cur.execute("SELECT Emp_ID FROM HR_Employees WHERE Status = 'Active'")
                active_eids = [r['Emp_ID'] for r in cur.fetchall()]
                week_dates = [week_monday + timedelta(days=i) for i in range(7)]
                saved_cells = 0
                for eid in active_eids:
                    for d_obj in week_dates:
                        d_iso = d_obj.strftime('%Y-%m-%d')
                        field = f"sched_{eid}_{d_iso}"
                        if field in request.form:
                            sc = _clean(request.form.get(field), 'OFF').upper()
                            cur.execute("""
                                INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code)
                                VALUES (?, ?, ?)
                                ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code = excluded.Shift_Code
                            """, (eid, d_iso, sc))
                            saved_cells += 1
                conn.commit()
                return _hr_redir(username, tab='schedule', msg=f"Saved weekly schedule ({saved_cells} shift cells updated).", extra=extra_nav)

            elif action == 'auto_generate_week':
                cur.execute("SELECT * FROM HR_Employees WHERE Status = 'Active' ORDER BY Station ASC, Display_Name ASC")
                active_emps = [dict(r) for r in cur.fetchall()]
                cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Sort_Order ASC, Shift_Code ASC")
                tmpls = [dict(r) for r in cur.fetchall()]

                week_dates = [week_monday + timedelta(days=i) for i in range(7)]
                prev_mon = week_monday - timedelta(days=7)
                prev_sun = week_monday - timedelta(days=1)

                # Gather previous week counts & previous Sunday shift for fair rotation + clopening safety
                cur.execute(
                    "SELECT Emp_ID, Work_Date, Shift_Code FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
                    (prev_mon.strftime('%Y-%m-%d'), prev_sun.strftime('%Y-%m-%d'))
                )
                prev_counts = {}
                prev_sun_sched = {}
                prev_sun_iso = prev_sun.strftime('%Y-%m-%d')
                for r in cur.fetchall():
                    eid, wd, sc = r['Emp_ID'], r['Work_Date'], r['Shift_Code']
                    prev_counts.setdefault(eid, {})
                    prev_counts[eid][sc] = prev_counts[eid].get(sc, 0) + 1
                    if wd == prev_sun_iso:
                        prev_sun_sched[eid] = sc

                generated = generate_fair_weekly_schedule(active_emps, week_dates, tmpls, prev_counts, prev_sun_sched, settings)
                for eid, day_map in generated.items():
                    for d_iso, sc in day_map.items():
                        cur.execute("""
                            INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code)
                            VALUES (?, ?, ?)
                            ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code = excluded.Shift_Code
                        """, (eid, d_iso, sc))
                conn.commit()
                return _hr_redir(
                    username, tab='schedule',
                    msg=f"Auto-generated fair schedule for week of {week_monday.strftime('%b %d, %Y')} (rotated shifts, zero clopenings, balanced rest days).",
                    extra=extra_nav
                )

            # ------------------------------------------------------------------
            # 4. DTR: MANUAL ENTRY, PRE-FILL FROM SCHEDULE & UTAK CSV IMPORT
            # ------------------------------------------------------------------
            elif action == 'save_dtr_entry':
                emp_id = _clean(request.form.get('emp_id'), '')
                w_date = _clean(request.form.get('work_date'), today_iso)
                status = _clean(request.form.get('status'), 'Present')
                t_in = _clean(request.form.get('time_in'), '')
                out_d = _clean(request.form.get('out_date'), w_date)
                t_out = _clean(request.form.get('time_out'), '')
                brk = max(0, _i(request.form.get('break_mins'), 60))
                notes = _clean(request.form.get('notes'), '')

                if not emp_id or not _parse_iso_date(w_date):
                    return _hr_redir(username, tab='dtr', error='Employee and valid Work Date are required.', extra=extra_nav)

                # Look up scheduled shift for accurate Late / Undertime / OT calculation
                cur.execute("""
                    SELECT t.* FROM HR_Schedules s
                    JOIN HR_Shift_Templates t ON t.Shift_Code = s.Shift_Code
                    WHERE s.Emp_ID = ? AND s.Work_Date = ?
                """, (emp_id, w_date))
                srow = cur.fetchone()
                sched_shift = dict(srow) if srow else None

                if status == 'Present':
                    m = calculate_dtr_metrics(w_date, t_in, out_d, t_out, brk, sched_shift, settings)
                    cur.execute("""
                        INSERT INTO HR_Attendance_DTR (
                            Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                            Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                            Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'MANUAL', '', ?, ?, ?)
                        ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET
                            Time_In=excluded.Time_In, Out_Date=excluded.Out_Date, Time_Out=excluded.Time_Out,
                            Break_Mins=excluded.Break_Mins, Worked_Mins=excluded.Worked_Mins,
                            Late_Mins=excluded.Late_Mins, Undertime_Mins=excluded.Undertime_Mins,
                            OT_Mins=excluded.OT_Mins, NSD_Mins=excluded.NSD_Mins,
                            Status=excluded.Status, Source='MANUAL', Flag_Note='', Notes=excluded.Notes,
                            Updated_By=excluded.Updated_By, Updated_At=excluded.Updated_At
                    """, (
                        emp_id, w_date, m['time_in'], m['out_date'], m['time_out'], m['break_mins'],
                        m['worked_mins'], m['late_mins'], m['undertime_mins'], m['ot_mins'], m['nsd_mins'],
                        m['status'], notes, actor, now_str
                    ))
                else:
                    cur.execute("""
                        INSERT INTO HR_Attendance_DTR (
                            Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                            Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                            Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                        ) VALUES (?, ?, '', ?, '', 0, 0, 0, 0, 0, 0, ?, 'MANUAL', '', ?, ?, ?)
                        ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET
                            Time_In='', Out_Date=excluded.Out_Date, Time_Out='', Break_Mins=0,
                            Worked_Mins=0, Late_Mins=0, Undertime_Mins=0, OT_Mins=0, NSD_Mins=0,
                            Status=excluded.Status, Source='MANUAL', Flag_Note='', Notes=excluded.Notes,
                            Updated_By=excluded.Updated_By, Updated_At=excluded.Updated_At
                    """, (emp_id, w_date, w_date, status, notes, actor, now_str))

                conn.commit()
                return _hr_redir(username, tab='dtr', msg=f"Saved attendance record for {emp_id} on {w_date}.", extra=extra_nav)

            elif action == 'delete_dtr_entry':
                dtr_id = _i(request.form.get('dtr_id'), 0)
                cur.execute("DELETE FROM HR_Attendance_DTR WHERE DTR_ID = ?", (dtr_id,))
                conn.commit()
                return _hr_redir(username, tab='dtr', msg='Removed DTR record.', alert_type='warning', extra=extra_nav)

            elif action == 'prefill_dtr_from_schedule':
                c_start, c_end, c_lbl, _ = get_cutoff_bounds(dtr_ref_dt, settings)
                cur.execute("""
                    SELECT s.Emp_ID, s.Work_Date, s.Shift_Code, t.Start_Time, t.End_Time, t.Break_Mins, t.Is_Off
                    FROM HR_Schedules s
                    JOIN HR_Employees e ON e.Emp_ID = s.Emp_ID AND e.Status = 'Active'
                    JOIN HR_Shift_Templates t ON t.Shift_Code = s.Shift_Code
                    WHERE s.Work_Date >= ? AND s.Work_Date <= ?
                """, (c_start.strftime('%Y-%m-%d'), c_end.strftime('%Y-%m-%d')))
                rows = [dict(r) for r in cur.fetchall()]
                inserted = 0
                for r in rows:
                    cur.execute("SELECT 1 FROM HR_Attendance_DTR WHERE Emp_ID = ? AND Work_Date = ?", (r['Emp_ID'], r['Work_Date']))
                    if cur.fetchone():
                        continue
                    if int(r['Is_Off'] or 0):
                        cur.execute("""
                            INSERT INTO HR_Attendance_DTR (
                                Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                                Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                                Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                            ) VALUES (?, ?, '', ?, '', 0, 0, 0, 0, 0, 0, 'Rest Day', 'SCHEDULE', '', 'Pre-filled from schedule', ?, ?)
                        """, (r['Emp_ID'], r['Work_Date'], r['Work_Date'], actor, now_str))
                    else:
                        m = calculate_dtr_metrics(r['Work_Date'], r['Start_Time'], '', r['End_Time'], r['Break_Mins'], r, settings)
                        cur.execute("""
                            INSERT INTO HR_Attendance_DTR (
                                Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                                Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                                Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Present', 'SCHEDULE', '', 'Pre-filled from schedule', ?, ?)
                        """, (
                            r['Emp_ID'], r['Work_Date'], m['time_in'], m['out_date'], m['time_out'], m['break_mins'],
                            m['worked_mins'], m['late_mins'], m['undertime_mins'], m['ot_mins'], m['nsd_mins'],
                            actor, now_str
                        ))
                    inserted += 1
                conn.commit()
                return _hr_redir(
                    username, tab='dtr',
                    msg=f"Pre-filled {inserted} DTR row(s) from Schedule for {c_lbl}. Edit any lates, absences, or OT exceptions below.",
                    extra=extra_nav
                )

            elif action == 'stage_utak_csv':
                up_file = request.files.get('utak_csv')
                if not up_file or not up_file.filename:
                    return _hr_redir(username, tab='dtr', error='Select a UTAK Staff Details .csv file to upload.', extra=extra_nav)
                raw_bytes = up_file.stream.read()
                try:
                    parsed = parse_utak_staff_csv(raw_bytes)
                except Exception as exc:
                    return _hr_redir(username, tab='dtr', error=f"UTAK CSV Parse Error: {str(exc)}", extra=extra_nav)

                if parsed['total_shifts'] == 0:
                    return _hr_redir(username, tab='dtr', error='No valid shifts were detected in that CSV file.', extra=extra_nav)

                token = uuid.uuid4().hex[:12]
                # Keep only latest 5 staged imports in memory
                if len(_UTAK_IMPORT_STAGING) > 10:
                    _UTAK_IMPORT_STAGING.clear()
                _UTAK_IMPORT_STAGING[(username, token)] = parsed
                extra_nav['utak_token'] = token
                if parsed['max_date']:
                    extra_nav['cutoff_ref'] = parsed['max_date']
                return _hr_redir(
                    username, tab='dtr',
                    msg=f"Parsed {parsed['total_shifts']} shifts across {len(parsed['unique_names'])} UTAK staff ({parsed['min_date']} to {parsed['max_date']}). Review mappings & flagged rows below, then click Confirm Import.",
                    extra=extra_nav
                )

            elif action == 'commit_utak_csv':
                token = _clean(request.form.get('utak_token'), '')
                staged = _UTAK_IMPORT_STAGING.get((username, token))
                if not staged:
                    return _hr_redir(username, tab='dtr', error='Import session expired. Please re-upload the UTAK CSV.', extra=extra_nav)

                cap_glitched = (request.form.get('cap_glitched_breaks') == 'yes')
                cap_mins = max(0, _i(request.form.get('cap_break_mins'), 60))
                default_station = _clean(request.form.get('default_new_station'), 'Barista')
                default_rate = round(max(0.0, _f(request.form.get('default_new_rate'), 600.0)), 2)

                # 1. Resolve Staff Name Mappings (Map Existing | Auto-Create | Ignore)
                resolved_emp = {}
                created_emps = 0
                ignored_names = set()

                for u_name in staged['unique_names']:
                    choice = _clean(request.form.get(f"map_staff::{u_name}"), 'CREATE')
                    if choice == 'IGNORE':
                        ignored_names.add(u_name)
                        cur.execute(
                            "INSERT OR REPLACE INTO HR_Utak_Mappings (Utak_Name, Emp_ID, Ignore_Flag, Updated_At) VALUES (?, '', 1, ?)",
                            (u_name, now_str)
                        )
                    elif choice == 'CREATE':
                        new_eid = _next_seq_id(cur, 'HR_Employees', 'Emp_ID', 'EMP-', pad=3)
                        cur.execute("""
                            INSERT INTO HR_Employees (
                                Emp_ID, Full_Name, Display_Name, Utak_Name, Station, Position, Employment_Type,
                                Pay_Basis, Base_Rate, Allowance_Per_Cutoff, Statutory_Mode, Statutory_Cutoff,
                                Custom_SSS, Custom_PhilHealth, Custom_PagIBIG, Hire_Date, Health_Cert_Expiry,
                                Status, Notes, Created_At, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, 'Probationary', 'Daily', ?, 0.0, 'EXEMPT', 'SPLIT', 0, 0, 0, '', '', 'Active', 'Auto-created from UTAK CSV import', ?, ?)
                        """, (new_eid, u_name, u_name, u_name, default_station, default_station, default_rate, now_str, now_str))
                        cur.execute(
                            "INSERT OR REPLACE INTO HR_Utak_Mappings (Utak_Name, Emp_ID, Ignore_Flag, Updated_At) VALUES (?, ?, 0, ?)",
                            (u_name, new_eid, now_str)
                        )
                        resolved_emp[u_name] = new_eid
                        created_emps += 1
                    else:
                        resolved_emp[u_name] = choice
                        cur.execute(
                            "INSERT OR REPLACE INTO HR_Utak_Mappings (Utak_Name, Emp_ID, Ignore_Flag, Updated_At) VALUES (?, ?, 0, ?)",
                            (u_name, choice, now_str)
                        )

                # Load schedules lookup for Late/Undertime/OT matching
                cur.execute("""
                    SELECT s.Emp_ID, s.Work_Date, t.Start_Time, t.End_Time, t.Break_Mins, t.Is_Off
                    FROM HR_Schedules s
                    JOIN HR_Shift_Templates t ON t.Shift_Code = s.Shift_Code
                """)
                sched_lookup = {(r['Emp_ID'], r['Work_Date']): dict(r) for r in cur.fetchall()}

                imported_cnt = 0
                fixed_breaks_cnt = 0
                incomplete_cnt = 0

                for sh in staged['shifts']:
                    u_name = sh['utak_name']
                    if u_name in ignored_names or u_name not in resolved_emp:
                        continue
                    eid = resolved_emp[u_name]
                    r_idx = sh['row_idx']
                    w_date = sh['work_date']
                    t_in = sh['time_in']
                    out_d = sh['out_date'] or w_date
                    t_out = sh['time_out']
                    brk_mins = sh['break_mins']
                    flags = []

                    # Check if manager manually supplied a missing clock-out or custom break in the preview queue
                    fix_out = _parse_time_to_24h(request.form.get(f"fix_out::{r_idx}"))
                    if fix_out:
                        t_out = fix_out
                        out_d = ''  # auto-resolve overnight via _combine_dt
                        flags.append('Manual Out Fix')

                    fix_brk_raw = request.form.get(f"fix_brk::{r_idx}")
                    if fix_brk_raw is not None and str(fix_brk_raw).strip() != '':
                        brk_mins = max(0, _i(fix_brk_raw, brk_mins))
                        flags.append(f'Break Edited ({brk_mins}m)')
                    elif sh['glitched_break'] and cap_glitched:
                        flags.append(f'Glitched Break {brk_mins}m -> Capped {cap_mins}m')
                        brk_mins = cap_mins
                        fixed_breaks_cnt += 1
                    elif sh['glitched_break']:
                        flags.append(f'Long Break ({brk_mins}m)')

                    sched_shift = sched_lookup.get((eid, w_date))
                    m = calculate_dtr_metrics(w_date, t_in, out_d, t_out, brk_mins, sched_shift, settings)
                    if m['status'] == 'Incomplete':
                        incomplete_cnt += 1
                        flags.append('Missing Clock-Out')

                    cur.execute("""
                        INSERT INTO HR_Attendance_DTR (
                            Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                            Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                            Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'UTAK_CSV', ?, '', ?, ?)
                        ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET
                            Time_In=excluded.Time_In, Out_Date=excluded.Out_Date, Time_Out=excluded.Time_Out,
                            Break_Mins=excluded.Break_Mins, Worked_Mins=excluded.Worked_Mins,
                            Late_Mins=excluded.Late_Mins, Undertime_Mins=excluded.Undertime_Mins,
                            OT_Mins=excluded.OT_Mins, NSD_Mins=excluded.NSD_Mins,
                            Status=excluded.Status, Source='UTAK_CSV', Flag_Note=excluded.Flag_Note,
                            Updated_By=excluded.Updated_By, Updated_At=excluded.Updated_At
                    """, (
                        eid, w_date, m['time_in'], m['out_date'], m['time_out'], m['break_mins'],
                        m['worked_mins'], m['late_mins'], m['undertime_mins'], m['ot_mins'], m['nsd_mins'],
                        m['status'], ' | '.join(flags), actor, now_str
                    ))
                    imported_cnt += 1

                conn.commit()
                _UTAK_IMPORT_STAGING.pop((username, token), None)
                extra_nav['cutoff_ref'] = staged['max_date'] or dtr_ref_iso
                summary_parts = [f"Imported {imported_cnt} shift(s) from UTAK CSV"]
                if created_emps:
                    summary_parts.append(f"{created_emps} new staff added to Roster")
                if fixed_breaks_cnt:
                    summary_parts.append(f"{fixed_breaks_cnt} glitched break(s) capped to {cap_mins}m")
                if incomplete_cnt:
                    summary_parts.append(f"{incomplete_cnt} missing clock-out(s) flagged")
                return _hr_redir(username, tab='dtr', msg=' • '.join(summary_parts) + '.', extra=extra_nav)

            # ------------------------------------------------------------------
            # 5. HOLIDAYS CRUD (ADD LOCAL / PROCLAIMED HOLIDAY OR DELETE)
            # ------------------------------------------------------------------
            elif action == 'save_holiday':
                h_date = _clean(request.form.get('holiday_date'), '')
                h_name = _clean(request.form.get('holiday_name'), '')
                h_type = _clean(request.form.get('holiday_type'), 'REGULAR').upper()
                h_scope = _clean(request.form.get('scope'), 'LOCAL').upper()
                h_src = _clean(request.form.get('source_note'), 'Store / LGU Proclamation')
                if not _parse_iso_date(h_date) or not h_name:
                    return _hr_redir(username, tab='holidays', error='Valid Holiday Date and Name are required.', extra=extra_nav)
                if h_type not in ('REGULAR', 'SPECIAL_NON_WORKING', 'SPECIAL_WORKING'):
                    h_type = 'REGULAR'
                cur.execute("""
                    INSERT OR REPLACE INTO HR_Holidays (Holiday_Date, Holiday_Name, Holiday_Type, Scope, Source_Note)
                    VALUES (?, ?, ?, ?, ?)
                """, (h_date, h_name, h_type, h_scope, h_src))
                conn.commit()
                return _hr_redir(username, tab='holidays', msg=f"Saved holiday '{h_name}' ({h_date}).", extra=extra_nav)

            elif action == 'delete_holiday':
                h_date = _clean(request.form.get('holiday_date'), '')
                cur.execute("DELETE FROM HR_Holidays WHERE Holiday_Date = ?", (h_date,))
                conn.commit()
                return _hr_redir(username, tab='holidays', msg=f"Removed holiday on {h_date}.", alert_type='warning', extra=extra_nav)

            return _hr_redir(username, tab=active_tab, error=f"Unsupported HR action: {action}", extra=extra_nav)
        except Exception as exc:
            conn.rollback()
            return _hr_redir(username, tab=active_tab, error=f"HR Error: {str(exc)}", extra=extra_nav)
        finally:
            conn.close()

    # ==========================================================================
    # GET: ASSEMBLE ALL DATA FOR PHASE 1 TABS
    # ==========================================================================
    try:
        cur = conn.cursor()
        settings = load_hr_settings(cur)

        # 1. Roster + Compliance Alerts + 2026 PH Statutory Preview
        cur.execute("SELECT * FROM HR_Employees ORDER BY CASE Status WHEN 'Active' THEN 0 WHEN 'Inactive' THEN 1 ELSE 2 END, Station ASC, Display_Name ASC")
        all_employees = [dict(r) for r in cur.fetchall()]
        active_employees = [e for e in all_employees if e['Status'] == 'Active']
        emp_map = {e['Emp_ID']: e for e in all_employees}

        compliance_alerts = []
        for e in all_employees:
            stat_preview = compute_ph_statutory_monthly(e, settings)
            e['stat_preview'] = stat_preview
            e['probation_flag'] = ''
            e['health_flag'] = ''

            if e['Status'] == 'Active':
                # Probationary 3-month / 5-month regularization review alerts
                if e['Employment_Type'] == 'Probationary' and e.get('Hire_Date'):
                    hd = _parse_iso_date(e['Hire_Date'])
                    if hd:
                        days_in = (today - hd).days
                        if days_in >= 150:
                            e['probation_flag'] = '5-Mo Final Review'
                            compliance_alerts.append({
                                'severity': 'danger',
                                'badge': 'Regularization Due',
                                'title': f"{e['Full_Name']} — {days_in} days employed (Hired {e['Hire_Date']})",
                                'detail': 'Approaching 180-day DOLE auto-regularization. Complete 5th-month evaluation immediately.'
                            })
                        elif days_in >= 85:
                            e['probation_flag'] = '3-Mo Check-In'
                            compliance_alerts.append({
                                'severity': 'warning',
                                'badge': '3-Mo Review',
                                'title': f"{e['Full_Name']} — {days_in} days employed",
                                'detail': 'Mid-probationary performance check-in recommended.'
                            })

                # RA 10611 Health Certificate expiry alert (30 days window)
                if e.get('Health_Cert_Expiry'):
                    exp_d = _parse_iso_date(e['Health_Cert_Expiry'])
                    if exp_d:
                        days_left = (exp_d - today).days
                        if days_left < 0:
                            e['health_flag'] = 'EXPIRED'
                            compliance_alerts.append({
                                'severity': 'danger',
                                'badge': 'Health Cert Expired',
                                'title': f"{e['Full_Name']} — Expired {abs(days_left)} day(s) ago ({e['Health_Cert_Expiry']})",
                                'detail': 'Food handler must renew LGU Health Certificate (RA 10611).'
                            })
                        elif days_left <= 30:
                            e['health_flag'] = f'Due in {days_left}d'
                            compliance_alerts.append({
                                'severity': 'warning',
                                'badge': 'Health Cert Renew',
                                'title': f"{e['Full_Name']} — Expires in {days_left} day(s) ({e['Health_Cert_Expiry']})",
                                'detail': 'Schedule LGU Health Certificate renewal before expiry.'
                            })

        cur.execute("SELECT * FROM HR_Utak_Mappings ORDER BY Utak_Name ASC")
        utak_mappings = {r['Utak_Name']: dict(r) for r in cur.fetchall()}

        # 2. Shift Templates & Weekly Schedule Grid + Clopening / 2-Offs Analysis
        cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Sort_Order ASC, Shift_Code ASC")
        shift_templates = [dict(r) for r in cur.fetchall()]
        templates_map = {t['Shift_Code']: t for t in shift_templates}

        week_dates = [week_monday + timedelta(days=i) for i in range(7)]
        week_start_iso = week_dates[0].strftime('%Y-%m-%d')
        week_end_iso = week_dates[-1].strftime('%Y-%m-%d')
        prev_sun_iso = (week_dates[0] - timedelta(days=1)).strftime('%Y-%m-%d')

        sched_cutoff_start, sched_cutoff_end, sched_cutoff_lbl, sched_payout_lbl = get_cutoff_bounds(week_monday, settings)

        cur.execute(
            "SELECT Emp_ID, Work_Date, Shift_Code FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
            (min(prev_sun_iso, sched_cutoff_start.strftime('%Y-%m-%d')), max(week_end_iso, sched_cutoff_end.strftime('%Y-%m-%d')))
        )
        sched_grid = {}
        prev_sun_sched = {}
        cutoff_offs_map = {e['Emp_ID']: 0 for e in active_employees}
        sc_start_iso = sched_cutoff_start.strftime('%Y-%m-%d')
        sc_end_iso = sched_cutoff_end.strftime('%Y-%m-%d')

        for r in cur.fetchall():
            eid, wd, sc = r['Emp_ID'], r['Work_Date'], r['Shift_Code']
            if week_start_iso <= wd <= week_end_iso:
                sched_grid.setdefault(eid, {})[wd] = sc
            if wd == prev_sun_iso:
                prev_sun_sched[eid] = sc
            if sc_start_iso <= wd <= sc_end_iso:
                t_obj = templates_map.get(sc)
                if t_obj and int(t_obj.get('Is_Off') or 0):
                    if eid in cutoff_offs_map:
                        cutoff_offs_map[eid] += 1

        clopening_cells, clopening_alerts, offs_alerts, coverage_alerts = analyze_schedule_warnings(
            active_employees, week_dates, sched_grid, templates_map, cutoff_offs_map, prev_sun_sched, settings
        )

        # 3. Attendance (DTR) for Active Cutoff
        dtr_c_start, dtr_c_end, dtr_cutoff_lbl, dtr_payout_lbl = get_cutoff_bounds(dtr_ref_dt, settings)
        dtr_s_iso = dtr_c_start.strftime('%Y-%m-%d')
        dtr_e_iso = dtr_c_end.strftime('%Y-%m-%d')

        cur.execute("""
            SELECT d.*, e.Full_Name, e.Display_Name, e.Station, e.Employment_Type
            FROM HR_Attendance_DTR d
            JOIN HR_Employees e ON e.Emp_ID = d.Emp_ID
            WHERE d.Work_Date >= ? AND d.Work_Date <= ?
            ORDER BY d.Work_Date DESC, e.Display_Name ASC
        """, (dtr_s_iso, dtr_e_iso))
        dtr_records = [dict(r) for r in cur.fetchall()]

        # Cutoff Employee Totals Rollup (replaces UTAK's basic totals tab with real OT, NSD, Late & Undertime!)
        dtr_summary_by_emp = {}
        for r in dtr_records:
            eid = r['Emp_ID']
            b = dtr_summary_by_emp.setdefault(eid, {
                'emp_id': eid,
                'display_name': r['Display_Name'],
                'full_name': r['Full_Name'],
                'station': r['Station'],
                'emp_type': r['Employment_Type'],
                'days_worked': 0,
                'worked_mins': 0,
                'break_mins': 0,
                'late_mins': 0,
                'undertime_mins': 0,
                'ot_mins': 0,
                'nsd_mins': 0,
                'flagged_rows': 0,
            })
            if r['Status'] == 'Present':
                b['days_worked'] += 1
            b['worked_mins'] += int(r.get('Worked_Mins') or 0)
            b['break_mins'] += int(r.get('Break_Mins') or 0)
            b['late_mins'] += int(r.get('Late_Mins') or 0)
            b['undertime_mins'] += int(r.get('Undertime_Mins') or 0)
            b['ot_mins'] += int(r.get('OT_Mins') or 0)
            b['nsd_mins'] += int(r.get('NSD_Mins') or 0)
            if r.get('Flag_Note') or r['Status'] == 'Incomplete':
                b['flagged_rows'] += 1

        dtr_emp_totals = sorted(dtr_summary_by_emp.values(), key=lambda x: x['display_name'].lower())

        # 4. Holidays Table (filter by year)
        hol_year = _clean(request.args.get('hol_year'), str(today.year))
        cur.execute("SELECT * FROM HR_Holidays ORDER BY Holiday_Date ASC")
        all_holidays = [dict(r) for r in cur.fetchall()]
        holidays_by_date = {h['Holiday_Date']: h for h in all_holidays}
        filtered_holidays = [h for h in all_holidays if hol_year == 'ALL' or h['Holiday_Date'].startswith(hol_year)]

        # 5. Staged UTAK CSV Preview (if uploading)
        utak_token = _clean(request.args.get('utak_token'), '')
        staged_utak = _UTAK_IMPORT_STAGING.get((username, utak_token)) if utak_token else None
        utak_name_suggestions = {}
        if staged_utak:
            for u_nm in staged_utak['unique_names']:
                # Check saved mapping first
                saved_m = utak_mappings.get(u_nm)
                if saved_m:
                    utak_name_suggestions[u_nm] = 'IGNORE' if int(saved_m.get('Ignore_Flag') or 0) else (saved_m.get('Emp_ID') or 'CREATE')
                    continue
                # Match against active HR_Employees by Utak_Name, Display_Name, or Full_Name
                low = u_nm.lower()
                matched_id = None
                for emp in all_employees:
                    if low in (
                        _clean(emp.get('Utak_Name')).lower(),
                        _clean(emp.get('Display_Name')).lower(),
                        _clean(emp.get('Full_Name')).lower(),
                    ):
                        matched_id = emp['Emp_ID']
                        break
                utak_name_suggestions[u_nm] = matched_id or 'CREATE'
    finally:
        conn.close()

    kpis = {
        'active_staff': len(active_employees),
        'part_timers': sum(1 for e in active_employees if e['Employment_Type'] == 'Part-Timer'),
        'probationary': sum(1 for e in active_employees if e['Employment_Type'] == 'Probationary'),
        'compliance_alerts': len(compliance_alerts),
        'clopenings': len(clopening_alerts),
        'offs_warnings': len(offs_alerts),
        'dtr_rows': len(dtr_records),
        'dtr_flagged': sum(1 for r in dtr_records if r.get('Flag_Note') or r['Status'] == 'Incomplete'),
    }

    prev_week_iso = (week_monday - timedelta(days=7)).strftime('%Y-%m-%d')
    next_week_iso = (week_monday + timedelta(days=7)).strftime('%Y-%m-%d')
    prev_cutoff_ref = (dtr_c_start - timedelta(days=1)).strftime('%Y-%m-%d')
    next_cutoff_ref = (dtr_c_end + timedelta(days=1)).strftime('%Y-%m-%d')

    return render_template(
        'staff_hr.html',
        username=username,
        active_tab=active_tab,
        today_iso=today_iso,
        settings=settings,
        kpis=kpis,
        employees=all_employees,
        active_employees=active_employees,
        emp_map=emp_map,
        compliance_alerts=compliance_alerts,
        employment_types=EMPLOYMENT_TYPES,
        pay_bases=PAY_BASES,
        stations=STATIONS,
        statutory_modes=STATUTORY_MODES,
        statutory_cutoffs=STATUTORY_CUTOFFS,
        dtr_statuses=DTR_STATUSES,
        holiday_types=HOLIDAY_TYPES,
        shift_templates=shift_templates,
        templates_map=templates_map,
        week_dates=week_dates,
        week_iso=week_iso,
        prev_week_iso=prev_week_iso,
        next_week_iso=next_week_iso,
        sched_grid=sched_grid,
        cutoff_offs_map=cutoff_offs_map,
        sched_cutoff_lbl=sched_cutoff_lbl,
        sched_payout_lbl=sched_payout_lbl,
        clopening_cells=clopening_cells,
        clopening_alerts=clopening_alerts,
        offs_alerts=offs_alerts,
        coverage_alerts=coverage_alerts,
        dtr_ref_iso=dtr_ref_iso,
        dtr_cutoff_lbl=dtr_cutoff_lbl,
        dtr_payout_lbl=dtr_payout_lbl,
        prev_cutoff_ref=prev_cutoff_ref,
        next_cutoff_ref=next_cutoff_ref,
        dtr_records=dtr_records,
        dtr_emp_totals=dtr_emp_totals,
        staged_utak=staged_utak,
        utak_token=utak_token,
        utak_name_suggestions=utak_name_suggestions,
        holidays=filtered_holidays,
        holidays_by_date=holidays_by_date,
        hol_year=hol_year,
        fmt_12h=_fmt_12h,
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', '')
    )


@staff_hr_bp.route('/portal/<username>/staff/schedule/print')
def print_weekly_schedule(username):
    guard = _guard_hr_access(username)
    if guard:
        return guard
    username = username.lower().strip()

    week_param = _clean(request.args.get('week'), '')
    wk_ref = _parse_iso_date(week_param) or date.today()
    week_monday = wk_ref - timedelta(days=wk_ref.weekday())
    week_dates = [week_monday + timedelta(days=i) for i in range(7)]

    conn = _get_conn(username)
    ensure_hr_tables(conn)
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM HR_Employees WHERE Status = 'Active' ORDER BY Station ASC, Display_Name ASC")
        active_emps = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Sort_Order ASC")
        tmpls = [dict(r) for r in cur.fetchall()]
        templates_map = {t['Shift_Code']: t for t in tmpls}
        cur.execute(
            "SELECT Emp_ID, Work_Date, Shift_Code FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
            (week_dates[0].strftime('%Y-%m-%d'), week_dates[-1].strftime('%Y-%m-%d'))
        )
        sched_grid = {}
        for r in cur.fetchall():
            sched_grid.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r['Shift_Code']
        cur.execute("SELECT * FROM HR_Holidays WHERE Holiday_Date >= ? AND Holiday_Date <= ?", (week_dates[0].strftime('%Y-%m-%d'), week_dates[-1].strftime('%Y-%m-%d')))
        holidays_by_date = {r['Holiday_Date']: dict(r) for r in cur.fetchall()}
    finally:
        conn.close()

    return render_template(
        'staff_schedule_print.html',
        username=username,
        active_employees=active_emps,
        shift_templates=tmpls,
        templates_map=templates_map,
        week_dates=week_dates,
        sched_grid=sched_grid,
        holidays_by_date=holidays_by_date,
        fmt_12h=_fmt_12h,
        today_str=datetime.now().strftime('%B %d, %Y')
    )
