# routes/consultancy_checklists.py - Phase 3: Modular Project Checklists (Pre-Opening Site Readiness Gate,
# Customizable Training Days with Reorderable Reusable Module Blocks, Client vs K&E Owner Tags,
# Optional Phase 2A Proposal Linking, Printable A4 Checklists & Certificate of Completion / Handover Sign-Off).
from flask import request, redirect, session, render_template, jsonify
from datetime import datetime, date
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
    'address': 'San Jose del Monte, Bulacan, 3023, Philippines',
    'emails': 'connect@knifeandember.com | jakeedwards@knifeandember.com',
    'phone': '+639761178479',
}

PROJECT_TYPES = {
    'STORE_OPENING': 'Turnkey Store Opening',
    'CAFE_LAUNCH': 'Cafe / Coffee Bar Launch',
    'MENU_TRAINING': 'Menu Dev & Staff Training',
    'RESTAURANT_FULL': 'Full Restaurant Launch',
    'CUSTOM': 'Custom Project',
}

PROJECT_STATUSES = ['Pre-Opening', 'In Training', 'Soft Opening', 'Completed', 'On Hold']

STAGE_PHASES = {
    'PRE_OPENING': 'Pre-Opening Site Gate',
    'TRAINING_DAY': 'On-Site Training Day',
    'REST_DAY': 'Rest / Reset Day',
    'HANDOVER': 'Launch & Handover',
}

OWNER_ROLES = ['Client', 'Knife & Ember', 'Joint']
ITEM_STATUSES = ['Pending', 'In Progress', 'Done', 'Blocked', 'N/A']
INVOICE_STATUSES = ['Not Sent', 'Sent', 'Settled']

DEFAULT_REUSABLE_MODULES = [
    (
        'MOD-0001',
        'Pre-Opening Site Readiness Gate (Go / No-Go)',
        'PRE_OPENING',
        'Site Gate',
        'Completed 3 to 5 days prior to Day 1 on-site to verify utilities, permits, equipment, smallwares, marketlist, and POS readiness.',
        [
            {'category': 'Utilities & Facility', 'text': 'Dedicated electrical breakers and load verified for espresso machine, ovens, fryers, and chillers', 'owner': 'Client', 'critical': 1},
            {'category': 'Utilities & Facility', 'text': 'Potable water pressure tested and inline water filtration system installed for bar and kitchen', 'owner': 'Client', 'critical': 1},
            {'category': 'Utilities & Facility', 'text': 'Floor drains, plumbing lines, and kitchen grease trap operational with zero leaks', 'owner': 'Client', 'critical': 1},
            {'category': 'Utilities & Facility', 'text': 'Kitchen exhaust hood, LPG/gas lines (with safety shutoff), aircon, lighting, Wi-Fi, and CCTV live', 'owner': 'Client', 'critical': 1},
            {'category': 'Utilities & Facility', 'text': 'Initial professional pest control treatment completed prior to ingredient delivery', 'owner': 'Client', 'critical': 0},
            {'category': 'Permits & Safety', 'text': 'DTI/SEC, Barangay Clearance, Mayor\'s Permit, BIR registration/receipts, and Sanitary Permit filed or posted', 'owner': 'Client', 'critical': 1},
            {'category': 'Permits & Safety', 'text': 'Certified fire extinguishers mounted (Class K in kitchen, Class ABC in dining) plus stocked first-aid kit', 'owner': 'Client', 'critical': 1},
            {'category': 'Permits & Safety', 'text': 'All food and beverage handlers hold valid medical clearance and Health Certificates (RA 10611)', 'owner': 'Client', 'critical': 1},
            {'category': 'Heavy Equipment', 'text': 'Espresso machine, grinders, ovens, fryers, griddles, and blenders delivered, leveled, and power-tested', 'owner': 'Joint', 'critical': 1},
            {'category': 'Heavy Equipment', 'text': 'Chillers verified at or below 5 C and freezers solidly frozen at or below -18 C', 'owner': 'Joint', 'critical': 1},
            {'category': 'Smallwares & Packaging', 'text': 'Digital scales (0.1g bar + 5kg kitchen), calibrated probe thermometers, and timers ready on-site', 'owner': 'Client', 'critical': 1},
            {'category': 'Smallwares & Packaging', 'text': 'Color-coded chopping boards & knives, portion scoops/ladles, squeeze bottles, steaming pitchers, and tampers ready', 'owner': 'Client', 'critical': 1},
            {'category': 'Smallwares & Packaging', 'text': 'Airtight FIFO food containers, date labels, 3-compartment sink setup, and food-grade sanitizer/Cafiza/degreaser stocked', 'owner': 'Client', 'critical': 1},
            {'category': 'Smallwares & Packaging', 'text': 'Dine-in plates, cutlery, glassware, and branded takeaway cups, lids, straws, and boxes on-site', 'owner': 'Client', 'critical': 0},
            {'category': 'Initial Marketlist', 'text': 'Dry storage shelving elevated at least 6 inches off floor; training & soft-opening marketlist 100% delivered', 'owner': 'Client', 'critical': 1},
            {'category': 'Staffing & POS', 'text': 'Full crew hired and scheduled; clean uniforms, aprons, and hairnets/caps issued to all staff', 'owner': 'Client', 'critical': 1},
            {'category': 'Staffing & POS', 'text': 'POS menu items, selling prices, modifiers, kitchen/bar ticket printers, cash drawer float, and drop safe live', 'owner': 'Joint', 'critical': 1},
        ]
    ),
    (
        'MOD-0002',
        'Facility Alignment, Deep Clean & Food Safety Baseline',
        'TRAINING_DAY',
        'Food Safety',
        'Kitchen/bar ergonomic verification, RA 10611 / HACCP food handler briefing, sanitation stations, and store initial deep clean.',
        [
            {'category': 'Layout & Ergonomics', 'text': 'Walkthrough kitchen and bar stations to confirm spatial workflow, equipment placement, and bottleneck clearance', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Food Safety (RA 10611)', 'text': 'Conduct Basic Food Safety & Hygiene Seminar (20-sec handwashing, grooming, nails, illness reporting)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Food Safety (RA 10611)', 'text': 'Train HACCP cross-contamination controls (color-coded boards, raw meat bottom-shelf rule, nitrile glove switches)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Food Safety (RA 10611)', 'text': 'Train Temperature Danger Zone (5 C to 60 C) and internal cooking targets (74 C poultry, 71 C ground, 63 C whole cuts)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Sanitation Setup', 'text': 'Demonstrate Three-Compartment Sink method (Wash 43-49 C, Rinse, Sanitize 30s + air dry) and chemical dilution logs', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Sanitation Setup', 'text': 'Execute full store pre-production deep clean across prep counters, chillers, bar counter, and sinks', 'owner': 'Joint', 'critical': 0},
        ]
    ),
    (
        'MOD-0003',
        'Cafe Management, Admin Forms & Inventory Control',
        'TRAINING_DAY',
        'Admin & Inventory',
        'Can be placed early (e.g. Day 2 before recipes) so staff practice receiving, FIFO, waste logging, and par-stock throughout training.',
        [
            {'category': 'Inventory & FIFO', 'text': 'Implement FIFO / FEFO storage labeling (arrival date, prep date, expiration date) across dry storage, chillers, and freezers', 'owner': 'Joint', 'critical': 1},
            {'category': 'Inventory & FIFO', 'text': 'Train daily perishable stock checks, par-stock thresholds, and weekly physical inventory count encoding', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Waste & Cost Control', 'text': 'Deploy official Kitchen & Bar Waste Sheet and train logging of spoilage, drops, remakes, and testing pulls', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Receiving & Ordering', 'text': 'Walkthrough supplier receiving thermal/packaging inspection and Purchase Order (PO) request workflow', 'owner': 'Joint', 'critical': 0},
            {'category': 'POS & Cash Control', 'text': 'Train Cash Float Ledger verification, periodic safe drops, End-of-Day Z-reading, and cash/GCash/card reconciliation', 'owner': 'Joint', 'critical': 1},
            {'category': 'Daily Compliance Logs', 'text': 'Set up Daily Chiller/Freezer Temperature Log, Restroom Sanitation Log, and Shift Daily Logbook', 'owner': 'Knife & Ember', 'critical': 1},
        ]
    ),
    (
        'MOD-0004',
        'Equipment Handling, Calibration & Preventive Care',
        'TRAINING_DAY',
        'Equipment',
        'Safe commercial operation, espresso dial-in parameters, steam wand texturing, kitchen appliance heat calibration, and cleaning routines.',
        [
            {'category': 'Espresso Calibration', 'text': 'Train espresso grinder dial-in (18-20g dose, 36-40g yield, 25-30s extraction window, steady mouse-tail flow)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Espresso Calibration', 'text': 'Train milk texturing & steaming (fresh cold milk, 60-65 C probe check, glossy microfoam, purge & wipe wand)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Kitchen Equipment', 'text': 'Train safe operation, preheat targets, and shutdown procedures for fryers, ovens, griddles, blenders, and exhaust', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Preventive Care', 'text': 'Demonstrate closing espresso backflush (Cafiza + blind basket), screen soak, hopper wipe, and weekly deep-clean calendar', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Station Organization', 'text': 'Organize smallwares, bar tools, knives, and mise en place inserts per ergonomic station blueprint', 'owner': 'Joint', 'critical': 0},
        ]
    ),
    (
        'MOD-0005',
        'Base Prep, Batching & Mise en Place',
        'TRAINING_DAY',
        'Prep & Batching',
        'Dedicated prep day prior to live menu assembly: syrups, mother sauces, marinades, protein portioning, and shelf-life tagging.',
        [
            {'category': 'Bar Base Preps', 'text': 'Batch all house syrups, cold brew concentrates, matcha/chocolate bases, and fruit purees to exact recipe yields', 'owner': 'Joint', 'critical': 1},
            {'category': 'Kitchen Base Preps', 'text': 'Batch all mother sauces, dressings, marinades, and compound batters with taste calibration', 'owner': 'Joint', 'critical': 1},
            {'category': 'Portioning & Labeling', 'text': 'Weigh and portion proteins, pasta, cheeses, and veggies to exact gram/mL specs into labeled FIFO containers', 'owner': 'Joint', 'critical': 1},
            {'category': 'Yield & Shelf-Life', 'text': 'Verify AP-to-EP batch yields against costing sheet and tag every container with Prep Date and Use-By Date', 'owner': 'Knife & Ember', 'critical': 1},
        ]
    ),
    (
        'MOD-0006',
        'Menu Training — Bar & Beverages (By Category)',
        'TRAINING_DAY',
        'Beverage Menu',
        'Hands-on drink standardization split cleanly by beverage category with owner tasting sign-off.',
        [
            {'category': 'Hot Espresso & Milk', 'text': 'Train all classic espresso and hot milk-based drinks (exact shot count, syrup ratios, milk temp 60-65 C, latte art)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Signature & Iced Coffee', 'text': 'Train signature espresso builds and iced coffee recipes (exact ice weight, layering sequence, garnish)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Non-Coffee & Blended', 'text': 'Train tea brews, matcha, refreshers, smoothies, and frappes (velvety blend, zero coarse ice, cross-flavor rinse)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Tasting & Presentation', 'text': 'Conduct owner tasting calibration and lock dine-in glassware / takeaway cup presentation standards', 'owner': 'Joint', 'critical': 1},
        ]
    ),
    (
        'MOD-0007',
        'Menu Training — Kitchen Core (By Category)',
        'TRAINING_DAY',
        'Kitchen Menu',
        'Hands-on food execution grouped by station/category with strict gram/mL portion control and visual plating sign-off.',
        [
            {'category': 'Breakfast & Mains', 'text': 'Train All-Day Breakfast, rice bowls, and core hot mains with exact gram/mL portioning and internal temp checks', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Pasta, Burgers & Sandwiches', 'text': 'Train pasta builds, smash burgers, and sandwiches (sauce weights, sear/hold timing, toast consistency)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Starters, Sides & Pastries', 'text': 'Train appetizers, sharing plates, fryer timing, and pastry reheating/display standards', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Plating & Photo Guide', 'text': 'Align final garnish, wipe plate rims clean, capture reference plating photos, and confirm owner taste sign-off', 'owner': 'Joint', 'critical': 1},
        ]
    ),
    (
        'MOD-0008',
        'Menu Mastery, Multi-Ticket Speed Drills & Practical Trade Test',
        'TRAINING_DAY',
        'Assessment',
        'Timed multi-order drills, cross-station coordination, and individual pass/retrain practical evaluation.',
        [
            {'category': 'Speed & Multi-Ticket', 'text': 'Run timed drills firing 3 to 5 simultaneous POS tickets across bar and hot kitchen stations', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Cross-Training', 'text': 'Drill hybrid Barista/Cook/Server handoffs and ticket expediting flow between counter and pass', 'owner': 'Joint', 'critical': 0},
            {'category': 'Practical Trade Test', 'text': 'Administer individual staff Practical Trade Test & Recipe/Allergen Quiz (score pass vs. retrain list)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Owner Briefing', 'text': 'Review individual staff readiness scores with Owner/Manager and assign launch-day station leads', 'owner': 'Joint', 'critical': 1},
        ]
    ),
    (
        'MOD-0009',
        'Store Operations Manual, Opening/Closing & FOH Service',
        'TRAINING_DAY',
        'Ops & FOH',
        'Walkthrough of customized Store Operations Manual, timed Opening/Closing checklist drills, and FOH hospitality coaching.',
        [
            {'category': 'Operations Manual', 'text': 'Walkthrough customized Store Operations Manual (roles, code of conduct, dress code, HR & shift communication)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Opening & Closing Drills', 'text': 'Execute timed dry-run of Daily Opening Checklist (1 hr pre-open) and Daily Closing Checklist (breakdown & lock-up)', 'owner': 'Joint', 'critical': 1},
            {'category': 'FOH Hospitality', 'text': 'Coach 30-second guest greeting, dine-in vs. take-out flow, order repeat-back, and 2-3 minute table check-ins', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Upselling & Recovery', 'text': 'Practice natural suggestive pairing/upselling scripts and empathetic complaint resolution / escalation rules', 'owner': 'Knife & Ember', 'critical': 0},
            {'category': 'Ambiance & Tables', 'text': 'Verify floor layout spacing, daytime/evening lighting cues, playlist volume, and 1-2 hr restroom audit loop', 'owner': 'Joint', 'critical': 0},
        ]
    ),
    (
        'MOD-0010',
        'Team Rest, Store Reset & Supplier Restock Day (Non-Billed Gap)',
        'REST_DAY',
        'Rest / Reset',
        'Optional non-billed calendar gap before Mock Service so crew recovers and client restocks fresh inventory.',
        [
            {'category': 'Inventory Restock', 'text': 'Replenish fresh dairy, coffee beans, proteins, produce, and takeaway packaging ahead of Mock Service', 'owner': 'Client', 'critical': 1},
            {'category': 'Punch-List Fixes', 'text': 'Resolve any minor equipment, plumbing, signage, or POS printer adjustments identified during training', 'owner': 'Client', 'critical': 0},
            {'category': 'Staff Recovery', 'text': 'Confirm full crew rest and publish final Mock Service + Soft Opening shift roster', 'owner': 'Client', 'critical': 0},
        ]
    ),
    (
        'MOD-0011',
        'Full Mock Service Simulation (Dry-Run Stress Test)',
        'TRAINING_DAY',
        'Mock Service',
        'Simulated live rush with invited VIPs/friends to test ticket times, workflow bottlenecks, and quality under pressure.',
        [
            {'category': 'Pre-Service Setup', 'text': 'Team executes full Opening Checklist, machine dial-in, line prep, and 5-minute Pre-Shift Huddle independently', 'owner': 'Joint', 'critical': 1},
            {'category': 'Live Rush Simulation', 'text': 'Run full POS mock service under peak-rush conditions; time tickets (target 3-5 min drinks, 10-15 min hot food)', 'owner': 'Joint', 'critical': 1},
            {'category': 'Quality & Service Audit', 'text': 'Spot-check taste, serving temperature, plating cleanliness, upselling, and table turnover speed', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Debrief & Calibration', 'text': 'Conduct end-of-day team debrief, document top bottlenecks, and rebalance station assignments', 'owner': 'Joint', 'critical': 1},
            {'category': 'Completion Billing', 'text': 'Send friendly Completion Statement / Final Milestone Invoice ahead of Final Day handover', 'owner': 'Knife & Ember', 'critical': 1},
        ]
    ),
    (
        'MOD-0012',
        'Live Opening Supervision, Technical Handover & Sign-Off',
        'HANDOVER',
        'Handover',
        'Opening-day floor supervision, formal turnover of master documents, completion certificate sign-off, and final settlement.',
        [
            {'category': 'Live Supervision', 'text': 'Supervise live commercial opening shift; coach management team to troubleshoot floor and line independently', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Deliverables Turnover', 'text': 'Hand over Master Store Operations Manual (PDF + editable copy upon final settlement)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Deliverables Turnover', 'text': 'Hand over Master Recipe Guide & Visual Plating Deck (exact gram/mL specs, yields, shelf-life)', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Deliverables Turnover', 'text': 'Hand over Product Costing & Menu Engineering Workbook (.xlsx) + Daily Operational Forms Bundle', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Deliverables Turnover', 'text': 'Hand over Equipment Calibration & Preventive Maintenance Card + Staff Practical Assessment Summary', 'owner': 'Knife & Ember', 'critical': 1},
            {'category': 'Post-Launch Support', 'text': 'Deliver 14-Day Post-Launch Priority Punch List and schedule 2-week remote advisory check-in window', 'owner': 'Joint', 'critical': 1},
            {'category': 'Sign-Off & Settlement', 'text': 'Execute signed Certificate of Project Completion & Handover, verify final milestone payment, and release Master Digital Folder', 'owner': 'Joint', 'critical': 1},
        ]
    ),
]

# Quick-Start Presets (mapping preset key -> list of (stage_label, module_id, optional_custom_title))
PROJECT_PRESETS = {
    'TURNKEY_10D': {
        'label': '10-Day Turnkey Store Opening (Flexible)',
        'project_type': 'STORE_OPENING',
        'days': 10,
        'stages': [
            ('Pre-Opening Gate', 'MOD-0001', 'Pre-Opening Site Readiness Gate (Go / No-Go)'),
            ('Day 1', 'MOD-0002', 'Facility Alignment, Deep Clean & Food Safety Baseline'),
            ('Day 2', 'MOD-0003', 'Cafe Management, Admin Forms & Inventory Control'),
            ('Day 3', 'MOD-0004', 'Equipment Handling, Calibration & Base Setup'),
            ('Day 4', 'MOD-0005', 'Base Prep, Batching & Mise en Place'),
            ('Day 5', 'MOD-0006', 'Menu Training — Bar & Beverages (By Category)'),
            ('Day 6', 'MOD-0007', 'Menu Training — Kitchen Core (By Category)'),
            ('Day 7', 'MOD-0008', 'Menu Mastery, Speed Drills & Practical Trade Test'),
            ('Rest & Reset Day', 'MOD-0010', 'Team Rest, Store Reset & Supplier Restock (Non-Billed Gap)'),
            ('Day 8', 'MOD-0009', 'Store Operations Manual, Opening/Closing & FOH Service'),
            ('Day 9', 'MOD-0011', 'Full Mock Service Simulation (Dry-Run Stress Test)'),
            ('Day 10', 'MOD-0012', 'Live Opening Supervision, Technical Handover & Sign-Off'),
        ],
    },
    'CAFE_5D': {
        'label': '5-Day Cafe / Coffee Bar Launch',
        'project_type': 'CAFE_LAUNCH',
        'days': 5,
        'stages': [
            ('Pre-Opening Gate', 'MOD-0001', 'Pre-Opening Site Readiness Gate (Cafe Utilities & Bar)'),
            ('Day 1', 'MOD-0002', 'Bar Alignment, Deep Clean & Food Safety Baseline'),
            ('Day 2', 'MOD-0003', 'Inventory, Admin Forms & Equipment Calibration'),
            ('Day 3', 'MOD-0006', 'Base Syrups & Full Beverage Menu Training'),
            ('Day 4', 'MOD-0011', 'FOH Service, Ops Manual & Mock Service Dry Run'),
            ('Day 5', 'MOD-0012', 'Soft Launch Supervision, Handover & Sign-Off'),
        ],
    },
    'MENU_3D': {
        'label': '3-Day Menu Dev & Staff Training',
        'project_type': 'MENU_TRAINING',
        'days': 3,
        'stages': [
            ('Pre-Training Gate', 'MOD-0001', 'Pre-Training Marketlist & Smallwares Readiness'),
            ('Day 1', 'MOD-0005', 'Inventory/FIFO Briefing & Base Prep Batching'),
            ('Day 2', 'MOD-0007', 'Full Menu Execution, Portion Control & Plating'),
            ('Day 3', 'MOD-0012', 'Practical Trade Test, Handover & Sign-Off'),
        ],
    },
    'RESTAURANT_14D': {
        'label': '12-Day Full Restaurant Opening',
        'project_type': 'RESTAURANT_FULL',
        'days': 12,
        'stages': [
            ('Pre-Opening Gate', 'MOD-0001', 'Pre-Opening Site Readiness Gate (Full Kitchen & Bar)'),
            ('Day 1', 'MOD-0002', 'Facility Alignment, Deep Clean & Food Safety Baseline'),
            ('Day 2', 'MOD-0003', 'Restaurant Admin, Receiving, FIFO & Inventory Control'),
            ('Day 3', 'MOD-0004', 'Heavy Equipment Handling, Calibration & Preventive Care'),
            ('Day 4', 'MOD-0005', 'Kitchen & Bar Base Prep, Mother Sauces & Batching'),
            ('Day 5', 'MOD-0006', 'Menu Training — Bar, Coffee & Specialty Beverages'),
            ('Day 6', 'MOD-0007', 'Menu Training — Hot Line, Mains & Grill'),
            ('Day 7', 'MOD-0007', 'Menu Training — Pasta, Starters, Cold Station & Pastries'),
            ('Day 8', 'MOD-0008', 'Full Menu Mastery, Multi-Ticket Drills & Trade Test'),
            ('Rest & Reset Day', 'MOD-0010', 'Team Rest, Deep Reset & Supplier Restock (Non-Billed Gap)'),
            ('Day 9', 'MOD-0009', 'Store Operations Manual, Opening/Closing & FOH Service'),
            ('Day 10', 'MOD-0011', 'Full Mock Service Simulation (Dry-Run Stress Test)'),
            ('Day 11', 'MOD-0011', 'Soft Opening Day 1 Supervision & Line Calibration'),
            ('Day 12', 'MOD-0012', 'Grand Launch Supervision, Handover & Sign-Off'),
        ],
    },
    'BLANK': {
        'label': 'Blank Custom Project (Build Your Own)',
        'project_type': 'CUSTOM',
        'days': 1,
        'stages': [
            ('Pre-Opening Gate', 'MOD-0001', 'Pre-Opening Site Readiness Gate'),
            ('Day 1', 'MOD-0002', 'Day 1 — Training & Setup'),
            ('Final Day', 'MOD-0012', 'Final Handover & Sign-Off'),
        ],
    },
}


def _clean_text(val, default=''):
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


def _safe_int(val, default=0):
    return int(round(_safe_float(val, float(default))))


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


def ensure_checklist_tables(conn):
    """Creates and idempotently seeds Phase 3 Project Checklist tables inside consultancy_hq.db."""
    cur = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Checklist_Module_Library (
            Module_ID TEXT PRIMARY KEY,
            Module_Name TEXT NOT NULL,
            Stage_Phase TEXT NOT NULL DEFAULT 'TRAINING_DAY',
            Category_Tag TEXT DEFAULT 'Training',
            Description TEXT DEFAULT '',
            Default_Items_JSON TEXT DEFAULT '[]',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Checklist_Projects (
            Project_ID TEXT PRIMARY KEY,
            Project_Code TEXT UNIQUE NOT NULL,
            Project_Title TEXT NOT NULL,
            Client_Name TEXT NOT NULL,
            Client_Rep TEXT DEFAULT '',
            Client_Address TEXT DEFAULT '',
            Project_Type TEXT DEFAULT 'STORE_OPENING',
            Status TEXT DEFAULT 'Pre-Opening',
            Linked_Proposal_ID TEXT DEFAULT '',
            Linked_Proposal_Code TEXT DEFAULT '',
            Linked_Client_Slug TEXT DEFAULT '',
            Planned_Training_Days INTEGER DEFAULT 10,
            Start_Date TEXT DEFAULT '',
            Target_Launch_Date TEXT DEFAULT '',
            Site_Ready_Clause_Rate REAL DEFAULT 7500.0,
            Final_Milestone_Amount REAL DEFAULT 0.0,
            Final_Invoice_Status TEXT DEFAULT 'Not Sent',
            Notes TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Updated_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Checklist_Stages (
            Stage_ID TEXT PRIMARY KEY,
            Project_ID TEXT NOT NULL,
            Stage_Phase TEXT NOT NULL DEFAULT 'TRAINING_DAY',
            Stage_Label TEXT NOT NULL,
            Stage_Title TEXT NOT NULL,
            Target_Date TEXT DEFAULT '',
            Sort_Order INTEGER DEFAULT 1,
            Notes TEXT DEFAULT '',
            Module_Key TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS Checklist_Items (
            Item_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            Project_ID TEXT NOT NULL,
            Stage_ID TEXT NOT NULL,
            Category TEXT DEFAULT 'General',
            Item_Text TEXT NOT NULL,
            Owner_Role TEXT DEFAULT 'Knife & Ember',
            Status TEXT DEFAULT 'Pending',
            Is_Critical INTEGER DEFAULT 0,
            Field_Notes TEXT DEFAULT '',
            Sort_Order INTEGER DEFAULT 1,
            Completed_By TEXT DEFAULT '',
            Completed_At TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_chk_stages_proj ON Checklist_Stages(Project_ID, Sort_Order)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chk_items_stage ON Checklist_Items(Stage_ID, Sort_Order)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chk_items_proj ON Checklist_Items(Project_ID)")

    # Seed Reusable Module Library once if empty
    cur.execute("SELECT COUNT(*) FROM Checklist_Module_Library")
    if cur.fetchone()[0] == 0:
        for mid, mname, sphase, ctag, desc, items_list in DEFAULT_REUSABLE_MODULES:
            cur.execute("""
                INSERT INTO Checklist_Module_Library (
                    Module_ID, Module_Name, Stage_Phase, Category_Tag, Description, Default_Items_JSON, Updated_At
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (mid, mname, sphase, ctag, desc, json.dumps(items_list), now_str))


def _load_modules_list(cur):
    cur.execute("SELECT * FROM Checklist_Module_Library ORDER BY CASE Stage_Phase WHEN 'PRE_OPENING' THEN 1 WHEN 'TRAINING_DAY' THEN 2 WHEN 'REST_DAY' THEN 3 ELSE 4 END, Module_ID ASC")
    modules = []
    for r in cur.fetchall():
        d = dict(r)
        try:
            d['task_items'] = json.loads(d.get('Default_Items_JSON') or '[]')
        except Exception:
            d['task_items'] = []
        d['phase_label'] = STAGE_PHASES.get(d['Stage_Phase'], 'Stage')
        modules.append(d)
    return modules


def _insert_items_from_module(cur, project_id, stage_id, module_row, start_order=1):
    try:
        raw_items = json.loads(module_row.get('Default_Items_JSON') or '[]')
    except Exception:
        raw_items = []
    order_i = start_order
    added = 0
    for it in raw_items:
        txt = _clean_text(it.get('text'), '')
        if not txt:
            continue
        cat = _clean_text(it.get('category'), 'General') or 'General'
        owner = _clean_text(it.get('owner'), 'Knife & Ember')
        if owner not in OWNER_ROLES:
            owner = 'Knife & Ember'
        crit = 1 if int(it.get('critical') or 0) else 0
        cur.execute("""
            INSERT INTO Checklist_Items (
                Project_ID, Stage_ID, Category, Item_Text, Owner_Role, Status,
                Is_Critical, Field_Notes, Sort_Order, Completed_By, Completed_At
            ) VALUES (?, ?, ?, ?, ?, 'Pending', ?, '', ?, '', '')
        """, (project_id, stage_id, cat, txt, owner, crit, order_i))
        order_i += 1
        added += 1
    return added


def _compute_project_summary(cur, project_row):
    p = dict(project_row)
    pid = p['Project_ID']

    cur.execute("SELECT * FROM Checklist_Stages WHERE Project_ID = ? ORDER BY Sort_Order ASC, Stage_ID ASC", (pid,))
    stages = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM Checklist_Items WHERE Project_ID = ? ORDER BY Sort_Order ASC, Item_ID ASC", (pid,))
    items = [dict(r) for r in cur.fetchall()]

    items_by_stage = {}
    for it in items:
        items_by_stage.setdefault(it['Stage_ID'], []).append(it)

    total_active = 0
    total_done = 0
    total_blocked = 0
    client_pending = 0
    ke_pending = 0
    pre_open_total = 0
    pre_open_done = 0
    pre_open_crit_open = 0
    training_day_count = 0

    for st in stages:
        s_items = items_by_stage.get(st['Stage_ID'], [])
        st['task_items'] = s_items
        st['phase_label'] = STAGE_PHASES.get(st['Stage_Phase'], 'Stage')
        st_active = [x for x in s_items if x['Status'] != 'N/A']
        st_done = [x for x in st_active if x['Status'] == 'Done']
        st_blocked = [x for x in st_active if x['Status'] == 'Blocked']
        st['active_count'] = len(st_active)
        st['done_count'] = len(st_done)
        st['blocked_count'] = len(st_blocked)
        st['pct'] = round((len(st_done) / len(st_active)) * 100.0, 1) if st_active else 0.0

        if st['Stage_Phase'] == 'TRAINING_DAY':
            training_day_count += 1
        if st['Stage_Phase'] == 'PRE_OPENING':
            pre_open_total += len(st_active)
            pre_open_done += len(st_done)
            pre_open_crit_open += sum(1 for x in st_active if int(x.get('Is_Critical') or 0) and x['Status'] != 'Done')

        total_active += len(st_active)
        total_done += len(st_done)
        total_blocked += len(st_blocked)
        for x in st_active:
            if x['Status'] != 'Done':
                if x['Owner_Role'] == 'Client':
                    client_pending += 1
                elif x['Owner_Role'] == 'Knife & Ember':
                    ke_pending += 1

    # Also count handover days if marked as final launch day
    handover_count = sum(1 for st in stages if st['Stage_Phase'] == 'HANDOVER')

    p['stages'] = stages
    p['type_label'] = PROJECT_TYPES.get(p.get('Project_Type'), 'Project')
    p['stats'] = {
        'stage_count': len(stages),
        'training_days_actual': training_day_count + handover_count,
        'total_items': total_active,
        'done_items': total_done,
        'blocked_items': total_blocked,
        'progress_pct': round((total_done / total_active) * 100.0, 1) if total_active else 0.0,
        'client_pending': client_pending,
        'ke_pending': ke_pending,
        'pre_open_total': pre_open_total,
        'pre_open_done': pre_open_done,
        'pre_open_pct': round((pre_open_done / pre_open_total) * 100.0, 1) if pre_open_total else 0.0,
        'pre_open_crit_open': pre_open_crit_open,
        'site_go': (pre_open_total > 0 and pre_open_crit_open == 0),
    }
    p['search_text'] = (
        f"{p['Project_ID']} {p['Project_Code']} {p['Project_Title']} {p['Client_Name']} "
        f"{p['Client_Rep']} {p['Status']} {p['Linked_Proposal_Code']}"
    ).lower()
    return p


def _normalize_stage_sort_orders(cur, project_id):
    cur.execute("SELECT Stage_ID FROM Checklist_Stages WHERE Project_ID = ? ORDER BY Sort_Order ASC, Stage_ID ASC", (project_id,))
    ids = [r['Stage_ID'] for r in cur.fetchall()]
    for idx, sid in enumerate(ids, start=1):
        cur.execute("UPDATE Checklist_Stages SET Sort_Order = ? WHERE Stage_ID = ?", (idx, sid))


def register_checklist_routes(bp):
    """Mounts all Phase 3 Project Checklist & Module Library routes onto consultancy_bp."""
    from routes.consultancy import get_hq_connection, ensure_consultancy_tables, _current_partner, _partner_has_perm, _list_available_clients

    # ==========================================================================
    # MAIN CHECKLISTS DASHBOARD + REUSABLE MODULE LIBRARY
    # ==========================================================================
    @bp.route('/checklists', methods=['GET', 'POST'])
    def consultancy_checklists_page():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'checklists'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Project Checklists.')

        active_view = _clean_text(request.form.get('return_view') or request.args.get('view'), 'projects').lower()
        if active_view not in ('projects', 'modules'):
            active_view = 'projects'

        conn = get_hq_connection()
        if request.method == 'POST':
            conn.isolation_level = None
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            actor = partner['display_name']

            try:
                cur = conn.cursor()
                cur.execute("BEGIN IMMEDIATE")

                if action == 'create_project':
                    preset_key = _clean_text(request.form.get('preset_key'), 'TURNKEY_10D').upper()
                    if preset_key not in PROJECT_PRESETS:
                        preset_key = 'TURNKEY_10D'
                    preset = PROJECT_PRESETS[preset_key]

                    client_name = _clean_text(request.form.get('client_name'), '')
                    title = _clean_text(request.form.get('project_title'), '')
                    client_rep = _clean_text(request.form.get('client_rep'), '')
                    client_addr = _clean_text(request.form.get('client_address'), '')
                    proj_type = _clean_text(request.form.get('project_type'), preset['project_type']).upper()
                    if proj_type not in PROJECT_TYPES:
                        proj_type = preset['project_type']
                    linked_prop_id = _clean_text(request.form.get('linked_proposal_id'), '')
                    linked_prop_code = ''
                    linked_slug = _clean_text(request.form.get('linked_client_slug'), '').lower()
                    planned_days = max(1, min(60, _safe_int(request.form.get('planned_training_days'), preset['days'])))
                    start_date = _clean_text(request.form.get('start_date'), '')
                    launch_date = _clean_text(request.form.get('target_launch_date'), '')
                    site_rate = max(0.0, _safe_float(request.form.get('site_ready_clause_rate'), 7500.0))
                    final_amt = max(0.0, _safe_float(request.form.get('final_milestone_amount'), 0.0))
                    notes = (request.form.get('notes') or '').strip()

                    # Auto-fill missing details from linked Phase 2A proposal if selected
                    if linked_prop_id:
                        cur.execute("SELECT * FROM Consultancy_Proposals WHERE Proposal_ID = ?", (linked_prop_id,))
                        pr = cur.fetchone()
                        if pr:
                            pr = dict(pr)
                            linked_prop_code = _clean_text(pr.get('Proposal_Code'), '')
                            if not client_name:
                                client_name = _clean_text(pr.get('Client_Company'), '')
                            if not client_rep:
                                client_rep = _clean_text(pr.get('Client_Rep'), '')
                            if not client_addr:
                                client_addr = _clean_text(pr.get('Client_Address'), '')
                            if not linked_slug:
                                linked_slug = _clean_text(pr.get('Linked_Client_Slug'), '').lower()
                            if _safe_float(pr.get('Extra_Training_Day_Rate'), 0.0) > 0:
                                site_rate = _safe_float(pr.get('Extra_Training_Day_Rate'), site_rate)
                            if final_amt <= 0:
                                try:
                                    trs = json.loads(pr.get('Payment_Tranches_JSON') or '[]')
                                    if trs:
                                        final_amt = _safe_float(trs[-1].get('amount'), 0.0)
                                except Exception:
                                    pass

                    if not client_name:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/checklists', error='Client / Establishment Name is required.')
                    if not title:
                        title = f"{client_name} — {PROJECT_TYPES[proj_type]} Checklist"

                    pid = _next_seq_id(cur, 'Checklist_Projects', 'Project_ID', 'CHK-', pad=4)
                    pcode = f"KE-CHK-{datetime.now().strftime('%Y')}-{pid.replace('CHK-', '')}"

                    cur.execute("""
                        INSERT INTO Checklist_Projects (
                            Project_ID, Project_Code, Project_Title, Client_Name, Client_Rep, Client_Address,
                            Project_Type, Status, Linked_Proposal_ID, Linked_Proposal_Code, Linked_Client_Slug,
                            Planned_Training_Days, Start_Date, Target_Launch_Date,
                            Site_Ready_Clause_Rate, Final_Milestone_Amount, Final_Invoice_Status,
                            Notes, Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Pre-Opening', ?, ?, ?, ?, ?, ?, ?, ?, 'Not Sent', ?, ?, ?, ?, ?)
                    """, (
                        pid, pcode, title, client_name, client_rep, client_addr,
                        proj_type, linked_prop_id, linked_prop_code, linked_slug,
                        planned_days, start_date, launch_date,
                        round(site_rate, 2), round(final_amt, 2),
                        notes, actor, actor, now_str, now_str
                    ))

                    # Instantiate preset stages & items from Checklist_Module_Library
                    cur.execute("SELECT * FROM Checklist_Module_Library")
                    mod_map = {r['Module_ID']: dict(r) for r in cur.fetchall()}

                    for idx, (st_lbl, mod_id, st_title) in enumerate(preset['stages'], start=1):
                        mod = mod_map.get(mod_id)
                        st_phase = mod['Stage_Phase'] if mod else 'TRAINING_DAY'
                        sid = _next_seq_id(cur, 'Checklist_Stages', 'Stage_ID', 'STG-', pad=4)
                        cur.execute("""
                            INSERT INTO Checklist_Stages (
                                Stage_ID, Project_ID, Stage_Phase, Stage_Label, Stage_Title,
                                Target_Date, Sort_Order, Notes, Module_Key
                            ) VALUES (?, ?, ?, ?, ?, '', ?, '', ?)
                        """, (sid, pid, st_phase, st_lbl, st_title, idx, mod_id))
                        if mod:
                            _insert_items_from_module(cur, pid, sid, mod, start_order=1)

                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{pid}", msg=f"Created Project Checklist '{title}' ({pcode}). You can add, delete, or reorder any day.")

                elif action == 'duplicate_project':
                    src_id = _clean_text(request.form.get('project_id'), '')
                    cur.execute("SELECT * FROM Checklist_Projects WHERE Project_ID = ?", (src_id,))
                    src_row = cur.fetchone()
                    if not src_row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/checklists', error='Source project checklist not found.')
                    src = dict(src_row)

                    new_pid = _next_seq_id(cur, 'Checklist_Projects', 'Project_ID', 'CHK-', pad=4)
                    new_code = f"KE-CHK-{datetime.now().strftime('%Y')}-{new_pid.replace('CHK-', '')}"
                    cur.execute("""
                        INSERT INTO Checklist_Projects (
                            Project_ID, Project_Code, Project_Title, Client_Name, Client_Rep, Client_Address,
                            Project_Type, Status, Linked_Proposal_ID, Linked_Proposal_Code, Linked_Client_Slug,
                            Planned_Training_Days, Start_Date, Target_Launch_Date,
                            Site_Ready_Clause_Rate, Final_Milestone_Amount, Final_Invoice_Status,
                            Notes, Created_By, Updated_By, Created_At, Updated_At
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Pre-Opening', '', '', '', ?, '', '', ?, ?, 'Not Sent', ?, ?, ?, ?, ?)
                    """, (
                        new_pid, new_code, f"{src['Project_Title']} (Copy)", src['Client_Name'],
                        src['Client_Rep'], src['Client_Address'], src['Project_Type'],
                        src['Planned_Training_Days'], src['Site_Ready_Clause_Rate'],
                        src['Final_Milestone_Amount'], src['Notes'], actor, actor, now_str, now_str
                    ))

                    cur.execute("SELECT * FROM Checklist_Stages WHERE Project_ID = ? ORDER BY Sort_Order ASC", (src_id,))
                    for st in [dict(r) for r in cur.fetchall()]:
                        new_sid = _next_seq_id(cur, 'Checklist_Stages', 'Stage_ID', 'STG-', pad=4)
                        cur.execute("""
                            INSERT INTO Checklist_Stages (
                                Stage_ID, Project_ID, Stage_Phase, Stage_Label, Stage_Title,
                                Target_Date, Sort_Order, Notes, Module_Key
                            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?)
                        """, (new_sid, new_pid, st['Stage_Phase'], st['Stage_Label'], st['Stage_Title'], st['Sort_Order'], st['Notes'], st['Module_Key']))
                        cur.execute("SELECT * FROM Checklist_Items WHERE Stage_ID = ? ORDER BY Sort_Order ASC, Item_ID ASC", (st['Stage_ID'],))
                        for it in [dict(r) for r in cur.fetchall()]:
                            cur.execute("""
                                INSERT INTO Checklist_Items (
                                    Project_ID, Stage_ID, Category, Item_Text, Owner_Role, Status,
                                    Is_Critical, Field_Notes, Sort_Order, Completed_By, Completed_At
                                ) VALUES (?, ?, ?, ?, ?, 'Pending', ?, '', ?, '', '')
                            """, (new_pid, new_sid, it['Category'], it['Item_Text'], it['Owner_Role'], it['Is_Critical'], it['Sort_Order']))

                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{new_pid}", msg=f"Duplicated checklist into '{new_code}' with all items reset to Pending.")

                elif action == 'delete_project':
                    pid = _clean_text(request.form.get('project_id'), '')
                    cur.execute("SELECT Project_Code FROM Checklist_Projects WHERE Project_ID = ?", (pid,))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/checklists', error='Project checklist not found.')
                    cur.execute("DELETE FROM Checklist_Items WHERE Project_ID = ?", (pid,))
                    cur.execute("DELETE FROM Checklist_Stages WHERE Project_ID = ?", (pid,))
                    cur.execute("DELETE FROM Checklist_Projects WHERE Project_ID = ?", (pid,))
                    conn.execute("COMMIT")
                    return _redir('/consultancy/checklists', msg=f"Deleted checklist project '{row['Project_Code']}'.", alert_type='warning')

                elif action in ('add_module', 'edit_module'):
                    mid = _clean_text(request.form.get('module_id'), '')
                    mname = _clean_text(request.form.get('module_name'), '')
                    sphase = _clean_text(request.form.get('stage_phase'), 'TRAINING_DAY').upper()
                    if sphase not in STAGE_PHASES:
                        sphase = 'TRAINING_DAY'
                    ctag = _clean_text(request.form.get('category_tag'), 'Training') or 'Training'
                    desc = _clean_text(request.form.get('description'), '')
                    raw_lines = (request.form.get('default_items_text') or '').splitlines()

                    parsed_items = []
                    for ln in raw_lines:
                        s = ln.strip()
                        if not s:
                            continue
                        # Format supported: Category | Owner | Task Text  (or plain text)
                        parts = [p.strip() for p in s.split('|')]
                        if len(parts) >= 3:
                            cat_v = parts[0] or ctag
                            own_v = parts[1] if parts[1] in OWNER_ROLES else 'Knife & Ember'
                            txt_v = ' | '.join(parts[2:]).strip()
                            crit_v = 1 if txt_v.endswith('*') else 0
                            txt_v = txt_v.rstrip('*').strip()
                        elif len(parts) == 2:
                            cat_v = parts[0] or ctag
                            own_v = 'Knife & Ember'
                            txt_v = parts[1]
                            crit_v = 1 if txt_v.endswith('*') else 0
                            txt_v = txt_v.rstrip('*').strip()
                        else:
                            cat_v = ctag
                            own_v = 'Knife & Ember'
                            crit_v = 1 if s.endswith('*') else 0
                            txt_v = s.rstrip('*').strip()
                        if txt_v:
                            parsed_items.append({'category': cat_v, 'owner': own_v, 'text': txt_v, 'critical': crit_v})

                    if not mname:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/checklists', error='Module Name is required.', extra={'view': 'modules'})

                    if action == 'add_module':
                        mid = _next_seq_id(cur, 'Checklist_Module_Library', 'Module_ID', 'MOD-', pad=4)
                        cur.execute("""
                            INSERT INTO Checklist_Module_Library (
                                Module_ID, Module_Name, Stage_Phase, Category_Tag, Description, Default_Items_JSON, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (mid, mname, sphase, ctag, desc, json.dumps(parsed_items), now_str))
                        msg = f"Created reusable training module '{mname}' ({mid}) with {len(parsed_items)} item(s)."
                    else:
                        cur.execute("""
                            UPDATE Checklist_Module_Library
                            SET Module_Name = ?, Stage_Phase = ?, Category_Tag = ?, Description = ?,
                                Default_Items_JSON = ?, Updated_At = ?
                            WHERE Module_ID = ?
                        """, (mname, sphase, ctag, desc, json.dumps(parsed_items), now_str, mid))
                        msg = f"Updated reusable module '{mname}' ({mid})."

                    conn.execute("COMMIT")
                    return _redir('/consultancy/checklists', msg=msg, extra={'view': 'modules'})

                elif action == 'delete_module':
                    mid = _clean_text(request.form.get('module_id'), '')
                    cur.execute("SELECT Module_Name FROM Checklist_Module_Library WHERE Module_ID = ?", (mid,))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/checklists', error='Module not found.', extra={'view': 'modules'})
                    cur.execute("DELETE FROM Checklist_Module_Library WHERE Module_ID = ?", (mid,))
                    conn.execute("COMMIT")
                    return _redir('/consultancy/checklists', msg=f"Removed module '{row['Module_Name']}' from Reusable Library.", alert_type='warning', extra={'view': 'modules'})

                conn.execute("ROLLBACK")
                return _redir('/consultancy/checklists', error=f"Unsupported checklist action: {action}")
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return _redir('/consultancy/checklists', error=f"Checklist error: {str(exc)}", extra={'view': active_view})
            finally:
                conn.close()

        # GET: Render Projects Dashboard or Reusable Modules Library
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Checklist_Projects ORDER BY Created_At DESC, Project_ID DESC")
            proj_rows = cur.fetchall()
            projects = [_compute_project_summary(cur, r) for r in proj_rows]

            modules = _load_modules_list(cur)
            modules_map = {m['Module_ID']: m for m in modules}

            # Pull Phase 2A proposals for optional 1-click linking
            cur.execute("""
                SELECT Proposal_ID, Proposal_Code, Title, Client_Company, Client_Rep, Client_Address,
                       Linked_Client_Slug, Engagement_Type, Training_Days, Extra_Training_Day_Rate,
                       Payment_Tranches_JSON, Total_Contract_Value, Status
                FROM Consultancy_Proposals
                ORDER BY Proposal_ID DESC
            """)
            proposals_list = []
            for r in cur.fetchall():
                d = dict(r)
                final_tr = 0.0
                try:
                    trs = json.loads(d.get('Payment_Tranches_JSON') or '[]')
                    if trs:
                        final_tr = _safe_float(trs[-1].get('amount'), 0.0)
                except Exception:
                    pass
                d['final_tranche_amount'] = round(final_tr, 2)
                proposals_list.append(d)
        finally:
            conn.close()

        kpis = {
            'total_projects': len(projects),
            'active_projects': sum(1 for p in projects if p['Status'] in ('Pre-Opening', 'In Training', 'Soft Opening')),
            'completed_projects': sum(1 for p in projects if p['Status'] == 'Completed'),
            'blocked_tasks': sum(p['stats']['blocked_items'] for p in projects),
            'module_count': len(modules),
        }

        clients = _list_available_clients()

        return render_template(
            'consultancy_checklists.html',
            partner=partner,
            active_nav='checklists',
            active_view=active_view,
            projects=projects,
            modules=modules,
            modules_map=modules_map,
            presets=PROJECT_PRESETS,
            project_types=PROJECT_TYPES,
            project_statuses=PROJECT_STATUSES,
            stage_phases=STAGE_PHASES,
            proposals_list=proposals_list,
            clients=clients,
            kpis=kpis,
            today_iso=date.today().strftime('%Y-%m-%d'),
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    # ==========================================================================
    # PROJECT CHECKLIST WORKSPACE (MODULAR DAYS, REORDER, EDITABLE TASKS)
    # ==========================================================================
    @bp.route('/checklists/<project_id>', methods=['GET', 'POST'])
    def consultancy_checklist_detail(project_id):
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'checklists'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Project Checklists.')

        conn = get_hq_connection()
        if request.method == 'POST':
            conn.isolation_level = None
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            actor = partner['display_name']

            try:
                cur = conn.cursor()
                cur.execute("BEGIN IMMEDIATE")

                cur.execute("SELECT * FROM Checklist_Projects WHERE Project_ID = ?", (project_id,))
                proj_row = cur.fetchone()
                if not proj_row:
                    conn.execute("ROLLBACK")
                    return _redir('/consultancy/checklists', error='Checklist project not found.')

                if action == 'update_project_meta':
                    title = _clean_text(request.form.get('project_title'), proj_row['Project_Title'])
                    client_name = _clean_text(request.form.get('client_name'), proj_row['Client_Name'])
                    client_rep = _clean_text(request.form.get('client_rep'), '')
                    client_addr = _clean_text(request.form.get('client_address'), '')
                    status = _clean_text(request.form.get('status'), 'Pre-Opening')
                    if status not in PROJECT_STATUSES:
                        status = 'Pre-Opening'
                    planned_days = max(1, min(60, _safe_int(request.form.get('planned_training_days'), proj_row['Planned_Training_Days'])))
                    start_d = _clean_text(request.form.get('start_date'), '')
                    launch_d = _clean_text(request.form.get('target_launch_date'), '')
                    site_rate = max(0.0, _safe_float(request.form.get('site_ready_clause_rate'), 7500.0))
                    final_amt = max(0.0, _safe_float(request.form.get('final_milestone_amount'), 0.0))
                    inv_st = _clean_text(request.form.get('final_invoice_status'), 'Not Sent')
                    if inv_st not in INVOICE_STATUSES:
                        inv_st = 'Not Sent'
                    notes = (request.form.get('notes') or '').strip()

                    cur.execute("""
                        UPDATE Checklist_Projects
                        SET Project_Title = ?, Client_Name = ?, Client_Rep = ?, Client_Address = ?,
                            Status = ?, Planned_Training_Days = ?, Start_Date = ?, Target_Launch_Date = ?,
                            Site_Ready_Clause_Rate = ?, Final_Milestone_Amount = ?, Final_Invoice_Status = ?,
                            Notes = ?, Updated_By = ?, Updated_At = ?
                        WHERE Project_ID = ?
                    """, (
                        title, client_name, client_rep, client_addr,
                        status, planned_days, start_d, launch_d,
                        round(site_rate, 2), round(final_amt, 2), inv_st,
                        notes, actor, now_str, project_id
                    ))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg='Updated project details & handover metadata.')

                elif action == 'add_stage':
                    mod_id = _clean_text(request.form.get('module_id'), '')
                    sphase = _clean_text(request.form.get('stage_phase'), 'TRAINING_DAY').upper()
                    if sphase not in STAGE_PHASES:
                        sphase = 'TRAINING_DAY'
                    slabel = _clean_text(request.form.get('stage_label'), '')
                    stitle = _clean_text(request.form.get('stage_title'), '')
                    tdate = _clean_text(request.form.get('target_date'), '')
                    snotes = _clean_text(request.form.get('stage_notes'), '')

                    mod_row = None
                    if mod_id:
                        cur.execute("SELECT * FROM Checklist_Module_Library WHERE Module_ID = ?", (mod_id,))
                        mr = cur.fetchone()
                        if mr:
                            mod_row = dict(mr)
                            if not stitle:
                                stitle = mod_row['Module_Name']
                            if not request.form.get('stage_phase'):
                                sphase = mod_row['Stage_Phase']

                    if not slabel:
                        cur.execute("SELECT COUNT(*) FROM Checklist_Stages WHERE Project_ID = ? AND Stage_Phase = 'TRAINING_DAY'", (project_id,))
                        d_cnt = int(cur.fetchone()[0] or 0)
                        if sphase == 'PRE_OPENING':
                            slabel = 'Pre-Opening Gate'
                        elif sphase == 'REST_DAY':
                            slabel = 'Rest & Reset Day'
                        elif sphase == 'HANDOVER':
                            slabel = 'Final Day — Handover'
                        else:
                            slabel = f"Day {d_cnt + 1}"
                    if not stitle:
                        stitle = STAGE_PHASES.get(sphase, 'Custom Stage')

                    cur.execute("SELECT COALESCE(MAX(Sort_Order), 0) FROM Checklist_Stages WHERE Project_ID = ?", (project_id,))
                    next_ord = int(cur.fetchone()[0] or 0) + 1
                    sid = _next_seq_id(cur, 'Checklist_Stages', 'Stage_ID', 'STG-', pad=4)

                    cur.execute("""
                        INSERT INTO Checklist_Stages (
                            Stage_ID, Project_ID, Stage_Phase, Stage_Label, Stage_Title,
                            Target_Date, Sort_Order, Notes, Module_Key
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (sid, project_id, sphase, slabel, stitle, tdate, next_ord, snotes, mod_id))

                    added_cnt = _insert_items_from_module(cur, project_id, sid, mod_row, start_order=1) if mod_row else 0
                    cur.execute("UPDATE Checklist_Projects SET Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (actor, now_str, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=f"Added '{slabel}: {stitle}'" + (f" ({added_cnt} tasks loaded)." if added_cnt else "."))

                elif action == 'edit_stage':
                    sid = _clean_text(request.form.get('stage_id'), '')
                    sphase = _clean_text(request.form.get('stage_phase'), 'TRAINING_DAY').upper()
                    if sphase not in STAGE_PHASES:
                        sphase = 'TRAINING_DAY'
                    slabel = _clean_text(request.form.get('stage_label'), 'Day')
                    stitle = _clean_text(request.form.get('stage_title'), 'Training Stage')
                    tdate = _clean_text(request.form.get('target_date'), '')
                    snotes = _clean_text(request.form.get('stage_notes'), '')
                    cur.execute("""
                        UPDATE Checklist_Stages
                        SET Stage_Phase = ?, Stage_Label = ?, Stage_Title = ?, Target_Date = ?, Notes = ?
                        WHERE Stage_ID = ? AND Project_ID = ?
                    """, (sphase, slabel, stitle, tdate, snotes, sid, project_id))
                    cur.execute("UPDATE Checklist_Projects SET Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (actor, now_str, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=f"Updated stage '{slabel}: {stitle}'.")

                elif action == 'move_stage':
                    sid = _clean_text(request.form.get('stage_id'), '')
                    direction = _clean_text(request.form.get('direction'), 'up').lower()
                    _normalize_stage_sort_orders(cur, project_id)
                    cur.execute("SELECT Stage_ID, Sort_Order FROM Checklist_Stages WHERE Project_ID = ? ORDER BY Sort_Order ASC", (project_id,))
                    ordered = [dict(r) for r in cur.fetchall()]
                    idx = next((i for i, x in enumerate(ordered) if x['Stage_ID'] == sid), -1)
                    swap_idx = (idx - 1) if direction == 'up' else (idx + 1)
                    if idx >= 0 and 0 <= swap_idx < len(ordered):
                        a, b = ordered[idx], ordered[swap_idx]
                        cur.execute("UPDATE Checklist_Stages SET Sort_Order = ? WHERE Stage_ID = ?", (b['Sort_Order'], a['Stage_ID']))
                        cur.execute("UPDATE Checklist_Stages SET Sort_Order = ? WHERE Stage_ID = ?", (a['Sort_Order'], b['Stage_ID']))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg='Reordered project schedule.')

                elif action == 'renumber_days':
                    _normalize_stage_sort_orders(cur, project_id)
                    cur.execute("SELECT Stage_ID, Stage_Phase FROM Checklist_Stages WHERE Project_ID = ? ORDER BY Sort_Order ASC", (project_id,))
                    day_num = 1
                    for r in cur.fetchall():
                        if r['Stage_Phase'] == 'TRAINING_DAY':
                            cur.execute("UPDATE Checklist_Stages SET Stage_Label = ? WHERE Stage_ID = ?", (f"Day {day_num}", r['Stage_ID']))
                            day_num += 1
                        elif r['Stage_Phase'] == 'HANDOVER':
                            cur.execute("UPDATE Checklist_Stages SET Stage_Label = ? WHERE Stage_ID = ?", (f"Day {day_num}", r['Stage_ID']))
                            day_num += 1
                    total_days = max(1, day_num - 1)
                    cur.execute("UPDATE Checklist_Projects SET Planned_Training_Days = ?, Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (total_days, actor, now_str, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=f"Re-numbered training days sequentially (Day 1 to Day {total_days}).")

                elif action == 'append_module_to_stage':
                    sid = _clean_text(request.form.get('stage_id'), '')
                    mod_id = _clean_text(request.form.get('module_id'), '')
                    cur.execute("SELECT * FROM Checklist_Module_Library WHERE Module_ID = ?", (mod_id,))
                    mr = cur.fetchone()
                    if not mr or not sid:
                        conn.execute("ROLLBACK")
                        return _redir(f"/consultancy/checklists/{project_id}", error='Select a valid module block to insert.')
                    cur.execute("SELECT COALESCE(MAX(Sort_Order), 0) FROM Checklist_Items WHERE Stage_ID = ?", (sid,))
                    start_ord = int(cur.fetchone()[0] or 0) + 1
                    added = _insert_items_from_module(cur, project_id, sid, dict(mr), start_order=start_ord)
                    cur.execute("UPDATE Checklist_Projects SET Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (actor, now_str, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=f"Appended {added} task(s) from '{mr['Module_Name']}'.")

                elif action == 'delete_stage':
                    sid = _clean_text(request.form.get('stage_id'), '')
                    cur.execute("SELECT Stage_Label FROM Checklist_Stages WHERE Stage_ID = ? AND Project_ID = ?", (sid, project_id))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir(f"/consultancy/checklists/{project_id}", error='Stage not found.')
                    cur.execute("DELETE FROM Checklist_Items WHERE Stage_ID = ? AND Project_ID = ?", (sid, project_id))
                    cur.execute("DELETE FROM Checklist_Stages WHERE Stage_ID = ? AND Project_ID = ?", (sid, project_id))
                    _normalize_stage_sort_orders(cur, project_id)
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=f"Removed stage '{row['Stage_Label']}'.", alert_type='warning')

                elif action in ('add_item', 'edit_item'):
                    sid = _clean_text(request.form.get('stage_id'), '')
                    item_id = _safe_int(request.form.get('item_id'), 0)
                    cat = _clean_text(request.form.get('category'), 'General') or 'General'
                    txt = _clean_text(request.form.get('item_text'), '')
                    owner = _clean_text(request.form.get('owner_role'), 'Knife & Ember')
                    if owner not in OWNER_ROLES:
                        owner = 'Knife & Ember'
                    st = _clean_text(request.form.get('status'), 'Pending')
                    if st not in ITEM_STATUSES:
                        st = 'Pending'
                    crit = 1 if request.form.get('is_critical') == 'yes' else 0
                    fnotes = _clean_text(request.form.get('field_notes'), '')

                    if not txt:
                        conn.execute("ROLLBACK")
                        return _redir(f"/consultancy/checklists/{project_id}", error='Checklist task description is required.')

                    if action == 'add_item':
                        cur.execute("SELECT COALESCE(MAX(Sort_Order), 0) FROM Checklist_Items WHERE Stage_ID = ?", (sid,))
                        next_o = int(cur.fetchone()[0] or 0) + 1
                        cur.execute("""
                            INSERT INTO Checklist_Items (
                                Project_ID, Stage_ID, Category, Item_Text, Owner_Role, Status,
                                Is_Critical, Field_Notes, Sort_Order, Completed_By, Completed_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            project_id, sid, cat, txt, owner, st, crit, fnotes, next_o,
                            actor if st == 'Done' else '', now_str if st == 'Done' else ''
                        ))
                        msg = 'Added checklist task.'
                    else:
                        new_sid = _clean_text(request.form.get('move_to_stage_id'), sid) or sid
                        cur.execute("""
                            UPDATE Checklist_Items
                            SET Stage_ID = ?, Category = ?, Item_Text = ?, Owner_Role = ?, Status = ?,
                                Is_Critical = ?, Field_Notes = ?,
                                Completed_By = CASE WHEN ? = 'Done' THEN ? ELSE '' END,
                                Completed_At = CASE WHEN ? = 'Done' THEN ? ELSE '' END
                            WHERE Item_ID = ? AND Project_ID = ?
                        """, (new_sid, cat, txt, owner, st, crit, fnotes, st, actor, st, now_str, item_id, project_id))
                        msg = 'Updated checklist task.'

                    cur.execute("UPDATE Checklist_Projects SET Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (actor, now_str, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg=msg)

                elif action == 'update_item_status':
                    item_id = _safe_int(request.form.get('item_id'), 0)
                    new_st = _clean_text(request.form.get('status'), 'Done')
                    if new_st not in ITEM_STATUSES:
                        new_st = 'Pending'
                    cur.execute("""
                        UPDATE Checklist_Items
                        SET Status = ?,
                            Completed_By = CASE WHEN ? = 'Done' THEN ? ELSE '' END,
                            Completed_At = CASE WHEN ? = 'Done' THEN ? ELSE '' END
                        WHERE Item_ID = ? AND Project_ID = ?
                    """, (new_st, new_st, actor, new_st, now_str, item_id, project_id))
                    cur.execute("UPDATE Checklist_Projects SET Updated_By = ?, Updated_At = ? WHERE Project_ID = ?", (actor, now_str, project_id))
                    conn.execute("COMMIT")
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return jsonify({'ok': True, 'status': new_st})
                    return _redir(f"/consultancy/checklists/{project_id}")

                elif action == 'mark_stage_done':
                    sid = _clean_text(request.form.get('stage_id'), '')
                    cur.execute("""
                        UPDATE Checklist_Items
                        SET Status = 'Done', Completed_By = ?, Completed_At = ?
                        WHERE Stage_ID = ? AND Project_ID = ? AND Status != 'N/A'
                    """, (actor, now_str, sid, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg='Marked all active items in stage as Done.')

                elif action == 'delete_item':
                    item_id = _safe_int(request.form.get('item_id'), 0)
                    cur.execute("DELETE FROM Checklist_Items WHERE Item_ID = ? AND Project_ID = ?", (item_id, project_id))
                    conn.execute("COMMIT")
                    return _redir(f"/consultancy/checklists/{project_id}", msg='Removed checklist item.', alert_type='warning')

                conn.execute("ROLLBACK")
                return _redir(f"/consultancy/checklists/{project_id}", error=f"Unsupported action: {action}")
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return _redir(f"/consultancy/checklists/{project_id}", error=f"Checklist error: {str(exc)}")
            finally:
                conn.close()

        # GET: Render Project Checklist Workspace
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Checklist_Projects WHERE Project_ID = ?", (project_id,))
            proj_row = cur.fetchone()
            if not proj_row:
                return _redir('/consultancy/checklists', error=f"Checklist project {project_id} not found.")
            project = _compute_project_summary(cur, proj_row)
            modules = _load_modules_list(cur)
        finally:
            conn.close()

        items_map = {}
        stages_map = {}
        for st in project['stages']:
            stages_map[st['Stage_ID']] = {
                'Stage_ID': st['Stage_ID'],
                'Stage_Phase': st['Stage_Phase'],
                'Stage_Label': st['Stage_Label'],
                'Stage_Title': st['Stage_Title'],
                'Target_Date': st['Target_Date'],
                'Notes': st['Notes'],
            }
            for it in st['task_items']:
                items_map[str(it['Item_ID'])] = it

        return render_template(
            'consultancy_checklist_detail.html',
            partner=partner,
            active_nav='checklists',
            project=project,
            modules=modules,
            stages_map=stages_map,
            items_map=items_map,
            project_statuses=PROJECT_STATUSES,
            stage_phases=STAGE_PHASES,
            owner_roles=OWNER_ROLES,
            item_statuses=ITEM_STATUSES,
            invoice_statuses=INVOICE_STATUSES,
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    # ==========================================================================
    # A4 PRINTABLE CHECKLIST PACKET & CERTIFICATE OF COMPLETION / HANDOVER
    # ==========================================================================
    @bp.route('/checklists/<project_id>/print')
    def print_consultancy_checklist(project_id):
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'checklists'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Project Checklists.')

        doc_mode = _clean_text(request.args.get('doc'), 'checklist').lower()
        if doc_mode not in ('checklist', 'handover'):
            doc_mode = 'checklist'

        scope_filter = _clean_text(request.args.get('scope'), 'all').lower()
        if scope_filter not in ('all', 'pre_opening', 'training', 'client_only'):
            scope_filter = 'all'

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM Checklist_Projects WHERE Project_ID = ?", (project_id,))
            proj_row = cur.fetchone()
            if not proj_row:
                return _redir('/consultancy/checklists', error='Checklist project not found.')
            project = _compute_project_summary(cur, proj_row)
        finally:
            conn.close()

        # Filter stages/items for printable checklist mode
        filtered_stages = []
        for st in project['stages']:
            if scope_filter == 'pre_opening' and st['Stage_Phase'] != 'PRE_OPENING':
                continue
            if scope_filter == 'training' and st['Stage_Phase'] not in ('TRAINING_DAY', 'REST_DAY', 'HANDOVER'):
                continue
            st_copy = dict(st)
            if scope_filter == 'client_only':
                st_copy['task_items'] = [it for it in st['task_items'] if it['Owner_Role'] in ('Client', 'Joint')]
                if not st_copy['task_items']:
                    continue
            filtered_stages.append(st_copy)

        handover_stages = [st for st in project['stages'] if st['Stage_Phase'] == 'HANDOVER']
        handover_items = [it for st in handover_stages for it in st['task_items']]
        open_punch_items = [
            {'stage': st['Stage_Label'], 'item': it}
            for st in project['stages']
            for it in st['task_items']
            if st['Stage_Phase'] != 'HANDOVER' and it['Status'] in ('Pending', 'In Progress', 'Blocked')
        ]

        return render_template(
            'consultancy_checklist_print.html',
            partner=partner,
            provider=DEFAULT_PROVIDER_PROFILE,
            project=project,
            doc_mode=doc_mode,
            scope_filter=scope_filter,
            filtered_stages=filtered_stages,
            handover_items=handover_items,
            open_punch_items=open_punch_items,
            today_str=datetime.now().strftime('%B %d, %Y')
        )
