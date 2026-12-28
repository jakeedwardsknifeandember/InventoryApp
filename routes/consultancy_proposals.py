# routes/consultancy_proposals.py - Phase 2A: Modular Proposal & Binding Service Agreement Builder + Master Service Catalog
from flask import request, redirect, session, render_template
from datetime import datetime, timedelta
from urllib.parse import quote
import sqlite3
import json
import math
import re

DEFAULT_PROVIDER_PROFILE = {
    'company_name': 'Knife and Ember Food Consultancy Services',
    'short_name': 'KNIFE & EMBER',
    'representative': 'Jake-Edwards L. Yboa, FSCO',
    'title': 'Lead Consultant / Founder',
    'auditor_title': 'Lead Auditor / Founder',
    'address': 'San Jose del Monte, Bulacan, 3023, Philippines',
    'emails': 'connect@knifeandember.com | jakeedwards@knifeandember.com',
    'phone': '+639761178479',
}

DEFAULT_GOVERNING_VENUE = (
    'the proper courts of San Jose del Monte, Bulacan or Metro Manila, '
    'at the sole election of the Service Provider, to the exclusion of all other venues'
)

ENGAGEMENT_TYPES = {
    'RETAINER': 'Food Safety Retainer',
    'STORE_OPENING': 'Turnkey Store Opening',
    'ONE_TIME': 'One-Time / Modular Service',
    'HYBRID': 'Hybrid / Custom Bundle',
}

PROPOSAL_STATUSES = ['Draft', 'Sent', 'Negotiating', 'Signed', 'Active', 'Completed', 'Declined']

DEFAULT_SERVICE_CATALOG = [
    (
        'SRV-0001', 'Store Opening Consultancy Program (Turnkey)', 'Store Opening', 'PACKAGE',
        300000.0, 'package',
        'Kitchen and Bar Layout Optimization (Ergonomics, Equipment Placement & Spatial Workflow)\n'
        'Menu Development and Engineering (Signature Food & Beverage Formulation)\n'
        'Comprehensive Product Costing (Gram/mL raw ingredient costing, yields & margin analysis)\n'
        'Food and Beverage Management Systems & Cost Control Controls\n'
        'Basic Food Handling and Safety Training for Food Handlers (Sanitation & Hygiene Baseline)\n'
        'Equipment Handling & Calibration Training (Proper usage, cleaning & preventive care)\n'
        'Inventory Management Training (Par-stock levels, wastage tracking & ordering systems)\n'
        'Customized Store Operations Manual (SOPs, Opening/Closing checklists, Stations & Flow)\n'
        'Customer Service Training (Hospitality standards, upselling & guest relations coaching)\n'
        '10 Days Intensive Hands-On Training On-Site (Client Store)\n'
        'Full Operational Mock Service & Stress-Testing Simulation\n'
        'Opening Day Supervision, Live Workflow Adjustments & Technical Handover'
    ),
    (
        'SRV-0002', 'Food Safety Retainer — Month 1 FSMS Architecture & Setup', 'Food Safety & Retainer', 'ONE_TIME',
        35000.0, 'setup',
        'Establishment-specific FSMS Manual (GHP, PRP & Sanitation SOPs aligned with RA 10611)\n'
        'Compliance Toolkit Implementation (Cold Chain Logs, Sanitization Checklists, FIFO Matrices, Chemical Dilution Logs)\n'
        'Baseline On-Site Crew Food Safety Seminar (up to 15 pax; excess attendees billed at PHP 1,500/head)'
    ),
    (
        'SRV-0003', 'Food Safety Retainer — Primary Store Monthly Oversight', 'Food Safety & Retainer', 'RECURRING',
        17500.0, 'month',
        'One (1) Unannounced Physical Food Safety Audit per Month\n'
        'Monthly 20-Minute Staff Hazard Talk & Competency Quiz\n'
        'Formal CAPA Report with Photo Evidence within 24-48 Hours\n'
        'Bi-Weekly Remote Digital Log Verification (Viber/WhatsApp)\n'
        'Concurrent Quality, Portioning & Plating Consistency Spot-Check\n'
        'Monthly Executive Compliance Score Review & Remote LGU Advisory Shield'
    ),
    (
        'SRV-0004', 'Food Safety Retainer — Additional Site / Commissary Add-On', 'Food Safety & Retainer', 'RECURRING',
        10000.0, 'month',
        'Monthly Unannounced Physical Audit for Central Commissary / Secondary Facility\n'
        'Bulk Prep, Cold Storage, Receiving & Dispatch Sanitation Evaluation\n'
        'Integrated CAPA Reporting & Bi-Weekly Remote Log Verification for Secondary Site'
    ),
    (
        'SRV-0005', 'On-Site Staff Food Safety Training Seminar (Up to 25 Pax)', 'Training & Hygiene', 'ONE_TIME',
        25000.0, 'session',
        'Intensive Half-Day / Full-Day Food Safety & Hygiene Certification Seminar (up to 25 pax)\n'
        'Danger Zone Controls, Cross-Contamination Prevention, Personal Hygiene & Chemical Dilution\n'
        'Practical Competency Assessment & Attendance Certificates'
    ),
    (
        'SRV-0006', 'Food Menu Development & Costing (Per Food Item)', 'Menu Development', 'PER_ITEM',
        3000.0, 'food item',
        'Commercial Culinary Recipe Formulation & Standardization (Exact Grammage)\n'
        'AP-to-EP Yield Costing, Portion Control & Target Margin Engineering\n'
        'Step-by-Step Prep SOP, Plating Guide & Holding Shelf-Life Specs'
    ),
    (
        'SRV-0007', 'Beverage / Drink Menu Development & Costing (Per Drink Item)', 'Menu Development', 'PER_ITEM',
        2000.0, 'drink item',
        'Signature Coffee, Non-Coffee, or Specialty Beverage Formulation (Exact mL/g Specs)\n'
        'Cup/Packaging Costing & Hot/Iced Variant Standardization\n'
        'Bar Build Sequence, Garnish Standards & Calibration Notes'
    ),
    (
        'SRV-0008', 'Kitchen & Bar Layout Optimization', 'Layout & Workflow', 'ONE_TIME',
        35000.0, 'layout',
        'Operational Ergonomics, Station Flow & Bottleneck Elimination Mapping\n'
        'Commercial Equipment Placement & Work-Triangle Optimization\n'
        'Equipment Specification & Smallwares Sourcing List'
    ),
    (
        'SRV-0009', 'Comprehensive Product Costing & Menu Engineering', 'Costing & Systems', 'ONE_TIME',
        25000.0, 'menu',
        'Full Bill-of-Materials (BOM) Gram/mL Raw Ingredient Costing\n'
        'Food Cost % Benchmarking, Pricing Tiers & Contribution Margin Matrix\n'
        'Waste & Yield Calibration Templates'
    ),
    (
        'SRV-0010', 'Customized Store Operations Manual & SOP Checklists', 'Operations & Manuals', 'ONE_TIME',
        35000.0, 'manual',
        'Store-Specific BOH & FOH Standard Operating Procedures Manual\n'
        'Opening, Mid-Shift Handover, and Closing Sanitation Checklists\n'
        'Station Role Duties & Daily Management Audit Forms'
    ),
    (
        'SRV-0011', 'Equipment & Espresso Grinder Calibration Training', 'Training & Hygiene', 'ONE_TIME',
        10000.0, 'day',
        'Espresso Machine Extraction, Pressure/Temp Checks & Grinder Dial-In\n'
        'Commercial Kitchen Equipment Safe Handling (Fryers, Ovens, Chillers)\n'
        'Daily Backflushing & Preventive Cleaning Maintenance Protocols'
    ),
    (
        'SRV-0012', 'Inventory Management & Cost Control Setup', 'Costing & Systems', 'ONE_TIME',
        20000.0, 'store',
        'Par-Stock Thresholds, Receiving & FIFO Rotation Framework\n'
        'Daily Wastage Tracking & Variance Audit Workflow Training\n'
        'Supplier Ordering & Stock Count Templates'
    ),
    (
        'SRV-0013', 'Customer Service & FOH Hospitality Training', 'Training & Hygiene', 'ONE_TIME',
        15000.0, 'day',
        'Guest Greeting Standards, Table Touches & Hospitality Etiquette\n'
        'Menu Upselling, Beverage Pairing & Average Check Growth Coaching\n'
        'Complaint Handling & Service Recovery Scripts'
    ),
    (
        'SRV-0014', 'Additional On-Site Training / Supervision Day', 'Add-Ons', 'ADD_ON',
        7500.0, 'day',
        'Full 8-Hour Additional On-Site Training, Line Supervision, or Mock Service Day (Lead Consultant + Assistant)'
    ),
    (
        'SRV-0015', 'Additional Layout / Site Inspection Visit', 'Add-Ons', 'ADD_ON',
        5000.0, 'visit',
        'Additional Physical On-Site Walkthrough, Contractor Alignment, or Pre-Opening Readiness Check'
    ),
]

DEFAULT_STORE_OPENING_ROADMAP = [
    {
        'day': 'Day 1',
        'title': 'Kitchen/Bar Layout Alignment & Food Safety Baseline',
        'tasks': (
            'Kitchen and bar spatial workflow verification and station ergonomics setup\n'
            'Basic Food Handling and Safety Training for all staff (personal hygiene, temperature control, cross-contamination)\n'
            'Initial deep-clean inspection, sanitation stations, and prep-line calibration'
        ),
        'result': 'Establish an uncompromised food safety baseline and verify physical layout efficiency.'
    },
    {
        'day': 'Day 2',
        'title': 'Equipment Handling, Calibration & Tool Setup',
        'tasks': (
            'Comprehensive equipment handling training (espresso machine, grinder, fryers, ovens, chillers)\n'
            'Grinder calibration, temperature testing, and preventive cleaning maintenance protocols\n'
            'Smallwares, tools, and workstation organization according to ergonomic guidelines'
        ),
        'result': 'Ensure all staff operate and maintain commercial equipment safely and accurately.'
    },
    {
        'day': 'Days 3 - 5',
        'title': 'Intensive Menu Execution & Technical Recipe Training',
        'tasks': (
            'Hands-on culinary and beverage recipe preparation across all developed menu items\n'
            'Portion control drills down to gram/mL measurements to protect targeted food costs\n'
            'Standardization of prep items, mother sauces, batching guidelines, and storage shelf-life\n'
            'Plating, garnish, and beverage presentation alignment'
        ),
        'result': 'Guarantee recipe consistency, exact portion control, and speed of assembly across all shifts.'
    },
    {
        'day': 'Day 6',
        'title': 'Inventory Management & Cost Control Systems',
        'tasks': (
            'Implementation of customized inventory tracking sheets and par-stock levels\n'
            'Daily wastage tracking sheet training and shelf-life rotation (FIFO standard)\n'
            'Receiving protocols, vendor order templates, and commissary-to-store logistics check'
        ),
        'result': 'Safeguard product costing, minimize shrinkage, and enforce tight stock control.'
    },
    {
        'day': 'Day 7',
        'title': 'Store Operations Manual & SOP Drills',
        'tasks': (
            'Walkthrough of the customized Store Operations Manual with managers and team leads\n'
            'Opening, mid-shift transition, and closing cleaning checklists execution\n'
            'Station-to-station ticket dispatching, expediting protocols, and cross-station coordination'
        ),
        'result': 'Embed standard operational procedures into daily habits and clarify staff role duties.'
    },
    {
        'day': 'Day 8',
        'title': 'Customer Service Coaching & FOH Hospitality',
        'tasks': (
            'Front-of-house customer service training (greeting standards, hospitality etiquette, table touches)\n'
            'Effective menu upselling techniques and beverage pairing coaching\n'
            'Service recovery guidelines and professional handling of guest complaints'
        ),
        'result': 'Elevate the customer journey, increase average check size, and standardize guest hospitality.'
    },
    {
        'day': 'Day 9',
        'title': 'Full Mock Service Simulation (Dry Run Stress Test)',
        'tasks': (
            'Morning Session: Full station prep, batching, and inventory pull\n'
            'Afternoon Session: Full operational simulation under simulated live-rush stress conditions\n'
            'Ticket time testing, bottleneck identification, and real-time line re-balancing\n'
            'End-of-day debrief, operational corrections, and management calibration'
        ),
        'result': 'Stress-test the team\'s speed, coordination, and quality before opening to paying customers.'
    },
    {
        'day': 'Day 10',
        'title': 'Live Launch Supervision & Technical Handover',
        'tasks': (
            'Opening day on-site floor supervision and active line troubleshooting\n'
            'Real-time kitchen line and bar management adjustments during live commercial service\n'
            'Final performance review, management turnover, and master digital file handover'
        ),
        'result': 'Ensure a confident public launch with established operational independence.'
    },
]

CLAUSE_DEFINITIONS = [
    ('non_vat_ewt', 'Non-VAT Pricing & BIR Form 2307 (Withholding Tax)', 'ALL'),
    ('menu_caps_food_drink', 'Menu Scope Caps (Separate Food & Drink Excess Rates + Revisions)', 'PROJECT'),
    ('construction_delay', 'Construction Delay, 90-Day Project Window & 6-Month Dormancy', 'PROJECT'),
    ('site_readiness', 'Site-Readiness Prerequisite (72-Hour Notice Before Day 1)', 'PROJECT'),
    ('overtime_rule', '8-Hour Daily Cap & Overtime Billing Rule', 'PROJECT'),
    ('layout_disclaimer', 'Operational Ergonomics vs. Architectural / MEP Engineering Disclaimer', 'PROJECT'),
    ('ip_boundary', 'Intellectual Property Boundary & Payment-Gated Single-Store License', 'ALL'),
    ('no_profit_guarantee', 'No Revenue or Profitability Guarantee Disclaimer', 'PROJECT'),
    ('client_expenses', 'Client-Covered Expenses (Travel, Lodging, Meals & Training Marketlist)', 'PROJECT'),
    ('separate_visit_logistics', 'Multi-Site Separate-Visit & Out-of-Town Logistics Surcharge', 'RETAINER'),
    ('unannounced_audit_20min', 'Unimpeded Audit Access & 20-Minute Delayed Entry Safeguard', 'RETAINER'),
    ('pdc_dishonor_suspension', 'PDC Dishonor (48h Replacement / 5-Day Acceleration) & 5th-of-Month Suspension', 'RETAINER'),
    ('lgu_advisory_cap', 'LGU Regulatory Advisory Shield (Remote Included / On-Site Emergency Billed)', 'RETAINER'),
    ('discount_clawback', 'Bundled Discount Clawback / Cross-Default Protection', 'CUSTOM'),
    ('renovation_pause_cap', 'Temporary Closure, Renovation Pause (Max 30 Days) & Relocation', 'RETAINER'),
    ('advisory_hold_harmless', 'Purely Advisory Status, Limitation of Liability & Hold Harmless (RA 10611)', 'ALL'),
    ('content_media_privacy', 'Documentation, Generic Marketing Rights, 10% Confidentiality & Data Privacy (RA 10173)', 'ALL'),
    ('non_solicitation', 'Mutual Non-Solicitation / Anti-Poaching (12 Months)', 'ALL'),
    ('solidary_guaranty', 'Personal Solidary Guaranty (Joint & Several Liability — BP 22 & Civil Code)', 'ALL'),
    ('governing_law_venue', 'Nationwide PH Governing Law, 15-Day Mediation, Exclusive Venue & Force Majeure', 'ALL'),
]


def _default_clauses_for_type(engagement_type):
    et = str(engagement_type or 'ONE_TIME').upper()
    is_ret = et in ('RETAINER', 'HYBRID')
    is_proj = et in ('STORE_OPENING', 'ONE_TIME', 'HYBRID')
    return {
        'non_vat_ewt': True,
        'menu_caps_food_drink': is_proj,
        'construction_delay': is_proj,
        'site_readiness': is_proj,
        'overtime_rule': is_proj,
        'layout_disclaimer': is_proj,
        'ip_boundary': True,
        'no_profit_guarantee': is_proj,
        'client_expenses': is_proj,
        'separate_visit_logistics': is_ret,
        'unannounced_audit_20min': is_ret,
        'pdc_dishonor_suspension': is_ret,
        'lgu_advisory_cap': is_ret,
        'discount_clawback': False,
        'renovation_pause_cap': is_ret,
        'advisory_hold_harmless': True,
        'content_media_privacy': True,
        'non_solicitation': True,
        'solidary_guaranty': True,
        'governing_law_venue': True,
    }


def _clean_text(val, default=''):
    if val is None:
        return default
    text = str(val).strip()
    if text.lower() in ('nan', 'none', 'null'):
        return default
    return (
        text.replace('\u2018', "'")
            .replace('\u2019', "'")
            .replace('\u201c', '"')
            .replace('\u201d', '"')
    )


def _safe_float(val, default=0.0):
    if val is None:
        return default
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


def _safe_int(val, default=0):
    return int(round(_safe_float(val, float(default))))


def _next_seq_id(cursor, table_name, id_col, prefix, pad=4):
    cursor.execute(f"SELECT {id_col} FROM {table_name} WHERE {id_col} LIKE ?", (f"{prefix}%",))
    max_num = 0
    p_len = len(prefix)
    for (eid,) in cursor.fetchall():
        if not eid:
            continue
        suf = str(eid)[p_len:]
        if suf.isdigit():
            v = int(suf)
            if v > max_num:
                max_num = v
    return f"{prefix}{max_num + 1:0{pad}d}"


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


def ensure_proposal_tables(conn):
    """Creates and safely migrates Phase 2A Proposal & Service Catalog tables inside consultancy_hq.db."""
    cur = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Master_Service_Catalog (
            Service_ID TEXT PRIMARY KEY,
            Service_Name TEXT NOT NULL,
            Category TEXT DEFAULT 'General',
            Billing_Type TEXT DEFAULT 'ONE_TIME',
            Default_Rate REAL DEFAULT 0.0,
            Unit_Label TEXT DEFAULT 'package',
            Default_Deliverables TEXT DEFAULT '',
            Active TEXT DEFAULT 'Yes',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Consultancy_Proposals (
            Proposal_ID TEXT PRIMARY KEY,
            Proposal_Code TEXT UNIQUE NOT NULL,
            Title TEXT NOT NULL,
            Engagement_Type TEXT NOT NULL DEFAULT 'ONE_TIME',
            Status TEXT NOT NULL DEFAULT 'Draft',
            Client_Company TEXT NOT NULL,
            Client_Rep TEXT DEFAULT '',
            Client_Designation TEXT DEFAULT '',
            Client_Address TEXT DEFAULT '',
            Secondary_Address TEXT DEFAULT '',
            Client_Email TEXT DEFAULT '',
            Client_Phone TEXT DEFAULT '',
            Linked_Client_Slug TEXT DEFAULT '',
            Issue_Date TEXT DEFAULT '',
            Valid_Until TEXT DEFAULT '',
            Effective_Date TEXT DEFAULT '',
            Tax_Mode TEXT DEFAULT 'NON_VAT',
            Subtotal REAL DEFAULT 0.0,
            Discount_Amount REAL DEFAULT 0.0,
            Discount_Note TEXT DEFAULT '',
            Content_Restriction_Enabled INTEGER DEFAULT 0,
            Content_Restriction_Pct REAL DEFAULT 10.0,
            Content_Restriction_Fee REAL DEFAULT 0.0,
            Out_Of_Town_Enabled INTEGER DEFAULT 0,
            Out_Of_Town_Fee REAL DEFAULT 2500.0,
            Separate_Visit_Fee REAL DEFAULT 2500.0,
            Total_Contract_Value REAL DEFAULT 0.0,
            Retainer_Term_Months INTEGER DEFAULT 12,
            Retainer_Setup_Fee REAL DEFAULT 35000.0,
            Retainer_Monthly_Fee REAL DEFAULT 15000.0,
            Retainer_AddSite_Monthly REAL DEFAULT 0.0,
            Retainer_Base_Setup_Ref REAL DEFAULT 35000.0,
            Payment_Mode TEXT DEFAULT 'MILESTONES',
            Food_Items_Included INTEGER DEFAULT 15,
            Drink_Items_Included INTEGER DEFAULT 15,
            Excess_Food_Rate REAL DEFAULT 3000.0,
            Excess_Drink_Rate REAL DEFAULT 2000.0,
            Revision_Rounds INTEGER DEFAULT 2,
            Training_Days INTEGER DEFAULT 10,
            Daily_Hours_Cap INTEGER DEFAULT 8,
            Overtime_Hourly_Rate REAL DEFAULT 1500.0,
            Extra_Training_Day_Rate REAL DEFAULT 7500.0,
            Extra_Layout_Visit_Rate REAL DEFAULT 5000.0,
            Project_Window_Days INTEGER DEFAULT 90,
            Standby_Fee REAL DEFAULT 15000.0,
            Governing_Venue TEXT DEFAULT '',
            Custom_Scope_Notes TEXT DEFAULT '',
            Roadmap_JSON TEXT DEFAULT '[]',
            Payment_Tranches_JSON TEXT DEFAULT '[]',
            Clauses_JSON TEXT DEFAULT '{}',
            PDC_Bank TEXT DEFAULT '',
            PDC_Account_Name TEXT DEFAULT '',
            PDC_Check_Numbers TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Updated_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Consultancy_Proposal_Items (
            Item_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Proposal_ID TEXT NOT NULL,
            Service_ID TEXT DEFAULT '',
            Item_Name TEXT NOT NULL,
            Item_Group TEXT DEFAULT 'Core Service',
            Quantity REAL NOT NULL DEFAULT 1.0,
            Unit_Label TEXT DEFAULT 'package',
            Unit_Price REAL NOT NULL DEFAULT 0.0,
            Line_Total REAL NOT NULL DEFAULT 0.0,
            Deliverables TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_prop_items_pid ON Consultancy_Proposal_Items(Proposal_ID)")

    # Seed Master_Service_Catalog once if empty
    cur.execute("SELECT COUNT(*) FROM Master_Service_Catalog")
    if cur.fetchone()[0] == 0:
        for sid, sname, cat, btype, rate, ulabel, deliv in DEFAULT_SERVICE_CATALOG:
            cur.execute("""
                INSERT INTO Master_Service_Catalog (
                    Service_ID, Service_Name, Category, Billing_Type, Default_Rate,
                    Unit_Label, Default_Deliverables, Active, Updated_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes', ?)
            """, (sid, sname, cat, btype, rate, ulabel, deliv, now_str))


def _load_full_proposal(cur, proposal_id):
    cur.execute("SELECT * FROM Consultancy_Proposals WHERE Proposal_ID = ?", (proposal_id,))
    row = cur.fetchone()
    if not row:
        return None
    prop = dict(row)
    cur.execute(
        "SELECT * FROM Consultancy_Proposal_Items WHERE Proposal_ID = ? ORDER BY Item_ID ASC",
        (proposal_id,)
    )
    prop['line_items'] = [dict(r) for r in cur.fetchall()]

    for j_col, key_out, default_val in [
        ('Roadmap_JSON', 'roadmap', []),
        ('Payment_Tranches_JSON', 'tranches', []),
        ('Clauses_JSON', 'clauses', _default_clauses_for_type(prop.get('Engagement_Type'))),
    ]:
        try:
            parsed = json.loads(prop.get(j_col) or '')
            prop[key_out] = parsed if isinstance(parsed, type(default_val)) else default_val
        except Exception:
            prop[key_out] = default_val

    if not _clean_text(prop.get('Governing_Venue'), ''):
        prop['Governing_Venue'] = DEFAULT_GOVERNING_VENUE

    prop['engagement_label'] = ENGAGEMENT_TYPES.get(
        _clean_text(prop.get('Engagement_Type'), 'ONE_TIME').upper(),
        'Consultancy Service'
    )
    return prop


def _build_retainer_schedule_tranches(term_months, setup_fee, combined_monthly, addon_items_sum, discount_amt, cr_enabled, cr_pct, payment_mode):
    """Auto-generates exact Retainer billing schedule (no manual milestones needed) matching Total_Contract_Value."""
    term_m = max(1, int(term_months or 12))
    rec_cycles = max(0, term_m - 1)
    cr_mult = (1.0 + (cr_pct / 100.0)) if cr_enabled else 1.0

    raw_upfront = max(0.0, setup_fee + addon_items_sum - discount_amt)
    leftover_disc = max(0.0, discount_amt - (setup_fee + addon_items_sum))
    raw_recurring_total = max(0.0, rec_cycles * combined_monthly - leftover_disc)

    upfront_final = round(raw_upfront * cr_mult, 2)
    recurring_total_final = round(raw_recurring_total * cr_mult, 2)
    monthly_final = round(recurring_total_final / rec_cycles, 2) if rec_cycles > 0 else 0.0
    grand_total = round(upfront_final + recurring_total_final, 2)

    pm = str(payment_mode or 'PDC').upper()
    if pm == 'LUMP_SUM':
        return [{
            'label': f'Full {term_m}-Month Lump-Sum Advance (100%)',
            'pct': 100.0,
            'amount': grand_total,
            'due_when': '100% payable upon contract signing via cleared bank transfer.'
        }]

    if pm == 'DEPOSIT' and rec_cycles >= 1:
        sign_total = round(upfront_final + monthly_final, 2)
        rem_cycles = max(0, rec_cycles - 1)
        rem_total = round(max(0.0, grand_total - sign_total), 2)
        rows = [{
            'label': f'Upon Signing: Month 1 Setup + 1-Mo Advance Deposit (Covers Month {term_m})',
            'pct': 0.0,
            'amount': sign_total,
            'due_when': 'Payable upon signing via bank transfer. Advance deposit applies to final month (forfeited on early cancellation).'
        }]
        if rem_cycles > 0:
            rows.append({
                'label': f'Monthly Bank Transfers ({rem_cycles} cycle(s) @ PHP {monthly_final:,.2f}/mo)',
                'pct': 0.0,
                'amount': rem_total,
                'due_when': f'Due on or before the 5th day of each month (Months 2 to {term_m - 1}).'
            })
        return rows

    rows = []
    if upfront_final > 0:
        rows.append({
            'label': 'Month 1 FSMS Architecture & Onboarding Setup' + (' + Add-Ons' if addon_items_sum > 0 else ''),
            'pct': 0.0,
            'amount': upfront_final,
            'due_when': 'Payable upon contract signing via cash or cleared bank transfer.'
        })
    if rec_cycles > 0 and recurring_total_final > 0:
        rows.append({
            'label': f'Months 2-{term_m} Monthly Retainer ({rec_cycles} PDCs @ PHP {monthly_final:,.2f}/mo)',
            'pct': 0.0,
            'amount': recurring_total_final,
            'due_when': f'Issued upon signing as {rec_cycles} Post-Dated Checks dated strictly for the 5th day of each month (Months 2-{term_m}).'
        })
    return rows


def _build_computed_tranches(raw_tranches, total_value):
    """Recalculates exact PHP amounts for percentage-based or fixed-amount tranches."""
    cleaned = []
    for idx, tr in enumerate(raw_tranches or [], start=1):
        label = _clean_text(tr.get('label'), f'Milestone {idx}')
        pct = max(0.0, min(100.0, _safe_float(tr.get('pct'), 0.0)))
        fixed_amt = max(0.0, _safe_float(tr.get('amount'), 0.0))
        due_when = _clean_text(tr.get('due_when'), '')
        if pct > 0:
            amt = round(total_value * (pct / 100.0), 2)
        else:
            amt = round(fixed_amt, 2)
        cleaned.append({
            'label': label,
            'pct': round(pct, 1),
            'amount': amt,
            'due_when': due_when,
        })
    return cleaned


def _build_legal_articles(prop):
    """
    Generates clear, fair, zero-loophole numbered contract articles dynamically from proposal values
    and enabled clause flags. Used directly by the Binding Service Agreement print view.
    """
    cl = prop.get('clauses') or {}
    et = _clean_text(prop.get('Engagement_Type'), 'ONE_TIME').upper()
    is_retainer = et in ('RETAINER', 'HYBRID')
    has_secondary = bool(_clean_text(prop.get('Secondary_Address'), ''))
    total_val = _safe_float(prop.get('Total_Contract_Value'), 0.0)
    tax_mode = _clean_text(prop.get('Tax_Mode'), 'NON_VAT').upper()

    articles = []

    # 1. SCOPE OF SERVICES & DELIVERABLES
    scope_paras = []
    if et == 'RETAINER':
        scope_paras.append(
            f"Phase 1 — FSMS Architecture & Onboarding Setup (Month 1): Prior to recurring audit visits, the Consultant "
            f"shall construct and deploy the Client's baseline Food Safety Management System (FSMS) aligned with "
            f"Republic Act No. 10611 (Food Safety Act of 2013), covering Good Hygiene Practices (GHP), Prerequisite "
            f"Programs (PRP), sanitation SOPs, customized monitoring toolkits (cold-chain logs, receiving/FIFO matrices, "
            f"chemical dilution guides), and baseline crew alignment."
        )
        site_desc = "both the Primary Retail Store and the Secondary / Central Commissary Facility" if has_secondary else "the Client's Primary Establishment"
        scope_paras.append(
            f"Phase 2 — Ongoing Compliance & Oversight Services (Month 2 Onwards): Starting in Month 2 through Month "
            f"{prop['Retainer_Term_Months']}, the Consultant shall deliver unannounced monthly physical food safety audits "
            f"across {site_desc}, 20-minute on-duty Staff Hazard Talks with competency quizzes, formal Corrective and "
            f"Preventive Action (CAPA) reports with photo evidence within 24 to 48 hours, bi-weekly remote digital log "
            f"verification (Viber/WhatsApp), concurrent quality/portioning spot-checks, and monthly executive compliance reviews."
        )
    elif et == 'STORE_OPENING':
        scope_paras.append(
            f"Turnkey Store Opening Program: The Consultant shall deliver the complete Store Opening Consultancy Program "
            f"itemized in Schedule A, including workflow optimization, menu engineering, exact gram/mL product costing, "
            f"food safety baseline training, operations manual authoring, and {prop['Training_Days']} days of intensive "
            f"hands-on on-site training, mock service stress-testing, and live opening-day supervision."
        )
    else:
        scope_paras.append(
            "Contracted Consultancy Deliverables: The Consultant shall execute and deliver strictly the specific modular "
            "services, quantities, and deliverables itemized in Schedule A (Scope of Work & Fee Breakdown). Any task, "
            "branch expansion, or additional service not expressly listed in Schedule A shall require a written Change Order "
            "and corresponding fee adjustment prior to execution."
        )

    if _clean_text(prop.get('Custom_Scope_Notes'), ''):
        scope_paras.append(f"Special Engagement Notes: {prop['Custom_Scope_Notes']}")

    articles.append({'title': 'Scope of Services & Deliverables', 'paragraphs': scope_paras})

    # 2. MENU SCOPE CAPS, SEPARATE FOOD/DRINK PRICING & REVISIONS (if enabled)
    if cl.get('menu_caps_food_drink'):
        food_cap = _safe_int(prop.get('Food_Items_Included'), 0)
        drink_cap = _safe_int(prop.get('Drink_Items_Included'), 0)
        ex_food = _safe_float(prop.get('Excess_Food_Rate'), 3000.0)
        ex_drink = _safe_float(prop.get('Excess_Drink_Rate'), 2000.0)
        rev_rounds = max(1, _safe_int(prop.get('Revision_Rounds'), 2))
        articles.append({
            'title': 'Menu Development Caps, Separate Food/Drink Excess Rates & Revisions',
            'paragraphs': [
                f"2.1 Included Menu Allocation: Where menu development or product costing is included in this engagement, "
                f"the base professional fee covers up to {food_cap} standardized Food menu item(s) and up to {drink_cap} "
                f"standardized Beverage/Drink menu item(s) (each distinct recipe formulation or major size/hot-iced BOM "
                f"variation counted as one item unless otherwise stated in Schedule A).",
                f"2.2 Separate Excess Per-Item Pricing: Any additional item requested beyond the included allocation shall "
                f"be billed separately as an add-on at PHP {ex_food:,.2f} per additional Food item and PHP {ex_drink:,.2f} "
                f"per additional Beverage/Drink item.",
                f"2.3 Revision & Tasting Limit: Each developed item includes up to {rev_rounds} collaborative tasting and "
                f"calibration round(s). Once a menu item is approved by the Client during R&D tasting, subsequent recipe "
                f"re-engineering or major concept pivots shall be billed at the applicable per-item excess rate."
            ]
        })

    # 3. PROFESSIONAL FEES, TAX BASIS & PAYMENT SCHEDULE
    fee_paras = []
    if tax_mode == 'NON_VAT':
        tax_desc = (
            "Non-VAT Fee Basis & Withholding Tax (BIR Form 2307): All professional fees stated in this Agreement are "
            "Non-VAT (subject to applicable percentage tax under Knife and Ember Food Consultancy Services' registration). "
            "If the Client is a Top Withholding Agent or corporate withholding entity required by the Bureau of Internal "
            "Revenue (BIR) to deduct Expanded Withholding Tax (EWT), the Client shall furnish the original duly signed "
            "BIR Form 2307 simultaneously upon release of each payment. Failure to deliver BIR Form 2307 within fifteen "
            "(15) calendar days from payment shall render the withheld portion immediately due and collectible in cash."
        )
    elif tax_mode == 'VAT_EXCLUSIVE':
        tax_desc = (
            "VAT-Exclusive Basis & BIR Form 2307: All stated fees are exclusive of 12% Value-Added Tax (VAT), which "
            "shall be added where applicable. Corporate withholding agents deducting EWT must issue BIR Form 2307 "
            "concurrently with payment release."
        )
    else:
        tax_desc = (
            "VAT-Inclusive Basis & BIR Form 2307: All stated fees are inclusive of applicable taxes. Corporate withholding "
            "agents deducting EWT must issue BIR Form 2307 concurrently with payment release."
        )

    if is_retainer:
        term_m = max(1, _safe_int(prop.get('Retainer_Term_Months'), 12))
        rec_m = max(0, term_m - 1)
        setup_f = _safe_float(prop.get('Retainer_Setup_Fee'), 35000.0)
        primary_m = _safe_float(prop.get('Retainer_Monthly_Fee'), 15000.0)
        add_m = _safe_float(prop.get('Retainer_AddSite_Monthly'), 0.0)
        comb_m = primary_m + add_m
        fee_paras.append(
            f"Total Contract Commitment: The aggregate financial commitment for this {term_m}-month engagement is "
            f"PHP {total_val:,.2f} (comprising Month 1 FSMS Setup of PHP {setup_f:,.2f} plus {rec_m} recurring monthly "
            f"retainer cycles at PHP {comb_m:,.2f}/month, inclusive of any elected add-ons or confidentiality surcharges)."
        )
        fee_paras.append(
            "Non-Refundability of Setup & Earned Fees: The Month 1 FSMS Architecture & Setup Fee (and any downpayment "
            "paid upon signing) is earned upon commencement of system drafting, onboarding scheduling, and calendar "
            "reservation, and is strictly non-refundable under all circumstances."
        )
    else:
        fee_paras.append(
            f"Total Professional Fee: The total contracted fee for the deliverables in Schedule A is PHP {total_val:,.2f}, "
            f"payable strictly according to the Milestone Payment Schedule detailed in this Agreement. All payments must "
            f"clear before the corresponding project phase or final master digital file handover is released."
        )

    if cl.get('non_vat_ewt'):
        fee_paras.append(tax_desc)

    if cl.get('discount_clawback'):
        base_ref = _safe_float(prop.get('Retainer_Base_Setup_Ref'), 35000.0)
        setup_actual = _safe_float(prop.get('Retainer_Setup_Fee'), 15000.0)
        claw_diff = max(0.0, base_ref - setup_actual)
        disc_val = _safe_float(prop.get('Discount_Amount'), 0.0)
        total_claw = claw_diff if claw_diff > 0 else disc_val
        fee_paras.append(
            f"Bundled Discount Clawback & Cross-Default: Any preferential discount granted under this Agreement "
            f"(PHP {total_claw:,.2f}) is strictly conditioned upon the Client's full execution and timely settlement "
            f"of all bundled companion services or the full lock-in term. Should the Client cancel, default on, or fail "
            f"to pay a bundled service, the preferential discount shall be automatically revoked and the discounted "
            f"balance shall become immediately due and demandable."
        )

    articles.append({'title': 'Professional Fees, Tax Treatment & Payment Terms', 'paragraphs': fee_paras})

    # 4. RETAINER PAYMENT SECURITY, PDC DISHONOR & PRE-SERVICE SUSPENSION (if enabled)
    if cl.get('pdc_dishonor_suspension') or cl.get('separate_visit_logistics'):
        ret_ops = []
        if cl.get('pdc_dishonor_suspension'):
            ret_ops.append(
                "Strict 5th-of-the-Month Settlement & Pre-Service Suspension: Recurring monthly retainer fees are due "
                "and payable strictly on or before the fifth (5th) day of each applicable billing month. If payment is "
                "not cleared by the 5th day, the Consultant shall automatically issue a Notice of Service Suspension, "
                "immediately pausing all physical audits, CAPA reports, bi-weekly remote log verifications, and LGU "
                "advisory support until the account is settled in full."
            )
            ret_ops.append(
                "Harmonized Check Dishonor Rule (48-Hour Cure / 5-Business-Day Default): If any Post-Dated Check (PDC) "
                "is dishonored, returned, or drawn against insufficient funds (DAIF), the Client shall replace said check "
                "with cleared cash or bank transfer within forty-eight (48) hours, together with an administrative "
                "replacement fee of PHP 2,500.00 plus actual bank penalty charges, in order to lift automatic service "
                "suspension. Failure to cure and replace a dishonored check within five (5) business days constitutes a "
                "material default triggering full-term acceleration and legal remedies under Batas Pambansa Blg. 22 "
                "(Bouncing Checks Law) and the Civil Code of the Philippines."
            )
        if cl.get('separate_visit_logistics'):
            oot_fee = _safe_float(prop.get('Out_Of_Town_Fee'), 2500.0)
            sep_fee = _safe_float(prop.get('Separate_Visit_Fee'), 2500.0)
            ret_ops.append(
                f"Geographic Coverage, Out-of-Town & Separate-Visit Logistics Surcharge: Standard monthly retainer fees "
                f"include travel within Metro Manila and the Province of Bulacan assuming concurrent same-day routing for "
                f"multi-site accounts. Establishments located outside Metro Manila and Bulacan incur an Out-of-Town "
                f"Logistics Surcharge of PHP {oot_fee:,.2f} per physical visit. Furthermore, for multi-site engagements "
                f"(e.g., Retail Store + Central Commissary), if the Client requests separate audit days instead of a "
                f"concurrent routing day, an Additional Separate-Visit Logistics Fee of PHP {sep_fee:,.2f} per extra "
                f"dispatch shall be billed."
            )
        articles.append({'title': 'Retainer Settlement, PDC Safeguards & Logistics', 'paragraphs': ret_ops})

    # 5. PROJECT SCHEDULE, CONSTRUCTION DELAY, SITE READINESS & OVERTIME (for projects)
    proj_paras = []
    if cl.get('construction_delay'):
        win_days = max(30, _safe_int(prop.get('Project_Window_Days'), 90))
        standby_f = _safe_float(prop.get('Standby_Fee'), 15000.0)
        proj_paras.append(
            f"Project Execution Window, Construction Delay & Dormancy: All deliverables under this engagement are "
            f"scheduled for completion within an active project window of {win_days} calendar days from the Effective Date "
            f"(the 'Project Window'). If site construction, LGU permits, equipment delivery, or Client-side delays push "
            f"on-site training or launch more than thirty (30) calendar days beyond the agreed target date, a Calendar "
            f"Rebooking / Standby Fee of PHP {standby_f:,.2f} shall apply to re-lock the Consultancy Team's calendar. "
            f"If the project remains dormant or unready for more than six (6) months due to causes attributable to the "
            f"Client, this Agreement shall be deemed concluded with all prior milestone payments forfeited as liquidated "
            f"damages for reserved time and completed R&D; resumption thereafter shall require a new schedule and prevailing rates."
        )
    if cl.get('site_readiness'):
        extra_day_r = _safe_float(prop.get('Extra_Training_Day_Rate'), 7500.0)
        proj_paras.append(
            f"Site-Readiness Prerequisite (72-Hour Confirmation): At least seventy-two (72) hours prior to Day 1 of "
            f"on-site training, the Client shall confirm in writing that utilities (potable water, electrical power, "
            f"LPG/gas lines, kitchen exhaust, plumbing), all major commercial kitchen/bar equipment, smallwares, and "
            f"the approved training marketlist are physically installed and operational on-site. If the Consultancy Team "
            f"is dispatched to an unready facility that prevents training execution, that day shall still count toward "
            f"the contracted on-site training allocation, and any replacement training day shall be billed at "
            f"PHP {extra_day_r:,.2f}/day plus actual travel expenses."
        )
    if cl.get('overtime_rule'):
        hrs_cap = max(4, _safe_int(prop.get('Daily_Hours_Cap'), 8))
        ot_rate = _safe_float(prop.get('Overtime_Hourly_Rate'), 1500.0)
        proj_paras.append(
            f"Daily Training Hours & Overtime Policy: Each on-site training or supervision day is strictly capped at "
            f"{hrs_cap} consecutive hours (typically 10:00 AM to 6:00 PM), conducted by the Lead Consultant accompanied "
            f"by an assistant coordinator. Client-requested extensions beyond {hrs_cap} hours on any day (including "
            f"extended Opening Day coverage) shall be billed at an Overtime Rate of PHP {ot_rate:,.2f} per hour or "
            f"fraction thereof."
        )
    if cl.get('client_expenses'):
        proj_paras.append(
            "Exclusions & Client-Covered Direct Expenses: Unless explicitly included in Schedule A, the professional fee "
            "excludes: (a) actual transportation expenses (fuel, tolls, ride-hailing, airfare/ferry where applicable), "
            "(b) clean, safe overnight hotel/lodging accommodations for the Consultancy Team for sites outside Bulacan "
            "and Metro Manila (or beyond a 50 km radius), (c) team meals during active on-site training days, and "
            "(d) the Training Marketlist (all raw ingredients, consumables, packaging, and R&D testing supplies)."
        )
    if proj_paras:
        articles.append({'title': 'Project Timeline, Construction Delays, Site Readiness & Expenses', 'paragraphs': proj_paras})

    # 6. OPERATIONAL ACCESS, LGU SHIELD & RENOVATION PAUSE (for retainers)
    access_paras = []
    if cl.get('unannounced_audit_20min'):
        access_paras.append(
            "Unimpeded Access & Delayed Entry Safeguard (20-Minute Rule): The Client shall grant the Consultant immediate, "
            "unimpeded physical access to all food preparation zones, cold storage, dry storage, and dispatch lines upon "
            "arrival. To preserve randomized audit integrity, if on-site personnel refuse entry or deliberately delay "
            "physical access by more than twenty (20) minutes, that month's audit shall be deemed 'attempted and fully "
            "completed' with no make-up audit, rescheduling, or fee refund."
        )
    if cl.get('lgu_advisory_cap'):
        extra_v = _safe_float(prop.get('Extra_Layout_Visit_Rate'), 5000.0)
        access_paras.append(
            f"Scope of Regulatory Inspection Advisory Shield: Ongoing retainer coverage includes unlimited reasonable "
            f"remote phone and messaging advisory support during Local Government Unit (LGU) City Health Office sanitary "
            f"inspections or permit inquiries. Should the Client request physical emergency on-site representation or "
            f"formal LGU hearing attendance outside the regular monthly audit, such emergency dispatch shall be billed "
            f"separately at PHP {extra_v:,.2f} per visit plus actual logistics."
        )
    if cl.get('renovation_pause_cap'):
        access_paras.append(
            "Temporary Closure, Renovation Pause & Relocation: Lock-in retainer billing cannot be informally paused. "
            "In the event of scheduled store renovation or temporary closure, the Client may request a one-time written "
            "suspension of up to thirty (30) calendar days via signed addendum, which shall extend the contract end date "
            "correspondingly without reducing the total contracted commitment. Relocation outside Metro Manila or Bulacan "
            "shall subject subsequent visits to the applicable Out-of-Town Logistics Surcharge."
        )
    if access_paras:
        articles.append({'title': 'Operational Access, Regulatory Advisory & Continuity', 'paragraphs': access_paras})

    # 7. INTELLECTUAL PROPERTY BOUNDARY, ERGONOMIC DISCLAIMER & ADVISORY LIABILITY
    ip_liab_paras = []
    if cl.get('ip_boundary'):
        ip_liab_paras.append(
            "Intellectual Property Boundary & Payment-Gated Single-Store License: Upon 100% full settlement of all "
            "contracted fees and add-ons, the Consultant grants the Client a perpetual, non-exclusive, non-transferable "
            "license to use all custom recipes, costing sheets, SOP manuals, and checklists strictly for the named "
            "establishment/brand specified in this Agreement. Until final payment clears, all digital master files remain "
            "the exclusive property of Knife and Ember Food Consultancy Services. The Client is strictly prohibited from "
            "reselling, sub-licensing, publishing, or replicating the Consultant's proprietary SOP frameworks, training "
            "modules, or manuals for third-party franchising or additional uncontracted branches without a separate "
            "written licensing agreement. Knife and Ember retains full ownership of its underlying methodologies, base "
            "costing engines, and general culinary techniques."
        )
    if cl.get('layout_disclaimer'):
        ip_liab_paras.append(
            "Operational Ergonomics vs. Architectural & Engineering Disclaimer: Any kitchen or bar layout plan, equipment "
            "placement diagram, or spatial workflow recommendation provided by the Consultant is strictly for culinary "
            "ergonomics and operational efficiency. The Consultant is not a licensed architect, structural engineer, "
            "master electrician, sanitary/plumbing engineer, or fire-safety contractor. The Client's licensed architect, "
            "MEP engineers, and general contractor bear sole technical and legal responsibility for structural integrity, "
            "electrical load calculations, LPG gas line safety, ventilation/exhaust engineering, grease traps, and "
            "building/fire-code permit compliance."
        )
    if cl.get('no_profit_guarantee'):
        ip_liab_paras.append(
            "No Revenue or Profitability Guarantee: While the Consultant engineers recipes, food cost benchmarks, and "
            "operational workflows in accordance with commercial F&B best practices, the Client expressly acknowledges "
            "that actual store revenue, customer foot traffic, and net profitability depend on factors outside the "
            "Consultant's control—including site location, rent overhead, marketing execution, supplier pricing swings, "
            "and daily owner/staff discipline. The Consultant makes no warranty or guarantee of specific financial outcomes."
        )
    if cl.get('advisory_hold_harmless'):
        ip_liab_paras.append(
            "Purely Advisory Status & Comprehensive Hold Harmless: All audits, FSMS manuals, trainings, and consulting "
            "directives rendered under this Agreement are purely advisory. The Client, through its management and onsite "
            "staff, retains absolute operational control and sole legal responsibility for daily food handling hygiene, "
            "cold-chain maintenance, allergen control, and statutory compliance under RA 10611 and local ordinances. "
            "Knife and Ember Food Consultancy Services, its founder, auditors, and staff shall be held completely "
            "harmless and indemnified against any direct, indirect, incidental, or consequential damages, foodborne "
            "illness claims, allergen incidents, LGU sanitary citations, permit revocations, or closures arising at the "
            "Client's premises."
        )
    if ip_liab_paras:
        articles.append({'title': 'Intellectual Property, Engineering Disclaimers & Limitation of Liability', 'paragraphs': ip_liab_paras})

    # 8. CONFIDENTIALITY, MEDIA RIGHTS, DATA PRIVACY & NON-SOLICITATION
    conf_paras = []
    if cl.get('content_media_privacy'):
        cr_enabled = bool(prop.get('Content_Restriction_Enabled'))
        cr_pct = _safe_float(prop.get('Content_Restriction_Pct'), 10.0)
        cr_fee = _safe_float(prop.get('Content_Restriction_Fee'), 0.0)
        if cr_enabled:
            conf_paras.append(
                f"Full Content Restriction Elected ({cr_pct:g}% Confidentiality Fee — PHP {cr_fee:,.2f}): The Client has "
                f"formally exercised full project non-documentation and marketing confidentiality. The Consultant is "
                f"strictly prohibited from publishing any photos, videos, or public case studies referencing the Client's "
                f"project; documentation captured during audits or training shall be used strictly for internal CAPA and "
                f"deliverable reporting."
            )
        else:
            conf_paras.append(
                f"Audit/Training Documentation & Generic Marketing Rights: The Consultant is authorized to capture photos "
                f"and video for objective CAPA reporting, plating guides, and internal quality tracking, and may publish "
                f"generic, industry-educational content on digital platforms provided that no corporate signage, brand "
                f"logos, proprietary trade secrets, or identifying staff faces are exposed. Should the Client later elect "
                f"full non-documentation, a {cr_pct:g}% Content Restriction Surcharge shall apply."
            )
        conf_paras.append(
            "Mutual Confidentiality & Data Privacy (RA 10173): Both parties agree to keep strictly confidential all "
            "non-public business financials, supplier price lists, proprietary recipes, and employee personal data "
            "exchanged during the engagement, in full compliance with the Data Privacy Act of 2012 (RA 10173)."
        )
    if cl.get('non_solicitation'):
        conf_paras.append(
            "Mutual Non-Solicitation (Anti-Poaching): During the term of this Agreement and for twelve (12) months "
            "following its completion or termination, neither party shall directly or indirectly solicit, hire, or "
            "privately contract any employee, trainer, auditor, or specialist of the other party who participated in "
            "this engagement without prior written consent. Breach of this covenant entitles the aggrieved party to "
            "liquidated damages equivalent to six (6) months of the solicited individual's gross compensation."
        )
    if conf_paras:
        articles.append({'title': 'Confidentiality, Media Rights, Data Privacy & Non-Solicitation', 'paragraphs': conf_paras})

    # 9. TERM, DEFAULT, SOLIDARY GUARANTY, GOVERNING LAW & NATIONWIDE VENUE
    legal_paras = []
    if is_retainer:
        term_m = max(1, _safe_int(prop.get('Retainer_Term_Months'), 12))
        comb_m = _safe_float(prop.get('Retainer_Monthly_Fee'), 15000.0) + _safe_float(prop.get('Retainer_AddSite_Monthly'), 0.0)
        legal_paras.append(
            f"Mandatory Lock-In & Post-Term Rollover: This Agreement is legally binding and non-cancellable for its "
            f"initial {term_m}-month commitment term (Total Commitment: PHP {total_val:,.2f}). Upon completing the "
            f"initial term, the retainer automatically transitions to a monthly rolling agreement at PHP {comb_m:,.2f}/month, "
            f"cancellable by either party upon thirty (30) calendar days' prior written notice."
        )
    if cl.get('solidary_guaranty'):
        legal_paras.append(
            "Personal Solidary Guaranty (Joint and Several Liability): The individual signatory executing this Agreement "
            "on behalf of the Client expressly represents that they are duly authorized to bind the business entity and "
            "further binds themselves in their personal capacity as a solidary co-debtor (jointly and severally liable) "
            "alongside the corporate or registered business entity for all financial commitments, milestone fees, "
            "dishonored checks, and unexpired lock-in balances under this Agreement."
        )
    if cl.get('governing_law_venue'):
        venue_txt = _clean_text(prop.get('Governing_Venue'), DEFAULT_GOVERNING_VENUE)
        legal_paras.append(
            f"Nationwide Scope, Governing Law, Mediation & Exclusive Venue: This Agreement applies to services rendered "
            f"anywhere within the Republic of the Philippines and shall be governed by and construed exclusively under "
            f"Philippine laws. In the event of any dispute, the parties shall first attempt good-faith amicable "
            f"settlement within fifteen (15) calendar days from written notice. If unresolved, any judicial action "
            f"arising out of or relating to this Agreement shall be filed exclusively before {venue_txt}."
        )
        legal_paras.append(
            "Force Majeure, Severability & Entire Agreement: Neither party shall be liable for reasonable schedule "
            "adjustments caused by acts of God, typhoons, earthquakes, or government-mandated lockdowns (Force Majeure), "
            "provided payment obligations already earned remain valid. If any provision hereof is held unenforceable, "
            "the remaining provisions shall remain in full force and effect. This Agreement and its Schedules constitute "
            "the entire understanding between the parties and supersede all prior verbal discussions."
        )
    if legal_paras:
        articles.append({'title': 'Term, Solidary Guaranty, Governing Law & General Provisions', 'paragraphs': legal_paras})

    return articles


def register_proposal_routes(bp):
    """Mounts all Phase 2A Proposal & Agreement Builder routes onto the existing consultancy_bp Blueprint."""
    from routes.consultancy import get_hq_connection, ensure_consultancy_tables, _current_partner, _partner_has_perm, _list_available_clients

    # ==========================================================================
    # MAIN PROPOSALS & SERVICE CATALOG WORKSPACE
    # ==========================================================================
    @bp.route('/proposals', methods=['GET', 'POST'])
    def consultancy_proposals_page():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'proposals'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Proposals & Contracts.')

        if request.method == 'POST':
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            actor = partner['display_name']

            conn = get_hq_connection()
            conn.isolation_level = None
            try:
                cur = conn.cursor()
                cur.execute("BEGIN IMMEDIATE")

                if action in ('create_proposal', 'edit_proposal'):
                    proposal_id = _clean_text(request.form.get('proposal_id'), '')
                    title = _clean_text(request.form.get('title'), '')
                    eng_type = _clean_text(request.form.get('engagement_type'), 'ONE_TIME').upper()
                    if eng_type not in ENGAGEMENT_TYPES:
                        eng_type = 'ONE_TIME'
                    status = _clean_text(request.form.get('status'), 'Draft')
                    if status not in PROPOSAL_STATUSES:
                        status = 'Draft'

                    client_company = _clean_text(request.form.get('client_company'), '')
                    client_rep = _clean_text(request.form.get('client_rep'), '')
                    client_desig = _clean_text(request.form.get('client_designation'), '')
                    client_addr = _clean_text(request.form.get('client_address'), '')
                    sec_addr = _clean_text(request.form.get('secondary_address'), '')
                    client_email = _clean_text(request.form.get('client_email'), '')
                    client_phone = _clean_text(request.form.get('client_phone'), '')
                    linked_slug = _clean_text(request.form.get('linked_client_slug'), '').lower()

                    if not client_company:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/proposals', error='Client / Establishment Name is required.')
                    if not title:
                        title = f"{ENGAGEMENT_TYPES[eng_type]} — {client_company}"

                    today = datetime.now().date()
                    issue_date = _clean_text(request.form.get('issue_date'), today.strftime('%Y-%m-%d'))
                    valid_until = _clean_text(request.form.get('valid_until'), (today + timedelta(days=30)).strftime('%Y-%m-%d'))
                    effective_date = _clean_text(request.form.get('effective_date'), '')

                    tax_mode = _clean_text(request.form.get('tax_mode'), 'NON_VAT').upper()
                    if tax_mode not in ('NON_VAT', 'VAT_EXCLUSIVE', 'VAT_INCLUSIVE'):
                        tax_mode = 'NON_VAT'

                    discount_amt = max(0.0, _safe_float(request.form.get('discount_amount'), 0.0))
                    discount_note = _clean_text(request.form.get('discount_note'), '')
                    cr_enabled = 1 if request.form.get('content_restriction_enabled') == 'yes' else 0
                    cr_pct = max(0.0, min(50.0, _safe_float(request.form.get('content_restriction_pct'), 10.0)))
                    oot_enabled = 1 if request.form.get('out_of_town_enabled') == 'yes' else 0
                    oot_fee = max(0.0, _safe_float(request.form.get('out_of_town_fee'), 2500.0))
                    sep_visit_fee = max(0.0, _safe_float(request.form.get('separate_visit_fee'), 2500.0))

                    ret_term = max(1, min(36, _safe_int(request.form.get('retainer_term_months'), 12)))
                    ret_setup = max(0.0, _safe_float(request.form.get('retainer_setup_fee'), 35000.0))
                    ret_base_setup = max(0.0, _safe_float(request.form.get('retainer_base_setup_ref'), 35000.0))
                    ret_monthly = max(0.0, _safe_float(request.form.get('retainer_monthly_fee'), 15000.0))
                    ret_addsite = max(0.0, _safe_float(request.form.get('retainer_addsite_monthly'), 0.0))
                    payment_mode = _clean_text(request.form.get('payment_mode'), 'MILESTONES').upper()

                    food_cap = max(0, _safe_int(request.form.get('food_items_included'), 15))
                    drink_cap = max(0, _safe_int(request.form.get('drink_items_included'), 15))
                    ex_food_rate = max(0.0, _safe_float(request.form.get('excess_food_rate'), 3000.0))
                    ex_drink_rate = max(0.0, _safe_float(request.form.get('excess_drink_rate'), 2000.0))
                    rev_rounds = max(1, _safe_int(request.form.get('revision_rounds'), 2))

                    training_days = max(0, _safe_int(request.form.get('training_days'), 10))
                    daily_hrs = max(1, _safe_int(request.form.get('daily_hours_cap'), 8))
                    ot_rate = max(0.0, _safe_float(request.form.get('overtime_hourly_rate'), 1500.0))
                    ex_day_rate = max(0.0, _safe_float(request.form.get('extra_training_day_rate'), 7500.0))
                    ex_layout_rate = max(0.0, _safe_float(request.form.get('extra_layout_visit_rate'), 5000.0))
                    proj_win = max(15, _safe_int(request.form.get('project_window_days'), 90))
                    standby_fee = max(0.0, _safe_float(request.form.get('standby_fee'), 15000.0))

                    gov_venue = _clean_text(request.form.get('governing_venue'), DEFAULT_GOVERNING_VENUE) or DEFAULT_GOVERNING_VENUE
                    custom_notes = (request.form.get('custom_scope_notes') or '').strip()

                    pdc_bank = _clean_text(request.form.get('pdc_bank'), '')
                    pdc_acct = _clean_text(request.form.get('pdc_account_name'), '')
                    pdc_nums = _clean_text(request.form.get('pdc_check_numbers'), '')

                    # Parse service line items
                    s_ids = request.form.getlist('item_service_id[]')
                    s_names = request.form.getlist('item_name[]')
                    s_groups = request.form.getlist('item_group[]')
                    s_qtys = request.form.getlist('item_qty[]')
                    s_units = request.form.getlist('item_unit[]')
                    s_prices = request.form.getlist('item_unit_price[]')
                    s_delivs = request.form.getlist('item_deliverables[]')

                    parsed_items = []
                    items_subtotal = 0.0
                    for i in range(max(len(s_names), len(s_prices))):
                        nm = _clean_text(s_names[i] if i < len(s_names) else '', '')
                        if not nm:
                            continue
                        qty = max(0.0, _safe_float(s_qtys[i] if i < len(s_qtys) else 1.0, 1.0))
                        u_price = max(0.0, _safe_float(s_prices[i] if i < len(s_prices) else 0.0, 0.0))
                        l_total = round(qty * u_price, 2)
                        items_subtotal += l_total
                        parsed_items.append({
                            'Service_ID': _clean_text(s_ids[i] if i < len(s_ids) else '', ''),
                            'Item_Name': nm,
                            'Item_Group': _clean_text(s_groups[i] if i < len(s_groups) else 'Core Service', 'Core Service') or 'Core Service',
                            'Quantity': round(qty, 2),
                            'Unit_Label': _clean_text(s_units[i] if i < len(s_units) else 'package', 'package') or 'package',
                            'Unit_Price': round(u_price, 2),
                            'Line_Total': l_total,
                            'Deliverables': (s_delivs[i] if i < len(s_delivs) else '').strip()
                        })

                    # Compute authoritative subtotal & contract total
                    if eng_type == 'RETAINER':
                        rec_cycles = max(0, ret_term - 1)
                        subtotal = round(ret_setup + rec_cycles * (ret_monthly + ret_addsite) + items_subtotal, 2)
                    elif eng_type == 'HYBRID':
                        rec_cycles = max(0, ret_term - 1)
                        subtotal = round(items_subtotal + ret_setup + rec_cycles * (ret_monthly + ret_addsite), 2)
                    else:
                        subtotal = round(items_subtotal, 2)

                    net_after_disc = max(0.0, round(subtotal - discount_amt, 2))
                    cr_fee = round(net_after_disc * (cr_pct / 100.0), 2) if cr_enabled else 0.0
                    total_contract = round(net_after_disc + cr_fee, 2)

                    # Parse Payment Schedule (Auto-generated for pure RETAINER; editable milestones for Projects/Hybrid)
                    if eng_type == 'RETAINER':
                        final_tranches = _build_retainer_schedule_tranches(
                            term_months=ret_term,
                            setup_fee=ret_setup,
                            combined_monthly=(ret_monthly + ret_addsite),
                            addon_items_sum=items_subtotal,
                            discount_amt=discount_amt,
                            cr_enabled=bool(cr_enabled),
                            cr_pct=cr_pct,
                            payment_mode=payment_mode
                        )
                    else:
                        tr_labels = request.form.getlist('tranche_label[]')
                        tr_pcts = request.form.getlist('tranche_pct[]')
                        tr_amts = request.form.getlist('tranche_amount[]')
                        tr_dues = request.form.getlist('tranche_due[]')
                        raw_tranches = []
                        for i in range(max(len(tr_labels), len(tr_pcts), len(tr_amts))):
                            lbl = _clean_text(tr_labels[i] if i < len(tr_labels) else '', '')
                            if not lbl:
                                continue
                            raw_tranches.append({
                                'label': lbl,
                                'pct': _safe_float(tr_pcts[i] if i < len(tr_pcts) else 0.0, 0.0),
                                'amount': _safe_float(tr_amts[i] if i < len(tr_amts) else 0.0, 0.0),
                                'due_when': _clean_text(tr_dues[i] if i < len(tr_dues) else '', ''),
                            })
                        final_tranches = _build_computed_tranches(raw_tranches, total_contract)

                    # Parse Roadmap (for Store Opening or any custom timeline)
                    rm_days = request.form.getlist('roadmap_day[]')
                    rm_titles = request.form.getlist('roadmap_title[]')
                    rm_tasks = request.form.getlist('roadmap_tasks[]')
                    rm_results = request.form.getlist('roadmap_result[]')
                    parsed_roadmap = []
                    for i in range(max(len(rm_days), len(rm_titles))):
                        d_lbl = _clean_text(rm_days[i] if i < len(rm_days) else '', '')
                        t_lbl = _clean_text(rm_titles[i] if i < len(rm_titles) else '', '')
                        if not d_lbl and not t_lbl:
                            continue
                        parsed_roadmap.append({
                            'day': d_lbl or f'Phase {i + 1}',
                            'title': t_lbl,
                            'tasks': (rm_tasks[i] if i < len(rm_tasks) else '').strip(),
                            'result': _clean_text(rm_results[i] if i < len(rm_results) else '', '')
                        })

                    # Parse active Clause Toggles (strictly scoped so hidden irrelevant clauses never leak)
                    clauses_dict = {}
                    for c_key, _c_lbl, c_grp in CLAUSE_DEFINITIONS:
                        is_checked = (request.form.get(f'clause_{c_key}') == 'yes')
                        if eng_type == 'RETAINER' and c_grp == 'PROJECT':
                            is_checked = False
                        elif eng_type in ('STORE_OPENING', 'ONE_TIME') and c_grp == 'RETAINER':
                            is_checked = False
                        clauses_dict[c_key] = is_checked

                    if eng_type == 'RETAINER':
                        parsed_roadmap = []
                        food_cap = 0
                        drink_cap = 0

                    if action == 'create_proposal':
                        proposal_id = _next_seq_id(cur, 'Consultancy_Proposals', 'Proposal_ID', 'PROP-', pad=4)
                        year_str = datetime.now().strftime('%Y')
                        seq_num = proposal_id.replace('PROP-', '')
                        proposal_code = f"KE-{year_str}-{seq_num}"

                        cur.execute("""
                            INSERT INTO Consultancy_Proposals (
                                Proposal_ID, Proposal_Code, Title, Engagement_Type, Status,
                                Client_Company, Client_Rep, Client_Designation, Client_Address, Secondary_Address,
                                Client_Email, Client_Phone, Linked_Client_Slug,
                                Issue_Date, Valid_Until, Effective_Date, Tax_Mode,
                                Subtotal, Discount_Amount, Discount_Note,
                                Content_Restriction_Enabled, Content_Restriction_Pct, Content_Restriction_Fee,
                                Out_Of_Town_Enabled, Out_Of_Town_Fee, Separate_Visit_Fee, Total_Contract_Value,
                                Retainer_Term_Months, Retainer_Setup_Fee, Retainer_Monthly_Fee, Retainer_AddSite_Monthly,
                                Retainer_Base_Setup_Ref, Payment_Mode,
                                Food_Items_Included, Drink_Items_Included, Excess_Food_Rate, Excess_Drink_Rate, Revision_Rounds,
                                Training_Days, Daily_Hours_Cap, Overtime_Hourly_Rate, Extra_Training_Day_Rate, Extra_Layout_Visit_Rate,
                                Project_Window_Days, Standby_Fee, Governing_Venue, Custom_Scope_Notes,
                                Roadmap_JSON, Payment_Tranches_JSON, Clauses_JSON,
                                PDC_Bank, PDC_Account_Name, PDC_Check_Numbers,
                                Created_By, Updated_By, Created_At, Updated_At
                            ) VALUES (
                                ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?,
                                ?, ?, ?,
                                ?, ?, ?, ?,
                                ?, ?, ?,
                                ?, ?, ?,
                                ?, ?, ?, ?,
                                ?, ?, ?, ?,
                                ?, ?,
                                ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?,
                                ?, ?, ?, ?,
                                ?, ?, ?,
                                ?, ?, ?,
                                ?, ?, ?, ?
                            )
                        """, (
                            proposal_id, proposal_code, title, eng_type, status,
                            client_company, client_rep, client_desig, client_addr, sec_addr,
                            client_email, client_phone, linked_slug,
                            issue_date, valid_until, effective_date, tax_mode,
                            subtotal, discount_amt, discount_note,
                            cr_enabled, cr_pct, cr_fee,
                            oot_enabled, oot_fee, sep_visit_fee, total_contract,
                            ret_term, ret_setup, ret_monthly, ret_addsite,
                            ret_base_setup, payment_mode,
                            food_cap, drink_cap, ex_food_rate, ex_drink_rate, rev_rounds,
                            training_days, daily_hrs, ot_rate, ex_day_rate, ex_layout_rate,
                            proj_win, standby_fee, gov_venue, custom_notes,
                            json.dumps(parsed_roadmap), json.dumps(final_tranches), json.dumps(clauses_dict),
                            pdc_bank, pdc_acct, pdc_nums,
                            actor, actor, now_str, now_str
                        ))
                        out_msg = f"Created Proposal & Agreement '{title}' ({proposal_code}) — Total: PHP {total_contract:,.2f}."
                    else:
                        cur.execute("SELECT Proposal_Code FROM Consultancy_Proposals WHERE Proposal_ID = ?", (proposal_id,))
                        ex = cur.fetchone()
                        if not ex:
                            conn.execute("ROLLBACK")
                            return _redir('/consultancy/proposals', error=f"Proposal {proposal_id} not found.")
                        cur.execute("""
                            UPDATE Consultancy_Proposals
                            SET Title = ?, Engagement_Type = ?, Status = ?,
                                Client_Company = ?, Client_Rep = ?, Client_Designation = ?, Client_Address = ?, Secondary_Address = ?,
                                Client_Email = ?, Client_Phone = ?, Linked_Client_Slug = ?,
                                Issue_Date = ?, Valid_Until = ?, Effective_Date = ?, Tax_Mode = ?,
                                Subtotal = ?, Discount_Amount = ?, Discount_Note = ?,
                                Content_Restriction_Enabled = ?, Content_Restriction_Pct = ?, Content_Restriction_Fee = ?,
                                Out_Of_Town_Enabled = ?, Out_Of_Town_Fee = ?, Separate_Visit_Fee = ?, Total_Contract_Value = ?,
                                Retainer_Term_Months = ?, Retainer_Setup_Fee = ?, Retainer_Monthly_Fee = ?, Retainer_AddSite_Monthly = ?,
                                Retainer_Base_Setup_Ref = ?, Payment_Mode = ?,
                                Food_Items_Included = ?, Drink_Items_Included = ?, Excess_Food_Rate = ?, Excess_Drink_Rate = ?, Revision_Rounds = ?,
                                Training_Days = ?, Daily_Hours_Cap = ?, Overtime_Hourly_Rate = ?, Extra_Training_Day_Rate = ?, Extra_Layout_Visit_Rate = ?,
                                Project_Window_Days = ?, Standby_Fee = ?, Governing_Venue = ?, Custom_Scope_Notes = ?,
                                Roadmap_JSON = ?, Payment_Tranches_JSON = ?, Clauses_JSON = ?,
                                PDC_Bank = ?, PDC_Account_Name = ?, PDC_Check_Numbers = ?,
                                Updated_By = ?, Updated_At = ?
                            WHERE Proposal_ID = ?
                        """, (
                            title, eng_type, status,
                            client_company, client_rep, client_desig, client_addr, sec_addr,
                            client_email, client_phone, linked_slug,
                            issue_date, valid_until, effective_date, tax_mode,
                            subtotal, discount_amt, discount_note,
                            cr_enabled, cr_pct, cr_fee,
                            oot_enabled, oot_fee, sep_visit_fee, total_contract,
                            ret_term, ret_setup, ret_monthly, ret_addsite,
                            ret_base_setup, payment_mode,
                            food_cap, drink_cap, ex_food_rate, ex_drink_rate, rev_rounds,
                            training_days, daily_hrs, ot_rate, ex_day_rate, ex_layout_rate,
                            proj_win, standby_fee, gov_venue, custom_notes,
                            json.dumps(parsed_roadmap), json.dumps(final_tranches), json.dumps(clauses_dict),
                            pdc_bank, pdc_acct, pdc_nums,
                            actor, now_str, proposal_id
                        ))
                        cur.execute("DELETE FROM Consultancy_Proposal_Items WHERE Proposal_ID = ?", (proposal_id,))
                        out_msg = f"Updated Proposal '{title}' ({ex['Proposal_Code']}) — Total: PHP {total_contract:,.2f}."

                    for it in parsed_items:
                        cur.execute("""
                            INSERT INTO Consultancy_Proposal_Items (
                                Proposal_ID, Service_ID, Item_Name, Item_Group, Quantity,
                                Unit_Label, Unit_Price, Line_Total, Deliverables
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            proposal_id, it['Service_ID'], it['Item_Name'], it['Item_Group'],
                            it['Quantity'], it['Unit_Label'], it['Unit_Price'], it['Line_Total'], it['Deliverables']
                        ))

                    conn.execute("COMMIT")
                    return _redir('/consultancy/proposals', msg=out_msg)

                elif action == 'update_status':
                    pid = _clean_text(request.form.get('proposal_id'), '')
                    new_st = _clean_text(request.form.get('status'), 'Draft')
                    if new_st not in PROPOSAL_STATUSES:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/proposals', error='Invalid proposal status.')
                    cur.execute(
                        "UPDATE Consultancy_Proposals SET Status = ?, Updated_By = ?, Updated_At = ? WHERE Proposal_ID = ?",
                        (new_st, actor, now_str, pid)
                    )
                    conn.execute("COMMIT")
                    return _redir('/consultancy/proposals', msg=f"Updated {pid} status to '{new_st}'.")

                elif action == 'duplicate_proposal':
                    src_id = _clean_text(request.form.get('proposal_id'), '')
                    src = _load_full_proposal(cur, src_id)
                    if not src:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/proposals', error='Source proposal not found.')

                    new_pid = _next_seq_id(cur, 'Consultancy_Proposals', 'Proposal_ID', 'PROP-', pad=4)
                    year_str = datetime.now().strftime('%Y')
                    new_code = f"KE-{year_str}-{new_pid.replace('PROP-', '')}"
                    today = datetime.now().date()
                    cur.execute("""
                        INSERT INTO Consultancy_Proposals (
                            Proposal_ID, Proposal_Code, Title, Engagement_Type, Status,
                            Client_Company, Client_Rep, Client_Designation, Client_Address, Secondary_Address,
                            Client_Email, Client_Phone, Linked_Client_Slug,
                            Issue_Date, Valid_Until, Effective_Date, Tax_Mode,
                            Subtotal, Discount_Amount, Discount_Note,
                            Content_Restriction_Enabled, Content_Restriction_Pct, Content_Restriction_Fee,
                            Out_Of_Town_Enabled, Out_Of_Town_Fee, Separate_Visit_Fee, Total_Contract_Value,
                            Retainer_Term_Months, Retainer_Setup_Fee, Retainer_Monthly_Fee, Retainer_AddSite_Monthly,
                            Retainer_Base_Setup_Ref, Payment_Mode,
                            Food_Items_Included, Drink_Items_Included, Excess_Food_Rate, Excess_Drink_Rate, Revision_Rounds,
                            Training_Days, Daily_Hours_Cap, Overtime_Hourly_Rate, Extra_Training_Day_Rate, Extra_Layout_Visit_Rate,
                            Project_Window_Days, Standby_Fee, Governing_Venue, Custom_Scope_Notes,
                            Roadmap_JSON, Payment_Tranches_JSON, Clauses_JSON,
                            PDC_Bank, PDC_Account_Name, PDC_Check_Numbers,
                            Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (
                            ?, ?, ?, ?, 'Draft',
                            ?, ?, ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, '', ?,
                            ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?,
                            '', '', '',
                            ?, ?, ?, ?
                        )
                    """, (
                        new_pid, new_code, f"{src['Title']} (Copy)", src['Engagement_Type'],
                        src['Client_Company'], src['Client_Rep'], src['Client_Designation'], src['Client_Address'], src['Secondary_Address'],
                        src['Client_Email'], src['Client_Phone'], src['Linked_Client_Slug'],
                        today.strftime('%Y-%m-%d'), (today + timedelta(days=30)).strftime('%Y-%m-%d'), src['Tax_Mode'],
                        src['Subtotal'], src['Discount_Amount'], src['Discount_Note'],
                        src['Content_Restriction_Enabled'], src['Content_Restriction_Pct'], src['Content_Restriction_Fee'],
                        src['Out_Of_Town_Enabled'], src['Out_Of_Town_Fee'], src['Separate_Visit_Fee'], src['Total_Contract_Value'],
                        src['Retainer_Term_Months'], src['Retainer_Setup_Fee'], src['Retainer_Monthly_Fee'], src['Retainer_AddSite_Monthly'],
                        src['Retainer_Base_Setup_Ref'], src['Payment_Mode'],
                        src['Food_Items_Included'], src['Drink_Items_Included'], src['Excess_Food_Rate'], src['Excess_Drink_Rate'], src['Revision_Rounds'],
                        src['Training_Days'], src['Daily_Hours_Cap'], src['Overtime_Hourly_Rate'], src['Extra_Training_Day_Rate'], src['Extra_Layout_Visit_Rate'],
                        src['Project_Window_Days'], src['Standby_Fee'], src['Governing_Venue'], src['Custom_Scope_Notes'],
                        src['Roadmap_JSON'], src['Payment_Tranches_JSON'], src['Clauses_JSON'],
                        actor, actor, now_str, now_str
                    ))
                    for it in src['line_items']:
                        cur.execute("""
                            INSERT INTO Consultancy_Proposal_Items (
                                Proposal_ID, Service_ID, Item_Name, Item_Group, Quantity,
                                Unit_Label, Unit_Price, Line_Total, Deliverables
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            new_pid, it['Service_ID'], it['Item_Name'], it['Item_Group'],
                            it['Quantity'], it['Unit_Label'], it['Unit_Price'], it['Line_Total'], it['Deliverables']
                        ))
                    conn.execute("COMMIT")
                    return _redir('/consultancy/proposals', msg=f"Duplicated into Draft '{new_code}'.")

                elif action == 'delete_proposal':
                    pid = _clean_text(request.form.get('proposal_id'), '')
                    cur.execute("SELECT Proposal_Code, Title FROM Consultancy_Proposals WHERE Proposal_ID = ?", (pid,))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/proposals', error='Proposal not found.')
                    cur.execute("DELETE FROM Consultancy_Proposal_Items WHERE Proposal_ID = ?", (pid,))
                    cur.execute("DELETE FROM Consultancy_Proposals WHERE Proposal_ID = ?", (pid,))
                    conn.execute("COMMIT")
                    return _redir('/consultancy/proposals', msg=f"Deleted proposal '{row['Proposal_Code']}'.", alert_type='warning')

                conn.execute("ROLLBACK")
                return _redir('/consultancy/proposals', error=f"Unsupported proposal action: {action}")
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return _redir('/consultancy/proposals', error=f"Proposal error: {str(exc)}")
            finally:
                conn.close()

        # GET: Render Proposals Dashboard & Service Catalog
        active_view = _clean_text(request.args.get('view'), 'proposals').lower()
        if active_view not in ('proposals', 'catalog'):
            active_view = 'proposals'

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT Proposal_ID FROM Consultancy_Proposals ORDER BY Created_At DESC, Proposal_ID DESC")
            p_ids = [r['Proposal_ID'] for r in cur.fetchall()]
            proposals = []
            proposals_map = {}
            for pid in p_ids:
                loaded = _load_full_proposal(cur, pid)
                if loaded:
                    loaded['search_text'] = (
                        f"{loaded['Proposal_ID']} {loaded['Proposal_Code']} {loaded['Title']} "
                        f"{loaded['Client_Company']} {loaded['Client_Rep']} {loaded['Engagement_Type']} {loaded['Status']}"
                    ).lower()
                    proposals.append(loaded)
                    proposals_map[pid] = loaded

            cur.execute("SELECT * FROM Master_Service_Catalog ORDER BY Category ASC, Service_ID ASC")
            catalog_items = [dict(r) for r in cur.fetchall()]
            catalog_map = {c['Service_ID']: c for c in catalog_items}
        finally:
            conn.close()

        signed_statuses = {'Signed', 'Active', 'Completed'}
        pipeline_statuses = {'Draft', 'Sent', 'Negotiating'}
        kpis = {
            'total_proposals': len(proposals),
            'signed_count': sum(1 for p in proposals if p['Status'] in signed_statuses),
            'signed_value': round(sum(_safe_float(p['Total_Contract_Value'], 0.0) for p in proposals if p['Status'] in signed_statuses), 2),
            'pipeline_count': sum(1 for p in proposals if p['Status'] in pipeline_statuses),
            'pipeline_value': round(sum(_safe_float(p['Total_Contract_Value'], 0.0) for p in proposals if p['Status'] in pipeline_statuses), 2),
            'catalog_count': len(catalog_items),
        }

        clients = _list_available_clients()
        today_iso = datetime.now().strftime('%Y-%m-%d')
        valid_iso = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')

        return render_template(
            'consultancy_proposals.html',
            partner=partner,
            active_nav='proposals',
            active_view=active_view,
            proposals=proposals,
            proposals_map=proposals_map,
            catalog_items=catalog_items,
            catalog_map=catalog_map,
            engagement_types=ENGAGEMENT_TYPES,
            proposal_statuses=PROPOSAL_STATUSES,
            clause_definitions=CLAUSE_DEFINITIONS,
            default_roadmap=DEFAULT_STORE_OPENING_ROADMAP,
            default_venue=DEFAULT_GOVERNING_VENUE,
            kpis=kpis,
            clients=clients,
            today_iso=today_iso,
            valid_iso=valid_iso,
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    # ==========================================================================
    # MASTER SERVICE CATALOG CRUD
    # ==========================================================================
    @bp.route('/proposals/catalog', methods=['POST'])
    def manage_service_catalog():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'proposals'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Proposals & Contracts.')

        action = _clean_text(request.form.get('action_type'), '')
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        conn = get_hq_connection()
        conn.isolation_level = None
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            if action in ('add_service', 'edit_service'):
                sid = _clean_text(request.form.get('service_id'), '')
                sname = _clean_text(request.form.get('service_name'), '')
                cat = _clean_text(request.form.get('category'), 'General') or 'General'
                btype = _clean_text(request.form.get('billing_type'), 'ONE_TIME').upper()
                if btype not in ('PACKAGE', 'ONE_TIME', 'RECURRING', 'PER_ITEM', 'ADD_ON'):
                    btype = 'ONE_TIME'
                rate = max(0.0, _safe_float(request.form.get('default_rate'), 0.0))
                ulabel = _clean_text(request.form.get('unit_label'), 'package') or 'package'
                delivs = (request.form.get('default_deliverables') or '').strip()

                if not sname:
                    conn.execute("ROLLBACK")
                    return _redir('/consultancy/proposals', error='Service Name is required.', extra={'view': 'catalog'})

                if action == 'add_service':
                    sid = _next_seq_id(cur, 'Master_Service_Catalog', 'Service_ID', 'SRV-', pad=4)
                    cur.execute("""
                        INSERT INTO Master_Service_Catalog (
                            Service_ID, Service_Name, Category, Billing_Type, Default_Rate,
                            Unit_Label, Default_Deliverables, Active, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Yes', ?)
                    """, (sid, sname, cat, btype, round(rate, 2), ulabel, delivs, now_str))
                    msg = f"Added '{sname}' ({sid}) to Service Catalog."
                else:
                    cur.execute("SELECT Service_ID FROM Master_Service_Catalog WHERE Service_ID = ?", (sid,))
                    if not cur.fetchone():
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/proposals', error='Service not found.', extra={'view': 'catalog'})
                    cur.execute("""
                        UPDATE Master_Service_Catalog
                        SET Service_Name = ?, Category = ?, Billing_Type = ?, Default_Rate = ?,
                            Unit_Label = ?, Default_Deliverables = ?, Updated_At = ?
                        WHERE Service_ID = ?
                    """, (sname, cat, btype, round(rate, 2), ulabel, delivs, now_str, sid))
                    msg = f"Updated catalog service '{sname}' ({sid})."

                conn.execute("COMMIT")
                return _redir('/consultancy/proposals', msg=msg, extra={'view': 'catalog'})

            elif action == 'delete_service':
                sid = _clean_text(request.form.get('service_id'), '')
                cur.execute("SELECT Service_Name FROM Master_Service_Catalog WHERE Service_ID = ?", (sid,))
                row = cur.fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    return _redir('/consultancy/proposals', error='Service not found.', extra={'view': 'catalog'})
                cur.execute("DELETE FROM Master_Service_Catalog WHERE Service_ID = ?", (sid,))
                conn.execute("COMMIT")
                return _redir('/consultancy/proposals', msg=f"Removed '{row['Service_Name']}' from Service Catalog.", alert_type='warning', extra={'view': 'catalog'})

            conn.execute("ROLLBACK")
            return _redir('/consultancy/proposals', error='Unsupported catalog action.', extra={'view': 'catalog'})
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return _redir('/consultancy/proposals', error=f"Catalog error: {str(exc)}", extra={'view': 'catalog'})
        finally:
            conn.close()

    # ==========================================================================
    # PRINTABLE PROPOSAL / RATE DECK & BINDING SERVICE AGREEMENT
    # ==========================================================================
    @bp.route('/proposals/<proposal_id>/print')
    def print_consultancy_proposal(proposal_id):
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'proposals'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Proposals & Contracts.')

        doc_mode = _clean_text(request.args.get('doc'), 'proposal').lower()
        if doc_mode not in ('proposal', 'agreement'):
            doc_mode = 'proposal'

        conn = get_hq_connection()
        try:
            prop = _load_full_proposal(conn.cursor(), proposal_id)
        finally:
            conn.close()

        if not prop:
            return _redir('/consultancy/proposals', error=f"Proposal {proposal_id} not found.")

        legal_articles = _build_legal_articles(prop)
        rec_cycles = max(0, _safe_int(prop.get('Retainer_Term_Months'), 12) - 1)
        combined_monthly = _safe_float(prop.get('Retainer_Monthly_Fee'), 0.0) + _safe_float(prop.get('Retainer_AddSite_Monthly'), 0.0)

        return render_template(
            'consultancy_proposal_print.html',
            partner=partner,
            provider=DEFAULT_PROVIDER_PROFILE,
            prop=prop,
            doc_mode=doc_mode,
            legal_articles=legal_articles,
            retainer_recurring_cycles=rec_cycles,
            retainer_combined_monthly=combined_monthly,
            today_str=datetime.now().strftime('%B %d, %Y')
        )
