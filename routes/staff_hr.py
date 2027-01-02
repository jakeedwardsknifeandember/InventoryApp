# routes/staff_hr.py - Phase 1.5: Client Store Staff & HR Management Module
# Strictly Manager / Owner Only (Platform Owner Admin & Store Manager).
# Features:
#   Tab 1: Staff Roster & Compliance (Expanded F&B Stations including Servers/Waiters & Prep Cooks,
#          Government IDs [SSS/PhilHealth/Pag-IBIG/TIN], Fixed-Shift Lock, Editable + Auto 2026 PH Statutory Brackets,
#          3-Mo / 5-Mo Probationary Review Alerts, RA 10611 Health Certificate Expiry Tracker, UTAK Name Mappings)
#   Tab 2: Smart Color-Coded Shift Scheduler (Custom Date Ranges + Overlap Notices, Station-Grouped Grid,
#          Multi-Station & Multiple Mid Shift Templates, Store Closed Dates with Optional Cutoff-Off Credit,
#          Mandatory Fri-Sun Peak Rule, Paid/Unpaid Leave & Schedule Request Manager, Block-Rotation Auto-Generator
#          with Custom Shift Headcounts + Optional Daily Mixing Checkbox, Clopening <10h & 2-Offs Guardrails,
#          and Station-Divided Color-Coded Printable Shift Board)
#   Tab 3: Attendance (DTR) & UTAK POS CSV Audit Importer (Multi-Break Merging, Overnight NSD Math,
#          Glitched Break >90m Auto-Cap, Missing Clock-Out Fixer, Bulk Pre-Fill from Schedule honoring Leaves & Closures)
#   Tab 4: Official 2026 & 2027 Philippine Holidays + Local Holiday Manager.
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

_UTAK_IMPORT_STAGING = {}

EMPLOYMENT_TYPES = ['Regular', 'Probationary', 'Part-Timer', 'Trainee']
PAY_BASES = ['Daily', 'Monthly', 'Hourly']
STATIONS = [
    'Barista',
    'Kitchen / Line Cook',
    'Prep Cook',
    'Server / Waiter',
    'Cashier / FOH',
    'Dishwasher / Utility',
    'Shift Lead / Manager',
    'Admin / Support',
]
STATION_SCOPES = [
    ('ALL', 'All Stations'),
    ('Kitchen Group', 'Kitchen Team (Line Cook, Prep, Dishwasher)'),
    ('Bar & FOH Group', 'Bar & FOH Team (Barista, Server, Cashier)'),
    ('Barista', 'Barista Only'),
    ('Kitchen / Line Cook', 'Kitchen / Line Cook Only'),
    ('Prep Cook', 'Prep Cook Only'),
    ('Server / Waiter', 'Server / Waiter Only'),
    ('Cashier / FOH', 'Cashier / FOH Only'),
    ('Dishwasher / Utility', 'Dishwasher / Utility Only'),
    ('Shift Lead / Manager', 'Shift Lead / Manager Only'),
]
SHIFT_CATEGORIES = [
    ('OPENING', 'Opening Shift'),
    ('MID', 'Mid Shift'),
    ('CLOSING', 'Closing Shift'),
]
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
REQUEST_TYPES = [
    ('LEAVE', 'Leave Filing (Locks LEAVE on Calendar)'),
    ('DAY_OFF', 'Requested Day Off (Locks OFF)'),
    ('SHIFT_PREF', 'Requested Specific Shift (Pins Shift)'),
    ('SHIFT_SWAP', 'Shift Swap Between 2 Staff'),
]
LEAVE_TYPES = [
    'SIL / Paid Vacation Leave',
    'Sick Leave',
    'Emergency Leave',
    'Birthday Leave',
    'Unpaid Personal Leave',
    'Maternity / Paternity Leave',
]
WEEKDAY_LABELS = [
    (0, 'Mon'), (1, 'Tue'), (2, 'Wed'), (3, 'Thu'), (4, 'Fri'), (5, 'Sat'), (6, 'Sun')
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
    'auto_withholding_tax': 1,
}

# (Code, Name, Start, End, Break, Color, Req_Bar, Req_Kit, Req_FOH, Req_Lead, Is_Off, Sort, Station_Scope, Shift_Category, Target_Headcount, Is_System)
DEFAULT_SHIFT_TEMPLATES = [
    ('OPEN', 'Opening Shift', '07:00', '16:00', 60, '#10b981', 1, 1, 1, 0, 0, 1, 'ALL', 'OPENING', 3, 0),
    ('MID', 'Mid Shift', '11:00', '20:00', 60, '#3b82f6', 1, 1, 0, 1, 0, 2, 'ALL', 'MID', 3, 0),
    ('CLOSE', 'Closing Shift', '15:00', '00:00', 60, '#f59e0b', 1, 1, 1, 0, 0, 3, 'ALL', 'CLOSING', 3, 0),
    ('OFF', 'Rest Day (OFF)', '', '', 0, '#64748b', 0, 0, 0, 0, 1, 90, 'ALL', 'OFF', 0, 1),
    ('LEAVE', 'Approved Leave', '', '', 0, '#a855f7', 0, 0, 0, 0, 1, 95, 'ALL', 'LEAVE', 0, 1),
    ('CLOSED', 'Store Closed', '', '', 0, '#ef4444', 0, 0, 0, 0, 1, 99, 'ALL', 'CLOSED', 0, 1),
]

MULTI_STATION_PRESETS = [
    ('K-OPEN', 'Kitchen Opening', '07:00', '16:00', 60, '#10b981', 0, 2, 0, 0, 0, 1, 'Kitchen Group', 'OPENING', 2, 0),
    ('B-OPEN', 'Bar & FOH Opening', '10:00', '19:00', 60, '#14b8a6', 2, 0, 1, 0, 0, 2, 'Bar & FOH Group', 'OPENING', 2, 0),
    ('MID-1', 'Early Mid Shift', '11:00', '20:00', 60, '#3b82f6', 1, 1, 1, 0, 0, 3, 'ALL', 'MID', 2, 0),
    ('MID-2', 'Late Mid Shift', '13:00', '22:00', 60, '#6366f1', 1, 1, 1, 0, 0, 4, 'ALL', 'MID', 2, 0),
    ('CLOSE', 'Closing Shift', '15:00', '00:00', 60, '#f59e0b', 1, 1, 1, 0, 0, 5, 'ALL', 'CLOSING', 3, 0),
]

PH_DEFAULT_HOLIDAYS = [
    # --- 2026 (Proclamation No. 1006, 1189, 1264) ---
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


def _hex_to_rgba(hex_color, alpha=0.18):
    h = _clean(hex_color, '#3b82f6').lstrip('#')
    if len(h) != 6:
        h = '3b82f6'
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        return f"rgba({r}, {g}, {b}, {alpha})"
    except Exception:
        return f"rgba(59, 130, 246, {alpha})"


def _station_matches_scope(emp_station, scope):
    sc = _clean(scope, 'ALL')
    if not sc or sc.upper() == 'ALL':
        return True
    st_low = _clean(emp_station, '').lower()
    sc_low = sc.lower()
    if sc_low == st_low:
        return True
    if sc_low == 'kitchen group':
        return any(k in st_low for k in ('kitchen', 'cook', 'prep', 'dish', 'utility', 'commissary', 'pastry', 'baker'))
    if sc_low == 'bar & foh group':
        return any(k in st_low for k in ('barista', 'bar', 'server', 'waiter', 'cashier', 'foh', 'dining', 'host', 'lead'))
    return sc_low in st_low


def _station_sort_key(station_name):
    s = _clean(station_name, 'Other')
    try:
        return (0, STATIONS.index(s), s.lower())
    except ValueError:
        return (1, 99, s.lower())


def _group_employees_by_station(employees):
    buckets = {}
    for emp in employees:
        st = _clean(emp.get('Station'), 'Unassigned') or 'Unassigned'
        buckets.setdefault(st, []).append(emp)
    grouped = []
    for st in sorted(buckets.keys(), key=_station_sort_key):
        emps = sorted(buckets[st], key=lambda x: _clean(x.get('Display_Name'), '').lower())
        grouped.append({'station': st, 'employees': emps})
    return grouped


def _get_client_db_path(username):
    return f"data/client_{username.lower().strip()}.db"


def _get_conn(username):
    db_path = _get_client_db_path(username)
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=20.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_cols(cur, table_name):
    cur.execute(f"PRAGMA table_info({table_name})")
    return {r[1] for r in cur.fetchall()}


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
# DATABASE INITIALIZATION & NON-DESTRUCTIVE MIGRATIONS
# ==============================================================================
def ensure_hr_tables(conn):
    cur = conn.cursor()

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
            Deduct_SSS INTEGER DEFAULT 1,
            Deduct_PhilHealth INTEGER DEFAULT 1,
            Deduct_PagIBIG INTEGER DEFAULT 1,
            Deduct_WHT INTEGER DEFAULT 1,
            Hire_Date TEXT DEFAULT '',
            Health_Cert_Expiry TEXT DEFAULT '',
            SSS_No TEXT DEFAULT '',
            PhilHealth_No TEXT DEFAULT '',
            PagIBIG_No TEXT DEFAULT '',
            TIN_No TEXT DEFAULT '',
            Contact_No TEXT DEFAULT '',
            Fixed_Shift_Code TEXT DEFAULT '',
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
            Sort_Order INTEGER DEFAULT 1,
            Station_Scope TEXT DEFAULT 'ALL',
            Shift_Category TEXT DEFAULT 'MID',
            Target_Headcount INTEGER DEFAULT 2,
            Is_System INTEGER DEFAULT 0,
            Station_Quotas_JSON TEXT DEFAULT '{}'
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
            Is_Locked INTEGER DEFAULT 0,
            UNIQUE(Emp_ID, Work_Date)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Store_Closures (
            Closure_Date TEXT PRIMARY KEY,
            Reason TEXT DEFAULT 'Store Closed',
            Count_As_Off INTEGER DEFAULT 0,
            Created_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Requests (
            Req_ID TEXT PRIMARY KEY,
            Emp_ID TEXT NOT NULL,
            Req_Type TEXT NOT NULL DEFAULT 'LEAVE',
            Start_Date TEXT NOT NULL,
            End_Date TEXT NOT NULL,
            Shift_Code TEXT DEFAULT '',
            Leave_Type TEXT DEFAULT 'SIL / Paid Vacation Leave',
            Is_Paid INTEGER DEFAULT 1,
            Swap_With_Emp_ID TEXT DEFAULT '',
            Reason TEXT DEFAULT '',
            Status TEXT DEFAULT 'Pending',
            Decided_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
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

    # Non-destructive column migrations for stores created on Phase 1.0
    emp_cols = _table_cols(cur, 'HR_Employees')
    for cname, cdef in [
        ('Fixed_Shift_Code', "TEXT DEFAULT ''"),
        ('Deduct_SSS', 'INTEGER DEFAULT 1'),
        ('Deduct_PhilHealth', 'INTEGER DEFAULT 1'),
        ('Deduct_PagIBIG', 'INTEGER DEFAULT 1'),
        ('Deduct_WHT', 'INTEGER DEFAULT 1'),
    ]:
        if cname not in emp_cols:
            cur.execute(f"ALTER TABLE HR_Employees ADD COLUMN {cname} {cdef}")

    sched_cols = _table_cols(cur, 'HR_Schedules')
    if 'Is_Locked' not in sched_cols:
        cur.execute("ALTER TABLE HR_Schedules ADD COLUMN Is_Locked INTEGER DEFAULT 0")

    tmpl_cols = _table_cols(cur, 'HR_Shift_Templates')
    for cname, cdef in [
        ('Station_Scope', "TEXT DEFAULT 'ALL'"),
        ('Shift_Category', "TEXT DEFAULT 'MID'"),
        ('Target_Headcount', 'INTEGER DEFAULT 2'),
        ('Is_System', 'INTEGER DEFAULT 0'),
        ('Station_Quotas_JSON', "TEXT DEFAULT '{}'"),
    ]:
        if cname not in tmpl_cols:
            cur.execute(f"ALTER TABLE HR_Shift_Templates ADD COLUMN {cname} {cdef}")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_sched_date ON HR_Schedules(Work_Date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_dtr_date ON HR_Attendance_DTR(Work_Date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_req_dates ON HR_Requests(Start_Date, End_Date)")

    # Seed HR_Settings defaults idempotently
    for k, v in DEFAULT_HR_SETTINGS.items():
        cur.execute("INSERT OR IGNORE INTO HR_Settings (Setting_Key, Setting_Value) VALUES (?, ?)", (k, str(v)))

    # Seed Shift Templates if empty, and always guarantee system codes (OFF, LEAVE, CLOSED) exist
    cur.execute("SELECT COUNT(*) FROM HR_Shift_Templates")
    if cur.fetchone()[0] == 0:
        for row in DEFAULT_SHIFT_TEMPLATES:
            cur.execute("""
                INSERT INTO HR_Shift_Templates (
                    Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                    Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order,
                    Station_Scope, Shift_Category, Target_Headcount, Is_System
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, row)
    else:
        for row in DEFAULT_SHIFT_TEMPLATES:
            if row[0] in ('OFF', 'LEAVE', 'CLOSED'):
                cur.execute("""
                    INSERT OR IGNORE INTO HR_Shift_Templates (
                        Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                        Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order,
                        Station_Scope, Shift_Category, Target_Headcount, Is_System
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, row)
        cur.execute("UPDATE HR_Shift_Templates SET Is_System = 1, Shift_Category = 'OFF', Color_Hex = '#64748b' WHERE Shift_Code = 'OFF'")
        cur.execute("UPDATE HR_Shift_Templates SET Is_System = 1, Shift_Category = 'LEAVE', Color_Hex = '#a855f7' WHERE Shift_Code = 'LEAVE'")
        cur.execute("UPDATE HR_Shift_Templates SET Is_System = 1, Shift_Category = 'CLOSED', Color_Hex = '#ef4444' WHERE Shift_Code = 'CLOSED'")
        cur.execute("UPDATE HR_Shift_Templates SET Shift_Category = 'OPENING' WHERE Shift_Code LIKE '%OPEN%' AND (Shift_Category IS NULL OR Shift_Category = 'MID')")
        cur.execute("UPDATE HR_Shift_Templates SET Shift_Category = 'CLOSING' WHERE Shift_Code LIKE '%CLOSE%' AND (Shift_Category IS NULL OR Shift_Category = 'MID')")

    for h_date, h_name, h_type, h_scope, h_src in PH_DEFAULT_HOLIDAYS:
        cur.execute("""
            INSERT OR IGNORE INTO HR_Holidays (Holiday_Date, Holiday_Name, Holiday_Type, Scope, Source_Note)
            VALUES (?, ?, ?, ?, ?)
        """, (h_date, h_name, h_type, h_scope, h_src))

    conn.commit()
    try:
        from routes.staff_hr_payroll import ensure_payroll_tables
        ensure_payroll_tables(conn)
    except Exception:
        pass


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
    mode = _clean(emp.get('Statutory_Mode'), 'AUTO').upper()
    monthly_basic = compute_monthly_equivalent_salary(emp.get('Pay_Basis'), emp.get('Base_Rate'), settings)

    if mode == 'EXEMPT' or monthly_basic <= 0:
        return {
            'monthly_basic': monthly_basic, 'sss_msc': 0.0,
            'sss_ee': 0.0, 'sss_er': 0.0, 'sss_ec': 0.0,
            'philhealth_ee': 0.0, 'philhealth_er': 0.0,
            'pagibig_ee': 0.0, 'pagibig_er': 0.0,
            'total_ee_monthly': 0.0, 'total_er_monthly': 0.0,
        }

    en_sss = bool(1 if emp.get('Deduct_SSS') is None else int(emp.get('Deduct_SSS')))
    en_ph = bool(1 if emp.get('Deduct_PhilHealth') is None else int(emp.get('Deduct_PhilHealth')))
    en_hdmf = bool(1 if emp.get('Deduct_PagIBIG') is None else int(emp.get('Deduct_PagIBIG')))

    if mode == 'CUSTOM':
        s_ee = round(max(0.0, _f(emp.get('Custom_SSS'), 0.0)), 2) if en_sss else 0.0
        p_ee = round(max(0.0, _f(emp.get('Custom_PhilHealth'), 0.0)), 2) if en_ph else 0.0
        h_ee = round(max(0.0, _f(emp.get('Custom_PagIBIG'), 0.0)), 2) if en_hdmf else 0.0
        return {
            'monthly_basic': monthly_basic, 'sss_msc': 0.0,
            'sss_ee': s_ee, 'sss_er': 0.0, 'sss_ec': 0.0,
            'philhealth_ee': p_ee, 'philhealth_er': 0.0,
            'pagibig_ee': h_ee, 'pagibig_er': 0.0,
            'total_ee_monthly': round(s_ee + p_ee + h_ee, 2),
            'total_er_monthly': 0.0,
        }

    sss_min = max(1000.0, _f(settings.get('sss_min_msc'), 5000.0))
    sss_max = max(sss_min, _f(settings.get('sss_max_msc'), 35000.0))
    sss_ee_pct = max(0.0, _f(settings.get('sss_ee_pct'), 5.0)) / 100.0
    sss_er_pct = max(0.0, _f(settings.get('sss_er_pct'), 10.0)) / 100.0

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

    ph_pct = max(0.0, _f(settings.get('philhealth_total_pct'), 5.0)) / 100.0
    ph_floor = max(0.0, _f(settings.get('philhealth_floor'), 10000.0))
    ph_ceil = max(ph_floor, _f(settings.get('philhealth_ceiling'), 100000.0))
    ph_base = max(ph_floor, min(ph_ceil, monthly_basic))
    ph_total = round(ph_base * ph_pct, 2)
    ph_ee = round(ph_total / 2.0, 2)
    ph_er = round(ph_total - ph_ee, 2)

    hdmf_cap = max(1000.0, _f(settings.get('pagibig_salary_cap'), 10000.0))
    hdmf_ee_pct = (1.0 if monthly_basic <= 1500.0 else max(0.0, _f(settings.get('pagibig_ee_pct'), 2.0))) / 100.0
    hdmf_er_pct = max(0.0, _f(settings.get('pagibig_er_pct'), 2.0)) / 100.0
    hdmf_base = min(monthly_basic, hdmf_cap)
    hdmf_ee = round(hdmf_base * hdmf_ee_pct, 2)
    hdmf_er = round(hdmf_base * hdmf_er_pct, 2)

    if not en_sss:
        sss_ee = sss_er = sss_ec = 0.0
    if not en_ph:
        ph_ee = ph_er = 0.0
    if not en_hdmf:
        hdmf_ee = hdmf_er = 0.0

    return {
        'monthly_basic': monthly_basic, 'sss_msc': (msc if en_sss else 0.0),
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


def _resolve_schedule_range(start_param, end_param, week_param, today):
    """Resolves custom schedule start & end dates (1..31 days), falling back to Mon-Sun week."""
    s_d = _parse_iso_date(start_param)
    e_d = _parse_iso_date(end_param)
    if s_d and e_d:
        if e_d < s_d:
            s_d, e_d = e_d, s_d
        if (e_d - s_d).days > 30:
            e_d = s_d + timedelta(days=30)
        return s_d, e_d
    if s_d and not e_d:
        return s_d, s_d + timedelta(days=6)
    wk_ref = _parse_iso_date(week_param) or today
    wk_mon = wk_ref - timedelta(days=wk_ref.weekday())
    return wk_mon, wk_mon + timedelta(days=6)


# ==============================================================================
# DTR CALCULATION ENGINE & UTAK POS CSV PARSER
# ==============================================================================
def calculate_dtr_metrics(work_date_iso, time_in_str, out_date_iso, time_out_str, break_mins, sched_shift, settings):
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
            sched_brk = max(0, _i(sched_shift.get('Break_Mins'), 60))
            sched_net = max(60, int((s_out - s_in).total_seconds() // 60) - sched_brk)
            target_mins = min(std_work_mins, sched_net) if sched_net > 0 else std_work_mins
            if worked_mins > target_mins:
                ot_mins = worked_mins - target_mins
    else:
        if worked_mins > std_work_mins:
            ot_mins = worked_mins - std_work_mins
        elif worked_mins < std_work_mins:
            undertime_mins = std_work_mins - worked_mins

    return {
        'time_in': t_in, 'out_date': out_dt.strftime('%Y-%m-%d'), 'time_out': t_out,
        'break_mins': brk, 'worked_mins': worked_mins, 'late_mins': late_mins,
        'undertime_mins': undertime_mins, 'ot_mins': ot_mins, 'nsd_mins': nsd_mins,
        'status': 'Present',
    }


def parse_utak_staff_csv(raw_bytes):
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
    if not all(k in col_lookup for k in ('staff', 'in date', 'in time')):
        raise ValueError("File does not match UTAK Staff Details CSV format.")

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
        rec = {
            'row_idx': len(shifts), 'utak_name': staff_nm, 'work_date': in_date_iso,
            'time_in': _parse_time_to_24h(in_time_raw), 'time_in_raw': in_time_raw,
            'out_date': out_date_iso, 'time_out': _parse_time_to_24h(out_time_raw),
            'out_time_raw': out_time_raw, 'break_mins': row_brk_mins,
            'break_count': 1 if (brk_in_t or row_brk_mins > 0) else 0,
            'break_equals_out': bool(brk_out_t and out_time_raw and brk_out_t.upper() == out_time_raw.upper()),
            'utak_dur_mins': max(0, dur_h * 60 + dur_m),
            'missing_out': not bool(out_date_iso and _parse_time_to_24h(out_time_raw)),
            'overnight': bool(out_date_iso and out_date_iso != in_date_iso),
            'glitched_break': False,
        }
        shifts.append(rec)
        last_shift_by_staff[staff_nm] = rec

    unique_names = sorted(list({s['utak_name'] for s in shifts}))
    glitched_cnt = missing_out_cnt = overnight_cnt = 0
    for s in shifts:
        if s['break_mins'] > 90 or (s['break_equals_out'] and s['break_mins'] >= 65):
            s['glitched_break'] = True
            glitched_cnt += 1
        if s['missing_out']:
            missing_out_cnt += 1
        if s['overnight']:
            overnight_cnt += 1

    return {
        'shifts': shifts, 'unique_names': unique_names, 'total_shifts': len(shifts),
        'glitched_breaks_count': glitched_cnt, 'missing_out_count': missing_out_cnt,
        'overnight_count': overnight_cnt,
        'min_date': min((s['work_date'] for s in shifts), default=''),
        'max_date': max((s['work_date'] for s in shifts), default=''),
    }


# ==============================================================================
# PHASE 1.5 SMART SCHEDULER: BLOCK ROTATION, STATION SCOPES, PEAK DAYS, CLOSURES & PINS
# ==============================================================================
def _apply_approved_request_to_schedule(cur, req_row):
    """Applies an approved LEAVE, DAY_OFF, SHIFT_PREF, or SHIFT_SWAP directly onto HR_Schedules."""
    rtype = _clean(req_row.get('Req_Type'), 'LEAVE').upper()
    s_dt = _parse_iso_date(req_row.get('Start_Date'))
    e_dt = _parse_iso_date(req_row.get('End_Date')) or s_dt
    eid = _clean(req_row.get('Emp_ID'), '')
    if not s_dt or not eid:
        return
    if e_dt < s_dt:
        s_dt, e_dt = e_dt, s_dt

    if rtype == 'SHIFT_SWAP':
        other_eid = _clean(req_row.get('Swap_With_Emp_ID'), '')
        d_iso = s_dt.strftime('%Y-%m-%d')
        if other_eid and other_eid != eid:
            cur.execute("SELECT Shift_Code FROM HR_Schedules WHERE Emp_ID = ? AND Work_Date = ?", (eid, d_iso))
            r1 = cur.fetchone()
            cur.execute("SELECT Shift_Code FROM HR_Schedules WHERE Emp_ID = ? AND Work_Date = ?", (other_eid, d_iso))
            r2 = cur.fetchone()
            c1 = r1['Shift_Code'] if r1 else 'OFF'
            c2 = r2['Shift_Code'] if r2 else 'OFF'
            cur.execute("""
                INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Notes)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code=excluded.Shift_Code, Notes=excluded.Notes
            """, (eid, d_iso, c2, f"Swapped with {other_eid} ({req_row['Req_ID']})"))
            cur.execute("""
                INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Notes)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code=excluded.Shift_Code, Notes=excluded.Notes
            """, (other_eid, d_iso, c1, f"Swapped with {eid} ({req_row['Req_ID']})"))
        return

    paid_lbl = 'Paid Leave' if int(req_row.get('Is_Paid') or 0) else 'Unpaid Leave'
    if rtype == 'LEAVE':
        target_code = 'LEAVE'
        note_txt = f"Approved {paid_lbl}: {_clean(req_row.get('Leave_Type'), 'Leave')} [{req_row['Req_ID']}]"
    elif rtype == 'DAY_OFF':
        target_code = 'OFF'
        note_txt = f"Pinned Day-Off Request [{req_row['Req_ID']}]"
    else:
        target_code = _clean(req_row.get('Shift_Code'), 'OPEN').upper() or 'OPEN'
        note_txt = f"Pinned Shift Request [{req_row['Req_ID']}]"

    d_cur = s_dt
    while d_cur <= e_dt:
        d_iso = d_cur.strftime('%Y-%m-%d')
        cur.execute("""
            INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Notes, Is_Locked)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code=excluded.Shift_Code, Notes=excluded.Notes, Is_Locked=1
        """, (eid, d_iso, target_code, note_txt))
        d_cur += timedelta(days=1)


def _parse_station_quotas_from_templates(templates_list):
    """Returns nested dict {station: {shift_code: int_quota}} from HR_Shift_Templates.Station_Quotas_JSON."""
    out = {}
    for t in templates_list:
        if int(t.get('Is_Off') or 0):
            continue
        sc = t['Shift_Code']
        raw = _clean(t.get('Station_Quotas_JSON'), '{}')
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {}
        if isinstance(parsed, dict):
            for st_name, qv in parsed.items():
                st_clean = _clean(st_name, '')
                if st_clean:
                    out.setdefault(st_clean, {})[sc] = max(0, _i(qv, 0))
    return out


def analyze_schedule_warnings(employees, range_dates, sched_grid, templates_map, cutoff_offs_map, prev_day_sched, closures_map, settings):
    min_gap_hrs = max(4.0, _f(settings.get('min_rest_gap_hours'), 10.0))
    target_offs = max(0, _i(settings.get('target_offs_per_cutoff'), 2))

    clopening_cells = set()
    clopening_alerts = []
    offs_alerts = []
    headcount_alerts = []

    for emp in employees:
        eid = emp['Emp_ID']
        is_part_timer = (_clean(emp.get('Employment_Type'), '').lower() == 'part-timer')

        if not is_part_timer:
            off_cnt = int(cutoff_offs_map.get(eid, 0))
            if off_cnt < target_offs:
                offs_alerts.append({
                    'emp_id': eid, 'emp_name': emp['Display_Name'], 'off_count': off_cnt,
                    'target': target_offs, 'severity': 'danger',
                    'message': f"{emp['Display_Name']} has only {off_cnt} OFF day(s) in this cutoff (target: {target_offs})."
                })
            elif off_cnt > target_offs:
                offs_alerts.append({
                    'emp_id': eid, 'emp_name': emp['Display_Name'], 'off_count': off_cnt,
                    'target': target_offs, 'severity': 'warning',
                    'message': f"{emp['Display_Name']} has {off_cnt} OFF days in this cutoff (target: {target_offs})."
                })

        prev_end_dt = None
        prev_label = ''
        prev_code = prev_day_sched.get(eid)
        prev_d_obj = range_dates[0] - timedelta(days=1)
        if prev_code and prev_code in templates_map and not int(templates_map[prev_code].get('Is_Off') or 0):
            ps_date = prev_d_obj.strftime('%Y-%m-%d')
            p_in = _combine_dt(ps_date, templates_map[prev_code]['Start_Time'])
            p_out = _combine_dt(ps_date, templates_map[prev_code]['End_Time'], next_day_if_before=p_in)
            if p_out:
                prev_end_dt = p_out
                prev_label = f"{prev_d_obj.strftime('%a %b %d')} ({prev_code})"

        for d_obj in range_dates:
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
                        'emp_id': eid, 'emp_name': emp['Display_Name'], 'date': d_iso,
                        'day_label': d_obj.strftime('%a %b %d'), 'gap_hours': gap_hrs,
                        'message': f"CLOPENING: {emp['Display_Name']} goes from {prev_label} to {d_obj.strftime('%a %b %d')} ({code}) with only {gap_hrs:g}h rest (min {min_gap_hrs:g}h)."
                    })
            prev_end_dt = cur_out
            prev_label = f"{d_obj.strftime('%a %b %d')} ({code})"

    # Daily shift headcount check: per-station x per-shift if configured, else combined Target_Headcount
    work_templates = [t for t in templates_map.values() if not int(t.get('Is_Off') or 0)]
    st_quotas = _parse_station_quotas_from_templates(work_templates)
    has_station_matrix = any(any(v > 0 for v in qm.values()) for qm in st_quotas.values())

    for d_obj in range_dates:
        d_iso = d_obj.strftime('%Y-%m-%d')
        if d_iso in closures_map:
            continue
        if has_station_matrix:
            for st_name, q_map in st_quotas.items():
                st_emps = [e for e in employees if _clean(e.get('Station'), '') == st_name]
                for sc, need_n in q_map.items():
                    if need_n <= 0 or sc not in templates_map:
                        continue
                    have_n = sum(1 for emp in st_emps if (sched_grid.get(emp['Emp_ID']) or {}).get(d_iso) == sc)
                    if have_n < need_n:
                        headcount_alerts.append({
                            'date': d_iso, 'day_label': d_obj.strftime('%a %b %d'),
                            'shift_code': sc, 'station': st_name, 'have': have_n, 'need': need_n,
                        })
        else:
            for t in work_templates:
                sc = t['Shift_Code']
                target_n = int(t.get('Target_Headcount') or 0)
                if target_n <= 0:
                    continue
                have_n = sum(1 for emp in employees if (sched_grid.get(emp['Emp_ID']) or {}).get(d_iso) == sc)
                if have_n < target_n:
                    headcount_alerts.append({
                        'date': d_iso, 'day_label': d_obj.strftime('%a %b %d'),
                        'shift_code': sc, 'station': '', 'have': have_n, 'need': target_n,
                    })

    return clopening_cells, clopening_alerts, offs_alerts, headcount_alerts


def generate_block_rotated_schedule(
    employees, range_dates, templates_list, prev_primary_shift, prev_day_sched,
    closures_map, locked_pins, existing_grid, settings,
    peak_weekdays=None, shift_quotas=None, station_quotas=None,
    allow_daily_mixing=False, overwrite_existing=True, offs_in_range=None
):
    """
    Phase 1.5+ F&B Auto-Scheduler with Per-Station x Per-Shift Headcount Matrix:
      - Respects Store Closed dates (assigns CLOSED automatically).
      - Respects Locked Pins (Approved Leaves & Approved Day-Off / Shift Requests are NEVER overwritten).
      - Honors Peak / Mandatory Presence Days (default Fri-Sun: no regular OFF days assigned on peak days).
      - Strictly enforces Per-Station x Per-Shift quotas: if a station sets a shift to 0 (e.g., Barista x MID = 0),
        that station will NEVER be placed on that shift. Conversely, setting Server x OPEN-2 = 1 explicitly allows
        a 7 AM opening cleaner server without affecting baristas!
      - Default BLOCK ROTATION: Each employee gets 1 consistent shift across the entire range, rotating to
        the next eligible shift vs. their previous period's primary shift (unless Fixed_Shift_Code is set).
      - Optional `allow_daily_mixing=True` fills daily per-station quotas while still enforcing zero clopenings.
    """
    if peak_weekdays is None:
        peak_weekdays = {4, 5, 6}
    work_shifts = [t for t in templates_list if not int(t.get('Is_Off') or 0)]
    if not work_shifts:
        return {}
    work_shifts.sort(key=lambda x: (int(x.get('Sort_Order') or 10), _parse_time_to_24h(x.get('Start_Time')) or '00:00'))
    templates_map = {t['Shift_Code']: t for t in templates_list}
    min_gap_hrs = max(4.0, _f(settings.get('min_rest_gap_hours'), 10.0))

    n_days = len(range_dates)
    if offs_in_range is None:
        offs_in_range = max(1, round(n_days / 7.0))

    # Build per-shift fallback quotas & per-station quota matrix
    quotas = {}
    for t in work_shifts:
        sc = t['Shift_Code']
        q_val = shift_quotas.get(sc) if (shift_quotas and sc in shift_quotas) else int(t.get('Target_Headcount') or 1)
        quotas[sc] = max(0, int(q_val))

    st_quotas = station_quotas if station_quotas is not None else _parse_station_quotas_from_templates(work_shifts)

    def _station_quota_for(st_name, sc):
        qm = st_quotas.get(st_name)
        if qm and sc in qm:
            return max(0, int(qm[sc]))
        return None

    def _eligible_shifts_for(emp):
        st = _clean(emp.get('Station'), 'Barista')
        qm = st_quotas.get(st)
        if qm:
            pos_codes = {sc for sc, val in qm.items() if int(val or 0) > 0}
            if pos_codes:
                elig = [t for t in work_shifts if t['Shift_Code'] in pos_codes]
                if elig:
                    return elig
        elig = [t for t in work_shifts if _station_matches_scope(st, t.get('Station_Scope', 'ALL'))]
        return elig if elig else work_shifts

    # 1. Assign each employee their primary Block Shift per station
    block_shift = {}
    station_assigned = {}
    global_assigned = {t['Shift_Code']: 0 for t in work_shifts}
    prev_d_iso = (range_dates[0] - timedelta(days=1)).strftime('%Y-%m-%d')
    first_d_iso = range_dates[0].strftime('%Y-%m-%d')

    def _safe_from_prev_day(eid, cand_code):
        p_code = prev_day_sched.get(eid)
        if not p_code or p_code not in templates_map or int(templates_map[p_code].get('Is_Off') or 0):
            return True
        cand = templates_map.get(cand_code)
        if not cand or not cand.get('Start_Time'):
            return True
        p_in = _combine_dt(prev_d_iso, templates_map[p_code]['Start_Time'])
        p_out = _combine_dt(prev_d_iso, templates_map[p_code]['End_Time'], next_day_if_before=p_in)
        c_in = _combine_dt(first_d_iso, cand['Start_Time'])
        if not p_out or not c_in:
            return True
        return ((c_in - p_out).total_seconds() / 3600.0) >= min_gap_hrs

    # Pass A: Fixed-Shift locked employees
    unassigned_emps = []
    for emp in employees:
        eid = emp['Emp_ID']
        st = _clean(emp.get('Station'), 'Barista')
        station_assigned.setdefault(st, {t['Shift_Code']: 0 for t in work_shifts})
        fixed = _clean(emp.get('Fixed_Shift_Code'), '').upper()
        if fixed and fixed in templates_map and not int(templates_map[fixed].get('Is_Off') or 0):
            block_shift[eid] = fixed
            station_assigned[st][fixed] = station_assigned[st].get(fixed, 0) + 1
            global_assigned[fixed] = global_assigned.get(fixed, 0) + 1
        else:
            unassigned_emps.append(emp)

    # Pass B: Assign remaining employees strictly per station proportional to station_quotas
    unassigned_emps.sort(key=lambda e: (_station_sort_key(e.get('Station')), len(_eligible_shifts_for(e)), e['Emp_ID']))
    wk_seed = range_dates[0].toordinal() // 7

    for idx_e, emp in enumerate(unassigned_emps):
        eid = emp['Emp_ID']
        st = _clean(emp.get('Station'), 'Barista')
        elig = _eligible_shifts_for(emp)
        elig_codes = [t['Shift_Code'] for t in elig]
        prev_sc = prev_primary_shift.get(eid, '')

        if prev_sc in elig_codes and len(elig_codes) > 1:
            preferred_next = elig_codes[(elig_codes.index(prev_sc) + 1) % len(elig_codes)]
        else:
            preferred_next = elig_codes[(idx_e + wk_seed) % len(elig_codes)]

        best_sc = elig_codes[0]
        best_rank = (999, 999, 999, 999, 999)
        for sc in elig_codes:
            st_q = _station_quota_for(st, sc)
            if st_q is not None:
                cur_cnt = station_assigned[st].get(sc, 0)
                rem_q = st_q - cur_cnt
                fill_ratio = cur_cnt / max(1, st_q)
            else:
                cur_cnt = global_assigned.get(sc, 0)
                rem_q = quotas.get(sc, 0) - cur_cnt
                fill_ratio = cur_cnt / max(1, quotas.get(sc, 1))

            quota_bucket = 0 if rem_q > 0 else 1
            safe_d1 = 0 if _safe_from_prev_day(eid, sc) else 10
            same_as_prev_pen = 1 if (prev_sc and sc == prev_sc and len(elig_codes) > 1) else 0
            rot_bonus = 0 if sc == preferred_next else 1
            rank = (quota_bucket, round(fill_ratio, 4), safe_d1, same_as_prev_pen, rot_bonus)
            if rank < best_rank:
                best_rank = rank
                best_sc = sc

        block_shift[eid] = best_sc
        station_assigned[st][best_sc] = station_assigned[st].get(best_sc, 0) + 1
        global_assigned[best_sc] = global_assigned.get(best_sc, 0) + 1

    # 2. Pick OFF days strictly on NON-PEAK days, staggered by (Station + Assigned Shift)
    #    so two staff on the same station & shift (e.g. both Barista OPENers) NEVER share the same OFF day!
    allowed_off_indices = [
        i for i, d_obj in enumerate(range_dates)
        if d_obj.weekday() not in peak_weekdays and d_obj.strftime('%Y-%m-%d') not in closures_map
    ]

    by_station = {}
    for emp in employees:
        by_station.setdefault(_clean(emp.get('Station'), 'Barista'), []).append(emp)

    # Pre-seed load counters with any already-locked OFF/LEAVE pins so auto-picked OFFs avoid colliding with them too
    shift_off_load = {}    # (station, shift_code) -> {day_i: count}
    station_off_load = {}  # station -> {day_i: count}
    emp_pinned_info = {}

    for emp in employees:
        eid = emp['Emp_ID']
        st_name = _clean(emp.get('Station'), 'Barista')
        sc_blk = block_shift.get(eid, work_shifts[0]['Shift_Code'])
        s_key = (st_name, sc_blk)
        shift_off_load.setdefault(s_key, {})
        station_off_load.setdefault(st_name, {})

        already_off = 0
        pinned_indices = set()
        used_iso_weeks = set()
        for i, d_obj in enumerate(range_dates):
            d_iso = d_obj.strftime('%Y-%m-%d')
            pin_code = locked_pins.get((eid, d_iso))
            if pin_code:
                pinned_indices.add(i)
                if pin_code in ('OFF', 'LEAVE'):
                    already_off += 1
                    used_iso_weeks.add(d_obj.isocalendar()[:2])
                    shift_off_load[s_key][i] = shift_off_load[s_key].get(i, 0) + 1
                    station_off_load[st_name][i] = station_off_load[st_name].get(i, 0) + 1
            elif d_iso in closures_map and int(closures_map[d_iso].get('Count_As_Off') or 0):
                already_off += 1
                used_iso_weeks.add(d_obj.isocalendar()[:2])
        emp_pinned_info[eid] = (already_off, pinned_indices, used_iso_weeks)

    # Process smallest (station, shift) cohorts first so 2-person Opening teams lock disjoint weekdays first
    by_st_shift = {}
    for emp in employees:
        st_name = _clean(emp.get('Station'), 'Barista')
        sc_blk = block_shift.get(emp['Emp_ID'], work_shifts[0]['Shift_Code'])
        by_st_shift.setdefault((st_name, sc_blk), []).append(emp)

    chosen_off_days = {}
    sorted_groups = sorted(by_st_shift.items(), key=lambda kv: (len(kv[1]), _station_sort_key(kv[0][0]), kv[0][1]))

    for (st_name, sc_blk), grp_emps in sorted_groups:
        s_key = (st_name, sc_blk)
        for idx_g, emp in enumerate(grp_emps):
            eid = emp['Emp_ID']
            is_pt = (_clean(emp.get('Employment_Type'), '').lower() == 'part-timer')
            want_offs = max(offs_in_range, round(n_days * 3 / 7.0)) if is_pt else offs_in_range
            already_off, pinned_indices, used_iso_weeks = emp_pinned_info[eid]
            need_more = max(0, want_offs - already_off)
            picked = set()
            emp_weeks = set(used_iso_weeks)

            if allowed_off_indices and need_more > 0:
                cands = [i for i in allowed_off_indices if i not in pinned_indices]
                for pick_round in range(need_more):
                    avail = [i for i in cands if i not in picked]
                    if not avail:
                        break
                    # Rank every candidate day:
                    #   1) Minimum staff ALREADY off on this exact (station, shift) -> guarantees 0 overlap for 2+ staff shifts!
                    #   2) Spread across distinct ISO weeks (1 off in Week 1, 1 off in Week 2)
                    #   3) Avoid back-to-back consecutive OFF days
                    #   4) Minimum total staff off across the entire station on that day
                    #   5) Fair rotation tie-breaker across cutoffs
                    def _day_score(day_i):
                        d_o = range_dates[day_i]
                        wk_k = d_o.isocalendar()[:2]
                        sh_ld = shift_off_load[s_key].get(day_i, 0)
                        wk_pen = 1 if wk_k in emp_weeks else 0
                        adj_pen = 1 if any(abs(day_i - p) <= 1 for p in picked) else 0
                        st_ld = station_off_load[st_name].get(day_i, 0)
                        rot_tie = (day_i + idx_g + wk_seed + pick_round) % max(1, len(range_dates))
                        return (sh_ld, wk_pen, adj_pen, st_ld, rot_tie)

                    best_i = min(avail, key=_day_score)
                    picked.add(best_i)
                    emp_weeks.add(range_dates[best_i].isocalendar()[:2])
                    shift_off_load[s_key][best_i] = shift_off_load[s_key].get(best_i, 0) + 1
                    station_off_load[st_name][best_i] = station_off_load[st_name].get(best_i, 0) + 1

            chosen_off_days[eid] = picked

    # 3. Assemble final grid day-by-day
    assigned = {emp['Emp_ID']: {} for emp in employees}
    last_end = {}
    for emp in employees:
        eid = emp['Emp_ID']
        p_code = prev_day_sched.get(eid)
        if p_code and p_code in templates_map and not int(templates_map[p_code].get('Is_Off') or 0):
            p_in = _combine_dt(prev_d_iso, templates_map[p_code]['Start_Time'])
            last_end[eid] = _combine_dt(prev_d_iso, templates_map[p_code]['End_Time'], next_day_if_before=p_in)
        else:
            last_end[eid] = None

    def _safe_after_dt(prev_dt, d_iso, cand_code):
        if not prev_dt:
            return True
        t = templates_map.get(cand_code)
        if not t or not t.get('Start_Time'):
            return True
        c_in = _combine_dt(d_iso, t['Start_Time'])
        if not c_in:
            return True
        return ((c_in - prev_dt).total_seconds() / 3600.0) >= min_gap_hrs

    for day_i, d_obj in enumerate(range_dates):
        d_iso = d_obj.strftime('%Y-%m-%d')
        day_st_counts = {st: {t['Shift_Code']: 0 for t in work_shifts} for st in by_station}
        day_global_counts = {t['Shift_Code']: 0 for t in work_shifts}

        for emp in employees:
            eid = emp['Emp_ID']
            st = _clean(emp.get('Station'), 'Barista')

            pin_code = locked_pins.get((eid, d_iso))
            if pin_code == 'LEAVE':
                chosen = 'LEAVE'
            elif d_iso in closures_map:
                chosen = 'CLOSED'
            elif pin_code:
                chosen = pin_code
            elif (not overwrite_existing) and (existing_grid.get(eid) or {}).get(d_iso):
                chosen = existing_grid[eid][d_iso]
            elif day_i in chosen_off_days.get(eid, set()):
                chosen = 'OFF'
            else:
                primary = block_shift.get(eid, work_shifts[0]['Shift_Code'])
                elig = _eligible_shifts_for(emp)
                if not allow_daily_mixing:
                    if _safe_after_dt(last_end.get(eid), d_iso, primary):
                        chosen = primary
                    else:
                        safe_alt = next((t['Shift_Code'] for t in elig if _safe_after_dt(last_end.get(eid), d_iso, t['Shift_Code'])), primary)
                        chosen = safe_alt
                else:
                    best_c = primary
                    best_s = (999, 999, 999.0)
                    for t in elig:
                        sc = t['Shift_Code']
                        clopen_p = 0 if _safe_after_dt(last_end.get(eid), d_iso, sc) else 100
                        st_q = _station_quota_for(st, sc)
                        if st_q is not None:
                            have_sc = day_st_counts[st].get(sc, 0)
                            q_p = 0 if (st_q - have_sc) > 0 else 10
                            bal_p = have_sc / max(1, st_q)
                        else:
                            have_sc = day_global_counts.get(sc, 0)
                            q_p = 0 if (quotas.get(sc, 0) - have_sc) > 0 else 10
                            bal_p = have_sc / max(1, quotas.get(sc, 1))
                        if (clopen_p, q_p, bal_p) < best_s:
                            best_s = (clopen_p, q_p, bal_p)
                            best_c = sc
                    chosen = best_c

            assigned[eid][d_iso] = chosen
            if chosen in day_global_counts:
                day_global_counts[chosen] += 1
                day_st_counts[st][chosen] = day_st_counts[st].get(chosen, 0) + 1

            t_ch = templates_map.get(chosen)
            if t_ch and not int(t_ch.get('Is_Off') or 0) and t_ch.get('Start_Time'):
                c_in = _combine_dt(d_iso, t_ch['Start_Time'])
                last_end[eid] = _combine_dt(d_iso, t_ch['End_Time'], next_day_if_before=c_in)
            else:
                last_end[eid] = None

    return assigned


# ==============================================================================
# MAIN STAFF & HR ROUTE (PHASE 1.5)
# ==============================================================================
@staff_hr_bp.route('/portal/<username>/staff', methods=['GET', 'POST'])
def staff_hr_home(username):
    guard = _guard_hr_access(username)
    if guard:
        return guard
    username = username.lower().strip()

    is_post = (request.method == 'POST')
    active_tab = _clean((request.form.get('return_tab') if is_post else None) or request.args.get('tab'), 'roster').lower()
    if active_tab not in ('roster', 'schedule', 'dtr', 'holidays', 'payroll'):
        active_tab = 'roster'

    conn = _get_conn(username)
    ensure_hr_tables(conn)

    today = date.today()
    today_iso = today.strftime('%Y-%m-%d')
    actor = _clean(session.get('staff_username'), username)

    sched_start_param = _clean((request.form.get('return_sched_start') if is_post else None) or request.args.get('sched_start'), '')
    sched_end_param = _clean((request.form.get('return_sched_end') if is_post else None) or request.args.get('sched_end'), '')
    week_param = _clean((request.form.get('return_week') if is_post else None) or request.args.get('week'), '')
    range_start, range_end = _resolve_schedule_range(sched_start_param, sched_end_param, week_param, today)
    sched_start_iso = range_start.strftime('%Y-%m-%d')
    sched_end_iso = range_end.strftime('%Y-%m-%d')

    dtr_ref_param = _clean((request.form.get('return_cutoff_ref') if is_post else None) or request.args.get('cutoff_ref'), '')
    dtr_ref_dt = _parse_iso_date(dtr_ref_param) or today
    dtr_ref_iso = dtr_ref_dt.strftime('%Y-%m-%d')

    if request.method == 'POST':
        action = _clean(request.form.get('action_type'), '')
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        extra_nav = {'sched_start': sched_start_iso, 'sched_end': sched_end_iso, 'cutoff_ref': dtr_ref_iso}

        try:
            cur = conn.cursor()
            settings = load_hr_settings(cur)

            # ------------------------------------------------------------------
            # 1. STORE HR SETTINGS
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
                cur.execute(
                    "INSERT OR REPLACE INTO HR_Settings (Setting_Key, Setting_Value) VALUES ('auto_withholding_tax', ?)",
                    ('1' if request.form.get('auto_withholding_tax') == 'yes' else '0',)
                )
                conn.commit()
                return _hr_redir(username, tab=active_tab, msg='Saved HR Cutoff, Scheduling, Payroll & 2026 PH Statutory Settings.', extra=extra_nav)

            # ------------------------------------------------------------------
            # 2. ROSTER CRUD (WITH GOV IDs + FIXED SHIFT LOCK + EXPANDED STATIONS)
            # ------------------------------------------------------------------
            elif action in ('add_employee', 'edit_employee'):
                emp_id = _clean(request.form.get('emp_id'), '')
                full_name = _clean(request.form.get('full_name'), '')
                display_name = _clean(request.form.get('display_name'), '') or (full_name.split()[0] if full_name else '')
                utak_name = _clean(request.form.get('utak_name'), '') or display_name
                station = _clean(request.form.get('station'), 'Barista') or 'Barista'
                custom_st = _clean(request.form.get('custom_station'), '')
                if station == '__CUSTOM__' and custom_st:
                    station = custom_st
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
                if 'ded_flags_present' in request.form:
                    ded_sss = 1 if request.form.get('deduct_sss') == 'yes' else 0
                    ded_ph = 1 if request.form.get('deduct_philhealth') == 'yes' else 0
                    ded_hdmf = 1 if request.form.get('deduct_pagibig') == 'yes' else 0
                    ded_wht = 1 if request.form.get('deduct_wht') == 'yes' else 0
                else:
                    ded_sss = ded_ph = ded_hdmf = ded_wht = 1
                hire_date = _clean(request.form.get('hire_date'), '')
                health_exp = _clean(request.form.get('health_cert_expiry'), '')
                sss_no = _clean(request.form.get('sss_no'), '')
                ph_no = _clean(request.form.get('philhealth_no'), '')
                hdmf_no = _clean(request.form.get('pagibig_no'), '')
                tin_no = _clean(request.form.get('tin_no'), '')
                contact = _clean(request.form.get('contact_no'), '')
                fixed_shift = _clean(request.form.get('fixed_shift_code'), '').upper()
                notes = _clean(request.form.get('notes'), '')

                if not full_name:
                    return _hr_redir(username, tab='roster', error='Employee Full Name is required.', extra=extra_nav)

                if action == 'add_employee':
                    emp_id = _next_seq_id(cur, 'HR_Employees', 'Emp_ID', 'EMP-', pad=3)
                    cur.execute("""
                        INSERT INTO HR_Employees (
                            Emp_ID, Full_Name, Display_Name, Utak_Name, Station, Position, Employment_Type,
                            Pay_Basis, Base_Rate, Allowance_Per_Cutoff, Statutory_Mode, Statutory_Cutoff,
                            Custom_SSS, Custom_PhilHealth, Custom_PagIBIG,
                            Deduct_SSS, Deduct_PhilHealth, Deduct_PagIBIG, Deduct_WHT,
                            Hire_Date, Health_Cert_Expiry,
                            SSS_No, PhilHealth_No, PagIBIG_No, TIN_No, Contact_No, Fixed_Shift_Code,
                            Status, Termination_Date, Notes, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Active', '', ?, ?, ?)
                    """, (
                        emp_id, full_name, display_name, utak_name, station, position, emp_type,
                        pay_basis, base_rate, allowance, stat_mode, stat_cutoff,
                        c_sss, c_ph, c_hdmf, ded_sss, ded_ph, ded_hdmf, ded_wht,
                        hire_date, health_exp,
                        sss_no, ph_no, hdmf_no, tin_no, contact, fixed_shift, notes, now_str, now_str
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
                            Custom_SSS=?, Custom_PhilHealth=?, Custom_PagIBIG=?,
                            Deduct_SSS=?, Deduct_PhilHealth=?, Deduct_PagIBIG=?, Deduct_WHT=?,
                            Hire_Date=?, Health_Cert_Expiry=?,
                            SSS_No=?, PhilHealth_No=?, PagIBIG_No=?, TIN_No=?, Contact_No=?, Fixed_Shift_Code=?,
                            Notes=?, Updated_At=?
                        WHERE Emp_ID=?
                    """, (
                        full_name, display_name, utak_name, station, position, emp_type,
                        pay_basis, base_rate, allowance, stat_mode, stat_cutoff,
                        c_sss, c_ph, c_hdmf, ded_sss, ded_ph, ded_hdmf, ded_wht,
                        hire_date, health_exp,
                        sss_no, ph_no, hdmf_no, tin_no, contact, fixed_shift, notes, now_str, emp_id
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
                cur.execute("DELETE FROM HR_Requests WHERE Emp_ID = ?", (emp_id,))
                cur.execute("DELETE FROM HR_Employees WHERE Emp_ID = ?", (emp_id,))
                conn.commit()
                return _hr_redir(username, tab='roster', msg=f"Removed employee {emp_id} and linked records.", alert_type='warning', extra=extra_nav)

            # ------------------------------------------------------------------
            # 3. SHIFT TEMPLATES (ADD / EDIT / DELETE / LOAD MULTI-STATION PRESETS)
            # ------------------------------------------------------------------
            elif action == 'save_shift_template':
                raw_code = _clean(request.form.get('shift_code'), '').upper()
                code = "".join(c for c in raw_code if c.isalnum() or c in ('_', '-'))[:12]
                sname = _clean(request.form.get('shift_name'), '')
                st_t = _parse_time_to_24h(request.form.get('start_time'))
                en_t = _parse_time_to_24h(request.form.get('end_time'))
                brk = max(0, _i(request.form.get('break_mins'), 60))
                color = _clean(request.form.get('color_hex'), '#3b82f6') or '#3b82f6'
                station_scope = _clean(request.form.get('station_scope'), 'ALL') or 'ALL'
                shift_cat = _clean(request.form.get('shift_category'), 'MID').upper()
                if shift_cat not in ('OPENING', 'MID', 'CLOSING'):
                    shift_cat = 'MID'
                target_hc = max(0, _i(request.form.get('target_headcount'), 2))
                sort_ord = _i(request.form.get('sort_order'), 10)
                extra_nav['open_modal'] = 'shiftTemplatesModal'
                if not code or not sname:
                    return _hr_redir(username, tab='schedule', error='Shift Code and Shift Name are required.', extra=extra_nav)
                if code in ('OFF', 'LEAVE', 'CLOSED'):
                    return _hr_redir(username, tab='schedule', error=f"'{code}' is a reserved system code.", extra=extra_nav)

                cur.execute("""
                    INSERT INTO HR_Shift_Templates (
                        Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                        Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order,
                        Station_Scope, Shift_Category, Target_Headcount, Is_System
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?, ?, ?, 0)
                    ON CONFLICT(Shift_Code) DO UPDATE SET
                        Shift_Name=excluded.Shift_Name, Start_Time=excluded.Start_Time, End_Time=excluded.End_Time,
                        Break_Mins=excluded.Break_Mins, Color_Hex=excluded.Color_Hex,
                        Station_Scope=excluded.Station_Scope, Shift_Category=excluded.Shift_Category,
                        Target_Headcount=excluded.Target_Headcount, Sort_Order=excluded.Sort_Order
                """, (code, sname, st_t, en_t, brk, color, sort_ord, station_scope, shift_cat, target_hc))
                conn.commit()
                dur_warn = ''
                a_type = 'success'
                dt_s = _combine_dt('2027-01-01', st_t)
                dt_e = _combine_dt('2027-01-01', en_t, next_day_if_before=dt_s)
                if dt_s and dt_e:
                    hrs_span = (dt_e - dt_s).total_seconds() / 3600.0
                    if hrs_span > 14.0:
                        dur_warn = f" ⚠ Warning: That spans {hrs_span:.1f} hrs — double-check AM vs PM!"
                        a_type = 'warning'
                return _hr_redir(username, tab='schedule', msg=f"Saved shift template '{code} — {sname}' ({_fmt_12h(st_t)} – {_fmt_12h(en_t)}).{dur_warn}", alert_type=a_type, extra=extra_nav)

            elif action == 'delete_shift_template':
                extra_nav['open_modal'] = 'shiftTemplatesModal'
                code = _clean(request.form.get('shift_code'), '').upper()
                cur.execute("SELECT Is_System FROM HR_Shift_Templates WHERE Shift_Code = ?", (code,))
                row = cur.fetchone()
                if not row:
                    return _hr_redir(username, tab='schedule', error=f"Shift template '{code}' was not found.", extra=extra_nav)
                if int(row['Is_System'] or 0) or code in ('OFF', 'LEAVE', 'CLOSED'):
                    return _hr_redir(username, tab='schedule', error='Cannot delete reserved system shift codes (OFF / LEAVE / CLOSED).', extra=extra_nav)
                cur.execute("DELETE FROM HR_Shift_Templates WHERE Shift_Code = ?", (code,))
                cur.execute("UPDATE HR_Employees SET Fixed_Shift_Code = '' WHERE Fixed_Shift_Code = ?", (code,))
                cur.execute("UPDATE HR_Schedules SET Shift_Code = 'OFF', Is_Locked = 0 WHERE Shift_Code = ?", (code,))
                cleared_cells = cur.rowcount or 0
                conn.commit()
                cl_note = f" ({cleared_cells} scheduled cell(s) reset to OFF)" if cleared_cells else ""
                return _hr_redir(username, tab='schedule', msg=f"Deleted shift template '{code}'{cl_note}.", alert_type='warning', extra=extra_nav)

            elif action == 'load_multi_shift_presets':
                extra_nav['open_modal'] = 'shiftTemplatesModal'
                for row in MULTI_STATION_PRESETS:
                    cur.execute("""
                        INSERT INTO HR_Shift_Templates (
                            Shift_Code, Shift_Name, Start_Time, End_Time, Break_Mins, Color_Hex,
                            Req_Barista, Req_Kitchen, Req_FOH, Req_Lead, Is_Off, Sort_Order,
                            Station_Scope, Shift_Category, Target_Headcount, Is_System
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(Shift_Code) DO UPDATE SET
                            Shift_Name=excluded.Shift_Name, Start_Time=excluded.Start_Time, End_Time=excluded.End_Time,
                            Break_Mins=excluded.Break_Mins, Color_Hex=excluded.Color_Hex,
                            Station_Scope=excluded.Station_Scope, Shift_Category=excluded.Shift_Category,
                            Target_Headcount=excluded.Target_Headcount, Sort_Order=excluded.Sort_Order
                    """, row)
                conn.commit()
                return _hr_redir(username, tab='schedule', msg='Loaded Cafe + Kitchen Multi-Shift Presets (K-OPEN 7AM, B-OPEN 10AM, MID-1 11AM, MID-2 1PM, CLOSE 3PM).', extra=extra_nav)

            # ------------------------------------------------------------------
            # 4. STORE CLOSED DATES (OPTIONAL COUNT AS CUTOFF OFF)
            # ------------------------------------------------------------------
            elif action == 'add_store_closure':
                c_date = _clean(request.form.get('closure_date'), '')
                reason = _clean(request.form.get('reason'), 'Store Closed') or 'Store Closed'
                count_off = 1 if request.form.get('count_as_off') == 'yes' else 0
                if not _parse_iso_date(c_date):
                    return _hr_redir(username, tab='schedule', error='Valid Closure Date is required.', extra=extra_nav)

                cur.execute("""
                    INSERT OR REPLACE INTO HR_Store_Closures (Closure_Date, Reason, Count_As_Off, Created_By, Created_At)
                    VALUES (?, ?, ?, ?, ?)
                """, (c_date, reason, count_off, actor, now_str))

                # Mark active employees as CLOSED on that date (preserving approved LEAVE if any)
                cur.execute("SELECT Emp_ID FROM HR_Employees WHERE Status = 'Active'")
                for r in cur.fetchall():
                    eid = r['Emp_ID']
                    cur.execute("SELECT Shift_Code FROM HR_Schedules WHERE Emp_ID = ? AND Work_Date = ?", (eid, c_date))
                    ex = cur.fetchone()
                    if ex and ex['Shift_Code'] == 'LEAVE':
                        continue
                    cur.execute("""
                        INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Notes)
                        VALUES (?, ?, 'CLOSED', ?)
                        ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code='CLOSED', Notes=excluded.Notes
                    """, (eid, c_date, f"Store Closed: {reason}"))
                conn.commit()
                cnt_lbl = 'Counts toward cutoff OFF quota' if count_off else 'Does NOT consume regular OFF quota'
                extra_nav['open_modal'] = 'closuresModal'
                return _hr_redir(username, tab='schedule', msg=f"Marked {c_date} as STORE CLOSED ({reason}) — {cnt_lbl}.", extra=extra_nav)

            elif action == 'delete_store_closure':
                c_date = _clean(request.form.get('closure_date'), '')
                cur.execute("DELETE FROM HR_Store_Closures WHERE Closure_Date = ?", (c_date,))
                cur.execute("DELETE FROM HR_Schedules WHERE Work_Date = ? AND Shift_Code = 'CLOSED'", (c_date,))
                conn.commit()
                extra_nav['open_modal'] = 'closuresModal'
                return _hr_redir(username, tab='schedule', msg=f"Removed Store Closure on {c_date}.", alert_type='warning', extra=extra_nav)

            # ------------------------------------------------------------------
            # 5. LEAVES, DAY-OFF & SHIFT-SWAP REQUESTS (WITH PAID/UNPAID FLAG)
            # ------------------------------------------------------------------
            elif action == 'add_request':
                emp_id = _clean(request.form.get('emp_id'), '')
                req_type = _clean(request.form.get('req_type'), 'LEAVE').upper()
                s_date = _clean(request.form.get('req_start_date'), '')
                e_date = _clean(request.form.get('req_end_date'), '') or s_date
                shift_code = _clean(request.form.get('req_shift_code'), '').upper()
                leave_type = _clean(request.form.get('leave_type'), 'SIL / Paid Vacation Leave')
                is_paid = 1 if request.form.get('is_paid', '1') in ('1', 'yes', 'true', 'paid') else 0
                swap_emp = _clean(request.form.get('swap_with_emp_id'), '')
                reason = _clean(request.form.get('reason'), '')
                auto_approve = (request.form.get('auto_approve') == 'yes')

                if not emp_id or not _parse_iso_date(s_date):
                    return _hr_redir(username, tab='schedule', error='Employee and valid Start Date are required.', extra=extra_nav)
                if not _parse_iso_date(e_date):
                    e_date = s_date
                if req_type not in ('LEAVE', 'DAY_OFF', 'SHIFT_PREF', 'SHIFT_SWAP'):
                    req_type = 'LEAVE'

                req_id = _next_seq_id(cur, 'HR_Requests', 'Req_ID', 'REQ-', pad=4)
                status_val = 'Approved' if auto_approve else 'Pending'
                decided_by = actor if auto_approve else ''
                cur.execute("""
                    INSERT INTO HR_Requests (
                        Req_ID, Emp_ID, Req_Type, Start_Date, End_Date, Shift_Code,
                        Leave_Type, Is_Paid, Swap_With_Emp_ID, Reason, Status, Decided_By, Created_At, Updated_At
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    req_id, emp_id, req_type, s_date, e_date, shift_code,
                    leave_type, is_paid, swap_emp, reason, status_val, decided_by, now_str, now_str
                ))
                if auto_approve:
                    _apply_approved_request_to_schedule(cur, {
                        'Req_ID': req_id, 'Emp_ID': emp_id, 'Req_Type': req_type,
                        'Start_Date': s_date, 'End_Date': e_date, 'Shift_Code': shift_code,
                        'Leave_Type': leave_type, 'Is_Paid': is_paid, 'Swap_With_Emp_ID': swap_emp,
                    })
                conn.commit()
                return _hr_redir(
                    username, tab='schedule',
                    msg=f"Logged {req_type} request {req_id} ({status_val})" + (' & locked onto schedule.' if auto_approve else '.'),
                    extra={**extra_nav, 'open_modal': 'requestsModal'}
                )

            elif action == 'decide_request':
                req_id = _clean(request.form.get('req_id'), '')
                decision = _clean(request.form.get('decision'), 'Approved')
                if decision not in ('Approved', 'Declined'):
                    decision = 'Approved'
                cur.execute("SELECT * FROM HR_Requests WHERE Req_ID = ?", (req_id,))
                row = cur.fetchone()
                if not row:
                    return _hr_redir(username, tab='schedule', error='Request not found.', extra=extra_nav)
                cur.execute(
                    "UPDATE HR_Requests SET Status = ?, Decided_By = ?, Updated_At = ? WHERE Req_ID = ?",
                    (decision, actor, now_str, req_id)
                )
                if decision == 'Approved':
                    _apply_approved_request_to_schedule(cur, dict(row))
                conn.commit()
                return _hr_redir(
                    username, tab='schedule',
                    msg=f"{decision} request {req_id}." + (' Schedule updated & pinned.' if decision == 'Approved' else ''),
                    alert_type=('success' if decision == 'Approved' else 'warning'),
                    extra={**extra_nav, 'open_modal': 'requestsModal'}
                )

            elif action == 'delete_request':
                req_id = _clean(request.form.get('req_id'), '')
                cur.execute("DELETE FROM HR_Requests WHERE Req_ID = ?", (req_id,))
                conn.commit()
                extra_nav['open_modal'] = 'requestsModal'
                return _hr_redir(username, tab='schedule', msg=f"Deleted request {req_id}.", alert_type='warning', extra=extra_nav)

            # ------------------------------------------------------------------
            # 6. SAVE CUSTOM RANGE SCHEDULE & BLOCK-ROTATION AUTO-GENERATOR
            # ------------------------------------------------------------------
            elif action == 'save_range_schedule':
                cur.execute("SELECT Emp_ID FROM HR_Employees WHERE Status = 'Active'")
                active_eids = [r['Emp_ID'] for r in cur.fetchall()]
                range_dates = [range_start + timedelta(days=i) for i in range((range_end - range_start).days + 1)]
                saved_cells = 0
                locked_cnt = 0
                for eid in active_eids:
                    for d_obj in range_dates:
                        d_iso = d_obj.strftime('%Y-%m-%d')
                        field = f"sched_{eid}_{d_iso}"
                        if field in request.form:
                            sc = _clean(request.form.get(field), 'OFF').upper()
                            lk = 1 if _clean(request.form.get(f"lock_{eid}_{d_iso}"), '0') == '1' else 0
                            if lk:
                                locked_cnt += 1
                            cur.execute("""
                                INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Is_Locked)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET
                                    Shift_Code = excluded.Shift_Code,
                                    Is_Locked = excluded.Is_Locked
                            """, (eid, d_iso, sc, lk))
                            saved_cells += 1
                conn.commit()
                lk_txt = f", {locked_cnt} locked cell(s) protected" if locked_cnt else ""
                return _hr_redir(username, tab='schedule', msg=f"Saved schedule ({sched_start_iso} to {sched_end_iso}, {saved_cells} cells{lk_txt}).", extra=extra_nav)

            elif action == 'unlock_range_schedule':
                cur.execute("UPDATE HR_Schedules SET Is_Locked = 0 WHERE Work_Date >= ? AND Work_Date <= ?", (sched_start_iso, sched_end_iso))
                conn.commit()
                return _hr_redir(username, tab='schedule', msg=f"Unlocked all cells from {sched_start_iso} to {sched_end_iso}.", alert_type='warning', extra=extra_nav)

            elif action == 'auto_generate_schedule':
                g_start, g_end = _resolve_schedule_range(
                    request.form.get('gen_start_date'), request.form.get('gen_end_date'), '', today
                )
                g_start_iso = g_start.strftime('%Y-%m-%d')
                g_end_iso = g_end.strftime('%Y-%m-%d')
                extra_nav['sched_start'] = g_start_iso
                extra_nav['sched_end'] = g_end_iso

                gen_dates = [g_start + timedelta(days=i) for i in range((g_end - g_start).days + 1)]
                peak_raw = request.form.getlist('peak_days[]')
                peak_weekdays = {int(x) for x in peak_raw if str(x).isdigit()}
                allow_daily_mixing = (request.form.get('allow_daily_mixing') == 'yes')
                overwrite_existing = (_clean(request.form.get('overlap_mode'), 'overwrite') == 'overwrite')
                offs_in_range_raw = _clean(request.form.get('offs_in_range'), '')
                offs_in_range = _i(offs_in_range_raw, 1) if offs_in_range_raw != '' else None

                cur.execute("SELECT * FROM HR_Employees WHERE Status = 'Active' ORDER BY Station ASC, Display_Name ASC")
                active_emps = [dict(r) for r in cur.fetchall()]
                cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Sort_Order ASC, Shift_Code ASC")
                tmpls = [dict(r) for r in cur.fetchall()]

                # Save updated Per-Station x Per-Shift Matrix (sq::<station>::<shift_code>) or flat fallback
                shift_quotas = {}
                station_quotas = {}
                active_station_names = sorted(list({_clean(e.get('Station'), 'Barista') for e in active_emps}), key=_station_sort_key)

                has_sq_inputs = any(k.startswith('sq::') for k in request.form.keys())
                for t in tmpls:
                    if int(t.get('Is_Off') or 0):
                        continue
                    sc = t['Shift_Code']
                    if has_sq_inputs:
                        # Preserve any existing quotas for stations not currently active, update all active stations
                        try:
                            st_json_map = json.loads(_clean(t.get('Station_Quotas_JSON'), '{}') or '{}')
                            if not isinstance(st_json_map, dict):
                                st_json_map = {}
                        except Exception:
                            st_json_map = {}
                        for st_nm in active_station_names:
                            f_key = f"sq::{st_nm}::{sc}"
                            if f_key in request.form:
                                qv = max(0, _i(request.form.get(f_key), 0))
                                st_json_map[st_nm] = qv
                                station_quotas.setdefault(st_nm, {})[sc] = qv
                        sum_q = sum(max(0, _i(v, 0)) for k_st, v in st_json_map.items() if k_st in active_station_names)
                        shift_quotas[sc] = sum_q
                        t['Target_Headcount'] = sum_q
                        t['Station_Quotas_JSON'] = json.dumps(st_json_map)
                        cur.execute(
                            "UPDATE HR_Shift_Templates SET Target_Headcount = ?, Station_Quotas_JSON = ? WHERE Shift_Code = ?",
                            (sum_q, t['Station_Quotas_JSON'], sc)
                        )
                    else:
                        q_field = f"quota::{sc}"
                        if q_field in request.form:
                            q_val = max(0, _i(request.form.get(q_field), int(t.get('Target_Headcount') or 2)))
                            shift_quotas[sc] = q_val
                            cur.execute("UPDATE HR_Shift_Templates SET Target_Headcount = ? WHERE Shift_Code = ?", (q_val, sc))
                            t['Target_Headcount'] = q_val

                # Previous period primary shift (for clean Block Rotation) + Previous day shift (for Clopening safety)
                prev_start = (g_start - timedelta(days=10)).strftime('%Y-%m-%d')
                prev_day_iso = (g_start - timedelta(days=1)).strftime('%Y-%m-%d')
                cur.execute(
                    "SELECT Emp_ID, Work_Date, Shift_Code FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
                    (prev_start, prev_day_iso)
                )
                prev_counts = {}
                prev_day_sched = {}
                for r in cur.fetchall():
                    eid, wd, sc = r['Emp_ID'], r['Work_Date'], r['Shift_Code']
                    if sc not in ('OFF', 'LEAVE', 'CLOSED'):
                        prev_counts.setdefault(eid, {})
                        prev_counts[eid][sc] = prev_counts[eid].get(sc, 0) + 1
                    if wd == prev_day_iso:
                        prev_day_sched[eid] = sc
                prev_primary_shift = {
                    eid: max(cnts.items(), key=lambda kv: kv[1])[0]
                    for eid, cnts in prev_counts.items() if cnts
                }

                # Store closures & Approved Request pins inside range
                cur.execute("SELECT * FROM HR_Store_Closures WHERE Closure_Date >= ? AND Closure_Date <= ?", (g_start_iso, g_end_iso))
                closures_map = {r['Closure_Date']: dict(r) for r in cur.fetchall()}

                cur.execute("""
                    SELECT * FROM HR_Requests
                    WHERE Status = 'Approved' AND End_Date >= ? AND Start_Date <= ?
                """, (g_start_iso, g_end_iso))
                locked_pins = {}
                for req in [dict(r) for r in cur.fetchall()]:
                    rt = _clean(req.get('Req_Type'), 'LEAVE').upper()
                    if rt not in ('LEAVE', 'DAY_OFF', 'SHIFT_PREF'):
                        continue
                    rs = max(g_start, _parse_iso_date(req['Start_Date']) or g_start)
                    re_d = min(g_end, _parse_iso_date(req['End_Date']) or rs)
                    pin_sc = 'LEAVE' if rt == 'LEAVE' else ('OFF' if rt == 'DAY_OFF' else _clean(req.get('Shift_Code'), 'OPEN').upper())
                    dc = rs
                    while dc <= re_d:
                        locked_pins[(req['Emp_ID'], dc.strftime('%Y-%m-%d'))] = pin_sc
                        dc += timedelta(days=1)

                # Existing schedule cells inside range (for Keep-Existing mode AND Direct Cell Locks!)
                cur.execute(
                    "SELECT Emp_ID, Work_Date, Shift_Code, COALESCE(Is_Locked, 0) AS Is_Locked FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
                    (g_start_iso, g_end_iso)
                )
                existing_grid = {}
                manual_locks_kept = 0
                for r in cur.fetchall():
                    existing_grid.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r['Shift_Code']
                    if int(r['Is_Locked'] or 0) == 1 and (r['Emp_ID'], r['Work_Date']) not in locked_pins:
                        locked_pins[(r['Emp_ID'], r['Work_Date'])] = r['Shift_Code']
                        manual_locks_kept += 1

                generated = generate_block_rotated_schedule(
                    employees=active_emps, range_dates=gen_dates, templates_list=tmpls,
                    prev_primary_shift=prev_primary_shift, prev_day_sched=prev_day_sched,
                    closures_map=closures_map, locked_pins=locked_pins, existing_grid=existing_grid,
                    settings=settings, peak_weekdays=peak_weekdays, shift_quotas=shift_quotas,
                    station_quotas=(station_quotas if has_sq_inputs else None),
                    allow_daily_mixing=allow_daily_mixing, overwrite_existing=overwrite_existing,
                    offs_in_range=offs_in_range
                )

                for eid, day_map in generated.items():
                    for d_iso, sc in day_map.items():
                        cur.execute("""
                            INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code)
                            VALUES (?, ?, ?)
                            ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET Shift_Code = excluded.Shift_Code
                        """, (eid, d_iso, sc))
                conn.commit()
                mode_lbl = 'Daily Mixing' if allow_daily_mixing else 'Block Rotation (1 consistent shift per staff)'
                lk_note = f" Kept {manual_locks_kept} locked cell(s) untouched." if manual_locks_kept else ""
                return _hr_redir(
                    username, tab='schedule',
                    msg=f"Generated {len(gen_dates)}-day schedule ({g_start_iso} to {g_end_iso}) using {mode_lbl}.{lk_note} Approved leaves, store closures & peak-day rules respected.",
                    extra=extra_nav
                )

            # ------------------------------------------------------------------
            # 7. DTR: MANUAL ENTRY, PRE-FILL FROM SCHEDULE & UTAK CSV IMPORT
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
                cs_iso, ce_iso = c_start.strftime('%Y-%m-%d'), c_end.strftime('%Y-%m-%d')
                cur.execute("SELECT Holiday_Date, Holiday_Type FROM HR_Holidays WHERE Holiday_Date >= ? AND Holiday_Date <= ?", (cs_iso, ce_iso))
                hol_type_map = {r['Holiday_Date']: r['Holiday_Type'] for r in cur.fetchall()}
                cur.execute("""
                    SELECT s.Emp_ID, s.Work_Date, s.Shift_Code, s.Notes AS Sched_Notes,
                           t.Start_Time, t.End_Time, t.Break_Mins, t.Is_Off
                    FROM HR_Schedules s
                    JOIN HR_Employees e ON e.Emp_ID = s.Emp_ID AND e.Status = 'Active'
                    JOIN HR_Shift_Templates t ON t.Shift_Code = s.Shift_Code
                    WHERE s.Work_Date >= ? AND s.Work_Date <= ?
                """, (cs_iso, ce_iso))
                rows = [dict(r) for r in cur.fetchall()]
                inserted = 0
                for r in rows:
                    cur.execute("SELECT 1 FROM HR_Attendance_DTR WHERE Emp_ID = ? AND Work_Date = ?", (r['Emp_ID'], r['Work_Date']))
                    if cur.fetchone():
                        continue
                    sc = r['Shift_Code']
                    if sc == 'LEAVE':
                        st_v = 'Leave'
                        nt_v = _clean(r.get('Sched_Notes'), 'Approved Leave')
                    elif sc == 'CLOSED':
                        st_v = 'Holiday Unworked' if hol_type_map.get(r['Work_Date']) == 'REGULAR' else 'Rest Day'
                        nt_v = _clean(r.get('Sched_Notes'), 'Store Closed')
                    elif int(r['Is_Off'] or 0):
                        st_v = 'Rest Day'
                        nt_v = 'Pre-filled from schedule'
                    else:
                        st_v = 'Present'
                        nt_v = 'Pre-filled from schedule'

                    if st_v == 'Present':
                        m = calculate_dtr_metrics(r['Work_Date'], r['Start_Time'], '', r['End_Time'], r['Break_Mins'], r, settings)
                        cur.execute("""
                            INSERT INTO HR_Attendance_DTR (
                                Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                                Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                                Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Present', 'SCHEDULE', '', ?, ?, ?)
                        """, (
                            r['Emp_ID'], r['Work_Date'], m['time_in'], m['out_date'], m['time_out'], m['break_mins'],
                            m['worked_mins'], m['late_mins'], m['undertime_mins'], m['ot_mins'], m['nsd_mins'],
                            nt_v, actor, now_str
                        ))
                    else:
                        cur.execute("""
                            INSERT INTO HR_Attendance_DTR (
                                Emp_ID, Work_Date, Time_In, Out_Date, Time_Out, Break_Mins,
                                Worked_Mins, Late_Mins, Undertime_Mins, OT_Mins, NSD_Mins,
                                Status, Source, Flag_Note, Notes, Updated_By, Updated_At
                            ) VALUES (?, ?, '', ?, '', 0, 0, 0, 0, 0, 0, ?, 'SCHEDULE', '', ?, ?, ?)
                        """, (r['Emp_ID'], r['Work_Date'], r['Work_Date'], st_v, nt_v, actor, now_str))
                    inserted += 1
                conn.commit()
                return _hr_redir(
                    username, tab='dtr',
                    msg=f"Pre-filled {inserted} DTR row(s) from Schedule for {c_lbl} (including approved leaves & closures).",
                    extra=extra_nav
                )

            elif action == 'stage_utak_csv':
                up_file = request.files.get('utak_csv')
                if not up_file or not up_file.filename:
                    return _hr_redir(username, tab='dtr', error='Select a UTAK Staff Details .csv file to upload.', extra=extra_nav)
                try:
                    parsed = parse_utak_staff_csv(up_file.stream.read())
                except Exception as exc:
                    return _hr_redir(username, tab='dtr', error=f"UTAK CSV Parse Error: {str(exc)}", extra=extra_nav)
                if parsed['total_shifts'] == 0:
                    return _hr_redir(username, tab='dtr', error='No valid shifts were detected in that CSV file.', extra=extra_nav)

                token = uuid.uuid4().hex[:12]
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
                                Fixed_Shift_Code, Status, Notes, Created_At, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, 'Probationary', 'Daily', ?, 0.0, 'EXEMPT', 'SPLIT', 0, 0, 0, '', '', '', 'Active', 'Auto-created from UTAK CSV import', ?, ?)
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

                cur.execute("""
                    SELECT s.Emp_ID, s.Work_Date, t.Start_Time, t.End_Time, t.Break_Mins, t.Is_Off
                    FROM HR_Schedules s
                    JOIN HR_Shift_Templates t ON t.Shift_Code = s.Shift_Code
                """)
                sched_lookup = {(r['Emp_ID'], r['Work_Date']): dict(r) for r in cur.fetchall()}

                imported_cnt = fixed_breaks_cnt = incomplete_cnt = 0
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

                    fix_out = _parse_time_to_24h(request.form.get(f"fix_out::{r_idx}"))
                    if fix_out:
                        t_out = fix_out
                        out_d = ''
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

                    m = calculate_dtr_metrics(w_date, t_in, out_d, t_out, brk_mins, sched_lookup.get((eid, w_date)), settings)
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
            # 8. HOLIDAYS CRUD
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

            from routes.staff_hr_payroll import handle_payroll_post_action
            pay_resp = handle_payroll_post_action(conn, username, action, dtr_ref_dt, actor, extra_nav)
            if pay_resp is not None:
                return pay_resp

            return _hr_redir(username, tab=active_tab, error=f"Unsupported HR action: {action}", extra=extra_nav)
        except Exception as exc:
            conn.rollback()
            return _hr_redir(username, tab=active_tab, error=f"HR Error: {str(exc)}", extra=extra_nav)
        finally:
            conn.close()

    # ==========================================================================
    # GET: ASSEMBLE DATA FOR ALL PHASE 1.5 TABS
    # ==========================================================================
    try:
        cur = conn.cursor()
        settings = load_hr_settings(cur)

        # 1. Roster & Compliance
        cur.execute("SELECT * FROM HR_Employees ORDER BY CASE Status WHEN 'Active' THEN 0 WHEN 'Inactive' THEN 1 ELSE 2 END, Station ASC, Display_Name ASC")
        all_employees = [dict(r) for r in cur.fetchall()]
        active_employees = [e for e in all_employees if e['Status'] == 'Active']
        emp_map = {e['Emp_ID']: e for e in all_employees}
        grouped_active_employees = _group_employees_by_station(active_employees)

        # Build complete station list (standard + any legacy/custom stations in DB)
        all_stations = list(STATIONS)
        for e in all_employees:
            st_v = _clean(e.get('Station'), '')
            if st_v and st_v not in all_stations:
                all_stations.append(st_v)

        compliance_alerts = []
        for e in all_employees:
            e['stat_preview'] = compute_ph_statutory_monthly(e, settings)
            e['probation_flag'] = ''
            e['health_flag'] = ''
            e['gov_ids_count'] = sum(1 for k in ('SSS_No', 'PhilHealth_No', 'PagIBIG_No', 'TIN_No') if _clean(e.get(k), ''))

            if e['Status'] == 'Active':
                if e['Employment_Type'] == 'Probationary' and e.get('Hire_Date'):
                    hd = _parse_iso_date(e['Hire_Date'])
                    if hd:
                        days_in = (today - hd).days
                        if days_in >= 150:
                            e['probation_flag'] = '5-Mo Final Review'
                            compliance_alerts.append({
                                'severity': 'danger', 'badge': 'Regularization Due',
                                'title': f"{e['Full_Name']} — {days_in} days employed (Hired {e['Hire_Date']})",
                                'detail': 'Approaching 180-day DOLE auto-regularization. Complete 5th-month evaluation immediately.'
                            })
                        elif days_in >= 85:
                            e['probation_flag'] = '3-Mo Check-In'
                            compliance_alerts.append({
                                'severity': 'warning', 'badge': '3-Mo Review',
                                'title': f"{e['Full_Name']} — {days_in} days employed",
                                'detail': 'Mid-probationary performance check-in recommended.'
                            })
                if e.get('Health_Cert_Expiry'):
                    exp_d = _parse_iso_date(e['Health_Cert_Expiry'])
                    if exp_d:
                        days_left = (exp_d - today).days
                        if days_left < 0:
                            e['health_flag'] = 'EXPIRED'
                            compliance_alerts.append({
                                'severity': 'danger', 'badge': 'Health Cert Expired',
                                'title': f"{e['Full_Name']} — Expired {abs(days_left)} day(s) ago ({e['Health_Cert_Expiry']})",
                                'detail': 'Food handler must renew LGU Health Certificate (RA 10611).'
                            })
                        elif days_left <= 30:
                            e['health_flag'] = f'Due in {days_left}d'
                            compliance_alerts.append({
                                'severity': 'warning', 'badge': 'Health Cert Renew',
                                'title': f"{e['Full_Name']} — Expires in {days_left} day(s) ({e['Health_Cert_Expiry']})",
                                'detail': 'Schedule LGU Health Certificate renewal before expiry.'
                            })

        cur.execute("SELECT * FROM HR_Utak_Mappings ORDER BY Utak_Name ASC")
        utak_mappings = {r['Utak_Name']: dict(r) for r in cur.fetchall()}

        # 2. Shift Templates + Color Styling + Custom Date Range Grid + Overlap Detection + Closures + Requests
        cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Is_System ASC, Sort_Order ASC, Shift_Code ASC")
        shift_templates = []
        for r in cur.fetchall():
            t = dict(r)
            t['bg_tint'] = _hex_to_rgba(t.get('Color_Hex', '#3b82f6'), 0.22)
            t['print_bg'] = _hex_to_rgba(t.get('Color_Hex', '#3b82f6'), 0.16)
            shift_templates.append(t)
        templates_map = {t['Shift_Code']: t for t in shift_templates}
        work_shift_templates = [t for t in shift_templates if not int(t.get('Is_Off') or 0)]
        shift_colors_json = {
            t['Shift_Code']: {'color': t['Color_Hex'], 'bg': t['bg_tint']}
            for t in shift_templates
        }

        # Build Per-Station x Per-Shift Quota Matrix for the Auto-Generate Modal (with smart defaults if first run)
        saved_sq_map = _parse_station_quotas_from_templates(work_shift_templates)
        station_quotas_matrix = {}
        for grp in grouped_active_employees:
            st_nm = grp['station']
            crew_n = len(grp['employees'])
            station_quotas_matrix[st_nm] = {}
            saved_for_st = saved_sq_map.get(st_nm, {})
            for t in work_shift_templates:
                sc = t['Shift_Code']
                if sc in saved_for_st:
                    station_quotas_matrix[st_nm][sc] = int(saved_for_st[sc])
                else:
                    # Smart initial default: 0 if station doesn't match shift scope, else 1 (capped by crew size)
                    station_quotas_matrix[st_nm][sc] = (min(1, crew_n) if _station_matches_scope(st_nm, t.get('Station_Scope', 'ALL')) else 0)

        range_days_count = (range_end - range_start).days + 1
        range_dates = [range_start + timedelta(days=i) for i in range(range_days_count)]
        prev_day_iso = (range_start - timedelta(days=1)).strftime('%Y-%m-%d')

        sched_cutoff_start, sched_cutoff_end, sched_cutoff_lbl, sched_payout_lbl = get_cutoff_bounds(range_start, settings)
        sc_start_iso = sched_cutoff_start.strftime('%Y-%m-%d')
        sc_end_iso = sched_cutoff_end.strftime('%Y-%m-%d')

        # Closures across cutoff & range
        cur.execute("SELECT * FROM HR_Store_Closures ORDER BY Closure_Date DESC")
        all_closures = [dict(r) for r in cur.fetchall()]
        closures_map = {c['Closure_Date']: c for c in all_closures}

        # Schedule cells across range + cutoff + previous day
        fetch_min = min(prev_day_iso, sc_start_iso, sched_start_iso)
        fetch_max = max(sc_end_iso, sched_end_iso)
        cur.execute(
            "SELECT Emp_ID, Work_Date, Shift_Code, Notes, COALESCE(Is_Locked, 0) AS Is_Locked FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
            (fetch_min, fetch_max)
        )
        sched_grid = {}
        sched_notes_grid = {}
        locked_grid = {}
        locked_cells_count = 0
        prev_day_sched = {}
        cutoff_offs_map = {e['Emp_ID']: 0 for e in active_employees}
        outside_range_offs_map = {e['Emp_ID']: 0 for e in active_employees}
        overlap_dates_set = set()

        for r in cur.fetchall():
            eid, wd, sc = r['Emp_ID'], r['Work_Date'], r['Shift_Code']
            if sched_start_iso <= wd <= sched_end_iso:
                sched_grid.setdefault(eid, {})[wd] = sc
                if r['Notes']:
                    sched_notes_grid.setdefault(eid, {})[wd] = r['Notes']
                if int(r['Is_Locked'] or 0) == 1:
                    locked_grid.setdefault(eid, {})[wd] = True
                    locked_cells_count += 1
                overlap_dates_set.add(wd)
            if wd == prev_day_iso:
                prev_day_sched[eid] = sc
            if sc_start_iso <= wd <= sc_end_iso and eid in cutoff_offs_map:
                counts_off = False
                if sc == 'OFF':
                    counts_off = True
                elif sc == 'CLOSED':
                    cl_obj = closures_map.get(wd)
                    if cl_obj and int(cl_obj.get('Count_As_Off') or 0):
                        counts_off = True
                if counts_off:
                    cutoff_offs_map[eid] += 1
                    if not (sched_start_iso <= wd <= sched_end_iso):
                        outside_range_offs_map[eid] += 1

        overlap_dates = sorted(list(overlap_dates_set))

        clopening_cells, clopening_alerts, offs_alerts, headcount_alerts = analyze_schedule_warnings(
            active_employees, range_dates, sched_grid, templates_map, cutoff_offs_map, prev_day_sched, closures_map, settings
        )

        # Daily per-shift headcount summary for UI & print footer
        daily_shift_counts = {}
        for d_obj in range_dates:
            d_iso = d_obj.strftime('%Y-%m-%d')
            daily_shift_counts[d_iso] = {
                t['Shift_Code']: sum(1 for e in active_employees if (sched_grid.get(e['Emp_ID']) or {}).get(d_iso) == t['Shift_Code'])
                for t in work_shift_templates
            }
            daily_shift_counts[d_iso]['_WORKING'] = sum(daily_shift_counts[d_iso].values())

        prev_d_obj = range_start - timedelta(days=1)
        st_quotas_live = _parse_station_quotas_from_templates(work_shift_templates)
        live_sched_ctx = {
            'quick_cell_url': f"/portal/{username}/staff/schedule/quick_cell",
            'min_rest_gap_hours': float(settings.get('min_rest_gap_hours', 10.0)),
            'target_offs': int(settings.get('target_offs_per_cutoff', 2)),
            'cutoff_start_iso': sc_start_iso,
            'cutoff_end_iso': sc_end_iso,
            'prev_date_iso': prev_day_iso,
            'prev_date_label': prev_d_obj.strftime('%a %b %d'),
            'prev_day_sched': prev_day_sched,
            'outside_range_offs': outside_range_offs_map,
            'closures': {d_k: bool(int(c_v.get('Count_As_Off') or 0)) for d_k, c_v in closures_map.items()},
            'range_dates': [{'iso': d_o.strftime('%Y-%m-%d'), 'label': d_o.strftime('%a %b %d')} for d_o in range_dates],
            'work_codes': [t['Shift_Code'] for t in work_shift_templates],
            'shifts': {
                t['Shift_Code']: {
                    'start': t.get('Start_Time') or '',
                    'end': t.get('End_Time') or '',
                    'is_off': bool(int(t.get('Is_Off') or 0)),
                    'color': t.get('Color_Hex') or '#3b82f6',
                    'bg': t.get('bg_tint') or 'rgba(59,130,246,0.22)',
                    'target': int(t.get('Target_Headcount') or 0),
                }
                for t in shift_templates
            },
            'station_quotas': st_quotas_live,
        }

        # Requests & Leaves log
        cur.execute("""
            SELECT r.*, e.Display_Name, e.Station,
                   sw.Display_Name AS Swap_Name
            FROM HR_Requests r
            JOIN HR_Employees e ON e.Emp_ID = r.Emp_ID
            LEFT JOIN HR_Employees sw ON sw.Emp_ID = r.Swap_With_Emp_ID
            ORDER BY CASE r.Status WHEN 'Pending' THEN 0 WHEN 'Approved' THEN 1 ELSE 2 END, r.Start_Date DESC, r.Req_ID DESC
            LIMIT 60
        """)
        hr_requests = [dict(r) for r in cur.fetchall()]
        pending_requests_cnt = sum(1 for rq in hr_requests if rq['Status'] == 'Pending')

        # 3. Attendance (DTR)
        dtr_c_start, dtr_c_end, dtr_cutoff_lbl, dtr_payout_lbl = get_cutoff_bounds(dtr_ref_dt, settings)
        dtr_s_iso, dtr_e_iso = dtr_c_start.strftime('%Y-%m-%d'), dtr_c_end.strftime('%Y-%m-%d')

        cur.execute("""
            SELECT d.*, e.Full_Name, e.Display_Name, e.Station, e.Employment_Type
            FROM HR_Attendance_DTR d
            JOIN HR_Employees e ON e.Emp_ID = d.Emp_ID
            WHERE d.Work_Date >= ? AND d.Work_Date <= ?
            ORDER BY d.Work_Date DESC, e.Display_Name ASC
        """, (dtr_s_iso, dtr_e_iso))
        dtr_records = [dict(r) for r in cur.fetchall()]

        dtr_summary_by_emp = {}
        for r in dtr_records:
            eid = r['Emp_ID']
            b = dtr_summary_by_emp.setdefault(eid, {
                'emp_id': eid, 'display_name': r['Display_Name'], 'full_name': r['Full_Name'],
                'station': r['Station'], 'emp_type': r['Employment_Type'],
                'days_worked': 0, 'worked_mins': 0, 'break_mins': 0,
                'late_mins': 0, 'undertime_mins': 0, 'ot_mins': 0, 'nsd_mins': 0, 'flagged_rows': 0,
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

        # 4. Holidays
        hol_year = _clean(request.args.get('hol_year'), str(today.year))
        cur.execute("SELECT * FROM HR_Holidays ORDER BY Holiday_Date ASC")
        all_holidays = [dict(r) for r in cur.fetchall()]
        holidays_by_date = {h['Holiday_Date']: h for h in all_holidays}
        filtered_holidays = [h for h in all_holidays if hol_year == 'ALL' or h['Holiday_Date'].startswith(hol_year)]

        # 5. Staged UTAK CSV Preview
        utak_token = _clean(request.args.get('utak_token'), '')
        staged_utak = _UTAK_IMPORT_STAGING.get((username, utak_token)) if utak_token else None
        utak_name_suggestions = {}
        if staged_utak:
            for u_nm in staged_utak['unique_names']:
                saved_m = utak_mappings.get(u_nm)
                if saved_m:
                    utak_name_suggestions[u_nm] = 'IGNORE' if int(saved_m.get('Ignore_Flag') or 0) else (saved_m.get('Emp_ID') or 'CREATE')
                    continue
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

        # 6. Phase 2A Payroll, Vale & 13th-Month Accrual Context
        from routes.staff_hr_payroll import load_payroll_tab_context
        pay_year_param = _i(request.args.get('pay_year'), dtr_ref_dt.year)
        payroll_ctx = load_payroll_tab_context(cur, dtr_ref_dt, settings, pay_year_param)
    finally:
        conn.close()

    # Quick navigation bounds
    prev_range_start = (range_start - timedelta(days=range_days_count)).strftime('%Y-%m-%d')
    prev_range_end = (range_start - timedelta(days=1)).strftime('%Y-%m-%d')
    next_range_start = (range_end + timedelta(days=1)).strftime('%Y-%m-%d')
    next_range_end = (range_end + timedelta(days=range_days_count)).strftime('%Y-%m-%d')

    this_mon = today - timedelta(days=today.weekday())
    this_sun = this_mon + timedelta(days=6)
    cur_c_start, cur_c_end, _, _ = get_cutoff_bounds(today, settings)
    nxt_c_start, nxt_c_end, _, _ = get_cutoff_bounds(cur_c_end + timedelta(days=1), settings)

    kpis = {
        'active_staff': len(active_employees),
        'part_timers': sum(1 for e in active_employees if e['Employment_Type'] == 'Part-Timer'),
        'probationary': sum(1 for e in active_employees if e['Employment_Type'] == 'Probationary'),
        'compliance_alerts': len(compliance_alerts),
        'clopenings': len(clopening_alerts),
        'offs_warnings': len(offs_alerts),
        'pending_requests': pending_requests_cnt,
        'dtr_rows': len(dtr_records),
        'dtr_flagged': sum(1 for r in dtr_records if r.get('Flag_Note') or r['Status'] == 'Incomplete'),
    }

    return render_template(
        'staff_hr.html',
        username=username,
        active_tab=active_tab,
        today_iso=today_iso,
        settings=settings,
        kpis=kpis,
        employees=all_employees,
        active_employees=active_employees,
        grouped_active_employees=grouped_active_employees,
        emp_map=emp_map,
        compliance_alerts=compliance_alerts,
        employment_types=EMPLOYMENT_TYPES,
        pay_bases=PAY_BASES,
        stations=all_stations,
        station_scopes=STATION_SCOPES,
        shift_categories=SHIFT_CATEGORIES,
        statutory_modes=STATUTORY_MODES,
        statutory_cutoffs=STATUTORY_CUTOFFS,
        dtr_statuses=DTR_STATUSES,
        holiday_types=HOLIDAY_TYPES,
        request_types=REQUEST_TYPES,
        leave_types=LEAVE_TYPES,
        weekday_labels=WEEKDAY_LABELS,
        shift_templates=shift_templates,
        work_shift_templates=work_shift_templates,
        templates_map=templates_map,
        shift_colors_json=shift_colors_json,
        station_quotas_matrix=station_quotas_matrix,
        range_dates=range_dates,
        range_days_count=range_days_count,
        sched_start_iso=sched_start_iso,
        sched_end_iso=sched_end_iso,
        prev_range_start=prev_range_start,
        prev_range_end=prev_range_end,
        next_range_start=next_range_start,
        next_range_end=next_range_end,
        preset_week_start=this_mon.strftime('%Y-%m-%d'),
        preset_week_end=this_sun.strftime('%Y-%m-%d'),
        preset_cut_start=cur_c_start.strftime('%Y-%m-%d'),
        preset_cut_end=cur_c_end.strftime('%Y-%m-%d'),
        preset_next_cut_start=nxt_c_start.strftime('%Y-%m-%d'),
        preset_next_cut_end=nxt_c_end.strftime('%Y-%m-%d'),
        sched_grid=sched_grid,
        sched_notes_grid=sched_notes_grid,
        locked_grid=locked_grid,
        locked_cells_count=locked_cells_count,
        live_sched_ctx=live_sched_ctx,
        cutoff_offs_map=cutoff_offs_map,
        sched_cutoff_lbl=sched_cutoff_lbl,
        sched_payout_lbl=sched_payout_lbl,
        overlap_dates=overlap_dates,
        all_closures=all_closures,
        closures_map=closures_map,
        hr_requests=hr_requests,
        clopening_cells=clopening_cells,
        clopening_alerts=clopening_alerts,
        offs_alerts=offs_alerts,
        headcount_alerts=headcount_alerts,
        daily_shift_counts=daily_shift_counts,
        dtr_ref_iso=dtr_ref_iso,
        dtr_cutoff_lbl=dtr_cutoff_lbl,
        dtr_payout_lbl=dtr_payout_lbl,
        prev_cutoff_ref=(dtr_c_start - timedelta(days=1)).strftime('%Y-%m-%d'),
        next_cutoff_ref=(dtr_c_end + timedelta(days=1)).strftime('%Y-%m-%d'),
        dtr_records=dtr_records,
        dtr_emp_totals=dtr_emp_totals,
        staged_utak=staged_utak,
        utak_token=utak_token,
        utak_name_suggestions=utak_name_suggestions,
        holidays=filtered_holidays,
        holidays_by_date=holidays_by_date,
        hol_year=hol_year,
        payroll_ctx=payroll_ctx,
        fmt_12h=_fmt_12h,
        open_modal=_clean(request.args.get('open_modal'), ''),
        msg=request.args.get('msg', ''),
        alert_type=request.args.get('alert_type', 'success'),
        error_msg=request.args.get('error', '')
    )


@staff_hr_bp.route('/portal/<username>/staff/schedule/quick_cell', methods=['POST'])
def quick_update_schedule_cell(username):
    uname = _clean(username, '').lower()
    if session.get('logged_in_user') != uname or session.get('staff_role') not in ['Platform Owner Admin', 'Store Manager']:
        return jsonify({'ok': False, 'error': 'Unauthorized'}), 403

    data = request.get_json(silent=True) or request.form
    emp_id = _clean(data.get('emp_id'), '')
    work_date = _clean(data.get('work_date'), '')
    shift_code = _clean(data.get('shift_code'), 'OFF').upper() or 'OFF'
    is_locked = 1 if str(data.get('is_locked', '0')).strip().lower() in ('1', 'true', 'yes') else 0

    if not emp_id or not _parse_iso_date(work_date):
        return jsonify({'ok': False, 'error': 'Invalid employee or date'}), 400

    conn = _get_conn(uname)
    ensure_hr_tables(conn)
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO HR_Schedules (Emp_ID, Work_Date, Shift_Code, Is_Locked)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(Emp_ID, Work_Date) DO UPDATE SET
                Shift_Code = excluded.Shift_Code,
                Is_Locked = excluded.Is_Locked
        """, (emp_id, work_date, shift_code, is_locked))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'ok': False, 'error': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({'ok': True, 'emp_id': emp_id, 'work_date': work_date, 'shift_code': shift_code, 'is_locked': is_locked})


@staff_hr_bp.route('/portal/<username>/staff/schedule/print')
def print_weekly_schedule(username):
    guard = _guard_hr_access(username)
    if guard:
        return guard
    username = username.lower().strip()

    today = date.today()
    range_start, range_end = _resolve_schedule_range(
        request.args.get('sched_start'), request.args.get('sched_end'), request.args.get('week'), today
    )
    range_dates = [range_start + timedelta(days=i) for i in range((range_end - range_start).days + 1)]
    s_iso, e_iso = range_start.strftime('%Y-%m-%d'), range_end.strftime('%Y-%m-%d')

    conn = _get_conn(username)
    ensure_hr_tables(conn)
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM HR_Employees WHERE Status = 'Active' ORDER BY Station ASC, Display_Name ASC")
        active_emps = [dict(r) for r in cur.fetchall()]
        grouped_employees = _group_employees_by_station(active_emps)

        cur.execute("SELECT * FROM HR_Shift_Templates ORDER BY Is_System ASC, Sort_Order ASC, Shift_Code ASC")
        tmpls = []
        for r in cur.fetchall():
            t = dict(r)
            t['print_bg'] = _hex_to_rgba(t.get('Color_Hex', '#3b82f6'), 0.16)
            tmpls.append(t)
        templates_map = {t['Shift_Code']: t for t in tmpls}
        work_shift_templates = [t for t in tmpls if not int(t.get('Is_Off') or 0)]

        cur.execute(
            "SELECT Emp_ID, Work_Date, Shift_Code, Notes FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?",
            (s_iso, e_iso)
        )
        sched_grid = {}
        for r in cur.fetchall():
            sched_grid.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r['Shift_Code']

        cur.execute("SELECT * FROM HR_Holidays WHERE Holiday_Date >= ? AND Holiday_Date <= ?", (s_iso, e_iso))
        holidays_by_date = {r['Holiday_Date']: dict(r) for r in cur.fetchall()}

        cur.execute("SELECT * FROM HR_Store_Closures WHERE Closure_Date >= ? AND Closure_Date <= ?", (s_iso, e_iso))
        closures_map = {r['Closure_Date']: dict(r) for r in cur.fetchall()}

        daily_shift_counts = {}
        for d_obj in range_dates:
            d_iso = d_obj.strftime('%Y-%m-%d')
            daily_shift_counts[d_iso] = {
                t['Shift_Code']: sum(1 for e in active_emps if (sched_grid.get(e['Emp_ID']) or {}).get(d_iso) == t['Shift_Code'])
                for t in work_shift_templates
            }
            daily_shift_counts[d_iso]['_WORKING'] = sum(daily_shift_counts[d_iso].values())
    finally:
        conn.close()

    return render_template(
        'staff_schedule_print.html',
        username=username,
        active_employees=active_emps,
        grouped_employees=grouped_employees,
        shift_templates=tmpls,
        work_shift_templates=work_shift_templates,
        templates_map=templates_map,
        range_dates=range_dates,
        range_days_count=len(range_dates),
        sched_grid=sched_grid,
        holidays_by_date=holidays_by_date,
        closures_map=closures_map,
        daily_shift_counts=daily_shift_counts,
        fmt_12h=_fmt_12h,
        today_str=datetime.now().strftime('%B %d, %Y')
    )

# Mount Phase 2A: Payroll, Vale & Printable Payslips routes onto staff_hr_bp (zero changes to app.py)
from routes.staff_hr_payroll import register_payroll_routes
register_payroll_routes(staff_hr_bp)
