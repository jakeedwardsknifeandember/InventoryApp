# routes/staff_hr_payroll.py - Phase 2A: Philippine DOLE & BIR Payroll Engine,
# Cash Advance (Vale) Installment Ledger, PD 851 13th-Month Pay Accrual Tracker,
# Printable A4 Individual & Batch 2-Up Payslips, and 1-Click Post to Store Expenses.
from flask import request, redirect, session, render_template
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote
import sqlite3
import os
import re
import math

PAYROLL_WALLETS = ['Bank Transfer', 'Cash', 'GCash', 'Maya']


def _peso(val):
    """Commercial Half-Up rounding to 2 decimal places for exact Philippine Peso math."""
    try:
        d = Decimal(str(val))
        if d.is_nan() or d.is_infinite():
            return 0.0
        return float(d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
    except Exception:
        return 0.0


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


# ==============================================================================
# PHASE 2A DATABASE TABLES (PER CLIENT TENANT DB)
# ==============================================================================
def ensure_payroll_tables(conn):
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Vale_Advances (
            Vale_ID TEXT PRIMARY KEY,
            Emp_ID TEXT NOT NULL,
            Date_Issued TEXT NOT NULL,
            Category TEXT DEFAULT 'Cash Advance (Vale)',
            Total_Amount REAL NOT NULL DEFAULT 0.0,
            Installment_Amount REAL NOT NULL DEFAULT 0.0,
            Amount_Paid REAL NOT NULL DEFAULT 0.0,
            Remaining_Balance REAL NOT NULL DEFAULT 0.0,
            Status TEXT DEFAULT 'Active',
            Notes TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Payroll_Runs (
            Run_ID TEXT PRIMARY KEY,
            Cutoff_Start TEXT NOT NULL,
            Cutoff_End TEXT NOT NULL,
            Cutoff_Label TEXT NOT NULL,
            Cutoff_Slot TEXT NOT NULL DEFAULT 'FIRST',
            Payout_Date TEXT DEFAULT '',
            Service_Charge_Pool REAL DEFAULT 0.0,
            Total_Gross REAL DEFAULT 0.0,
            Total_Deductions REAL DEFAULT 0.0,
            Total_Net REAL DEFAULT 0.0,
            Total_Employer_Share REAL DEFAULT 0.0,
            Total_13th_Accrual REAL DEFAULT 0.0,
            Status TEXT DEFAULT 'Draft',
            Posted_Expense_ID TEXT DEFAULT '',
            Posted_Payment_Method TEXT DEFAULT '',
            Posted_At TEXT DEFAULT '',
            Finalized_By TEXT DEFAULT '',
            Finalized_At TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT '',
            UNIQUE(Cutoff_Start, Cutoff_End)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_Payroll_Lines (
            Line_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Run_ID TEXT NOT NULL,
            Emp_ID TEXT NOT NULL,
            Full_Name TEXT NOT NULL,
            Display_Name TEXT NOT NULL,
            Station TEXT DEFAULT '',
            Employment_Type TEXT DEFAULT 'Regular',
            Pay_Basis TEXT DEFAULT 'Daily',
            Base_Rate REAL DEFAULT 0.0,
            Daily_Rate REAL DEFAULT 0.0,
            Hourly_Rate REAL DEFAULT 0.0,
            Days_Worked REAL DEFAULT 0.0,
            Hours_Worked REAL DEFAULT 0.0,
            Paid_Leave_Days REAL DEFAULT 0.0,
            Absent_Days REAL DEFAULT 0.0,
            Late_Mins INTEGER DEFAULT 0,
            Undertime_Mins INTEGER DEFAULT 0,
            OT_Hours REAL DEFAULT 0.0,
            NSD_Hours REAL DEFAULT 0.0,
            Basic_Pay REAL DEFAULT 0.0,
            Paid_Leave_Pay REAL DEFAULT 0.0,
            Holiday_Pay REAL DEFAULT 0.0,
            Rest_Day_Premium REAL DEFAULT 0.0,
            OT_Pay REAL DEFAULT 0.0,
            NSD_Pay REAL DEFAULT 0.0,
            Allowance_Pay REAL DEFAULT 0.0,
            Service_Charge_Pay REAL DEFAULT 0.0,
            Bonus_Adj REAL DEFAULT 0.0,
            Late_UT_Deduction REAL DEFAULT 0.0,
            Absence_Deduction REAL DEFAULT 0.0,
            Gross_Pay REAL DEFAULT 0.0,
            SSS_EE REAL DEFAULT 0.0,
            PhilHealth_EE REAL DEFAULT 0.0,
            PagIBIG_EE REAL DEFAULT 0.0,
            SSS_ER REAL DEFAULT 0.0,
            SSS_EC REAL DEFAULT 0.0,
            PhilHealth_ER REAL DEFAULT 0.0,
            PagIBIG_ER REAL DEFAULT 0.0,
            Withholding_Tax REAL DEFAULT 0.0,
            Vale_Deduction REAL DEFAULT 0.0,
            Vale_Breakdown_JSON TEXT DEFAULT '[]',
            Other_Deduction REAL DEFAULT 0.0,
            Other_Ded_Note TEXT DEFAULT '',
            Total_Deductions REAL DEFAULT 0.0,
            Net_Pay REAL DEFAULT 0.0,
            Basic_For_13th REAL DEFAULT 0.0,
            Accrual_13th REAL DEFAULT 0.0,
            Day_Notes TEXT DEFAULT '',
            Manual_Override INTEGER DEFAULT 0,
            UNIQUE(Run_ID, Emp_ID)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS HR_13th_Releases (
            Release_ID TEXT PRIMARY KEY,
            Pay_Year INTEGER NOT NULL,
            Emp_ID TEXT NOT NULL,
            Amount_Paid REAL NOT NULL DEFAULT 0.0,
            Date_Released TEXT NOT NULL,
            Payment_Method TEXT DEFAULT 'Cash',
            Expense_ID TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_vale_emp ON HR_Vale_Advances(Emp_ID, Status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_pr_lines_run ON HR_Payroll_Lines(Run_ID)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_13th_year ON HR_13th_Releases(Pay_Year, Emp_ID)")

    # Ensure BIR withholding tax setting key exists
    cur.execute("INSERT OR IGNORE INTO HR_Settings (Setting_Key, Setting_Value) VALUES ('auto_withholding_tax', '1')")
    conn.commit()


# ==============================================================================
# BIR TRAIN LAW (RA 10963) SEMI-MONTHLY WITHHOLDING TAX TABLE (2023-2027)
# ==============================================================================
def compute_bir_train_semimonthly_tax(taxable_compensation):
    t = max(0.0, _f(taxable_compensation, 0.0))
    if t <= 10417.0:
        return 0.0
    elif t < 16667.0:
        return _peso((t - 10417.0) * 0.15)
    elif t < 33333.0:
        return _peso(937.50 + (t - 16667.0) * 0.20)
    elif t < 83333.0:
        return _peso(4270.70 + (t - 33333.0) * 0.25)
    elif t < 333333.0:
        return _peso(16770.70 + (t - 83333.0) * 0.30)
    else:
        return _peso(91770.70 + (t - 333333.0) * 0.35)


# ==============================================================================
# CORE PHILIPPINE DOLE PAYROLL COMPUTATION ENGINE
# ==============================================================================
def _compute_employee_cutoff_payroll(
    emp, cutoff_dates, dtr_by_date, sched_by_date, holidays_by_date,
    paid_leave_dates, unpaid_leave_dates, prior_dtr_by_date,
    cutoff_slot, active_vales, settings,
    existing_adj=None, service_charge_share=0.0, auto_wht=True,
    ded_toggles=None
):
    """
    Computes exact DOLE & BIR payroll line for one employee across cutoff_dates.
    Preserves manual adjustments (Bonus_Adj, Other_Deduction, Other_Ded_Note) if recalculating a Draft run.
    """
    from routes.staff_hr import compute_ph_statutory_monthly, _combine_dt, _compute_nsd_minutes

    pay_basis = _clean(emp.get('Pay_Basis'), 'Daily').title()
    base_rate = max(0.0, _f(emp.get('Base_Rate'), 0.0))
    emp_type = _clean(emp.get('Employment_Type'), 'Regular')
    is_part_timer = (emp_type.lower() == 'part-timer')

    work_hrs = max(1.0, _f(settings.get('work_hours_per_day'), 8.0))
    std_work_mins = int(round(work_hrs * 60))
    monthly_factor = max(1.0, _f(settings.get('monthly_days_factor'), 26.0))

    if pay_basis == 'Monthly':
        daily_rate = base_rate / monthly_factor
        hourly_rate = daily_rate / work_hrs
    elif pay_basis == 'Hourly':
        hourly_rate = base_rate
        daily_rate = hourly_rate * work_hrs
    else:
        daily_rate = base_rate
        hourly_rate = daily_rate / work_hrs
    per_min_rate = hourly_rate / 60.0

    # Configurable DOLE multipliers
    m_ot_reg = max(1.0, _f(settings.get('ot_regular_pct'), 125.0) / 100.0)
    m_nsd = max(0.0, _f(settings.get('nsd_pct'), 10.0) / 100.0)
    m_reg_hol = max(1.0, _f(settings.get('holiday_regular_worked_pct'), 200.0) / 100.0)
    m_reg_hol_rd = max(1.0, _f(settings.get('holiday_regular_rest_pct'), 260.0) / 100.0)
    m_spec_hol = max(1.0, _f(settings.get('holiday_special_worked_pct'), 130.0) / 100.0)
    m_spec_hol_rd = max(1.0, _f(settings.get('holiday_special_rest_pct'), 150.0) / 100.0)
    m_rest_day = 1.30
    enforce_day_before = bool(_i(settings.get('enforce_day_before_rule'), 1))
    late_mode = _clean(settings.get('late_penalty_mode'), 'PER_MINUTE').upper()
    late_flat_pm = max(0.0, _f(settings.get('late_flat_per_min'), 0.0))
    nsd_s_hr = _i(settings.get('nsd_start_hour'), 22)
    nsd_e_hr = _i(settings.get('nsd_end_hour'), 6)

    def _eligible_for_unworked_reg_holiday(hol_date_obj):
        if is_part_timer:
            return False
        if not enforce_day_before:
            return True
        # Walk backwards up to 5 days skipping Rest Days & consecutive holidays to find preceding workday
        check_d = hol_date_obj - timedelta(days=1)
        for _ in range(5):
            iso = check_d.strftime('%Y-%m-%d')
            if iso in holidays_by_date and holidays_by_date[iso].get('Holiday_Type') == 'REGULAR':
                check_d -= timedelta(days=1)
                continue
            dtr_r = dtr_by_date.get(iso) or prior_dtr_by_date.get(iso)
            sc_r = sched_by_date.get(iso)
            if dtr_r:
                st = _clean(dtr_r.get('Status'), '')
                if st in ('Present', 'Holiday Unworked'):
                    return True
                if st == 'Leave':
                    return (iso in paid_leave_dates) or ('paid leave' in _clean(dtr_r.get('Notes'), '').lower() and 'unpaid' not in _clean(dtr_r.get('Notes'), '').lower())
                if st == 'Absent':
                    return False
                if st == 'Rest Day':
                    check_d -= timedelta(days=1)
                    continue
            elif sc_r == 'OFF':
                check_d -= timedelta(days=1)
                continue
            # If no prior DTR record exists (e.g., first cutoff ever), default eligible rather than unfairly penalizing
            return True
        return True

    days_worked = 0.0
    total_worked_mins = 0
    paid_leave_days = 0.0
    absent_days = 0.0
    total_late_mins = 0
    total_ut_mins = 0
    total_ot_mins = 0
    total_nsd_mins = 0

    ord_basic_pay = 0.0
    base_worked_hol_rd_pay = 0.0   # 100% basic portion of worked holidays/rest days (for 13th month!)
    paid_leave_pay = 0.0
    holiday_premium_pay = 0.0      # Includes unworked Reg Holiday 100% + excess premium on worked holidays
    rest_day_premium_pay = 0.0     # Excess +30% (or +130% for monthly) on worked rest days
    ot_pay = 0.0
    nsd_pay = 0.0
    late_ut_ded = 0.0
    absence_ded = 0.0
    day_notes = []

    if pay_basis == 'Monthly':
        ord_basic_pay = _peso(base_rate / 2.0)

    for d_obj in cutoff_dates:
        d_iso = d_obj.strftime('%Y-%m-%d')
        dtr = dtr_by_date.get(d_iso)
        sched_code = sched_by_date.get(d_iso, '')
        hol = holidays_by_date.get(d_iso)
        hol_type = _clean(hol.get('Holiday_Type'), '') if hol else ''
        is_sched_off = (sched_code == 'OFF')

        if dtr and _clean(dtr.get('Status'), '') == 'Present' and int(dtr.get('Worked_Mins') or 0) > 0:
            w_mins = int(dtr.get('Worked_Mins') or 0)
            l_mins = max(0, int(dtr.get('Late_Mins') or 0))
            u_mins = max(0, int(dtr.get('Undertime_Mins') or 0))
            o_mins = max(0, int(dtr.get('OT_Mins') or 0))
            n_mins = max(0, int(dtr.get('NSD_Mins') or 0))

            # Ensure regular + OT minutes reconcile cleanly
            if o_mins == 0 and w_mins > std_work_mins:
                o_mins = w_mins - std_work_mins
            reg_mins = min(std_work_mins, max(0, w_mins - o_mins))

            days_worked += 1.0
            total_worked_mins += w_mins
            total_late_mins += l_mins
            total_ut_mins += u_mins
            total_ot_mins += o_mins
            total_nsd_mins += n_mins

            # Determine exact DOLE day multiplier (first 8h) and OT multiplier
            if hol_type == 'REGULAR' and is_sched_off:
                first8_mult = m_reg_hol_rd           # 2.60
                ot_mult = round(first8_mult * 1.30, 4)  # 3.38
                day_tag = f"{d_iso}: RegHol+RD (260%)"
            elif hol_type == 'REGULAR':
                first8_mult = m_reg_hol              # 2.00
                ot_mult = round(first8_mult * 1.30, 4)  # 2.60
                day_tag = f"{d_iso}: RegHol (200%)"
            elif hol_type == 'SPECIAL_NON_WORKING' and is_sched_off:
                first8_mult = m_spec_hol_rd          # 1.50
                ot_mult = round(first8_mult * 1.30, 4)  # 1.95
                day_tag = f"{d_iso}: SpecHol+RD (150%)"
            elif hol_type == 'SPECIAL_NON_WORKING':
                first8_mult = m_spec_hol             # 1.30
                ot_mult = round(first8_mult * 1.30, 4)  # 1.69
                day_tag = f"{d_iso}: SpecHol (130%)"
            elif is_sched_off:
                first8_mult = m_rest_day             # 1.30
                ot_mult = round(first8_mult * 1.30, 4)  # 1.69
                day_tag = f"{d_iso}: RestDay (130%)"
            else:
                first8_mult = 1.00
                ot_mult = m_ot_reg                   # 1.25
                day_tag = ''

            if day_tag:
                day_notes.append(day_tag)

            # 1) Regular 8h Pay & Holiday/Rest-Day Premium Split
            if pay_basis == 'Hourly':
                base_day_amt = (reg_mins / 60.0) * hourly_rate
                if first8_mult > 1.0:
                    prem_amt = base_day_amt * (first8_mult - 1.0)
                    base_worked_hol_rd_pay += base_day_amt
                    if hol_type in ('REGULAR', 'SPECIAL_NON_WORKING'):
                        holiday_premium_pay += prem_amt
                    else:
                        rest_day_premium_pay += prem_amt
                else:
                    ord_basic_pay += base_day_amt
            elif pay_basis == 'Monthly':
                # First 100% is already inside semi-monthly basic; credit excess premium only
                if hol_type == 'REGULAR' and is_sched_off:
                    holiday_premium_pay += daily_rate * (first8_mult - 1.0)
                elif hol_type == 'REGULAR':
                    holiday_premium_pay += daily_rate * (first8_mult - 1.0)
                elif hol_type == 'SPECIAL_NON_WORKING':
                    holiday_premium_pay += daily_rate * (first8_mult - 1.0)
                elif is_sched_off:
                    # Working on an unpaid rest day for monthly staff pays full 130% extra
                    rest_day_premium_pay += daily_rate * first8_mult
            else:
                # Daily-paid: credit 100% basic + excess premium (Late/UT deducted once below)
                if first8_mult > 1.0:
                    base_worked_hol_rd_pay += daily_rate
                    prem_amt = daily_rate * (first8_mult - 1.0)
                    if hol_type in ('REGULAR', 'SPECIAL_NON_WORKING'):
                        holiday_premium_pay += prem_amt
                    else:
                        rest_day_premium_pay += prem_amt
                else:
                    ord_basic_pay += daily_rate

            # 2) Overtime Pay (computed per day at exact day-type OT multiplier)
            if o_mins > 0:
                ot_pay += (o_mins / 60.0) * hourly_rate * ot_mult

            # 3) Night Shift Differential (10 PM - 6 AM) split cleanly between 1st 8h & OT
            if n_mins > 0 and m_nsd > 0:
                nsd_reg_m = n_mins
                nsd_ot_m = 0
                if o_mins > 0 and dtr.get('Time_In') and dtr.get('Time_Out'):
                    in_dt = _combine_dt(d_iso, dtr['Time_In'])
                    out_dt = _combine_dt(dtr.get('Out_Date') or d_iso, dtr['Time_Out'], next_day_if_before=in_dt)
                    if in_dt and out_dt:
                        reg_end_dt = in_dt + timedelta(minutes=std_work_mins + int(dtr.get('Break_Mins') or 0))
                        if reg_end_dt < out_dt:
                            nsd_ot_m = min(o_mins, _compute_nsd_minutes(reg_end_dt, out_dt, nsd_s_hr, nsd_e_hr))
                            nsd_reg_m = max(0, n_mins - nsd_ot_m)
                elif o_mins > 0:
                    nsd_ot_m = min(n_mins, o_mins)
                    nsd_reg_m = max(0, n_mins - nsd_ot_m)

                nsd_pay += (nsd_reg_m / 60.0) * hourly_rate * first8_mult * m_nsd
                if nsd_ot_m > 0:
                    nsd_pay += (nsd_ot_m / 60.0) * hourly_rate * ot_mult * m_nsd

            # 4) Late / Undertime Deduction (Hourly already paid on actual worked minutes)
            if pay_basis != 'Hourly' and (l_mins + u_mins) > 0:
                eff_pm = late_flat_pm if (late_mode == 'FLAT' and late_flat_pm > 0) else per_min_rate
                day_ded = min(daily_rate, (l_mins + u_mins) * eff_pm)
                late_ut_ded += day_ded

        else:
            # Non-worked day: check Paid Leave, Unpaid Leave, Unworked Regular Holiday, or Absence
            dtr_status = _clean(dtr.get('Status'), '') if dtr else ''
            dtr_notes_low = _clean(dtr.get('Notes'), '').lower() if dtr else ''

            is_paid_lv = (d_iso in paid_leave_dates) or (
                dtr_status == 'Leave' and 'paid leave' in dtr_notes_low and 'unpaid' not in dtr_notes_low
            )
            is_unpaid_lv = (d_iso in unpaid_leave_dates) or (
                dtr_status == 'Leave' and not is_paid_lv
            )

            if is_paid_lv:
                paid_leave_days += 1.0
                if pay_basis != 'Monthly':
                    paid_leave_pay += daily_rate
                day_notes.append(f"{d_iso}: Paid Leave")
            elif is_unpaid_lv:
                absent_days += 1.0
                if pay_basis == 'Monthly':
                    absence_ded += daily_rate
                day_notes.append(f"{d_iso}: Unpaid Leave")
            elif hol_type == 'REGULAR' and dtr_status != 'Absent':
                if pay_basis == 'Daily' and _eligible_for_unworked_reg_holiday(d_obj):
                    holiday_premium_pay += daily_rate
                    day_notes.append(f"{d_iso}: Unworked RegHol (100%)")
            elif dtr_status == 'Absent':
                absent_days += 1.0
                if pay_basis == 'Monthly':
                    absence_ded += daily_rate

    # Round all earnings components via commercial HALF-UP
    basic_pay_total = _peso(ord_basic_pay + base_worked_hol_rd_pay)
    paid_leave_pay = _peso(paid_leave_pay)
    holiday_premium_pay = _peso(holiday_premium_pay)
    rest_day_premium_pay = _peso(rest_day_premium_pay)
    ot_pay = _peso(ot_pay)
    nsd_pay = _peso(nsd_pay)
    late_ut_ded = _peso(late_ut_ded)
    absence_ded = _peso(absence_ded)

    allowance_pay = _peso(max(0.0, _f(emp.get('Allowance_Per_Cutoff'), 0.0))) if (days_worked > 0 or paid_leave_days > 0 or pay_basis == 'Monthly') else 0.0
    sc_pay = _peso(max(0.0, service_charge_share))

    bonus_adj = _peso(_f(existing_adj.get('Bonus_Adj'), 0.0)) if existing_adj else 0.0
    other_ded = _peso(max(0.0, _f(existing_adj.get('Other_Deduction'), 0.0))) if existing_adj else 0.0
    other_ded_note = _clean(existing_adj.get('Other_Ded_Note'), '') if existing_adj else ''

    gross_pay = _peso(
        basic_pay_total + paid_leave_pay + holiday_premium_pay + rest_day_premium_pay
        + ot_pay + nsd_pay + allowance_pay + sc_pay + bonus_adj
        - late_ut_ded - absence_ded
    )
    gross_pay = max(0.0, gross_pay)

    # Statutory Deductions (2027 PH Brackets — honoring Statutory_Mode & Statutory_Cutoff!)
    stat_mo = compute_ph_statutory_monthly(emp, settings)
    stat_cutoff = _clean(emp.get('Statutory_Cutoff'), 'SPLIT').upper()
    if gross_pay <= 0:
        stat_factor = 0.0
    elif stat_cutoff == 'FIRST':
        stat_factor = 1.0 if cutoff_slot == 'FIRST' else 0.0
    elif stat_cutoff == 'SECOND':
        stat_factor = 1.0 if cutoff_slot == 'SECOND' else 0.0
    else:
        stat_factor = 0.5

    dtog = ded_toggles or {}
    run_sss = bool(dtog.get('sss', True))
    run_ph = bool(dtog.get('philhealth', True))
    run_hdmf = bool(dtog.get('pagibig', True))
    run_wht = bool(dtog.get('wht', True))
    run_vale = bool(dtog.get('vale', True))

    sss_ee = _peso(stat_mo['sss_ee'] * stat_factor) if run_sss else 0.0
    ph_ee = _peso(stat_mo['philhealth_ee'] * stat_factor) if run_ph else 0.0
    hdmf_ee = _peso(stat_mo['pagibig_ee'] * stat_factor) if run_hdmf else 0.0
    sss_er = _peso(stat_mo['sss_er'] * stat_factor) if run_sss else 0.0
    sss_ec = _peso(stat_mo['sss_ec'] * stat_factor) if run_sss else 0.0
    ph_er = _peso(stat_mo['philhealth_er'] * stat_factor) if run_ph else 0.0
    hdmf_er = _peso(stat_mo['pagibig_er'] * stat_factor) if run_hdmf else 0.0

    # BIR Withholding Tax (TRAIN Law; honors Store toggle + Cutoff toggle + Per-Employee Deduct_WHT!)
    emp_wht_on = bool(1 if emp.get('Deduct_WHT') is None else int(emp.get('Deduct_WHT')))
    if existing_adj and int(existing_adj.get('Manual_Override') or 0):
        wht = _peso(max(0.0, _f(existing_adj.get('Withholding_Tax'), 0.0)))
    elif auto_wht and run_wht and emp_wht_on:
        taxable_comp = max(0.0, gross_pay - sss_ee - ph_ee - hdmf_ee - allowance_pay)
        wht = compute_bir_train_semimonthly_tax(taxable_comp)
    else:
        wht = 0.0

    # Active Cash Advances (Vale) Installments (honors Cutoff Vale toggle)
    if existing_adj and int(existing_adj.get('Manual_Override') or 0):
        vale_ded = _peso(max(0.0, _f(existing_adj.get('Vale_Deduction'), 0.0)))
        vale_breakdown = existing_adj.get('Vale_Breakdown_JSON') or '[]'
    elif not run_vale:
        vale_ded = 0.0
        vale_breakdown = '[]'
    else:
        vale_ded_sum = 0.0
        vb_list = []
        for v in active_vales:
            rem = max(0.0, _f(v.get('Remaining_Balance'), 0.0))
            inst = max(0.0, _f(v.get('Installment_Amount'), rem))
            if inst <= 0:
                inst = rem
            take = _peso(min(rem, inst))
            if take > 0:
                vale_ded_sum += take
                vb_list.append({'vale_id': v['Vale_ID'], 'amount': take, 'category': v.get('Category', 'Vale')})
        vale_ded = _peso(vale_ded_sum)
        import json
        vale_breakdown = json.dumps(vb_list)

    total_deductions = _peso(sss_ee + ph_ee + hdmf_ee + wht + vale_ded + other_ded)
    net_pay = _peso(gross_pay - total_deductions)

    # PD 851 13th-Month Pay Accrual: ONLY actual basic salary earned (basic + paid leave - late/UT - absences) / 12
    basic_for_13th = _peso(max(0.0, basic_pay_total + paid_leave_pay - late_ut_ded - absence_ded))
    accrual_13th = _peso(basic_for_13th / 12.0)

    return {
        'Emp_ID': emp['Emp_ID'],
        'Full_Name': emp['Full_Name'],
        'Display_Name': emp['Display_Name'],
        'Station': _clean(emp.get('Station'), ''),
        'Employment_Type': emp_type,
        'Pay_Basis': pay_basis,
        'Base_Rate': _peso(base_rate),
        'Daily_Rate': _peso(daily_rate),
        'Hourly_Rate': round(hourly_rate, 4),
        'Days_Worked': round(days_worked, 2),
        'Hours_Worked': round(total_worked_mins / 60.0, 2),
        'Paid_Leave_Days': round(paid_leave_days, 2),
        'Absent_Days': round(absent_days, 2),
        'Late_Mins': total_late_mins,
        'Undertime_Mins': total_ut_mins,
        'OT_Hours': round(total_ot_mins / 60.0, 2),
        'NSD_Hours': round(total_nsd_mins / 60.0, 2),
        'Basic_Pay': basic_pay_total,
        'Paid_Leave_Pay': paid_leave_pay,
        'Holiday_Pay': holiday_premium_pay,
        'Rest_Day_Premium': rest_day_premium_pay,
        'OT_Pay': ot_pay,
        'NSD_Pay': nsd_pay,
        'Allowance_Pay': allowance_pay,
        'Service_Charge_Pay': sc_pay,
        'Bonus_Adj': bonus_adj,
        'Late_UT_Deduction': late_ut_ded,
        'Absence_Deduction': absence_ded,
        'Gross_Pay': gross_pay,
        'SSS_EE': sss_ee,
        'PhilHealth_EE': ph_ee,
        'PagIBIG_EE': hdmf_ee,
        'SSS_ER': sss_er,
        'SSS_EC': sss_ec,
        'PhilHealth_ER': ph_er,
        'PagIBIG_ER': hdmf_er,
        'Withholding_Tax': wht,
        'Vale_Deduction': vale_ded,
        'Vale_Breakdown_JSON': vale_breakdown,
        'Other_Deduction': other_ded,
        'Other_Ded_Note': other_ded_note,
        'Total_Deductions': total_deductions,
        'Net_Pay': net_pay,
        'Basic_For_13th': basic_for_13th,
        'Accrual_13th': accrual_13th,
        'Day_Notes': ' | '.join(day_notes[:12]),
        'Manual_Override': int(existing_adj.get('Manual_Override') or 0) if existing_adj else 0,
    }


def compute_and_save_payroll_run(conn, cutoff_ref_dt, actor, service_charge_pool=None, ded_toggles=None):
    """Generates or refreshes a Draft HR_Payroll_Runs record + all HR_Payroll_Lines for the selected cutoff."""
    from routes.staff_hr import load_hr_settings, get_cutoff_bounds

    cur = conn.cursor()
    settings = load_hr_settings(cur)
    c_start, c_end, c_lbl, payout_lbl = get_cutoff_bounds(cutoff_ref_dt, settings)
    cs_iso, ce_iso = c_start.strftime('%Y-%m-%d'), c_end.strftime('%Y-%m-%d')
    cutoff_slot = 'FIRST' if c_lbl.startswith('1st') else 'SECOND'
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # Check if run already exists
    cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Cutoff_Start = ? AND Cutoff_End = ?", (cs_iso, ce_iso))
    existing_run = cur.fetchone()
    if existing_run and existing_run['Status'] == 'Finalized':
        raise ValueError(f"Payroll run {existing_run['Run_ID']} is already Finalized & Locked. Unlock it first if you need to recalculate.")

    if existing_run:
        run_id = existing_run['Run_ID']
        sc_pool = _peso(service_charge_pool) if service_charge_pool is not None else _peso(existing_run['Service_Charge_Pool'])
        cur.execute("SELECT * FROM HR_Payroll_Lines WHERE Run_ID = ?", (run_id,))
        existing_lines = {r['Emp_ID']: dict(r) for r in cur.fetchall()}
    else:
        run_id = _next_seq_id(cur, 'HR_Payroll_Runs', 'Run_ID', 'PAY-', pad=4)
        sc_pool = _peso(service_charge_pool) if service_charge_pool is not None else 0.0
        existing_lines = {}

    cutoff_dates = [c_start + timedelta(days=i) for i in range((c_end - c_start).days + 1)]
    prior_start_iso = (c_start - timedelta(days=6)).strftime('%Y-%m-%d')

    # Load active employees (+ any inactive employee who worked in this cutoff)
    cur.execute("""
        SELECT * FROM HR_Employees
        WHERE Status = 'Active'
           OR Emp_ID IN (SELECT DISTINCT Emp_ID FROM HR_Attendance_DTR WHERE Work_Date >= ? AND Work_Date <= ?)
        ORDER BY Station ASC, Display_Name ASC
    """, (cs_iso, ce_iso))
    employees = [dict(r) for r in cur.fetchall()]

    # Load DTR, Schedules, Holidays, Approved Leaves, Active Vales
    cur.execute("SELECT * FROM HR_Attendance_DTR WHERE Work_Date >= ? AND Work_Date <= ?", (prior_start_iso, ce_iso))
    dtr_map = {}
    prior_dtr_map = {}
    for r in [dict(x) for x in cur.fetchall()]:
        if r['Work_Date'] >= cs_iso:
            dtr_map.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r
        else:
            prior_dtr_map.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r

    cur.execute("SELECT Emp_ID, Work_Date, Shift_Code FROM HR_Schedules WHERE Work_Date >= ? AND Work_Date <= ?", (prior_start_iso, ce_iso))
    sched_map = {}
    for r in cur.fetchall():
        sched_map.setdefault(r['Emp_ID'], {})[r['Work_Date']] = r['Shift_Code']

    cur.execute("SELECT * FROM HR_Holidays WHERE Holiday_Date >= ? AND Holiday_Date <= ?", (prior_start_iso, ce_iso))
    holidays_map = {r['Holiday_Date']: dict(r) for r in cur.fetchall()}

    cur.execute("""
        SELECT Emp_ID, Start_Date, End_Date, Is_Paid
        FROM HR_Requests
        WHERE Status = 'Approved' AND Req_Type = 'LEAVE' AND End_Date >= ? AND Start_Date <= ?
    """, (prior_start_iso, ce_iso))
    paid_lv_map = {}
    unpaid_lv_map = {}
    for req in [dict(x) for x in cur.fetchall()]:
        rs = _parse_iso_date(req['Start_Date'])
        re_d = _parse_iso_date(req['End_Date']) or rs
        if not rs:
            continue
        dc = rs
        while dc <= re_d:
            iso = dc.strftime('%Y-%m-%d')
            if int(req.get('Is_Paid') or 0):
                paid_lv_map.setdefault(req['Emp_ID'], set()).add(iso)
            else:
                unpaid_lv_map.setdefault(req['Emp_ID'], set()).add(iso)
            dc += timedelta(days=1)

    cur.execute("SELECT * FROM HR_Vale_Advances WHERE Status = 'Active' AND Remaining_Balance > 0 ORDER BY Date_Issued ASC, Vale_ID ASC")
    vales_by_emp = {}
    for v in [dict(x) for x in cur.fetchall()]:
        vales_by_emp.setdefault(v['Emp_ID'], []).append(v)

    cur.execute("SELECT Setting_Value FROM HR_Settings WHERE Setting_Key = 'auto_withholding_tax'")
    wht_row = cur.fetchone()
    auto_wht = bool(_i(wht_row['Setting_Value'], 1)) if wht_row else True

    # Proportional Service Charge / Tip Pool share by days worked (RA 11360)
    sc_shares = {}
    if sc_pool > 0:
        emp_days = {}
        for e in employees:
            eid = e['Emp_ID']
            dw = sum(1 for r in dtr_map.get(eid, {}).values() if r.get('Status') == 'Present' and int(r.get('Worked_Mins') or 0) > 0)
            if dw > 0:
                emp_days[eid] = dw
        tot_d = sum(emp_days.values())
        if tot_d > 0:
            for eid, dw in emp_days.items():
                sc_shares[eid] = _peso(sc_pool * (dw / tot_d))

    # Compute every employee's payroll line
    computed_lines = []
    for emp in employees:
        eid = emp['Emp_ID']
        line = _compute_employee_cutoff_payroll(
            emp=emp,
            cutoff_dates=cutoff_dates,
            dtr_by_date=dtr_map.get(eid, {}),
            sched_by_date=sched_map.get(eid, {}),
            holidays_by_date=holidays_map,
            paid_leave_dates=paid_lv_map.get(eid, set()),
            unpaid_leave_dates=unpaid_lv_map.get(eid, set()),
            prior_dtr_by_date=prior_dtr_map.get(eid, {}),
            cutoff_slot=cutoff_slot,
            active_vales=vales_by_emp.get(eid, []),
            settings=settings,
            existing_adj=existing_lines.get(eid),
            service_charge_share=sc_shares.get(eid, 0.0),
            auto_wht=auto_wht,
            ded_toggles=ded_toggles
        )
        computed_lines.append(line)

    tot_gross = _peso(sum(l['Gross_Pay'] for l in computed_lines))
    tot_ded = _peso(sum(l['Total_Deductions'] for l in computed_lines))
    tot_net = _peso(sum(l['Net_Pay'] for l in computed_lines))
    tot_er = _peso(sum(l['SSS_ER'] + l['SSS_EC'] + l['PhilHealth_ER'] + l['PagIBIG_ER'] for l in computed_lines))
    tot_13th = _peso(sum(l['Accrual_13th'] for l in computed_lines))

    if existing_run:
        cur.execute("""
            UPDATE HR_Payroll_Runs
            SET Cutoff_Label=?, Cutoff_Slot=?, Payout_Date=?, Service_Charge_Pool=?,
                Total_Gross=?, Total_Deductions=?, Total_Net=?, Total_Employer_Share=?,
                Total_13th_Accrual=?, Updated_At=?
            WHERE Run_ID=?
        """, (c_lbl, cutoff_slot, payout_lbl, sc_pool, tot_gross, tot_ded, tot_net, tot_er, tot_13th, now_str, run_id))
        cur.execute("DELETE FROM HR_Payroll_Lines WHERE Run_ID = ?", (run_id,))
    else:
        cur.execute("""
            INSERT INTO HR_Payroll_Runs (
                Run_ID, Cutoff_Start, Cutoff_End, Cutoff_Label, Cutoff_Slot, Payout_Date,
                Service_Charge_Pool, Total_Gross, Total_Deductions, Total_Net,
                Total_Employer_Share, Total_13th_Accrual, Status, Created_By, Created_At, Updated_At
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Draft', ?, ?, ?)
        """, (run_id, cs_iso, ce_iso, c_lbl, cutoff_slot, payout_lbl, sc_pool, tot_gross, tot_ded, tot_net, tot_er, tot_13th, actor, now_str, now_str))

    for l in computed_lines:
        cur.execute("""
            INSERT INTO HR_Payroll_Lines (
                Run_ID, Emp_ID, Full_Name, Display_Name, Station, Employment_Type,
                Pay_Basis, Base_Rate, Daily_Rate, Hourly_Rate,
                Days_Worked, Hours_Worked, Paid_Leave_Days, Absent_Days,
                Late_Mins, Undertime_Mins, OT_Hours, NSD_Hours,
                Basic_Pay, Paid_Leave_Pay, Holiday_Pay, Rest_Day_Premium, OT_Pay, NSD_Pay,
                Allowance_Pay, Service_Charge_Pay, Bonus_Adj, Late_UT_Deduction, Absence_Deduction,
                Gross_Pay, SSS_EE, PhilHealth_EE, PagIBIG_EE, SSS_ER, SSS_EC, PhilHealth_ER, PagIBIG_ER,
                Withholding_Tax, Vale_Deduction, Vale_Breakdown_JSON, Other_Deduction, Other_Ded_Note,
                Total_Deductions, Net_Pay, Basic_For_13th, Accrual_13th, Day_Notes, Manual_Override
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?
            )
        """, (
            run_id, l['Emp_ID'], l['Full_Name'], l['Display_Name'], l['Station'], l['Employment_Type'],
            l['Pay_Basis'], l['Base_Rate'], l['Daily_Rate'], l['Hourly_Rate'],
            l['Days_Worked'], l['Hours_Worked'], l['Paid_Leave_Days'], l['Absent_Days'],
            l['Late_Mins'], l['Undertime_Mins'], l['OT_Hours'], l['NSD_Hours'],
            l['Basic_Pay'], l['Paid_Leave_Pay'], l['Holiday_Pay'], l['Rest_Day_Premium'], l['OT_Pay'], l['NSD_Pay'],
            l['Allowance_Pay'], l['Service_Charge_Pay'], l['Bonus_Adj'], l['Late_UT_Deduction'], l['Absence_Deduction'],
            l['Gross_Pay'], l['SSS_EE'], l['PhilHealth_EE'], l['PagIBIG_EE'], l['SSS_ER'], l['SSS_EC'], l['PhilHealth_ER'], l['PagIBIG_ER'],
            l['Withholding_Tax'], l['Vale_Deduction'], l['Vale_Breakdown_JSON'], l['Other_Deduction'], l['Other_Ded_Note'],
            l['Total_Deductions'], l['Net_Pay'], l['Basic_For_13th'], l['Accrual_13th'], l['Day_Notes'], l['Manual_Override']
        ))

    conn.commit()
    return run_id, len(computed_lines), tot_net


def _refresh_run_header_totals(cur, run_id, now_str):
    cur.execute("""
        SELECT COALESCE(SUM(Gross_Pay), 0) AS tg,
               COALESCE(SUM(Total_Deductions), 0) AS td,
               COALESCE(SUM(Net_Pay), 0) AS tn,
               COALESCE(SUM(SSS_ER + SSS_EC + PhilHealth_ER + PagIBIG_ER), 0) AS ter,
               COALESCE(SUM(Accrual_13th), 0) AS t13
        FROM HR_Payroll_Lines WHERE Run_ID = ?
    """, (run_id,))
    r = cur.fetchone()
    cur.execute("""
        UPDATE HR_Payroll_Runs
        SET Total_Gross=?, Total_Deductions=?, Total_Net=?, Total_Employer_Share=?, Total_13th_Accrual=?, Updated_At=?
        WHERE Run_ID=?
    """, (_peso(r['tg']), _peso(r['td']), _peso(r['tn']), _peso(r['ter']), _peso(r['t13']), now_str, run_id))


def _insert_payroll_expense(cur, exp_date, description, amount, payment_method, notes):
    """Posts payroll cleanly into the client store's Expenses table matching app.py's exact schema."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS Expenses (
            Expense_ID TEXT,
            Expense_Date TEXT,
            Expense_Type TEXT DEFAULT 'Operational',
            Description TEXT,
            Amount REAL,
            Category TEXT DEFAULT 'Misc Overhead',
            Payment_Method TEXT DEFAULT 'Petty Cash',
            Notes TEXT
        )
    """)
    cur.execute("SELECT Expense_ID FROM Expenses WHERE Expense_ID LIKE 'EXP%'")
    max_num = 0
    for (eid,) in cur.fetchall():
        if eid and str(eid)[3:].isdigit():
            max_num = max(max_num, int(str(eid)[3:]))
    exp_id = f"EXP{max_num + 1:04d}"
    cur.execute("""
        INSERT INTO Expenses (Expense_ID, Expense_Date, Expense_Type, Description, Amount, Category, Payment_Method, Notes)
        VALUES (?, ?, 'Operational', ?, ?, 'Payroll & Salaries', ?, ?)
    """, (exp_id, exp_date, description, _peso(amount), payment_method, notes))
    return exp_id


def load_payroll_tab_context(cur, dtr_ref_dt, settings, pay_year):
    """Loads all data required to render Tab 5 (Payroll Sheet, Vale Ledger, 13th-Month Tracker)."""
    from routes.staff_hr import get_cutoff_bounds

    c_start, c_end, c_lbl, payout_lbl = get_cutoff_bounds(dtr_ref_dt, settings)
    cs_iso, ce_iso = c_start.strftime('%Y-%m-%d'), c_end.strftime('%Y-%m-%d')

    cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Cutoff_Start = ? AND Cutoff_End = ?", (cs_iso, ce_iso))
    run_row = cur.fetchone()
    current_run = dict(run_row) if run_row else None

    payroll_lines = []
    payroll_lines_map = {}
    if current_run:
        cur.execute("SELECT * FROM HR_Payroll_Lines WHERE Run_ID = ? ORDER BY Station ASC, Display_Name ASC", (current_run['Run_ID'],))
        payroll_lines = [dict(r) for r in cur.fetchall()]
        payroll_lines_map = {str(l['Line_ID']): l for l in payroll_lines}

    # Recent Payroll Runs History
    cur.execute("SELECT * FROM HR_Payroll_Runs ORDER BY Cutoff_End DESC, Run_ID DESC LIMIT 12")
    payroll_history = [dict(r) for r in cur.fetchall()]

    # Vale / Cash Advance Ledger
    cur.execute("""
        SELECT v.*, e.Display_Name, e.Full_Name, e.Station
        FROM HR_Vale_Advances v
        JOIN HR_Employees e ON e.Emp_ID = v.Emp_ID
        ORDER BY CASE v.Status WHEN 'Active' THEN 0 ELSE 1 END, v.Date_Issued DESC, v.Vale_ID DESC
    """)
    vales_list = [dict(r) for r in cur.fetchall()]
    total_vale_outstanding = _peso(sum(_f(v['Remaining_Balance']) for v in vales_list if v['Status'] == 'Active'))

    # 13th-Month Pay Accrual Tracker (Aggregates Finalized Runs for selected Pay_Year)
    yr_str = str(pay_year)
    cur.execute("""
        SELECT l.Emp_ID, l.Full_Name, l.Display_Name, l.Station,
               COUNT(DISTINCT l.Run_ID) AS Cutoffs_Count,
               COALESCE(SUM(l.Basic_For_13th), 0) AS YTD_Basic,
               COALESCE(SUM(l.Accrual_13th), 0) AS YTD_Accrued
        FROM HR_Payroll_Lines l
        JOIN HR_Payroll_Runs r ON r.Run_ID = l.Run_ID
        WHERE r.Status = 'Finalized' AND r.Cutoff_End LIKE ?
        GROUP BY l.Emp_ID
        ORDER BY l.Station ASC, l.Display_Name ASC
    """, (f"{yr_str}-%",))
    raw_13th = [dict(r) for r in cur.fetchall()]

    cur.execute("""
        SELECT Emp_ID, COALESCE(SUM(Amount_Paid), 0) AS Released_Amt, MAX(Date_Released) AS Last_Released
        FROM HR_13th_Releases
        WHERE Pay_Year = ?
        GROUP BY Emp_ID
    """, (int(pay_year),))
    rel_map = {r['Emp_ID']: dict(r) for r in cur.fetchall()}

    tracker_13th = []
    tot_13th_accrued = 0.0
    tot_13th_released = 0.0
    for r in raw_13th:
        rel = rel_map.get(r['Emp_ID'], {})
        accr = _peso(r['YTD_Accrued'])
        paid = _peso(rel.get('Released_Amt', 0.0))
        bal = _peso(max(0.0, accr - paid))
        tot_13th_accrued += accr
        tot_13th_released += paid
        tracker_13th.append({
            'Emp_ID': r['Emp_ID'],
            'Full_Name': r['Full_Name'],
            'Display_Name': r['Display_Name'],
            'Station': r['Station'],
            'Cutoffs_Count': int(r['Cutoffs_Count'] or 0),
            'YTD_Basic': _peso(r['YTD_Basic']),
            'YTD_Accrued': accr,
            'Amount_Released': paid,
            'Balance_Due': bal,
            'Last_Released': rel.get('Last_Released', ''),
        })

    return {
        'current_run': current_run,
        'payroll_lines': payroll_lines,
        'payroll_lines_map': payroll_lines_map,
        'payroll_history': payroll_history,
        'vales_list': vales_list,
        'total_vale_outstanding': total_vale_outstanding,
        'tracker_13th': tracker_13th,
        'tot_13th_accrued': _peso(tot_13th_accrued),
        'tot_13th_released': _peso(tot_13th_released),
        'tot_13th_balance': _peso(max(0.0, tot_13th_accrued - tot_13th_released)),
        'pay_year': int(pay_year),
        'payroll_wallets': PAYROLL_WALLETS,
    }


def handle_payroll_post_action(conn, username, action, dtr_ref_dt, actor, extra_nav):
    """Handles all Phase 2A POST actions cleanly from staff_hr_home()."""
    from routes.staff_hr import _hr_redir
    import json

    cur = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    today_iso = date.today().strftime('%Y-%m-%d')

    # 1. COMPUTE / REFRESH CUTOFF PAYROLL
    if action == 'compute_payroll':
        sc_raw = _clean(request.form.get('service_charge_pool'), '')
        sc_pool = _f(sc_raw, 0.0) if sc_raw != '' else None
        ded_toggles = None
        skipped_lbls = []
        if 'cutoff_ded_flags_present' in request.form:
            ded_toggles = {
                'sss': request.form.get('run_ded_sss') == 'yes',
                'philhealth': request.form.get('run_ded_ph') == 'yes',
                'pagibig': request.form.get('run_ded_hdmf') == 'yes',
                'wht': request.form.get('run_ded_wht') == 'yes',
                'vale': request.form.get('run_ded_vale') == 'yes',
            }
            for k, lbl in [('sss', 'SSS'), ('philhealth', 'PhilHealth'), ('pagibig', 'Pag-IBIG'), ('wht', 'BIR Tax'), ('vale', 'Vale')]:
                if not ded_toggles[k]:
                    skipped_lbls.append(lbl)
        run_id, emp_cnt, tot_net = compute_and_save_payroll_run(
            conn, dtr_ref_dt, actor, service_charge_pool=sc_pool, ded_toggles=ded_toggles
        )
        skip_txt = f" (Skipped: {', '.join(skipped_lbls)})" if skipped_lbls else ""
        return _hr_redir(
            username, tab='payroll',
            msg=f"Computed payroll {run_id} for {emp_cnt} staff member(s) — Total Net Pay: ₱{tot_net:,.2f} (Draft){skip_txt}.",
            extra=extra_nav
        )

    # 2. INLINE ADJUSTMENT ON A SINGLE DRAFT PAYROLL LINE
    elif action == 'adjust_payroll_line':
        line_id = _i(request.form.get('line_id'), 0)
        cur.execute("""
            SELECT l.*, r.Status AS Run_Status
            FROM HR_Payroll_Lines l
            JOIN HR_Payroll_Runs r ON r.Run_ID = l.Run_ID
            WHERE l.Line_ID = ?
        """, (line_id,))
        row = cur.fetchone()
        if not row:
            return _hr_redir(username, tab='payroll', error='Payroll line not found.', extra=extra_nav)
        if row['Run_Status'] == 'Finalized':
            return _hr_redir(username, tab='payroll', error='Cannot edit a Finalized payroll run. Unlock it first.', extra=extra_nav)

        bonus_adj = _peso(_f(request.form.get('bonus_adj'), row['Bonus_Adj']))
        vale_ded = _peso(max(0.0, _f(request.form.get('vale_deduction'), row['Vale_Deduction'])))
        other_ded = _peso(max(0.0, _f(request.form.get('other_deduction'), row['Other_Deduction'])))
        other_note = _clean(request.form.get('other_ded_note'), '')
        wht_val = _peso(max(0.0, _f(request.form.get('withholding_tax'), row['Withholding_Tax'])))

        new_gross = _peso(max(0.0,
            _f(row['Basic_Pay']) + _f(row['Paid_Leave_Pay']) + _f(row['Holiday_Pay'])
            + _f(row['Rest_Day_Premium']) + _f(row['OT_Pay']) + _f(row['NSD_Pay'])
            + _f(row['Allowance_Pay']) + _f(row['Service_Charge_Pay']) + bonus_adj
            - _f(row['Late_UT_Deduction']) - _f(row['Absence_Deduction'])
        ))
        new_tot_ded = _peso(_f(row['SSS_EE']) + _f(row['PhilHealth_EE']) + _f(row['PagIBIG_EE']) + wht_val + vale_ded + other_ded)
        new_net = _peso(new_gross - new_tot_ded)

        cur.execute("""
            UPDATE HR_Payroll_Lines
            SET Bonus_Adj=?, Vale_Deduction=?, Other_Deduction=?, Other_Ded_Note=?,
                Withholding_Tax=?, Gross_Pay=?, Total_Deductions=?, Net_Pay=?, Manual_Override=1
            WHERE Line_ID=?
        """, (bonus_adj, vale_ded, other_ded, other_note, wht_val, new_gross, new_tot_ded, new_net, line_id))
        _refresh_run_header_totals(cur, row['Run_ID'], now_str)
        conn.commit()
        return _hr_redir(username, tab='payroll', msg=f"Updated payroll adjustments for {row['Display_Name']} — New Net Pay: ₱{new_net:,.2f}.", extra=extra_nav)

    # 3. FINALIZE & LOCK PAYROLL RUN (APPLIES VALE INSTALLMENTS + LOCKS 13TH-MONTH ACCRUAL)
    elif action == 'finalize_payroll':
        run_id = _clean(request.form.get('run_id'), '')
        cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Run_ID = ?", (run_id,))
        run = cur.fetchone()
        if not run:
            return _hr_redir(username, tab='payroll', error='Payroll run not found.', extra=extra_nav)
        if run['Status'] == 'Finalized':
            return _hr_redir(username, tab='payroll', msg=f"{run_id} is already Finalized.", extra=extra_nav)

        # Deduct Vale installments from HR_Vale_Advances
        cur.execute("SELECT Emp_ID, Vale_Deduction, Vale_Breakdown_JSON FROM HR_Payroll_Lines WHERE Run_ID = ?", (run_id,))
        vales_settled = 0
        for ln in cur.fetchall():
            v_amt = _peso(ln['Vale_Deduction'])
            if v_amt <= 0:
                continue
            try:
                vb = json.loads(ln['Vale_Breakdown_JSON'] or '[]')
            except Exception:
                vb = []
            rem_to_apply = v_amt
            if vb:
                for entry in vb:
                    if rem_to_apply <= 0:
                        break
                    vid = entry.get('vale_id')
                    cur.execute("SELECT Amount_Paid, Remaining_Balance FROM HR_Vale_Advances WHERE Vale_ID = ?", (vid,))
                    vr = cur.fetchone()
                    if not vr:
                        continue
                    apply_here = _peso(min(rem_to_apply, _f(vr['Remaining_Balance'])))
                    new_paid = _peso(_f(vr['Amount_Paid']) + apply_here)
                    new_rem = _peso(max(0.0, _f(vr['Remaining_Balance']) - apply_here))
                    new_st = 'Paid' if new_rem <= 0.005 else 'Active'
                    cur.execute("UPDATE HR_Vale_Advances SET Amount_Paid=?, Remaining_Balance=?, Status=?, Updated_At=? WHERE Vale_ID=?", (new_paid, new_rem, new_st, now_str, vid))
                    rem_to_apply = _peso(rem_to_apply - apply_here)
                    vales_settled += 1
            # Fallback if manager manually increased Vale_Deduction beyond breakdown
            if rem_to_apply > 0.01:
                cur.execute("SELECT Vale_ID, Amount_Paid, Remaining_Balance FROM HR_Vale_Advances WHERE Emp_ID=? AND Status='Active' AND Remaining_Balance > 0 ORDER BY Date_Issued ASC", (ln['Emp_ID'],))
                for vr in cur.fetchall():
                    if rem_to_apply <= 0.01:
                        break
                    apply_here = _peso(min(rem_to_apply, _f(vr['Remaining_Balance'])))
                    new_paid = _peso(_f(vr['Amount_Paid']) + apply_here)
                    new_rem = _peso(max(0.0, _f(vr['Remaining_Balance']) - apply_here))
                    new_st = 'Paid' if new_rem <= 0.005 else 'Active'
                    cur.execute("UPDATE HR_Vale_Advances SET Amount_Paid=?, Remaining_Balance=?, Status=?, Updated_At=? WHERE Vale_ID=?", (new_paid, new_rem, new_st, now_str, vr['Vale_ID']))
                    rem_to_apply = _peso(rem_to_apply - apply_here)
                    vales_settled += 1

        cur.execute("""
            UPDATE HR_Payroll_Runs
            SET Status='Finalized', Finalized_By=?, Finalized_At=?, Updated_At=?
            WHERE Run_ID=?
        """, (actor, now_str, now_str, run_id))
        conn.commit()
        return _hr_redir(
            username, tab='payroll',
            msg=f"Finalized & Locked Payroll {run_id} (₱{_f(run['Total_Net']):,.2f} Net). Logged 13th-Month accrual & applied {vales_settled} Vale deduction(s).",
            extra=extra_nav
        )

    # 4. UNLOCK / REOPEN A FINALIZED PAYROLL RUN (REVERSES VALE INSTALLMENTS CLEANLY)
    elif action == 'unlock_payroll':
        run_id = _clean(request.form.get('run_id'), '')
        cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Run_ID = ?", (run_id,))
        run = cur.fetchone()
        if not run or run['Status'] != 'Finalized':
            return _hr_redir(username, tab='payroll', error='Payroll run is not finalized.', extra=extra_nav)
        if _clean(run['Posted_Expense_ID'], ''):
            return _hr_redir(username, tab='payroll', error=f"Cannot unlock {run_id} because it was already posted to Store Expenses ({run['Posted_Expense_ID']}).", extra=extra_nav)

        cur.execute("SELECT Vale_Breakdown_JSON FROM HR_Payroll_Lines WHERE Run_ID = ?", (run_id,))
        for ln in cur.fetchall():
            try:
                vb = json.loads(ln['Vale_Breakdown_JSON'] or '[]')
            except Exception:
                vb = []
            for entry in vb:
                vid = entry.get('vale_id')
                amt = _peso(_f(entry.get('amount'), 0.0))
                if not vid or amt <= 0:
                    continue
                cur.execute("SELECT Total_Amount, Amount_Paid FROM HR_Vale_Advances WHERE Vale_ID = ?", (vid,))
                vr = cur.fetchone()
                if vr:
                    new_paid = _peso(max(0.0, _f(vr['Amount_Paid']) - amt))
                    new_rem = _peso(max(0.0, _f(vr['Total_Amount']) - new_paid))
                    cur.execute("UPDATE HR_Vale_Advances SET Amount_Paid=?, Remaining_Balance=?, Status='Active', Updated_At=? WHERE Vale_ID=?", (new_paid, new_rem, now_str, vid))

        cur.execute("UPDATE HR_Payroll_Runs SET Status='Draft', Finalized_By='', Finalized_At='', Updated_At=? WHERE Run_ID=?", (now_str, run_id))
        conn.commit()
        return _hr_redir(username, tab='payroll', msg=f"Reopened Payroll {run_id} to Draft (Vale balances restored).", alert_type='warning', extra=extra_nav)

    # 5. 1-CLICK POST FINALIZED PAYROLL TO STORE EXPENSES (ZERO DOUBLE-POSTING)
    elif action == 'post_payroll_to_expenses':
        run_id = _clean(request.form.get('run_id'), '')
        pay_method = _clean(request.form.get('payment_method'), 'Bank Transfer')
        if pay_method not in PAYROLL_WALLETS:
            pay_method = 'Bank Transfer'
        post_date = _clean(request.form.get('post_date'), today_iso) or today_iso

        cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Run_ID = ?", (run_id,))
        run = cur.fetchone()
        if not run:
            return _hr_redir(username, tab='payroll', error='Payroll run not found.', extra=extra_nav)
        if run['Status'] != 'Finalized':
            return _hr_redir(username, tab='payroll', error='Finalize & Lock the payroll run before posting to Store Expenses.', extra=extra_nav)
        if _clean(run['Posted_Expense_ID'], ''):
            return _hr_redir(username, tab='payroll', error=f"Already posted to Store Expenses as {run['Posted_Expense_ID']}.", extra=extra_nav)

        net_total = _peso(run['Total_Net'])
        if net_total <= 0:
            return _hr_redir(username, tab='payroll', error='Total Net Pay is ₱0.00 — nothing to post.', extra=extra_nav)

        desc = f"Staff Payroll — {run['Cutoff_Label']} [{run_id}]"
        notes = f"Auto-posted from Staff & HR Payroll {run_id} | Gross: PHP {_f(run['Total_Gross']):,.2f} | Ded: PHP {_f(run['Total_Deductions']):,.2f} | Net: PHP {net_total:,.2f} | Employer Share: PHP {_f(run['Total_Employer_Share']):,.2f} | By: {actor}"
        exp_id = _insert_payroll_expense(cur, post_date, desc, net_total, pay_method, notes)

        cur.execute("""
            UPDATE HR_Payroll_Runs
            SET Posted_Expense_ID=?, Posted_Payment_Method=?, Posted_At=?, Updated_At=?
            WHERE Run_ID=?
        """, (exp_id, pay_method, now_str, now_str, run_id))
        conn.commit()
        return _hr_redir(
            username, tab='payroll',
            msg=f"Posted Payroll {run_id} (₱{net_total:,.2f} via {pay_method}) to Store Expenses as {exp_id}!",
            extra=extra_nav
        )

    # 6. VALE / CASH ADVANCE LEDGER CRUD
    elif action == 'add_vale':
        emp_id = _clean(request.form.get('emp_id'), '')
        d_iss = _clean(request.form.get('date_issued'), today_iso) or today_iso
        cat = _clean(request.form.get('category'), 'Cash Advance (Vale)') or 'Cash Advance (Vale)'
        tot_amt = _peso(max(0.0, _f(request.form.get('total_amount'), 0.0)))
        inst_amt = _peso(max(0.0, _f(request.form.get('installment_amount'), tot_amt)))
        if inst_amt <= 0 or inst_amt > tot_amt:
            inst_amt = tot_amt
        notes = _clean(request.form.get('notes'), '')

        if not emp_id or tot_amt <= 0:
            return _hr_redir(username, tab='payroll', error='Select an employee and enter an amount greater than 0.', extra=extra_nav)

        vid = _next_seq_id(cur, 'HR_Vale_Advances', 'Vale_ID', 'VALE-', pad=4)
        cur.execute("""
            INSERT INTO HR_Vale_Advances (
                Vale_ID, Emp_ID, Date_Issued, Category, Total_Amount, Installment_Amount,
                Amount_Paid, Remaining_Balance, Status, Notes, Created_By, Created_At, Updated_At
            ) VALUES (?, ?, ?, ?, ?, ?, 0.0, ?, 'Active', ?, ?, ?, ?)
        """, (vid, emp_id, d_iss, cat, tot_amt, inst_amt, tot_amt, notes, actor, now_str, now_str))
        conn.commit()
        return _hr_redir(username, tab='payroll', msg=f"Logged {cat} {vid} (₱{tot_amt:,.2f} total, ₱{inst_amt:,.2f}/cutoff).", extra=extra_nav)

    elif action == 'settle_vale_manual':
        vid = _clean(request.form.get('vale_id'), '')
        cur.execute("SELECT Total_Amount FROM HR_Vale_Advances WHERE Vale_ID = ?", (vid,))
        vr = cur.fetchone()
        if vr:
            cur.execute("UPDATE HR_Vale_Advances SET Amount_Paid=?, Remaining_Balance=0.0, Status='Paid', Updated_At=? WHERE Vale_ID=?", (vr['Total_Amount'], now_str, vid))
            conn.commit()
        return _hr_redir(username, tab='payroll', msg=f"Marked {vid} as fully Paid.", extra=extra_nav)

    elif action == 'delete_vale':
        vid = _clean(request.form.get('vale_id'), '')
        cur.execute("DELETE FROM HR_Vale_Advances WHERE Vale_ID = ?", (vid,))
        conn.commit()
        return _hr_redir(username, tab='payroll', msg=f"Removed Vale record {vid}.", alert_type='warning', extra=extra_nav)

    # 7. RELEASE 13TH-MONTH PAY (+ OPTIONAL POST TO EXPENSES)
    elif action == 'release_13th_month':
        emp_id = _clean(request.form.get('emp_id'), '')
        pay_yr = _i(request.form.get('pay_year'), date.today().year)
        amt = _peso(max(0.0, _f(request.form.get('amount_paid'), 0.0)))
        rel_date = _clean(request.form.get('date_released'), today_iso) or today_iso
        pm = _clean(request.form.get('payment_method'), 'Cash')
        if pm not in PAYROLL_WALLETS:
            pm = 'Cash'
        post_exp = (request.form.get('post_to_expenses') == 'yes')
        notes = _clean(request.form.get('notes'), f'{pay_yr} 13th-Month Pay Release')

        if not emp_id or amt <= 0:
            return _hr_redir(username, tab='payroll', error='Employee and release amount > 0 are required.', extra=extra_nav)

        cur.execute("SELECT Full_Name FROM HR_Employees WHERE Emp_ID = ?", (emp_id,))
        erow = cur.fetchone()
        emp_nm = erow['Full_Name'] if erow else emp_id

        rel_id = _next_seq_id(cur, 'HR_13th_Releases', 'Release_ID', 'M13-', pad=4)
        exp_id = ''
        if post_exp:
            exp_id = _insert_payroll_expense(
                cur, rel_date,
                f"13th-Month Pay ({pay_yr}) — {emp_nm} [{rel_id}]",
                amt, pm, f"PD 851 13th-Month Pay release by {actor}. {notes}"
            )

        cur.execute("""
            INSERT INTO HR_13th_Releases (
                Release_ID, Pay_Year, Emp_ID, Amount_Paid, Date_Released, Payment_Method, Expense_ID, Notes, Created_By, Created_At
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (rel_id, pay_yr, emp_id, amt, rel_date, pm, exp_id, notes, actor, now_str))
        conn.commit()
        exp_txt = f" & posted to Expenses ({exp_id})" if exp_id else ""
        return _hr_redir(username, tab='payroll', msg=f"Released ₱{amt:,.2f} 13th-Month Pay to {emp_nm} ({rel_id}){exp_txt}.", extra=extra_nav)

    return None


# ==============================================================================
# MOUNT PRINTABLE PAYSLIP & PAYROLL REGISTER ROUTES ONTO staff_hr_bp
# ==============================================================================
def register_payroll_routes(bp):
    from routes.staff_hr import _guard_hr_access, _get_conn, ensure_hr_tables

    @bp.route('/portal/<username>/staff/payroll/<run_id>/print')
    def print_payroll_payslips(username, run_id):
        guard = _guard_hr_access(username)
        if guard:
            return guard
        username = username.lower().strip()
        emp_filter = _clean(request.args.get('emp_id'), '')
        mode = _clean(request.args.get('mode'), 'payslips').lower()  # payslips | register

        conn = _get_conn(username)
        ensure_hr_tables(conn)
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM HR_Payroll_Runs WHERE Run_ID = ?", (run_id,))
            run_row = cur.fetchone()
            if not run_row:
                return redirect(f"/portal/{username}/staff?tab=payroll&error={quote('Payroll run not found.')}")
            run = dict(run_row)

            if emp_filter:
                cur.execute("""
                    SELECT l.*, e.Position, e.SSS_No, e.PhilHealth_No, e.PagIBIG_No, e.TIN_No
                    FROM HR_Payroll_Lines l
                    LEFT JOIN HR_Employees e ON e.Emp_ID = l.Emp_ID
                    WHERE l.Run_ID = ? AND l.Emp_ID = ?
                """, (run_id, emp_filter))
            else:
                cur.execute("""
                    SELECT l.*, e.Position, e.SSS_No, e.PhilHealth_No, e.PagIBIG_No, e.TIN_No
                    FROM HR_Payroll_Lines l
                    LEFT JOIN HR_Employees e ON e.Emp_ID = l.Emp_ID
                    WHERE l.Run_ID = ?
                    ORDER BY l.Station ASC, l.Display_Name ASC
                """, (run_id,))
            lines = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        return render_template(
            'staff_payslip_print.html',
            username=username,
            run=run,
            lines=lines,
            mode=mode,
            single_emp=bool(emp_filter),
            today_str=datetime.now().strftime('%B %d, %Y')
        )
